# ============================================================================
# story_cycle/planner.py - Pool order + subtopic choice with relaxation
# ============================================================================
# No DB, no env: stdlib + dataclasses only (plus intent_vocab's pure modules).
#
# Spec: TuJe_Story_Cycle_Engine_Spec.md §2.2, §3.3, §3.4.
#   Slot 1: an entry point (level <= L preferred).
#   Next:   (a) follow-ups allowed by the last COMMITTED answer
#               (only known for the first re-planned slot),
#           (b) follow_up_ids of the previous interaction,
#           (c) best remaining: level_from <= L first, then closest to L,
#               vocab value breaks ties.
#   Only allowed (playable) ids of the chosen subtopic; no repeat while an
#   alternative exists; seen in the last 4 days ranks last inside each tier.
#   Success is SIMULATED after each pick (same credit as the intent planner).
# ============================================================================

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

from intent_vocab import rules as vocab_rules
from intent_vocab.planner import _value
from intent_vocab.rules import PackWord, WordScore

from . import rules
from .rules import CYCLE_SIZE, LEVEL_WINDOW, WIDE_WINDOW, Subtopic

# Relaxation configs tried on each subtopic, in order: (step, window, include_seen).
_CONFIGS = [(0, LEVEL_WINDOW, False), (1, LEVEL_WINDOW, True), (2, WIDE_WINDOW, True)]
NEXT_SUBTOPIC_STEP = 3
LAST_RESORT_STEP = 4


@dataclass
class PoolPlan:
    ids: List[str] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)  # entry|answer_follow|follow_up|best|repeat


@dataclass
class StoryPlan:
    subtopic_id: Optional[str]
    ids: List[str]
    sources: List[str]
    step: int
    window: Optional[int]
    include_seen: bool
    allow_repeats: bool
    allowed: List[str]
    ranking: List[Dict[str, Any]]
    gaps: List[str]


def plan_pool(sub: Subtopic, words: Dict[str, PackWord], allowed: Iterable[str],
              seen_recent: Set[str], level: int, slots_needed: int,
              played: Optional[List[str]] = None,
              answer_follows: Optional[List[str]] = None,
              allow_repeats: bool = False) -> PoolPlan:
    """Order up to slots_needed ids from `allowed`. Returns fewer ids when the
    allowed set runs out and allow_repeats is False."""
    played = list(played or [])
    allowed = sorted(set(allowed) & set(sub.interactions))
    result = PoolPlan()
    if slots_needed <= 0 or not allowed:
        return result

    scores = {vid: WordScore(w.passive, w.active) for vid, w in words.items()}
    owned = {vid for vid, w in words.items() if w.owned}
    used = set(played)
    count = Counter(played)
    prev = played[-1] if played else None

    def val(bid):
        c = sub.interactions[bid].candidate
        return _value(c, words, scores, owned) if c else 0.0

    def in_tier_key(bid):
        return (bid in seen_recent, -val(bid), bid)

    for k in range(slots_needed):
        avail = [i for i in allowed if i not in used]
        repeat = False
        if not avail:
            if not allow_repeats:
                break
            avail = [i for i in allowed if i != prev] or list(allowed)
            repeat = True

        x = lambda bid: sub.interactions[bid]
        if repeat:
            pick = min(avail, key=lambda b: (count[b], b in seen_recent, -val(b), b))
            source = "repeat"
        elif prev is None:
            entries = [i for i in avail if x(i).entry_point]
            if entries:
                pick = min(entries, key=lambda b: (x(b).level > level, b in seen_recent, -val(b),
                                                   abs(x(b).level - level), b))
                source = "entry"
            else:
                pick = min(avail, key=lambda b: (b in seen_recent, x(b).level > level,
                                                 abs(x(b).level - level), -val(b), b))
                source = "best"
        else:
            tiers = []
            if k == 0 and answer_follows:
                tiers.append(("answer_follow", answer_follows))
            tiers.append(("follow_up", x(prev).follow_up_ids))
            pick = None
            for name, ids in tiers:
                cands = [i for i in (ids or []) if i in avail]
                if cands:
                    pick, source = min(cands, key=in_tier_key), name
                    break
            if pick is None:
                # Tier (c): level closeness first (level_from <= L, then
                # closest to L), vocab value breaks ties; entry points rank
                # after non-entry ones mid-conversation (they re-open it).
                pick = min(avail, key=lambda b: (b in seen_recent, x(b).level > level,
                                                 abs(x(b).level - level), -val(b),
                                                 x(b).entry_point, b))
                source = "best"

        result.ids.append(pick)
        result.sources.append(source)
        used.add(pick)
        count[pick] += 1
        prev = pick

        c = sub.interactions[pick].candidate
        if c:
            vocab_rules.apply_evidence(scores, [v for v in c.passive_ids if v in words],
                                       [v for v in c.active_ids if v in words], c.mode)
            for vid in c.passive_ids | c.active_ids:
                if vid in scores and scores[vid].passive == 100 and scores[vid].active == 100:
                    owned.add(vid)
    return result


def _gap_lines(sub: Subtopic, level: int, b: Dict[str, Any]) -> List[str]:
    out = []
    if not b["entry_points"]:
        out.append(f"subtopic {sub.id}: no playable entry point at level {level}")
    if not any(x.follow_up_ids or any(x.answer_follows.values()) for x in sub.interactions.values()):
        out.append(f"subtopic {sub.id}: no follow-ups authored (interaction or answer)")
    if b["vocab_bonus"] == 0:
        out.append(f"subtopic {sub.id}: vocab bonus 0 (no not-owned words)")
    if b["notion_bonus"] == 0:
        out.append(f"subtopic {sub.id}: notion bonus 0 (no interaction on an in-progress notion step)")
    return out


def build_plan(subtopics: Dict[str, Subtopic], words: Dict[str, PackWord], notion_steps: Set[str],
               played: Dict[str, Any], seen_recent: Set[str], level: int,
               slots: int = CYCLE_SIZE) -> Optional[StoryPlan]:
    """
    Rank subtopics, then relax on the loaded data only:
      0 base (±50, seen-recently excluded), 1 include seen-recently,
      2 widen the level window (±100) — on the best subtopic; then
      3 the next subtopic in rank order (same configs);
      4 last resort: the subtopic with the most playable interactions at any
        level, repeats allowed.
    Always `slots` ids unless no subtopic has a single playable interaction
    (returns None).
    """
    ranking = rules.rank_subtopics(subtopics, level, words, notion_steps, played, seen_recent)
    gaps: List[str] = []

    for rank, b in enumerate(ranking):
        sub = subtopics[b["subtopic_id"]]
        for step, window, include_seen in _CONFIGS:
            allowed = rules.playable_ids(sub, level, window, () if include_seen else seen_recent)
            if len(allowed) < slots:
                continue
            plan = plan_pool(sub, words, allowed, seen_recent, level, slots)
            if len(plan.ids) != slots:
                continue
            reached = step if rank == 0 else max(step, NEXT_SUBTOPIC_STEP)
            if rank:
                gaps.append(f"skipped {rank} higher-ranked subtopic(s) "
                            f"{[r['subtopic_id'] for r in ranking[:rank]]}: < {slots} playable")
            if step == 1:
                gaps.append(f"subtopic {sub.id}: < {slots} playable at ±{LEVEL_WINDOW} once "
                            f"seen-recently are excluded (level {level})")
            elif step == 2:
                gaps.append(f"subtopic {sub.id}: < {slots} playable at ±{LEVEL_WINDOW} "
                            f"(level {level}); window widened to ±{WIDE_WINDOW}")
            gaps += _gap_lines(sub, level, b)
            return StoryPlan(sub.id, plan.ids, plan.sources, reached, window, include_seen,
                             False, allowed, ranking, gaps)

    # Step 4: most playable at any level, repeats allowed.
    best = None
    for b in ranking:  # rank order breaks ties
        sub = subtopics[b["subtopic_id"]]
        n = len(rules.playable_ids(sub, level, None))
        if n and (best is None or n > best[1]):
            best = (sub, n, b)
    if best is None:
        return None
    sub, n, b = best
    allowed = rules.playable_ids(sub, level, None)
    plan = plan_pool(sub, words, allowed, seen_recent, level, slots, allow_repeats=True)
    gaps.append(f"no subtopic has {slots} playable interactions within ±{WIDE_WINDOW} of level {level}; "
                f"last resort {sub.id} with {n} at any level, repeats allowed")
    gaps += _gap_lines(sub, level, b)
    return StoryPlan(sub.id, plan.ids, plan.sources, LAST_RESORT_STEP, None, True, True,
                     allowed, ranking, gaps)


def replan_tail(sub: Subtopic, words: Dict[str, PackWord], allowed: Iterable[str],
                seen_recent: Set[str], level: int, played: List[str],
                answer_follows: Optional[List[str]], allow_repeats: bool,
                size: int = CYCLE_SIZE) -> PoolPlan:
    """Plan the unplayed tail (size − len(played) ids) after a commit: the
    committed answer's follow-ups come first. Falls back to repeats rather
    than returning a short tail."""
    remaining = size - len(played)
    if remaining <= 0:
        return PoolPlan()
    plan = plan_pool(sub, words, allowed, seen_recent, level, remaining, played,
                     answer_follows, allow_repeats)
    if len(plan.ids) < remaining and not allow_repeats:
        plan = plan_pool(sub, words, allowed, seen_recent, level, remaining, played,
                         answer_follows, allow_repeats=True)
    return plan

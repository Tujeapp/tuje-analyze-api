# ============================================================================
# story_cycle/rules.py - Playability + subtopic score for story cycles
# ============================================================================
# No DB, no env: stdlib + dataclasses only (plus intent_vocab's pure modules).
#
# Spec: TuJe_Story_Cycle_Engine_Spec.md §3.2.
#   Playable interaction: live + >= 1 live answer link (both done in SQL) and
#                         level_from (NULL = 0) within [L - window, L + window].
#   Eligible subtopic:    live + >= CYCLE_SIZE playable interactions.
#   Score = fit + bonus. Fit = freshness (strong) + level range + entry point.
#   Bonus (vocab need + notions in progress) is capped BELOW the smallest fit
#   term, so it only orders subtopics with the same fit.
# ============================================================================

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

from intent_vocab import rules as vocab_rules
from intent_vocab.planner import Candidate
from intent_vocab.rules import PackWord

CYCLE_SIZE = 7
LEVEL_WINDOW = 50        # playable window (spec)
WIDE_WINDOW = 100        # relaxation step 2

# --- v1 score constants (all used in score_subtopic only) -------------------
FRESH_POINTS = 1000      # not played as a STORY cycle in the last 7 days
LEVEL_FIT_POINTS = 100   # level_from <= L <= level_to (NULL bound = open)
ENTRY_POINTS = 100       # has >= 1 playable entry point
VOCAB_BONUS_MAX = 60.0
NOTION_BONUS_MAX = 39.0  # VOCAB_BONUS_MAX + NOTION_BONUS_MAX < min(fit term)
VOCAB_SATURATION = 100.0 # AVERAGE need per playable interaction for the full vocab
                         # bonus (= one brand-new weight-1 word per interaction)
NOTION_SATURATION = 3    # interactions on in-progress notion steps for the full bonus

assert VOCAB_BONUS_MAX + NOTION_BONUS_MAX < min(FRESH_POINTS, LEVEL_FIT_POINTS, ENTRY_POINTS)


@dataclass
class StoryInteraction:
    id: str
    subtopic_id: str
    entry_point: bool
    level_from: Optional[int]
    follow_up_ids: List[str] = field(default_factory=list)
    # brain answer id -> follow interaction ids (all_matched_follow_interaction_ids)
    answer_follows: Dict[str, List[str]] = field(default_factory=dict)
    notion_step_ids: Set[str] = field(default_factory=set)
    candidate: Optional[Candidate] = None   # passive/active words + mode

    @property
    def level(self) -> int:
        return int(self.level_from or 0)

    @property
    def word_ids(self) -> Set[str]:
        c = self.candidate
        return (c.passive_ids | c.active_ids) if c else set()


@dataclass
class Subtopic:
    id: str
    level_from: Optional[int] = None
    level_to: Optional[int] = None
    name: Optional[str] = None
    interactions: Dict[str, StoryInteraction] = field(default_factory=dict)


def is_playable(inter: StoryInteraction, level: int, window: Optional[int]) -> bool:
    """window=None: no level bound (last resort)."""
    return window is None or abs(inter.level - level) <= window


def playable_ids(sub: Subtopic, level: int, window: Optional[int] = LEVEL_WINDOW,
                 exclude: Iterable[str] = ()) -> List[str]:
    ex = set(exclude)
    return sorted(i for i, x in sub.interactions.items()
                  if i not in ex and is_playable(x, level, window))


def level_fits(sub: Subtopic, level: int) -> bool:
    lo = sub.level_from if sub.level_from is not None else float("-inf")
    hi = sub.level_to if sub.level_to is not None else float("inf")
    return lo <= level <= hi


def word_need(word_ids: Iterable[str], words: Dict[str, PackWord]) -> float:
    """Sum over distinct NOT-owned words: weight × mean headroom
    ((100 − passive) + (100 − active)) / 2 — same weight/headroom terms as the
    intent value function."""
    total = 0.0
    for vid in set(word_ids):
        w = words.get(vid)
        if w is None or w.owned:
            continue
        total += vocab_rules.weight_of(w.weight) * ((100 - w.passive) + (100 - w.active)) / 2
    return round(total, 9)


def score_subtopic(sub: Subtopic, level: int, words: Dict[str, PackWord],
                   notion_steps: Set[str], played_recently: bool,
                   last_played: Optional[float],
                   seen_recent: Iterable[str] = ()) -> Dict[str, Any]:
    """The ONE scoring function. Fit and bonus are computed on the base-window
    playable interactions. Returns the full breakdown.
    Vocab need is the AVERAGE need per playable interaction (a big subtopic
    doesn't win on size alone)."""
    ids = playable_ids(sub, level, LEVEL_WINDOW)
    inters = [sub.interactions[i] for i in ids]
    fresh = 0 if played_recently else FRESH_POINTS
    lvl = LEVEL_FIT_POINTS if level_fits(sub, level) else 0
    entries = sum(1 for x in inters if x.entry_point)
    entry = ENTRY_POINTS if entries else 0

    need = round(sum(word_need(x.word_ids, words) for x in inters) / len(inters), 9) if inters else 0.0
    vocab_bonus = round(VOCAB_BONUS_MAX * min(1.0, need / VOCAB_SATURATION), 3)
    notion_hits = sum(1 for x in inters if x.notion_step_ids & notion_steps)
    notion_bonus = round(NOTION_BONUS_MAX * min(1.0, notion_hits / NOTION_SATURATION), 3)

    return {
        "subtopic_id": sub.id,
        "name": sub.name,
        "eligible": len(ids) >= CYCLE_SIZE,
        "playable": len(ids),
        # Playable at step 0 (base window, seen-recently excluded): tie-break.
        "playable_step0": len(playable_ids(sub, level, LEVEL_WINDOW, seen_recent)),
        "entry_points": entries,
        "fresh": fresh,
        "level_fit": lvl,
        "level_range": [sub.level_from, sub.level_to],
        "entry": entry,
        "vocab_need": need,
        "vocab_bonus": vocab_bonus,
        "notion_hits": notion_hits,
        "notion_bonus": notion_bonus,
        "fit": fresh + lvl + entry,
        "bonus": round(vocab_bonus + notion_bonus, 3),
        "total": round(fresh + lvl + entry + vocab_bonus + notion_bonus, 3),
        "played_recently": played_recently,
        "last_played": last_played,
    }


def ranking_key(b: Dict[str, Any]):
    """Eligible first, then total desc, then least recently played (never
    played first), then more playable at step 0, then id — deterministic."""
    lp = b["last_played"]
    return (not b["eligible"], -b["total"], lp is not None, lp or 0.0,
            -b["playable_step0"], b["subtopic_id"])


def rank_subtopics(subtopics: Dict[str, Subtopic], level: int, words: Dict[str, PackWord],
                   notion_steps: Set[str], played: Dict[str, Any],
                   seen_recent: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """played: subtopic_id -> (last_played_epoch, played_in_last_7_days)."""
    seen = set(seen_recent)
    out = []
    for sid, sub in subtopics.items():
        last, recent = played.get(sid, (None, False))
        out.append(score_subtopic(sub, level, words, notion_steps, bool(recent), last, seen))
    return sorted(out, key=ranking_key)

# ============================================================================
# story_cycle/engine.py - Build a story cycle (one subtopic, 7 interactions)
# ============================================================================
# Ties repository (DB reads on ONE connection) to rules + planner. Mirrors
# notion_steps / intent_vocab engines. NOT wired into cycle creation or
# commit_answer yet (S4).
#
# Spec: TuJe_Story_Cycle_Engine_Spec.md §3.
# Candidate words reuse the intent engine's rule (same as the commit-time
# credit): passive = interaction_vocab_id ∪ expected_vocab_id; active = words
# of the perfect/good answers (template slot words dropped) ∪ expected, only
# for voice / multipleButtons. Only live brain_vocab words count.
# ============================================================================

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from intent_vocab.engine import (
    answer_active_words,
    build_candidates,
    candidates_from_pool,
    candidates_to_pool,
    pack_words_from,
    template_vocab_ids,
)
from intent_vocab.planner import candidate_value
from intent_vocab.rules import PackWord, weight_of
from notion_steps.planner import splice_tail

from . import rules
from .planner import StoryPlan, build_plan, replan_tail
from .repository import (
    load_committed_brain_answer_id,
    load_in_progress_step_ids,
    load_seen_recent,
    load_story_content,
    load_story_cycle_row,
    load_story_played,
    load_vocab_meta,
    update_cycle_tail,
)

logger = logging.getLogger(__name__)

CYCLE_SIZE = rules.CYCLE_SIZE
ANSWER_TYPES_FOR_ACTIVE = ("perfect", "good")


# ---------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------

def raw_vocab_ids(content: Dict[str, Dict[str, Any]]) -> set:
    """Every vocab id named by an interaction or one of its perfect/good answers."""
    out = set()
    for sub in content.values():
        for r in sub["interactions"].values():
            out |= set(r["interaction_vocab_id"]) | set(r["expected_vocab_id"])
            for a in r["answers"]:
                if a["answer_type"] in ANSWER_TYPES_FOR_ACTIVE:
                    out |= set(a["vocab_ids"])
    return out


def active_answers(r: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [a for a in r["answers"] if a["answer_type"] in ANSWER_TYPES_FOR_ACTIVE]


def subtopics_from_content(content: Dict[str, Dict[str, Any]], pack_ids,
                           entity_of: Dict[str, str]) -> Dict[str, rules.Subtopic]:
    """Pure. content rows must already carry a resolved 'mode'."""
    out: Dict[str, rules.Subtopic] = {}
    for sid, s in content.items():
        rows = {}
        for bid, r in s["interactions"].items():
            rows[bid] = {
                "interaction_vocab_id": r["interaction_vocab_id"],
                "expected_vocab_id": r["expected_vocab_id"],
                "answer_vocab_ids": sorted(answer_active_words(active_answers(r), entity_of)),
                "mode": r.get("mode") or "voice",
            }
        cands = {c.id: c for c in build_candidates(rows, pack_ids)}
        sub = rules.Subtopic(sid, s.get("level_from"), s.get("level_to"), s.get("name"))
        for bid, r in s["interactions"].items():
            follows: Dict[str, List[str]] = {}
            for a in r["answers"]:
                if a.get("answer_id") and a.get("follows"):
                    follows[a["answer_id"]] = list(a["follows"])
            sub.interactions[bid] = rules.StoryInteraction(
                id=bid, subtopic_id=sid, entry_point=bool(r["entry_point"]),
                level_from=r["level_from"], follow_up_ids=list(r["follow_up_ids"]),
                answer_follows=follows, notion_step_ids=set(r["notion_step_ids"]),
                candidate=cands[bid])
        out[sid] = sub
    return out


def plan_to_pool(plan: StoryPlan, sub: rules.Subtopic, level: int,
                 meta: Dict[str, Dict[str, Any]], seen_recent) -> Dict[str, Any]:
    """Snapshot for session_cycle.story_pool: everything the re-plan needs
    (no new content query at commit time)."""
    word_ids = set()
    for x in sub.interactions.values():
        word_ids |= x.word_ids
    cand = candidates_to_pool([x.candidate for x in sub.interactions.values()])
    for bid, x in sub.interactions.items():
        cand[bid].update({
            "entry_point": x.entry_point,
            "level_from": x.level_from,
            "follow_up_ids": x.follow_up_ids,
            "answer_follows": x.answer_follows,
            "notion_step_ids": sorted(x.notion_step_ids),
        })
    score = next((b for b in plan.ranking if b["subtopic_id"] == sub.id), None)
    return {
        "subtopic_id": sub.id,
        "subtopic_name": sub.name,
        "subtopic_level": [sub.level_from, sub.level_to],
        "level": level,
        "step": plan.step,
        "window": plan.window,
        "include_seen": plan.include_seen,
        "allow_repeats": plan.allow_repeats,
        "allowed": plan.allowed,
        "seen_recent": sorted(set(seen_recent) & set(sub.interactions)),
        "sources": plan.sources,
        "score": score,
        "gaps": plan.gaps,
        "words": {vid: meta[vid] for vid in sorted(word_ids) if vid in meta},
        "candidates": cand,
    }


def subtopic_from_pool(pool: Dict[str, Any]) -> rules.Subtopic:
    lo, hi = (pool.get("subtopic_level") or [None, None])[:2]
    sub = rules.Subtopic(pool["subtopic_id"], lo, hi, pool.get("subtopic_name"))
    raw = pool.get("candidates") or {}
    cands = {c.id: c for c in candidates_from_pool(raw)}
    for bid, c in raw.items():
        sub.interactions[bid] = rules.StoryInteraction(
            id=bid, subtopic_id=sub.id, entry_point=bool(c.get("entry_point")),
            level_from=c.get("level_from"), follow_up_ids=list(c.get("follow_up_ids") or []),
            answer_follows={k: list(v or []) for k, v in (c.get("answer_follows") or {}).items()},
            notion_step_ids=set(c.get("notion_step_ids") or []), candidate=cands[bid])
    return sub


def describe_interactions(sub: rules.Subtopic, words: Dict[str, PackWord], level: int,
                          seen_recent) -> List[Dict[str, Any]]:
    """Pure, for the probe: one row per interaction of the subtopic."""
    rows = []
    for bid, x in sorted(sub.interactions.items()):
        rows.append({
            "id": bid,
            "entry": x.entry_point,
            "level_from": x.level_from,
            "playable": rules.is_playable(x, level, rules.LEVEL_WINDOW),
            "follow_ups": x.follow_up_ids,
            "answer_follow_ups": x.answer_follows,
            "mode": x.candidate.mode if x.candidate else None,
            "value": candidate_value(x.candidate, words) if x.candidate else 0.0,
            "seen_recent": bid in seen_recent,
            "notion_steps": sorted(x.notion_step_ids),
        })
    return rows


def resolve_story_mode(plan_tier: Optional[str], authored_mode: Optional[str]) -> str:
    """Same mode decision as the dispatcher for a story cycle (lazy import:
    cycle_manager pulls the whole cycle stack)."""
    from cycle_manager.interaction_dispatcher import decide_interaction_mode_and_purpose
    mode, _purpose = decide_interaction_mode_and_purpose(plan_tier, "story", 0.0, authored_mode)
    return mode


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------

async def load_story_inputs(conn, user_id: str, level: int) -> Dict[str, Any]:
    """Everything build_plan needs, in batched reads (no locks). Shared by
    build_story_cycle and the probe so both see the same thing."""
    from intent_vocab.repository import load_plan_tier, load_vocab_entity_names, load_word_rows

    content = await load_story_content(conn)
    plan_tier = await load_plan_tier(conn, user_id)
    lookup = set()
    for s in content.values():
        for r in s["interactions"].values():
            r["mode"] = resolve_story_mode(plan_tier, r["authored_mode"])
            lookup |= template_vocab_ids(active_answers(r))
    entity_of = await load_vocab_entity_names(conn, lookup)

    raw = await load_vocab_meta(conn, raw_vocab_ids(content))
    meta = {vid: {"weight": weight_of(c), "level_own": lo} for vid, (c, lo) in raw.items()}
    word_rows = await load_word_rows(conn, user_id, meta.keys(), lock=False)
    words = pack_words_from(meta, word_rows, level)

    return {
        "content": content,
        "plan_tier": plan_tier,
        "meta": meta,
        "words": words,
        "subtopics": subtopics_from_content(content, meta.keys(), entity_of),
        "notion_steps": await load_in_progress_step_ids(conn, user_id),
        "played": await load_story_played(conn, user_id),
        "seen_recent": await load_seen_recent(conn, user_id),
    }


async def build_story_cycle(
    conn,
    user_id: str,
    level: Optional[int],
    slots: int = CYCLE_SIZE,
    dry_run: bool = False,
) -> Optional[Tuple[List[str], Dict[str, Any]]]:
    """
    Returns (ordered_ids, story_pool), or None only when no live subtopic has a
    single playable interaction (the caller then falls back to the legacy
    search). Content shortage never raises: build_plan relaxes. Writes nothing
    (story has no progress table); dry_run only tags the log line.
    """
    lvl = int(level or 0)
    inp = await load_story_inputs(conn, user_id, lvl)
    plan = build_plan(inp["subtopics"], inp["words"], inp["notion_steps"], inp["played"],
                      inp["seen_recent"], lvl, slots)
    tag = " (dry_run)" if dry_run else ""
    if plan is None:
        logger.warning(f"story content gap: user={user_id} level={lvl} no live subtopic has a "
                       f"playable interaction — no story plan{tag}")
        return None

    sub = inp["subtopics"][plan.subtopic_id]
    pool = plan_to_pool(plan, sub, lvl, inp["meta"], inp["seen_recent"])
    score = pool["score"] or {}
    if plan.step > 0 or not score.get("bonus"):
        logger.warning(
            f"story content gap: user={user_id} level={lvl} subtopic={sub.id} step={plan.step} "
            f"vocab_bonus={score.get('vocab_bonus')} notion_bonus={score.get('notion_bonus')} "
            f"reasons={plan.gaps}{tag}")
    logger.info(
        f"build_story_cycle: user={user_id} level={lvl} subtopic={sub.id} step={plan.step} "
        f"score={score.get('total')} (fit={score.get('fit')} bonus={score.get('bonus')}) "
        f"plan={plan.ids} sources={plan.sources}{tag}")
    return plan.ids, pool


async def on_interaction_committed(conn, session_interaction_id: str, answer_id: Optional[str]) -> None:
    """
    Story cycles only: after every commit, re-plan the not-yet-played tail of
    candidate_pool_ids from the cycle's story_pool snapshot (no content query).
    The committed answer's follow-ups (all_matched_follow_interaction_ids)
    come first. answer_id is the session_answer id (as for the other hooks).
    Needs session_cycle.story_pool (S1 DDL). The caller wraps this in
    try/except — it never fails a commit.
    """
    from intent_vocab.repository import load_word_rows

    row = await load_story_cycle_row(conn, session_interaction_id)
    if row is None or row["cycle_goal"] != "story" or row["story_pool"] is None:
        logger.info(f"story on_interaction_committed: {session_interaction_id} is not an "
                    f"engine-built story cycle — skipping")
        return

    pool = row["story_pool"]
    if isinstance(pool, str):  # asyncpg returns jsonb as text by default
        pool = json.loads(pool)
    played_count = row["interaction_number"]
    pool_ids = list(row["candidate_pool_ids"] or [])
    old_tail = pool_ids[played_count:]
    new_tail = old_tail
    warnings: List[str] = []
    if CYCLE_SIZE - played_count <= 0:
        return

    sub = subtopic_from_pool(pool)
    level = int(row["cycle_level"] or pool.get("level") or 0)
    async with conn.transaction():
        brain_answer_id = await load_committed_brain_answer_id(conn, answer_id)
        committed = sub.interactions.get(row["brain_interaction_id"])
        follows = committed.answer_follows.get(brain_answer_id, []) if committed and brain_answer_id else []

        meta = pool.get("words") or {}
        word_rows = await load_word_rows(conn, row["user_id"], meta.keys(), lock=False)
        words = pack_words_from(meta, word_rows, level)

        played = pool_ids[:played_count]
        plan = replan_tail(sub, words, pool.get("allowed") or [], set(pool.get("seen_recent") or []),
                           level, played, follows, bool(pool.get("allow_repeats")))
        new_pool = splice_tail(pool_ids, played_count, plan.ids, size=CYCLE_SIZE)
        if new_pool is None:
            warnings.append(f"re-plan would not give {CYCLE_SIZE} ids (played={played_count}, "
                            f"tail={len(plan.ids)}) — tail kept")
        elif await update_cycle_tail(conn, row["cycle_id"], played_count, new_pool):
            new_tail = plan.ids
        else:
            warnings.append("a later position already exists — tail kept")

    logger.info(
        f"story step commit: si={session_interaction_id} subtopic={sub.id} "
        f"answer={brain_answer_id} answer_follows={follows} "
        f"tail {old_tail} -> {new_tail} sources={plan.sources} warnings={warnings}")

# ============================================================================
# story_cycle/repository.py - DB reads for the story-cycle engine
# ============================================================================
# All functions take ONE asyncpg connection; the caller owns the transaction.
# asyncpg is not imported here so the pure modules stay importable without it.
# Read-only: the build path takes no locks. Id arrays are cast ::text[]
# because brain columns mix varchar[]/text[].
# ============================================================================

import json
from typing import Any, Dict, Iterable, Optional, Set, Tuple


async def load_story_content(conn) -> Dict[str, Dict[str, Any]]:
    """
    ONE query: every live subtopic with its live interactions that have >= 1
    live answer link (bia.live AND ba.live). No level filter here — the level
    window is applied in Python so relaxation needs no new query.

    subtopic_id -> {level_from, level_to, name, interactions: {id: {
        entry_point, level_from, follow_up_ids, interaction_vocab_id,
        expected_vocab_id, notion_step_ids, authored_mode,
        answers: [{answer_id, answer_type, fr, vocab_ids, follows}]}}}
    A live subtopic with no such interaction is returned with interactions {}.
    """
    rows = await conn.fetch("""
        SELECT s.id::text                         AS subtopic_id,
               s.name_fr                          AS subtopic_name,
               s.level_from                       AS s_level_from,
               s.level_to                         AS s_level_to,
               i.id::text                         AS id,
               COALESCE(i.entry_point, FALSE)     AS entry_point,
               i.level_from                       AS level_from,
               i.follow_up_ids::text[]            AS follow_up_ids,
               i.interaction_vocab_id::text[]     AS interaction_vocab_id,
               i.expected_vocab_id::text[]        AS expected_vocab_id,
               i.notion_step_ids::text[]          AS notion_step_ids,
               bit.answer_mode                    AS authored_mode,
               (
                   SELECT COALESCE(jsonb_agg(jsonb_build_object(
                              'answer_id',   ba.id::text,
                              'answer_type', bia.answer_type,
                              'fr',          ba.transcription_fr,
                              'vocab_ids',   COALESCE(ba.vocab_ids::text[], ARRAY[]::text[]),
                              'follows',     COALESCE(bia.all_matched_follow_interaction_ids::text[],
                                                      ARRAY[]::text[]))
                          ORDER BY ba.id), '[]'::jsonb)
                   FROM brain_interaction_answer bia
                   JOIN brain_answer ba ON ba.id = bia.answer_id
                   WHERE bia.interaction_id = i.id
                     AND bia.live = TRUE AND ba.live = TRUE
               ) AS answers
        FROM brain_subtopic s
        LEFT JOIN brain_interaction i
               ON i.subtopic_id = s.id
              AND i.live = TRUE
              AND EXISTS (
                  SELECT 1 FROM brain_interaction_answer bia
                  JOIN brain_answer ba ON ba.id = bia.answer_id
                  WHERE bia.interaction_id = i.id
                    AND bia.live = TRUE AND ba.live = TRUE
              )
        LEFT JOIN brain_interaction_type bit ON bit.id = i.interaction_type_id
        WHERE s.live = TRUE
        ORDER BY s.id, i.id
    """)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        sub = out.setdefault(r["subtopic_id"], {
            "name": r["subtopic_name"],
            "level_from": r["s_level_from"],
            "level_to": r["s_level_to"],
            "interactions": {},
        })
        if r["id"] is None:
            continue
        answers = r["answers"]
        if isinstance(answers, str):  # asyncpg returns jsonb as text by default
            answers = json.loads(answers)
        sub["interactions"][r["id"]] = {
            "entry_point": bool(r["entry_point"]),
            "level_from": r["level_from"],
            "follow_up_ids": [v for v in (r["follow_up_ids"] or []) if v],
            "interaction_vocab_id": [v for v in (r["interaction_vocab_id"] or []) if v],
            "expected_vocab_id": [v for v in (r["expected_vocab_id"] or []) if v],
            "notion_step_ids": [v for v in (r["notion_step_ids"] or []) if v],
            "authored_mode": r["authored_mode"],
            "answers": [{
                "answer_id": a.get("answer_id"),
                "answer_type": a.get("answer_type"),
                "fr": a.get("fr"),
                "vocab_ids": [v for v in (a.get("vocab_ids") or []) if v],
                "follows": [v for v in (a.get("follows") or []) if v],
            } for a in (answers or [])],
        }
    return out


async def load_vocab_meta(conn, vocab_ids: Iterable[str]) -> Dict[str, Tuple[Any, Optional[int]]]:
    """Live words only: vocab_id -> (commonness, level_own)."""
    ids = sorted(set(v for v in vocab_ids if v))
    if not ids:
        return {}
    rows = await conn.fetch("""
        SELECT id::text AS id, commonness, level_own
        FROM brain_vocab
        WHERE live = TRUE AND id = ANY($1::text[])
    """, ids)
    return {r["id"]: (r["commonness"], r["level_own"]) for r in rows}


async def load_in_progress_step_ids(conn, user_id: str) -> Set[str]:
    """Live step ids of the user's in-progress notions."""
    rows = await conn.fetch("""
        SELECT st.id::text AS id
        FROM user_notion_progress unp
        JOIN brain_notion_step st ON st.notion_id = unp.notion_id::text AND st.live = TRUE
        WHERE unp.user_id = $1 AND unp.state = 'in_progress'
    """, user_id)
    return {r["id"] for r in rows}


async def load_story_played(conn, user_id: str, days: int = 7) -> Dict[str, Tuple[float, bool]]:
    """subtopic_id -> (last played epoch, played within `days`) over the user's
    STORY cycles only (notion/intent cycles don't count). A cycle counts as
    played from its start, completed or not."""
    rows = await conn.fetch("""
        SELECT sc.subtopic_id::text AS subtopic_id,
               EXTRACT(EPOCH FROM MAX(COALESCE(sc.completed_at, sc.started_at)))::float8 AS last_played,
               BOOL_OR(COALESCE(sc.completed_at, sc.started_at) >= NOW() - make_interval(days => $2::int))
                   AS recent
        FROM session_cycle sc
        JOIN session s ON s.id = sc.session_id
        WHERE s.user_id = $1
          AND sc.cycle_goal = 'story'
          AND sc.subtopic_id IS NOT NULL
        GROUP BY sc.subtopic_id
    """, user_id, days)
    return {r["subtopic_id"]: (r["last_played"], bool(r["recent"])) for r in rows}


async def load_seen_recent(conn, user_id: str, days: int = 4) -> Set[str]:
    """Interactions completed by the user in the last `days` (same rule as
    SessionContext.seen_interaction_ids)."""
    rows = await conn.fetch("""
        SELECT DISTINCT si.brain_interaction_id::text AS id
        FROM session_interaction si
        JOIN session s ON s.id = si.session_id
        WHERE s.user_id = $1
          AND si.completed_at >= NOW() - make_interval(days => $2::int)
    """, user_id, days)
    return {r["id"] for r in rows}


async def load_story_cycle_row(conn, session_interaction_id: str):
    """Commit-time context for the re-plan: cycle, played count, user, level,
    snapshot, pool, and the committed brain answer (tapped button for
    multipleButtons, matched answer otherwise — same rule as the credit hook).
    The answer is resolved by the caller from session_answer."""
    return await conn.fetchrow("""
        SELECT si.cycle_id, si.interaction_number, si.brain_interaction_id::text AS brain_interaction_id,
               s.user_id, sc.cycle_level, sc.cycle_goal, sc.story_pool,
               sc.candidate_pool_ids::text[] AS candidate_pool_ids
        FROM session_interaction si
        JOIN session s        ON s.id = si.session_id
        JOIN session_cycle sc ON sc.id = si.cycle_id
        WHERE si.id = $1
    """, session_interaction_id)


async def load_committed_brain_answer_id(conn, answer_id: Optional[str]) -> Optional[str]:
    if not answer_id:
        return None
    return await conn.fetchval("""
        SELECT (CASE WHEN sa.answer_mode_used = 'multipleButtons'
                     THEN sa.selected_answer_id ELSE sa.matched_answer_id END)::text
        FROM session_answer sa WHERE sa.id = $1
    """, answer_id)


async def update_cycle_tail(conn, cycle_id: str, played_count: int, new_pool) -> bool:
    """Reuses the notion-step tail write (no write once a later position exists)."""
    from notion_steps.repository import update_cycle_tail as _update_cycle_tail
    return await _update_cycle_tail(conn, cycle_id, played_count, new_pool)

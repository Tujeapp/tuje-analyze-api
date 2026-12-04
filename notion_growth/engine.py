# ============================================================================
# notion_growth/engine.py - Commit hook: grow learning notions (spec §3, G1)
# ============================================================================
# on_commit_grow_notions: runs after complete_interaction /
# mark_interaction_incomplete in story/intent cycles. ONE transaction,
# FOR UPDATE OF si, idempotent via session_interaction.notion_credited.
# The caller wraps it in try/except: it never fails a commit.
# ============================================================================

import logging
from typing import Dict, List, Optional, Tuple

from notion_steps.repository import write_notion_progress

from . import rules

logger = logging.getLogger(__name__)


async def load_step_notions(conn, step_ids: List[str]) -> Dict[str, Optional[str]]:
    """brain_notion_step.id -> notion_id for the given step ids."""
    if not step_ids:
        return {}
    rows = await conn.fetch("""
        SELECT id::text AS id, notion_id::text AS notion_id
        FROM brain_notion_step
        WHERE id = ANY($1::text[])
    """, step_ids)
    return {r["id"]: r["notion_id"] for r in rows}


async def load_learning(conn, user_id: str, notion_ids: List[str]
                        ) -> Tuple[Dict[str, Optional[int]], Dict[str, Optional[str]]]:
    """Learning (= discovered) rows among notion_ids, locked for the update.
    Returns (notion_id -> notion_score, notion_id -> current_step_id)."""
    if not notion_ids:
        return {}, {}
    rows = await conn.fetch("""
        SELECT notion_id::text AS notion_id, notion_score,
               current_step_id::text AS current_step_id
        FROM user_notion_progress
        WHERE user_id = $1
          AND notion_id = ANY($2::text[])
          AND state = 'discovered'
        FOR UPDATE
    """, user_id, notion_ids)
    return ({r["notion_id"]: r["notion_score"] for r in rows},
            {r["notion_id"]: r["current_step_id"] for r in rows})


async def raise_learning_score(conn, user_id: str, notion_id: str, score: int) -> bool:
    """Raise a discovered row's notion_score (never lowers, never touches state)."""
    status = await conn.execute("""
        UPDATE user_notion_progress
        SET notion_score = $3::int, updated_at = NOW()
        WHERE user_id = $1 AND notion_id = $2
          AND state = 'discovered'
          AND COALESCE(notion_score, 0) < $3::int
    """, user_id, notion_id, score)
    return status == "UPDATE 1"


async def on_commit_grow_notions(conn, session_interaction_id: str, answer_id: str) -> None:
    async with conn.transaction():
        # FOR UPDATE OF si: a concurrent re-commit waits here, then sees
        # notion_credited = true and returns.
        row = await conn.fetchrow("""
            SELECT s.user_id, sc.cycle_goal, si.notion_credited,
                   bi.notion_step_ids::text[]    AS notion_step_ids,
                   bi.expected_notion_id::text[] AS expected_notion_ids,
                   sa.verdict
            FROM session_interaction si
            JOIN session s             ON s.id = si.session_id
            JOIN session_cycle sc      ON sc.id = si.cycle_id
            JOIN brain_interaction bi  ON bi.id = si.brain_interaction_id
            LEFT JOIN session_answer sa ON sa.id = $2
            WHERE si.id = $1
            FOR UPDATE OF si
        """, session_interaction_id, answer_id)
        if row is None:
            logger.warning(f"notion growth: interaction {session_interaction_id} not found")
            return
        if not rules.should_process(row["cycle_goal"], bool(row["notion_credited"])):
            logger.info(f"notion growth: {session_interaction_id} skipped "
                        f"(goal={row['cycle_goal']} credited={row['notion_credited']})")
            return

        user_id = row["user_id"]
        verdict = row["verdict"]
        linked: List[str] = []
        planned: Dict[str, Tuple[int, str]] = {}
        before: Dict[str, Optional[int]] = {}

        # Lookups only when there is something to give.
        if rules.increment_for(verdict) > 0:
            step_ids = sorted({s for s in (row["notion_step_ids"] or []) if s})
            step_to_notion = await load_step_notions(conn, step_ids)
            notions = rules.interaction_notion_ids(
                row["notion_step_ids"], step_to_notion, row["expected_notion_ids"])
            before, current_steps = await load_learning(conn, user_id, sorted(notions))
            linked = sorted(rules.linked_learning(notions, before))
            planned = rules.plan_growth(row["cycle_goal"], False, verdict, notions, before)

            for nid, (score, state) in planned.items():
                if state == rules.OWNED:
                    await write_notion_progress(conn, user_id, nid, current_steps.get(nid),
                                                rules.OWNED, score)
                else:
                    await raise_learning_score(conn, user_id, nid, score)

        await conn.execute(
            "UPDATE session_interaction SET notion_credited = true WHERE id = $1",
            session_interaction_id)

    changes = {nid: f"{before.get(nid)}->{score}{' owned' if state == rules.OWNED else ''}"
               for nid, (score, state) in planned.items()}
    logger.info(
        f"notion growth: si={session_interaction_id} user={user_id} "
        f"goal={row['cycle_goal']} verdict={verdict} linked_learning={linked} "
        f"changes={changes}"
    )

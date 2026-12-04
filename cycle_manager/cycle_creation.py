# ============================================================================
# cycle_manager/cycle_creation.py - Cycle Creation Logic
# ============================================================================

import asyncio
import asyncpg
import json
import logging
from typing import Dict, Any, List, Optional
from models import InteractionCandidate, InsufficientInteractionsError
from session_context import SessionContext
from interaction_search import find_best_subtopic_with_fallback
from interaction_search_intent import find_best_intent_interactions_with_fallback
from helpers import generate_id
from notion_steps.engine import build_notion_cycle
from intent_vocab.engine import build_intent_cycle
from story_cycle.engine import build_story_cycle
from .interaction_selection import select_cycle_interactions
from .interaction_dispatcher import resolve_mode_and_purpose

logger = logging.getLogger(__name__)


async def start_new_cycle(
    session_id: str,
    context: SessionContext,
    cycle_number: int,
    cycle_goal: str,
    cycle_boredom: float,
    cycle_level: int,
    interaction_user_level: int,
    session_mood: str,
    db_pool: asyncpg.Pool,
    fallback_cycle_level: Optional[int] = None
) -> Dict[str, Any]:
    """
    Start a new cycle with optimized interaction search
    
    Args:
        session_id: Current session ID
        context: Pre-loaded SessionContext
        cycle_number: Cycle number (1-7)
        cycle_goal: "story", "notion", or "intent"
        cycle_boredom: Calculated cycle boredom rate (0-1)
        cycle_level: Calculated cycle level (0-500)
        interaction_user_level: Current interaction user level
        session_mood: Session mood type
        db_pool: Database connection pool
        fallback_cycle_level: If set and a notion or intent cycle falls back to
            story, the story cycle runs at this level instead of cycle_level /
            interaction_user_level.

    Returns:
        Dict with cycle_id, subtopic_id, ordered_interactions, first_interaction_id,
        and the effective cycle_goal / cycle_level

    Raises:
        InsufficientInteractionsError: If the STORY search cannot find ≥7
            interactions. A notion cycle with no buildable step plan, or an
            intent cycle with no buildable pack plan, falls back to a story
            cycle instead of raising (see below); only the story search's own
            failure propagates.
    """
    
    logger.info(f"""
    🔄 Starting Cycle {cycle_number}:
    - Session: {session_id}
    - Goal: {cycle_goal}
    - Level: {cycle_level}
    - Boredom: {cycle_boredom:.2f}
    """)
    
    # Find interactions (goal-branched).
    # The notion that drives the cycle (notion cycles only); persisted on the
    # cycle so the runtime curator can filter on the SAME notion.
    target_notion_id = None
    interactions = None
    ordered_ids = None
    subtopic_id = None
    notion_step_pool = None  # JSON text; notion cycles only, NULL otherwise
    intent_pool = None       # JSON text; intent cycles only, NULL otherwise
    story_pool = None        # JSON text; engine-built story cycles only, NULL otherwise

    # Both fallbacks below run BEFORE the session_cycle INSERT, so a fallen-back
    # row records cycle_goal='story', target_notion_id=NULL, intent_pool=NULL, and
    # resolve_mode_and_purpose sees 'story'. A story cycle (direct or fallen
    # back) is built by the story engine; the LEGACY story search runs only if
    # that yields nothing, and is NOT wrapped: if it fails too, it raises
    # exactly as before.

    # NOTION: built from notion steps on ONE connection. The plan is already
    # ordered, so select_cycle_interactions is skipped for this path.
    # No plan (or any build error) → fall back to a STORY cycle.
    if cycle_goal == "notion":
        try:
            async with db_pool.acquire() as conn:
                notion_plan = await build_notion_cycle(
                    conn, user_id=context.user_id, cycle_level=interaction_user_level, slots=7)
                if notion_plan is not None:
                    subtopic_id = await conn.fetchval(
                        "SELECT subtopic_id FROM brain_interaction WHERE id = $1",
                        notion_plan["ordered_ids"][0])
        except Exception:
            logger.error(
                f"Cycle {cycle_number} 'notion' step build raised (user={context.user_id}, "
                f"session={session_id}, cycle_number={cycle_number})",
                exc_info=True,
            )
            notion_plan = None
            subtopic_id = None
        if notion_plan is None:
            logger.warning(
                f"Cycle {cycle_number} 'notion' step build found no plan — decided goal "
                f"'notion' replaced by 'story' (rule=cycle_goal_fallback, user={context.user_id}, session={session_id}, "
                f"cycle_number={cycle_number}, level={interaction_user_level})"
            )
            cycle_goal = "story"
            if fallback_cycle_level is not None:
                cycle_level = fallback_cycle_level
                interaction_user_level = fallback_cycle_level
                logger.info(f"Cycle {cycle_number} level: {cycle_level} (rule=notion_fallback_dynamic)")
        else:
            ordered_ids = notion_plan["ordered_ids"]
            target_notion_id = notion_plan["notion_id"]
            notion_step_pool = json.dumps(notion_plan["notion_step_pool"])

    # INTENT: built from one intent pack on ONE connection (Intent Vocab spec §6).
    # Same pattern as notion: the plan is already ordered, so
    # select_cycle_interactions is skipped. No plan (or any build error) → STORY.
    # (The old find_best_intent_interactions_with_fallback is no longer called.)
    elif cycle_goal == "intent":
        try:
            async with db_pool.acquire() as conn:
                intent_plan = await build_intent_cycle(
                    conn, user_id=context.user_id,
                    session_level=interaction_user_level, slots=7)
                if intent_plan is not None:
                    subtopic_id = await conn.fetchval(
                        "SELECT subtopic_id FROM brain_interaction WHERE id = $1",
                        intent_plan[0][0])
        except Exception:
            logger.error(
                f"Cycle {cycle_number} 'intent' pack build raised (user={context.user_id}, "
                f"session={session_id}, cycle_number={cycle_number})",
                exc_info=True,
            )
            intent_plan = None
            subtopic_id = None
        if intent_plan is None:
            logger.warning(
                f"Cycle {cycle_number} 'intent' pack build found no plan — decided goal "
                f"'intent' replaced by 'story' (rule=cycle_goal_fallback, user={context.user_id}, session={session_id}, "
                f"cycle_number={cycle_number}, level={interaction_user_level})"
            )
            cycle_goal = "story"
            if fallback_cycle_level is not None:
                cycle_level = fallback_cycle_level
                interaction_user_level = fallback_cycle_level
                logger.info(f"Cycle {cycle_number} level: {cycle_level} (rule=intent_fallback_dynamic)")
        else:
            ordered_ids, pool = intent_plan
            intent_pool = json.dumps(pool)

    # STORY (Story Cycle spec §3): built by the story engine on ONE connection,
    # also for a notion/intent cycle that fell back to story above. The plan is
    # already ordered (select_cycle_interactions skipped). No plan (only when
    # no live subtopic has a single playable interaction) or ANY error → the
    # LEGACY story search below, exactly as before.
    if ordered_ids is None and cycle_goal == "story":
        story_plan = None
        try:
            async with db_pool.acquire() as conn:
                story_plan = await build_story_cycle(
                    conn, user_id=context.user_id, level=interaction_user_level, slots=7)
        except Exception:
            logger.error(
                f"Cycle {cycle_number} 'story' engine build raised (user={context.user_id}, "
                f"session={session_id}, cycle_number={cycle_number}) — using legacy story search",
                exc_info=True,
            )
            story_plan = None
        if story_plan is not None and len(story_plan[0]) == 7:
            ordered_ids, pool = story_plan
            subtopic_id = pool["subtopic_id"]
            story_pool = json.dumps(pool, default=str)
        else:
            if story_plan is not None:
                logger.error(f"Cycle {cycle_number} 'story' engine returned "
                             f"{len(story_plan[0])} ids — using legacy story search")
            else:
                logger.warning(
                    f"Cycle {cycle_number} 'story' engine found no plan — using legacy story "
                    f"search (user={context.user_id}, session={session_id}, "
                    f"level={interaction_user_level})")

    if ordered_ids is None and interactions is None:
        interactions = await find_best_subtopic_with_fallback(
            db_pool=db_pool,
            interaction_user_level=interaction_user_level,
            cycle_boredom=cycle_boredom,
            session_mood=session_mood,
            context=context,
            cycle_goal=cycle_goal
        )
    
    cycle_id = generate_id("CYCLE")

    if ordered_ids is None:
        subtopic_id = interactions[0].subtopic_id
        # Select ordered sequence of 7 interactions
        ordered_ids = await select_cycle_interactions(
            interactions=interactions,
            cycle_level=cycle_level,
            cycle_boredom=cycle_boredom,
            cycle_goal=cycle_goal
        )

    # Save cycle to database (ordered_ids persisted as candidate_pool_ids
    # so advance_to_next_interaction can read them back later).
    # UNIQUE (session_id, cycle_number): a concurrent request already opened
    # this cycle → return that cycle instead of failing (no new rows).
    try:
        await db_pool.execute("""
            INSERT INTO session_cycle (
                id, session_id, cycle_number, subtopic_id,
                status, started_at, cycle_level, cycle_boredom, cycle_goal,
                candidate_pool_ids, target_notion_id, notion_step_pool, intent_pool, story_pool
            ) VALUES ($1, $2, $3, $4, 'active', NOW(), $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb, $12::jsonb)
        """, cycle_id, session_id, cycle_number, subtopic_id,
            cycle_level, cycle_boredom, cycle_goal, ordered_ids, target_notion_id,
            notion_step_pool, intent_pool, story_pool)
    except asyncpg.exceptions.UniqueViolationError as e:
        logger.warning(
            f"Cycle {cycle_number} already exists for session {session_id} "
            f"(constraint={getattr(e, 'constraint_name', None)}) — returning the existing cycle")
        existing = await load_existing_cycle(db_pool, session_id, cycle_number, wait_for_interaction=True)
        if existing is None:
            raise
        return existing
    
    # Save first interaction as active
    first_interaction_id = generate_id("INT")
    answer_mode, button_purpose = await resolve_mode_and_purpose(
        db_pool, context.user_id, cycle_goal, brain_interaction_id=ordered_ids[0])
    await db_pool.execute("""
        INSERT INTO session_interaction (
            id, session_id, cycle_id, brain_interaction_id,
            interaction_number, status, started_at, answer_mode, button_purpose
        ) VALUES ($1, $2, $3, $4, 1, 'active', NOW(), $5, $6)
    """, first_interaction_id, session_id, cycle_id, ordered_ids[0],
        answer_mode, button_purpose)

    # Cycle-1 backfill (NULL-marker notion model): the carry-forward / seed wrote this
    # session's notion rows with session_id NULL at session start (session_id did not
    # exist yet). Now that cycle 1 confirms the session is live, stamp those NULL rows
    # with the real session_id so they become this session's permanent history — which
    # next session's carry-forward reads as the "previous session". Runs once per session.
    if cycle_number == 1:
        backfilled = await db_pool.execute("""
            UPDATE session_notion
            SET session_id = $1, updated_at = NOW()
            WHERE user_id = $2 AND session_id IS NULL
        """, session_id, context.user_id)
        logger.info(f"Cycle-1 notion backfill: stamped NULL-session rows with {session_id} for user {context.user_id} ({backfilled})")

    logger.info(f"✅ Cycle {cycle_number} started successfully")
    
    return {
        "cycle_id": cycle_id,
        "subtopic_id": subtopic_id,
        "ordered_interactions": ordered_ids,
        "first_interaction_id": first_interaction_id,
        # The interaction the client should play now (= ordered_ids[0] for a
        # new cycle; the CURRENT one for an existing cycle, see load_existing_cycle).
        "first_brain_interaction_id": ordered_ids[0],
        "cycle_number": cycle_number,
        "cycle_boredom": cycle_boredom,
        "total_interactions": len(ordered_ids),
        "answer_mode": answer_mode,
        "button_purpose": button_purpose,
        "target_notion_id": target_notion_id,
        # The EFFECTIVE goal — 'story' if a notion/intent search fell back above.
        # Callers must report this, not the goal they passed in.
        "cycle_goal": cycle_goal,
        # The EFFECTIVE level — fallback_cycle_level if a notion/intent cycle fell back.
        "cycle_level": cycle_level,
    }


async def load_existing_cycle(
    db_pool: asyncpg.Pool,
    session_id: str,
    cycle_number: int,
    wait_for_interaction: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    An already-opened cycle in the SAME shape as start_new_cycle's return,
    built from session_cycle + its CURRENT session_interaction (highest
    interaction_number). Creates nothing. None if the cycle doesn't exist or
    has no interaction yet. wait_for_interaction: briefly poll (≤ ~1 s) for
    the interaction row — used right after losing the INSERT race, when the
    winner may not have inserted interaction 1 yet.
    """
    attempts = 6 if wait_for_interaction else 1
    for attempt in range(attempts):
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT sc.id AS cycle_id, sc.cycle_number, sc.subtopic_id, sc.cycle_goal,
                       sc.cycle_level, sc.cycle_boredom, sc.target_notion_id,
                       sc.candidate_pool_ids::text[] AS candidate_pool_ids,
                       si.id AS interaction_id, si.brain_interaction_id,
                       si.answer_mode, si.button_purpose
                FROM session_cycle sc
                LEFT JOIN LATERAL (
                    SELECT id, brain_interaction_id, answer_mode, button_purpose
                    FROM session_interaction
                    WHERE cycle_id = sc.id
                    ORDER BY interaction_number DESC
                    LIMIT 1
                ) si ON TRUE
                WHERE sc.session_id = $1 AND sc.cycle_number = $2
                ORDER BY sc.started_at DESC NULLS LAST
                LIMIT 1
            """, session_id, cycle_number)
        if row is None:
            return None
        if row["interaction_id"] is not None:
            pool = list(row["candidate_pool_ids"] or [])
            return {
                "cycle_id": row["cycle_id"],
                "subtopic_id": row["subtopic_id"],
                "ordered_interactions": pool,
                "first_interaction_id": row["interaction_id"],
                "first_brain_interaction_id": row["brain_interaction_id"],
                "cycle_number": row["cycle_number"],
                "cycle_boredom": float(row["cycle_boredom"] or 0),
                "total_interactions": len(pool) or 7,
                "answer_mode": row["answer_mode"],
                "button_purpose": row["button_purpose"],
                "target_notion_id": row["target_notion_id"],
                "cycle_goal": row["cycle_goal"],
                "cycle_level": row["cycle_level"],
                "existing": True,
            }
        if attempt + 1 < attempts:
            await asyncio.sleep(0.2)
    logger.error(f"load_existing_cycle: cycle {cycle_number} of session {session_id} "
                 f"exists but has no session_interaction")
    return None


async def advance_to_next_interaction(
    cycle_id: str,
    session_id: str,
    current_interaction_number: int,
    ordered_interaction_ids: List[str],
    db_pool: asyncpg.Pool,
    answer_mode: str = None,
    button_purpose: str = None
) -> Dict[str, Any]:
    """
    Advance to the next interaction in the cycle
    
    Args:
        cycle_id: Current cycle ID
        session_id: Current session ID
        current_interaction_number: Just completed interaction number (1-7)
        ordered_interaction_ids: Pre-selected ordered list of 7 interaction IDs
        db_pool: Database connection pool
    
    Returns:
        Dict with next_interaction_id and interaction_number, or cycle_complete flag
    """
    
    next_number = current_interaction_number + 1
    
    if next_number > 7:
        # Cycle is complete
        logger.info(f"Cycle {cycle_id} complete - all 7 interactions finished")
        return {
            "cycle_complete": True,
            "cycle_id": cycle_id
        }
    
    # Get next interaction ID from ordered list
    next_brain_interaction_id = ordered_interaction_ids[next_number - 1]
    
    # Create next interaction record
    next_interaction_id = generate_id("INT")
    
    await db_pool.execute("""
        INSERT INTO session_interaction (
            id, session_id, cycle_id, brain_interaction_id,
            interaction_number, status, started_at, answer_mode, button_purpose
        ) VALUES ($1, $2, $3, $4, $5, 'active', NOW(), $6, $7)
    """, next_interaction_id, session_id, cycle_id,
        next_brain_interaction_id, next_number, answer_mode, button_purpose)
    
    logger.info(f"Advanced to interaction {next_number}/7 in cycle {cycle_id}")
    
    return {
        "cycle_complete": False,
        "next_interaction_id": next_interaction_id,
        "brain_interaction_id": next_brain_interaction_id,
        "interaction_number": next_number
    }

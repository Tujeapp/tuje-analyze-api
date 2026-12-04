# ============================================================================
# cycle_manager/cycle_calculations.py - Cycle Level and Boredom Calculations
# ============================================================================

import asyncpg
import logging
from typing import Optional

from cycle_goal.rules import decide_cycle_goal
from cycle_goal.signals import load_signals

logger = logging.getLogger(__name__)

# Values user_behavior.force_cycle_goal may take (testing override).
FORCEABLE_CYCLE_GOALS = ("intent", "story", "notion")


async def calculate_cycle_level(
    session_id: str,
    cycle_number: int,
    user_level: int,
    db_pool: asyncpg.Pool
) -> int:
    """
    Calculate the cycle level based on session/cycle history
    
    This is a simplified version - full implementation would follow
    the detailed logic from "Details of logic of session"
    
    Args:
        session_id: Current session ID
        cycle_number: Cycle number (1-7)
        user_level: Current user level
        db_pool: Database connection pool
    
    Returns:
        Cycle level (0-500, in increments of 50)
    """
    
    async with db_pool.acquire() as conn:
        if cycle_number == 1:
            # First cycle: base on last session data
            last_session = await conn.fetchrow("""
                SELECT session_level, session_level_direction, session_score
                FROM session
                WHERE user_id = (SELECT user_id FROM session WHERE id = $1)
                AND id != $1
                AND status = 'completed'
                ORDER BY completed_at DESC
                LIMIT 1
            """, session_id)
            
            if not last_session:
                # No previous session, use user level (floored to the level minimum of 50)
                return max(50, user_level)
            
            # Apply adjustment based on last session performance
            # (Simplified - full logic would check streak7, last session rate, etc.)
            adjustment = 0
            
            if last_session['session_level_direction'] == 'up':
                adjustment = 50
            elif last_session['session_level_direction'] == 'down':
                adjustment = -50
            
            new_level = last_session['session_level'] + adjustment
            new_level = max(50, min(500, new_level))  # Clamp to 50-500 (50 is the floor)
            new_level = round(new_level / 50) * 50   # Round to nearest 50
            
            logger.debug(f"First cycle level: {new_level} (from last session: {last_session['session_level']})")
            return new_level
        
        else:
            # Not first cycle: base on last cycle in current session
            last_cycle = await conn.fetchrow("""
                SELECT cycle_level, cycle_score, completed_interactions
                FROM session_cycle
                WHERE session_id = $1
                AND cycle_number = $2
                AND status = 'completed'
            """, session_id, cycle_number - 1)
            
            if not last_cycle:
                return max(50, user_level)
            
            # Calculate cycle rate
            cycle_rate = last_cycle['cycle_score'] / 700.0 if last_cycle['completed_interactions'] == 7 else 0
            
            # Adjust level based on performance
            adjustment = 0
            
            if cycle_rate >= 0.8:
                adjustment = 50  # Good performance, increase level
            elif cycle_rate < 0.6:
                adjustment = -50  # Poor performance, decrease level
            # else: stay at same level
            
            new_level = last_cycle['cycle_level'] + adjustment
            new_level = max(50, min(500, new_level))  # Clamp to 50-500 (50 is the floor)
            new_level = round(new_level / 50) * 50   # Round to nearest 50
            
            logger.debug(f"Cycle {cycle_number} level: {new_level} (from cycle {cycle_number-1}: {last_cycle['cycle_level']}, rate: {cycle_rate:.2f})")
            return new_level


async def calculate_cycle_boredom(
    session_id: str,
    cycle_number: int,
    session_boredom: float,
    db_pool: asyncpg.Pool
) -> float:
    """
    Calculate cycle boredom rate
    
    Args:
        session_id: Current session ID
        cycle_number: Cycle number (1-7)
        session_boredom: Session-level boredom rate
        db_pool: Database connection pool
    
    Returns:
        Cycle boredom rate (0.0 - 1.0)
    """
    
    if cycle_number == 1:
        # First cycle: use session boredom
        logger.debug(f"First cycle boredom: {session_boredom:.2f} (from session)")
        return session_boredom
    
    async with db_pool.acquire() as conn:
        # Get last cycle data
        last_cycle = await conn.fetchrow("""
            SELECT cycle_boredom, cycle_score, completed_interactions
            FROM session_cycle
            WHERE session_id = $1
            AND cycle_number = $2
            AND status = 'completed'
        """, session_id, cycle_number - 1)
        
        if not last_cycle:
            return session_boredom
        
        # Calculate last cycle rate
        last_cycle_rate = last_cycle['cycle_score'] / 700.0 if last_cycle['completed_interactions'] == 7 else 0
        
        # Adjust boredom based on performance
        # Low performance = increase boredom (needs more variety)
        # High performance = decrease boredom (content is engaging)
        
        if last_cycle_rate < 0.4:
            coefficient = 1.5  # Struggling badly, increase boredom significantly
        elif last_cycle_rate < 0.6:
            coefficient = 1.25  # Struggling, increase boredom
        elif last_cycle_rate < 0.8:
            coefficient = 1.0  # Moderate, keep same boredom
        else:
            coefficient = 0.75  # Doing well, decrease boredom
        
        new_boredom = float(last_cycle['cycle_boredom']) * coefficient
        new_boredom = round(max(0.0, min(1.0, new_boredom)), 2)  # Clamp to 0.0-1.0
        
        logger.debug(f"Cycle {cycle_number} boredom: {new_boredom:.2f} (from {last_cycle['cycle_boredom']:.2f}, rate: {last_cycle_rate:.2f}, coef: {coefficient})")
        return new_boredom


async def calculate_cycle_goal(
    session_id: str,
    cycle_number: int,
    db_pool: asyncpg.Pool
) -> str:
    """
    Decide the cycle goal ('story' | 'notion' | 'intent') from the user's data
    (Cycle Goal Decision spec §2: cycle_goal.signals.load_signals →
    cycle_goal.rules.decide_cycle_goal). One log line per decision names the
    rule. Any failure in loading or deciding falls back to the legacy rules
    (_legacy_cycle_goal) so a cycle always starts.
    """
    try:
        async with db_pool.acquire() as conn:
            signals = await load_signals(conn, session_id, cycle_number)
        decision = decide_cycle_goal(signals)
    except Exception:
        logger.error(f"cycle_goal: decision failed for session={session_id} "
                     f"cycle={cycle_number} — using legacy rules", exc_info=True)
        return await _legacy_cycle_goal(session_id, cycle_number, db_pool)

    logger.info(
        f"cycle_goal: user={signals.user_id} session={session_id} cycle={cycle_number} "
        f"goal={decision.goal} rule={decision.rule} reasons={decision.reasons} "
        f"mood={signals.mood} level={signals.session_level}"
    )
    return decision.goal


async def _legacy_cycle_goal(
    session_id: str,
    cycle_number: int,
    db_pool: asyncpg.Pool
) -> str:
    """
    FALLBACK ONLY (calculate_cycle_goal's except path): the pre-G4 rules.

    Intro phase (checked first): a bucket-0 user (brain_user.initial_level_bucket
    = 0) with a pending initial notion gets "notion". Pending = live, type
    'initial notion', at least one live step (brain_notion_step.notion_id),
    not yet 'owned'.

    Per TuJe_Session_RampUp_and_Cycle_Goal_Logic.md §4: the first regular
    session (session_rank = 1) forces all three cycles to "story" — the
    intent/notion goals require history that does not yet exist on the
    first regular session. Exception: a level-0 first session
    (session.session_level = 0) runs "notion" for every cycle — notion steps
    need no history (a notion cycle that can't build falls back to story in
    start_new_cycle). Cycle-goal selection (per §6) begins from the second
    regular session.

    For session_rank >= 2, falls through to the rotation pattern. (The full
    boredom-band cycle-goal algorithm per §6 is deferred to a later chunk
    — this rotation is a placeholder for now.)
    """
    # First-regular-session override.
    async with db_pool.acquire() as conn:
        session_row = await conn.fetchrow(
            "SELECT session_rank, user_id, session_level FROM session WHERE id = $1",
            session_id,
        )
        session_rank = session_row["session_rank"] if session_row else None
        user_id = session_row["user_id"] if session_row else None
        session_level = session_row["session_level"] if session_row else None

        # Testing override (Intent Vocab spec §6.5): user_behavior.force_cycle_goal
        # wins over every rule below, including the old session_intents gate.
        # NULL (all production users) → normal rules.
        # A failed read (e.g. column missing) must never block cycle start for
        # everyone: log and fall through to the normal rules. No transaction is
        # open on this connection, so the error doesn't poison the next query.
        forced = None
        if user_id is not None:
            try:
                forced = await conn.fetchval(
                    "SELECT force_cycle_goal FROM user_behavior WHERE user_id = $1", user_id)
            except Exception as e:
                logger.warning(f"Cycle {cycle_number}: force_cycle_goal read failed for "
                               f"user {user_id} ({e}) — normal rules apply")
        forced = (forced or "").strip().lower() or None
        if forced in FORCEABLE_CYCLE_GOALS:
            logger.info(f"Cycle {cycle_number} goal: {forced} (rule=forced, user={user_id})")
            return forced
        if forced is not None:
            logger.warning(f"Cycle {cycle_number}: ignoring unknown force_cycle_goal "
                           f"{forced!r} for user {user_id}")

        # Two params, same value: brain_user.id and user_notion_progress.user_id
        # may not share a column type, and one $n can only have one type.
        intro_pending = None
        if user_id is not None:
            intro_pending = await conn.fetchval("""
                SELECT bu.initial_level_bucket = 0 AND EXISTS (
                    SELECT 1 FROM brain_notion bn
                    WHERE bn.live = TRUE
                      AND lower(trim(bn.type)) = 'initial notion'
                      AND EXISTS (
                          SELECT 1 FROM brain_notion_step st
                          WHERE st.live = TRUE
                            AND st.notion_id = bn.id::text
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM user_notion_progress unp
                          WHERE unp.user_id = $2
                            AND unp.notion_id = bn.id
                            AND unp.state = 'owned'
                      )
                )
                FROM brain_user bu
                WHERE bu.id = $1
            """, str(user_id), str(user_id))

    if intro_pending:
        logger.info(f"Cycle {cycle_number} goal: notion (rule=intro_phase, user={user_id})")
        return "notion"

    if session_rank == 1:
        if session_level == 0:
            logger.info(f"Cycle {cycle_number} goal: notion (rule=first_session_level0)")
            return "notion"
        logger.info(f"Cycle {cycle_number} goal: story (rule=first_session)")
        return "story"

    # §6 empty-intent exception: if the user has no tracked intents yet,
    # "intent" cannot be a cycle goal — choose only story/notion.
    # (session_intents is populated as the user completes intent-carrying
    # interactions; a brand-new or long-inactive user has none.)
    async with db_pool.acquire() as conn:
        intent_count = await conn.fetchval(
            "SELECT COUNT(*) FROM session_intents WHERE user_id = $1",
            user_id,
        )
    intents_available = (intent_count or 0) > 0

    # Rotation pattern for session_rank >= 2 (placeholder; full algorithm
    # in §6 of the ramp-up doc is deferred).
    rotation_pattern = {
        1: "story",
        2: "notion",
        3: "story",
        4: "intent",
        5: "story",
        6: "notion",
        7: "story",
    }
    goal = rotation_pattern.get(cycle_number, "story")
    if goal == "intent" and not intents_available:
        logger.debug(
            f"Cycle {cycle_number}: rotation said 'intent' but session_intents is "
            f"empty for user {user_id} → falling back to 'story' (§6 exception)."
        )
        goal = "story"
    logger.info(f"Cycle {cycle_number} goal: {goal} (rule=rotation, session_rank={session_rank})")
    return goal


def resolve_cycle_level(
    cycle_goal: str,
    cycle_number: int,
    dynamic_level: int,
    session_level: Optional[int],
) -> int:
    """
    The level a cycle actually runs at: notion and intent cycles use the user's
    level (session_level, NULL = 0); story keeps the dynamic cycle level. A
    notion/intent cycle that falls back to story switches to the dynamic level
    via start_new_cycle's fallback_cycle_level.
    """
    if cycle_goal in ("notion", "intent"):
        level = session_level if session_level is not None else 0
        rule = f"{cycle_goal}_user_level"
    else:
        level = dynamic_level
        rule = "dynamic"
    logger.info(f"Cycle {cycle_number} level: {level} (rule={rule})")
    return level


async def calculate_interaction_user_level(
    cycle_id: str,
    interaction_number: int,
    cycle_level: int,
    db_pool: asyncpg.Pool
) -> int:
    """
    Calculate interaction user level (adaptive during cycle)
    
    Args:
        cycle_id: Current cycle ID
        interaction_number: Current interaction number (1-7)
        cycle_level: Cycle level
        db_pool: Database connection pool
    
    Returns:
        Interaction user level (0-500)
    """
    
    if interaction_number == 1:
        # First interaction: use cycle level
        return cycle_level
    
    async with db_pool.acquire() as conn:
        # Get last interaction data
        last_interaction = await conn.fetchrow("""
            SELECT interaction_score
            FROM session_interaction
            WHERE cycle_id = $1
            AND interaction_number = $2
            AND status = 'completed'
        """, cycle_id, interaction_number - 1)
        
        if not last_interaction:
            return cycle_level
        
        # Get cycle stats so far
        cycle_stats = await conn.fetchrow("""
            SELECT 
                COUNT(*) as completed_count,
                AVG(interaction_score) as avg_score
            FROM session_interaction
            WHERE cycle_id = $1
            AND status = 'completed'
        """, cycle_id)
        
        completed_count = cycle_stats['completed_count'] or 0
        cycle_rate = (cycle_stats['avg_score'] or 0) / 100.0
        
        # Only adjust after at least 3 interactions
        if completed_count < 3:
            return cycle_level
        
        last_score = last_interaction['interaction_score']
        
        # Adjustment logic
        adjustment = 0
        
        # Increase level if performing well
        if cycle_rate >= 0.8 and last_score >= 80:
            adjustment = 50
        
        # Decrease level if struggling
        elif cycle_rate < 0.8 and last_score < 60:
            adjustment = -50
        
        # Decrease if doing "okay" but level seems too high
        elif 0.6 <= cycle_rate < 0.8 and 60 <= last_score < 80:
            adjustment = -50
        
        new_level = cycle_level + adjustment
        new_level = max(0, min(500, new_level))
        new_level = round(new_level / 50) * 50
        
        if adjustment != 0:
            logger.debug(f"Interaction {interaction_number} level adjusted: {cycle_level} → {new_level}")
        
        return new_level

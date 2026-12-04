# ============================================================================
# cycle_goal/signals.py - Everything decide_cycle_goal needs, loaded in batch
# ============================================================================
# Cycle Goal Decision spec §5 (step G2). load_signals runs 6 queries on ONE
# connection and writes nothing. The dataclasses are pure (no asyncpg import)
# so rules/tests can use them without a DB.
# ============================================================================

import json
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

MISTAKE_WINDOW_DAYS = 7


@dataclass(frozen=True)
class CycleInfo:
    """One completed cycle of the user."""
    goal: Optional[str]
    cycle_score: Optional[float] = None
    completed_interactions: Optional[int] = None
    relax_step: Optional[int] = None      # story_pool.step; None = not a story-engine cycle


@dataclass(frozen=True)
class StoryCycleInfo:
    """The user's last completed story cycle."""
    relax_step: Optional[int] = None      # None = legacy-built (no story_pool)
    not_understood: int = 0               # Σ cardinality(not_understood_vocab_ids)
    button_switches: int = 0              # planned voice, final answer by buttons
    is_latest: bool = False               # it is the user's most recent completed cycle

    @property
    def help_count(self) -> int:
        return self.not_understood + self.button_switches


@dataclass
class Signals:
    session_id: Optional[str] = None
    cycle_number: int = 1
    user_id: Optional[str] = None
    forced: Optional[str] = None                   # user_behavior.force_cycle_goal (raw)
    session_rank: Optional[int] = None
    session_level: Optional[int] = None
    mood: Optional[str] = None                     # session.session_mood
    initial_level_bucket: Optional[int] = None
    initial_pending: bool = False                  # a live initial notion with live steps not owned
    story_since_initial_owned: Optional[bool] = None  # None = no initial notion owned yet
    learning_count: int = 0                        # user_notion_progress discovered (not owned)
    last_cycles: List[CycleInfo] = field(default_factory=list)  # newest first, ≤ 2
    session_goals: List[str] = field(default_factory=list)      # earlier cycles of this session
    last_story: Optional[StoryCycleInfo] = None
    # Answer-linked mistakes of final answers, last 7 days: mistake -> answer
    # times (epoch seconds, ascending). Rule 4 counts only those after
    # last_notion_started_at; rule 8 uses all of them.
    mistake_times: Dict[str, List[float]] = field(default_factory=dict)
    mistake_notions: Dict[str, List[str]] = field(default_factory=dict)  # mistake -> notions
    days_away: Optional[float] = None              # since the last completed session (not this one)
    last_notion_started_at: Optional[float] = None  # epoch s of the user's latest notion cycle start


def _relax_step(story_pool) -> Optional[int]:
    if story_pool is None:
        return None
    if isinstance(story_pool, (str, bytes)):
        try:
            story_pool = json.loads(story_pool)
        except ValueError:
            return None
    step = story_pool.get("step") if isinstance(story_pool, dict) else None
    return int(step) if step is not None else None


async def load_signals(conn, session_id: str, cycle_number: int) -> Signals:
    s = Signals(session_id=session_id, cycle_number=int(cycle_number))

    # 1) Session, user, mood, level, bucket, days away, earlier goals of this session.
    row = await conn.fetchrow("""
        SELECT s.user_id, s.session_rank, s.session_level, s.session_mood,
               (SELECT bu.initial_level_bucket FROM brain_user bu
                 WHERE bu.id::text = s.user_id::text) AS initial_level_bucket,
               (SELECT EXTRACT(EPOCH FROM (NOW() - MAX(p.completed_at))) / 86400.0
                  FROM session p
                 WHERE p.user_id = s.user_id AND p.id <> s.id
                   AND p.status = 'completed') AS days_away,
               (SELECT array_agg(c.cycle_goal ORDER BY c.cycle_number)
                  FROM session_cycle c
                 WHERE c.session_id = s.id AND c.cycle_number < $2) AS session_goals
        FROM session s
        WHERE s.id = $1
    """, session_id, s.cycle_number)
    if row is None:
        # Empty signals would read as "no learning notion" → notion; let the
        # caller's fail-safe (legacy rules) handle a missing session instead.
        raise LookupError(f"load_signals: session {session_id} not found")
    s.user_id = row["user_id"]
    s.session_rank = row["session_rank"]
    s.session_level = row["session_level"]
    s.mood = row["session_mood"]
    s.initial_level_bucket = row["initial_level_bucket"]
    s.days_away = float(row["days_away"]) if row["days_away"] is not None else None
    s.session_goals = [g for g in (row["session_goals"] or []) if g]
    uid = str(s.user_id)

    # 2) Forced goal — in a savepoint: a missing column must not poison the rest.
    try:
        async with conn.transaction():
            s.forced = await conn.fetchval(
                "SELECT force_cycle_goal FROM user_behavior WHERE user_id = $1", uid)
    except Exception as e:
        logger.warning(f"load_signals: force_cycle_goal read failed for {uid} ({e})")

    # 3) Initial notions pending, story since the last initial owned, learning
    #    count, start of the user's last notion cycle.
    n = await conn.fetchrow("""
        WITH init AS (
            SELECT bn.id
            FROM brain_notion bn
            WHERE bn.live = TRUE
              AND lower(trim(bn.type)) = 'initial notion'
              AND EXISTS (SELECT 1 FROM brain_notion_step st
                          WHERE st.live = TRUE AND st.notion_id = bn.id::text)
        ), owned_at AS (
            SELECT MAX(unp.discovered_at) AS at
            FROM user_notion_progress unp
            JOIN brain_notion bn ON bn.id = unp.notion_id
            WHERE unp.user_id = $1 AND unp.state = 'owned'
              AND lower(trim(bn.type)) = 'initial notion'
        )
        SELECT
          EXISTS (SELECT 1 FROM init
                  WHERE NOT EXISTS (SELECT 1 FROM user_notion_progress unp
                                    WHERE unp.user_id = $1
                                      AND unp.notion_id = init.id
                                      AND unp.state = 'owned')) AS initial_pending,
          (SELECT at FROM owned_at) AS last_initial_owned_at,
          EXISTS (SELECT 1 FROM session_cycle sc
                  JOIN session ss ON ss.id = sc.session_id
                  WHERE ss.user_id = $2 AND sc.cycle_goal = 'story'
                    AND sc.started_at > (SELECT at FROM owned_at)) AS story_since,
          (SELECT COUNT(*) FROM user_notion_progress unp
           WHERE unp.user_id = $1 AND unp.state = 'discovered') AS learning_count,
          (SELECT EXTRACT(EPOCH FROM MAX(sc.started_at)::timestamptz)
             FROM session_cycle sc
             JOIN session ss ON ss.id = sc.session_id
            WHERE ss.user_id = $2 AND sc.cycle_goal = 'notion') AS last_notion_started_at
    """, uid, uid)  # two params: user_notion_progress / session user_id types may differ
    s.initial_pending = bool(n["initial_pending"])
    s.story_since_initial_owned = (None if n["last_initial_owned_at"] is None
                                   else bool(n["story_since"]))
    s.learning_count = int(n["learning_count"] or 0)
    s.last_notion_started_at = (float(n["last_notion_started_at"])
                                if n["last_notion_started_at"] is not None else None)

    # 4) The user's last 2 completed cycles (any session).
    rows = await conn.fetch("""
        SELECT sc.id, sc.cycle_goal, sc.cycle_score, sc.completed_interactions, sc.story_pool
        FROM session_cycle sc
        JOIN session ss ON ss.id = sc.session_id
        WHERE ss.user_id = $1 AND sc.status = 'completed'
        ORDER BY sc.completed_at DESC NULLS LAST
        LIMIT 2
    """, uid)
    s.last_cycles = [CycleInfo(r["cycle_goal"],
                               float(r["cycle_score"]) if r["cycle_score"] is not None else None,
                               r["completed_interactions"], _relax_step(r["story_pool"]))
                     for r in rows]
    latest_id = rows[0]["id"] if rows else None

    # 5) Last completed story cycle: relaxation step + help counts.
    st = await conn.fetchrow("""
        WITH c AS (
            SELECT sc.id, sc.story_pool
            FROM session_cycle sc
            JOIN session ss ON ss.id = sc.session_id
            WHERE ss.user_id = $1 AND sc.status = 'completed'
              AND sc.cycle_goal = 'story'
            ORDER BY sc.completed_at DESC NULLS LAST
            LIMIT 1
        )
        SELECT c.id, c.story_pool,
               (SELECT COALESCE(SUM(cardinality(si.not_understood_vocab_ids)), 0)
                  FROM session_interaction si WHERE si.cycle_id = c.id) AS not_understood,
               (SELECT COUNT(*)
                  FROM session_interaction si
                  JOIN session_answer sa ON sa.id = si.final_answer_id
                 WHERE si.cycle_id = c.id AND si.answer_mode = 'voice'
                   AND sa.answer_mode_used = 'multipleButtons') AS button_switches
        FROM c
    """, uid)
    if st is not None:
        s.last_story = StoryCycleInfo(
            relax_step=_relax_step(st["story_pool"]),
            not_understood=int(st["not_understood"] or 0),
            button_switches=int(st["button_switches"] or 0),
            is_latest=(st["id"] == latest_id))

    # 6) Answer-linked mistakes of final answers (last 7 days) → notions.
    rows = await conn.fetch("""
        WITH m AS (
            -- ::timestamptz: same instant scale as last_notion_started_at
            -- whatever the column types.
            SELECT mid,
                   array_agg(EXTRACT(EPOCH FROM sa.created_at::timestamptz)::float8
                             ORDER BY sa.created_at) AS times
            FROM session_answer sa
            JOIN session_interaction si ON si.id = sa.interaction_id
            JOIN brain_interaction_answer bia
              ON bia.interaction_id = si.brain_interaction_id
             AND bia.answer_id = COALESCE(sa.selected_answer_id, sa.matched_answer_id)
            CROSS JOIN LATERAL unnest(bia.mistake_ids::text[]) AS u(mid)
            WHERE sa.user_id = $1 AND sa.is_final_answer
              AND sa.created_at > NOW() - make_interval(days => $2)
            GROUP BY mid
        )
        SELECT m.mid, m.times,
               (SELECT array_agg(bn.id::text ORDER BY bn.id)
                  FROM brain_notion bn
                 WHERE bn.live = TRUE AND bn.mistake_ids::text[] @> ARRAY[m.mid]) AS notion_ids
        FROM m
    """, uid, MISTAKE_WINDOW_DAYS)
    s.mistake_times = {r["mid"]: [float(t) for t in (r["times"] or [])] for r in rows}
    s.mistake_notions = {r["mid"]: list(r["notion_ids"] or []) for r in rows}

    return s

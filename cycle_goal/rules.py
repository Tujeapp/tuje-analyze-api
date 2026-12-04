# ============================================================================
# cycle_goal/rules.py - decide_cycle_goal (pure)
# ============================================================================
# Cycle Goal Decision spec §2 (rule order, first match wins), §4 (onboarding),
# §5 (signals). No DB, no env. Every v1 threshold lives in the block below.
# Wired (G4): cycle_manager.cycle_calculations.calculate_cycle_goal.
# ============================================================================

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set

from .signals import CycleInfo, Signals

# --- v1 constants -----------------------------------------------------------
GOALS = ("story", "notion", "intent")
STORY, NOTION, INTENT = "story", "notion", "intent"

# Rule 3: last 2 completed cycles both non-story (intent/notion, any order).
STORY_FORCED_AFTER = frozenset({INTENT, NOTION})
# Rule 3: first cycle of a session after ≥ N days away, at level ≥ L.
RETURN_DAYS = 3
RETURN_MIN_LEVEL = 50

# Rule 4 / 8: answer-linked mistake seen ≥ N times in the loader's 7-day window.
REPEATED_MISTAKE_MIN = 3
# Rule 4: content loop = last story cycle's relaxation step ≥ N.
CONTENT_LOOP_STEP = 1

# Rule 5: moods that skip the non-critical notion rules and cap intent.
GATED_MOODS = frozenset({"relax", "playful"})
GATED_MAX_INTENT_PER_SESSION = 1

# Rule 7: heavy help = not-understood words + voice→buttons switches ≥ N.
HEAVY_HELP_MIN = 3

# Rules 4/7a read the last story cycle only when it is the user's most recent
# completed cycle, so one bad story cycle triggers one reaction, not a run.
STORY_SIGNALS_ONLY_IF_LATEST = True

# Rule 8 / §5.5: rate = cycle_score / 700 (0 unless 7 completed interactions,
# as calculate_cycle_level does); < DOWN = one step down unless a later ≥ UP.
CYCLE_MAX_SCORE = 700.0
FULL_CYCLE = 7
RATE_UP = 0.8
RATE_DOWN = 0.6

# §4: first regular session at level ≥ 50, by cycle number.
FIRST_SESSION_PATTERN = {1: STORY, 2: NOTION, 3: STORY}


@dataclass
class Decision:
    goal: str
    rule: str
    reasons: List[str] = field(default_factory=list)


# --- small pure helpers ----------------------------------------------------

def is_level0(s: Signals) -> bool:
    if s.initial_level_bucket is not None:
        return s.initial_level_bucket == 0
    return s.session_level == 0


def mood_gated(s: Signals) -> bool:
    return (s.mood or "").strip().lower() in GATED_MOODS


def cycle_rate(c: CycleInfo) -> float:
    if c.completed_interactions != FULL_CYCLE or c.cycle_score is None:
        return 0.0
    return float(c.cycle_score) / CYCLE_MAX_SCORE


def level_dropped(cycles_newest_first: Sequence[CycleInfo]) -> bool:
    """§5.5: a rate < RATE_DOWN with no rate ≥ RATE_UP after it."""
    rates = [cycle_rate(c) for c in reversed(list(cycles_newest_first))]  # oldest first
    for i, r in enumerate(rates):
        if r < RATE_DOWN and not any(x >= RATE_UP for x in rates[i + 1:]):
            return True
    return False


def last_two_goals(s: Signals) -> Optional[List[str]]:
    if len(s.last_cycles) < 2:
        return None
    return [c.goal for c in s.last_cycles[:2]]


def mistake_counts_since_notion(s: Signals) -> Dict[str, int]:
    """Per mistake: final answers in the 7-day window created AFTER the user's
    last notion cycle started (all of them when there was no notion cycle)."""
    since = s.last_notion_started_at
    return {mid: sum(1 for t in times if since is None or t > since)
            for mid, times in s.mistake_times.items()}


def repeated_mistakes(s: Signals) -> Dict[str, List[str]]:
    """Rule 4: mistake -> its notions, for mistakes seen ≥ REPEATED_MISTAKE_MIN
    times since the last notion cycle and linked to at least one notion."""
    counts = mistake_counts_since_notion(s)
    return {mid: list(s.mistake_notions[mid]) for mid, n in counts.items()
            if n >= REPEATED_MISTAKE_MIN and s.mistake_notions.get(mid)}


def recent_mistake_notions(s: Signals) -> Set[str]:
    """Rule 8: notions linked to any answer-linked mistake in the 7-day window."""
    out: Set[str] = set()
    for mid, times in s.mistake_times.items():
        if times:
            out.update(s.mistake_notions.get(mid) or [])
    return out


def story_signal_usable(s: Signals) -> bool:
    return s.last_story is not None and (s.last_story.is_latest or not STORY_SIGNALS_ONLY_IF_LATEST)


def intent_allowed(s: Signals) -> bool:
    if not mood_gated(s):
        return True
    return s.session_goals.count(INTENT) < GATED_MAX_INTENT_PER_SESSION


# --- the decision ----------------------------------------------------------

def decide_cycle_goal(s: Signals) -> Decision:
    reasons: List[str] = []

    # 1. Forced.
    forced = (s.forced or "").strip().lower() or None
    if forced in GOALS:
        return Decision(forced, "forced", [f"user_behavior.force_cycle_goal={forced}"])
    if forced is not None:
        reasons.append(f"ignored unknown force_cycle_goal {forced!r}")

    # 2. Onboarding (§4).
    if is_level0(s):
        if s.initial_pending:
            return Decision(NOTION, "onboarding_intro",
                            reasons + ["level 0, an initial notion is pending"])
        if s.story_since_initial_owned is False:
            return Decision(STORY, "onboarding_graduation",
                            reasons + ["level 0, all initial notions owned, no story cycle since"])
    elif s.session_rank == 1:
        goal = FIRST_SESSION_PATTERN.get(s.cycle_number, STORY)
        return Decision(goal, "onboarding_first_session",
                        reasons + [f"first regular session, level {s.session_level}, "
                                   f"cycle {s.cycle_number} → {goal}"])

    last2 = last_two_goals(s)

    # 3. Story forced.
    if last2 is not None and all(g in STORY_FORCED_AFTER for g in last2):
        return Decision(STORY, "story_forced_pair",
                        reasons + [f"last 2 cycles {last2}: no story"])
    if (s.cycle_number == 1 and s.days_away is not None and s.days_away >= RETURN_DAYS
            and (s.session_level or 0) >= RETURN_MIN_LEVEL):
        return Decision(STORY, "story_forced_return",
                        reasons + [f"first cycle after {s.days_away:.1f} days away, "
                                   f"level {s.session_level}"])

    gated = mood_gated(s)
    if gated:
        reasons.append(f"mood {s.mood}: non-critical notion rules skipped, "
                       f"≤ {GATED_MAX_INTENT_PER_SESSION} intent/session "
                       f"(session so far {s.session_goals})")

    # 4. Critical notion (passes the mood gate).
    if s.learning_count == 0:
        return Decision(NOTION, "critical_no_learning",
                        reasons + ["no learning notion left (none discovered-not-owned)"])
    rep = repeated_mistakes(s)
    if rep:
        notions = sorted({n for ns in rep.values() for n in ns})
        return Decision(NOTION, "critical_mistake",
                        reasons + [f"mistakes {sorted(rep)} seen ≥ {REPEATED_MISTAKE_MIN}× in 7 days "
                                   f"since the last notion cycle → notions {notions}"])
    if (story_signal_usable(s) and s.last_story.relax_step is not None
            and s.last_story.relax_step >= CONTENT_LOOP_STEP):
        return Decision(NOTION, "critical_content_loop",
                        reasons + [f"last story cycle relaxed to step {s.last_story.relax_step}"])

    # 5. Mood gate — applied in rules 6–8 below (`gated`, intent_allowed).
    # 6. Notion triggers — reserved (all v1 notion triggers are critical, rule 4).

    # 7a. Intent trigger: heavy help.
    can_intent = intent_allowed(s)
    if story_signal_usable(s) and s.last_story.help_count >= HEAVY_HELP_MIN:
        if can_intent:
            return Decision(INTENT, "intent_heavy_help",
                            reasons + [f"last story cycle help {s.last_story.help_count} "
                                       f"(not understood {s.last_story.not_understood} + "
                                       f"switches {s.last_story.button_switches})"])
        reasons.append("heavy help, but intent cap reached for this mood")
    # 8. Story blockers.
    blocked = story_blocker(s, gated, can_intent)
    if blocked is not None:
        goal, rule, why = blocked
        if goal is not None:
            return Decision(goal, rule, reasons + [why])
        reasons.append(why)

    # 7b. Intent trigger: 2 stories while notions are being learned.
    if last2 == [STORY, STORY] and s.learning_count > 0:
        if can_intent:
            return Decision(INTENT, "intent_story_streak",
                            reasons + [f"last 2 cycles story, {s.learning_count} learning notion(s)"])
        reasons.append("2 stories with learning notions, but intent cap reached for this mood")

    # 9. Default.
    return Decision(STORY, "default", reasons + ["no rule fired"])


def story_blocker(s: Signals, gated: bool, can_intent: bool):
    """Rule 8. (goal, rule, reason), (None, None, reason) when it applies but
    nothing is allowed, or None when it doesn't apply.
    Evaluated after rule 7a (heavy help) and before rule 7b (2 stories +
    learning notions → intent)."""
    last2 = last_two_goals(s)
    if last2 != [STORY, STORY] or not level_dropped(s.last_cycles[:2]):
        return None
    rates = [round(cycle_rate(c), 2) for c in s.last_cycles[:2]]
    explained = s.learning_count > 0 or bool(recent_mistake_notions(s))
    if explained and not gated:
        return (NOTION, "blocker_notion",
                f"2 stories, level dropped (rates newest first {rates}); "
                f"learning notion or recent mistake explains it")
    if can_intent:
        return (INTENT, "blocker_intent",
                f"2 stories, level dropped (rates newest first {rates})"
                + ("; notion skipped by mood" if explained else ""))
    return (None, None, "story blocker, but notion skipped by mood and intent cap reached")

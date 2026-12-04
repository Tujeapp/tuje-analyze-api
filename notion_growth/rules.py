# ============================================================================
# notion_growth/rules.py - Notion-score growth in story/intent cycles (pure)
# ============================================================================
# Cycle Goal Decision spec §3 (step G1). No DB, no env.
#
# A LEARNING notion is a user_notion_progress row in state 'discovered' (score
# 50–99). After a committed answer in a story or intent cycle, every learning
# notion linked to the interaction (its notion_step_ids' notions ∪ its
# expected_notion_id) gains a fixed increment when the answer is correct.
# At the cap the notion becomes owned. Notion cycles are not touched here.
# ============================================================================

from typing import Dict, Iterable, Mapping, Optional, Set, Tuple

# --- v1 constants (the only place they live) -------------------------------
GROWTH_GOALS = ("story", "intent")
CREDIT_VERDICTS = ("perfect", "good")
CORRECT_INCREMENT = 10
SCORE_CAP = 100
# Score a discovered row is assumed to have when notion_score is NULL
# (= notion_steps.rules.discovery_outcome for a non-initial notion).
DISCOVERED_FLOOR = 50

DISCOVERED = "discovered"
OWNED = "owned"


def _clean(ids: Optional[Iterable[Optional[str]]]) -> Set[str]:
    return {i for i in (ids or []) if i}


def should_process(cycle_goal: Optional[str], already_credited: bool) -> bool:
    """Idempotency + scope: only story/intent cycles, once per interaction."""
    return cycle_goal in GROWTH_GOALS and not already_credited


def increment_for(verdict: Optional[str]) -> int:
    """Score gain per linked learning notion for one committed answer."""
    return CORRECT_INCREMENT if verdict in CREDIT_VERDICTS else 0


def interaction_notion_ids(notion_step_ids: Optional[Iterable[Optional[str]]],
                           step_to_notion: Mapping[str, Optional[str]],
                           expected_notion_ids: Optional[Iterable[Optional[str]]]) -> Set[str]:
    """Notions of the interaction's steps (brain_notion_step.notion_id) ∪ its
    expected_notion_id. Unknown steps / steps without a notion are ignored."""
    via_steps = {step_to_notion.get(sid) for sid in _clean(notion_step_ids)}
    return _clean(via_steps) | _clean(expected_notion_ids)


def linked_learning(interaction_notions: Iterable[str],
                    learning_scores: Mapping[str, Optional[int]]) -> Set[str]:
    """The interaction's notions that are learning notions for this user."""
    return set(interaction_notions) & set(learning_scores)


def next_score(current: Optional[int], increment: int) -> Tuple[int, str]:
    """(new_score, state): +increment, capped; at the cap → owned."""
    base = DISCOVERED_FLOOR if current is None else int(current)
    score = min(SCORE_CAP, base + max(0, int(increment)))
    return score, (OWNED if score >= SCORE_CAP else DISCOVERED)


def plan_growth(cycle_goal: Optional[str], already_credited: bool, verdict: Optional[str],
                interaction_notions: Iterable[str],
                learning_scores: Mapping[str, Optional[int]]) -> Dict[str, Tuple[int, str]]:
    """notion_id -> (new_score, state) for every row to write. Empty when
    the interaction is out of scope, already credited, wrong, or unlinked."""
    if not should_process(cycle_goal, already_credited):
        return {}
    inc = increment_for(verdict)
    if inc <= 0:
        return {}
    out: Dict[str, Tuple[int, str]] = {}
    for nid in sorted(linked_learning(interaction_notions, learning_scores)):
        current = learning_scores[nid]
        new = next_score(current, inc)
        if current is None or new[0] > int(current) or new[1] == OWNED:
            out[nid] = new
    return out

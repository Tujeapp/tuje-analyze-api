# ============================================================================
# advance_guard.py - Pure decision for the advance-path retry (guards A + gap 1)
# ============================================================================
# No DB, no env. Used by answer_split_orchestrator.advance_after_interaction
# when an advance arrives for a cycle that is already completed.
# ============================================================================

from typing import Dict, Optional, Tuple

SESSION_CYCLES = 3

OPEN = "open"          # next cycle missing → open it (an earlier advance failed)
EXISTING = "existing"  # next cycle already open and active → return its payload
SESSION_DONE = "session_done"  # session completed → already_advanced=True +
                               # session_complete=True with the (read-only) summary
FINISHED = "finished"  # nothing to give: already_advanced=True


def retry_action(completed_cycles: Optional[int],
                 cycle_statuses: Dict[int, Optional[str]],
                 session_status: Optional[str]) -> Tuple[str, Optional[int]]:
    """
    cycle_statuses: cycle_number -> session_cycle.status for this session.
    Returns (OPEN, n) / (EXISTING, n) with n = completed_cycles + 1,
    (SESSION_DONE, None) when the session is completed, or (FINISHED, None)
    when all cycles are done (session not completed) or the next cycle exists
    but is not active (inconsistent — don't guess).
    """
    if session_status == "completed":
        return SESSION_DONE, None
    done = int(completed_cycles or 0)
    if done >= SESSION_CYCLES:
        return FINISHED, None
    nxt = done + 1
    statuses = {int(k): v for k, v in cycle_statuses.items() if k is not None}
    if nxt not in statuses:
        return OPEN, nxt
    if statuses[nxt] == "active":
        return EXISTING, nxt
    return FINISHED, None


def cycle_to_open_on_retry(completed_cycles, existing_cycle_numbers, session_status) -> Optional[int]:
    """Guard A only: the cycle number to open, else None."""
    action, n = retry_action(completed_cycles,
                             {k: "active" for k in existing_cycle_numbers if k is not None},
                             session_status)
    return n if action == OPEN else None

#!/usr/bin/env python3
# ============================================================================
# test_advance_guard.py - Unit tests for the advance-path retry decision (A)
# ============================================================================
# Pure (no DB, no .env). RUN: python3 test_advance_guard.py
# ============================================================================

from advance_guard import EXISTING, FINISHED, OPEN, SESSION_DONE, retry_action
from advance_guard import cycle_to_open_on_retry as f


def test_retry_action():
    # Next cycle missing → open it.
    assert retry_action(1, {1: "completed"}, "active") == (OPEN, 2)
    assert retry_action(0, {}, "active") == (OPEN, 1)
    # Next cycle open and active → its payload (double tap / lost response).
    assert retry_action(1, {1: "completed", 2: "active"}, "active") == (EXISTING, 2)
    assert retry_action(2, {1: "completed", 2: "completed", 3: "active"}, "active") == (EXISTING, 3)
    # Retry on cycle 1 while cycle 3 is the active one → cycle 3 (the current one).
    assert retry_action(2, {1: "completed", 2: "completed", 3: "active"}, "active")[1] == 3
    # Session completed (normal end after 3 cycles, or ended early by guard B)
    # → session summary, whatever the cycles look like.
    assert retry_action(3, {1: "completed", 2: "completed", 3: "completed"}, "completed") == (SESSION_DONE, None)
    assert retry_action(1, {1: "completed"}, "completed") == (SESSION_DONE, None)
    assert retry_action(1, {1: "completed", 2: "active"}, "completed") == (SESSION_DONE, None)
    assert retry_action(None, {}, "completed") == (SESSION_DONE, None)
    # All cycles done but session not completed → plain already_advanced.
    assert retry_action(3, {1: "completed", 2: "completed", 3: "completed"}, "active") == (FINISHED, None)
    # Next cycle exists but not active (inconsistent) → don't guess.
    assert retry_action(1, {1: "completed", 2: "completed"}, "active") == (FINISHED, None)
    # NULL keys ignored.
    assert retry_action(1, {1: "completed", None: "active"}, "active") == (OPEN, 2)
    print("ALL RETRY ACTION TESTS PASSED")


def test():
    # Cycle 1 completed, cycle 2 never opened (start_new_cycle failed) → open 2.
    assert f(1, [1], "active") == 2
    assert f(2, [1, 2], "active") == 3
    assert f(0, [], "active") == 1
    assert f(None, [], None) == 1
    # Next cycle already exists → nothing (normal double-advance).
    assert f(1, [1, 2], "active") is None
    assert f(2, [1, 2, 3], "active") is None
    # Retry on an OLD cycle's last interaction while a later one is active.
    assert f(1, [1, 2], "active") is None
    # All cycles done → nothing (session completion is not this guard's job).
    assert f(3, [1, 2, 3], "active") is None
    # Session already completed (e.g. ended early by guard B) → nothing.
    assert f(1, [1], "completed") is None
    # None cycle numbers ignored.
    assert f(1, [1, None], "active") == 2
    print("ALL ADVANCE GUARD TESTS PASSED")


if __name__ == "__main__":
    test()
    test_retry_action()

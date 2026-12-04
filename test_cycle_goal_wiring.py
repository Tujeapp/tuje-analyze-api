#!/usr/bin/env python3
# ============================================================================
# test_cycle_goal_wiring.py - calculate_cycle_goal wiring + fail-safe (G4)
# ============================================================================
# No DB, no .env: a fake pool, load_signals / decide_cycle_goal /
# _legacy_cycle_goal patched on the module. RUN: python3 test_cycle_goal_wiring.py
# (needs the venv: the module imports asyncpg).
# ============================================================================

import asyncio

import cycle_manager.cycle_calculations as cc
from cycle_goal.rules import Decision
from cycle_goal.signals import Signals


class _Acquire:
    async def __aenter__(self):
        return "conn"

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def acquire(self):
        return _Acquire()


def run(load, decide):
    calls = {"legacy": 0, "load": 0}

    async def fake_load(conn, session_id, cycle_number):
        calls["load"] += 1
        assert conn == "conn" and session_id == "sess" and cycle_number == 2
        return load()

    async def fake_legacy(session_id, cycle_number, db_pool):
        calls["legacy"] += 1
        return "legacy-goal"

    saved = (cc.load_signals, cc.decide_cycle_goal, cc._legacy_cycle_goal)
    cc.load_signals, cc.decide_cycle_goal, cc._legacy_cycle_goal = fake_load, decide, fake_legacy
    try:
        goal = asyncio.run(cc.calculate_cycle_goal("sess", 2, FakePool()))
    finally:
        cc.load_signals, cc.decide_cycle_goal, cc._legacy_cycle_goal = saved
    return goal, calls


def _boom(*a, **k):
    raise RuntimeError("boom")


def test_decision_used():
    goal, calls = run(lambda: Signals(user_id="u", mood="Relax", session_level=100),
                      lambda s: Decision("intent", "intent_heavy_help", ["x"]))
    assert goal == "intent" and calls == {"legacy": 0, "load": 1}
    assert type(goal) is str


def test_fallback_when_decide_raises():
    goal, calls = run(lambda: Signals(user_id="u"), _boom)
    assert goal == "legacy-goal" and calls == {"legacy": 1, "load": 1}


def test_fallback_when_load_raises():
    goal, calls = run(_boom, lambda s: Decision("story", "default", ["x"]))
    assert goal == "legacy-goal" and calls["legacy"] == 1


if __name__ == "__main__":
    test_decision_used()
    test_fallback_when_decide_raises()
    test_fallback_when_load_raises()
    print("ALL CYCLE GOAL WIRING TESTS PASSED")

#!/usr/bin/env python3
# ============================================================================
# test_notion_growth.py - Unit tests for notion_growth.rules (spec §3, G1)
# ============================================================================
# Pure (no DB, no .env). RUN: python3 test_notion_growth.py
# ============================================================================

from notion_growth import rules as r


def test_link_resolution():
    step_map = {"s1": "nA", "s2": "nA", "s3": "nB", "s4": None}
    # steps → notions (dedup), ∪ expected, None/unknown ignored.
    assert r.interaction_notion_ids(["s1", "s2", "s3"], step_map, []) == {"nA", "nB"}
    assert r.interaction_notion_ids(["s4", "sX", None], step_map, None) == set()
    assert r.interaction_notion_ids([], step_map, ["nC", None]) == {"nC"}
    assert r.interaction_notion_ids(None, {}, None) == set()
    assert r.interaction_notion_ids(["s3"], step_map, ["nB", "nC"]) == {"nB", "nC"}
    # ∩ learning notions.
    assert r.linked_learning({"nA", "nB", "nC"}, {"nB": 60, "nZ": 50}) == {"nB"}
    assert r.linked_learning(set(), {"nB": 60}) == set()
    print("link resolution OK")


def test_increments_and_cap():
    assert r.increment_for("perfect") == r.CORRECT_INCREMENT == 10
    assert r.increment_for("good") == 10
    for v in ("wrong", "not_understood", None, "correct"):
        assert r.increment_for(v) == 0
    assert r.next_score(50, 10) == (60, r.DISCOVERED)
    assert r.next_score(89, 10) == (99, r.DISCOVERED)
    assert r.next_score(90, 10) == (100, r.OWNED)
    assert r.next_score(95, 10) == (100, r.OWNED)      # capped
    assert r.next_score(None, 10) == (60, r.DISCOVERED)  # NULL score = 50
    assert r.next_score(70, 0) == (70, r.DISCOVERED)
    print("increments / cap OK")


def test_plan_growth():
    learning = {"nA": 50, "nB": 90, "nC": None}
    # Correct story answer: every linked learning notion, once.
    assert r.plan_growth("story", False, "good", {"nA", "nB", "nX"}, learning) == {
        "nA": (60, r.DISCOVERED), "nB": (100, r.OWNED)}
    assert r.plan_growth("intent", False, "perfect", {"nC"}, learning) == {"nC": (60, r.DISCOVERED)}
    # Wrong → nothing.
    assert r.plan_growth("story", False, "wrong", {"nA"}, learning) == {}
    # Unlinked → nothing.
    assert r.plan_growth("story", False, "perfect", {"nX"}, learning) == {}
    # Notion cycles untouched; unknown goal untouched.
    assert r.plan_growth("notion", False, "perfect", {"nA"}, learning) == {}
    assert r.plan_growth(None, False, "perfect", {"nA"}, learning) == {}
    # A discovered row already at 100 (shouldn't happen) still becomes owned.
    assert r.plan_growth("story", False, "good", {"nD"}, {"nD": 100}) == {"nD": (100, r.OWNED)}
    print("plan_growth OK")


def test_idempotency_decision():
    assert r.should_process("story", False) is True
    assert r.should_process("intent", False) is True
    assert r.should_process("story", True) is False          # already credited
    assert r.should_process("notion", False) is False
    assert r.plan_growth("story", True, "perfect", {"nA"}, {"nA": 50}) == {}
    print("idempotency OK")


if __name__ == "__main__":
    test_link_resolution()
    test_increments_and_cap()
    test_plan_growth()
    test_idempotency_decision()
    print("ALL NOTION GROWTH TESTS PASSED")

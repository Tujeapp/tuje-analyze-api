#!/usr/bin/env python3
# ============================================================================
# test_cycle_goal.py - Unit tests for cycle_goal.rules (spec §2, §4, §5)
# ============================================================================
# Pure (no DB, no .env). RUN: python3 test_cycle_goal.py
# ============================================================================


from cycle_goal import rules as r
from cycle_goal.rules import decide_cycle_goal as decide
from cycle_goal.signals import CycleInfo, Signals, StoryCycleInfo

GOOD = 600   # rate 0.86
MID = 490    # rate 0.70
LOW = 300    # rate 0.43


def C(goal, score=MID, n=7, step=None):
    return CycleInfo(goal, score, n, step)


def base(**kw) -> Signals:
    """A regular user where nothing fires → default story."""
    s = Signals(session_id="s", cycle_number=2, user_id="u", session_rank=5,
                session_level=100, mood="Effective", initial_level_bucket=1,
                learning_count=2, last_cycles=[C("story"), C("notion")],
                session_goals=["story"],
                last_story=StoryCycleInfo(relax_step=0, is_latest=True),
                days_away=1.0)
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def check(s, goal, rule):
    d = decide(s)
    assert (d.goal, d.rule) == (goal, rule), (d.goal, d.rule, d.reasons)
    assert d.reasons
    return d


# --- one test per rule -----------------------------------------------------

def test_default():
    check(base(), "story", "default")


def test_forced():
    check(base(forced="Intent "), "intent", "forced")
    d = check(base(forced="banana"), "story", "default")
    assert any("banana" in x for x in d.reasons)


def test_onboarding_level0():
    lvl0 = dict(initial_level_bucket=0, session_level=0, session_rank=1)
    check(base(**lvl0, initial_pending=True), "notion", "onboarding_intro")
    check(base(**lvl0, story_since_initial_owned=False), "story", "onboarding_graduation")
    # Graduated (story since) → regular process (rank-1 pattern doesn't apply).
    check(base(**lvl0, story_since_initial_owned=True), "story", "default")
    # Bucket unknown, session level 0 → level-0 path.
    check(base(initial_level_bucket=None, session_level=0, initial_pending=True),
          "notion", "onboarding_intro")


def test_onboarding_first_session():
    for n, g in ((1, "story"), (2, "notion"), (3, "story")):
        check(base(session_rank=1, cycle_number=n), g, "onboarding_first_session")


def test_story_forced_pair():
    check(base(last_cycles=[C("intent"), C("notion")]), "story", "story_forced_pair")
    check(base(last_cycles=[C("notion"), C("intent")]), "story", "story_forced_pair")
    check(base(last_cycles=[C("notion"), C("notion")]), "story", "story_forced_pair")
    # Only one completed cycle → rule doesn't apply.
    check(base(last_cycles=[C("notion")]), "story", "default")


def test_story_forced_return():
    check(base(cycle_number=1, days_away=3.2), "story", "story_forced_return")
    # Not the first cycle / too soon / level < 50 → not this rule.
    check(base(cycle_number=2, days_away=5), "story", "default")
    check(base(cycle_number=1, days_away=2.9), "story", "default")
    check(base(cycle_number=1, days_away=9, session_level=0, initial_level_bucket=2),
          "story", "default")


def test_critical_no_learning():
    check(base(learning_count=0), "notion", "critical_no_learning")


def test_critical_mistake():
    check(base(mistake_times={"m1": [10, 20, 30]}, mistake_notions={"m1": ["n1"]}),
          "notion", "critical_mistake")
    # Below threshold, or not linked to a notion → no.
    check(base(mistake_times={"m1": [10, 20]}, mistake_notions={"m1": ["n1"]}), "story", "default")
    check(base(mistake_times={"m1": [1, 2, 3, 4, 5]}, mistake_notions={"m1": []}), "story", "default")


def test_mistakes_before_last_notion_cycle_ignored():
    m = dict(mistake_notions={"m1": ["n1"]})
    # 3 mistakes, but the last notion cycle started after the first 2 → 1 counts.
    check(base(mistake_times={"m1": [10, 20, 30]}, last_notion_started_at=25, **m),
          "story", "default")
    # All 3 before it → none count.
    check(base(mistake_times={"m1": [10, 20, 30]}, last_notion_started_at=99, **m),
          "story", "default")
    # 3 after it → triggers; exactly at the start time doesn't count.
    check(base(mistake_times={"m1": [10, 30, 40, 50]}, last_notion_started_at=25, **m),
          "notion", "critical_mistake")
    check(base(mistake_times={"m1": [25, 30, 40]}, last_notion_started_at=25, **m),
          "story", "default")
    assert r.mistake_counts_since_notion(
        base(mistake_times={"a": [1, 5], "b": []}, last_notion_started_at=2)) == {"a": 1, "b": 0}


def test_critical_content_loop():
    check(base(last_story=StoryCycleInfo(relax_step=1, is_latest=True)),
          "notion", "critical_content_loop")
    # Legacy story cycle (no pool) / not the latest cycle → no.
    check(base(last_story=StoryCycleInfo(relax_step=None, is_latest=True)), "story", "default")
    check(base(last_story=StoryCycleInfo(relax_step=3, is_latest=False)), "story", "default")


def test_intent_heavy_help():
    check(base(last_story=StoryCycleInfo(relax_step=0, not_understood=2, button_switches=1,
                                         is_latest=True)), "intent", "intent_heavy_help")
    check(base(last_story=StoryCycleInfo(relax_step=0, not_understood=2, is_latest=True)),
          "story", "default")


def test_intent_story_streak():
    check(base(last_cycles=[C("story"), C("story")]), "intent", "intent_story_streak")


def test_level_drop():
    assert r.level_dropped([C("story", LOW), C("story", MID)])        # newest low
    assert r.level_dropped([C("story", MID), C("story", LOW)])        # older low, no ≥0.8 after
    assert not r.level_dropped([C("story", GOOD), C("story", LOW)])   # recovered
    assert not r.level_dropped([C("story", MID), C("story", MID)])
    assert r.level_dropped([C("story", GOOD, n=5), C("story", MID)])  # incomplete → rate 0
    assert r.cycle_rate(C("story", 560)) == 0.8


def test_story_blocker_rule():
    two_low = [C("story", LOW), C("story", MID)]
    sb = r.story_blocker
    # Applies only to 2 stories with a level drop.
    assert sb(base(last_cycles=[C("story"), C("story")]), False, True) is None
    assert sb(base(last_cycles=[C("story", LOW), C("notion")]), False, True) is None
    # Explained (learning notion or recent mistake), not gated → notion.
    assert sb(base(last_cycles=two_low), False, True)[:2] == ("notion", "blocker_notion")
    # A recent mistake explains it even when made before the last notion cycle.
    assert sb(base(last_cycles=two_low, learning_count=0, mistake_times={"m": [1]},
                   mistake_notions={"m": ["n"]}, last_notion_started_at=50),
              False, True)[:2] == ("notion", "blocker_notion")
    # Not explained → intent.
    assert sb(base(last_cycles=two_low, learning_count=0), False, True)[:2] == ("intent", "blocker_intent")
    # Explained but gated → intent; gated + cap reached → nothing allowed.
    assert sb(base(last_cycles=two_low), True, True)[:2] == ("intent", "blocker_intent")
    assert sb(base(last_cycles=two_low), True, False)[:2] == (None, None)


def test_blocker_in_decide():
    two_low = [C("story", LOW), C("story", MID)]
    # Not gated, learning notion explains the drop → notion.
    check(base(last_cycles=two_low), "notion", "blocker_notion")
    # Relax: notion skipped → intent (cap free).
    check(base(mood="Relax", last_cycles=two_low, session_goals=["story"]),
          "intent", "blocker_intent")
    # Relax, intent cap used → rules 8 and 7b blocked → default, with reasons.
    d = check(base(mood="Relax", last_cycles=two_low, session_goals=["intent"]), "story", "default")
    assert any("story blocker" in x for x in d.reasons)
    assert any("cap" in x for x in d.reasons)


def test_precedence_7a_8_7b():
    two_low = [C("story", LOW), C("story", MID)]
    two_ok = [C("story"), C("story")]
    help_story = StoryCycleInfo(relax_step=0, not_understood=3, is_latest=True)
    # 7a beats 8: heavy help + level drop → intent (heavy help).
    check(base(last_cycles=two_low, last_story=help_story), "intent", "intent_heavy_help")
    # 8 beats 7b: 2 stories + learning notions + level drop → notion (blocker).
    check(base(last_cycles=two_low), "notion", "blocker_notion")
    # 7b when there is no drop.
    check(base(last_cycles=two_ok), "intent", "intent_story_streak")


# --- precedence --------------------------------------------------------------

def test_story_forced_beats_notion_triggers():
    s = base(last_cycles=[C("intent"), C("notion")], learning_count=0,
             mistake_times={"m": [1] * 9}, mistake_notions={"m": ["n"]})
    check(s, "story", "story_forced_pair")
    s = base(cycle_number=1, days_away=10, learning_count=0)
    check(s, "story", "story_forced_return")


def test_critical_notion_beats_mood_gate():
    for mood in ("Relax", "Playful", "relax"):
        check(base(mood=mood, learning_count=0), "notion", "critical_no_learning")
        check(base(mood=mood, mistake_times={"m": [1, 2, 3]}, mistake_notions={"m": ["n"]}),
              "notion", "critical_mistake")


def test_gated_max_one_intent():
    help_story = StoryCycleInfo(relax_step=0, not_understood=5, is_latest=True)
    check(base(mood="Playful", last_story=help_story, session_goals=["story"]),
          "intent", "intent_heavy_help")
    d = check(base(mood="Playful", last_story=help_story, session_goals=["intent", "story"]),
              "story", "default")
    assert any("cap" in x for x in d.reasons)
    # Not gated → no cap.
    check(base(mood="Cultural", last_story=help_story, session_goals=["intent", "story"]),
          "intent", "intent_heavy_help")


def test_onboarding_beats_story_forced():
    check(base(initial_level_bucket=0, session_level=0, initial_pending=True,
               last_cycles=[C("notion"), C("notion")], cycle_number=1, days_away=9),
          "notion", "onboarding_intro")


def test_forced_beats_everything():
    check(base(forced="notion", initial_level_bucket=0, initial_pending=False,
               story_since_initial_owned=False), "notion", "forced")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"{t.__name__} OK")
    print("ALL CYCLE GOAL TESTS PASSED")

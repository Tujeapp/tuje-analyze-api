#!/usr/bin/env python3
# ============================================================================
# test_story_cycle.py - Unit tests for the story-cycle rules + planner
# ============================================================================
# Pure-logic (no DB, no .env).
# RUN: cd ~/Desktop/tuje-analyze-api ; python3 test_story_cycle.py
# ============================================================================

from intent_vocab.planner import Candidate
from intent_vocab.rules import PackWord

from story_cycle import rules
from story_cycle.rules import StoryInteraction, Subtopic, score_subtopic, rank_subtopics
from story_cycle.planner import (
    LAST_RESORT_STEP,
    build_plan,
    plan_pool,
    replan_tail,
)
from story_cycle.engine import (
    plan_to_pool,
    raw_vocab_ids,
    subtopic_from_pool,
    subtopics_from_content,
)
from notion_steps.planner import splice_tail


def inter(sid, bid, level=0, entry=False, follow=(), afollow=None, words=(), mode="voice", steps=()):
    return StoryInteraction(
        id=bid, subtopic_id=sid, entry_point=entry, level_from=level,
        follow_up_ids=list(follow), answer_follows=dict(afollow or {}),
        notion_step_ids=set(steps),
        candidate=Candidate(bid, set(words), set(words) if mode != "singleButton" else set(), mode))


def subtopic(sid, n, level=0, lo=None, hi=None, entries=(0,), words_fn=None, **kw):
    s = Subtopic(sid, lo, hi, sid)
    for k in range(n):
        bid = f"{sid}_{k}"
        s.interactions[bid] = inter(sid, bid, level=level, entry=(k in entries),
                                    words=(words_fn(k) if words_fn else ()), **kw)
    return s


def no_consecutive(ids):
    return all(a != b for a, b in zip(ids, ids[1:]))


def test_playable_and_level_fit():
    print("TEST 1 - playable window / level fit")
    x = inter("S", "a", level=None)
    assert rules.is_playable(x, 50, 50) and not rules.is_playable(x, 51, 50)
    assert rules.is_playable(x, 999, None)
    s = Subtopic("S", 10, 100)
    assert rules.level_fits(s, 10) and rules.level_fits(s, 100) and not rules.level_fits(s, 101)
    assert rules.level_fits(Subtopic("S"), 5000)       # NULL bounds = open
    assert rules.level_fits(Subtopic("S", None, 20), -5)


def test_score_fit_beats_bonus():
    print("TEST 2 - freshness beats any bonus; breakdown fields")
    words = {f"w{k}": PackWord(f"w{k}", 1.0, 0, 0, False) for k in range(50)}
    rich = subtopic("RICH", 7, words_fn=lambda k: [f"w{k*5+j}" for j in range(5)], steps=("st1",))
    poor = subtopic("POOR", 7)
    played = {"RICH": (1000.0, True)}
    ranking = rank_subtopics({"RICH": rich, "POOR": poor}, 0, words, {"st1"}, played)
    assert [b["subtopic_id"] for b in ranking] == ["POOR", "RICH"], ranking
    r = {b["subtopic_id"]: b for b in ranking}
    assert r["RICH"]["vocab_bonus"] == rules.VOCAB_BONUS_MAX
    assert r["RICH"]["notion_bonus"] == rules.NOTION_BONUS_MAX
    assert r["POOR"]["bonus"] == 0 and r["POOR"]["fresh"] == rules.FRESH_POINTS
    for k in ("fit", "bonus", "total", "level_fit", "entry", "vocab_need", "notion_hits", "eligible"):
        assert k in r["POOR"]
    # Level fit and entry point also beat the full bonus.
    a = subtopic("A", 7, lo=0, hi=10, words_fn=lambda k: [f"w{k}"])
    b = subtopic("B", 7, lo=500, hi=600)
    rk = rank_subtopics({"A": a, "B": b}, 0, words, set(), {})
    assert rk[0]["subtopic_id"] == "A"
    a2 = subtopic("A", 7, entries=(), words_fn=lambda k: [f"w{k*5+j}" for j in range(5)], steps=("st1",))
    b2 = subtopic("B", 7)
    rk = rank_subtopics({"A": a2, "B": b2}, 0, words, {"st1"}, {})
    assert rk[0]["subtopic_id"] == "B"


def test_bonus_orders_same_fit_and_tiebreak():
    print("TEST 3 - bonus orders equal fit; tie-break least recently played, then id")
    words = {"w1": PackWord("w1", 1.0, 0, 0, False), "w2": PackWord("w2", 1.0, 100, 100, True)}
    a = subtopic("A", 7, words_fn=lambda k: ["w2"])          # owned word only → 0
    b = subtopic("B", 7, words_fn=lambda k: ["w1"])
    rk = rank_subtopics({"A": a, "B": b}, 0, words, set(), {})
    assert [x["subtopic_id"] for x in rk] == ["B", "A"]
    assert rk[1]["vocab_need"] == 0
    # Equal score: never played < played long ago < played more recently; then id.
    subs = {s: subtopic(s, 7) for s in ("X", "Y", "Z", "W")}
    played = {"X": (500.0, False), "Y": (100.0, False)}
    rk = rank_subtopics(subs, 0, {}, set(), played)
    assert [x["subtopic_id"] for x in rk] == ["W", "Z", "Y", "X"], [x["subtopic_id"] for x in rk]
    # Equal never-played: more playable at step 0 (seen-recently excluded) first, then id.
    subs2 = {"P": subtopic("P", 9), "Q": subtopic("Q", 8), "R": subtopic("R", 8)}
    rk = rank_subtopics(subs2, 0, {}, set(), {}, seen_recent={"P_0", "P_1", "P_2"})
    assert [x["subtopic_id"] for x in rk] == ["Q", "R", "P"], [x["subtopic_id"] for x in rk]
    assert rk[2]["playable_step0"] == 6
    # Vocab bonus = AVERAGE need per playable interaction: size alone doesn't win.
    wd = {"n": PackWord("n", 1.0, 50, 50, False)}
    small = subtopic("S7", 7, words_fn=lambda k: ["n"])
    big = subtopic("B20", 20, words_fn=lambda k: ["n"] if k < 7 else [])
    rk = {b["subtopic_id"]: b for b in rank_subtopics({"S7": small, "B20": big}, 0, wd, set(), {})}
    assert rk["S7"]["vocab_need"] == 50 and rk["B20"]["vocab_need"] == 17.5
    assert rk["S7"]["vocab_bonus"] > rk["B20"]["vocab_bonus"]
    # Not eligible (< 7 playable) ranks after every eligible one.
    subs["SMALL"] = subtopic("SMALL", 6)
    rk = rank_subtopics(subs, 0, {}, set(), {"W": (1.0, True)})
    assert rk[-1]["subtopic_id"] == "SMALL" and not rk[-1]["eligible"]


def test_pool_order_entry_and_follow_ups():
    print("TEST 4 - slot 1 entry (level <= L preferred), follow_up_ids chain, then value")
    s = Subtopic("S")
    s.interactions = {
        "e_hi": inter("S", "e_hi", level=40, entry=True, words=["w1", "w2"]),
        "e_lo": inter("S", "e_lo", level=10, entry=True, follow=["f1"]),
        "f1": inter("S", "f1", follow=["f2", "zz_unplayable"]),
        "f2": inter("S", "f2"),
        "v": inter("S", "v", words=["w3"]),
        "n1": inter("S", "n1"), "n2": inter("S", "n2"),
    }
    words = {w: PackWord(w, 1.0, 0, 0, False) for w in ("w1", "w2", "w3")}
    plan = plan_pool(s, words, s.interactions.keys(), set(), 20, 7)
    assert plan.ids[:3] == ["e_lo", "f1", "f2"], plan.ids
    assert plan.sources[:3] == ["entry", "follow_up", "follow_up"]
    # Tier (c): level_from <= L first (v/n1/n2 at 0; value puts v first),
    # e_hi (level 40 > L=20) last despite its 2 words.
    assert plan.ids[3:] == ["v", "n1", "n2", "e_hi"], plan.ids
    # At equal level/value, a non-entry beats an entry point mid-conversation.
    s.interactions["e_late"] = inter("S", "e_late", entry=True)
    plan = plan_pool(s, {}, s.interactions.keys(), set(), 20, 8)
    assert plan.ids[-2:] == ["e_late", "e_hi"], plan.ids
    assert len(set(plan.ids)) == 8


def test_tier_c_level_closeness():
    print("TEST 4b - tier (c): <= L first, then closest to L, value breaks ties")
    s = Subtopic("S")
    s.interactions = {
        "e": inter("S", "e", level=0, entry=True),
        "far_lo": inter("S", "far_lo", level=0, words=["w1", "w2"]),
        "near_lo": inter("S", "near_lo", level=90),
        "near_hi": inter("S", "near_hi", level=101),
        "tie_a": inter("S", "tie_a", level=80), "tie_b": inter("S", "tie_b", level=80, words=["w1"]),
    }
    words = {w: PackWord(w, 1.0, 0, 0, False) for w in ("w1", "w2")}
    plan = plan_pool(s, words, s.interactions.keys(), set(), 100, 6)
    assert plan.ids == ["e", "near_lo", "tie_b", "tie_a", "far_lo", "near_hi"], plan.ids


def test_seen_recent_ranks_last():
    print("TEST 5 - seen in last 4 days ranks last (entry and best tiers)")
    s = Subtopic("S")
    s.interactions = {
        "e1": inter("S", "e1", entry=True, words=["w1"]),
        "e2": inter("S", "e2", entry=True),
        "a": inter("S", "a", words=["w2"]), "b": inter("S", "b"),
    }
    words = {w: PackWord(w, 1.0, 0, 0, False) for w in ("w1", "w2")}
    plan = plan_pool(s, words, s.interactions.keys(), {"e1", "a"}, 0, 4)
    # e1/a both seen, same value: the non-entry goes first mid-conversation.
    assert plan.ids == ["e2", "b", "a", "e1"], plan.ids


def test_answer_follows_first_on_replan():
    print("TEST 6 - re-plan: committed answer's follow-ups first, then interaction follow-ups")
    s = Subtopic("S")
    s.interactions = {
        "e": inter("S", "e", entry=True, follow=["x"], afollow={"ANS1": ["y"]}),
        "x": inter("S", "x"), "y": inter("S", "y", follow=["z"]), "z": inter("S", "z"),
        "a": inter("S", "a"), "b": inter("S", "b"), "c": inter("S", "c"),
    }
    allowed = list(s.interactions)
    t = replan_tail(s, {}, allowed, set(), 0, ["e"], s.interactions["e"].answer_follows["ANS1"], False)
    assert t.ids[:2] == ["y", "z"] and t.sources[:2] == ["answer_follow", "follow_up"], (t.ids, t.sources)
    assert len(t.ids) == 6 and "e" not in t.ids
    t2 = replan_tail(s, {}, allowed, set(), 0, ["e"], [], False)
    assert t2.ids[0] == "x" and t2.sources[0] == "follow_up"
    # Answer follow-up outside the allowed set / already played is ignored.
    t3 = replan_tail(s, {}, allowed, set(), 0, ["e", "y"], ["y", "NOPE"], False)
    assert t3.ids[0] == "z" and "y" not in t3.ids
    new_pool = splice_tail(["e", "x", "a", "b", "c", "y", "z"], 1, t.ids)
    assert new_pool[0] == "e" and len(new_pool) == 7


def test_simulated_credit_spreads():
    print("TEST 7 - simulated credit: second pick targets other words")
    s = Subtopic("S")
    s.interactions = {
        "e": inter("S", "e", entry=True),
        "a1": inter("S", "a1", words=["w1"]), "a2": inter("S", "a2", words=["w1"]),
        "b": inter("S", "b", words=["w2"]),
    }
    words = {"w1": PackWord("w1", 1.0, 0, 0, False), "w2": PackWord("w2", 0.9, 0, 0, False)}
    plan = plan_pool(s, words, s.interactions.keys(), set(), 0, 3)
    assert plan.ids == ["e", "a1", "b"], plan.ids


def test_relaxation_steps():
    print("TEST 8 - relaxation 0..4, always 7 ids")
    # step 0
    subs = {"A": subtopic("A", 8)}
    p = build_plan(subs, {}, set(), {}, set(), 0)
    assert p.step == 0 and len(p.ids) == 7 and len(set(p.ids)) == 7
    # step 1: 2 of 8 seen recently → only 6 unseen
    p = build_plan(subs, {}, set(), {}, {"A_1", "A_2"}, 0)
    assert p.step == 1 and len(set(p.ids)) == 7 and p.include_seen
    assert p.ids[-1] in {"A_1", "A_2"} and not {"A_1", "A_2"} & set(p.ids[:6]), p.ids
    # step 2: only 5 within ±50, 3 more at level 90
    a = subtopic("A", 5)
    for k in range(3):
        a.interactions[f"A_hi{k}"] = inter("A", f"A_hi{k}", level=90)
    p = build_plan({"A": a}, {}, set(), {}, set(), 0)
    assert p.step == 2 and p.window == rules.WIDE_WINDOW and len(set(p.ids)) == 7
    # An eligible subtopic always ranks before a non-eligible one (step 0 even if played).
    small = subtopic("SMALL", 4, lo=0, hi=10)
    p = build_plan({"SMALL": small, "BIG": subtopic("BIG", 7)}, {}, set(), {"BIG": (1.0, True)}, set(), 0)
    assert p.subtopic_id == "BIG" and p.step == 0, (p.subtopic_id, p.step)
    # step 3: none eligible; best-ranked (fresh) can't make 7 even widened; next one can.
    big2 = subtopic("BIG2", 4)
    for k in range(3):
        big2.interactions[f"BIG2_hi{k}"] = inter("BIG2", f"BIG2_hi{k}", level=90)
    p = build_plan({"SMALL": small, "BIG2": big2}, {}, set(), {"BIG2": (1.0, True)}, set(), 0)
    assert p.subtopic_id == "BIG2" and p.step == 3 and p.window == rules.WIDE_WINDOW, (p.subtopic_id, p.step)
    assert any("skipped 1 higher-ranked" in g for g in p.gaps), p.gaps
    # step 4: nobody has 7 → most playable at any level, repeats, no back-to-back
    t = subtopic("T", 3)
    u = subtopic("U", 4, level=900)
    p = build_plan({"T": t, "U": u}, {}, set(), {}, set(), 0)
    assert p.step == LAST_RESORT_STEP and p.subtopic_id == "U" and p.allow_repeats
    assert len(p.ids) == 7 and no_consecutive(p.ids), p.ids
    assert p.gaps and "last resort" in p.gaps[0]
    # nothing at all → None
    assert build_plan({"E": Subtopic("E")}, {}, set(), {}, set(), 0) is None


def test_engine_content_to_pool_roundtrip():
    print("TEST 9 - content → subtopics → story_pool snapshot → subtopic (pure)")
    content = {"S": {"name": "S", "level_from": 0, "level_to": 100, "interactions": {
        f"I{k}": {"entry_point": k == 0, "level_from": 0, "follow_up_ids": ["I1"] if k == 0 else [],
                  "interaction_vocab_id": ["v1"], "expected_vocab_id": ["v2"] if k == 1 else [],
                  "notion_step_ids": ["st"], "authored_mode": None, "mode": "voice",
                  "answers": [{"answer_id": f"A{k}", "answer_type": "perfect", "fr": "oui",
                               "vocab_ids": ["v3"], "follows": ["I2"] if k == 0 else []},
                              {"answer_id": f"B{k}", "answer_type": "wrong", "fr": "non",
                               "vocab_ids": ["vX"], "follows": []}]}
        for k in range(7)}}}
    assert raw_vocab_ids(content) == {"v1", "v2", "v3"}       # wrong answer's words excluded
    meta = {v: {"weight": 0.5, "level_own": None} for v in ("v1", "v2", "v3")}
    subs = subtopics_from_content(content, meta.keys(), {})
    x0 = subs["S"].interactions["I0"]
    assert x0.candidate.passive_ids == {"v1"} and x0.candidate.active_ids == {"v3"}
    assert x0.answer_follows == {"A0": ["I2"]} and x0.follow_up_ids == ["I1"]
    words = {v: PackWord(v, 0.5, 0, 0, False) for v in meta}
    plan = build_plan(subs, words, {"st"}, {}, set(), 0)
    assert plan.ids[:2] == ["I0", "I1"]
    pool = plan_to_pool(plan, subs["S"], 0, meta, set())
    assert pool["score"]["notion_bonus"] > 0 and set(pool["words"]) == {"v1", "v2", "v3"}
    back = subtopic_from_pool(pool)
    assert back.interactions["I0"].answer_follows == {"A0": ["I2"]}
    assert back.interactions["I1"].candidate.passive_ids == {"v1", "v2"}
    t = replan_tail(back, words, pool["allowed"], set(), 0, ["I0"], ["I2"], False)
    assert t.ids[0] == "I2" and len(t.ids) == 6


if __name__ == "__main__":
    test_playable_and_level_fit()
    test_score_fit_beats_bonus()
    test_bonus_orders_same_fit_and_tiebreak()
    test_pool_order_entry_and_follow_ups()
    test_tier_c_level_closeness()
    test_seen_recent_ranks_last()
    test_answer_follows_first_on_replan()
    test_simulated_credit_spreads()
    test_relaxation_steps()
    test_engine_content_to_pool_roundtrip()
    print("\nALL STORY CYCLE TESTS PASSED")

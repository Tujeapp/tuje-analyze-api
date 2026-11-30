#!/usr/bin/env python3
# ============================================================================
# test_story_cycle_db.py - Read-only DB probe for the story-cycle engine
# ============================================================================
# Needs DATABASE_URL (env, or .env fallback — same as test_intent_vocab_db.py).
# Runs on ONE connection inside a READ-ONLY transaction that is rolled back,
# and calls build_story_cycle(dry_run=True): writes NOTHING.
#
# RUN: cd ~/Desktop/tuje-analyze-api ; source venv/bin/activate ;
#      python test_story_cycle_db.py <user_id> <level>
# ============================================================================

import asyncio
import json
import logging
import os
import sys

import asyncpg

from story_cycle import rules
from story_cycle.engine import build_story_cycle, describe_interactions, load_story_inputs
from story_cycle.planner import build_plan

DRY_RUN = True


def _db_url() -> str:
    url = os.getenv("DATABASE_URL")
    if url:
        return url
    for line in open(".env"):
        line = line.strip()
        if line.startswith("DATABASE_URL"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("DATABASE_URL not found in env or .env")


def show(label, value):
    print(f"\n--- {label} ---")
    print(json.dumps(value, indent=2, default=str))


async def main():
    if len(sys.argv) < 3:
        print("usage: python test_story_cycle_db.py <user_id> <level>")
        sys.exit(1)
    user_id, level = sys.argv[1], int(sys.argv[2])
    assert DRY_RUN, "this probe must never write"

    conn = await asyncpg.connect(_db_url())
    tr = conn.transaction(readonly=True)
    await tr.start()
    try:
        print("=" * 60); print(f"STORY CYCLE PROBE — user={user_id} level={level}"); print("=" * 60)
        inp = await load_story_inputs(conn, user_id, level)
        show("plan tier", inp["plan_tier"])
        show("in-progress notion steps", sorted(inp["notion_steps"]))
        show("story subtopics played (epoch, last 7 days)", inp["played"])
        show(f"seen last 4 days ({len(inp['seen_recent'])})", sorted(inp["seen_recent"]))
        show("content per live subtopic", {
            sid: {"name": s.name, "level_range": [s.level_from, s.level_to],
                  "live_with_answers": len(s.interactions),
                  "playable ±50": len(rules.playable_ids(s, level, rules.LEVEL_WINDOW)),
                  "playable ±100": len(rules.playable_ids(s, level, rules.WIDE_WINDOW)),
                  "entry_points": sum(x.entry_point for x in s.interactions.values()),
                  "with follow_up_ids": sum(bool(x.follow_up_ids) for x in s.interactions.values()),
                  "with answer follow-ups": sum(bool(x.answer_follows) for x in s.interactions.values())}
            for sid, s in sorted(inp["subtopics"].items())})

        plan = build_plan(inp["subtopics"], inp["words"], inp["notion_steps"], inp["played"],
                          inp["seen_recent"], level)
        if plan is None:
            show("plan", "None — no live subtopic has a playable interaction")
        else:
            show("subtopic ranking (score breakdown)", plan.ranking)
            show("chosen subtopic", plan.subtopic_id)
            sub = inp["subtopics"][plan.subtopic_id]
            show("interactions of the chosen subtopic",
                 describe_interactions(sub, inp["words"], level, inp["seen_recent"]))
            # Follow-up ids that point outside the chosen subtopic's interactions.
            dangling = sorted({f for x in sub.interactions.values()
                               for f in x.follow_up_ids + [v for vs in x.answer_follows.values() for v in vs]
                               if f not in sub.interactions})
            show("follow-up ids not in this subtopic's playable-with-answers set", dangling)
            show("7-id plan", list(zip(plan.ids, plan.sources)))
            show("relaxation", {"step": plan.step, "window": plan.window,
                                "include_seen": plan.include_seen, "allow_repeats": plan.allow_repeats})
            show("content-gap reasons", plan.gaps)

        result = await build_story_cycle(conn, user_id, level, dry_run=DRY_RUN)
        print("\n" + "=" * 60); print("build_story_cycle(dry_run=True)"); print("=" * 60)
        if result is None:
            show("result", None)
        else:
            ids, pool = result
            show("ordered_ids", ids)
            show("story_pool snapshot (candidates omitted)",
                 {k: v for k, v in pool.items() if k != "candidates"})
            show("story_pool size (bytes)", len(json.dumps(pool, default=str)))
    finally:
        await tr.rollback()
        await conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(main())

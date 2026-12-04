#!/usr/bin/env python3
# ============================================================================
# test_cycle_goal_db.py - Read-only DB probe: signals + cycle-goal decision
# ============================================================================
# Needs DATABASE_URL (env, or .env fallback — same as the other probes).
# ONE connection, READ-ONLY transaction, rolled back: writes NOTHING.
#
# RUN: cd ~/Desktop/tuje-analyze-api ; source venv/bin/activate ;
#      python test_cycle_goal_db.py <user_id> [session_id] [cycle_number]
# Without session_id: the user's latest session. Without cycle_number: the
# next cycle of that session (its highest cycle_number + 1).
# ============================================================================

import asyncio
import json
import os
import sys
from dataclasses import asdict

import asyncpg

from cycle_goal.rules import (cycle_rate, decide_cycle_goal, level_dropped,
                              mistake_counts_since_notion)
from cycle_goal.signals import load_signals


def _db_url() -> str:
    url = os.getenv("DATABASE_URL")
    if url:
        return url
    for line in open(".env"):
        line = line.strip()
        if line.startswith("DATABASE_URL"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("DATABASE_URL not found in env or .env")


async def main():
    if len(sys.argv) < 2:
        print("usage: python test_cycle_goal_db.py <user_id> [session_id] [cycle_number]")
        sys.exit(1)
    user_id = sys.argv[1]
    session_id = sys.argv[2] if len(sys.argv) > 2 else None
    cycle_number = int(sys.argv[3]) if len(sys.argv) > 3 else None

    conn = await asyncpg.connect(_db_url())
    tr = conn.transaction(readonly=True)
    await tr.start()
    try:
        if session_id is None:
            session_id = await conn.fetchval("""
                SELECT id FROM session WHERE user_id = $1
                ORDER BY started_at DESC NULLS LAST LIMIT 1
            """, user_id)
            if session_id is None:
                print(f"no session for user {user_id}")
                return
        if cycle_number is None:
            cycle_number = 1 + (await conn.fetchval(
                "SELECT COALESCE(MAX(cycle_number), 0) FROM session_cycle WHERE session_id = $1",
                session_id))

        print("=" * 60)
        print(f"CYCLE GOAL PROBE — user={user_id} session={session_id} cycle={cycle_number}")
        print("=" * 60)
        s = await load_signals(conn, str(session_id), cycle_number)
        if str(s.user_id) != str(user_id):
            print(f"WARNING: session belongs to user {s.user_id}, not {user_id}")

        print("\n--- signals ---")
        print(json.dumps(asdict(s), indent=2, default=str))
        print("\n--- derived ---")
        print(f"rates (newest first): {[round(cycle_rate(c), 2) for c in s.last_cycles]}")
        print(f"level dropped (last 2): {level_dropped(s.last_cycles[:2])}")
        print(f"mistake counts since last notion cycle: {mistake_counts_since_notion(s)}")
        if s.last_story:
            print(f"last story help count: {s.last_story.help_count}")

        d = decide_cycle_goal(s)
        print("\n--- decision ---")
        print(f"goal={d.goal} rule={d.rule}")
        for r in d.reasons:
            print(f"  - {r}")
    finally:
        await tr.rollback()
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())

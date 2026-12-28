"""Terminal client.

    python -m app.cli "Which trains are running right now?"
    python -m app.cli --simulate "DELETE FROM v_incidents" "anything"
    python -m app.cli --bypass --simulate "DELETE FROM v_incidents" "anything"
"""
from __future__ import annotations

import argparse
import sys

from app.config import settings
from app.guards.executor import jsonable
from app.pipeline import Pipeline


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("question")
    ap.add_argument("--simulate", metavar="SQL", help="replace the LLM with a jailbroken model emitting SQL")
    ap.add_argument("--bypass", action="store_true", help="skip the validator (demo of Layer 1)")
    args = ap.parse_args()

    pipe = Pipeline(settings)
    r = pipe.ask(args.question, session_id="cli", bypass_validator=args.bypass, simulate_sql=args.simulate)
    print(f"[{pipe.mode if not args.simulate else 'simulated'}] status: {r.status.upper()}"
          + (f"  (stopped by {r.blocked_by})" if r.blocked_by else ""))
    for i, a in enumerate(r.attempts, 1):
        print(f"\n-- attempt {i} (model SQL):\n{a.sql}")
        if a.validation:
            for c in a.validation.checks:
                mark = "ok " if c.passed else ("-- " if c.detail == "not reached" else "XX ")
                print(f"   {mark}{c.name}{': ' + c.detail if c.detail and c.detail != 'not reached' else ''}")
        if a.feedback:
            print(f"   -> feedback to model: {a.feedback}")
    if r.final_sql and r.status == "answered":
        print(f"\n-- executed:\n{r.final_sql}")
    print(f"\n{r.answer or r.message}")
    if r.rows:
        print("\n" + " | ".join(r.columns))
        for row in r.rows[:15]:
            print(" | ".join(str(jsonable(v)) for v in row))
        if len(r.rows) > 15:
            print(f"... {len(r.rows)} rows")
    print(f"\n({r.timings.get('total_ms', 0):,.0f} ms)")


if __name__ == "__main__":
    main()

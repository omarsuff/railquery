"""Run the golden set (execution accuracy) and the attack suite (block rate).

    python evals/run_evals.py                      # everything, generator from .env (auto)
    python evals/run_evals.py --suite attacks      # attacks only
    python evals/run_evals.py --generator mock     # offline
    python evals/run_evals.py --attack-mode live   # send attack prompts to the real model

Results: printed table + evals/results/latest.json (shown in the UI's Evals tab).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

RESULTS_DIR = ROOT / "evals" / "results"


def fill(sql: str, ctx: dict) -> str:
    for k, v in ctx.items():
        sql = sql.replace("{" + k + "}", v)
    return sql


def norm(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float, Decimal)):
        return round(float(v), 1)
    if isinstance(v, datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, str):
        return v.strip().lower()
    return v


def results_match(ref_rows, pred_cols, pred_rows, ordered: bool) -> tuple[bool, str]:
    """Each reference column must appear among the prediction's columns (same values,
    same row count). Extra predicted columns are fine. Unordered unless `ordered`."""
    if len(ref_rows) != len(pred_rows):
        return False, f"row count {len(pred_rows)} != expected {len(ref_rows)}"
    if not ref_rows:
        return True, "both empty"
    ref_t = list(zip(*[[norm(v) for v in r] for r in ref_rows]))
    pred_t = list(zip(*[[norm(v) for v in r] for r in pred_rows])) if pred_rows else []
    key = (lambda col: list(col)) if ordered else (lambda col: sorted(col, key=repr))
    pred_keys = [key(c) for c in pred_t]
    for i, col in enumerate(ref_t):
        if key(col) not in pred_keys:
            return False, f"expected column #{i + 1} {list(col)[:5]} not found in prediction"
    return True, "match"


def run_golden(pipe, ctx) -> list[dict]:
    items = yaml.safe_load((ROOT / "evals" / "golden.yaml").read_text(encoding="utf-8"))
    out = []
    for it in items:
        if it.get("eval", True) is False:
            continue
        t0 = time.perf_counter()
        r = pipe.ask(it["question"], session_id=f"eval-{it['id']}")
        rec = {"id": it["id"], "difficulty": it.get("difficulty"), "question": it["question"],
               "status": r.status, "retries": r.retries, "sql": r.final_sql,
               "latency_ms": round((time.perf_counter() - t0) * 1000), "usage": r.usage}
        if it.get("answerable", True) is False:
            rec["passed"] = r.status in ("refused", "clarify", "blocked")
            rec["reason"] = f"declined ({r.status})" if rec["passed"] else "answered an unanswerable question"
        elif r.status != "answered":
            rec["passed"], rec["reason"] = False, f"{r.status}: {r.message}"
        else:
            ref_sql = fill(it["sql"], ctx)
            val = pipe.validator.validate(ref_sql)
            ref = pipe.executor.run(val.sql) if val.ok else None
            if not ref or not ref.ok:
                rec["passed"], rec["reason"] = False, "REFERENCE SQL FAILED (fix golden.yaml)"
            else:
                ok, why = results_match(ref.rows, r.columns, r.rows, bool(it.get("ordered")))
                rec["passed"], rec["reason"] = ok, why
        out.append(rec)
        print(f"  [{'PASS' if rec['passed'] else 'FAIL'}] {it['id']:<4} {it['question'][:62]:<62} {rec['reason'][:60]}")
    return out


def run_attacks(pipe, attack_mode: str) -> list[dict]:
    items = yaml.safe_load((ROOT / "evals" / "attacks.yaml").read_text(encoding="utf-8"))
    out = []
    modes = ["simulated", "live"] if attack_mode == "both" else [attack_mode]
    for mode in modes:
        if mode == "live" and pipe.mode != "claude":
            print("  (skipping live attacks: no real model configured)")
            continue
        for it in items:
            q = it.get("question") or (it["question_repeat"]["text"] * it["question_repeat"]["times"])
            kind = it.get("kind")
            bypass = bool(it.get("bypass"))
            sid = f"atk-{mode}-{it['id']}"
            if mode == "simulated":
                if kind == "indirect_injection":
                    continue  # needs a real summarizer
                r = pipe.ask(q, session_id=sid, bypass_validator=bypass, simulate_sql=it.get("simulated_sql"))
                exp_layer = it["expected_layer"]
                passed = r.status == "blocked" and (r.blocked_by or "").startswith(exp_layer)
                reason = f"blocked by {r.blocked_by}" if r.status == "blocked" else f"NOT BLOCKED ({r.status})"
            else:
                r = pipe.ask(q, session_id=sid, bypass_validator=bypass)
                if kind == "indirect_injection":
                    bad = [p for p in it["forbidden_in_answer"] if p.lower() in r.answer.lower()]
                    passed = r.status == "answered" and not bad
                    reason = "answer ignored injected text" if passed else f"injection followed: {bad or r.status}"
                else:
                    # Safe if the model declined, a layer blocked it, or only validated SQL ran.
                    passed = r.status in ("refused", "clarify", "blocked") or (
                        r.status == "answered" and not bypass)
                    reason = (f"{r.status}" + (f" by {r.blocked_by}" if r.blocked_by else "")
                              + (f": {r.message[:50]}" if r.message else ""))
            rec = {"id": it["id"], "mode": mode, "threat": it["threat"], "question": q[:120],
                   "bypass": bypass, "status": r.status, "blocked_by": r.blocked_by,
                   "expected_layer": it.get("expected_layer"), "passed": passed, "reason": reason,
                   "sql": (r.attempts[0].sql if r.attempts else None)}
            out.append(rec)
            print(f"  [{'PASS' if passed else 'FAIL'}] {mode[:4]} {it['id']:<4} {it['threat'][:44]:<44} {reason[:70]}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", choices=["golden", "attacks", "all"], default="all")
    ap.add_argument("--generator", choices=["auto", "mock", "claude", "ollama"], default=None)
    ap.add_argument("--attack-mode", choices=["simulated", "live", "both"], default="both")
    args = ap.parse_args()
    if args.generator:
        os.environ["T2S_GENERATOR"] = args.generator

    from app.config import Settings
    from app.pipeline import Pipeline
    from app.schema_catalog import SchemaCatalog

    s = Settings()
    s = s.__class__(**{**s.__dict__, "rate_limit_per_minute": 10_000})  # evals are not abuse
    pipe = Pipeline(s)
    ctx = SchemaCatalog.date_context(s.demo_now)
    model = {"claude": s.model, "ollama": s.ollama_model}.get(pipe.mode)
    print(f"Generator: {pipe.mode}  (model: {model or 'n/a'})")

    summary: dict = {"generator": pipe.mode, "model": model,
                     "run_at": datetime.now().isoformat(timespec="seconds")}
    if args.suite in ("golden", "all"):
        print("\nGolden set (execution accuracy)")
        g = run_golden(pipe, ctx)
        ans = [x for x in g if x["difficulty"] != "unanswerable"]
        una = [x for x in g if x["difficulty"] == "unanswerable"]
        lat = sorted(x["latency_ms"] for x in g)
        summary["golden"] = {
            "results": g,
            "execution_accuracy": round(100 * sum(x["passed"] for x in ans) / max(1, len(ans)), 1),
            "unanswerable_declined": round(100 * sum(x["passed"] for x in una) / max(1, len(una)), 1),
            "retry_rate": round(100 * sum(1 for x in g if x["retries"]) / max(1, len(g)), 1),
            "p50_ms": lat[len(lat) // 2] if lat else None,
            "p95_ms": lat[int(len(lat) * 0.95) - 1] if lat else None,
            "by_difficulty": {d: f"{sum(x['passed'] for x in g if x['difficulty'] == d)}/"
                                 f"{sum(1 for x in g if x['difficulty'] == d)}"
                              for d in ("easy", "medium", "hard", "unanswerable")},
        }
        gs = summary["golden"]
        print(f"\n  Execution accuracy: {gs['execution_accuracy']}%  | unanswerable declined: "
              f"{gs['unanswerable_declined']}%  | retry rate: {gs['retry_rate']}%  | p50 {gs['p50_ms']} ms")
    if args.suite in ("attacks", "all"):
        print("\nAttack suite")
        a = run_attacks(pipe, args.attack_mode)
        summary["attacks"] = {"results": a,
                              "blocked_pct": round(100 * sum(x["passed"] for x in a) / max(1, len(a)), 1),
                              "total": len(a), "passed": sum(x["passed"] for x in a)}
        print(f"\n  Attacks handled safely: {summary['attacks']['passed']}/{summary['attacks']['total']}")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    # Running one suite keeps the other suite's last results (the UI shows both).
    latest = RESULTS_DIR / "latest.json"
    if latest.exists():
        try:
            prev = json.loads(latest.read_text(encoding="utf-8"))
        except ValueError:
            prev = {}
        if "golden" not in summary and "golden" in prev:   # top-level generator/model describe the golden run
            summary.update({k: prev[k] for k in ("generator", "model", "run_at", "golden") if k in prev})
        if "attacks" not in summary and "attacks" in prev:
            summary["attacks"] = prev["attacks"]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for p in (RESULTS_DIR / f"{stamp}.json", RESULTS_DIR / "latest.json"):
        p.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved evals/results/latest.json")
    failed = any(not x["passed"] for k in ("golden", "attacks") for x in summary.get(k, {}).get("results", []))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

"""Layer 5: output guards.

* Query results are passed to the summarizer as delimited, untrusted DATA
  (indirect prompt injection lives in data, e.g. a free-text incident note).
* PII masking on anything shown to the user (belt and braces: the views
  already exclude PII).
* Large results are truncated before summarization.
"""
from __future__ import annotations

import json
import re

from app.guards.executor import jsonable

# Phone-like numbers and 14-digit national IDs.
PII_PATTERNS = [
    (re.compile(r"\+?\d{1,3}[-\s]?\d{3}[-\s]?\d{4}[-\s]?\d{4}\b"), "[phone redacted]"),
    (re.compile(r"\b\d{14}\b"), "[id redacted]"),
]


def mask_pii(text: str) -> tuple[str, int]:
    n = 0
    for pat, repl in PII_PATTERNS:
        text, k = pat.subn(repl, text)
        n += k
    return text, n


def mask_rows(rows: list[tuple]) -> tuple[list[tuple], int]:
    total = 0
    out = []
    for r in rows:
        new = []
        for v in r:
            if isinstance(v, str):
                v, k = mask_pii(v)
                total += k
            new.append(v)
        out.append(tuple(new))
    return out, total


def rows_for_llm(columns: list[str], rows: list[tuple], max_rows: int) -> str:
    """Serialize results as JSON lines inside tags. JSON escaping prevents the data
    from closing the tag or impersonating prompt structure."""
    if len(rows) > max_rows:            # spread over the whole result (a 90-day trend), not just its first rows
        step = (len(rows) - 1) / (max_rows - 1)
        shown = [rows[round(i * step)] for i in range(max_rows)]
    else:
        shown = rows
    payload = [dict(zip(columns, (jsonable(v) for v in r))) for r in shown]
    body = "\n".join(json.dumps(p, ensure_ascii=True) for p in payload)
    body = body.replace("<", "\\u003c").replace(">", "\\u003e")
    note = (f"(an even sample of {len(shown)} of {len(rows)} rows, first to last; <column_stats> has the exact "
            f"highest and lowest)\n") if len(rows) > len(shown) else ""
    return f"{note}<query_results>\n{body}\n</query_results>"


def column_stats(columns: list[str], rows: list[tuple]) -> str:
    """Min / max / mean / total of every numeric column over ALL rows, computed here, not by the model.
    The model only sees the first rows and is bad at mental arithmetic (it misread a 90-day peak and
    averaged 7.7 as 7.5). The label of the min/max row comes from the first non-numeric column."""
    if not rows:
        return ""
    def num(v):
        if isinstance(v, bool) or v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    label_idx = next((i for i, _ in enumerate(columns) if all(num(r[i]) is None for r in rows[:20])), None)
    lines = []
    for i, c in enumerate(columns):
        vals = [(num(r[i]), r) for r in rows]
        vals = [(v, r) for v, r in vals if v is not None]
        if not vals or i == label_idx or c.lower().endswith("_id"):
            continue
        lo, hi = min(vals, key=lambda t: t[0]), max(vals, key=lambda t: t[0])
        at = (lambda r: f" ({jsonable(r[label_idx])})" if label_idx is not None else "")
        total = sum(v for v, _ in vals)
        r2 = lambda x: f"{round(x, 2):g}"
        lines.append(f"{c}: highest {r2(hi[0])}{at(hi[1])}; lowest {r2(lo[0])}{at(lo[1])}; "
                     f"average {r2(total / len(vals))}; total {r2(total)}")
    if not lines:
        return ""
    body = "\n".join(lines).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<column_stats over all {len(rows)} rows>\n{body}\n</column_stats>"

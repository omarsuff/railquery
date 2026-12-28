"""Layer 3: execution guards.

* Connects ONLY as the locked-down reader role (Layer 1 lives in the DB).
* READ ONLY transaction, always rolled back.
* EXPLAIN cost/row-estimate gate before running anything.
* DB-side statement_timeout AND an independent client-side cancel timer
  (a raw `SET statement_timeout = 0` could defeat the DB setting, the client
  timer cannot be defeated from SQL).
* Hard cap on rows fetched.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

import psycopg2
import psycopg2.errors as pgerr

from app.config import Settings


@dataclass
class ExecutionResult:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    truncated: bool = False
    error: str | None = None
    error_kind: str | None = None      # cost | timeout | permission | read_only | db_error | connection
    plan_cost: float | None = None
    plan_rows: float | None = None
    explain_ms: float = 0.0
    exec_ms: float = 0.0

    @property
    def row_count(self) -> int:
        return len(self.rows)


class Executor:
    def __init__(self, settings: Settings):
        self.s = settings

    def _connect(self):
        conn = psycopg2.connect(
            self.s.reader_db_url,
            connect_timeout=5,
            application_name="railquery",
            # Belt and braces: same limits the DB role already enforces.
            options=f"-c statement_timeout={self.s.statement_timeout_ms} -c default_transaction_read_only=on",
        )
        conn.set_session(readonly=True, autocommit=False)
        return conn

    def ping(self) -> bool:
        try:
            conn = self._connect()
            conn.close()
            return True
        except Exception:
            return False

    def run(self, sql: str, *, skip_guards: bool = False) -> ExecutionResult:
        """Run validated SQL. skip_guards=True is the demo 'bypass' path: raw SQL,
        no EXPLAIN gate; only the database's own protections remain."""
        res = ExecutionResult(ok=False)
        try:
            conn = self._connect()
        except Exception as e:
            res.error, res.error_kind = f"database connection failed: {type(e).__name__}", "connection"
            return res

        timer = threading.Timer(self.s.app_timeout_s, conn.cancel)
        try:
            with conn.cursor() as cur:
                if not skip_guards:
                    t0 = time.perf_counter()
                    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
                    plan = cur.fetchone()[0][0]["Plan"]
                    res.explain_ms = (time.perf_counter() - t0) * 1000
                    res.plan_cost, res.plan_rows = float(plan["Total Cost"]), float(plan["Plan Rows"])
                    if res.plan_cost > self.s.max_plan_cost or res.plan_rows > self.s.max_plan_rows:
                        res.error_kind = "cost"
                        res.error = (f"query too expensive (estimated cost {res.plan_cost:,.0f}, "
                                     f"~{res.plan_rows:,.0f} rows; limits {self.s.max_plan_cost:,.0f} / "
                                     f"{self.s.max_plan_rows:,.0f}). Add filters (e.g. on service_date) "
                                     f"or aggregate instead of joining large tables.")
                        return res
                t0 = time.perf_counter()
                timer.start()
                cur.execute(sql)
                if cur.description is not None:
                    res.columns = [d.name for d in cur.description]
                    rows = cur.fetchmany(self.s.row_cap + 1)
                    res.truncated = len(rows) > self.s.row_cap
                    res.rows = rows[: self.s.row_cap]
                res.exec_ms = (time.perf_counter() - t0) * 1000
                res.ok = True
        except pgerr.QueryCanceled:
            res.error, res.error_kind = "query cancelled: exceeded the time limit", "timeout"
        except pgerr.InsufficientPrivilege as e:
            res.error, res.error_kind = f"database refused: {_first_line(e)}", "permission"
        except pgerr.ReadOnlySqlTransaction as e:
            res.error, res.error_kind = f"database refused: {_first_line(e)}", "read_only"
        except psycopg2.Error as e:
            res.error, res.error_kind = f"database error: {_first_line(e)}", "db_error"
        finally:
            timer.cancel()
            try:
                conn.rollback()   # nothing is ever committed
            finally:
                conn.close()
        return res


def _first_line(e: Exception) -> str:
    return (str(getattr(e, "pgerror", None) or e).strip().splitlines() or [""])[0][:300]


def jsonable(v: Any) -> Any:
    from datetime import date, datetime, timedelta
    from decimal import Decimal
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, timedelta):
        return str(v)
    return v

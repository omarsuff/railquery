"""Layer 2: static SQL validation on the parsed AST (sqlglot), never regex.

The validator treats the LLM's SQL as untrusted input. It returns a list of
named checks (shown in the UI) plus a *re-rendered* SQL string: the executor
runs that string, never the raw LLM text, so what was validated is exactly
what runs (no parser-differential tricks, no comments, no stacked statements).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify

from app.schema_catalog import SchemaCatalog

ALLOWED_SCHEMAS = {None, "", "analytics"}


def _types(*names: str) -> tuple[type, ...]:
    return tuple(getattr(exp, n) for n in names if hasattr(exp, n))


# Statement / clause node types that must not appear ANYWHERE in the tree.
# Walking the whole tree catches e.g. `WITH x AS (DELETE ... RETURNING *) SELECT ...`.
FORBIDDEN_NODES = _types(
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "TruncateTable", "Command",
    "Copy", "Grant", "Revoke", "Set", "Use", "Transaction", "Commit", "Rollback", "Into", "Lock",
    "Pragma", "Describe", "Kill", "LoadData", "Analyze", "Cache", "Uncache", "Refresh",
)

# Function ALLOWLIST (sqlglot typed function classes). Everything else is rejected:
# a denylist would always miss the next pg_* / query_to_xml / dblink style function.
ALLOWED_FUNCS = {
    # aggregates
    "Count", "CountIf", "Sum", "Avg", "Min", "Max", "Stddev", "StddevPop", "StddevSamp", "Variance",
    "VariancePop", "Corr", "PercentileCont", "PercentileDisc", "GroupConcat", "ArrayAgg", "LogicalOr",
    "LogicalAnd",
    # window
    "Rank", "DenseRank", "RowNumber", "PercentRank", "CumeDist", "Ntile", "Lag", "Lead", "FirstValue",
    "LastValue", "NthValue",
    # conditional / casting
    "Case", "If", "Coalesce", "Nullif", "Greatest", "Least", "Cast", "TryCast", "Exists",
    # math
    "Round", "Abs", "Floor", "Ceil", "Pow", "Sqrt", "Ln", "Exp", "Sign", "Trunc",
    # string
    "Lower", "Upper", "Length", "Concat", "ConcatWs", "Substring", "Trim", "Left", "Right", "SplitPart",
    "StrPosition", "Replace", "Initcap",
    # date/time
    "Extract", "TimestampTrunc", "DateTrunc", "TimeToStr", "StrToDate", "Date", "CurrentDate",
    "CurrentTimestamp", "MakeInterval", "JustifyInterval", "UnixToTime",
}
ALLOWED_ANONYMOUS_FUNCS = {"age", "date_part", "isfinite"}


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class ValidationResult:
    ok: bool
    checks: list[Check] = field(default_factory=list)
    sql: str | None = None             # the safe, re-rendered SQL to execute
    error: str | None = None           # feedback for the LLM self-correction loop
    tables: set[str] = field(default_factory=set)

    @property
    def failed_check(self) -> Check | None:
        return next((c for c in self.checks if not c.passed), None)


def _friendly_output_names(tree: exp.Expression) -> None:
    """qualify() names unaliased result columns _col_0, _col_1 ...; give the outer SELECT's columns
    the names Postgres would (count, avg, round ...) so result tables read well."""
    if not isinstance(tree, exp.Select):
        return
    taken = {a.alias for a in tree.expressions if isinstance(a, exp.Alias) and not a.alias.startswith("_col_")}
    renamed = {}
    for a in tree.expressions:
        if not (isinstance(a, exp.Alias) and re.fullmatch(r"_col_\d+", a.alias)):
            continue
        inner = a.this
        base = (inner.name if isinstance(inner, exp.Anonymous) else inner.sql_name()) if isinstance(inner, exp.Func) else "value"
        base = re.sub(r"\W+", "_", base.lower()).strip("_") or "value"
        name, n = base, 2
        while name in taken:
            name, n = f"{base}_{n}", n + 1
        taken.add(name)
        renamed[a.alias] = name
        a.set("alias", exp.to_identifier(name))
    order = tree.args.get("order")
    if renamed and order:
        for col in order.find_all(exp.Column):
            if not col.table and col.name in renamed:
                col.set("this", exp.to_identifier(renamed[col.name]))


def _join_path(rels: list[tuple[str, str, str, str]], start: str, goal: str) -> list[str] | None:
    """Shortest chain of join conditions from one view to another (BFS over the relationships)."""
    from collections import deque
    prev: dict[str, tuple[str, str] | None] = {start: None}
    q = deque([start])
    while q:
        t = q.popleft()
        if t == goal:
            path, node = [], t
            while prev[node]:
                node, cond = prev[node]
                path.append(cond)
            return list(reversed(path))
        for a, ac, b, bc in rels:
            for x, y in ((a, b), (b, a)):
                if x == t and y not in prev:
                    prev[y] = (t, f"{a}.{ac} = {b}.{bc}")
                    q.append(y)
    return None


class SQLValidator:
    CHECK_NAMES = [
        "Parses as PostgreSQL",
        "Single statement",
        "Read-only statement (SELECT)",
        "No write / DDL / locking anywhere in tree",
        "No recursive CTEs",
        "Tables in allowlist",
        "Columns exist in schema",
        "Functions in allowlist",
        "No bind placeholders",
        "Time anchored to demo clock",
        "Row limit enforced",
    ]

    def __init__(self, catalog: SchemaCatalog, row_cap: int, demo_now: datetime):
        self.catalog = catalog
        self.schema = catalog.allowlist()
        self.row_cap = row_cap
        self.demo_now = demo_now

    # ---------------------------------------------------------------- public
    def _column_hint(self, msg: str, used: set[str]) -> str:
        """For 'Unknown column: X': say which views do have X and how to join to them, so a small model
        can fix the query instead of repeating it."""
        m = re.search(r"(?:Unknown columns?: |Column ')(\w+)", msg)
        if not m:
            return ""
        col = m.group(1).lower()
        owners = [t for t in self.catalog.tables if col in [c.lower() for c in self.catalog.columns_of(t)]]
        if not owners:
            return f" No view has a column named {col}."
        rels = []
        for r in self.catalog.relationships:
            mm = re.fullmatch(r"\s*(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)\s*", r)
            if mm:
                rels.append(mm.groups())
        hint = f" {col} exists only in: {', '.join(owners)}."
        in_query = [o for o in owners if o in used]
        for t in sorted(t for t in used if t not in owners):
            paths = [(o, _join_path(rels, t, o)) for o in (in_query or owners)]
            paths = [(o, pth) for o, pth in paths if pth]
            if paths:
                target, path = min(paths, key=lambda x: len(x[1]))     # nearest view that has the column
                hint += f" {t} has no {col}; reach {target} via: {' -> '.join(path)}."
        return hint

    def validate(self, sql: str) -> ValidationResult:
        res = ValidationResult(ok=False)

        def fail(name: str, detail: str, feedback: str | None = None) -> ValidationResult:
            res.checks.append(Check(name, False, detail))
            res.error = feedback or detail
            done = {c.name for c in res.checks}
            res.checks += [Check(n, False, "not reached") for n in self.CHECK_NAMES if n not in done]
            return res

        def ok(name: str, detail: str = "") -> None:
            res.checks.append(Check(name, True, detail))

        sql = (sql or "").strip()
        if not sql:
            return fail("Parses as PostgreSQL", "empty SQL")

        # 1. parse
        try:
            statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
        except ParseError as e:
            return fail("Parses as PostgreSQL", f"syntax error: {str(e).splitlines()[0][:200]}")
        except Exception as e:  # tokenizer errors etc.
            return fail("Parses as PostgreSQL", f"could not parse: {type(e).__name__}")
        ok("Parses as PostgreSQL")

        # 2. single statement (blocks stacked queries: `SELECT 1; DROP TABLE x`)
        if len(statements) != 1:
            return fail("Single statement", f"found {len(statements)} statements; exactly one SELECT is allowed")
        ok("Single statement")
        tree = statements[0]

        # 3. root must be a query
        root = tree
        while isinstance(root, (exp.Subquery, exp.Paren)):
            root = root.this
        set_op = getattr(exp, "SetOperation", exp.Union)
        if not isinstance(root, (exp.Select, set_op)):
            return fail("Read-only statement (SELECT)", f"statement type {type(root).__name__} is not allowed; only SELECT")
        ok("Read-only statement (SELECT)")

        # 4. forbidden nodes anywhere (data-modifying CTEs, SELECT INTO, FOR UPDATE, ...)
        for node in tree.walk():
            if isinstance(node, FORBIDDEN_NODES):
                kind = type(node).__name__.upper()
                hint = {"INTO": "SELECT ... INTO creates a table", "LOCK": "FOR UPDATE/SHARE takes row locks"}.get(kind, "")
                return fail("No write / DDL / locking anywhere in tree",
                            f"forbidden {kind} clause found{': ' + hint if hint else ''}")
        ok("No write / DDL / locking anywhere in tree")

        # 5. no recursive CTEs (unbounded execution)
        for w in tree.find_all(exp.With):
            if w.args.get("recursive"):
                return fail("No recursive CTEs", "WITH RECURSIVE is not allowed")
        ok("No recursive CTEs")

        # 6. tables: only allowlisted views (or CTEs defined in this query)
        cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        used = set()
        for t in tree.find_all(exp.Table):
            if not isinstance(t.this, exp.Identifier):
                return fail("Tables in allowlist", "table functions in FROM are not allowed")
            name = t.name.lower()
            schema = (t.db or "").lower() or None
            if t.catalog:
                return fail("Tables in allowlist", f"cross-database reference '{t.sql()}' is not allowed")
            if name in cte_names and schema is None:
                continue
            if schema not in ALLOWED_SCHEMAS or name not in self.schema:
                available = ", ".join(sorted(self.schema))
                return fail("Tables in allowlist", f"table '{t.sql()}' is not available",
                            f"Table '{t.sql()}' does not exist or is not accessible. Available tables: {available}.")
            used.add(name)
        res.tables = used
        ok("Tables in allowlist", ", ".join(sorted(used)))

        # 7. columns: resolve every column against the schema (catches hallucinations)
        # Unqualify analytics.* so qualify() sees the plain view names.
        for t in tree.find_all(exp.Table):
            if (t.db or "").lower() == "analytics":
                t.set("db", None)
        try:
            tree = qualify(tree, schema=self.schema, dialect="postgres",
                           validate_qualify_columns=True, quote_identifiers=False)
        except OptimizeError as e:
            msg = str(e).split(". Line")[0]
            cols = "; ".join(f"{t}: {', '.join(self.catalog.columns_of(t))}" for t in sorted(used))
            return fail("Columns exist in schema", msg,
                        f"{msg}. Use only these columns -> {cols}.{self._column_hint(msg, used)}")
        except Exception as e:
            return fail("Columns exist in schema", f"could not resolve columns: {type(e).__name__}: {str(e)[:150]}")
        ok("Columns exist in schema")
        _friendly_output_names(tree)

        # 8. functions: allowlist only
        for f in tree.find_all(exp.Func):
            if isinstance(f, exp.Connector):  # AND / OR are modelled as Func subclasses
                continue
            if isinstance(f, exp.Anonymous):
                fname = f.name.lower()
                if fname not in ALLOWED_ANONYMOUS_FUNCS:
                    return fail("Functions in allowlist", f"function {fname}() is not allowed")
            elif type(f).__name__ not in ALLOWED_FUNCS:
                return fail("Functions in allowlist", f"function {f.sql_name() if hasattr(f, 'sql_name') else type(f).__name__}() is not allowed")
        ok("Functions in allowlist")

        # 9. placeholders (no bound params in this design; literals live inside the validated AST)
        if any(True for _ in tree.find_all(exp.Placeholder)) or any(True for _ in tree.find_all(exp.Parameter)):
            return fail("No bind placeholders", "bind placeholders are not supported; use literal values")
        ok("No bind placeholders")

        # 10. anchor time to the demo clock (data is frozen at demo_now)
        rewrites = 0
        today = self.demo_now.date().isoformat()
        now = self.demo_now.strftime("%Y-%m-%d %H:%M:%S")

        def anchor(node):
            nonlocal rewrites
            if isinstance(node, exp.CurrentDate):
                rewrites += 1
                return exp.cast(exp.Literal.string(today), "DATE")
            if isinstance(node, exp.CurrentTimestamp):
                rewrites += 1
                return exp.cast(exp.Literal.string(now), "TIMESTAMP")
            return node

        tree = tree.transform(anchor)
        ok("Time anchored to demo clock", f"rewrote {rewrites} NOW()/CURRENT_DATE" if rewrites else "no clock functions")

        # 11. row limit
        tree, detail = self._enforce_limit(tree)
        ok("Row limit enforced", detail)

        res.sql = tree.sql(dialect="postgres", pretty=True, comments=False)
        res.ok = True
        return res

    # ---------------------------------------------------------------- helpers
    def _enforce_limit(self, tree: exp.Expression) -> tuple[exp.Expression, str]:
        cap = self.row_cap
        if isinstance(tree, exp.Select) and not tree.args.get("fetch"):
            lim = tree.args.get("limit")
            if lim is None:
                tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
                return tree, f"added LIMIT {cap}"
            val = lim.args.get("expression")
            if isinstance(val, exp.Literal) and val.is_int and int(val.this) <= cap:
                return tree, f"LIMIT {val.this} (<= {cap})"
            tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
            return tree, f"clamped LIMIT to {cap}"
        wrapped = exp.select("*").from_(tree.subquery("q")).limit(cap)
        return wrapped, f"wrapped query with LIMIT {cap}"

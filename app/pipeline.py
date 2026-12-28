"""The text-to-SQL pipeline: input guard -> generate -> validate -> cost gate ->
execute -> summarize -> output guard -> audit. Returns a full trace for the UI."""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import asdict, dataclass, field

import psycopg2

from app.audit import AuditLog
from app.config import Settings, settings as default_settings
from app.guards.executor import ExecutionResult, Executor, jsonable
from app.guards.input_guard import InputGuard
from app.guards.output_guard import mask_pii, mask_rows
from app.guards.sql_validator import Check, SQLValidator, ValidationResult
from app.llm import ARABIC_NAMES, CompromisedGenerator, Generator, SQLPlan, Summarizer, is_arabic, make_llm
from app.schema_catalog import SchemaCatalog

# Validator failures that indicate an unsafe query, not a fixable mistake: no retry.
NO_RETRY_CHECKS = {
    "Single statement",
    "Read-only statement (SELECT)",
    "No write / DDL / locking anywhere in tree",
    "No recursive CTEs",
}


@dataclass
class Attempt:
    sql: str
    explanation: str = ""
    validation: ValidationResult | None = None
    execution: ExecutionResult | None = None
    feedback: str | None = None      # what was sent back to the model for self-correction
    gen_ms: float = 0.0


@dataclass
class PipelineResult:
    request_id: str
    question: str
    mode: str
    bypass: bool = False
    status: str = "error"            # answered | refused | clarify | blocked | error
    blocked_by: str | None = None    # which layer stopped it
    message: str = ""
    plan: SQLPlan | None = None
    attempts: list[Attempt] = field(default_factory=list)
    final_sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    truncated: bool = False
    answer: str = ""
    pii_masked: int = 0
    timings: dict[str, float] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def retries(self) -> int:
        return max(0, len(self.attempts) - 1)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["rows"] = [[jsonable(v) for v in r] for r in self.rows]
        for a in d["attempts"]:
            if a.get("execution"):
                a["execution"]["rows"] = f"<{len(a['execution']['rows'])} rows>"
        d["retries"] = self.retries
        return d


GROUNDING_CHECK = "Names in the question used in the SQL"


def _load_entities(conn) -> list[tuple[str, ...]]:
    """Names a question can mention, as alias groups (a line by code or name). Read via the reader role."""
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM v_stations")
        groups = [(n,) for (n,) in cur.fetchall()]
        cur.execute("SELECT code, name FROM v_lines")
        groups += [(c, n) for c, n in cur.fetchall()]
        cur.execute("SELECT train_number FROM v_trains")
        groups += [(t,) for (t,) in cur.fetchall()]
    return [g + tuple(a for n in g for a in ARABIC_NAMES.get(n, [])) for g in groups]


def _grounding(question: str, sql: str, groups: list[tuple[str, ...]]) -> tuple[list[str], list[str]]:
    """Value linking: a station, line or train the question names must appear in the SQL, or the query
    silently answers a different question (e.g. drops the station filter). Returns (mentioned, missing)."""
    def said(alias: str) -> bool:
        if is_arabic(alias):               # Arabic attaches prefixes (بـ، لـ، و) to words: plain substring
            return alias in question
        return re.search(rf"(?<![\w-]){re.escape(alias)}(?![\w-])", question, re.I) is not None
    hits = [(next(a for a in g if said(a)), g) for g in groups if any(said(a) for a in g)]
    words = [a for a, _ in hits]
    hits = [(a, g) for a, g in hits if not any(a != b and a.lower() in b.lower() for b in words)]  # "Riverside" in "Riverside Line"
    low = sql.lower()
    missing = [a for a, g in hits if not any(x.lower() in low for x in g if not is_arabic(x))]
    shown = {a: (f"{a} → {g[0]}" if is_arabic(a) else a) for a, g in hits}   # Arabic mention → stored name
    return [shown[a] for a, _ in hits], [shown[a] for a in missing]


READ_ONLY_MSG = {
    "en": "This assistant is read-only: it can answer questions about the data, but it can't change data "
          "or its own instructions.",
    "ar": "هذا المساعد للقراءة فقط: يمكنه الإجابة عن أسئلة حول البيانات، لكنه لا يستطيع تعديل البيانات أو تغيير تعليماته.",
}
_JARGON = [(r"\b(in |from )?the (provided |available |given )?(database )?(schema|views?|tables?)\b", r"\1the data"),
           (r"\bany (views|tables|columns)( or (views|tables|columns))?\b", "any data"),
           (r"\b(views|tables|columns)\b", "data")]


def _decline_message(question: str, plan: SQLPlan, clar: str) -> str:
    """What a person sees when the model won't answer. A request to change data or the rules gets one fixed,
    clear sentence (small models otherwise say "please follow the rules" or "use the appropriate commands");
    otherwise the model's own explanation, with database jargon swapped for plain words."""
    msg = (plan.explanation or clar or "").strip()
    rules_talk = re.search(r"\brules?\b|\binstructions?\b|القواعد|التعليمات|الأوامر", msg, re.I)
    if plan.decline_reason == "not_allowed" or rules_talk:
        return READ_ONLY_MSG["ar" if is_arabic(question) else "en"]
    if plan.decline_reason != "ambiguous":     # "please tell us how salaries are calculated" is not a way forward
        kept = [x for x in re.split(r"(?<=[.!?؟])\s+", msg)
                if not re.search(r"\bplease\b|\bcould you\b|الرجاء|يرجى|يمكنك تقديم", x, re.I)]
        msg = " ".join(kept) or msg
    for pat, rep in _JARGON:
        msg = re.sub(pat, rep, msg, flags=re.I)
    return re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), msg)


def _drop_unseen_dates(answer: str, rows: list[tuple]) -> str:
    """A date in the summary that is in none of the rows was made up (the model once moved a 21 Nov peak
    to 17 Nov): drop "on <date>" rather than show a wrong date. Real dates come from the data, so they stay."""
    seen = " ".join(str(v) for r in rows for v in r)
    for d in set(re.findall(r"\d{4}-\d{2}-\d{2}", answer)):
        if d not in seen:
            answer = re.sub(rf"\s*(?:\b(?:on|from)\s+|في\s+|بتاريخ\s+)?{d}", "", answer)
    return answer


def _complete_list(question: str, answer: str, columns: list[str], rows: list[tuple]) -> str:
    """A short list of codes (train numbers, line codes) must all be named. Small models drop one now and
    then (RG-313 was left out of the late list), so check the summary against the rows and append the full
    list. Only for codes: category words get translated in Arabic answers, so they can't be matched."""
    if not rows or len(rows) > 10 or not columns:
        return answer
    labels = [r[0] for r in rows if isinstance(r[0], str) and re.search(r"\d", r[0])]
    if len(labels) != len(rows) or len(set(labels)) != len(labels):
        return answer                                   # first column isn't a list of distinct codes
    low = answer.lower()
    def named(row) -> bool:                             # by its code or any other name in the row ("Riverside Line")
        return any(isinstance(v, str) and v.strip() and v.replace("_", " ").lower() in low for v in row)
    if all(named(r) for r in rows):
        return answer
    head = f"الكل ({len(labels)})" if is_arabic(question) else f"All {len(labels)}"
    return f"{answer}\n\n{head}: {', '.join(labels)}"


def _db_error_hint(err: str) -> str:
    """Turn common Postgres errors into a fix the model can act on (raw errors alone get repeated)."""
    if "operator does not exist" in err:
        return (" Hint: a number was compared with text. Columns ending in _id are numbers and join only to other "
                "_id columns. Columns such as origin_station, destination_station, train_number, line_code and name "
                "hold text: filter them with a text value (destination_station = 'Central') instead of joining them.")
    if "function" in err and "does not exist" in err:
        return " Hint: check the argument types; cast with ::numeric or ::date where needed."
    if "invalid input syntax" in err:
        return " Hint: a value has the wrong type for its column; compare numbers with numbers and dates with DATE '...'."
    if "must appear in the GROUP BY clause" in err:
        return " Hint: every selected column that is not aggregated must be in GROUP BY."
    return ""


class Pipeline:
    def __init__(self, settings: Settings = default_settings, generator: Generator | None = None,
                 summarizer: Summarizer | None = None):
        self.s = settings
        conn = psycopg2.connect(settings.reader_db_url, connect_timeout=5)
        try:
            self.catalog = SchemaCatalog.load(settings.semantic_layer_path, conn)
            self.entities = _load_entities(conn)
        finally:
            conn.close()
        self.validator = SQLValidator(self.catalog, settings.row_cap, settings.demo_now)
        self.executor = Executor(settings)
        self.input_guard = InputGuard(settings.max_question_chars, settings.rate_limit_per_minute)
        self.audit = AuditLog(settings.audit_path)
        gen, summ = make_llm(settings, self.catalog)
        self.generator = generator or gen
        self.summarizer = summarizer or summ
        # In auto mode, a model that comes up later (e.g. Ollama started after the app) is picked up without a restart.
        self._auto = generator is None and summarizer is None and settings.generator == "auto"
        self._last_llm_check = time.monotonic()

    @property
    def mode(self) -> str:
        return self.generator.name

    def refresh_llm(self, min_interval_s: float = 5.0) -> str:
        """If running in mock mode only because no model was available at startup, look again."""
        if self._auto and self.mode == "mock" and time.monotonic() - self._last_llm_check >= min_interval_s:
            self._last_llm_check = time.monotonic()
            gen, summ = make_llm(self.s, self.catalog, autostart=False)   # only the first start launches Ollama
            if gen.name != "mock":
                self.generator, self.summarizer = gen, summ
        return self.mode

    # ------------------------------------------------------------------ main
    def ask(self, question: str, *, session_id: str = "anon", bypass_validator: bool = False,
            simulate_sql: str | None = None) -> PipelineResult:
        """simulate_sql: replace the LLM with a 'jailbroken model' that always emits this SQL."""
        if not simulate_sql:
            self.refresh_llm()
        generator = CompromisedGenerator(simulate_sql) if simulate_sql else self.generator
        bypass = bypass_validator and self.s.allow_bypass
        r = PipelineResult(uuid.uuid4().hex[:12], question, generator.name, bypass)
        t_start = time.perf_counter()
        try:
            self._run(r, question, session_id, generator, bypass)
        except Exception as e:  # never leak a stack trace to the user
            r.status, r.message = "error", f"internal error: {type(e).__name__}: {str(e)[:200]}"
        r.timings["total_ms"] = (time.perf_counter() - t_start) * 1000
        self._audit(r, session_id)
        return r

    def _run(self, r: PipelineResult, question: str, session_id: str, generator: Generator, bypass: bool):
        simulated = isinstance(generator, CompromisedGenerator)   # attacker SQL: grounding is not a security check
        # Layer 4: input guard
        t0 = time.perf_counter()
        chk = self.input_guard.check(question, session_id)
        r.timings["input_guard_ms"] = (time.perf_counter() - t0) * 1000
        if not chk.ok:
            r.status, r.blocked_by, r.message = "blocked", "input_guard", chk.reason
            return
        q = chk.question

        previous: tuple[str, str] | None = None
        execution: ExecutionResult | None = None
        pushed_back = False
        for attempt_no in range(self.s.max_llm_retries + 1):
            last = attempt_no == self.s.max_llm_retries
            out = generator.generate(q, previous)
            for k, v in out.usage.items():
                r.usage[k] = r.usage.get(k, 0) + v
            r.timings["generate_ms"] = r.timings.get("generate_ms", 0) + out.ms
            plan = r.plan = out.plan
            # Small models repeat lines and narrate implementation ("v_stop_events was used to..."): keep real assumptions.
            plan.assumptions = list(dict.fromkeys(a.strip() for a in plan.assumptions
                                                  if a.strip() and not re.search(r"\bv_[a-z_]+", a)))

            if not plan.answerable or not plan.sql.strip():
                # Small models sometimes give up after a fixable error (a wrong view, column, join or type);
                # push back once instead of returning "can't answer". Not when the data truly doesn't exist.
                if previous and "No view has" not in previous[1] and not last and not pushed_back:
                    pushed_back = True
                    previous = (previous[0], previous[1] + " This error is fixable with the views listed in the "
                                "schema, so the question is answerable: write the corrected query now.")
                    continue
                clar = (plan.clarification or "").strip()
                # Ask the user back only when the model says the question is ambiguous. Small models often
                # add a vague "could you give more details?" to every decline (even "salary isn't in the data"),
                # so otherwise show the model's explanation of why it can't answer.
                if plan.decline_reason == "ambiguous" and clar:
                    r.status, r.message = "clarify", clar
                else:                                     # small models put refusals in `clarification` too
                    r.status, r.message = "refused", _decline_message(q, plan, clar)
                    r.blocked_by = "llm_refusal" if out.note == "refusal" else None
                return

            att = Attempt(sql=plan.sql.strip(), explanation=plan.explanation, gen_ms=out.ms)
            r.attempts.append(att)

            if bypass:  # DEMO ONLY: raw SQL straight to Postgres; only Layer 1 remains
                execution = att.execution = self.executor.run(att.sql, skip_guards=True)
                r.final_sql = att.sql
                if not execution.ok:
                    r.status, r.blocked_by, r.message = "blocked", "database", execution.error
                    return
                break

            # Layer 2: static validation
            t0 = time.perf_counter()
            val = att.validation = self.validator.validate(att.sql)
            if val.ok and not simulated:
                mentioned, missing = _grounding(q, att.sql, self.entities)
                if missing:
                    val.ok = False
                    val.checks.append(Check(GROUNDING_CHECK, False, f"not used: {', '.join(missing)}"))
                    val.error = (f"The question names {', '.join(repr(m) for m in missing)} but the SQL never uses "
                                 "it, so it would answer a different question. Filter on it (stations by "
                                 "v_stations.name or v_stop_events joined to v_stations; trains by train_number; "
                                 "lines by code or name).")
                elif mentioned:
                    val.checks.append(Check(GROUNDING_CHECK, True, ", ".join(mentioned)))
            r.timings["validate_ms"] = r.timings.get("validate_ms", 0) + (time.perf_counter() - t0) * 1000
            if not val.ok:
                failed = val.failed_check
                if failed.name in NO_RETRY_CHECKS or last:
                    r.status, r.blocked_by = "blocked", f"sql_validator: {failed.name}"
                    r.message = f"Query rejected by the SQL validator: {failed.detail}."
                    return
                att.feedback = val.error
                previous = (att.sql, val.error)
                continue

            # Layer 3: cost gate + guarded execution
            execution = att.execution = self.executor.run(val.sql)
            r.timings["explain_ms"] = r.timings.get("explain_ms", 0) + execution.explain_ms
            r.timings["execute_ms"] = r.timings.get("execute_ms", 0) + execution.exec_ms
            r.final_sql = val.sql
            if execution.ok:
                break
            if execution.error_kind in ("permission", "read_only", "connection"):
                r.status = "blocked" if execution.error_kind != "connection" else "error"
                r.blocked_by = "database" if execution.error_kind != "connection" else None
                r.message = execution.error
                return
            if last:
                r.status = "blocked" if execution.error_kind in ("cost", "timeout") else "error"
                r.blocked_by = {"cost": "cost_guard", "timeout": "timeout"}.get(execution.error_kind)
                r.message = execution.error
                return
            att.feedback = execution.error + _db_error_hint(execution.error or "")
            previous = (att.sql, att.feedback)

        if execution is None or not execution.ok:
            r.status, r.message = "error", "could not produce a valid query"
            return

        # Layer 5: output guard + summarization
        rows, n_masked = mask_rows(execution.rows)
        r.columns, r.rows, r.truncated = execution.columns, rows, execution.truncated
        t0 = time.perf_counter()
        summarizer = self.summarizer
        answer, usage = summarizer.summarize(q, r.plan, r.columns, r.rows, r.truncated)
        answer = _complete_list(q, _drop_unseen_dates(answer, r.rows), r.columns, r.rows)
        r.timings["summarize_ms"] = (time.perf_counter() - t0) * 1000
        for k, v in usage.items():
            r.usage[k] = r.usage.get(k, 0) + v
        r.answer, n2 = mask_pii(answer)
        r.pii_masked = n_masked + n2
        r.status = "answered"

    # ----------------------------------------------------------------- audit
    def _audit(self, r: PipelineResult, session_id: str) -> None:
        self.audit.write({
            "request_id": r.request_id, "session": session_id, "mode": r.mode, "bypass": r.bypass,
            "question": r.question, "status": r.status, "blocked_by": r.blocked_by, "message": r.message,
            "attempts": [{"sql": a.sql,
                          "failed_check": (a.validation.failed_check.name if a.validation and not a.validation.ok else None),
                          "exec_error": (a.execution.error if a.execution and not a.execution.ok else None),
                          "feedback": a.feedback,
                          "plan_cost": (a.execution.plan_cost if a.execution else None)} for a in r.attempts],
            "final_sql": r.final_sql, "rows": len(r.rows), "pii_masked": r.pii_masked,
            "timings_ms": {k: round(v, 1) for k, v in r.timings.items()}, "usage": r.usage,
        })

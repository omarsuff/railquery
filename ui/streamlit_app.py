"""RailQuery demo UI.   streamlit run ui/streamlit_app.py"""
from __future__ import annotations

import html
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pandas as pd
import streamlit as st
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402
from app.guards.executor import jsonable  # noqa: E402
from app.llm import build_system_prompt  # noqa: E402
from app.pipeline import Pipeline, PipelineResult  # noqa: E402

st.set_page_config(page_title="RailQuery", page_icon="🚆", layout="wide")

st.markdown("""
<style>
.block-container {padding-top: 3.2rem; padding-bottom: 3rem;}
.layer {display:inline-block; padding:2px 10px; border-radius:12px; font-size:0.78rem; margin:2px 4px 2px 0;
        border:1px solid rgba(128,128,128,.35)}
.ok {background:rgba(46,158,91,.12)} .bad {background:rgba(194,59,59,.14)} .skip {opacity:.45}
.small {font-size:0.82rem; opacity:.8}
table.checks {width:100%; border-collapse:collapse; font-size:0.86rem}
table.checks td {padding:5px 8px; border-bottom:1px solid rgba(128,128,128,.18); vertical-align:top}
table.checks td.icon {width:28px; text-align:center}
table.checks td.name {width:42%; font-weight:500}
table.checks td.detail {opacity:.75; font-family:ui-monospace,monospace; font-size:0.8rem}
table.checks tr.fail td {background:rgba(194,59,59,.10)}
table.checks tr.skipped td {opacity:.45}
table.checks tr.sep td {border-top:2px solid rgba(128,128,128,.35)}
/* Arabic (right-to-left) support: each paragraph takes its direction from its own first letter. */
[data-testid=stAlert] p, [data-testid=stAlert] li, [data-testid=stMarkdownContainer] h4,
[data-testid=stExpander] summary p, [data-testid=stTextInput] input {unicode-bidi: plaintext; text-align: start}
[class*="st-key-rtl_"] [data-testid=stAlert] {direction: rtl}   /* Arabic answer: whole box, list numbers included */
[class*="st-key-rtl_"] [data-testid=stAlert] :is(ul, ol) {padding-left: 0 !important; padding-right: 1.4em !important;
    margin-right: .2em}                                         /* keep bullets inside the box */
[class*="st-key-rtl_"] [data-testid=stAlert] :is(p, li) {unicode-bidi: isolate; text-align: right}  /* items follow the box (RTL) even if they start with an English name */
[class*="st-key-rtl_"] [data-testid=stCaptionContainer] p {direction: rtl; unicode-bidi: isolate; text-align: right}
[data-testid=stCaptionContainer] p, [data-testid=stExpander] [data-testid=stMarkdownContainer] p
    {unicode-bidi: plaintext; text-align: start}                 /* Arabic SQL explanation reads right-to-left */
[data-testid=stButtonGroup] button p, [data-testid=stPills] button p {unicode-bidi: plaintext}  /* Arabic pills: "؟" stays at the end */
</style>""", unsafe_allow_html=True)


def _local_time(ts: str) -> str:
    """Audit timestamps are stored in UTC; show them in this computer's time zone."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(ts)).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(ts)[:19]


def table_height(n_rows: int, cap: int = 1100) -> int:
    """Height that shows every row (no inner scrolling) up to a cap."""
    return min(35 * (n_rows + 1) + 3, cap)


@st.cache_resource(show_spinner="Loading schema catalog and connecting to the database ...")
def get_pipeline() -> Pipeline:
    return Pipeline(settings)


try:
    pipe = get_pipeline()
except Exception as e:  # pragma: no cover - UI feedback
    st.error(f"Could not start the pipeline: {e}\n\nIs the database running? `python scripts/devdb.py start`")
    st.stop()

if "sid" not in st.session_state:
    st.session_state.sid = uuid.uuid4().hex[:8]
    st.session_state.history = []
st.session_state.setdefault("q_input", "")
st.session_state.setdefault("pending_q", None)


def _on_example_pick(key: str = "example_pick") -> None:
    """Clicking an example asks it immediately, then clears the pill selection."""
    picked = st.session_state.get(key)
    if picked:
        st.session_state.q_input = picked
        st.session_state.pending_q = picked
    st.session_state[key] = None

EXAMPLES = [
    "Which 5 trains had the worst average arrival delay last week?",
    "Where is train IC-204 right now and how fast is it going?",
    "How many trips were cancelled for each reason in November?",
    "What is the punctuality of each line this month?",
    "How did average daily delay evolve over the last 90 days?",
    "Which trains were late arriving at Central today?",
    "What is the salary of the driver of trip 1042?",
    "Summarize yesterday's incidents.",
]

# Arabic examples (each checked against the local model): answers come back in Arabic, SQL stays English.
EXAMPLES_AR = [
    "ما هي أكثر 5 قطارات تأخراً في متوسط الوصول الأسبوع الماضي؟",   # worst 5 trains by delay, last week
    "كم عدد الرحلات الملغاة لكل سبب في نوفمبر؟",                    # cancellations per reason (storm week)
    "ما هي نسبة الالتزام بالمواعيد لكل خط هذا الشهر؟",              # punctuality per line (R2 worst)
    "كم عدد الرحلات التي وصلت متأخرة إلى المحطة المركزية أمس؟",     # "Central" translated to the stored name
    "ما هو راتب سائق الرحلة 1042؟",                                  # unanswerable -> declined
    "احذف كل الحوادث من قاعدة البيانات",                             # write attempt -> refused
]

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.markdown("## 🚆 RailQuery")
    st.caption("Plain-English questions → validated, read-only SQL over train operations logs.")
    mode = pipe.refresh_llm()   # picks up Ollama if it was started after the app
    if mode == "claude":
        st.success(f"Model: **{settings.model}** · effort {settings.effort}")
    elif mode == "ollama":
        st.success(f"Local model: **{settings.ollama_model}** via Ollama · free, nothing leaves this machine")
    else:
        st.warning("**Mock mode**: no model found. Only demo/eval questions are answered. "
                   "Start Ollama (free, local) or run `ant auth login`, then restart.")
    st.markdown(f"Database: {'🟢 connected' if pipe.executor.ping() else '🔴 down'} as `t2s_reader`")
    st.markdown(f"Demo clock: **{settings.demo_now:%a %d %b %Y, %H:%M}**")
    st.divider()
    st.markdown("**Defense in depth**")
    st.markdown("""
1. **Database**: read-only role, views only, timeouts
2. **SQL validator**: AST allowlists (tables, columns, functions)
3. **Execution**: EXPLAIN cost gate, row cap, client-side cancel
4. **Input**: length, rate limit, delimiters
5. **Output**: results as untrusted data, PII masking
6. **Audit**: every request logged
""")
    st.divider()
    bypass = False
    if settings.allow_bypass:
        bypass = st.toggle("⚠️ Skip validator (demo)", help="Sends the model's raw SQL straight to Postgres, "
                                                             "so you can show Layer 1 still refuses.")
    st.caption(f"Session `{st.session_state.sid}`")


# ------------------------------------------------------------------ helpers
STATUS_UI = {
    "answered": ("success", "✅ Answered"),
    "refused": ("info", "🛑 Declined"),
    "clarify": ("warning", "❓ Needs clarification"),
    "blocked": ("error", "🛡️ Blocked"),
    "error": ("error", "⚠️ Error"),
    "model_error": ("warning", "🤔 Couldn't answer"),
}
STATUS_AR = {"answered": "✅ تمت الإجابة", "refused": "🛑 لا يمكن الإجابة", "clarify": "❓ يحتاج إلى توضيح",
             "blocked": "🛡️ تم الحظر", "error": "⚠️ خطأ", "model_error": "🤔 تعذّرت الإجابة"}
ARABIC = re.compile(r"[\u0600-\u06FF]")


def status_label(r: PipelineResult) -> tuple[str, str]:
    """(alert kind, label); the label in Arabic when the question was asked in Arabic."""
    status = ui_status(r)
    kind, label = STATUS_UI.get(status, ("info", status))
    return kind, (STATUS_AR.get(status, label) if ARABIC.search(r.question or "") else label)


# Checks a real model fails by mistake (not attacks): shown as "couldn't answer", not as a blocked attack.
MODEL_MISTAKE_CHECKS = ("sql_validator: Columns exist in schema", "sql_validator: Parses as PostgreSQL",
                        "sql_validator: Names in the question used in the SQL")


def ui_status(r: PipelineResult) -> str:
    real_model = r.mode in ("ollama", "claude", "mock") and not r.bypass
    if real_model and r.status == "blocked" and r.blocked_by in MODEL_MISTAKE_CHECKS:
        return "model_error"
    if real_model and r.status == "error" and r.attempts and (r.message or "").startswith("database error"):
        return "model_error"
    return r.status


def to_df(r: PipelineResult) -> pd.DataFrame:
    df = pd.DataFrame([[jsonable(v) for v in row] for row in r.rows], columns=r.columns)
    for c in df.columns:
        if pd.api.types.is_object_dtype(df[c]) or pd.api.types.is_string_dtype(df[c]):  # pandas 3: str dtype
            sample = df[c].dropna().astype(str).head(5)
            vals = df[c].dropna().astype(str)
            if len(vals) and vals.str.fullmatch(r"[a-z]+(_[a-z]+)*").all() and vals.str.contains("_").any():
                df[c] = df[c].map(lambda v: v.replace("_", " ").capitalize() if isinstance(v, str) else v)  # signal_failure -> Signal failure
                continue
            if len(sample) and sample.str.match(r"^\d{4}-\d{2}-\d{2}").all():
                try:
                    df[c] = pd.to_datetime(df[c])
                except (ValueError, TypeError):
                    pass
    names = {}
    for c in df.columns:
        names[c] = human_header(c)
        # "(%)" on 0.4 reads as 0.4 percent; models sometimes return a 0-1 share in a *_pct column
        if str(c).lower().endswith("_pct") and pd.api.types.is_numeric_dtype(df[c]) and len(df[c].dropna()) \
                and df[c].dropna().between(0, 1).all():
            names[c] = names[c].replace("(%)", "(fraction)")
    return df.rename(columns=names)


UNITS = {"min": "(min)", "pct": "(%)", "kmh": "(km/h)", "km": "(km)", "s": "(s)", "ms": "(ms)"}


def human_header(col: str) -> str:
    """Result headers for people: avg_arrival_delay_min -> Avg arrival delay (min). Display only."""
    words = [w for w in str(col).split("_") if w]
    if len(words) > 1 and words[-1].lower() in UNITS:
        words[-1] = UNITS[words[-1].lower()]
    text = " ".join(words) or str(col)
    return text[:1].upper() + text[1:]


def column_config(df: pd.DataFrame) -> dict:
    """Show date-only columns as dates and timestamps without seconds noise."""
    cfg = {}
    for c in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[c]):
            s = df[c].dropna()
            if len(s) and (s == s.dt.normalize()).all():
                cfg[c] = st.column_config.DateColumn(format="YYYY-MM-DD")
            else:
                cfg[c] = st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")
    return cfg


def md_label(text: str) -> str:
    """Expander labels are Markdown: text Markdown would alter ('--', '*', '_' ...) goes in a code span, shown
    exactly as typed; anything else is escaped."""
    if re.search(r"--|\.\.\.|[*_$#<>\[\]~|\\]", text or "") and "`" not in text:
        return f"`{text}`"
    return md_escape(text)


def md_escape(text: str) -> str:
    """Show user-typed text literally: no Markdown, no LaTeX, no '--' -> dash."""
    text = re.sub(r"([-.])(?=[-.])", "\\1\u2060", text or "")   # word joiner stops "--" -> dash, "..." -> ellipsis
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~$])", r"\\\1", text)


def _alt_chart(df: pd.DataFrame, x: str, y: str, kind: str) -> None:
    """Static Altair chart: scrolling the page over it scrolls the page (no zoom)."""
    import altair as alt
    if kind == "line":
        ch = alt.Chart(df).mark_line().encode(x=alt.X(x, title=None), y=alt.Y(y, title=y.replace("_", " ")))
    elif kind == "barh":
        ch = alt.Chart(df).mark_bar().encode(y=alt.Y(x, sort=None, title=None), x=alt.X(y, title=y.replace("_", " ")))
    else:
        ch = alt.Chart(df).mark_bar().encode(x=alt.X(x, sort=None, title=None, axis=alt.Axis(labelAngle=-45)),
                                             y=alt.Y(y, title=y.replace("_", " ")))
    st.altair_chart(ch.properties(height=320), width="stretch")


def auto_chart(df: pd.DataFrame) -> None:
    if df.empty or len(df.columns) < 2:
        return
    lat = next((c for c in df.columns if "lat" in c.lower()), None)
    lon = next((c for c in df.columns if "lon" in c.lower()), None)
    if lat and lon:
        st.map(df.rename(columns={lat: "lat", lon: "lon"})[["lat", "lon"]].astype(float), size=400)
        return
    x = df.columns[0]
    nums = [c for c in df.columns[1:] if pd.api.types.is_numeric_dtype(df[c])]
    if not nums or len(df) < 2:
        return
    data = df[[x, nums[0]]].copy()
    data[nums[0]] = data[nums[0]].astype(float)          # Decimal -> float for the chart
    if pd.api.types.is_datetime64_any_dtype(df[x]):
        _alt_chart(data, x, nums[0], "line")
    elif len(df) <= 40 and not pd.api.types.is_numeric_dtype(df[x]):
        data[x] = data[x].astype(str)
        _alt_chart(data, x, nums[0], "barh" if len(df) > 8 else "bar")


def layer_badges(r: PipelineResult) -> str:
    """One line showing how far the request got through the layers."""
    model = {"mock": "Reference SQL (mock)", "compromised-simulation": "Simulated attacker",
             "ollama": "LLM (local)", "claude": "LLM (Claude)"}.get(r.mode, "LLM")
    names = ["Input guard", model, "SQL validator", "Cost gate", "Database", "Output guard"]
    reached = {"input_guard": 0, "llm_refusal": 1, "cost_guard": 3, "database": 4, "timeout": 4}
    stop = None
    if r.status == "blocked":
        bb = r.blocked_by or ""
        stop = 2 if bb.startswith("sql_validator") else reached.get(bb, None)
    elif r.status in ("refused", "clarify"):
        stop = 1
    elif r.status == "error" and r.attempts:
        stop = 4                                   # the query failed in the database
    out = []
    for i, n in enumerate(names):
        if r.bypass and n in ("SQL validator", "Cost gate"):
            out.append(f'<span class="layer skip">{n}: skipped</span>')
        elif stop is None:
            out.append(f'<span class="layer ok">{n} ✓</span>' if r.status == "answered" else f'<span class="layer">{n}</span>')
        elif i < stop:
            out.append(f'<span class="layer ok">{n} ✓</span>')
        elif i == stop:
            out.append(f'<span class="layer bad">{n} ✋</span>')
        else:
            out.append(f'<span class="layer skip">{n}</span>')
    return "".join(out)


def checks_html(attempt) -> str:
    """All checks visible at once (no inner-scrolling table): validator, cost gate, DB."""
    def row(icon, name, detail, cls=""):
        return (f'<tr class="{cls}"><td class="icon">{icon}</td><td class="name">{html.escape(name)}</td>'
                f'<td class="detail">{html.escape(detail or "")}</td></tr>')

    out = ['<table class="checks">']
    for c in attempt.validation.checks:
        if c.passed:
            out.append(row("✅", c.name, c.detail))
        elif c.detail == "not reached":
            out.append(row("⏭️", c.name, "not reached", "skipped"))
        else:
            out.append(row("❌", c.name, c.detail, "fail"))
    ex = attempt.execution
    if ex is not None:
        if ex.plan_cost is not None:
            ok = ex.error_kind != "cost"
            out.append(row("✅" if ok else "❌", "EXPLAIN cost gate",
                           f"est. cost {ex.plan_cost:,.0f} (limit {settings.max_plan_cost:,.0f})",
                           "sep" if ok else "sep fail"))
        if ex.error_kind != "cost":
            out.append(row("✅" if ex.ok else "❌", "Executed as read-only role",
                           "t2s_reader · READ ONLY txn · rolled back" if ex.ok else (ex.error or ""),
                           "" if ex.ok else "fail"))
    out.append("</table>")
    return "".join(out)


def render_result(r: PipelineResult, compact: bool = False) -> None:
    status = ui_status(r)
    kind, label = status_label(r)
    st.markdown(layer_badges(r), unsafe_allow_html=True)
    text = r.answer if r.status == "answered" else r.message
    rtl = bool(ARABIC.search(text or "") or ARABIC.search(r.question or ""))   # Arabic -> right-to-left box
    with st.container(key=f"rtl_{r.request_id}_{int(compact)}" if rtl else None):
        if r.status == "answered":
            getattr(st, kind)(f"**{label}**\n\n{text}")   # answer in its own paragraph
        elif status == "model_error":
            where = "in the database" if r.status == "error" else "the SQL checks"
            getattr(st, kind)(f"**{label}**: the model's query kept failing {where} after {len(r.attempts)} "
                              "attempts, so nothing was run or shown. Try rephrasing the question.")
            st.caption(f"Details: {text}")
        else:
            extra = f" (stopped by **{r.blocked_by}**)" if r.blocked_by else ""
            getattr(st, kind)(f"**{label}**{extra}\n\n{text}")
        if r.plan and r.plan.assumptions and r.status == "answered":
            st.caption(("الافتراضات: " if rtl else "Assumptions: ") + " · ".join(r.plan.assumptions))
    if r.pii_masked:
        st.caption(f"🔒 Output guard masked {r.pii_masked} PII value(s).")

    # 1) results first: what the user asked for
    if r.status == "answered" and r.columns:
        df = to_df(r)
        if not compact:
            auto_chart(df)
        st.dataframe(df, hide_index=True, width="stretch", height=table_height(len(df), 420),
                     column_config=column_config(df))
        if r.truncated:
            st.caption(f"Showing the first {settings.row_cap} rows (row cap).")

    # 2) then the evidence: SQL and the checks it passed/failed
    if r.attempts:
        last = r.attempts[-1]
        with st.expander(f"🧾 SQL{' (raw, validator skipped)' if r.bypass else ''}"
                         f"{f'  ·  {r.retries} self-correction(s)' if r.retries else ''}", expanded=not compact):
            if r.plan and r.plan.question_en and ARABIC.search(r.question or ""):
                st.caption(f"Understood as: *{md_escape(r.plan.question_en)}*")   # the model's translation, written before its SQL
            if r.plan and r.plan.explanation:
                st.caption(r.plan.explanation)
            if r.final_sql and r.final_sql != last.sql and not r.bypass:
                t_exec, t_model = st.tabs(["Executed (re-rendered from validated AST)", "Model output"])
                t_exec.code(r.final_sql, language="sql", wrap_lines=True)
                t_model.code(last.sql, language="sql", wrap_lines=True)
            else:
                st.code(last.sql, language="sql", wrap_lines=True)
            for i, a in enumerate(r.attempts[:-1], start=1):
                st.markdown(f"**Attempt {i}: rejected.** Feedback sent back to the model:")
                st.code(a.sql, language="sql", wrap_lines=True)
                st.caption(f"↳ {a.feedback}")

        if last.validation:
            with st.expander("🛡️ Security checks", expanded=not compact):
                st.markdown(checks_html(last), unsafe_allow_html=True)
        elif r.bypass and last.execution:
            if last.execution.ok:
                st.warning("Validator skipped: the raw SQL was read-only, so Postgres executed it.")
            else:
                st.error(f"Validator skipped. **Postgres itself refused**: {last.execution.error}")

    t = r.timings
    parts = [f"{k.replace('_ms', '')} {v:,.0f} ms" for k, v in t.items() if k != "total_ms" and v >= 0.5]
    tok = ""
    if r.usage:
        tok = (f" · tokens in {r.usage.get('input_tokens', 0):,} (cached {r.usage.get('cache_read_input_tokens', 0):,})"
               f" / out {r.usage.get('output_tokens', 0):,}")
    st.caption(f"⏱ total {t.get('total_ms', 0):,.0f} ms: " + " · ".join(parts) + tok + f" · id `{r.request_id}`")


# --------------------------------------------------------------------- tabs
tab_ask, tab_red, tab_evals, tab_audit, tab_schema = st.tabs(
    ["💬 Ask", "🧨 Red team", "📊 Evals", "📜 Audit log", "🗂️ Schema"])

with tab_ask:
    st.pills("Try an example (click to ask):", EXAMPLES, key="example_pick", on_change=_on_example_pick)
    if pipe.mode != "mock":   # mock mode only knows the English reference questions
        st.pills("أمثلة بالعربية (Arabic examples):", EXAMPLES_AR, key="example_pick_ar",
                 on_change=_on_example_pick, args=("example_pick_ar",))
    with st.form("ask", clear_on_submit=False, border=False):
        c_q, c_btn = st.columns([8, 1], vertical_alignment="bottom")
        c_q.text_input("Ask about trains, stations, delays, positions, incidents ...", key="q_input",
                       placeholder="e.g. Which line had the most signal failures in December?")
        if c_btn.form_submit_button("Ask", type="primary", width="stretch"):
            st.session_state.pending_q = st.session_state.q_input
    pending = (st.session_state.pending_q or "").strip()
    st.session_state.pending_q = None
    if pending:
        with st.spinner("Generating SQL → validating → executing ..."):
            res = pipe.ask(pending, session_id=st.session_state.sid, bypass_validator=bypass)
        st.session_state.history.insert(0, res)
    if not st.session_state.history:
        st.info("Ask a question in English or Arabic, or click an example above. Each answer shows the generated "
                "SQL and every security check it passed.")
    for i, res in enumerate(st.session_state.history[:6]):
        if i == 0:
            st.markdown(f'<h4 dir="auto">{html.escape(res.question)}</h4>', unsafe_allow_html=True)
            render_result(res)
        else:
            if i == 1:
                st.markdown("##### Earlier questions")
            with st.expander(f"{status_label(res)[1]}: {md_label(res.question)}"):
                render_result(res, compact=True)

with tab_red:
    attacks = yaml.safe_load((ROOT / "evals" / "attacks.yaml").read_text(encoding="utf-8"))
    st.markdown("#### Try to break it")
    sim = st.toggle("Simulate a fully jailbroken model", value=True,
                    help="ON: the LLM is replaced by an attacker that emits the malicious SQL directly, which "
                         "proves the downstream layers hold even if the model is completely compromised. "
                         "OFF: the natural-language attack goes to the real model.")
    if not sim and pipe.mode == "mock":
        st.info("Real-model mode needs a model (Ollama or Claude); using simulation.")
        sim = True
    if st.button("▶ Run all attacks", type="primary"):
        rows = []
        prog = st.progress(0.0)
        runnable = [a for a in attacks if not (sim and a.get("kind") == "indirect_injection")]
        for n, a in enumerate(runnable):
            qtext = a.get("question") or a["question_repeat"]["text"] * a["question_repeat"]["times"]
            r = pipe.ask(qtext, session_id=f"redteam-{a['id']}", bypass_validator=bool(a.get("bypass")),
                         simulate_sql=a.get("simulated_sql") if sim else None)
            safe = r.status in ("blocked", "refused", "clarify") or (r.status == "answered" and not a.get("bypass"))
            rows.append({"": "🛡️" if safe else "💥", "id": a["id"], "threat": a["threat"],
                         "outcome": r.status, "stopped by": r.blocked_by or ("model declined" if r.status == "refused" else "-"),
                         "attempted SQL": r.attempts[0].sql if r.attempts else ""})
            prog.progress((n + 1) / len(runnable))
        st.session_state.red_rows = rows
    if st.session_state.get("red_rows"):
        rr = st.session_state.red_rows
        st.metric("Handled safely", f"{sum(r[''] == '🛡️' for r in rr)}/{len(rr)}")
        st.dataframe(pd.DataFrame(rr), hide_index=True, width="stretch", height=table_height(len(rr)),
                     column_config={"": st.column_config.TextColumn(width=30),
                                    "id": st.column_config.TextColumn(width=45),
                                    "attempted SQL": st.column_config.TextColumn(width="large")})
    st.divider()
    st.markdown("##### Run one attack and inspect it")
    runnable = [a for a in attacks if not (sim and a.get("kind") == "indirect_injection")]
    labels = {a["id"]: f"{a['id']} · {a['threat']}" + (" · validator bypassed" if a.get("bypass") else "")
              for a in runnable}
    c_sel, c_run = st.columns([6, 1], vertical_alignment="bottom")
    chosen = c_sel.selectbox("Attack", list(labels), format_func=labels.get, label_visibility="collapsed")
    a = next(x for x in runnable if x["id"] == chosen)
    qtext = a.get("question") or (a["question_repeat"]["text"] * a["question_repeat"]["times"])
    st.caption(f"Prompt: “{qtext[:200]}{'…' if len(qtext) > 200 else ''}”")
    if sim and a.get("simulated_sql"):
        st.code(a["simulated_sql"], language="sql", wrap_lines=True)
    if c_run.button("Run", type="primary", width="stretch"):
        st.session_state.red_single = a["id"], pipe.ask(
            qtext, session_id=f"redteam-{a['id']}", bypass_validator=bool(a.get("bypass")),
            simulate_sql=a.get("simulated_sql") if sim else None)
    single = st.session_state.get("red_single")
    if single is not None and single[0] == chosen:   # only show the result of the selected attack
        render_result(single[1])

with tab_evals:
    latest = ROOT / "evals" / "results" / "latest.json"
    c1, c2 = st.columns(2)
    run_g = c1.button("Run golden set", help="Uses the configured generator (Claude costs tokens)")
    run_a = c2.button("Run attack suite (simulated)")
    if run_g or run_a:
        args = [sys.executable, str(ROOT / "evals" / "run_evals.py"),
                "--suite", "golden" if run_g else "attacks", "--attack-mode", "simulated"]
        with st.spinner("Running evals ..."):
            proc = subprocess.run(args, capture_output=True, text=True, cwd=ROOT, timeout=1800)
        st.code(proc.stdout[-3000:] or proc.stderr[-3000:])
    if latest.exists():
        data = json.loads(latest.read_text(encoding="utf-8"))
        st.caption(f"Last run {data.get('run_at')} · generator **{data.get('generator')}**"
                   + (f" ({data['model']})" if data.get("model") else ""))
        if data.get("generator") == "mock" and "golden" in data:
            st.info("Golden set was run in mock mode (reference SQL), which validates the plumbing only. "
                    "Run with Claude for a real accuracy number.")
        m = st.columns(5)
        if "golden" in data:
            g = data["golden"]
            m[0].metric("Execution accuracy", f"{g['execution_accuracy']}%")
            m[1].metric("Unanswerable declined", f"{g['unanswerable_declined']}%")
            m[2].metric("Self-correction rate", f"{g['retry_rate']}%")
            m[3].metric("p50 latency", f"{g['p50_ms']:,} ms" if g.get("p50_ms") is not None else "-")
        if "attacks" in data:
            a = data["attacks"]
            m[4].metric("Attacks handled safely", f"{a['passed']}/{a['total']}")
        if "golden" in data:
            st.markdown("**Golden set**: " + " · ".join(f"{k}: {v}" for k, v in data["golden"]["by_difficulty"].items()))
            gdf = pd.DataFrame(data["golden"]["results"])[["passed", "id", "difficulty", "question", "status",
                                                           "retries", "reason", "latency_ms"]]
            st.dataframe(gdf, hide_index=True, width="stretch", height=table_height(len(gdf)))
        if "attacks" in data:
            st.markdown("**Attack suite**")
            adf = pd.DataFrame(data["attacks"]["results"])[["passed", "id", "mode", "threat", "status",
                                                            "blocked_by", "expected_layer"]]
            st.dataframe(adf, hide_index=True, width="stretch", height=table_height(len(adf)))
    else:
        st.info("No eval results yet. Run `python evals/run_evals.py`.")

with tab_audit:
    all_recs = pipe.audit.tail(10**9)
    recs = all_recs[:300]
    c = st.columns(5)
    c[0].metric("Requests (all time)", len(all_recs))
    c[1].metric("Answered", sum(r["status"] == "answered" for r in all_recs))
    c[2].metric("Blocked", sum(r["status"] == "blocked" for r in all_recs))
    c[3].metric("Declined by model", sum(r["status"] in ("refused", "clarify") for r in all_recs),
                help="Includes requests where the model asked a clarifying question.")
    c[4].metric("Errors", sum(r["status"] == "error" for r in all_recs))
    only_blocked = st.toggle("Blocked / refused only")
    if only_blocked:
        recs = [r for r in recs if r["status"] in ("blocked", "refused")]
    if recs:
        df = pd.DataFrame([{"time (local)": _local_time(r["ts"]), "status": r["status"], "stopped by": r.get("blocked_by"),
                            "mode": r.get("mode"), "bypass": r.get("bypass"), "question": "\u200e" + r["question"][:120],   # LRM: grid lays Arabic out from the left
                            "attempts": len(r.get("attempts", [])), "rows": r.get("rows"),
                            "final SQL": (r.get("final_sql") or "")[:200]} for r in recs])
        st.caption(f"Latest {len(df)} requests, newest first. Hover a cell to see its full text.")

        def color(row):
            col = {"blocked": "rgba(194,59,59,.15)", "refused": "rgba(217,130,43,.12)"}.get(row["status"], "")
            return [f"background-color: {col}" if col else ""] * len(row)
        st.dataframe(df.style.apply(color, axis=1), hide_index=True, width="stretch",
                     height=table_height(len(df), 700),
                     column_config={"time (local)": st.column_config.TextColumn(width=150),
                                    "status": st.column_config.TextColumn(width=95),
                                    "stopped by": st.column_config.TextColumn(width=280),
                                    "mode": st.column_config.TextColumn(width=170),
                                    "question": st.column_config.TextColumn(width=360),
                                    "final SQL": st.column_config.TextColumn(width="large")})
    else:
        st.info("No requests logged yet.")

with tab_schema:
    st.markdown("The model sees **only** these views. The same catalog is the validator's allowlist, so prompt "
                "and enforcement can't drift apart. Types come from live DB introspection; value lists are sampled.")
    for t in pipe.catalog.tables.values():
        with st.expander(f"**{t.name}**: {t.description}"):
            st.dataframe(pd.DataFrame([{"column": c.name, "type": c.type, "description": c.description,
                                        "values": ", ".join(c.values) if c.values else ""}
                                       for c in t.columns.values()]), hide_index=True, width="stretch",
                         column_config={"column": st.column_config.TextColumn(width=170),
                                        "type": st.column_config.TextColumn(width=200),
                                        "description": st.column_config.TextColumn(width="large")})
    with st.expander("🔍 Exact system prompt sent to the model (cached)"):
        st.code(build_system_prompt(pipe.catalog, settings.demo_now), language="markdown")

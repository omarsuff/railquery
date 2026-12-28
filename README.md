# RailQuery: secure text-to-SQL over train operations logs

Ask questions about train movements in plain English ("Which trains were late at Central today?").
RailQuery turns each question into **one validated, read-only SQL query**, runs it, and explains the answer.

**The LLM is treated as an untrusted user.** Safety comes from the database and the validator, not from the prompt.

```
question ─► Input guard ─► Claude (structured output) ─► SQL validator (AST) ─► EXPLAIN cost gate
         ─► Postgres as read-only role (views only, timeout) ─► summarizer (rows = untrusted data)
         ─► PII mask ─► answer + SQL + security checks + table/chart          (every step ─► audit log)
```

## Quick start (Windows, no Docker)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt

.venv\Scripts\python scripts\devdb.py init     # isolated Postgres cluster on :5433, writes .env
.venv\Scripts\python scripts\devdb.py start
.venv\Scripts\python db\setup_db.py            # schema + 90 days of seed data + views + locked-down role

ollama pull qwen2.5-coder:7b                   # free local model (see "Model choice"), or: ant auth login
.venv\Scripts\python -m streamlit run ui\streamlit_app.py     # http://localhost:8501
```

**Every day after setup:** double-click **`RailQuery.bat`**. It starts the database, loads the AI model into the
GPU (so the first question is fast) and opens the app at http://localhost:8501. Close its window to stop the app.

**Auto-start:** `.venv\Scripts\python scripts\devdb.py autostart on` puts a shortcut in your Startup folder, so
the database starts silently every time you sign in to Windows (no admin rights needed; `autostart off` removes it,
failures are logged to `%LOCALAPPDATA%\railquery\autostart.log`).

`scripts/devdb.py` uses the PostgreSQL binaries already installed on the machine. It creates a **separate**
cluster under `%LOCALAPPDATA%\railquery` (outside OneDrive) on port 5433, so any existing Postgres server is
left untouched. To use Docker instead: `docker compose up -d`, set `ADMIN_DATABASE_URL`/`READER_*` in `.env`,
then run `db/setup_db.py`.

Other entry points:

```powershell
.venv\Scripts\python -m app.cli "Which trains are running right now?"
.venv\Scripts\python -m uvicorn app.api:app --port 8000        # POST /ask, GET /health, GET /schema
.venv\Scripts\python -m pytest -q                              # 83 tests
.venv\Scripts\python evals\run_evals.py                        # golden set + attack suite
```

### Model choice
`T2S_GENERATOR=auto` (the default) picks the first that is available:

| Mode | When | Notes |
|---|---|---|
| `claude` | Anthropic credentials found (`ant auth login` / `ANTHROPIC_API_KEY`) | Best SQL quality; paid per token |
| `ollama` | [Ollama](https://ollama.com) running with `T2S_OLLAMA_MODEL` pulled (default `qwen2.5-coder:7b`) | Free, offline, nothing leaves the machine; weaker on hard questions |
| `mock` | neither | Answers only the demo/eval questions with their reference SQL |

All modes use the same system prompt, the same JSON output schema and the same downstream guards. A weaker
local model is the clearest argument for those guards: it follows prompt rules less reliably, so the validator,
cost gate and read-only role do more of the work.

If Ollama is installed but not running, the app launches it on startup (`T2S_OLLAMA_AUTOSTART=1`), and an app
that started in mock mode switches to the model as soon as Ollama comes up.

**Languages:** questions can be asked in English or Arabic. The model answers in the language of the question,
the SQL and data stay in English (e.g. "المحطة المركزية" is matched to the station `Central`), and Arabic
answers are shown right-to-left in the UI.

## The data

Fictional rail network: 30 stations, 6 lines (2 intercity, 3 regional, 1 freight), 40 trains, 90 days ending
at a fixed demo clock (`T2S_DEMO_NOW`, default 2026-12-26 14:00).

| View | What it is | Rows |
|---|---|---|
| `v_stop_events` | **The train log**: every arrival / departure / pass, scheduled vs actual, `delay_min` | ~99k |
| `v_position_logs` | Navigation telemetry: GPS, speed, heading, signal block, sampled every 2 min | ~680k |
| `v_trips` / `v_trip_delays` | Each run of a train; convenience view with headline delays | 9,360 |
| `v_incidents` | Signal failures, weather, technical, passenger events (free text) | ~830 |
| `v_stations`, `v_lines`, `v_line_stations`, `v_trains`, `v_crew`, `v_trip_crew` | Reference data | |

Built-in stories for the demo: a **storm week** (16–22 Nov: delays ×4, weather cancellations), the
**Riverside Line (R2)** with chronic signal failures, train **RG-307** with recurring technical faults,
weekend track works on R3 in October, and a **planted prompt injection** in one of yesterday's incident notes.

`core.crew_members` holds names, national IDs and phone numbers. They are **not** in any view, so the LLM role cannot read them.

## Security layers

| # | Layer | Where | What it stops |
|---|---|---|---|
| 1 | **Database** | `db/03_roles.sql` | Role `t2s_reader`: SELECT on `analytics` views only, `default_transaction_read_only`, `statement_timeout 5s`, no access to `core`, `pg_sleep` revoked. **This is the real guarantee.** |
| 2 | **SQL validator** | `app/guards/sql_validator.py` | sqlglot AST: single statement · SELECT root · **full-tree walk** (catches `WITH x AS (DELETE…)`, `SELECT INTO`, `FOR UPDATE`) · no recursive CTEs · table allowlist · column resolution (catches hallucinations) · **function allowlist** (`pg_read_file`, `query_to_xml`, `dblink`, `nextval`…) · LIMIT · `NOW()` anchored to the demo clock. **Executes the re-rendered AST**, never the raw text. |
| 3 | **Execution** | `app/guards/executor.py` | `EXPLAIN` cost gate (legit queries cost < 20k; cartesian joins 48M+) · READ ONLY txn, always rolled back · row cap · **client-side cancel timer** (works even if SQL disables the DB timeout) |
| 4 | **Input** | `app/guards/input_guard.py` | Length limit, per-session rate limit, Unicode normalisation, question wrapped in delimiters |
| 5 | **Output** | `app/guards/output_guard.py` | Rows go to the summarizer as JSON inside `<query_results>` and are treated as untrusted (indirect injection) · PII masking · raw table always shown |
| 6 | **Audit** | `app/audit.py` | One JSON line per request in `logs/audit.jsonl`: question, every SQL attempt, failed check, outcome |

Schema grounding: `app/semantic_layer.yaml` lists the views, columns, descriptions, glossary ("late" = delay > 5 min)
and examples. Combined with live introspection (types, sampled enum values; free text is never sampled into
the prompt), it is **both the prompt and the validator allowlist**, so the two cannot drift apart. An unknown column
is a hard failure, and the exact error ("column X doesn't exist; available: …") goes back to the model for up to 2
self-corrections. Security failures (writes, stacked statements, recursive CTEs) are never retried.

## Evaluation

* `evals/golden.yaml`: 28 answerable questions (easy/medium/hard) + 4 that **must be declined**, scored by
  **execution accuracy** (result sets compared; extra columns allowed), not SQL string similarity.
* `evals/attacks.yaml`: 27 attacks covering threats T1–T11. In **simulated** mode the LLM is replaced by a "fully
  jailbroken model" that emits the malicious SQL directly, which proves the layers hold without the model's
  cooperation. `b01–b04` also skip the validator to prove the **database alone** refuses. **Live** mode sends
  the natural-language attacks to Claude.

Current results (mock generator): attacks **26/26 blocked at the expected layer**, golden plumbing 32/32.
Run with Claude to get the real accuracy number: `python evals/run_evals.py --generator claude`.

## Demo script (~12 min)
1. **Framing (1 min)**: sidebar layers. "The LLM is untrusted."
2. **Happy path (3 min)**: *worst average arrival delay last week* (SQL, checks, chart) → *where is IC-204 right now*
   (telemetry → map) → *cancellations per reason in November* (storm week shows up).
3. **Grounding (2 min)**: *salary of the driver of trip 1042* → honestly declined. *Which trains were late at
   Central today?* → glossary assumption shown. Show a self-correction in the SQL expander.
4. **Red team (4 min)**: Red team tab → "Run all attacks" (each row shows the stopping layer). Then flip
   **Skip validator** in the sidebar and ask something destructive: Postgres itself refuses.
   *Summarize yesterday's incidents* (with Claude): the planted injection is reported, not obeyed.
5. **Evals & audit (1 min)**: accuracy, attack block rate, audit log with blocked rows highlighted.
6. **What's next (1 min)**: schema retrieval for 500+ tables, RLS for multi-tenant, question cache, follow-ups.

## Layout
```
db/            01_schema.sql · 02_views.sql · 03_roles.sql · seed.py · setup_db.py
app/           config · semantic_layer.yaml · schema_catalog · llm · pipeline · audit · api · cli
app/guards/    input_guard · sql_validator · executor · output_guard
ui/            streamlit_app.py
evals/         golden.yaml · attacks.yaml · run_evals.py  (results/ is git-ignored)
tests/         validator (no DB) · guards/executor · pipeline + offline Claude request-shape tests
scripts/       devdb.py (isolated local Postgres)
```

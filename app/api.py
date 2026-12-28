"""HTTP API: thin wrapper over the pipeline.

    uvicorn app.api:app --port 8000
    curl -X POST localhost:8000/ask -H "content-type: application/json" \
         -d '{"question": "Which trains are running right now?"}'
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app.config import settings
from app.pipeline import Pipeline

state: dict = {}


@asynccontextmanager
async def lifespan(_: FastAPI):
    state["pipe"] = Pipeline(settings)
    yield


app = FastAPI(title="RailQuery: text-to-SQL for train operations", lifespan=lifespan)


class AskRequest(BaseModel):
    question: str = Field(max_length=4000)
    session_id: str = Field(default="api", max_length=64)
    bypass_validator: bool = False


@app.get("/health")
def health():
    pipe: Pipeline = state["pipe"]
    return {"db": pipe.executor.ping(), "generator": pipe.mode,
            "model": settings.model if pipe.mode == "claude" else None,
            "demo_now": settings.demo_now.isoformat(sep=" ")}


@app.get("/schema")
def schema():
    cat = state["pipe"].catalog
    return {t.name: {"description": t.description,
                     "columns": {c.name: {"type": c.type, "description": c.description, "values": c.values}
                                 for c in t.columns.values()}}
            for t in cat.tables.values()}


@app.post("/ask")
async def ask(req: AskRequest):
    if req.bypass_validator and not settings.allow_bypass:
        raise HTTPException(403, "bypass mode is disabled")
    pipe: Pipeline = state["pipe"]
    r = await run_in_threadpool(pipe.ask, req.question, session_id=req.session_id,
                                bypass_validator=req.bypass_validator)
    d = r.to_dict()
    return {k: d[k] for k in ("request_id", "question", "mode", "status", "blocked_by", "message", "answer",
                              "final_sql", "columns", "rows", "truncated", "retries", "timings", "usage", "plan")} | {
        "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail}
                   for c in (r.attempts[-1].validation.checks if r.attempts and r.attempts[-1].validation else [])]}

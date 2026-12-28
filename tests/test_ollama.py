"""Ollama generator/summarizer with a fake HTTP layer (no Ollama needed)."""
import json
import urllib.error

from app.config import settings
from app.llm import SQLPLAN_SCHEMA, OllamaGenerator, OllamaSummarizer, SQLPlan


def fake_post(content: str, calls: list):
    def post(url, payload, timeout):
        calls.append((url, payload))
        return {"message": {"role": "assistant", "content": content},
                "prompt_eval_count": 4000, "eval_count": 80}
    return post


def test_sends_schema_and_question(catalog_offline):
    calls = []
    plan = {"answerable": True, "sql": "SELECT COUNT(*) FROM v_trains", "explanation": "x",
            "assumptions": [], "clarification": ""}
    gen = OllamaGenerator(settings, catalog_offline, post=fake_post(json.dumps(plan), calls))
    out = gen.generate("How many trains?")
    url, payload = calls[0]
    assert url.endswith("/api/chat") and payload["stream"] is False
    assert payload["format"] == SQLPLAN_SCHEMA                    # constrained JSON output
    assert payload["options"]["num_ctx"] >= 8192                  # schema prompt must fit
    assert payload["messages"][0]["role"] == "system" and "v_trips" in payload["messages"][0]["content"]
    assert "<user_question>" in payload["messages"][1]["content"]
    assert out.plan.sql == plan["sql"] and out.usage == {"input_tokens": 4000, "output_tokens": 80}


def test_garbage_output_is_declined_not_executed(catalog_offline):
    gen = OllamaGenerator(settings, catalog_offline, post=fake_post("not json at all", []))
    out = gen.generate("anything")
    assert not out.plan.answerable and out.note == "invalid-output"


def test_server_down_gives_clear_message(catalog_offline):
    def down(url, payload, timeout):
        raise urllib.error.URLError("connection refused")
    out = OllamaGenerator(settings, catalog_offline, post=down).generate("anything")
    assert not out.plan.answerable and out.note == "llm-unavailable"
    assert "Ollama" in out.plan.explanation


def test_summarizer_falls_back_when_down():
    def down(url, payload, timeout):
        raise urllib.error.URLError("connection refused")
    plan = SQLPlan(answerable=True, sql="", explanation="", assumptions=[], clarification="")
    text, _ = OllamaSummarizer(settings, post=down).summarize("q", plan, ["n"], [(5,)], False)
    assert "5" in text

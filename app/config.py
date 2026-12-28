"""Central configuration, loaded from environment / .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # NOTE: the admin URL is intentionally NOT part of the app settings.
    reader_db_url: str = field(default_factory=lambda: os.environ.get(
        "READER_DATABASE_URL", "postgresql://t2s_reader@localhost:5433/railquery"))

    model: str = field(default_factory=lambda: os.environ.get("T2S_MODEL", "claude-opus-5-5"))
    summary_model: str = field(default_factory=lambda: os.environ.get("T2S_SUMMARY_MODEL", "claude-opus-5-5"))
    effort: str = field(default_factory=lambda: os.environ.get("T2S_EFFORT", "medium"))
    generator: str = field(default_factory=lambda: os.environ.get("T2S_GENERATOR", "auto"))
    # Local model via Ollama (free, offline): T2S_GENERATOR=ollama, or auto-detected when no Claude credentials.
    ollama_url: str = field(default_factory=lambda: os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"))
    ollama_model: str = field(default_factory=lambda: os.environ.get("T2S_OLLAMA_MODEL", "qwen2.5-coder:7b"))
    ollama_autostart: bool = field(default_factory=lambda: _bool("T2S_OLLAMA_AUTOSTART", True))  # launch Ollama if it is installed but not running

    demo_now: datetime = field(default_factory=lambda: datetime.fromisoformat(
        os.environ.get("T2S_DEMO_NOW", "2026-12-26 14:00:00")))
    allow_bypass: bool = field(default_factory=lambda: _bool("T2S_ALLOW_BYPASS", True))

    # Guard thresholds
    max_question_chars: int = 500
    rate_limit_per_minute: int = 10
    max_llm_retries: int = 2
    row_cap: int = 1000
    max_plan_cost: float = 1_000_000.0     # EXPLAIN total cost ceiling (legit queries here: < 20k)
    max_plan_rows: float = 5_000_000.0     # EXPLAIN estimated rows ceiling
    statement_timeout_ms: int = 5000       # also enforced on the DB role
    app_timeout_s: float = 8.0             # client-side cancel, independent of the DB
    summary_max_rows: int = 40

    audit_path: Path = ROOT / "logs" / "audit.jsonl"
    semantic_layer_path: Path = ROOT / "app" / "semantic_layer.yaml"

    @property
    def demo_today(self):
        return self.demo_now.date()


settings = Settings()

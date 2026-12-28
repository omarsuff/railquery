"""Make the first question fast: start Ollama if needed and load the model into GPU memory
with the same settings the app uses (a different context size would force a reload).

    .venv\\Scripts\\python scripts\\warmup.py
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings  # noqa: E402
from app.llm import ensure_ollama_running, has_anthropic_credentials, ollama_available  # noqa: E402


def main() -> int:
    if settings.generator == "claude" or (settings.generator == "auto" and has_anthropic_credentials()):
        print("Using Claude: nothing to warm up.")
        return 0
    if settings.generator == "mock":
        print("Mock mode: nothing to warm up.")
        return 0
    if not ensure_ollama_running(settings):
        print("Ollama is not installed or did not start: the app will run in mock mode.")
        return 1
    if not ollama_available(settings):
        print(f"Model {settings.ollama_model} is not downloaded. Run: ollama pull {settings.ollama_model}")
        return 1
    t0 = time.perf_counter()
    body = {"model": settings.ollama_model, "prompt": "", "keep_alive": "30m",
            "options": {"num_ctx": 16384}}          # must match OllamaGenerator / OllamaSummarizer
    req = urllib.request.Request(f"{settings.ollama_url}/api/generate", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=300) as resp:
        resp.read()
    print(f"Model {settings.ollama_model} loaded in {time.perf_counter() - t0:.0f}s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

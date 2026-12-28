import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings, settings  # noqa: E402
from app.schema_catalog import SchemaCatalog  # noqa: E402


@pytest.fixture(scope="session")
def catalog_offline() -> SchemaCatalog:
    """Catalog from YAML only: validator tests need no database."""
    return SchemaCatalog.from_yaml(settings.semantic_layer_path)


def _db_available() -> bool:
    try:
        import psycopg2
        psycopg2.connect(settings.reader_db_url, connect_timeout=2).close()
        return True
    except Exception:
        return False


DB_UP = _db_available()
needs_db = pytest.mark.skipif(not DB_UP, reason="railquery database not reachable")


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    s = Settings()
    return s.__class__(**{**s.__dict__, "generator": "mock", "rate_limit_per_minute": 10_000,
                          "audit_path": ROOT / "logs" / "test_audit.jsonl"})

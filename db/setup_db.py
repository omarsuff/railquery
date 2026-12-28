"""Create the railquery database: schema -> seed data -> views -> locked-down reader role.

    python db/setup_db.py

Uses ADMIN_DATABASE_URL (admin) and READER_PASSWORD from .env. This is the only
code that ever holds admin credentials; the app itself only uses the reader.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg2
from psycopg2 import sql

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from app.config import settings  # noqa: E402
from db import seed  # noqa: E402

DB_NAME = "railquery"


def with_db(url: str, dbname: str) -> str:
    p = urlparse(url)
    return urlunparse(p._replace(path=f"/{dbname}"))


def main() -> None:
    admin_url = os.environ.get("ADMIN_DATABASE_URL")
    reader_pw = os.environ.get("READER_PASSWORD")
    if not admin_url or not reader_pw:
        sys.exit("Set ADMIN_DATABASE_URL and READER_PASSWORD in .env (see .env.example).")

    t0 = time.time()
    conn = psycopg2.connect(with_db(admin_url, "postgres"))
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,))
        if cur.fetchone():
            print(f"Dropping existing database {DB_NAME} ...")
            cur.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(DB_NAME)))
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DB_NAME)))
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 't2s_reader'")
        verb = "ALTER" if cur.fetchone() else "CREATE"
        # psycopg2 interpolates client-side, so a parameter works for the password literal.
        cur.execute(f"{verb} ROLE t2s_reader WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    f"NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD %s", (reader_pw,))
    conn.close()

    conn = psycopg2.connect(with_db(admin_url, DB_NAME))
    try:
        with conn.cursor() as cur:
            print("Creating core schema ...")
            cur.execute((ROOT / "db" / "01_schema.sql").read_text(encoding="utf-8"))
        print(f"Generating seed data (demo now = {settings.demo_now}) ...")
        tables = seed.generate(settings.demo_now)
        counts = seed.load(conn, tables)
        with conn.cursor() as cur:
            print("Creating analytics views ...")
            cur.execute((ROOT / "db" / "02_views.sql").read_text(encoding="utf-8"))
            print("Locking down t2s_reader ...")
            cur.execute((ROOT / "db" / "03_roles.sql").read_text(encoding="utf-8"))
        conn.commit()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("ANALYZE")
    finally:
        conn.close()

    for k, v in counts.items():
        print(f"  {k:<15} {v:>9,}")
    print(f"Done in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()

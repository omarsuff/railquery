"""Schema catalog: the single source of truth for (a) what the LLM is shown and
(b) what the SQL validator allows.

Built from semantic_layer.yaml (curated exposure + descriptions) and enriched
with live introspection of the `analytics` schema (column types, sampled enum
values). Startup fails loudly if the YAML references a column the DB lacks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

TEXT_TYPES = {"text", "character varying", "character", "varchar", "char"}
ENUM_MAX_DISTINCT = 12
# Never sample free text into the prompt: it could carry injected instructions.
NEVER_SAMPLE = {"description", "name", "city", "code", "train_number", "signal_block", "color",
                "model", "origin_station", "destination_station"}


class SchemaDriftError(RuntimeError):
    pass


@dataclass
class Column:
    name: str
    description: str
    type: str = "unknown"
    values: list[str] | None = None


@dataclass
class Table:
    name: str
    description: str
    columns: dict[str, Column] = field(default_factory=dict)


@dataclass
class SchemaCatalog:
    tables: dict[str, Table]
    relationships: list[str]
    glossary: dict[str, str]
    examples: list[dict]

    # ------------------------------------------------------------- construction
    @classmethod
    def from_yaml(cls, path: Path) -> "SchemaCatalog":
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        tables = {}
        for tname, t in raw["tables"].items():
            cols = {c: Column(c, str(desc).strip()) for c, desc in t["columns"].items()}
            tables[tname] = Table(tname, " ".join(str(t["description"]).split()), cols)
        return cls(tables, raw.get("relationships", []), raw.get("glossary", {}), raw.get("examples", []))

    @classmethod
    def load(cls, path: Path, conn=None) -> "SchemaCatalog":
        cat = cls.from_yaml(path)
        if conn is not None:
            cat.introspect(conn)
        return cat

    def introspect(self, conn) -> None:
        """Fill types from information_schema, verify no drift, sample enum values."""
        with conn.cursor() as cur:
            cur.execute("""SELECT table_name, column_name, data_type
                           FROM information_schema.columns
                           WHERE table_schema = 'analytics'""")
            live: dict[str, dict[str, str]] = {}
            for t, c, typ in cur.fetchall():
                live.setdefault(t, {})[c] = typ
            missing = [f"{t}.{c}" for t, tbl in self.tables.items() for c in tbl.columns
                       if c not in live.get(t, {})]
            if missing:
                raise SchemaDriftError(f"semantic_layer.yaml references columns missing in DB: {missing}")
            for t, tbl in self.tables.items():
                for c, col in tbl.columns.items():
                    col.type = live[t][c]
                    if col.type in TEXT_TYPES and c not in NEVER_SAMPLE:
                        # Identifiers come from our own YAML (validated against the DB above), not user input.
                        cur.execute(f'SELECT DISTINCT "{c}" FROM analytics."{t}" '
                                    f'WHERE "{c}" IS NOT NULL ORDER BY 1 LIMIT {ENUM_MAX_DISTINCT + 1}')
                        vals = [r[0] for r in cur.fetchall()]
                        if 0 < len(vals) <= ENUM_MAX_DISTINCT and all(len(v) <= 40 for v in vals):
                            col.values = vals
        conn.rollback()

    # ------------------------------------------------------------------ queries
    def allowlist(self) -> dict[str, dict[str, str]]:
        """sqlglot-style schema mapping {table: {column: type}}."""
        return {t: {c: (col.type if col.type != "unknown" else "text") for c, col in tbl.columns.items()}
                for t, tbl in self.tables.items()}

    def columns_of(self, table: str) -> list[str]:
        t = self.tables.get(table)
        return list(t.columns) if t else []

    # ---------------------------------------------------------------- rendering
    @staticmethod
    def date_context(now: datetime) -> dict[str, str]:
        today = now.date()
        monday = today - timedelta(days=today.weekday())
        return {
            "now": now.strftime("%Y-%m-%d %H:%M:%S"),
            "today": today.isoformat(),
            "yesterday": (today - timedelta(days=1)).isoformat(),
            "week_start": monday.isoformat(),
            "last_week_start": (monday - timedelta(days=7)).isoformat(),
            "last_week_end": (monday - timedelta(days=1)).isoformat(),
            "month_start": today.replace(day=1).isoformat(),
            "weekday": today.strftime("%A"),
        }

    def render_schema(self) -> str:
        lines = []
        for t in self.tables.values():
            lines.append(f"### {t.name}: {t.description}")
            width = max(len(c) for c in t.columns)
            for c in t.columns.values():
                extra = f"  [values: {', '.join(c.values)}]" if c.values else ""
                lines.append(f"  {c.name.ljust(width)}  {c.type:<28} {c.description}{extra}")
            lines.append("")
        return "\n".join(lines)

    def render_prompt_context(self, now: datetime) -> str:
        ctx = self.date_context(now)
        out = ["## Schema (PostgreSQL; these views are the ONLY tables that exist)", "", self.render_schema(),
               "## Join paths", *[f"- {r}" for r in self.relationships], "",
               "## Business glossary", *[f"- **{k}**: {v}" for k, v in self.glossary.items()], "",
               "## Examples"]
        for ex in self.examples:
            q = ex["question"]
            s = ex["sql"].strip()
            for k, v in ctx.items():
                s = s.replace("{" + k + "}", v)
            out += [f"Q: {q}", "```sql", s, "```", ""]
        return "\n".join(out)

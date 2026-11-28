from __future__ import annotations

import json
import os
import re
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterable

import psycopg
from psycopg.rows import dict_row

_SCHEMA_CACHE: dict[str, list[tuple[str, str]]] = {}


class RowDict(dict):
    """Dict row that also supports integer positional indexing like sqlite3.Row (row)."""
    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _sync_pg_dsn() -> str:
    raw = os.environ.get("DATABASE_URL", "").strip()
    if raw.startswith("postgresql+asyncpg://"):
        return "postgresql://" + raw[len("postgresql+asyncpg://"):]
    return raw


def _load_schema(conn: psycopg.Connection[dict[str, Any]]) -> dict[str, list[tuple[str, str]]]:
    if _SCHEMA_CACHE:
        return _SCHEMA_CACHE
    cur = conn.cursor()
    cur.execute(
        """SELECT table_name, column_name, data_type
             FROM information_schema.columns
            WHERE table_schema = 'public'
            ORDER BY table_name, ordinal_position"""
    )
    for row in cur.fetchall():
        tname = str(row["table_name"]).lower()
        _SCHEMA_CACHE.setdefault(tname, []).append((str(row["column_name"]).lower(), str(row["data_type"]).lower()))
    return _SCHEMA_CACHE


def to_pg_uuid(val: Any) -> Any:
    if val is None or isinstance(val, uuid.UUID):
        return val
    s = str(val).strip()
    if not s:
        return None
    try:
        return str(uuid.UUID(s))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"mcas:{s}"))


def to_pg_bool(val: Any) -> Any:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(int(val))
    s = str(val).strip().lower()
    if s in {"1", "true", "t", "yes"}:
        return True
    if s in {"0", "false", "f", "no"}:
        return False
    return bool(val)


def _normalize_row(row: dict[str, Any] | None) -> RowDict | None:
    if row is None:
        return None
    out = RowDict()
    for k, v in row.items():
        if isinstance(v, uuid.UUID):
            out[k] = str(v)
        elif isinstance(v, datetime):
            out[k] = v.isoformat()
        elif isinstance(v, (dict, list)):
            out[k] = json.dumps(v)
        else:
            out[k] = v
    return out


def _translate_sql_and_params(
    sql: str,
    params: Iterable[Any] | None,
    schema: dict[str, list[tuple[str, str]]],
) -> tuple[str, tuple[Any, ...] | None]:
    s = sql.strip()
    upper = s.upper()
    if upper.startswith("PRAGMA ") or upper == "BEGIN IMMEDIATE":
        return "SELECT 1", None

    if re.match(r"(?i)^INSERT\s+OR\s+IGNORE\s+INTO\s+", s):
        s = re.sub(r"(?i)^INSERT\s+OR\s+IGNORE\s+INTO\s+", "INSERT INTO ", s, count=1)
        if "ON CONFLICT" not in s.upper():
            s = s.rstrip(";") + " ON CONFLICT DO NOTHING"

    all_bool_cols = {
        cname
        for cols in schema.values()
        for cname, dtype in cols
        if dtype == "boolean"
    }
    for bcol in all_bool_cols:
        s = re.sub(rf"(?i)\b({bcol})\s*=\s*0\b", r"\1=FALSE", s)
        s = re.sub(rf"(?i)\b({bcol})\s*=\s*1\b", r"\1=TRUE", s)

    col_types_by_pos: dict[int, str] = {}

    # Match INSERT INTO table (col1, col2, ...) or INSERT INTO table VALUES (...)
    ins_named = re.match(r"(?i)^INSERT\s+INTO\s+([a-zA-Z0-9_]+)\s*\(([^)]+)\)", s)
    ins_unnamed = re.match(r"(?i)^INSERT\s+INTO\s+([a-zA-Z0-9_]+)\s+VALUES\b", s)
    def _split_top_level(expr: str) -> list[str]:
        parts, buf, depth, q = [], [], 0, False
        i = 0
        while i < len(expr):
            ch = expr[i]
            if ch == "'":
                if q and i + 1 < len(expr) and expr[i + 1] == "'":
                    buf.append("''"); i += 2; continue
                q = not q
                buf.append(ch)
            elif not q:
                if ch == "(":
                    depth += 1; buf.append(ch)
                elif ch == ")":
                    depth = max(0, depth - 1); buf.append(ch)
                elif ch == "," and depth == 0:
                    parts.append("".join(buf).strip()); buf = []
                else:
                    buf.append(ch)
            else:
                buf.append(ch)
            i += 1
        if buf:
            parts.append("".join(buf).strip())
        return parts

    if ins_named or ins_unnamed:
        if ins_named:
            tname = ins_named.group(1).lower()
            tmap = dict(schema.get(tname, []))
            cols = [c.strip().strip('"').lower() for c in ins_named.group(2).split(",")]
        else:
            tname = ins_unnamed.group(1).lower()
            tmap = dict(schema.get(tname, []))
            cols = [c for c, _ in schema.get(tname, [])]
        val_m = re.search(r"\bVALUES\s*\((.*)\)", s, re.I | re.S)
        if val_m:
            val_tokens = _split_top_level(val_m.group(1))
            q_idx = 0
            new_tokens = []
            for c_idx, tok in enumerate(val_tokens):
                cname = cols[c_idx] if c_idx < len(cols) else ""
                dtype = tmap.get(cname, "uuid" if (cname == "id" or cname.endswith("_id")) else "")
                if tok == "?":
                    if dtype:
                        col_types_by_pos[q_idx] = dtype
                    q_idx += 1
                    new_tokens.append(tok)
                elif dtype == "boolean" and tok in {"0", "1"}:
                    new_tokens.append("TRUE" if tok == "1" else "FALSE")
                else:
                    new_tokens.append(tok)
            s = s[:val_m.start(1)] + ", ".join(new_tokens) + s[val_m.end(1):]
        else:
            for idx, cname in enumerate(cols):
                if cname in tmap:
                    col_types_by_pos[idx] = tmap[cname]
                elif cname == "id" or cname.endswith("_id"):
                    col_types_by_pos[idx] = "uuid"

    for cname, dtype in [c for cols in schema.values() for c in cols]:
        if dtype == "boolean":
            s = re.sub(rf"\b({re.escape(cname)})\s*=\s*1\b", r"\1 = TRUE", s, flags=re.I)
            s = re.sub(rf"\b({re.escape(cname)})\s*=\s*0\b", r"\1 = FALSE", s, flags=re.I)

    all_col_types: dict[str, str] = {}
    for cols in schema.values():
        for cname, dtype in cols:
            if cname not in all_col_types or dtype in {"uuid", "boolean"}:
                all_col_types[cname] = dtype

    out: list[str] = []
    in_quote = False
    param_idx = 0
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "'":
            if in_quote and i + 1 < len(s) and s[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_quote = not in_quote
            out.append(ch)
        elif ch == "?" and not in_quote:
            prefix = "".join(out)[-55:]
            col_match = re.search(r"(?:^|[\s,(])(?:[a-zA-Z0-9_]+\.)?([a-zA-Z0-9_]+)\s*(?:=|!=|<>)\s*$", prefix, re.I)
            if col_match:
                cname = col_match.group(1).lower()
                if cname in all_col_types:
                    col_types_by_pos[param_idx] = all_col_types[cname]
                elif cname == "id" or cname.endswith("_id"):
                    col_types_by_pos[param_idx] = "uuid"
            out.append("%s")
            param_idx += 1
        else:
            out.append(ch)
        i += 1

    translated_sql = "".join(out)
    if params is None:
        return translated_sql, None

    plist = list(params)
    for idx, val in enumerate(plist):
        dtype = col_types_by_pos.get(idx, "")
        if val is not None and dtype == "uuid":
            plist[idx] = to_pg_uuid(val)
        elif val is not None and dtype == "boolean":
            plist[idx] = to_pg_bool(val)
        elif isinstance(val, (dict, list)):
            plist[idx] = json.dumps(val)
    return translated_sql, tuple(plist)


class PgCursorAdapter:
    def __init__(self, cur: psycopg.Cursor[dict[str, Any]]):
        self._cur = cur

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def fetchone(self) -> RowDict | None:
        return _normalize_row(self._cur.fetchone())

    def fetchall(self) -> list[RowDict]:
        rows = self._cur.fetchall()
        return [_normalize_row(r) for r in rows if r is not None]


class PgConnectionAdapter:
    def __init__(self, conn: psycopg.Connection[dict[str, Any]], schema: dict[str, list[tuple[str, str]]]):
        self._conn = conn
        self._schema = schema

    def execute(self, sql: str, params: Iterable[Any] | None = None) -> PgCursorAdapter:
        translated, bound = _translate_sql_and_params(sql, params, self._schema)
        cur = self._conn.cursor()
        if bound is not None:
            cur.execute(translated, bound)
        else:
            cur.execute(translated)
        return PgCursorAdapter(cur)

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]) -> None:
        for params in seq_of_params:
            self.execute(sql, params)

    def executescript(self, script: str) -> None:
        for stmt in script.split(";"):
            cleaned = stmt.strip()
            if cleaned:
                self.execute(cleaned)

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


@contextmanager
def pg_db():
    conn = psycopg.connect(_sync_pg_dsn(), row_factory=dict_row)
    schema = _load_schema(conn)
    adapter = PgConnectionAdapter(conn, schema)
    try:
        yield adapter
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

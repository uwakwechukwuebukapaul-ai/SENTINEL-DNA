"""Read-only inspection of the captured main.schema_migrations image."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Any

from .windows_file_snapshot import CapturedSnapshot


@dataclass(frozen=True)
class Inspection:
    sqlite_version: tuple[int, int, int]
    table_rows: tuple[tuple[Any, ...], ...]
    index_list: tuple[tuple[Any, ...], ...]
    index_details: tuple[tuple[str, tuple[tuple[Any, ...], ...]], ...]
    foreign_keys: tuple[tuple[Any, ...], ...]
    attached_objects: tuple[tuple[Any, ...], ...]
    raw_table_sql: str | None
    definition_matches: bool | None
    error: str | None = None


class InspectionError(RuntimeError):
    """Catalog inspection failed or attempted an unauthorized SQLite action."""


_READ_PRAGMAS = {"table_xinfo", "index_list", "index_xinfo", "foreign_key_list"}


def _authorizer(action: int, arg1: str | None, arg2: str | None, _db: str | None, _source: str | None) -> int:
    # Only read-only query actions and a tiny, fixed introspection PRAGMA set
    # are allowed. This rejects DDL, DML, ATTACH/DETACH, writable PRAGMAs,
    # transaction control, virtual tables, extension loading and unknowns.
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ}
    if action in allowed:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and (arg1 or "").lower() in _READ_PRAGMAS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _rows(connection: sqlite3.Connection, sql: str, parameters: tuple[Any, ...] = ()) -> tuple[tuple[Any, ...], ...]:
    return tuple(tuple(row) for row in connection.execute(sql, parameters).fetchall())


def _tokens(sql: str) -> list[str] | None:
    """Tokenize only the conservative CREATE TABLE subset used by the ledger."""
    tokens: list[str] = []
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "'`[":
            # String literals and alternate identifier quoting are not needed
            # for this contract and are rejected rather than guessed.
            return None
        if ch == '"':
            i += 1
            value = []
            while i < len(sql):
                if sql[i] == '"':
                    if i + 1 < len(sql) and sql[i + 1] == '"':
                        value.append('"'); i += 2; continue
                    i += 1
                    break
                value.append(sql[i]); i += 1
            else:
                return None
            tokens.append("ID:" + "".join(value).lower())
            continue
        if ch == "-" and i + 1 < len(sql) and sql[i + 1] == "-":
            return None
        if ch == "/" and i + 1 < len(sql) and sql[i + 1] == "*":
            return None
        if ch.isalpha() or ch == "_":
            start = i; i += 1
            while i < len(sql) and (sql[i].isalnum() or sql[i] == "_"):
                i += 1
            tokens.append(sql[start:i].lower())
            continue
        if ch.isdigit():
            start = i; i += 1
            while i < len(sql) and sql[i].isdigit():
                i += 1
            tokens.append(sql[start:i])
            continue
        if ch in "(),.;":
            tokens.append(ch); i += 1; continue
        return None
    return tokens


def _strict_table_definition(sql: str | None) -> bool | None:
    if not sql:
        return False
    tokens = _tokens(sql)
    if tokens is None:
        return None
    name_options = [
        ["create", "table", "if", "not", "exists", "schema_migrations"],
        ["create", "table", "if", "not", "exists", "id:schema_migrations"],
        ["create", "table", "if", "not", "exists", "main", ".", "schema_migrations"],
        ["create", "table", "if", "not", "exists", "main", ".", "id:schema_migrations"],
        ["create", "table", "schema_migrations"],
        ["create", "table", "id:schema_migrations"],
        ["create", "table", "main", ".", "schema_migrations"],
        ["create", "table", "main", ".", "id:schema_migrations"],
    ]
    body = ["(", "version", "integer", "primary", "key", ",", "applied_at", "text", "not", "null", ")"]
    for prefix in name_options:
        if tokens == prefix + body or tokens == prefix + body + [";"]:
            return True
    # These are parsed SQLite tokens, not substring tests. Their presence in
    # the table definition proves a scoped mismatch. Other unrecognized forms
    # remain UNKNOWN rather than being normalized permissively.
    known_mismatch = {
        "check", "references", "foreign", "unique", "autoincrement",
        "without", "strict", "generated", "constraint", "collate",
        "default", "desc", "asc", "deferrable", "conflict",
    }
    if any(token in known_mismatch for token in tokens):
        return False
    if tokens[:2] == ["create", "table"]:
        return False
    return None


def inspect_snapshot(snapshot: CapturedSnapshot) -> Inspection:
    """Inspect only the table and objects attached to it, in memory."""
    if not hasattr(sqlite3.Connection, "deserialize"):
        raise InspectionError("sqlite_deserialize_unavailable")
    try:
        connection = sqlite3.connect(":memory:")
    except sqlite3.Error as exc:
        raise InspectionError("memory_database_unavailable") from exc
    try:
        connection.deserialize(snapshot.image)
        connection.execute("PRAGMA query_only=ON")
        connection.set_authorizer(_authorizer)
        version = tuple(sqlite3.sqlite_version_info)
        table_rows = _rows(connection, "PRAGMA main.table_xinfo('schema_migrations')")
        index_rows = _rows(connection, "PRAGMA main.index_list('schema_migrations')")
        index_details = []
        for row in index_rows:
            index_name = str(row[1])
            quoted = '"' + index_name.replace('"', '""') + '"'
            detail = _rows(connection, f"PRAGMA main.index_xinfo({quoted})")
            index_details.append((index_name, detail))
        foreign_keys = _rows(connection, "PRAGMA main.foreign_key_list('schema_migrations')")
        objects = _rows(
            connection,
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
            "WHERE name='schema_migrations' OR tbl_name='schema_migrations' "
            "ORDER BY type,name",
        )
        table_sql = next((str(row[3]) for row in objects if row[0] == "table" and row[1] == "schema_migrations" and row[3] is not None), None)
        definition_matches = _strict_table_definition(table_sql)
        return Inspection(
            version, table_rows, index_rows, tuple(index_details), foreign_keys,
            objects, table_sql, definition_matches,
        )
    except sqlite3.Error as exc:
        raise InspectionError(f"sqlite_catalog_inspection_failed:{type(exc).__name__}") from exc
    finally:
        connection.close()

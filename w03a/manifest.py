"""Strict manifest parsing and RFC 8785 payload digest verification."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import re
from pathlib import Path
from typing import Any


class ManifestError(ValueError):
    """The manifest is malformed, out of scope, or has an invalid digest."""


# Process-local provenance seals prevent accidental construction of trusted
# evidence objects by ordinary callers. They are not a boundary against hostile
# Python code executing in this same process.
_MANIFEST_SEAL = object()


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError(f"duplicate_json_key:{key}")
        result[key] = value
    return result


def _bad_constant(value: str) -> None:
    raise ManifestError(f"invalid_json_constant:{value}")


def _validate_value(value: Any) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > 9007199254740991:
            raise ManifestError("integer_outside_jcs_safe_range")
        return
    if isinstance(value, float):
        raise ManifestError("floating_point_values_not_permitted")
    if isinstance(value, str):
        try:
            value.encode("utf-8", "strict")
        except UnicodeError as exc:
            raise ManifestError("invalid_unicode_string") from exc
        if value != __import__("unicodedata").normalize("NFC", value):
            raise ManifestError("non_nfc_string")
        return
    if isinstance(value, list):
        for item in value:
            _validate_value(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ManifestError("object_key_must_be_string")
            _validate_value(key)
            _validate_value(item)
        return
    raise ManifestError(f"unsupported_json_value:{type(value).__name__}")


def _quote(value: str) -> str:
    # json.dumps uses the RFC 8259 escapes; ensure_ascii=False preserves UTF-8
    # text, while the validation above rejects non-scalar Unicode.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _jcs(value: Any) -> str:
    """Canonicalize the deliberately restricted manifest JSON value model."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return _quote(value)
    if isinstance(value, list):
        return "[" + ",".join(_jcs(item) for item in value) + "]"
    if isinstance(value, dict):
        # RFC 8785 orders property names by UTF-16 code units.
        keys = sorted(value, key=lambda key: key.encode("utf-16-be"))
        return "{" + ",".join(_quote(key) + ":" + _jcs(value[key]) for key in keys) + "}"
    raise ManifestError("unsupported_canonical_json_value")


def canonical_payload(document: dict[str, Any]) -> bytes:
    payload = json.loads(json.dumps(document))
    integrity = payload.get("integrity")
    if not isinstance(integrity, dict) or "digest" not in integrity:
        raise ManifestError("integrity_digest_missing")
    del integrity["digest"]
    _validate_value(payload)
    return _jcs(payload).encode("utf-8")


@dataclass(frozen=True)
class Manifest:
    document: dict[str, Any]
    digest: str
    tested_approved_versions: tuple[tuple[int, int, int], ...]
    _seal: object = field(default=None, repr=False, compare=False)

    @property
    def scope(self) -> dict[str, Any]:
        return self.document["scope"]


def _version(value: Any) -> tuple[int, int, int]:
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ManifestError("sqlite_version_must_be_exact_triplet")
    if any(len(part) > 3 for part in value.split(".")):
        raise ManifestError("sqlite_version_component_out_of_range")
    return tuple(int(part) for part in value.split("."))  # type: ignore[return-value]


def validate_document(document: Any) -> Manifest:
    if not isinstance(document, dict):
        raise ManifestError("manifest_root_must_be_object")
    _validate_value(document)
    _require_keys(document, {
        "manifest_format", "manifest_id", "backend", "scope", "objects",
        "creation_provenance", "migration_governance", "exclusions", "integrity",
    }, "manifest")
    if type(document.get("manifest_id")) is not str or document.get("manifest_id") != "sqlite-main-schema-migrations-v1":
        raise ManifestError("manifest_id_mismatch")
    if document.get("manifest_format") != "sentinel-schema-manifest/v1":
        raise ManifestError("unsupported_manifest_format")
    backend = document.get("backend")
    if not isinstance(backend, dict) or backend.get("kind") != "sqlite":
        raise ManifestError("manifest_backend_must_be_sqlite")
    _require_keys(backend, {"kind", "minimum_version", "tested_approved_versions"}, "backend")
    if _version(backend.get("minimum_version")) != (3, 37, 0):
        raise ManifestError("unexpected_sqlite_minimum_version")
    approved = backend.get("tested_approved_versions")
    if not isinstance(approved, list):
        raise ManifestError("tested_approved_versions_must_be_array")
    versions = tuple(_version(item) for item in approved)
    if len(set(versions)) != len(versions):
        raise ManifestError("duplicate_sqlite_version")
    if versions:
        raise ManifestError("no_sqlite_versions_are_approved_for_pass")
    scope = document.get("scope")
    if scope != {
        "namespace": "main",
        "object": "schema_migrations",
        "contract": "table-and-attached-explicit-indexes-triggers-only",
    }:
        raise ManifestError("scope_must_be_main_schema_migrations_only")
    provenance = document.get("creation_provenance")
    if not isinstance(provenance, list) or len(provenance) != 2:
        raise ManifestError("creation_provenance_mismatch")
    if any(not isinstance(item, dict) for item in provenance):
        raise ManifestError("creation_provenance_entry_must_be_object")
    if any(type(item.get("path")) is not str for item in provenance):
        raise ManifestError("creation_provenance_path_must_be_string")
    paths = {item["path"] for item in provenance}
    expected = {
        "database.migration_runner.MigrationRunner.run",
        "database.schema.initialize_schema",
    }
    if paths != expected:
        raise ManifestError("creation_provenance_mismatch")
    for item in provenance:
        _require_keys(item, {"path", "source", "role", "ledger_behavior"}, "creation_provenance_entry")
        if any(type(item[key]) is not str for key in item):
            raise ManifestError("creation_provenance_fields_must_be_strings")
    expected_provenance = {
        "database.migration_runner.MigrationRunner.run": {
            "source": "database/migration_runner.py:29-64",
            "role": "observed_creator_not_exclusive_authority",
            "ledger_behavior": "creates ledger, reads versions, applies registered migrations, inserts applied versions",
        },
        "database.schema.initialize_schema": {
            "source": "database/schema.py:130-143",
            "role": "observed_creator_not_exclusive_authority",
            "ledger_behavior": "executes core schema statements and inserts CORE_SCHEMA_VERSION with conflict-ignore behavior",
        },
    }
    for item in provenance:
        expected_item = expected_provenance.get(item["path"])
        if expected_item is None or any(item[key] != expected_item[key] for key in expected_item):
            raise ManifestError("creation_provenance_content_mismatch")
    if document.get("migration_governance") != "UNRESOLVED":
        raise ManifestError("migration_governance_must_remain_unresolved")
    expected_exclusions = [
        "all application tables other than main.schema_migrations",
        "whole-main-namespace compatibility",
        "migration ownership, lifecycle, ordering, concurrency, completeness and production governance",
        "data integrity, ownership integrity, effective privileges and operational readiness",
        "PostgreSQL and staging namespace",
    ]
    if document.get("exclusions") != expected_exclusions or any(type(item) is not str for item in document["exclusions"]):
        raise ManifestError("manifest_exclusions_mismatch")
    objects = document.get("objects")
    if not isinstance(objects, list) or len(objects) != 1:
        raise ManifestError("manifest_must_define_exactly_one_table")
    table = objects[0]
    if not isinstance(table, dict):
        raise ManifestError("manifest_table_must_be_object")
    _require_keys(table, {
        "type", "name", "columns", "rowid_table", "autoincrement", "without_rowid",
        "checks", "foreign_keys", "indexes", "triggers",
    }, "table")
    if type(table.get("rowid_table")) is not bool or type(table.get("autoincrement")) is not bool or type(table.get("without_rowid")) is not bool:
        raise ManifestError("table_boolean_fields_must_be_boolean")
    if not isinstance(table.get("columns"), list) or len(table["columns"]) != 2:
        raise ManifestError("table_columns_must_be_exact_two_entry_array")
    for column in table["columns"]:
        if not isinstance(column, dict):
            raise ManifestError("column_must_be_object")
        _require_keys(column, {"name", "declared_type", "notnull", "default", "pk_position", "hidden"}, "column")
        if any(type(column[key]) is not int for key in ("notnull", "pk_position", "hidden")):
            raise ManifestError("column_integer_fields_must_be_integers")
        if type(column.get("name")) is not str or type(column.get("declared_type")) is not str:
            raise ManifestError("column_names_and_types_must_be_strings")
        if column.get("default") is not None and type(column.get("default")) is not str:
            raise ManifestError("column_default_must_be_null_or_string")
    for key in ("checks", "foreign_keys", "indexes", "triggers"):
        if not isinstance(table.get(key), list):
            raise ManifestError(f"table_{key}_must_be_array")
    if table != {
        "type": "table",
        "name": "schema_migrations",
        "columns": [
            {"name": "version", "declared_type": "INTEGER", "notnull": 0, "default": None, "pk_position": 1, "hidden": 0},
            {"name": "applied_at", "declared_type": "TEXT", "notnull": 1, "default": None, "pk_position": 0, "hidden": 0},
        ],
        "rowid_table": True,
        "autoincrement": False,
        "without_rowid": False,
        "checks": [],
        "foreign_keys": [],
        "indexes": [],
        "triggers": [],
    }:
        raise ManifestError("unsupported_or_unexpected_table_contract")
    integrity = document.get("integrity")
    if not isinstance(integrity, dict) or integrity.get("algorithm") != "SHA-256" or integrity.get("canonicalization") != "RFC8785":
        raise ManifestError("unsupported_integrity_contract")
    _require_keys(integrity, {"algorithm", "canonicalization", "digest"}, "integrity")
    supplied = integrity.get("digest")
    if not isinstance(supplied, str) or not re.fullmatch(r"[0-9a-f]{64}", supplied):
        raise ManifestError("invalid_manifest_digest")
    actual = hashlib.sha256(canonical_payload(document)).hexdigest()
    if not hmac.compare_digest(supplied, actual):
        raise ManifestError("manifest_digest_mismatch")
    # The manifest contains only JSON values, so take an owned deep copy before
    # sealing it. Assessment revalidates the digest to detect later mutation.
    owned_document = json.loads(json.dumps(document, ensure_ascii=False))
    return Manifest(owned_document, actual, versions, _MANIFEST_SEAL)


def _require_keys(value: dict[str, Any], expected: set[str], label: str) -> None:
    if set(value) != expected:
        missing = sorted(expected - set(value))
        extra = sorted(set(value) - expected)
        raise ManifestError(f"{label}_keys_mismatch:missing={missing}:extra={extra}")


def is_validated_manifest(manifest: Any) -> bool:
    """Verify process-local validation provenance and detect later mutation."""
    if not isinstance(manifest, Manifest) or manifest._seal is not _MANIFEST_SEAL:
        return False
    try:
        checked = validate_document(manifest.document)
    except (ManifestError, TypeError, ValueError):
        return False
    return hmac.compare_digest(checked.digest, manifest.digest) and checked.tested_approved_versions == manifest.tested_approved_versions


def load_manifest(path: str | Path) -> Manifest:
    raw = Path(path).read_bytes()
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_bad_constant)
    except ManifestError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ManifestError("manifest_json_invalid") from exc
    manifest = validate_document(document)
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ManifestError("utf8_bom_not_permitted")
    return manifest

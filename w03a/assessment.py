"""Scoped result semantics for the W03-A ledger schema assessment."""

from __future__ import annotations

from dataclasses import dataclass, asdict
from enum import Enum
import hmac
from typing import Any

from .manifest import Manifest, is_validated_manifest
from .sqlite_memory_inspector import Inspection, InspectionError, inspect_snapshot
from .windows_file_snapshot import CapturedSnapshot, is_verified_snapshot


class Result(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"
    NOT_ASSESSED = "NOT ASSESSED"


@dataclass(frozen=True)
class Assessment:
    scope: str
    schema_compatibility: Result
    migration_history_consistency: Result
    target_identity: Result
    effective_privilege_visibility: Result
    data_integrity: Result
    ownership_integrity: Result
    operational_readiness: Result
    reasons: tuple[str, ...]
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {key: value.value for key, value in asdict(self).items() if isinstance(value, Result)}


def _expected_match(info: Inspection, manifest: Manifest) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not info.table_rows:
        return False, ["schema_migrations_missing"]
    expected_columns = manifest.document["objects"][0]["columns"]
    observed = []
    for row in info.table_rows:
        # cid, name, type, notnull, dflt_value, pk, hidden
        observed.append({
            "name": str(row[1]), "declared_type": str(row[2] or "").upper(),
            "notnull": int(row[3]), "default": row[4], "pk_position": int(row[5]),
            "hidden": int(row[6]),
        })
    if observed != expected_columns:
        reasons.append("column_properties_or_order_mismatch")
    if info.definition_matches is False:
        reasons.append("table_sql_definition_mismatch")
    elif info.definition_matches is None:
        reasons.append("table_sql_not_confidently_interpretable")
    if info.index_list:
        reasons.append("unexpected_index_attached_to_table")
    if info.foreign_keys:
        reasons.append("unexpected_foreign_key")
    tables = [row for row in info.attached_objects if row[0] == "table" and row[1] == "schema_migrations"]
    explicit_indexes = [row for row in info.attached_objects if row[0] == "index" and row[3] is not None]
    internal_indexes = [row for row in info.attached_objects if row[0] == "index" and row[3] is None]
    triggers = [row for row in info.attached_objects if row[0] == "trigger"]
    if len(tables) != 1:
        reasons.append("table_catalog_entry_count_mismatch")
    if explicit_indexes or internal_indexes:
        reasons.append("unexpected_attached_index_catalog_entry")
    if triggers:
        reasons.append("unexpected_attached_trigger")
    return not reasons, reasons


def assess(manifest: Manifest, snapshot: CapturedSnapshot | None, *, snapshot_error: str | None = None) -> Assessment:
    reasons: list[str] = []
    manifest_valid = is_validated_manifest(manifest)
    snapshot_valid = is_verified_snapshot(snapshot)
    evidence: dict[str, Any] = {
        "scope": "main.schema_migrations and attached explicit indexes/triggers only",
        "ledger_rows_are_not_migration_postconditions": True,
        "manifest_validation": "VERIFIED" if manifest_valid else "UNKNOWN",
        "snapshot_capture_provenance": "VERIFIED" if snapshot_valid else "UNKNOWN",
        "manifest_digest": manifest.digest if manifest_valid else None,
        "snapshot_manifest_digest": snapshot.manifest_digest if snapshot_valid else None,
        "manifest_binding": "UNKNOWN",
        "migration_governance": "UNRESOLVED",
        "replay_protection_boundary": "trusted_harness_global_one_use_required; checker_guard_is_process_local_only",
    }
    identity = Result.UNKNOWN
    schema = Result.UNKNOWN
    if not manifest_valid:
        reasons.append("manifest_validation_provenance_missing_or_manifest_mutated")
    if not snapshot_valid:
        reasons.append(snapshot_error or "snapshot_capture_provenance_missing_or_invalid")
    if manifest_valid and snapshot_valid:
        evidence["manifest_id"] = manifest.document.get("manifest_id")
        evidence["creation_provenance"] = manifest.document.get("creation_provenance")
        if not hmac.compare_digest(snapshot.manifest_digest, manifest.digest):
            reasons.append("snapshot_manifest_digest_mismatch")
        else:
            evidence["manifest_binding"] = "VERIFIED"
            identity = Result.PASS
            evidence["target"] = {
                "identity": dict(snapshot.identity),
                "final_path": snapshot.final_path,
                "generation_id": snapshot.generation_id,
                "generation_consumption_id": snapshot.generation_consumption_id,
                "fixture_policy": snapshot.fixture_policy,
                "sha256": snapshot.sha256,
                "attestation_issuer": snapshot.attestation_issuer,
                "manifest_digest": snapshot.manifest_digest,
            }
            try:
                inspection = inspect_snapshot(snapshot)
                evidence["catalog"] = {
                    "sqlite_version": ".".join(map(str, inspection.sqlite_version)),
                    "table_xinfo": inspection.table_rows,
                    "index_list": inspection.index_list,
                    "index_xinfo": inspection.index_details,
                    "foreign_key_list": inspection.foreign_keys,
                    "attached_objects": inspection.attached_objects,
                    "raw_table_sql": inspection.raw_table_sql,
                }
                min_version = (3, 37, 0)
                if inspection.sqlite_version < min_version:
                    reasons.append("sqlite_below_minimum_version")
                    schema = Result.UNKNOWN
                elif inspection.sqlite_version not in manifest.tested_approved_versions:
                    reasons.append("sqlite_version_not_tested_and_approved")
                    schema = Result.UNKNOWN
                else:
                    matched, mismatch_reasons = _expected_match(inspection, manifest)
                    reasons.extend(mismatch_reasons)
                    schema = Result.PASS if matched else (
                        Result.UNKNOWN
                        if mismatch_reasons == ["table_sql_not_confidently_interpretable"]
                        else Result.FAIL
                    )
            except InspectionError as exc:
                reasons.append(str(exc))
                schema = Result.UNKNOWN
    return Assessment(
        scope="main.schema_migrations",
        schema_compatibility=schema,
        migration_history_consistency=Result.NOT_ASSESSED,
        target_identity=identity,
        effective_privilege_visibility=Result.NOT_ASSESSED,
        data_integrity=Result.NOT_ASSESSED,
        ownership_integrity=Result.NOT_ASSESSED,
        operational_readiness=Result.NOT_ASSESSED,
        reasons=tuple(reasons),
        evidence=evidence,
    )

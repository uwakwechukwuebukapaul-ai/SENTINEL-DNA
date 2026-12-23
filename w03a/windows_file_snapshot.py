"""Windows handle-bound, authenticated, bounded SQLite image capture.

The source file is never opened by SQLite. A trusted fixture harness must
issue the HMAC attestation over the exact file identity, ACL descriptors,
manifest digest, generation nonce and file digest expected by this module. The
harness must also atomically consume generations across processes. This module
only blocks reuse within the current process and does not establish key custody.
"""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from .manifest import canonical_payload


class SnapshotError(RuntimeError):
    """Capture failed closed; the captured image is not trustworthy."""


_CAPTURE_SEAL = object()
_USED_GENERATIONS: dict[str, datetime] = {}
_GENERATION_LOCK = Lock()
_MAX_REPLAY_ENTRIES = 100_000
_JOURNAL_POLICY = "W03A-CLOSED-CHECKPOINTED-DELETE-v1"


MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x0080
READ_CONTROL = 0x00020000
FILE_SHARE_READ = 0x00000001
OPEN_EXISTING = 3
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ID_INFO_CLASS = 18
SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x1
GROUP_SECURITY_INFORMATION = 0x2
DACL_SECURITY_INFORMATION = 0x4


class FILE_ID_INFO(ctypes.Structure):
    _fields_ = [("VolumeSerialNumber", ctypes.c_ulonglong), ("FileId", ctypes.c_ubyte * 16)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD), ("ftCreationTime", wintypes.FILETIME),
        ("ftLastAccessTime", wintypes.FILETIME), ("ftLastWriteTime", wintypes.FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD), ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD), ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD),
    ]


@dataclass(frozen=True)
class CapturedSnapshot:
    image: bytes
    sha256: str
    identity: Any
    final_path: str
    generation_id: str
    manifest_digest: str
    attestation_issuer: str
    generation_consumption_id: str
    fixture_policy: str
    _seal: object = None


def _win_error(label: str) -> SnapshotError:
    return SnapshotError(f"{label}:winerror={ctypes.get_last_error()}")


def _configure_api() -> Any:
    if sys.platform != "win32":
        raise SnapshotError("windows_required")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel.GetFileSizeEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
    kernel.GetFileSizeEx.restype = wintypes.BOOL
    kernel.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetVolumePathNameW.restype = wintypes.BOOL
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.DWORD
    kernel.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetVolumeInformationW.restype = wintypes.BOOL
    kernel.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel.ReadFile.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    advapi.GetSecurityInfo.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID)]
    advapi.GetSecurityInfo.restype = wintypes.DWORD
    advapi.GetSecurityDescriptorLength.argtypes = [wintypes.LPVOID]
    advapi.GetSecurityDescriptorLength.restype = wintypes.DWORD
    advapi.MakeSelfRelativeSD.argtypes = [wintypes.LPVOID, wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD)]
    advapi.MakeSelfRelativeSD.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    return kernel, advapi


def _handle(path: str, *, directory: bool, kernel: Any) -> wintypes.HANDLE:
    flags = FILE_FLAG_OPEN_REPARSE_POINT | (FILE_FLAG_BACKUP_SEMANTICS if directory else 0)
    access = FILE_READ_ATTRIBUTES | READ_CONTROL if directory else GENERIC_READ | FILE_READ_ATTRIBUTES | READ_CONTROL
    handle = kernel.CreateFileW(path, access, FILE_SHARE_READ, None, OPEN_EXISTING, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise _win_error("create_file_failed")
    return handle


def _final_path(handle: wintypes.HANDLE, kernel: Any) -> str:
    size = 512
    while size <= 32768:
        buffer = ctypes.create_unicode_buffer(size)
        count = kernel.GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if count == 0:
            raise _win_error("final_path_unavailable")
        if count < size:
            return os.path.normcase(os.path.normpath(buffer.value))
        size = count + 1
    raise SnapshotError("final_path_too_long")


def _file_identity(handle: wintypes.HANDLE, kernel: Any) -> dict[str, str]:
    info = FILE_ID_INFO()
    if not kernel.GetFileInformationByHandleEx(handle, FILE_ID_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info)):
        raise _win_error("file_id_info_unavailable")
    legacy = BY_HANDLE_FILE_INFORMATION()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(legacy)):
        raise _win_error("file_attributes_unavailable")
    if legacy.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
        raise SnapshotError("reparse_point_rejected")
    if legacy.nNumberOfLinks != 1:
        raise SnapshotError("hardlink_alias_rejected")
    return {"volume_serial": f"{info.VolumeSerialNumber:016x}", "file_id": bytes(info.FileId).hex()}


def _security_descriptor_digest(handle: wintypes.HANDLE, kernel: Any, advapi: Any) -> str:
    owner = wintypes.LPVOID()
    group = wintypes.LPVOID()
    dacl = wintypes.LPVOID()
    sacl = wintypes.LPVOID()
    descriptor = wintypes.LPVOID()
    code = advapi.GetSecurityInfo(
        handle, SE_FILE_OBJECT,
        OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        ctypes.byref(owner), ctypes.byref(group), ctypes.byref(dacl), ctypes.byref(sacl), ctypes.byref(descriptor),
    )
    if code != 0 or not descriptor:
        raise SnapshotError(f"security_descriptor_unavailable:winerror={code}")
    try:
        needed = wintypes.DWORD(0)
        advapi.MakeSelfRelativeSD(descriptor, None, ctypes.byref(needed))
        if not needed.value:
            raise SnapshotError("security_descriptor_length_unavailable")
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi.MakeSelfRelativeSD(descriptor, buffer, ctypes.byref(needed)):
            raise _win_error("security_descriptor_normalization_failed")
        return hashlib.sha256(buffer.raw[:needed.value]).hexdigest()
    finally:
        kernel.LocalFree(descriptor)


def _read_handle(handle: wintypes.HANDLE, length: int, kernel: Any) -> bytes:
    if length < 100 or length > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("snapshot_size_out_of_bounds")
    chunks: list[bytes] = []
    remaining = length
    while remaining:
        amount = min(1024 * 1024, remaining)
        buffer = ctypes.create_string_buffer(amount)
        read = wintypes.DWORD(0)
        if not kernel.ReadFile(handle, buffer, amount, ctypes.byref(read), None):
            raise _win_error("read_file_failed")
        if read.value == 0:
            raise SnapshotError("unexpected_end_of_file")
        chunks.append(buffer.raw[:read.value])
        remaining -= read.value
    return b"".join(chunks)


def _verify_attestation(attestation: dict[str, Any], key: bytes, nonce: str, manifest_digest: str, trusted_issuer: str) -> None:
    if not isinstance(attestation, dict) or not isinstance(key, bytes) or len(key) < 32 or not nonce or not trusted_issuer:
        raise SnapshotError("trusted_attestation_required")
    signature = attestation.get("signature")
    if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise SnapshotError("attestation_signature_invalid")
    payload = dict(attestation)
    payload.pop("signature", None)
    try:
        actual = hmac.new(key, canonical_payload({"integrity": {"digest": ""}, "attestation": payload}), hashlib.sha256).hexdigest()
    except Exception as exc:
        raise SnapshotError("attestation_payload_invalid") from exc
    if not hmac.compare_digest(actual, signature):
        raise SnapshotError("attestation_signature_mismatch")
    if payload.get("generation_id") != nonce or payload.get("manifest_digest") != manifest_digest:
        raise SnapshotError("attestation_binding_mismatch")
    if payload.get("acl_policy_verified") is not True:
        raise SnapshotError("fixture_acl_policy_not_attested")
    if not trusted_issuer or payload.get("issuer") != trusted_issuer or not payload.get("issued_at"):
        raise SnapshotError("attestation_issuer_or_time_missing")
    try:
        issued = datetime.fromisoformat(str(payload["issued_at"]).replace("Z", "+00:00"))
        expires = datetime.fromisoformat(str(payload["expires_at"]).replace("Z", "+00:00"))
        fixture = payload["fixture_state"]
        consumption = payload["generation_consumption"]
        completed = datetime.fromisoformat(str(fixture["generation_completed_at"]).replace("Z", "+00:00"))
        consumed_at = datetime.fromisoformat(str(consumption["consumed_at"]).replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        if issued.tzinfo is None or expires.tzinfo is None or issued > now or expires <= now or (expires - issued).total_seconds() > 300:
            raise SnapshotError("attestation_stale_or_time_invalid")
        if (
            completed.tzinfo is None or consumed_at.tzinfo is None
            or completed > consumed_at or consumed_at > issued
        ):
            raise SnapshotError("fixture_generation_order_invalid")
    except (KeyError, ValueError, TypeError) as exc:
        raise SnapshotError("attestation_time_invalid") from exc
    fixture = payload.get("fixture_state")
    if not isinstance(fixture, dict) or set(fixture) != {
        "sqlite_handles_closed", "checkpoint_completed", "journal_policy",
        "journal_mode_after_checkpoint", "wal_state", "rollback_journal_state",
        "generation_completed_at",
    }:
        raise SnapshotError("fixture_closure_evidence_missing_or_malformed")
    if (
        fixture.get("sqlite_handles_closed") is not True
        or fixture.get("checkpoint_completed") is not True
        or fixture.get("journal_policy") != _JOURNAL_POLICY
        or fixture.get("journal_mode_after_checkpoint") != "DELETE"
        or fixture.get("wal_state") != "absent"
        or fixture.get("rollback_journal_state") != "absent"
    ):
        raise SnapshotError("fixture_closure_or_journal_policy_not_verified")
    consumption = payload.get("generation_consumption")
    if not isinstance(consumption, dict) or set(consumption) != {
        "status", "generation_id", "consumption_id", "consumed_at",
    }:
        raise SnapshotError("generation_consumption_evidence_missing_or_malformed")
    if (
        consumption.get("status") != "consumed"
        or consumption.get("generation_id") != nonce
        or type(consumption.get("consumption_id")) is not str
        or not consumption["consumption_id"]
    ):
        raise SnapshotError("generation_consumption_not_authenticated")


def _consume_generation(generation_id: str, consumption_id: str, expires_at: datetime) -> str:
    """Enforce process-local one-use; the trusted harness must enforce globally."""
    with _GENERATION_LOCK:
        now = datetime.now(timezone.utc)
        for key, expiry in list(_USED_GENERATIONS.items()):
            if expiry <= now:
                del _USED_GENERATIONS[key]
        if generation_id in _USED_GENERATIONS:
            raise SnapshotError("generation_replay_rejected")
        if len(_USED_GENERATIONS) >= _MAX_REPLAY_ENTRIES:
            raise SnapshotError("generation_replay_guard_capacity_exhausted")
        _USED_GENERATIONS[generation_id] = expires_at
    return consumption_id


def is_verified_snapshot(snapshot: Any) -> bool:
    """Check process-local capture provenance and image/digest consistency."""
    if not isinstance(snapshot, CapturedSnapshot) or snapshot._seal is not _CAPTURE_SEAL:
        return False
    if type(snapshot.image) is not bytes or type(snapshot.sha256) is not str:
        return False
    if type(snapshot.identity) is not type(MappingProxyType({})):
        return False
    if type(snapshot.manifest_digest) is not str or type(snapshot.generation_id) is not str:
        return False
    if snapshot.fixture_policy != _JOURNAL_POLICY or not snapshot.generation_consumption_id:
        return False
    return hmac.compare_digest(hashlib.sha256(snapshot.image).hexdigest(), snapshot.sha256)


def capture_snapshot(
    path: str | os.PathLike[str], *, test_root: str | os.PathLike[str],
    attestation: dict[str, Any], trusted_hmac_key: bytes, generation_id: str,
    manifest_digest: str, trusted_issuer: str,
) -> CapturedSnapshot:
    """Capture an authenticated fixture image from one locked Windows handle."""
    kernel, advapi = _configure_api()
    _verify_attestation(attestation, trusted_hmac_key, generation_id, manifest_digest, trusted_issuer)
    if not isinstance(path, (str, os.PathLike)) or not isinstance(test_root, (str, os.PathLike)):
        raise SnapshotError("fixture_paths_must_be_path_values")
    raw_path = os.fspath(path)
    raw_root = os.fspath(test_root)
    if type(raw_path) is not str or type(raw_root) is not str:
        raise SnapshotError("fixture_paths_must_be_unicode_strings")
    if raw_path.startswith(("\\\\", "//")) or raw_root.startswith(("\\\\", "//")):
        raise SnapshotError("network_or_unc_path_rejected")
    expires = datetime.fromisoformat(str(attestation["expires_at"]).replace("Z", "+00:00"))
    consumption_id = _consume_generation(
        generation_id,
        str(attestation["generation_consumption"]["consumption_id"]),
        expires,
    )
    source = Path(path).absolute()
    root = Path(test_root).absolute()
    if source.parent != root:
        raise SnapshotError("fixture_must_be_direct_child_of_test_root")
    if source == root or root not in source.parents:
        raise SnapshotError("target_outside_test_root")
    if source.suffix.lower() != ".sqlite":
        raise SnapshotError("unexpected_fixture_extension")

    held: list[wintypes.HANDLE] = []
    file_handle = None
    try:
        # Hold every directory component below the drive root. Private ACLs
        # plus no write/delete sharing prevent component replacement in scope.
        current = Path(source.anchor)
        components = list(root.parts[1:])
        for component in components:
            current = current / component
            directory_handle = _handle(str(current), directory=True, kernel=kernel)
            held.append(directory_handle)
            ident = BY_HANDLE_FILE_INFORMATION()
            if not kernel.GetFileInformationByHandle(directory_handle, ctypes.byref(ident)):
                raise _win_error("directory_attributes_unavailable")
            if not (ident.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) or (ident.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT):
                raise SnapshotError("directory_reparse_or_type_rejected")
            expected_dirs = attestation.get("directory_acl_sha256")
            if not isinstance(expected_dirs, list) or len(expected_dirs) != len(held):
                raise SnapshotError("directory_acl_attestation_incomplete")
            if _security_descriptor_digest(directory_handle, kernel, advapi) != expected_dirs[len(held) - 1]:
                raise SnapshotError("directory_acl_mismatch")

        file_handle = _handle(str(source), directory=False, kernel=kernel)
        file_attributes = BY_HANDLE_FILE_INFORMATION()
        if not kernel.GetFileInformationByHandle(file_handle, ctypes.byref(file_attributes)):
            raise _win_error("file_attributes_unavailable")
        if file_attributes.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
            raise SnapshotError("database_target_is_directory")
        identity_before = _file_identity(file_handle, kernel)
        final_file = _final_path(file_handle, kernel)
        final_root = _final_path(held[-1], kernel) if held else ""
        if not final_root or not final_file.startswith(final_root.rstrip("\\") + "\\"):
            raise SnapshotError("final_path_outside_attested_root")
        if os.path.normcase(final_root) != os.path.normcase(str(attestation.get("root_final_path", ""))):
            raise SnapshotError("root_identity_path_mismatch")
        volume_path = ctypes.create_unicode_buffer(32768)
        if not kernel.GetVolumePathNameW(final_file, volume_path, len(volume_path)):
            raise _win_error("volume_path_unavailable")
        if kernel.GetDriveTypeW(volume_path.value) != 3:  # DRIVE_FIXED only
            raise SnapshotError("non_local_fixed_volume_rejected")
        filesystem = ctypes.create_unicode_buffer(64)
        if not kernel.GetVolumeInformationW(volume_path.value, None, 0, None, None, None, filesystem, len(filesystem)):
            raise _win_error("filesystem_identity_unavailable")
        if filesystem.value.upper() != "NTFS" or attestation.get("filesystem") != "NTFS":
            raise SnapshotError("unsupported_filesystem")
        expected_identity = attestation.get("file_identity")
        if identity_before != expected_identity or os.path.normcase(final_file) != os.path.normcase(attestation.get("final_path", "")):
            raise SnapshotError("file_identity_mismatch")
        if _security_descriptor_digest(file_handle, kernel, advapi) != attestation.get("file_acl_sha256"):
            raise SnapshotError("file_acl_mismatch")

        size = ctypes.c_longlong()
        if not kernel.GetFileSizeEx(file_handle, ctypes.byref(size)):
            raise _win_error("file_size_unavailable")
        if size.value != attestation.get("size"):
            raise SnapshotError("file_size_mismatch")
        parent = source.parent
        for suffix in ("-wal", "-shm", "-journal"):
            if (parent / (source.name + suffix)).exists():
                raise SnapshotError(f"sqlite_sidecar_present:{suffix}")
        image = _read_handle(file_handle, size.value, kernel)
        identity_after = _file_identity(file_handle, kernel)
        size_after = ctypes.c_longlong()
        if not kernel.GetFileSizeEx(file_handle, ctypes.byref(size_after)):
            raise _win_error("post_capture_size_unavailable")
        digest = hashlib.sha256(image).hexdigest()
        if identity_after != identity_before or size_after.value != size.value:
            raise SnapshotError("file_changed_during_capture")
        if digest != attestation.get("sha256"):
            raise SnapshotError("snapshot_digest_mismatch")
        if _security_descriptor_digest(file_handle, kernel, advapi) != attestation.get("file_acl_sha256"):
            raise SnapshotError("file_acl_changed_during_capture")
        for suffix in ("-wal", "-shm", "-journal"):
            if (parent / (source.name + suffix)).exists():
                raise SnapshotError(f"sqlite_sidecar_appeared_during_capture:{suffix}")
        for handle, expected_acl in zip(held, attestation["directory_acl_sha256"]):
            if _security_descriptor_digest(handle, kernel, advapi) != expected_acl:
                raise SnapshotError("directory_acl_changed_during_capture")
        return CapturedSnapshot(
            image, digest, MappingProxyType(dict(identity_before)), final_file, generation_id, manifest_digest,
            str(attestation["issuer"]), consumption_id, _JOURNAL_POLICY, _CAPTURE_SEAL,
        )
    finally:
        if file_handle is not None:
            kernel.CloseHandle(file_handle)
        for handle in reversed(held):
            kernel.CloseHandle(handle)

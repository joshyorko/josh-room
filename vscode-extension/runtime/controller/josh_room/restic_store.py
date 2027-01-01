"""Bounded subprocess adapter for a pinned restic Room Store repository."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import select
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from itertools import chain
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from .adapter_contract import CancellationToken
from .cancellation import terminate_owned_process
from .private_paths import (
    AnonymousSecret,
    PrivatePathError,
    protect_private_directory,
    verify_private_path,
)

RESTIC_VERSION = "0.19.1"
SUPPORTED_REPOSITORY_FORMAT = 2
MAX_JSON_EVENT_BYTES = 1024 * 1024
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
# Maximum time a restic command may go without writing output. Long transfers
# stay alive as long as restic keeps reporting; only a silent process times out.
DEFAULT_IDLE_TIMEOUT_SECONDS = 300.0
MAX_ENTRIES = 1_000_000
MAX_SNAPSHOT_INVENTORY = 10_000
MAX_FORGET_SNAPSHOTS = 256
MAX_CA_BUNDLE_BYTES = 4 * 1024 * 1024
MAX_PASSWORD_FILE_BYTES = 64 * 1024
MAX_INTEGER = (1 << 63) - 1
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_REPOSITORY_ID = re.compile(r"^[0-9a-f]{64}$")
_SNAPSHOT_ID = re.compile(r"^[0-9a-f]{64}$")
_ENTRY_TYPE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SUBSET_FRACTION = re.compile(r"^([1-9][0-9]{0,8})/([1-9][0-9]{0,8})$")
_BACKUP_MESSAGE_TYPES = frozenset({"status", "verbose_status", "error", "summary"})
_RESTORE_MESSAGE_TYPES = frozenset({"status", "verbose_status", "error", "summary"})
_BASE_ENVIRONMENT = frozenset(
    {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "TMPDIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)
_PROVIDER_ENVIRONMENT = frozenset(
    {
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_DEFAULT_REGION",
    }
)


class ResticStoreErrorCode(StrEnum):
    NOT_OPEN = "not-open"
    INVALID_CONFIGURATION = "invalid-configuration"
    INVALID_OUTPUT = "invalid-output"
    VERSION_MISMATCH = "version-mismatch"
    REPOSITORY_FORMAT = "repository-format-mismatch"
    REPOSITORY_ID = "repository-id-invalid"
    REPOSITORY_MISSING = "repository-missing"
    INITIALIZE_FAILED = "initialize-failed"
    COMMAND_FAILED = "command-failed"
    UNKNOWN_EXIT = "unknown-exit"
    INCOMPLETE_BACKUP = "incomplete-backup"
    BACKUP_ERRORS = "backup-errors"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed-out"
    PROGRESS_CALLBACK_FAILED = "progress-callback-failed"
    CONFIRMATION_REQUIRED = "confirmation-required"


_ERROR_MESSAGES = {
    ResticStoreErrorCode.NOT_OPEN: "restic store context is not open",
    ResticStoreErrorCode.INVALID_CONFIGURATION: "restic store configuration is invalid",
    ResticStoreErrorCode.INVALID_OUTPUT: "restic returned invalid or unsupported output",
    ResticStoreErrorCode.VERSION_MISMATCH: "restic version does not match the pinned version",
    ResticStoreErrorCode.REPOSITORY_FORMAT: "restic repository format is unsupported",
    ResticStoreErrorCode.REPOSITORY_ID: "restic repository identity is invalid",
    ResticStoreErrorCode.REPOSITORY_MISSING: "restic repository does not exist",
    ResticStoreErrorCode.INITIALIZE_FAILED: "restic repository initialization failed",
    ResticStoreErrorCode.COMMAND_FAILED: "restic command failed",
    ResticStoreErrorCode.UNKNOWN_EXIT: "restic returned an unknown exit status",
    ResticStoreErrorCode.INCOMPLETE_BACKUP: "restic backup is incomplete and cannot be published",
    ResticStoreErrorCode.BACKUP_ERRORS: "restic backup reported source errors",
    ResticStoreErrorCode.CANCELLED: "restic operation was cancelled",
    ResticStoreErrorCode.TIMED_OUT: "restic operation timed out",
    ResticStoreErrorCode.PROGRESS_CALLBACK_FAILED: "restic progress handler failed",
    ResticStoreErrorCode.CONFIRMATION_REQUIRED: "explicit maintenance confirmation is required",
}


class ResticStoreError(RuntimeError):
    """Stable, path-free adapter error with bounded recovery metadata."""

    def __init__(
        self,
        code: ResticStoreErrorCode,
        *,
        exit_code: int | None = None,
        orphan_snapshot_id: str | None = None,
    ) -> None:
        self.code = code
        self.exit_code = exit_code
        self.orphan_snapshot_id = (
            orphan_snapshot_id if _valid_snapshot_id(orphan_snapshot_id) else None
        )
        super().__init__(_ERROR_MESSAGES[code])


@dataclass(frozen=True, slots=True)
class RepositoryInfo:
    repository_id: str
    repository_format: int


@dataclass(frozen=True, slots=True)
class ChildCapture:
    """The only backup permitted by a single-use child Save session."""

    workspace: Path
    private: Path
    parent: str
    tag: str


@dataclass(frozen=True, slots=True)
class BackupProgress:
    files_done: int | None
    total_files: int | None
    bytes_done: int | None
    total_bytes: int | None


@dataclass(frozen=True, slots=True)
class RestoreProgress:
    files_restored: int | None
    total_files: int | None
    bytes_restored: int | None
    total_bytes: int | None


@dataclass(frozen=True, slots=True)
class BackupSummary:
    snapshot_id: str | None
    files_new: int
    files_changed: int
    files_unmodified: int
    data_added: int
    data_added_packed: int
    total_bytes_processed: int
    errors: int
    force_scan: bool = False
    effective_parent_id: str | None = None


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    snapshot_id: str
    tree_id: str
    parent_snapshot_id: str | None
    time: str
    paths: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class SnapshotBackupSummary:
    data_added: int
    data_added_packed: int


@dataclass(frozen=True, slots=True)
class SnapshotInventoryItem:
    snapshot_id: str
    tree_id: str
    time: str
    parent_snapshot_id: str | None


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    path: str
    entry_type: str
    size: int | None
    mode: int | None
    link_target: str | None
    inode: int | None = field(default=None, compare=False, repr=False)
    mtime_ns: int | None = field(default=None, compare=False, repr=False)
    ctime_ns: int | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class CheckResult:
    read_data: bool
    read_data_subset: str | None = None


@dataclass(frozen=True, slots=True)
class ForgetPlan:
    repository_id: str
    snapshot_ids: tuple[str, ...]
    tree_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MaintenanceResult:
    operation: str
    dry_run: bool
    snapshot_ids: tuple[str, ...] = ()


def _valid_snapshot_id(value: object) -> bool:
    return isinstance(value, str) and _SNAPSHOT_ID.fullmatch(value) is not None


def _nonnegative_integer(value: object, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if type(value) is not int or value < 0 or value > MAX_INTEGER:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return value


def _load_json(raw: bytes | str) -> Any:
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None


def _nonblocking_descriptor(stream: Any) -> int | None:
    try:
        descriptor = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    try:
        os.set_blocking(descriptor, False)
    except (OSError, ValueError):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
    return descriptor


def parse_repository_config(raw: bytes | str) -> RepositoryInfo:
    value = _load_json(raw)
    if not isinstance(value, dict):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    repository_id = value.get("id")
    if not isinstance(repository_id, str) or _REPOSITORY_ID.fullmatch(repository_id) is None:
        raise ResticStoreError(ResticStoreErrorCode.REPOSITORY_ID)
    repository_format = value.get("version")
    if type(repository_format) is not int or repository_format <= 0:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return RepositoryInfo(repository_id, repository_format)


def _event(raw: bytes | str, *, max_event_bytes: int) -> dict[str, Any]:
    value = _json_object(raw, max_event_bytes=max_event_bytes)
    if not isinstance(value.get("message_type"), str):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return value


def _json_object(raw: bytes | str, *, max_event_bytes: int) -> dict[str, Any]:
    try:
        encoded = raw if isinstance(raw, bytes) else raw.encode("utf-8")
        if len(encoded) > max_event_bytes:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        value = json.loads(encoded)
    except ResticStoreError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
    if not isinstance(value, dict):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return value


def _snapshot_identifier(value: object, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if not _valid_snapshot_id(value):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return str(value)


def _progress(value: dict[str, Any]) -> BackupProgress:
    return BackupProgress(
        files_done=_nonnegative_integer(value.get("files_done"), optional=True),
        total_files=_nonnegative_integer(value.get("total_files"), optional=True),
        bytes_done=_nonnegative_integer(value.get("bytes_done"), optional=True),
        total_bytes=_nonnegative_integer(value.get("total_bytes"), optional=True),
    )


def _restore_progress(value: dict[str, Any]) -> RestoreProgress:
    return RestoreProgress(
        files_restored=_nonnegative_integer(value.get("files_restored"), optional=True),
        total_files=_nonnegative_integer(value.get("total_files"), optional=True),
        bytes_restored=_nonnegative_integer(value.get("bytes_restored"), optional=True),
        total_bytes=_nonnegative_integer(value.get("total_bytes"), optional=True),
    )


def parse_restore_events(
    events: Iterable[bytes | str],
    *,
    on_progress: Callable[[RestoreProgress], None] | None = None,
    max_event_bytes: int = MAX_JSON_EVENT_BYTES,
) -> RestoreProgress:
    """Consume ``restic restore --json`` output and return its final summary."""
    summary: RestoreProgress | None = None
    error_events = 0
    for raw in events:
        event = _event(raw, max_event_bytes=max_event_bytes)
        message_type = event["message_type"]
        if message_type not in _RESTORE_MESSAGE_TYPES or summary is not None:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        if message_type in {"status", "verbose_status"}:
            if on_progress is not None:
                try:
                    on_progress(_restore_progress(event))
                except Exception:  # noqa: BLE001 - callback diagnostics may contain paths/secrets.
                    raise ResticStoreError(ResticStoreErrorCode.PROGRESS_CALLBACK_FAILED) from None
        elif message_type == "error":
            error_events += 1
        else:
            summary = _restore_progress(event)
    if summary is None or error_events:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return summary


def parse_backup_events(
    events: Iterable[bytes | str],
    *,
    on_progress: Callable[[BackupProgress], None] | None = None,
    max_event_bytes: int = MAX_JSON_EVENT_BYTES,
) -> BackupSummary:
    summary: BackupSummary | None = None
    error_events = 0
    for raw in events:
        event = _event(raw, max_event_bytes=max_event_bytes)
        message_type = event["message_type"]
        if message_type not in _BACKUP_MESSAGE_TYPES:
            raise ResticStoreError(
                ResticStoreErrorCode.INVALID_OUTPUT,
                orphan_snapshot_id=summary.snapshot_id if summary else None,
            )
        if summary is not None:
            raise ResticStoreError(
                ResticStoreErrorCode.INVALID_OUTPUT,
                orphan_snapshot_id=summary.snapshot_id,
            )
        if message_type in {"status", "verbose_status"}:
            if on_progress is not None:
                try:
                    on_progress(_progress(event))
                except Exception:  # noqa: BLE001 - callback diagnostics may contain paths/secrets.
                    raise ResticStoreError(ResticStoreErrorCode.PROGRESS_CALLBACK_FAILED) from None
        elif message_type == "error":
            error_events += 1
        elif message_type == "summary":
            snapshot_id = _snapshot_identifier(event.get("snapshot_id"), required=False)
            required_counts = {
                name: _nonnegative_integer(event.get(name))
                for name in (
                    "files_new",
                    "files_changed",
                    "files_unmodified",
                    "data_added",
                    "data_added_packed",
                    "total_bytes_processed",
                )
            }
            summary_errors = _nonnegative_integer(event.get("errors", error_events))
            if summary_errors != error_events:
                raise ResticStoreError(
                    ResticStoreErrorCode.INVALID_OUTPUT,
                    orphan_snapshot_id=snapshot_id,
                )
            summary = BackupSummary(
                snapshot_id=snapshot_id,
                files_new=required_counts["files_new"],
                files_changed=required_counts["files_changed"],
                files_unmodified=required_counts["files_unmodified"],
                data_added=required_counts["data_added"],
                data_added_packed=required_counts["data_added_packed"],
                total_bytes_processed=required_counts["total_bytes_processed"],
                errors=summary_errors,
            )
    if summary is None:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    if summary.errors:
        raise ResticStoreError(
            ResticStoreErrorCode.BACKUP_ERRORS,
            orphan_snapshot_id=summary.snapshot_id,
        )
    return summary


def _validate_snapshot_id(snapshot_id: str) -> str:
    if not _valid_snapshot_id(snapshot_id):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
    return snapshot_id


def _explicit_snapshot_ids(snapshot_ids: Iterable[str]) -> tuple[str, ...]:
    if isinstance(snapshot_ids, (str, bytes)) or not isinstance(snapshot_ids, Iterable):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
    values: list[str] = []
    for snapshot_id in snapshot_ids:
        if len(values) >= MAX_FORGET_SNAPSHOTS:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        values.append(_validate_snapshot_id(snapshot_id))
    if not values or len(set(values)) != len(values):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
    return tuple(sorted(values))


def _parse_snapshot_record(
    snapshot: dict[str, Any], expected_snapshot_id: str | None = None
) -> SnapshotInfo:
    snapshot_id = _snapshot_identifier(snapshot.get("id"), required=True)
    tree_id = snapshot.get("tree")
    parent = snapshot.get("parent")
    time_value = snapshot.get("time")
    paths_value = snapshot.get("paths")
    try:
        timestamp = datetime.fromisoformat(time_value)
    except (AttributeError, TypeError, ValueError):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
    if (
        (expected_snapshot_id is not None and snapshot_id != expected_snapshot_id)
        or not isinstance(tree_id, str)
        or _REPOSITORY_ID.fullmatch(tree_id) is None
        or (parent is not None and not _valid_snapshot_id(parent))
        or not isinstance(time_value, str)
        or not time_value
        or len(time_value) > 128
        or timestamp.tzinfo is None
        or not isinstance(paths_value, list)
        or not paths_value
        or len(paths_value) > 256
    ):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    source_paths: list[str] = []
    for path in paths_value:
        if not isinstance(path, str) or not path or "\x00" in path:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        try:
            if len(path.encode("utf-8")) > 4096:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        except UnicodeEncodeError:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
        source_paths.append(path)
    return SnapshotInfo(snapshot_id, tree_id, parent, time_value, tuple(source_paths))


def parse_snapshot(raw: bytes | str, expected_snapshot_id: str) -> SnapshotInfo:
    expected = _validate_snapshot_id(expected_snapshot_id)
    value = _load_json(raw)
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return _parse_snapshot_record(value[0], expected)


def parse_snapshot_inventory(
    raw: bytes | str,
    *,
    max_snapshots: int = MAX_SNAPSHOT_INVENTORY,
) -> tuple[SnapshotInventoryItem, ...]:
    if type(max_snapshots) is not int or not 1 <= max_snapshots <= MAX_SNAPSHOT_INVENTORY:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
    if not isinstance(raw, (bytes, str)):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    try:
        encoded_length = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
    except UnicodeEncodeError:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
    if encoded_length > MAX_CAPTURE_BYTES:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    value = _load_json(raw)
    if not isinstance(value, list) or len(value) > max_snapshots:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    snapshots: list[SnapshotInventoryItem] = []
    seen_ids: set[str] = set()
    for record in value:
        if not isinstance(record, dict):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        private_snapshot = _parse_snapshot_record(record)
        if private_snapshot.snapshot_id in seen_ids:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        seen_ids.add(private_snapshot.snapshot_id)
        snapshots.append(
            SnapshotInventoryItem(
                private_snapshot.snapshot_id,
                private_snapshot.tree_id,
                private_snapshot.time,
                private_snapshot.parent_snapshot_id,
            )
        )
    return tuple(snapshots)


def _normalize_virtual_path(path: object, max_event_bytes: int) -> str:
    if not isinstance(path, str) or not path:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    try:
        if len(path.encode("utf-8")) > max_event_bytes:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    except UnicodeEncodeError:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
    if path == "/":
        return "."
    if not path.startswith("/") or path.startswith("//") or "\\" in path or "\x00" in path:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    components = path[1:].split("/")
    if any(component in {"", ".", ".."} for component in components):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
    return "/".join(components)


def _parse_rfc3339_ns(value: Any) -> int | None:
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        tz_pos = value.rfind("Z")
        if tz_pos != -1:
            main, tz = value[:tz_pos], "+00:00"
        else:
            plus = value.rfind("+")
            minus = value.rfind("-", value.index("T"))
            split = max(plus, minus)
            if split == -1:
                return None
            main, tz = value[:split], value[split:]
        if "." in main:
            sec_part, frac = main.split(".", 1)
            nanos = int(frac.ljust(9, "0")[:9])
        else:
            sec_part, nanos = main, 0
        dt = datetime.fromisoformat(sec_part + tz)
        return int(dt.timestamp()) * 1_000_000_000 + nanos
    except (ValueError, TypeError):
        return None


def parse_snapshot_entries(
    events: Iterable[bytes | str],
    expected_snapshot: SnapshotInfo,
    *,
    max_event_bytes: int = MAX_JSON_EVENT_BYTES,
    max_entries: int = MAX_ENTRIES,
) -> Iterator[SnapshotEntry]:
    if not isinstance(expected_snapshot, SnapshotInfo):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
    expected = _validate_snapshot_id(expected_snapshot.snapshot_id)
    if (
        not isinstance(expected_snapshot.tree_id, str)
        or _REPOSITORY_ID.fullmatch(expected_snapshot.tree_id) is None
        or not expected_snapshot.paths
    ):
        raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
    header_seen = False
    entry_count = 0
    seen_paths: set[str] = set()
    for raw in events:
        event = _json_object(raw, max_event_bytes=max_event_bytes)
        struct_type = event.get("struct_type")
        if struct_type == "snapshot":
            paths = event.get("paths")
            if (
                header_seen
                or event.get("message_type") != "snapshot"
                or event.get("id") != expected
                or event.get("tree") != expected_snapshot.tree_id
                or not isinstance(paths, list)
                or tuple(paths) != expected_snapshot.paths
            ):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            header_seen = True
            continue
        if (
            struct_type != "node"
            or event.get("message_type") != "node"
            or not header_seen
        ):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        path = _normalize_virtual_path(event.get("path"), max_event_bytes)
        entry_type = event.get("type")
        if (
            not isinstance(entry_type, str)
            or _ENTRY_TYPE.fullmatch(entry_type) is None
        ):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        if path in seen_paths:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        seen_paths.add(path)
        size = _nonnegative_integer(event.get("size"), optional=True)
        mode = _nonnegative_integer(event.get("mode"), optional=True)
        link_target = event.get("linktarget")
        if link_target is not None:
            if not isinstance(link_target, str):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            try:
                if len(link_target.encode("utf-8")) > max_event_bytes:
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            except UnicodeEncodeError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
        entry_count += 1
        if entry_count > max_entries:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        inode = _nonnegative_integer(event.get("inode"), optional=True)
        mtime_ns = _parse_rfc3339_ns(event.get("mtime"))
        ctime_ns = _parse_rfc3339_ns(event.get("ctime"))
        yield SnapshotEntry(
            path, entry_type, size, mode, link_target,
            inode=inode, mtime_ns=mtime_ns, ctime_ns=ctime_ns,
        )
    if not header_seen:
        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)


class _SaveSession:
    """One private pair of pipes per Save phase, closed with the owning store."""

    def __init__(self, process, timeout, capture: ChildCapture | None = None):
        self.process = process
        self.capture = capture
        self.attempted = False
        self.snapshot_id = None
        self.timeout = timeout
        self.pending = bytearray()
        self.ready = True
        self.fd = _nonblocking_descriptor(process.stdout)
        if self.fd is None:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        self._poller = select.poll() if hasattr(select, "poll") else None
        if self._poller is not None:
            self._poller.register(self.fd, select.POLLIN)

    def _take(self, size, deadline):
        while len(self.pending) < size:
            if time.monotonic() >= deadline:
                raise ResticStoreError(ResticStoreErrorCode.TIMED_OUT)
            try:
                chunk = os.read(self.fd, 65536)
            except BlockingIOError:
                if self._poller is None:  # Windows pipes don't support select.
                    time.sleep(0.001)
                else:
                    remaining = deadline - time.monotonic()
                    self._poller.poll(max(1, int(min(remaining, 60) * 1000)))
                continue
            if not chunk:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            self.pending.extend(chunk)
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result

    def frames(self, request, limit):
        if not self.ready:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        self.ready = False
        deadline = time.monotonic() + self.timeout
        try:
            self.process.stdin.write(request.encode("ascii") + b"\n")
            self.process.stdin.flush()
            while True:
                size = int.from_bytes(self._take(4, deadline), "big")
                if size == 0:
                    if self.pending:
                        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                    self.ready = True
                    return
                if size > limit:
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                yield self._take(size, deadline)
        except OSError:
            raise ResticStoreError(ResticStoreErrorCode.COMMAND_FAILED) from None

    def one(self, request, limit):
        frames = self.frames(request, limit)
        result = next(frames, None)
        if result is None or next(frames, None) is not None:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        return result


class ResticStore:
    """Context-scoped access to one explicitly versioned restic repository."""

    def __init__(
        self,
        *,
        repository: str | Path,
        cache_dir: Path,
        password_file: Path | AnonymousSecret,
        ca_bundle: Path | None = None,
        provider_env: Mapping[str, str] | None = None,
        s3_bucket_lookup: str | None = None,
        executable: str = "restic",
        process_factory: Callable[..., Any] = subprocess.Popen,
        terminate_process: Callable[[Any], None] = terminate_owned_process,
        command_timeout: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        max_json_event_bytes: int = MAX_JSON_EVENT_BYTES,
        max_capture_bytes: int = MAX_CAPTURE_BYTES,
        max_entries: int = MAX_ENTRIES,
    ) -> None:
        repository_value = str(repository)
        if repository_value.startswith("s3:"):
            try:
                remote = urlsplit(repository_value[3:])
                host = remote.hostname
                port = remote.port
            except ValueError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
            try:
                address = ipaddress.ip_address(host) if host else None
                loopback = bool(
                    address
                    and address.is_loopback
                    and not (
                        isinstance(address, ipaddress.IPv6Address)
                        and address.ipv4_mapped is not None
                    )
                    and "%" not in host
                )
            except ValueError:
                loopback = host.lower() == "localhost" if host else False
            if (
                remote.scheme not in {"https", "http"}
                or (remote.scheme == "http" and not loopback)
                or not host
                or (port is not None and not 1 <= port <= 65535)
                or remote.username
                or remote.password
                or remote.query
                or remote.fragment
                or not any(segment for segment in remote.path.split("/") if segment)
            ):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        else:
            try:
                repository_value = str(Path(repository_value).expanduser().resolve())
            except OSError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
        self._repository = repository_value
        self._cache_dir = Path(cache_dir)
        self._password_file = password_file if isinstance(password_file, AnonymousSecret) else Path(password_file)
        self._ca_bundle = Path(ca_bundle) if ca_bundle is not None else None
        self._provider_env = self._validate_provider_env(provider_env or {})
        if s3_bucket_lookup not in {None, "dns", "path"}:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        self._s3_bucket_lookup = s3_bucket_lookup
        self._executable = executable
        self._process_factory = process_factory
        self._terminate_process = terminate_process
        self._command_timeout = command_timeout
        self._max_json_event_bytes = max_json_event_bytes
        self._max_capture_bytes = max_capture_bytes
        self._max_entries = max_entries
        self._entered = False
        self._read_only = False
        self._exact_reader = False
        self._save_session: _SaveSession | None = None
        self._active_process: Any | None = None
        self._repository_info: RepositoryInfo | None = None
        self.data_added_bytes = 0
        self._snapshot_info: dict[str, SnapshotInfo] = {}
        if command_timeout <= 0 or max_json_event_bytes <= 0 or max_capture_bytes <= 0 or max_entries <= 0:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)

    @staticmethod
    def _validate_provider_env(values: Mapping[str, str]) -> dict[str, str]:
        if any(key not in _PROVIDER_ENVIRONMENT for key in values):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        if any(not isinstance(value, str) or not value for value in values.values()):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        if ("AWS_ACCESS_KEY_ID" in values) != ("AWS_SECRET_ACCESS_KEY" in values):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        return dict(values)

    def __enter__(self) -> Self:
        if self._entered:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        try:
            password_stat = (
                os.fstat(self._password_file.fd) if isinstance(self._password_file, AnonymousSecret)
                else self._password_file.lstat()
            )
        except OSError:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
        if (
            not stat.S_ISREG(password_stat.st_mode)
            or password_stat.st_size <= 0
            or password_stat.st_size > MAX_PASSWORD_FILE_BYTES
        ):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        try:
            if not isinstance(self._password_file, AnonymousSecret):
                verify_private_path(self._password_file, directory=False)
        except PrivatePathError:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
        if self._ca_bundle is not None:
            try:
                ca_stat = self._ca_bundle.lstat()
            except OSError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
            if (
                not stat.S_ISREG(ca_stat.st_mode)
                or stat.S_ISLNK(ca_stat.st_mode)
                or getattr(ca_stat, "st_file_attributes", 0)
                & _FILE_ATTRIBUTE_REPARSE_POINT
                or ca_stat.st_size <= 0
                or ca_stat.st_size > MAX_CA_BUNDLE_BYTES
            ):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            try:
                self._ca_bundle = self._ca_bundle.resolve(strict=True)
            except OSError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
        try:
            try:
                cache_stat = self._cache_dir.lstat()
            except FileNotFoundError:
                self._cache_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
                protect_private_directory(self._cache_dir)
            else:
                if not stat.S_ISDIR(cache_stat.st_mode):
                    raise PrivatePathError("private cache directory is invalid")
                verify_private_path(self._cache_dir, directory=True)
        except (OSError, PrivatePathError):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
        self._entered = True
        return self

    def __exit__(self, _type, _value, _traceback) -> None:
        process = self._active_process
        if process is not None and process.poll() is None:
            self._terminate_process(process)
        self._active_process = None
        self._entered = False
        self._read_only = False
        self._exact_reader = False
        self._snapshot_info.clear()
        if self._save_session is not None:
            reader, self._save_session = self._save_session.process, None
            try:
                reader.stdin.close()
                reader.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                # communicate() in the process terminator would flush the closed pipe.
                reader.stdin = None
                self._terminate(reader)
            finally:
                reader.stdout.close()

    def _ensure_open(self) -> None:
        if not self._entered:
            raise ResticStoreError(ResticStoreErrorCode.NOT_OPEN)

    def _environment(self) -> dict[str, str]:
        env = {key: os.environ[key] for key in _BASE_ENVIRONMENT if key in os.environ}
        env.update(
            {
                "LC_ALL": "C",
                "RESTIC_REPOSITORY": self._repository,
                "RESTIC_PASSWORD_FILE": (
                    self._password_file.subprocess_path if isinstance(self._password_file, AnonymousSecret)
                    else str(self._password_file)
                ),
                "RESTIC_CACHE_DIR": str(self._cache_dir),
                "RESTIC_PROGRESS_FPS": "2",
            }
        )
        if self._ca_bundle is not None:
            env["RESTIC_CACERT"] = str(self._ca_bundle)
        env.update(self._provider_env)
        return env

    def _spawn(self, args: list[str], *, cwd: Path | None = None, reader: Path | None = None) -> Any:
        if self._exact_reader and args[:2] != ["--no-lock", "room-read"]:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        if self._read_only:
            command = args[1] if args[0] == "--no-lock" else args[0]
            if command not in {"version", "cat", "ls", "dump", "snapshots", "room-read"}:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            if command != "version" and args[0] != "--no-lock":
                args = ["--no-lock", *args]
        if self._s3_bucket_lookup is not None:
            args = ["-o", f"s3.bucket-lookup={self._s3_bucket_lookup}", *args]
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": self._environment(),
            "stdin": subprocess.PIPE if reader else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
            if isinstance(self._password_file, AnonymousSecret):
                kwargs["pass_fds"] = (self._password_file.fd,)
        elif os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            process = self._process_factory([str(reader) if reader else self._executable, *args], **kwargs)
        except OSError:
            raise ResticStoreError(ResticStoreErrorCode.COMMAND_FAILED) from None
        self._active_process = process
        return process

    def _terminate(self, process: Any) -> None:
        if process.poll() is None:
            self._terminate_process(process)

    @contextmanager
    def _process(self, args: list[str], *, cwd: Path | None = None) -> Iterator[Any]:
        process = self._spawn(args, cwd=cwd)
        try:
            yield process
        except BaseException:
            self._terminate(process)
            raise
        finally:
            stdout = getattr(process, "stdout", None)
            if stdout is not None:
                stdout.close()
            if self._active_process is process:
                self._active_process = None

    def _wait(self, process: Any) -> int:
        try:
            return process.wait(timeout=self._command_timeout)
        except subprocess.TimeoutExpired:
            self._terminate(process)
            raise ResticStoreError(ResticStoreErrorCode.TIMED_OUT) from None

    def _read_lines(
        self,
        process: Any,
        cancellation: CancellationToken | None = None,
    ) -> Iterator[bytes]:
        stdout = process.stdout
        if stdout is None:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        deadline = time.monotonic() + self._command_timeout
        descriptor = _nonblocking_descriptor(stdout)
        if descriptor is None:
            while True:
                if cancellation is not None and cancellation.cancelled:
                    raise ResticStoreError(ResticStoreErrorCode.CANCELLED)
                if time.monotonic() >= deadline:
                    raise ResticStoreError(ResticStoreErrorCode.TIMED_OUT)
                line = stdout.readline(self._max_json_event_bytes + 1)
                if not line:
                    return
                deadline = time.monotonic() + self._command_timeout
                if len(line) > self._max_json_event_bytes:
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                yield line
        buffered = bytearray()
        while True:
            if cancellation is not None and cancellation.cancelled:
                raise ResticStoreError(ResticStoreErrorCode.CANCELLED)
            if time.monotonic() >= deadline:
                raise ResticStoreError(ResticStoreErrorCode.TIMED_OUT)
            try:
                chunk = os.read(descriptor, 64 * 1024)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
            if not chunk:
                if buffered:
                    yield bytes(buffered)
                return
            deadline = time.monotonic() + self._command_timeout
            buffered.extend(chunk)
            while True:
                newline = buffered.find(b"\n")
                if newline < 0:
                    break
                line = bytes(buffered[: newline + 1])
                del buffered[: newline + 1]
                if len(line) > self._max_json_event_bytes:
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                yield line
            if len(buffered) > self._max_json_event_bytes:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)

    def _read_capture(self, process: Any, *, max_bytes: int | None = None) -> bytes:
        stdout = process.stdout
        if stdout is None:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        limit = self._max_capture_bytes if max_bytes is None else min(max_bytes, self._max_capture_bytes)
        deadline = time.monotonic() + self._command_timeout
        descriptor = _nonblocking_descriptor(stdout)
        if descriptor is None:
            output = stdout.read(limit + 1)
            if len(output) > limit:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            return output
        output = bytearray()
        while True:
            if time.monotonic() >= deadline:
                self._terminate(process)
                raise ResticStoreError(ResticStoreErrorCode.TIMED_OUT)
            try:
                chunk = os.read(descriptor, min(64 * 1024, limit + 1 - len(output)))
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
            if not chunk:
                return bytes(output)
            deadline = time.monotonic() + self._command_timeout
            output.extend(chunk)
            if len(output) > limit:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)

    def _capture(self, args: list[str], *, allowed_exit_codes: frozenset[int] = frozenset({0})) -> tuple[int, bytes]:
        with self._process(args) as process:
            output = self._read_capture(process)
            code = self._wait(process)
            if code not in allowed_exit_codes:
                self._raise_exit(code)
            return code, output

    def _ensure_version(self) -> None:
        _code, output = self._capture(["version"])
        fields = output.decode("utf-8", errors="replace").split()
        if len(fields) < 2 or fields[0] != "restic" or fields[1] != RESTIC_VERSION:
            raise ResticStoreError(ResticStoreErrorCode.VERSION_MISMATCH)

    def _read_repository_info(self, *, allow_missing: bool = False) -> RepositoryInfo | None:
        allowed = frozenset({0, 10}) if allow_missing else frozenset({0})
        code, output = self._capture(["cat", "config"], allowed_exit_codes=allowed)
        if code == 10:
            return None
        info = parse_repository_config(output)
        if info.repository_format != SUPPORTED_REPOSITORY_FORMAT:
            raise ResticStoreError(ResticStoreErrorCode.REPOSITORY_FORMAT)
        return info

    def initialize(self) -> RepositoryInfo:
        self._ensure_open()
        self._snapshot_info.clear()
        self._ensure_version()
        info = self._read_repository_info(allow_missing=True)
        if info is None:
            code, _ = self._capture(
                ["init", "--repository-version", str(SUPPORTED_REPOSITORY_FORMAT)],
                allowed_exit_codes=frozenset({0, 1}),
            )
            if code != 0:
                # A competing creator may win initialization. Reopen only an
                # already-existing, explicitly compatible repository.
                info = self._read_repository_info(allow_missing=True)
                if info is None:
                    raise ResticStoreError(
                        ResticStoreErrorCode.INITIALIZE_FAILED, exit_code=code
                    )
            else:
                info = self._read_repository_info()
        if info is None:
            raise ResticStoreError(ResticStoreErrorCode.INITIALIZE_FAILED)
        self._repository_info = info
        return info

    def open_existing(self, *, read_only: bool = False) -> RepositoryInfo:
        """Validate an existing repository without creating or migrating it."""
        self._ensure_open()
        self._read_only = read_only
        self._snapshot_info.clear()
        self._ensure_version()
        info = self._read_repository_info(allow_missing=True)
        if info is None:
            self._repository_info = None
            raise ResticStoreError(ResticStoreErrorCode.REPOSITORY_MISSING)
        self._repository_info = info
        return info

    def open_for_save(self, repository_id: str, *, capture: ChildCapture | None = None) -> RepositoryInfo:
        """Bind one locked session to the authenticated namespace and optional child."""
        self._ensure_open()
        if self._read_only or self._save_session is not None or not _valid_snapshot_id(repository_id):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        executable = None
        if capture is not None and sys.platform == "linux":
            executable = self._verified_reader(for_save=True, for_append=True)
        if executable is None:
            capture = None
            executable = self._verified_reader(for_save=True)
        if executable is None:
            return self.open_existing()
        self._ensure_version()
        self._snapshot_info.clear()
        if capture is None:
            process = self._spawn(["room-inspect", repository_id], reader=executable)
        else:
            root = self._validate_workspace(capture.workspace, None)
            if (
                root != capture.workspace or not _valid_snapshot_id(capture.parent)
                or not re.fullmatch(r"composition:jat-[0-9a-f]{32}", capture.tag)
                or capture.private.resolve() != capture.private or capture.private.is_relative_to(root)
            ):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            process = self._spawn(
                ["room-append", repository_id, capture.parent, capture.tag, str(capture.private)],
                reader=executable, cwd=root,
            )
        self._save_session = _SaveSession(process, self._command_timeout, capture)
        self._active_process = None
        info = parse_repository_config(self._save_session.one("config", self._max_capture_bytes))
        if info != RepositoryInfo(repository_id, SUPPORTED_REPOSITORY_FORMAT):
            raise ResticStoreError(ResticStoreErrorCode.REPOSITORY_ID)
        self._repository_info = info
        return info

    def finish_child_capture(self) -> None:
        """Require a clean writer exit before publishing the encrypted descriptor."""
        session = self._save_session
        if session is None or session.capture is None:
            return
        if not session.ready or (session.attempted and session.snapshot_id is None):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        process = session.process
        try:
            process.stdin.close()
            process.stdin = None
            self._raise_exit(self._wait(process), orphan_snapshot_id=session.snapshot_id)
            if os.read(session.fd, 1):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        except OSError:
            raise ResticStoreError(ResticStoreErrorCode.COMMAND_FAILED) from None
        finally:
            self._save_session = None
            self._terminate(process)
            process.stdout.close()

    def validate_existing(self) -> RepositoryInfo:
        """Read-only alias for :meth:`open_existing`."""
        return self.open_existing()

    def _require_initialized(self) -> None:
        self._ensure_open()
        if self._repository_info is None:
            raise ResticStoreError(ResticStoreErrorCode.NOT_OPEN)

    @property
    def repository_info(self) -> RepositoryInfo:
        self._require_initialized()
        assert self._repository_info is not None
        return self._repository_info

    def _validate_workspace(self, workspace: Path, exclude_file: Path | None) -> Path:
        try:
            root = Path(workspace).resolve(strict=True)
        except OSError:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
        if not root.is_dir():
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        protected = [self._cache_dir]
        if isinstance(self._password_file, Path):
            protected.append(self._password_file)
        if self._ca_bundle is not None:
            protected.append(self._ca_bundle)
        if not self._repository.startswith("s3:"):
            protected.append(Path(self._repository))
        if exclude_file is not None:
            try:
                policy = Path(exclude_file).resolve(strict=True)
            except OSError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
            if not policy.is_file():
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            protected.append(policy)
        for item in protected:
            try:
                Path(item).resolve().relative_to(root)
            except ValueError:
                continue
            except OSError:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION) from None
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        return root

    def backup(
        self,
        workspace: Path,
        parent: str | None = None,
        excludes: Path | None = None,
        on_progress: Callable[[BackupProgress], None] | None = None,
        cancellation: CancellationToken | None = None,
        tags: tuple[str, ...] = (),
        skip_if_unchanged: bool = True,
    ) -> BackupSummary:
        self._require_initialized()
        root = self._validate_workspace(workspace, excludes)
        if parent is not None:
            _validate_snapshot_id(parent)
        if on_progress is not None and not callable(on_progress):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        if cancellation is not None and cancellation.cancelled:
            raise ResticStoreError(ResticStoreErrorCode.CANCELLED)
        session = self._save_session
        if session is not None and session.capture is not None:
            capture = session.capture
            if (
                session.attempted or root != capture.workspace or parent != capture.parent
                or tags != (capture.tag,) or skip_if_unchanged or cancellation is not None
                or excludes is None or excludes.is_symlink() or excludes.resolve().parent != capture.private
                or not re.fullmatch(r"excludes-[0-9a-f]{32}", excludes.name)
            ):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            session.attempted = True
            try:
                summary = parse_backup_events(
                    session.frames("backup " + excludes.name, self._max_json_event_bytes),
                    on_progress=on_progress, max_event_bytes=self._max_json_event_bytes,
                )
            except ResticStoreError as error:
                code = session.process.poll()
                if code:
                    self._raise_exit(code, orphan_snapshot_id=error.orphan_snapshot_id)
                raise
            session.snapshot_id = _validate_snapshot_id(summary.snapshot_id)
            self.data_added_bytes += summary.data_added
            return replace(summary, effective_parent_id=parent)
        # Restic otherwise auto-selects a matching snapshot from another Room.
        force_scan = parent is None or sys.platform.startswith("win")
        args = ["backup", "--json"]
        if skip_if_unchanged:
            args.append("--skip-if-unchanged")
        args.append("--no-scan")
        args.extend(self._tag_args(tags))
        if force_scan:
            args.append("--force")
        elif parent is not None:
            args.extend(["--parent", parent])
        if excludes is not None:
            args.extend(["--exclude-file", str(Path(excludes).resolve())])
        args.extend(["--", "."])
        with self._process(args, cwd=root) as process:
            def events() -> Iterator[bytes]:
                yield from self._read_lines(process, cancellation)

            try:
                summary = parse_backup_events(
                    events(),
                    on_progress=on_progress,
                    max_event_bytes=self._max_json_event_bytes,
                )
            except ResticStoreError as error:
                code = process.poll()
                if code is not None and code != 0:
                    self._raise_exit(code, orphan_snapshot_id=error.orphan_snapshot_id)
                self._terminate(process)
                raise
            code = self._wait(process)
            if cancellation is not None and cancellation.cancelled:
                raise ResticStoreError(
                    ResticStoreErrorCode.CANCELLED,
                    exit_code=code,
                    orphan_snapshot_id=summary.snapshot_id,
                )
            self._raise_exit(code, orphan_snapshot_id=summary.snapshot_id)
            self.data_added_bytes += summary.data_added
            return replace(
                summary,
                force_scan=force_scan,
                effective_parent_id=None if force_scan else parent,
            )

    @staticmethod
    def _raise_exit(code: int, *, orphan_snapshot_id: str | None = None) -> None:
        if code == 0:
            return
        if code == 3:
            raise ResticStoreError(
                ResticStoreErrorCode.INCOMPLETE_BACKUP,
                exit_code=code,
                orphan_snapshot_id=orphan_snapshot_id,
            )
        if code in {130, -2, -15}:
            raise ResticStoreError(
                ResticStoreErrorCode.CANCELLED,
                exit_code=code,
                orphan_snapshot_id=orphan_snapshot_id,
            )
        if code not in {1, 2, 10, 11, 12, 14, 15, 16}:
            raise ResticStoreError(
                ResticStoreErrorCode.UNKNOWN_EXIT,
                exit_code=code,
                orphan_snapshot_id=orphan_snapshot_id,
            )
        raise ResticStoreError(
            ResticStoreErrorCode.COMMAND_FAILED,
            exit_code=code,
            orphan_snapshot_id=orphan_snapshot_id,
        )

    def snapshot(self, snapshot_id: str) -> SnapshotInfo:
        self._require_initialized()
        snapshot_id = _validate_snapshot_id(snapshot_id)
        cached = self._snapshot_info.get(snapshot_id)
        if cached is not None:
            return cached
        if self._save_session is not None:
            output = b"[" + self._save_session.one("snapshot " + snapshot_id, self._max_capture_bytes) + b"]"
        else:
            _code, output = self._capture(["snapshots", "--json", snapshot_id])
        snapshot = parse_snapshot(output, snapshot_id)
        self._snapshot_info[snapshot_id] = snapshot
        return snapshot

    def snapshot_backup_summary(self, snapshot_id: str) -> SnapshotBackupSummary:
        """Read authenticated persisted accounting; never substitute unknown zeroes."""
        self._require_initialized()
        snapshot_id = _validate_snapshot_id(snapshot_id)
        _code, raw = self._capture(["cat", "snapshot", snapshot_id])
        value = _load_json(raw)
        if not isinstance(value, dict) or value.get("id", snapshot_id) != snapshot_id:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        _parse_snapshot_record({**value, "id": snapshot_id}, snapshot_id)
        summary = value.get("summary")
        if not isinstance(summary, dict):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        return SnapshotBackupSummary(
            _nonnegative_integer(summary.get("data_added")),
            _nonnegative_integer(summary.get("data_added_packed")),
        )

    @staticmethod
    def _tag_args(tags):
        if (not isinstance(tags, tuple) or len(tags) > 4
                or any(not isinstance(tag, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', tag) is None for tag in tags)):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        return [value for tag in tags for value in ('--tag', tag)]

    def snapshots(self, *, tags: tuple[str, ...] = ()) -> tuple[SnapshotInventoryItem, ...]:
        """Return a bounded, read-only inventory with private fields omitted."""
        self._require_initialized()
        tag_args = self._tag_args(tags)
        if self._save_session is not None and len(tags) <= 1:
            output = bytearray(b"[")
            for item in self._save_session.frames(" ".join(("list", *tags)), self._max_capture_bytes):
                if len(output) > 1:
                    output.extend(b",")
                if len(output) + len(item) + 1 > self._max_capture_bytes:
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                output.extend(item)
            return parse_snapshot_inventory(bytes(output) + b"]")
        _code, output = self._capture(["snapshots", "--json", *tag_args])
        return parse_snapshot_inventory(output)

    def _listing(self, snapshot):
        if self._save_session is not None:
            lines = self._save_session.frames("ls " + snapshot.snapshot_id, self._max_json_event_bytes)
            yield from parse_snapshot_entries(
                lines, snapshot, max_event_bytes=self._max_json_event_bytes, max_entries=self._max_entries,
            )
            return
        with self._process(["ls", "--json", snapshot.snapshot_id]) as process:
            try:
                yield from parse_snapshot_entries(
                    self._read_lines(process), snapshot,
                    max_event_bytes=self._max_json_event_bytes, max_entries=self._max_entries,
                )
            except ResticStoreError:
                code = process.poll()
                if code is not None and code != 0:
                    self._raise_exit(code)
                self._terminate(process)
                raise
            self._raise_exit(self._wait(process))

    def entries(
        self, snapshot_id: str, *, expected_tree_id: str | None = None, use_cached_inventory: bool = True,
    ) -> Iterator[SnapshotEntry]:
        self._require_initialized()
        snapshot_id = _validate_snapshot_id(snapshot_id)
        from .parent_inventory import read_inventory, write_inventory

        if expected_tree_id is not None:
            if _REPOSITORY_ID.fullmatch(expected_tree_id) is None:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            if use_cached_inventory:
                cached = read_inventory(self._cache_dir, self._repository, self._repository_info.repository_id, snapshot_id, expected_tree_id)
                if cached is not None and all(
                    row.entry_type != "symlink" or row.link_target is not None for row in cached
                ):
                    yield from cached
                    return
        snapshot = self.snapshot(snapshot_id)
        if expected_tree_id is not None and snapshot.tree_id != expected_tree_id:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        rows = []
        for row in self._listing(snapshot):
            rows.append(row)
            if row.entry_type != "symlink":
                yield row
        trees: dict[str, dict[str, dict[str, Any]]] = {}
        tree_entries = 0
        for index, row in enumerate(rows):
            if row.entry_type != "symlink":
                continue
            tree_id = snapshot.tree_id
            parts = row.path.split("/")
            for depth, name in enumerate(parts):
                if tree_id not in trees:
                    trees[tree_id] = self.tree_nodes(tree_id)
                    tree_entries += len(trees[tree_id])
                    if tree_entries > self._max_entries:
                        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                node = trees[tree_id].get(name)
                if node is None:
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                if depth < len(parts) - 1:
                    tree_id = node.get("subtree")
                    if node.get("type") != "dir" or not isinstance(tree_id, str) or _REPOSITORY_ID.fullmatch(tree_id) is None:
                        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                else:
                    target = node.get("linktarget")
                    try:
                        target_size = len(target.encode("utf-8")) if isinstance(target, str) else 0
                    except UnicodeEncodeError:
                        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
                    if (
                        node.get("type") != "symlink" or not isinstance(target, str)
                        or not target or target_size > self._max_json_event_bytes
                        or (row.link_target is not None and row.link_target != target)
                    ):
                        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                    row = replace(row, link_target=target)
            rows[index] = row
            yield row
        write_inventory(self._cache_dir, self._repository, self._repository_info.repository_id, snapshot_id, snapshot.tree_id, rows)

    def tree_nodes(self, tree_id: str) -> dict[str, dict[str, Any]]:
        """Read and validate one content-addressed Restic directory tree object."""
        self._require_initialized()
        tree_id = _validate_snapshot_id(tree_id)
        if self._save_session is not None:
            output = self._save_session.one("tree " + tree_id, self._max_capture_bytes)
            if hashlib.sha256(output).hexdigest() != tree_id:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        else:
            _code, output = self._capture(["cat", "blob", tree_id])
        tree = _json_object(output, max_event_bytes=self._max_capture_bytes)
        nodes = tree.get("nodes")
        if not isinstance(nodes, list) or len(nodes) > self._max_entries:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        by_name: dict[str, dict[str, Any]] = {}
        for node in nodes:
            if not isinstance(node, dict):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            node_name = node.get("name")
            if (
                not isinstance(node_name, str) or not node_name
                or node_name in {".", ".."} or "/" in node_name
                or "\\" in node_name or "\x00" in node_name
                or node_name in by_name
            ):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            by_name[node_name] = node
        return by_name

    def read_snapshot_file(self, snapshot_id: str, tree_id: str, path: str, *, max_bytes: int) -> bytes:
        """Read a bounded file from the exact snapshot and corroborate its tree and type."""
        self._require_initialized()
        snapshot_id = _validate_snapshot_id(snapshot_id)
        tree_id = _validate_snapshot_id(tree_id)
        if _normalize_virtual_path(path, self._max_json_event_bytes) == "." or max_bytes < 0:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        if self._exact_reader:
            with self._process([
                "--no-lock", "room-read", self.repository_info.repository_id,
                snapshot_id, tree_id, path, str(max_bytes),
            ]) as reader:
                data = self._read_capture(reader, max_bytes=max_bytes)
                self._raise_exit(self._wait(reader))
                return data
        # Admit the exact file first. Restic's dump command can archive directories.
        with self._process(["--no-lock", "ls", "--json", snapshot_id, path]) as listing:
            events = self._read_lines(listing)
            first = next(events, b"")
            header = _json_object(first, max_event_bytes=self._max_json_event_bytes)
            expected = _parse_snapshot_record(header, snapshot_id)
            if expected.tree_id != tree_id:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            entries = parse_snapshot_entries(
                chain((first,), events), expected,
                max_event_bytes=self._max_json_event_bytes, max_entries=1,
            )
            entry = next(entries, None)
            if (
                entry is None or entry.path != path[1:] or entry.entry_type != "file"
                or entry.size is None or entry.size > max_bytes
                or next(entries, None) is not None
            ):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            code = self._wait(listing)
            if code:
                self._raise_exit(code)
        with self._process(["--no-lock", "dump", snapshot_id, path]) as dump:
            data = self._read_capture(dump, max_bytes=entry.size)
            code = self._wait(dump)
            if code:
                self._raise_exit(code)
            if len(data) != entry.size:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
            return data

    @staticmethod
    def _verified_reader(*, for_save: bool = False, for_append: bool = False) -> Path | None:
        prefix = Path(sys.prefix)
        directory = "Scripts" if os.name == "nt" else "bin"
        suffix = ".exe" if os.name == "nt" else ""
        executable = prefix / directory / f"josh-room-restic{suffix}"
        try:
            receipt = prefix / "josh-room-restic-reader.json"
            if for_save and not receipt.exists() and not receipt.is_symlink():
                return None
            if receipt.stat().st_size > 4096 or receipt.is_symlink() or executable.is_symlink():
                raise ValueError
            metadata = json.loads(receipt.read_bytes())
            digest = metadata["binary_sha256"]
            if metadata["schema"] != 1 or metadata["restic"] != RESTIC_VERSION or not _REPOSITORY_ID.fullmatch(digest):
                raise ValueError
            if for_save and "inspect_protocol" not in metadata:
                return None
            if for_save and (metadata["inspect_protocol"] != 1 or not _REPOSITORY_ID.fullmatch(metadata["inspect_sha256"])):
                raise ValueError
            if for_append and "append_protocol" not in metadata:
                return None
            if for_append and (metadata["append_protocol"] != 1 or not _REPOSITORY_ID.fullmatch(metadata["append_sha256"])):
                raise ValueError
            with executable.open("rb") as stream:
                if not 0 < os.fstat(stream.fileno()).st_size <= 64 * 1024 * 1024:
                    raise ValueError
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError
        except (OSError, KeyError, ValueError, TypeError):
            raise ResticStoreError(ResticStoreErrorCode.VERSION_MISMATCH) from None
        return executable

    def bind_exact_reader(self, expected: RepositoryInfo) -> RepositoryInfo:
        """Defer repository verification to one read using the authenticated binding."""
        self._ensure_open()
        if expected.repository_format != SUPPORTED_REPOSITORY_FORMAT:
            raise ResticStoreError(ResticStoreErrorCode.REPOSITORY_FORMAT)
        self._executable = str(self._verified_reader())
        self._read_only = True
        self._repository_info = expected
        self._exact_reader = True
        return expected

    def verify_file_blobs(self, blob_ids: Iterable[str]) -> tuple[int, str]:
        """Stream and cryptographically verify one file's Restic data blobs, returning (size, sha256)."""
        self._require_initialized()
        file_hash = hashlib.sha256()
        total_bytes = 0
        for raw_id in blob_ids:
            blob_id = _validate_snapshot_id(raw_id)
            if self._save_session is not None:
                chunk = self._save_session.one("data " + blob_id, 16 * 1024 * 1024)
                if hashlib.sha256(chunk).hexdigest() != blob_id:
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                file_hash.update(chunk)
                total_bytes += len(chunk)
                continue
            chunk_hash = hashlib.sha256()
            with self._process(["cat", "blob", blob_id]) as process:
                stdout = process.stdout
                if stdout is None:
                    self._terminate(process)
                    raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
                deadline = time.monotonic() + self._command_timeout
                descriptor = _nonblocking_descriptor(stdout)
                if descriptor is None:
                    try:
                        while True:
                            if time.monotonic() >= deadline:
                                self._terminate(process)
                                raise ResticStoreError(ResticStoreErrorCode.TIMED_OUT)
                            chunk = stdout.read(65536)
                            if not chunk:
                                break
                            deadline = time.monotonic() + self._command_timeout
                            chunk_hash.update(chunk)
                            file_hash.update(chunk)
                            total_bytes += len(chunk)
                    except OSError:
                        self._terminate(process)
                        raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
                else:
                    while True:
                        if time.monotonic() >= deadline:
                            self._terminate(process)
                            raise ResticStoreError(ResticStoreErrorCode.TIMED_OUT)
                        try:
                            chunk = os.read(descriptor, 65536)
                        except BlockingIOError:
                            time.sleep(0.01)
                            continue
                        except OSError:
                            self._terminate(process)
                            raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT) from None
                        if not chunk:
                            break
                        deadline = time.monotonic() + self._command_timeout
                        chunk_hash.update(chunk)
                        file_hash.update(chunk)
                        total_bytes += len(chunk)
                self._raise_exit(self._wait(process))
            if chunk_hash.hexdigest() != blob_id:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_OUTPUT)
        return total_bytes, file_hash.hexdigest()

    def restore(
        self,
        snapshot_id: str,
        destination: Path,
        *,
        on_progress: Callable[[RestoreProgress], None] | None = None,
    ) -> RestoreProgress:
        self._require_initialized()
        snapshot_id = _validate_snapshot_id(snapshot_id)
        if on_progress is not None and not callable(on_progress):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        target = Path(destination)
        if target.exists() or target.is_symlink():
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        parent = target.parent.resolve(strict=True)
        if not parent.is_dir():
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        # Stream JSON status so large restores report progress and only an
        # idle restic process, not a long transfer, can hit the timeout.
        with self._process(["restore", "--json", snapshot_id, "--target", str(target)]) as process:
            try:
                summary = parse_restore_events(
                    self._read_lines(process),
                    on_progress=on_progress,
                    max_event_bytes=self._max_json_event_bytes,
                )
            except ResticStoreError:
                code = process.poll()
                if code is not None and code != 0:
                    self._raise_exit(code)
                self._terminate(process)
                raise
            self._raise_exit(self._wait(process))
            return summary

    def check(
        self,
        read_data: bool = False,
        *,
        read_data_subset: str | None = None,
    ) -> CheckResult:
        self._require_initialized()
        if type(read_data) is not bool:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        if read_data_subset is not None:
            if read_data or not isinstance(read_data_subset, str):
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            fraction = _SUBSET_FRACTION.fullmatch(read_data_subset)
            if fraction is None:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
            numerator, denominator = (int(part) for part in fraction.groups())
            if numerator > denominator:
                raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        args = ["check"]
        if read_data:
            args.append("--read-data")
        elif read_data_subset is not None:
            args.extend(["--read-data-subset", read_data_subset])
        self._capture(args)
        return CheckResult(read_data, read_data_subset)

    def plan_forget(self, snapshot_ids: Iterable[str]) -> ForgetPlan:
        """Run restic's native dry-run for an explicit set of full snapshot IDs."""
        self._require_initialized()
        selected = _explicit_snapshot_ids(snapshot_ids)
        inventory = {snapshot.snapshot_id: snapshot for snapshot in self.snapshots()}
        if any(snapshot_id not in inventory for snapshot_id in selected):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        self._capture(["forget", "--dry-run", *selected])
        return ForgetPlan(
            repository_id=self.repository_info.repository_id,
            snapshot_ids=selected,
            tree_ids=tuple(inventory[snapshot_id].tree_id for snapshot_id in selected),
        )

    def forget(
        self,
        snapshot_ids: Iterable[str],
        *,
        plan: ForgetPlan,
        confirmed: bool = False,
    ) -> MaintenanceResult:
        """Forget only the explicit snapshots in a matching dry-run plan."""
        self._require_initialized()
        selected = _explicit_snapshot_ids(snapshot_ids)
        if type(confirmed) is not bool or not confirmed:
            raise ResticStoreError(ResticStoreErrorCode.CONFIRMATION_REQUIRED)
        if (
            not isinstance(plan, ForgetPlan)
            or plan.repository_id != self.repository_info.repository_id
            or plan.snapshot_ids != selected
            or len(plan.tree_ids) != len(selected)
        ):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        inventory = {snapshot.snapshot_id: snapshot for snapshot in self.snapshots()}
        if any(
            snapshot_id not in inventory
            or inventory[snapshot_id].tree_id != tree_id
            for snapshot_id, tree_id in zip(selected, plan.tree_ids, strict=True)
        ):
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        self._capture(["forget", *selected])
        for snapshot_id in selected:
            self._snapshot_info.pop(snapshot_id, None)
        return MaintenanceResult("forget", False, selected)

    def prune(self, dry_run: bool = True, *, confirmed: bool = False) -> MaintenanceResult:
        """Run an explicit prune plan; destructive prune requires confirmation."""
        self._require_initialized()
        if type(dry_run) is not bool or type(confirmed) is not bool:
            raise ResticStoreError(ResticStoreErrorCode.INVALID_CONFIGURATION)
        if not dry_run and not confirmed:
            raise ResticStoreError(ResticStoreErrorCode.CONFIRMATION_REQUIRED)
        args = ["prune"]
        if dry_run:
            args.append("--dry-run")
        self._capture(args)
        return MaintenanceResult("prune", dry_run)

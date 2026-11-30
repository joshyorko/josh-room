"""Private, scope-bound verified evidence for Catalog/composition Save and Hydrate.

Stored strictly outside workspaces under application-owned private storage
(0700 dir / 0600 file). Never substitutes for live remote authority, active pin,
or repository verification: a receipt only lets a subsequent Save prove that a
live, freshly scanned workspace matches an exact authenticated recovery point
without staging or restoring unchanged payloads. Any mismatch, tamper, missing
field, or unsafe permission fails closed (returns None) and falls back to full
verification.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

from .composition_safety import _digest, _identifier, plan_digest
from .private_paths import (
    PrivatePathError,
    protect_private_directory,
    protect_private_file,
    verify_private_path,
)

_LIMIT = 128 * 1024
_NAMESPACE = re.compile(r"[a-f0-9]{32}\Z")
_CONTENT_DIGEST_ALGORITHM = "sha256-framed-v2"


def _outside_workspace(path: Path, workspace: Path) -> None:
    resolved_workspace = Path(workspace).resolve(strict=True)
    resolved_path = Path(path).resolve()
    if resolved_path == resolved_workspace or resolved_path.is_relative_to(resolved_workspace):
        raise ValueError("composition receipt must be outside the workspace")


def _workspace_path_sha256(workspace: Path) -> str:
    return hashlib.sha256(str(Path(os.path.abspath(workspace))).encode("utf-8")).hexdigest()


def _validate_namespace(namespace: str) -> None:
    if not isinstance(namespace, str) or _NAMESPACE.fullmatch(namespace) is None:
        raise ValueError("invalid composition namespace")


def _validate_identity(identity: object) -> list[int]:
    if (
        not isinstance(identity, list)
        or len(identity) != 2
        or any(type(value) is not int or value < 0 for value in identity)
    ):
        raise ValueError("invalid composition source identity")
    return identity


def receipt_path(
    receipt_dir: Path,
    workspace: Path,
    *,
    binding: dict[str, Any],
    namespace: str,
    repository_id: str,
    kind: str,
    room_id: str,
) -> Path:
    _validate_namespace(namespace)
    _digest(repository_id)
    _identifier(room_id)
    if kind not in ("child", "parent"):
        raise ValueError("invalid composition receipt kind")
    key_body = {
        "binding": binding,
        "namespace": namespace,
        "repository_id": repository_id,
        "kind": kind,
        "room_id": room_id,
        "source_path_sha256": _workspace_path_sha256(workspace),
    }
    return Path(receipt_dir) / (plan_digest(key_body) + ".json")


def _read_private_json(path: Path) -> dict[str, Any]:
    verify_private_path(path.parent, directory=True)
    verify_private_path(path, directory=False)
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_size > _LIMIT
        or getattr(metadata, "st_file_attributes", 0) & 0x400
    ):
        raise ValueError("unsafe composition receipt")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise ValueError("composition receipt changed")
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("composition receipt exceeds size limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise TypeError("invalid composition receipt")
    return value


def _validate_receipt_shape(receipt: dict[str, Any], kind: str) -> None:
    required = {
        "format_version",
        "kind",
        "binding",
        "namespace",
        "repository_id",
        "room_id",
        "snapshot_id",
        "descriptor_sha256",
        "workspace_snapshot_id",
        "tree_id",
        "capture_mode",
        "capture_policy_sha256",
        "components_sha256",
        "source_path_sha256",
        "source_identity",
        "source_signature",
        "source_records_sha256",
        "content_sha256",
        "content_digest_algorithm",
    }
    if kind == "parent":
        required |= {"manifest_sha256", "root_files_only"}
    if set(receipt) != required or receipt.get("format_version") != 1 or receipt.get("kind") != kind:
        raise ValueError("invalid composition receipt fields")
    _validate_namespace(receipt["namespace"])
    for key in ("room_id", "snapshot_id"):
        _identifier(receipt[key])
    for key in (
        "repository_id",
        "descriptor_sha256",
        "workspace_snapshot_id",
        "tree_id",
        "capture_policy_sha256",
        "components_sha256",
        "source_path_sha256",
        "source_signature",
        "source_records_sha256",
    ):
        _digest(receipt[key])
    if receipt["capture_mode"] not in ("source-only", "full-repository"):
        raise ValueError("invalid composition receipt capture mode")
    if receipt["content_digest_algorithm"] != _CONTENT_DIGEST_ALGORITHM:
        raise ValueError("invalid composition receipt digest algorithm")
    if receipt["content_sha256"] is not None:
        _digest(receipt["content_sha256"])
    _validate_identity(receipt["source_identity"])
    if kind == "parent":
        _digest(receipt["manifest_sha256"])
        if type(receipt["root_files_only"]) is not bool:
            raise ValueError("invalid parent composition receipt mode")


def write_composition_receipt(
    receipt_dir: Path | None,
    workspace: Path,
    *,
    binding: dict[str, Any],
    namespace: str,
    repository_id: str,
    kind: str,
    room_id: str,
    snapshot_id: str,
    descriptor_sha256: str,
    workspace_snapshot_id: str,
    tree_id: str,
    capture_mode: str,
    capture_policy_sha256: str,
    components: dict[str, Any],
    source_identity: list[int],
    source_signature: str,
    source_records_sha256: str,
    content_sha256: str | None = None,
    manifest_sha256: str | None = None,
    root_files_only: bool | None = None,
) -> bool:
    """Persist verified private evidence after clean hydrate, save, or rebind."""
    if receipt_dir is None:
        return False
    temporary = None
    try:
        path = receipt_path(
            receipt_dir,
            workspace,
            binding=binding,
            namespace=namespace,
            repository_id=repository_id,
            kind=kind,
            room_id=room_id,
        )
        _outside_workspace(path.parent, workspace)
        receipt: dict[str, Any] = {
            "format_version": 1,
            "kind": kind,
            "binding": binding,
            "namespace": namespace,
            "repository_id": repository_id,
            "room_id": room_id,
            "snapshot_id": snapshot_id,
            "descriptor_sha256": descriptor_sha256,
            "workspace_snapshot_id": workspace_snapshot_id,
            "tree_id": tree_id,
            "capture_mode": capture_mode,
            "capture_policy_sha256": capture_policy_sha256,
            "components_sha256": plan_digest(components),
            "source_path_sha256": _workspace_path_sha256(workspace),
            "source_identity": _validate_identity(list(source_identity)),
            "source_signature": source_signature,
            "source_records_sha256": source_records_sha256,
            "content_sha256": content_sha256,
            "content_digest_algorithm": _CONTENT_DIGEST_ALGORITHM,
        }
        if kind == "parent":
            receipt["manifest_sha256"] = manifest_sha256
            receipt["root_files_only"] = bool(root_files_only)
        _validate_receipt_shape(receipt, kind)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        protect_private_directory(path.parent)
        fd, name = tempfile.mkstemp(prefix=".comp-receipt.", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        protect_private_file(temporary)
        os.replace(temporary, path)
        return True
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, PrivatePathError):
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _load_matching_baseline_receipt(
    receipt_dir: Path | None,
    workspace: Path,
    *,
    binding: dict[str, Any],
    namespace: str,
    repository_id: str,
    kind: str,
    room_id: str,
    snapshot_id: str,
    descriptor_sha256: str,
    workspace_snapshot_id: str,
    tree_id: str,
    capture_mode: str,
    capture_policy_sha256: str,
    components: dict[str, Any],
    manifest_sha256: str | None = None,
    root_files_only: bool | None = None,
) -> dict[str, Any] | None:
    if receipt_dir is None:
        return None
    try:
        path = receipt_path(
            receipt_dir,
            workspace,
            binding=binding,
            namespace=namespace,
            repository_id=repository_id,
            kind=kind,
            room_id=room_id,
        )
        _outside_workspace(path.parent, workspace)
        receipt = _read_private_json(path)
        _validate_receipt_shape(receipt, kind)
        if (
            receipt["binding"] != binding
            or receipt["namespace"] != namespace
            or receipt["repository_id"] != repository_id
            or receipt["room_id"] != room_id
            or receipt["snapshot_id"] != snapshot_id
            or receipt["descriptor_sha256"] != descriptor_sha256
            or receipt["workspace_snapshot_id"] != workspace_snapshot_id
            or receipt["tree_id"] != tree_id
            or receipt["capture_mode"] != capture_mode
            or receipt["capture_policy_sha256"] != capture_policy_sha256
            or receipt["components_sha256"] != plan_digest(components)
            or receipt["source_path_sha256"] != _workspace_path_sha256(workspace)
        ):
            return None
        if kind == "parent" and (
            receipt["manifest_sha256"] != manifest_sha256
            or receipt["root_files_only"] is not bool(root_files_only)
        ):
            return None
        return receipt
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, PrivatePathError):
        return None


def read_composition_receipt(
    receipt_dir: Path | None,
    workspace: Path,
    *,
    binding: dict[str, Any],
    namespace: str,
    repository_id: str,
    kind: str,
    room_id: str,
    snapshot_id: str,
    descriptor_sha256: str,
    workspace_snapshot_id: str,
    tree_id: str,
    capture_mode: str,
    capture_policy_sha256: str,
    components: dict[str, Any],
    source_identity: list[int],
    source_signature: str,
    source_records_sha256: str,
    manifest_sha256: str | None = None,
    root_files_only: bool | None = None,
) -> dict[str, Any] | None:
    """Return receipt only when live workspace metadata matches authenticated baseline."""
    receipt = _load_matching_baseline_receipt(
        receipt_dir,
        workspace,
        binding=binding,
        namespace=namespace,
        repository_id=repository_id,
        kind=kind,
        room_id=room_id,
        snapshot_id=snapshot_id,
        descriptor_sha256=descriptor_sha256,
        workspace_snapshot_id=workspace_snapshot_id,
        tree_id=tree_id,
        capture_mode=capture_mode,
        capture_policy_sha256=capture_policy_sha256,
        components=components,
        manifest_sha256=manifest_sha256,
        root_files_only=root_files_only,
    )
    if receipt is None:
        return None
    if (
        receipt["source_identity"] != list(source_identity)
        or receipt["source_signature"] != source_signature
        or receipt["source_records_sha256"] != source_records_sha256
    ):
        return None
    return receipt


def read_baseline_content_sha256(
    receipt_dir: Path | None,
    workspace: Path,
    *,
    binding: dict[str, Any],
    namespace: str,
    repository_id: str,
    kind: str,
    room_id: str,
    snapshot_id: str,
    descriptor_sha256: str,
    workspace_snapshot_id: str,
    tree_id: str,
    capture_mode: str,
    capture_policy_sha256: str,
    components: dict[str, Any],
    manifest_sha256: str | None = None,
    root_files_only: bool | None = None,
) -> str | None:
    """Return previously verified baseline content_sha256 for this exact immutable point."""
    receipt = _load_matching_baseline_receipt(
        receipt_dir,
        workspace,
        binding=binding,
        namespace=namespace,
        repository_id=repository_id,
        kind=kind,
        room_id=room_id,
        snapshot_id=snapshot_id,
        descriptor_sha256=descriptor_sha256,
        workspace_snapshot_id=workspace_snapshot_id,
        tree_id=tree_id,
        capture_mode=capture_mode,
        capture_policy_sha256=capture_policy_sha256,
        components=components,
        manifest_sha256=manifest_sha256,
        root_files_only=root_files_only,
    )
    if receipt is None:
        return None
    return receipt["content_sha256"]

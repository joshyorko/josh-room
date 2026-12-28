"""Explicit composition capture and whole-child entry; never unload or migrate."""

from __future__ import annotations

import copy
import errno
import fnmatch
import hashlib
import inspect
import os
import secrets
import shutil
import stat
import sys
import tempfile
import unicodedata
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from .catalog import Catalog, corroborate_logical_snapshot
from .composition import (
    MANIFEST,
    MAX_CHILDREN,
    parse_manifest,
    portable_path,
    require_uncomposed_workspace,
    validate_child_git,
    validate_paths,
    validate_payload_path,
)
from .composition_authority import (
    CompositionAuthority,
    dimension_binding,
    namespace_prefix,
)
from .composition_git_integrity import verify_staged_git
from .composition_safety import CompositionSafetyState, _identifier, plan_digest
from .composition_transaction import (
    _require_extension,
    canonical,
    manifest_for,
    prepare_parent,
    record_child,
    record_parent,
    reserve,
)
from .logical_jat import LogicalJat
from .progress import report_progress
from .room_store_operations import (
    RoomStoreOperations,
    _scan_workspace,
    _validate_snapshot_entries,
    scan_workspace_for_status,
)
from .workspace_onboarding import _directory
from .workspace_policy import (
    WorkspaceIgnoreRuleLimitError,
    _read_ignore,
    load_capture_policy,
    policy_for_ignore,
)
from .workspace_state import context_status, write_stat_workspace_marker


def _outcome(path, assignments):
    matches = [
        (0 if row["path"] == "." else len(Path(row["path"]).parts),
         len(row["path"]), row["outcome"])
        for row in assignments
        if row["path"] == "."
        or path == row["path"]
        or path.startswith(row["path"] + "/")
    ]
    if not matches:
        raise ValueError("every captured path needs an explicit subtree assignment")
    return max(matches)[-1]


def _mount_id(fd):
    if not sys.platform.startswith("linux"):
        raise ValueError("mount-aware catalog admission is unavailable")
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("mount identity unavailable")


def _catalog_directory_names(root_fd):
    aliases = {}
    directories = set()
    for name in os.listdir(root_fd):
        key = unicodedata.normalize("NFC", name).casefold()
        if key in aliases and aliases[key] != name:
            raise ValueError("workspace has immediate sibling aliases")
        aliases[key] = name
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            directories.add(name)
    return aliases, directories


def _catalog_root_scan(policy, root_fd, children):
    """Inspect only immediate root entries; selected children are scanned separately."""
    from .room_store_operations import (
        RoomStoreOperationsError,
        WorkspaceScan,
        _relative_parts,
    )

    effective = replace(policy, capture_mode="source-only")
    root_device = os.fstat(root_fd).st_dev
    aliases, _directories = _catalog_directory_names(root_fd)
    names = sorted(aliases.values())
    if ({"HEAD", "config", "objects"} <= set(names)
            and any(effective.is_excluded(name) for name in ("HEAD", "config", "objects"))):
        raise ValueError("Bare Git metadata is excluded; include the complete repository before saving")
    records = []
    paths = set()
    logical_bytes = 0
    for name in names:
        if effective.is_excluded(name):
            continue
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        try:
            _relative_parts(name)
            name.encode("utf-8")
        except (RoomStoreOperationsError, UnicodeEncodeError):
            if stat.S_ISDIR(info.st_mode) and name not in children:
                continue
            raise ValueError("workspace path cannot be restored safely") from None
        if name == ".josh-roomignore":
            continue
        if info.st_dev != root_device:
            raise ValueError("workspace crosses a filesystem boundary")
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            records.append(f"{name}\0dir\0{mode}".encode())
        elif stat.S_ISREG(info.st_mode):
            change_time = info.st_ctime_ns
            records.append(
                f"{name}\0file\0{info.st_size}\0{info.st_mtime_ns}\0{change_time}\0{mode}".encode()
            )
            logical_bytes += info.st_size
        elif stat.S_ISLNK(info.st_mode):
            raise ValueError("linked capture sources are unsupported in catalog mode")
        else:
            raise ValueError("workspace contains a special file")
        paths.add(name)
    signature = hashlib.sha256(b"\n".join(records)).hexdigest()
    return WorkspaceScan(
        signature, "josh-room-stat-v1", policy.sha256, frozenset(paths), logical_bytes
    )


@contextmanager
def _catalog_admission(root_fd, children, expected_mount=None):
    root_mount = _mount_id(root_fd)
    if expected_mount is not None and root_mount != expected_mount:
        raise ValueError("approved source mount changed")
    aliases, _directories = _catalog_directory_names(root_fd)
    descriptors = {}
    try:
        for child in children:
            parts = child.split("/")
            if len(parts) != 1 or parts[0] not in aliases.values():
                raise ValueError("selected Catalog child is not an immediate sibling")
            portable_path(child)
            info = os.stat(child, dir_fd=root_fd, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("selected Catalog child must be a direct directory")
            fd = os.open(child, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
            descriptors[child] = fd
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("selected Catalog child changed during admission")
            if _mount_id(fd) != root_mount:
                raise ValueError("selected Catalog child crosses a mount boundary")
        yield root_mount, descriptors
    finally:
        try:
            if _mount_id(root_fd) != root_mount:
                raise ValueError("approved source mount changed during Catalog admission")
            for child, fd in descriptors.items():
                current = os.stat(child, dir_fd=root_fd, follow_symlinks=False)
                opened = os.fstat(fd)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    raise ValueError("selected Catalog child changed during admission")
                if _mount_id(fd) != root_mount:
                    raise ValueError("selected Catalog child crosses a mount boundary")
        finally:
            for fd in descriptors.values():
                os.close(fd)


def _parent_scan(source, policy, children, *, preserve=False):
    return _scan_workspace(source, policy if preserve else replace(policy, capture_mode="source-only"),
                           opaque_directories=frozenset(children))


def _preservation_scan(workspace, policy, rows, children):
    opaque = set(children) | {row["path"] for row in rows if row["outcome"] == "local-only"}
    try:
        scan = _parent_scan(workspace, policy, opaque, preserve=True)
        inventory = {path for path in scan.paths if _outcome(path, rows) == "parent"}
        validate_child_git(workspace, inventory, policy.capture_mode)
    except (ValueError, RuntimeError) as error:
        raise CompositionAdmissionError(
            "composition-preservation-git",
            "Catalog preservation needs attention. Check for unreadable files, unsafe paths, or unsupported Git history.",
        ) from error
    return scan, sum(path == ".git" or path.endswith("/.git") for path in inventory)


def _has_git(directory):
    return os.path.lexists(directory / ".git") or (
        (directory / "HEAD").is_file() and (directory / "objects").is_dir()
        and (directory / "config").is_file()
    )


def _child_inventory(source, child, root_policy, selection):
    original = source / child
    raw = _read_ignore(original)
    local = policy_for_ignore(raw)
    mode = selection or local.capture_mode
    if "source-only" in (local.capture_mode, root_policy.capture_mode):
        if selection == "full-repository" or (
            root_policy.capture_mode == "source-only" and selection is None
            and local.capture_mode == "full-repository"
            and any(line.strip().startswith(b"# josh-room capture-mode:") for line in (raw or b"").splitlines())
        ):
            raise ValueError("full repository selection conflicts with source-only policy")
        mode = "source-only"
    lines = [line for line in (raw or b"").decode("utf-8").splitlines()
             if not line.strip().startswith("# josh-room capture-mode:")]
    lines.append(f"# josh-room capture-mode: {mode}")

    def generated_policy(*, compact):
        rules = [".josh-room-split.json", *_inherited_exclusions(root_policy, child, compact=compact)]
        escaped = ["\\" + rule if rule.startswith("#") else rule for rule in rules]
        return ("\n".join([*lines, *escaped]) + "\n").encode("utf-8")

    generated = generated_policy(compact=False)
    try:
        effective = policy_for_ignore(generated)
    except WorkspaceIgnoreRuleLimitError:
        # Keep the exact policy bytes of plans that already fit. On overflow,
        # omit only residual states already covered by a retained ** transition.
        generated = generated_policy(compact=True)
        try:
            effective = policy_for_ignore(generated)
        except WorkspaceIgnoreRuleLimitError:
            raise CompositionAdmissionError(
                "composition-child-ignore-rule-limit",
                "The parent and child capture policies combine to more than 128 rules. "
                "Consolidate the .josh-roomignore rules or choose a different folder.",
            ) from None
    if effective.is_excluded(".josh-roomignore"):
        raise ValueError("the generated child policy must include .josh-roomignore")
    scan = _scan_workspace(original, effective, catalog_child=True)
    for path in scan.paths:
        if path != ".josh-roomignore":
            try:
                validate_payload_path(path, allow_nested_policy=True)
            except ValueError as error:
                if str(error) != "reserved composition payload path":
                    raise
                raise CompositionAdmissionError(
                    "composition-child-room-metadata",
                    "A selected folder contains reserved Room metadata. Leave that folder local to continue.",
                    child=child,
                ) from None
    try:
        validate_child_git(original, scan.paths, mode)
    except ValueError as error:
        if str(error) in {
            "bare Catalog children are unsupported; save the repository as one ordinary Room",
            "Catalog child submodules are unsupported; save the repository as one ordinary Room",
            "Catalog child submodules and gitfiles are unsupported; save the repository as one ordinary Room",
            "Catalog child submodules and linked worktrees are unsupported",
            "Git lock present; finish the Git operation before saving",
        }:
            raise CompositionAdmissionError("composition-child-git-unsupported", str(error)) from None
        if str(error) in {
            "Catalog capture requires complete Git history; partial and shallow clones are unsupported",
            "Catalog capture requires complete Git history; partial clones are unsupported",
            "Catalog capture cannot verify this Git repository extension",
        }:
            raise CompositionAdmissionError("composition-child-git-files-only", str(error), child=child) from None
        raise
    evidence = {
        "signature": scan.signature,
        "policy_sha256": local.sha256,
        "effective_policy_sha256": effective.sha256,
        "approved_paths_sha256": plan_digest(sorted(scan.paths | {".josh-roomignore"})),
        "capture_mode": mode,
        "records_sha256": plan_digest(_records(original, scan.paths)),
    }
    return scan, evidence, generated


def capture_plan(workspace, dimension, namespace, parent_room, assignments, *, root_files_only=False, parent_name=None,
                 preserve_content=False):
    if not sys.platform.startswith("linux"):
        raise ValueError("catalog capture is not yet qualified on this platform")
    namespace_prefix(namespace)
    _identifier(parent_room)
    if parent_name is not None:
        if (not isinstance(parent_name, str) or not 1 <= len(parent_name.strip()) <= 100
                or any(unicodedata.category(c) in {"Cc", "Zl", "Zp"} for c in parent_name)):
            raise CompositionAdmissionError("composition-parent-name-invalid", "Enter a Catalog name on one line, up to 100 characters.")
        parent_name = parent_name.strip()
    workspace = Path(os.path.abspath(workspace))
    descriptor = _directory(workspace)
    source_identity = [os.fstat(descriptor).st_dev, os.fstat(descriptor).st_ino]
    try:
        source_mount_id = _mount_id(descriptor) if root_files_only or preserve_content else None
    finally:
        os.close(descriptor)
    if preserve_content and root_files_only:
        raise ValueError("select one Catalog capture mode")
    require_uncomposed_workspace(workspace)
    if (workspace / ".josh-room.json").exists():
        raise ValueError(
            "existing Room conversion is unsupported; use an unbound source"
        )
    assignment_limit = 32 if root_files_only else 64
    if not isinstance(assignments, list) or not assignments or len(assignments) > assignment_limit:
        raise ValueError("invalid capture assignments")
    rows = []
    component_options = {}
    for row in assignments:
        if (
            not isinstance(row, dict)
            or not {"path", "outcome"} <= set(row) <= {"path", "outcome", "capture_mode", "component_options"}
            or ("component_options" in row and (row["outcome"] != "child" or not isinstance(row["component_options"], dict)))
            or ("capture_mode" in row and (row["outcome"] != "child"
                or row["capture_mode"] not in ("full-repository", "source-only")))
            or row["outcome"] not in ("child", "parent", "local-only")
        ):
            raise ValueError("invalid capture assignment")
        path = row["path"]
        if path != ".":
            portable_path(path)
            fd = (
                _directory(workspace / path)
                if (workspace / path).is_dir()
                else _directory((workspace / path).parent)
            )
            os.close(fd)
            if not (workspace / path).exists() or (workspace / path).is_symlink():
                raise ValueError("capture assignment unavailable")
        elif row["outcome"] == "child":
            raise ValueError("the source root cannot be its own child")
        if "component_options" in row:
            component_options[path] = row["component_options"]
        rows.append({key: value for key, value in row.items() if key != "component_options"})
    if len({row["path"] for row in rows}) != len(rows):
        raise ValueError("duplicate capture assignment")
    validate_paths(row["path"] for row in rows if row["path"] != ".")
    children = [row["path"] for row in rows if row["outcome"] == "child"]
    if preserve_content and ({"path": ".", "outcome": "parent"} not in rows
                             or any(row["path"] != "." and row["outcome"] == "parent" for row in rows)):
        raise ValueError("preservation requires the source root assigned to the parent")
    if not (0 if preserve_content else 1) <= len(children) <= 32:
        raise ValueError(
            "v1 publication requires one to 32 children; discovery is not limited"
        )
    validate_paths(children)
    if root_files_only and (
        len(children) != len(rows)
        or any("/" in row["path"] or row["outcome"] != "child" for row in rows)
    ):
        raise ValueError("root-files-only mode accepts selected immediate child directories only")
    for child in children:
        require_uncomposed_workspace(workspace / child)
        try:
            (workspace / child / ".josh-room.json").lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("existing child Room conversion is unsupported")
        if any(row["path"].startswith(child + "/") for row in rows):
            raise ValueError("whole-child capture cannot contain assignment overrides")
        if not (workspace / child).is_dir():
            raise ValueError("child assignment must select a directory")
    policy = load_capture_policy(workspace)
    # A parent is deliberately source-only. A cohesive Git source needs an
    # explicit source-only policy before its history can be left behind.
    if policy.capture_mode != "source-only" and ((not preserve_content and _has_git(workspace)) or any(
        (directory / ".git").is_file() or (directory / ".git/HEAD").is_file()
        for directory in workspace.parents
    )):
        raise CompositionAdmissionError(
            "composition-root-git-history",
            "The Catalog source is part of a Git repository. Save it as one Room to preserve Git history, "
            "or choose a source folder outside the repository for a Catalog.",
        )
    if preserve_content and policy.capture_mode == "full-repository":
        for row in rows:
            if row["path"] == ".":
                continue
            candidate = workspace / row["path"]
            if any(_has_git(ancestor) for ancestor in candidate.parents
                   if ancestor == workspace or workspace in ancestor.parents):
                raise CompositionAdmissionError(
                    "composition-preservation-boundary",
                    "A split or exclusion falls inside a Git repository. Keep the whole repository together.",
                )
    opaque_directories = frozenset(children)
    parent_git_count = 0
    if root_files_only:
        root_fd = _directory(workspace)
        try:
            if ([os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino] != source_identity
                    or _mount_id(root_fd) != source_mount_id):
                raise ValueError("approved source identity changed")
            _aliases, directories = _catalog_directory_names(root_fd)
            opaque_directories = frozenset(directories)
            scan = _catalog_root_scan(policy, root_fd, children)
        finally:
            os.close(root_fd)
    elif preserve_content:
        scan, parent_git_count = _preservation_scan(workspace, policy, rows, children)
    else:
        scan = _parent_scan(workspace, policy, children)
    for path in scan.paths:
        if path == ".josh-roomignore":
            continue
        try:
            validate_payload_path(path, allow_nested_policy=preserve_content)
        except ValueError as error:
            if preserve_content:
                raise CompositionAdmissionError(
                    "composition-preservation-boundary",
                    "The source contains reserved Room metadata. Choose an unbound source or explicitly leave that folder local.",
                ) from error
            raise
        location = workspace / path
        if location.is_symlink():
            if preserve_content:
                raise CompositionAdmissionError(
                    "composition-preservation-boundary",
                    "Catalog preservation found a symbolic link. Leave its containing folder local or choose a source without links.",
                )
            raise ValueError("linked capture sources are unsupported in catalog mode")
        if root_files_only:
            if "/" not in path and location.is_dir() and path in children:
                outcome = "child"
            elif "/" not in path and location.is_file():
                continue
            else:
                continue
        else:
            outcome = _outcome(path, rows)
        if (not preserve_content and policy.capture_mode != "source-only" and path not in children
                and location.is_dir() and _has_git(location)
                and (outcome == "parent" or any(
                    row["outcome"] != "local-only" and row["path"].startswith(path + "/")
                    for row in rows))):
            raise ValueError("save the cohesive Git repository as one Room or assign its entire directory to a child")
    if any(child not in scan.paths or policy.is_excluded(child) for child in children):
        raise ValueError("selected child is excluded or unavailable")
    rows.sort(key=lambda row: row["path"])
    if not dimension.encryption_domain_id:
        raise ValueError("select an initialized encryption domain before planning")
    child_evidence = {}
    staging_bytes = 2 * scan.logical_bytes
    if root_files_only:
        root_fd = _directory(workspace)
        try:
            if ([os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino] != source_identity
                    or _mount_id(root_fd) != source_mount_id):
                raise ValueError("approved source identity changed")
            with _catalog_admission(root_fd, children, source_mount_id):
                for row in rows:
                    child_scan, evidence, _ = _child_inventory(workspace, row["path"], policy, row.get("capture_mode"))
                    staging_bytes += child_scan.logical_bytes
                    child = row["path"]
                    if child in component_options:
                        from .composition_components import component_plan

                        evidence["component_plan"] = component_plan(
                            workspace / child, dimension, "child-" + _slot(namespace, child),
                            evidence["effective_policy_sha256"], component_options[child], admitted_paths=child_scan.paths,
                        )
                    child_evidence[child] = evidence
        finally:
            os.close(root_fd)
    else:
        for row in rows:
            if row["outcome"] == "child":
                child_scan, evidence, _ = _child_inventory(workspace, row["path"], policy, row.get("capture_mode"))
                staging_bytes += child_scan.logical_bytes
                child = row["path"]
                if child in component_options:
                    from .composition_components import component_plan

                    evidence["component_plan"] = component_plan(
                        workspace / child, dimension, "child-" + _slot(namespace, child),
                        evidence["effective_policy_sha256"], component_options[child], admitted_paths=child_scan.paths,
                    )
                child_evidence[child] = evidence
    if root_files_only:
        root_fd = _directory(workspace)
        try:
            if ([os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino] != source_identity
                    or _mount_id(root_fd) != source_mount_id):
                raise ValueError("approved source identity changed")
            if _catalog_root_scan(policy, root_fd, children).signature != scan.signature:
                raise ValueError("Catalog root inventory changed during planning")
            source_records = _records(workspace, scan.paths, root_fd)
        finally:
            os.close(root_fd)
    elif preserve_content:
        with _admitted_source(workspace, {"source_identity": source_identity, "source_mount_id": source_mount_id}) as fd:
            source_records = _records(workspace, scan.paths, fd, mount_id=source_mount_id)
    else:
        source_records = _records(workspace, scan.paths)
    require_uncomposed_workspace(workspace)
    if load_capture_policy(workspace).sha256 != policy.sha256:
        raise ValueError("capture policy changed during planning")
    for child in children:
        require_uncomposed_workspace(workspace / child)
    request = {
        "plan_version": 5 if preserve_content else 4 if component_options else 3,
        "namespace": namespace,
        "source_identity": source_identity,
        **({"source_mount_id": source_mount_id} if source_mount_id is not None else {}),
        "source_records_sha256": plan_digest(source_records),
        "dimension_id": dimension.dimension_id,
        "destination_binding": dimension_binding(
            dimension, dimension.encryption_domain_id
        ),
        "child_evidence": child_evidence,
        "source_path_sha256": hashlib.sha256(str(workspace).encode()).hexdigest(),
        "source_signature": scan.signature,
        "capture_policy_sha256": policy.sha256,
        "parent_room_id": parent_room,
        **({"parent_name": parent_name} if parent_name is not None else {}),
        "capture_mode": policy.capture_mode if preserve_content else "source-only",
        **({"preserve_content": True, "parent_git_count": parent_git_count} if preserve_content else {}),
        "assignments": rows,
        **({"root_files_only": True} if root_files_only else {}),
    }
    return {
        "ok": True,
        "status": "approval-required",
        "can_apply": False,
        "request": request,
        "approval_sha256": plan_digest(request),
        "child_count": len(children),
        "staging_bytes": staging_bytes,
        "local_only_acknowledgement_required": (
            bool(set(opaque_directories) - set(children))
            if root_files_only else
            any(row["outcome"] == "local-only" for row in rows)
        ),
    }


def _slot(namespace, label):
    return uuid.uuid5(uuid.UUID(hex=namespace), label).hex


def _record_stat(info):
    return [
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    ]


def _require_capture_mount(fd, mount_id):
    if mount_id is not None and _mount_id(fd) != mount_id:
        raise CompositionAdmissionError(
            "composition-preservation-boundary", "Catalog preservation cannot cross a mounted filesystem.",
        )


def _records(source, paths, root_fd=None, *, mount_id=None):
    fd = _directory(source) if root_fd is None else os.dup(root_fd)
    try:
        result = {".": _record_stat(os.fstat(fd))}
        for path in paths:
            current = os.dup(fd)
            try:
                parts = Path(path).parts
                for part in parts[:-1]:
                    child = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=current,
                    )
                    os.close(current)
                    current = child
                if mount_id is None:
                    result[path] = _record_stat(os.stat(parts[-1], dir_fd=current, follow_symlinks=False))
                else:
                    entry = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=current)
                    try:
                        _require_capture_mount(entry, mount_id)
                        result[path] = _record_stat(os.fstat(entry))
                    finally:
                        os.close(entry)
            finally:
                os.close(current)
        return result
    finally:
        os.close(fd)


@contextmanager
def _admitted_source(source, request):
    fd = _directory(source)
    try:
        if [os.fstat(fd).st_dev, os.fstat(fd).st_ino] != request["source_identity"]:
            raise ValueError("approved source identity changed")
        if "source_mount_id" in request and _mount_id(fd) != request["source_mount_id"]:
            raise ValueError("approved source mount changed")
        yield fd
    finally:
        os.close(fd)


class CompositionAdmissionError(ValueError):
    def __init__(self, code, message, *, child=None):
        super().__init__(message)
        self.result = {"error_code": code}
        if child is not None:
            self.result["child_path_sha256"] = hashlib.sha256(child.encode("utf-8")).hexdigest()


def resolve_capture_destination(dimension, selected_material, *, expected_domain=None):
    """Authenticate only the selected bucket. No namespace or Restic access."""
    from .encryption_domain import validate_encryption_domain_id
    from .room_store_bridge import RoomStoreBridgeError, _resolve_material, _scope

    if expected_domain is not None:
        try:
            validate_encryption_domain_id(expected_domain)
        except (TypeError, ValueError):
            raise CompositionAdmissionError(
                "encryption-domain-invalid", "--expected-domain requires a canonical UUID4"
            ) from None
    try:
        material, session = _resolve_material(dimension, selected_material, None, allow_initialize=False)
        domain = validate_encryption_domain_id(_scope(dimension, material))
    except RoomStoreBridgeError as error:
        if error.code == "domain-mismatch":
            raise CompositionAdmissionError("encryption-domain-mismatch",
                "The configured Dimension domain differs from its enrolled keyset") from None
        raise CompositionAdmissionError(error.result.get("error_code", error.code), str(error)) from None
    if expected_domain is not None and expected_domain != domain:
        raise CompositionAdmissionError("encryption-domain-mismatch",
            "The asserted domain differs from the selected Dimension's enrolled domain")
    if not set(material.keyset.recovery_recipients) - {material.recipient}:
        raise CompositionAdmissionError("encryption-recovery-recipient-required",
            "Catalog capture requires a distinct enrolled recovery recipient")
    return replace(dimension, encryption_domain_id=domain), material, session


def _staging_free(path):
    free = shutil.disk_usage(path).free
    fd = _directory(path)
    try:
        mount_id = _mount_id(fd)
    finally:
        os.close(fd)
    mount_type = next((line.split(" - ", 1)[1].split()[0]
                       for line in Path("/proc/self/mountinfo").read_text().splitlines()
                       if line.split()[0] == str(mount_id)), None)
    if mount_type not in ("tmpfs", "ramfs"):
        return free
    available = next(int(line.split()[1]) * 1024 for line in Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    group = next((line.split(":", 2)[2] for line in Path("/proc/self/cgroup").read_text().splitlines()
                  if line.startswith("0::")), "/")
    root = Path("/sys/fs/cgroup")
    scope = root / group.lstrip("/")
    if not scope.is_dir():
        scope = root
    for directory in (scope, *scope.parents):
        if directory != root and root not in directory.parents:
            break
        limit = directory / "memory.max"
        if limit.is_file() and (value := limit.read_text().strip()) != "max":
            available = min(available, int(value) - int((directory / "memory.current").read_text()))
    return min(free, max(0, available * 3 // 4))


def _staging_space_error(required, available):
    gib = 1024 ** 3
    return CompositionAdmissionError("composition-staging-space",
        f"Catalog Save needs {required / gib:.2f} GiB of private staging space. "
        f"The largest safe staging location has {available / gib:.2f} GiB free.")


def _composition_cache_directory(
    dimension,
    encryption_domain_id,
    namespace,
    repository,
    *,
    cache_root=None,
    capture_workspace=None,
    private_dir=None,
):
    from .encryption_domain import physical_bucket_identity
    from .room_store_bridge import _private_cache

    if cache_root is None:
        if os.name == "nt":
            base = (
                Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
                / "josh-room"
                / "cache"
            )
        else:
            base = (
                Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
                / "josh-room"
            )
    else:
        base = Path(cache_root)
    scope = {
        "provider": dimension.provider,
        "connection_id": dimension.connection_id or dimension.dimension_id,
        "dimension_id": dimension.dimension_id,
        "encryption_domain_id": encryption_domain_id,
        "physical_bucket": physical_bucket_identity(
            dimension.provider, dimension.endpoint, dimension.bucket
        ),
        "namespace": namespace,
        "repository": repository,
    }
    directory = base / "composition-store" / plan_digest(scope)
    # Check workspace and private-runtime containment BEFORE creating any directories on disk.
    resolved_candidate = directory.resolve(strict=False)
    resolved_private = Path(private_dir).resolve(strict=False) if private_dir is not None else None
    resolved_workspace = Path(capture_workspace).resolve(strict=False) if capture_workspace is not None else None
    if resolved_private is not None and (
        resolved_candidate == resolved_private
        or resolved_candidate.is_relative_to(resolved_private)
        or resolved_private.is_relative_to(resolved_candidate)
    ):
        raise ValueError("composition cache and private runtime directory must be separate")
    if resolved_workspace is not None and (
        resolved_candidate == resolved_workspace
        or resolved_candidate.is_relative_to(resolved_workspace)
        or resolved_workspace.is_relative_to(resolved_candidate)
    ):
        raise ValueError("composition cache must be outside the capture workspace")
    if sys.platform.startswith("linux") and (resolved_workspace is not None or resolved_private is not None):
        # Create missing cache directories step-by-step via dir_fd + O_NOFOLLOW and apply
        # permissions directly through the held fd so a concurrent ancestor symlink redirect
        # cannot create or chmod any directory inside the workspace.
        ws_dev_ino = None
        if resolved_workspace is not None and resolved_workspace.exists():
            ws_st = resolved_workspace.lstat()
            ws_dev_ino = (ws_st.st_dev, ws_st.st_ino)
        priv_dev_ino = None
        if resolved_private is not None and resolved_private.exists():
            priv_st = resolved_private.lstat()
            priv_dev_ino = (priv_st.st_dev, priv_st.st_ino)
        probe = directory
        missing_parts: list[str] = []
        while not (probe.exists() or probe.is_symlink()) and probe != probe.parent:
            missing_parts.append(probe.name)
            probe = probe.parent
        missing_parts.reverse()
        open_flags = os.O_RDONLY | os.O_DIRECTORY | (os.O_NOFOLLOW if not missing_parts else 0)
        try:
            cur_fd = os.open(probe, open_flags)
        except OSError as error:
            raise ValueError("composition cache directory is unsafe or a symlink") from error
        try:
            opened_path = Path(os.readlink(f"/proc/self/fd/{cur_fd}")).resolve(strict=False)
            cur_st = os.fstat(cur_fd)
            if resolved_workspace is not None and (
                opened_path == resolved_workspace
                or opened_path.is_relative_to(resolved_workspace)
                or (ws_dev_ino is not None and (cur_st.st_dev, cur_st.st_ino) == ws_dev_ino)
            ):
                raise ValueError("composition cache must be outside the capture workspace")
            if resolved_private is not None and (
                opened_path == resolved_private
                or opened_path.is_relative_to(resolved_private)
                or (priv_dev_ino is not None and (cur_st.st_dev, cur_st.st_ino) == priv_dev_ino)
            ):
                raise ValueError("composition cache and private runtime directory must be separate")
            for part in missing_parts:
                try:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                os.close(cur_fd)
                cur_fd = next_fd
                cur_st = os.fstat(cur_fd)
                if ws_dev_ino is not None and (cur_st.st_dev, cur_st.st_ino) == ws_dev_ino:
                    raise ValueError("composition cache must be outside the capture workspace")
                if priv_dev_ino is not None and (cur_st.st_dev, cur_st.st_ino) == priv_dev_ino:
                    raise ValueError("composition cache and private runtime directory must be separate")
            final_path = Path(os.readlink(f"/proc/self/fd/{cur_fd}")).resolve(strict=False)
            if resolved_workspace is not None and (
                final_path == resolved_workspace or final_path.is_relative_to(resolved_workspace)
            ):
                raise ValueError("composition cache must be outside the capture workspace")
            if resolved_private is not None and (
                final_path == resolved_private or final_path.is_relative_to(resolved_private)
            ):
                raise ValueError("composition cache and private runtime directory must be separate")
            final_st = os.fstat(cur_fd)
            if not stat.S_ISDIR(final_st.st_mode) or final_st.st_uid != os.geteuid():
                raise ValueError("composition cache directory ownership is unsafe")
            os.fchmod(cur_fd, 0o700)
            if os.fstat(cur_fd).st_mode & 0o077:
                raise ValueError("composition cache directory permissions are unsafe")
            return directory
        finally:
            os.close(cur_fd)
    _private_cache(directory)
    return directory


@contextmanager
def provider_runtime(instance, dimension, material, namespace, *, authority_session=None, authority_only=False,
                     capture_workspace=None, staging_bytes=0, memory_only=False, exact_read=False, backend=None):
    from .private_paths import AnonymousSecret
    from .room_store_bridge import (
        _create_backend,
        _private_operation_directory,
        _provider_environment,
        _repository_locator,
        _resolve_material,
        _restic_store_factory,
        _s3_lookup_option,
        _scope,
        _verified_restic_executable,
    )

    material, _session = _resolve_material(
        dimension, material, authority_session, allow_initialize=False
    )
    _scope(dimension, material)
    # Validate bucket, TLS and credentials using the existing provider boundary.
    legacy = _repository_locator(dimension)
    root = legacy.rsplit("/room-store/v1", 1)[0]
    repository = root + "/" + namespace_prefix(namespace) + "payload-restic-v1"
    receipt_dir = Path(instance) / "composition-receipts"
    with _private_operation_directory() as private, ExitStack() as staging:
        authority = CompositionAuthority(
            backend if backend is not None else _create_backend(dimension, instance),
            dimension,
            namespace,
            material,
            private,
            receipt_dir=receipt_dir,
            **({"memory_only": True} if memory_only else {}),
        )
        if authority_only:
            yield authority, None, private
            return
        payload = private
        if capture_workspace is not None:
            required = staging_bytes + 64 * 1024 ** 2
            available = _staging_free(private)
            if available < required:
                alternative = Path(tempfile.gettempdir()).resolve()
                source = Path(capture_workspace).resolve()
                alternate_free = 0 if alternative.is_relative_to(source) else _staging_free(alternative)
                if alternate_free < required:
                    raise _staging_space_error(required, max(available, alternate_free))
                payload = Path(staging.enter_context(tempfile.TemporaryDirectory(
                    prefix="josh-room-catalog-", dir=alternative)))
        password = private / "password"
        cache = _composition_cache_directory(
            dimension,
            material.encryption_domain_id,
            namespace,
            repository,
            capture_workspace=capture_workspace,
            private_dir=private,
        )
        resolved_cache = cache.resolve()
        resolved_private = private.resolve()
        if (
            resolved_cache == resolved_private
            or resolved_cache.is_relative_to(resolved_private)
            or resolved_private.is_relative_to(resolved_cache)
        ):
            raise ValueError("composition cache and private runtime directory must be separate")
        if capture_workspace is not None:
            resolved_workspace = Path(capture_workspace).resolve()
            if (
                resolved_cache == resolved_workspace
                or resolved_cache.is_relative_to(resolved_workspace)
                or resolved_workspace.is_relative_to(resolved_cache)
            ):
                raise ValueError("composition cache must be outside the capture workspace")
        executable = (
            _verified_restic_executable(runtime_root=Path(instance).parent / "josh-room-runtime", install=True)
            if not exact_read else None
        )

        def store_factory(secret):
            if memory_only:
                password_input = staging.enter_context(AnonymousSecret.open((secret + "\n").encode("ascii")))
            else:
                password.write_text(secret + "\n")
                password.chmod(0o600)
                password_input = password
            return _restic_store_factory(
                repository=repository,
                cache_dir=cache,
                password_file=password_input,
                provider_env=_provider_environment(dimension),
                executable=executable,
                ca_bundle=dimension.option("ca_bundle"),
                **_s3_lookup_option(dimension),
            )

        try:
            yield authority, store_factory, payload
        finally:
            password.unlink(missing_ok=True)


def _commit(authority, envelope, etag, state):
    _require_extension(envelope["state"], state.to_dict(), retired_points=state._retired_points)
    updated = copy.deepcopy(envelope)
    updated["state"] = state.to_dict()
    etag = authority.put(updated, etag)
    return updated, etag


CONTENT_DIGEST_ALGORITHM = "sha256-framed-v2"
INHERITED_POLICY = "inherited-rules-v2"


def _content_digest(root):
    scan = scan_workspace_for_status(root)
    digest = hashlib.sha256(CONTENT_DIGEST_ALGORITHM.encode() + b"\0")
    for relative in sorted(scan.paths):
        path = root / relative
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            target = os.fsencode(os.readlink(path))
            header = canonical([relative, "symlink", stat.S_IMODE(info.st_mode), len(target)])
            digest.update(len(header).to_bytes(8, "big") + header + target)
            continue
        kind = "file" if stat.S_ISREG(info.st_mode) else "directory"
        header = canonical([relative, kind, stat.S_IMODE(info.st_mode),
                            info.st_size if kind == "file" else 0])
        digest.update(len(header).to_bytes(8, "big") + header)
        if stat.S_ISREG(info.st_mode):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if _record_stat(opened) != _record_stat(info):
                    raise ValueError("capture digest file changed while opening")
                size = 0
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    size += len(chunk)
                    digest.update(chunk)
                if size != info.st_size or _record_stat(os.fstat(stream.fileno())) != _record_stat(info):
                    raise ValueError("capture digest file changed while reading")
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("linked capture payload is unsupported")
    return digest.hexdigest()


def _store_entries(store, snapshot_id, *, expected_tree_id=None):
    if expected_tree_id is not None:
        params = inspect.signature(store.entries).parameters
        if "expected_tree_id" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return store.entries(snapshot_id, expected_tree_id=expected_tree_id)
    return store.entries(snapshot_id)


def _capture(root, store, private, slot, dimension, domain, *, claim, parent=None, inherited_policy=None,
             component_options=None, component_workspace=None, component_claim=None, fresh_entries=None):
    from .room_store_bridge import _room_version, _source_platform
    producer_version, producer_platform = _room_version(), _source_platform()
    policy = load_capture_policy(root)
    before = scan_workspace_for_status(root)
    validate_child_git(root, before.paths, policy.capture_mode)
    verify_staged_git(root, before.paths, policy.capture_mode, private)
    tag = ("composition:" + slot["logical_jat_id"],)
    prior = store.snapshots(tags=tag)
    if len(prior) > 1:
        raise ValueError("ambiguous capture inventory; no snapshot was deleted")
    excludes = private / ("excludes-" + uuid.uuid4().hex)
    excludes.write_text("\n".join(policy.resolved_restic_excludes(root)) + "\n")
    reused_parent_snapshot = False
    try:
        if prior:
            snapshot = store.snapshot(prior[0].snapshot_id)
            summary = store.snapshot_backup_summary(snapshot.snapshot_id)
            proof = private / ("capture-reconcile-" + uuid.uuid4().hex)
            _validate_snapshot_entries(_store_entries(store, snapshot.snapshot_id, expected_tree_id=snapshot.tree_id))
            store.restore(snapshot.snapshot_id, proof)
            if _content_digest(proof) != _content_digest(root):
                raise ValueError(
                    "interrupted capture differs from approved payload; preserve namespace"
                )
        else:
            claim()
            parent_snapshot_id = parent.to_dict()['workspace']['snapshot_id'] if parent else None
            backup_params = inspect.signature(store.backup).parameters
            backup_extra = (
                {"skip_if_unchanged": False}
                if "skip_if_unchanged" in backup_params
                or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in backup_params.values())
                else {}
            )
            summary = store.backup(
                root,
                parent=parent_snapshot_id,
                excludes=excludes,
                tags=tag,
                **backup_extra,
            )
            if summary.snapshot_id is None:
                if parent is None or summary.force_scan:
                    raise ValueError("Restic reported a no-op without a verified parent snapshot")
                if summary.effective_parent_id != parent_snapshot_id:
                    raise ValueError("Restic no-op parent differs from selected baseline")
                snapshot = store.snapshot(parent_snapshot_id)
                if snapshot.tree_id != parent.to_dict()["workspace"]["tree_id"]:
                    raise ValueError("selected parent tree differs from repository")
                reused_parent_snapshot = True
            else:
                snapshot = store.snapshot(summary.snapshot_id)
    finally:
        excludes.unlink(missing_ok=True)
    expected_parent = parent.to_dict()['workspace']['snapshot_id'] if parent else None
    if not reused_parent_snapshot and snapshot.parent_snapshot_id != expected_parent:
        raise ValueError("captured snapshot ancestry differs from selected baseline")
    if fresh_entries is not None:
        # Persistent inventories omit inode and nanosecond times needed for subtree verification.
        entries = _validate_snapshot_entries(store.entries(
            snapshot.snapshot_id, expected_tree_id=snapshot.tree_id, use_cached_inventory=False,
        ))
        fresh_entries.update(entries)
    else:
        entries = _validate_snapshot_entries(
            _store_entries(store, snapshot.snapshot_id, expected_tree_id=snapshot.tree_id)
        )
    after = scan_workspace_for_status(root)
    if (
        before.signature != after.signature
        or before.capture_policy_sha256 != after.capture_policy_sha256
    ):
        raise ValueError(
            "source changed during capture; retained snapshot requires reconciliation"
        )
    logical_bytes = sum(
        row.size or 0 for row in entries.values() if row.entry_type == "file"
    )
    if set(entries) - {"."} != set(before.paths) or logical_bytes != before.logical_bytes:
        raise ValueError("captured inventory differs from validated source")
    repository_info = (
        store.repository_info
        if getattr(store, "_repository_info", None) is not None
        else store.open_existing()
    )
    value = {
        "format_version": 1,
        "payload_kind": "room-store-v1",
        "logical_jat_id": slot["logical_jat_id"],
        "dimension_id": dimension.dimension_id,
        "encryption_domain_id": domain,
        "room_id": slot["room_id"],
        "created_at": snapshot.time,
        "capture_policy_sha256": policy.sha256,
        "capture_mode": policy.capture_mode,
        "workspace": {
            "engine": "restic",
            "repository_id": repository_info.repository_id,
            "repository_format": 2,
            "snapshot_id": snapshot.snapshot_id,
            "tree_id": snapshot.tree_id,
            "source_path": ".",
            "logical_bytes": before.logical_bytes,
            "data_added": summary.data_added,
            "data_added_packed": summary.data_added_packed,
        },
        "components": {
            "rcc_environment": None,
            "homebrew_recovery": None,
            "hauler_content": None,
        },
        "source": {},
        "producer": {
            "josh_room_version": producer_version,
            "restic_version": "0.19.1",
            "source_platform": producer_platform,
            "restore_platforms": [producer_platform],
        },
    }
    if parent:
        value.update(parent_logical_jat_id=parent.to_dict()["logical_jat_id"])
        value["workspace"]["parent_snapshot_id"] = parent.to_dict()["workspace"][
            "snapshot_id"
        ]
    if inherited_policy is not None:
        if inherited_policy != INHERITED_POLICY:
            raise ValueError("unsupported inherited policy provenance")
        value["source"]["composition_policy"] = inherited_policy
    if "component_plan" in slot or component_options is not None:
        from .composition_components import capture_components
        value["components"] = capture_components(component_workspace, root, dimension, slot, policy.sha256,
                                                 component_options, parent, store, component_claim, private)
    descriptor = LogicalJat.from_dict(value)
    from .composition_component_contract import (
        validate_component_contract,
        verify_component_snapshots,
    )
    validate_component_contract(slot, descriptor, parent)
    verify_component_snapshots(store, descriptor, private)
    return descriptor, before


def _copy_paths(source, target, paths, *, source_fd=None, records=None, mount_id=None):
    """Read every payload through no-follow descriptors rooted at the source."""
    root_fd = _directory(source) if source_fd is None else os.dup(source_fd)
    modes = []
    try:
        _require_capture_mount(root_fd, mount_id)
        records = _records(source, paths, root_fd, mount_id=mount_id) if records is None else records
        policy = load_capture_policy(source, directory_fd=root_fd)
        ignore = _read_ignore(source, directory_fd=root_fd) or b""
        for relative in sorted(
            paths, key=lambda value: (len(Path(value).parts), value)
        ):
            if relative == ".josh-roomignore":
                continue
            parts = Path(relative).parts
            fd = os.dup(root_fd)
            try:
                for index, part in enumerate(parts[:-1]):
                    child = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                    )
                    expected = records.get("/".join(parts[: index + 1]))
                    if expected is None or _record_stat(os.fstat(child)) != expected:
                        os.close(child)
                        raise ValueError("approved ancestor identity changed")
                    os.close(fd)
                    fd = child
                    _require_capture_mount(fd, mount_id)
                info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
                if records.get(relative) != _record_stat(info):
                    raise ValueError("approved payload metadata changed")
                if info.st_dev != os.fstat(root_fd).st_dev:
                    raise ValueError("capture crossed a filesystem boundary")
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if stat.S_ISDIR(info.st_mode):
                    destination.mkdir(exist_ok=True, mode=0o700)
                    modes.append((destination, stat.S_IMODE(info.st_mode)))
                elif stat.S_ISLNK(info.st_mode):
                    link = os.readlink(parts[-1], dir_fd=fd)
                    if _record_stat(os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)) != records[relative]:
                        raise ValueError("approved symlink changed during capture")
                    destination.symlink_to(link)
                elif stat.S_ISREG(info.st_mode):
                    opened = os.open(
                        parts[-1],
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=fd,
                    )
                    with (
                        os.fdopen(opened, "rb") as stream,
                        destination.open("xb") as output,
                    ):
                        _require_capture_mount(stream.fileno(), mount_id)
                        current = os.fstat(stream.fileno())
                        if (
                            not stat.S_ISREG(current.st_mode)
                            or _record_stat(current) != records[relative]
                        ):
                            raise ValueError("capture file identity changed")
                        try:
                            shutil.copyfileobj(stream, output)
                        except OSError as error:
                            if error.errno != errno.ENOSPC:
                                raise
                            raise CompositionAdmissionError("composition-staging-space",
                                "Private staging ran out of space during Catalog Save.") from None
                        final = os.fstat(stream.fileno())
                        if (
                            final.st_size,
                            final.st_mtime_ns,
                            final.st_ctime_ns,
                            final.st_mode,
                        ) != (
                            current.st_size,
                            current.st_mtime_ns,
                            current.st_ctime_ns,
                            current.st_mode,
                        ):
                            raise ValueError("capture file changed while reading")
                    destination.chmod(stat.S_IMODE(info.st_mode))
                    os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))
                else:
                    raise ValueError("linked or special capture entry is unsupported")
            finally:
                os.close(fd)
        if load_capture_policy(source, directory_fd=root_fd).sha256 != policy.sha256:
            raise ValueError("capture policy changed while staging")
        return ignore.decode("utf-8"), modes
    finally:
        os.close(root_fd)


def _finish_view(target, expected_paths, modes):
    for directory, mode in reversed(modes):
        directory.chmod(mode)
    scan = scan_workspace_for_status(target)
    if set(scan.paths) != set(expected_paths):
        raise ValueError("private capture view differs from approved inventory")


def _child_view(source, child, target, request):
    with _admitted_source(source, request) as fd:
        return _build_child_view(source, child, target, request, fd)


def _inherited_exclusions(policy, child, *, compact=False):
    """Rebase the exclusion language, including matches not present on disk."""
    if policy.is_excluded(child):
        raise ValueError("selected child is excluded by parent policy")
    values = []
    for pattern in policy.patterns:
        if len(pattern) == 1:
            values.append("/".join(pattern))
            continue

        def closure(states, pattern=pattern):
            states = set(states)
            for index in range(len(pattern)):
                if index in states and pattern[index] == "**":
                    states.add(index + 1)
            return states

        states = closure({0})
        for part in Path(child).parts:
            states = closure({index if pattern[index] == "**" else index + 1
                for index in states if index < len(pattern)
                and (pattern[index] == "**" or fnmatch.fnmatchcase(part, pattern[index]))})
        for index in sorted(states):
            if compact and index > 0 and index - 1 in states and pattern[index - 1] == "**":
                continue
            suffix = pattern[index:]
            if not suffix or suffix == ("**",):
                raise ValueError("parent exclusion covers the whole selected child")
            # Single-component rules match anywhere; anchor a residual root
            # component by appending **, which also preserves subtree pruning.
            if len(suffix) == 1:
                suffix += ("**",)
            values.append("/".join(suffix))
    return tuple(dict.fromkeys(values))


def _build_child_view(source, child, target, request, source_fd):
    require_uncomposed_workspace(source)
    require_uncomposed_workspace(source / child)
    root_policy = load_capture_policy(source)
    if request.get("root_files_only"):
        with _catalog_admission(source_fd, [child], request["source_mount_id"]):
            root_scan = _catalog_root_scan(root_policy, source_fd, request["child_evidence"])
    elif request.get("preserve_content"):
        root_scan, _ = _preservation_scan(source, root_policy, request["assignments"], request["child_evidence"])
    else:
        root_scan = _parent_scan(source, root_policy, request["child_evidence"])
    original = source / child
    row = next(row for row in request["assignments"] if row["path"] == child)
    if request.get("root_files_only"):
        with _catalog_admission(source_fd, [child], request["source_mount_id"]):
            child_scan, evidence, generated = _child_inventory(source, child, root_policy, row.get("capture_mode"))
    else:
        child_scan, evidence, generated = _child_inventory(source, child, root_policy, row.get("capture_mode"))
    allowed = child_scan.paths
    if (
        evidence != {key: value for key, value in request["child_evidence"][child].items() if key != "component_plan"}
        or root_scan.signature != request["source_signature"]
        or root_policy.sha256 != request["capture_policy_sha256"]
    ):
        raise ValueError("approved child inventory changed before capture")
    target.mkdir(mode=0o700)
    root_records = _records(source, root_scan.paths, source_fd,
                            mount_id=request.get("source_mount_id") if request.get("preserve_content") else None)
    if plan_digest(root_records) != request["source_records_sha256"]:
        raise ValueError("approved source records changed before staging")
    child_fd = os.dup(source_fd)
    try:
        for index, part in enumerate(Path(child).parts):
            opened = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=child_fd
            )
            os.close(child_fd)
            child_fd = opened
            if (
                _record_stat(os.fstat(child_fd))
                != root_records["/".join(Path(child).parts[: index + 1])]
            ):
                raise ValueError("approved child directory changed")
        child_records = _records(original, child_scan.paths, child_fd,
                                 mount_id=request.get("source_mount_id") if request.get("preserve_content") else None)
        if plan_digest(child_records) != evidence["records_sha256"]:
            raise ValueError("approved child records changed before staging")
        if request.get("root_files_only"):
            with _catalog_admission(source_fd, [child], request["source_mount_id"]):
                _, modes = _copy_paths(
                    original, target, allowed, source_fd=child_fd, records=child_records
                )
        else:
            _, modes = _copy_paths(
                original, target, allowed, source_fd=child_fd, records=child_records,
                mount_id=request.get("source_mount_id") if request.get("preserve_content") else None,
            )
    finally:
        os.close(child_fd)
    (target / ".josh-roomignore").write_bytes(generated)
    _finish_view(target, allowed | {".josh-roomignore"}, modes)
    if request.get("root_files_only"):
        with _catalog_admission(source_fd, [child], request["source_mount_id"]):
            _, after, _ = _child_inventory(source, child, root_policy, row.get("capture_mode"))
    else:
        _, after, _ = _child_inventory(source, child, root_policy, row.get("capture_mode"))
    if after != evidence:
        raise ValueError("child source changed during private staging")
    require_uncomposed_workspace(source)
    require_uncomposed_workspace(source / child)
    return target


def _parent_view(source, target, assignments, manifest, request):
    with _admitted_source(source, request) as fd:
        return _build_parent_view(source, target, assignments, manifest, request, fd)


def _build_parent_view(source, target, assignments, manifest, request, source_fd):
    target.mkdir(mode=0o700)
    require_uncomposed_workspace(source)
    policy = load_capture_policy(source)
    if request.get("root_files_only"):
        children = [row["path"] for row in assignments]
        with _catalog_admission(source_fd, children, request["source_mount_id"]):
            scan = _catalog_root_scan(policy, source_fd, children)
    elif request.get("preserve_content"):
        scan, _ = _preservation_scan(source, policy, assignments, request["child_evidence"])
    else:
        scan = _parent_scan(source, policy, request["child_evidence"])
    if (
        scan.signature != request["source_signature"]
        or policy.sha256 != request["capture_policy_sha256"]
    ):
        raise ValueError("approved parent inventory changed before capture")
    if request.get("root_files_only"):
        source_records = _records(source, scan.paths, source_fd)
        allowed = {
            path for path in scan.paths
            if path != ".josh-roomignore" and "/" not in path
            and stat.S_ISREG(source_records[path][2])
        }
    else:
        allowed = {
            path
            for path in scan.paths
            if path != ".josh-roomignore" and _outcome(path, assignments) == "parent"
        }
    for path in list(allowed) + [row["path"] for row in manifest["children"]]:
        allowed.update(
            parent.as_posix() for parent in Path(path).parents if parent != Path(".")
        )
    source_records = _records(source, scan.paths, source_fd,
                              mount_id=request.get("source_mount_id") if request.get("preserve_content") else None)
    if plan_digest(source_records) != request["source_records_sha256"]:
        raise ValueError("approved parent records changed before staging")
    original, modes = _copy_paths(
        source, target, allowed, source_fd=source_fd, records=source_records,
        mount_id=request.get("source_mount_id") if request.get("preserve_content") else None,
    )
    lines = [
        line
        for line in original.splitlines()
        if not line.strip().startswith("# josh-room capture-mode:")
    ]
    lines.append(f'# josh-room capture-mode: {request["capture_mode"]}')
    lines.extend(
        row["path"] + "/**"
        for row in assignments
        if row["outcome"] in ("child", "local-only") and row["path"] != "."
    )
    (target / ".josh-roomignore").write_text("\n".join(lines) + "\n")
    (target / MANIFEST).write_bytes(canonical(manifest))
    _finish_view(target, allowed | {".josh-roomignore", MANIFEST}, modes)
    if request.get("root_files_only"):
        children = [row["path"] for row in assignments]
        with _catalog_admission(source_fd, children, request["source_mount_id"]):
            after = _catalog_root_scan(load_capture_policy(source), source_fd, children)
    elif request.get("preserve_content"):
        after, _ = _preservation_scan(source, load_capture_policy(source), assignments, request["child_evidence"])
    else:
        after = _parent_scan(source, load_capture_policy(source), request["child_evidence"])
    if (
        after.signature != request["source_signature"]
        or after.capture_policy_sha256 != request["capture_policy_sha256"]
    ):
        raise ValueError("parent source changed during private staging")
    require_uncomposed_workspace(source)


def save_composition(
    workspace,
    dimension,
    namespace,
    parent_room,
    assignments,
    approval,
    authority,
    store_factory,
    private,
    *,
    root_files_only=False,
    parent_name=None,
    preserve_content=False,
):
    if namespace != authority.namespace:
        raise ValueError("requested namespace differs from selected authority")
    workspace = Path(workspace)
    if (
        workspace.resolve() == Path(private).resolve()
        or workspace.resolve() in Path(private).resolve().parents
    ):
        raise ValueError("private runtime must be outside the capture source")
    options = {"root_files_only": True} if root_files_only else {}
    if parent_name is not None:
        options["parent_name"] = parent_name
    if preserve_content:
        options["preserve_content"] = True
    preview = capture_plan(workspace, dimension, namespace, parent_room, assignments, **options)
    request = preview["request"]
    if approval != preview["approval_sha256"]:
        raise CompositionAdmissionError("composition-approval-stale", "capture approval is stale or missing")
    required = preview["staging_bytes"] + 64 * 1024 ** 2
    available = _staging_free(private)
    if available < required:
        raise _staging_space_error(required, available)
    if authority.binding != request["destination_binding"]:
        raise CompositionAdmissionError("composition-destination-mismatch",
            "The selected physical destination differs from the approved binding")
    envelope, etag = authority.read()
    if envelope is not None:
        from .composition_retirement import require_active
        require_active(envelope, parent_room)
    if envelope is None:
        envelope = {
            "format": "composition-authority-v1",
            "namespace": namespace,
            "binding": authority.binding,
            "request": request,
            "secret": secrets.token_urlsafe(32),
            "repository_id": None,
            "state": None,
            "capture_claims": {},
        }
        etag = authority.put(envelope, None)
    elif canonical(envelope["request"]) != canonical(request):
        raise ValueError("namespace already binds a different capture request")
    if envelope["binding"] != request["destination_binding"]:
        raise ValueError("approved physical destination binding differs")
    with store_factory(envelope["secret"]) as store:
        repository = (
            store.initialize()
            if envelope["repository_id"] is None
            else store.open_existing()
        )
        if (
            envelope["repository_id"] is not None
            and repository.repository_id != envelope["repository_id"]
        ):
            raise ValueError("composition repository binding differs")
        if envelope["state"] is None:
            envelope["repository_id"] = repository.repository_id
            catalog = Catalog.empty(
                dimension.dimension_id, authority.binding["encryption_domain_id"]
            ).body
            catalog["format_version"] = 3
            child_evidence = request["child_evidence"]
            children = [
                {
                    "path": row["path"],
                    "capture_mode": child_evidence[row["path"]]["capture_mode"],
                    "capture_policy_sha256": child_evidence[row["path"]]["effective_policy_sha256"],
                    "approved_paths_sha256": child_evidence[row["path"]]["approved_paths_sha256"],
                    "source_records_sha256": child_evidence[row["path"]]["records_sha256"],
                    **({"component_plan": child_evidence[row["path"]]["component_plan"]}
                       if "component_plan" in child_evidence[row["path"]] else {}),
                    "room_id": "child-" + _slot(namespace, row["path"]),
                    "logical_jat_id": "jat-"
                    + _slot(namespace, "capture:" + row["path"]),
                }
                for row in request["assignments"]
                if row["outcome"] == "child"
            ]
            plan = {
                key: request[key]
                for key in (
                    "source_path_sha256",
                    "capture_policy_sha256",
                    "parent_room_id",
                    "capture_mode",
                )
            }
            plan.update(
                plan_version=request["plan_version"],
                parent_logical_jat_id="jat-" + _slot(namespace, "parent"),
                expected_parent_logical_jat_id=None,
                children=children,
            )
            scope = {
                key: authority.binding[key]
                for key in (
                    "provider",
                    "connection_id",
                    "dimension_id",
                    "encryption_domain_id",
                )
            }
            scope.update(
                repository_id=repository.repository_id, catalog_key="catalog.jroom.age"
            )
            state = reserve(Catalog.from_body(catalog), scope, namespace, plan)
            envelope, etag = _commit(authority, envelope, etag, state)
        state = CompositionSafetyState.from_envelope(envelope)
        operation = state.to_dict()["operations"][namespace]
        approved = operation["plan_sha256"]

        def claim(slot):
            nonlocal envelope, etag
            key = slot["logical_jat_id"]
            if key in envelope["capture_claims"]:
                raise ValueError(
                    "capture is claimed without a completed snapshot; reconcile the stopped writer before retry"
                )
            updated = copy.deepcopy(envelope)
            updated["capture_claims"][key] = uuid.uuid4().hex
            etag = authority.put(updated, etag)
            envelope = updated

        for slot in operation["plan"]["children"]:
            if slot["path"] in state.to_dict()["operations"][namespace]["child_pins"]:
                continue
            view = _child_view(
                workspace,
                slot["path"],
                private / ("child-view-" + uuid.uuid4().hex),
                request,
            )
            row = next(row for row in assignments if row["path"] == slot["path"])
            component_args = ({
                "component_options": row["component_options"],
                "component_workspace": workspace / slot["path"],
                "component_claim": lambda name, slot=slot: claim({
                    "logical_jat_id": _slot(namespace, slot["logical_jat_id"] + ":" + name)
                }),
            } if "component_plan" in slot else {})
            descriptor, scan = _capture(
                view,
                store,
                private,
                slot,
                dimension,
                authority.binding["encryption_domain_id"],
                claim=lambda slot=slot: claim(slot),
                inherited_policy=INHERITED_POLICY,
                **component_args,
            )
            if plan_digest(sorted(scan.paths)) != slot["approved_paths_sha256"]:
                raise ValueError("captured inventory differs from the reserved child")
            ref = authority.put_descriptor(descriptor)
            state = record_child(
                state,
                namespace,
                approved,
                slot["path"],
                descriptor=descriptor,
                object_ref=ref,
                workspace_signature=scan.signature,
                display_name="Child Room",
            )
            _, current, _ = _child_inventory(workspace, slot["path"], load_capture_policy(workspace), row.get("capture_mode"))
            if "component_plan" in slot:
                from .composition_components import component_plan

                current["component_plan"] = component_plan(
                    workspace / slot["path"], dimension, slot["room_id"],
                    current["effective_policy_sha256"], row["component_options"], source=view,
                )
            if current != request["child_evidence"][slot["path"]]:
                raise ValueError("child source changed before publication")
            envelope, etag = _commit(authority, envelope, etag, state)
        if not operation["plan"]["children"] and operation["phase"] == "reserved":
            candidate = state.to_dict()
            candidate["operations"][namespace]["phase"] = "children-recorded"
            candidate["revision"] += 1
            state = state.replace(candidate)
            envelope, etag = _commit(authority, envelope, etag, state)
        manifest = manifest_for(state, namespace, approved)
        parent = private / ("parent-view-" + uuid.uuid4().hex)
        _parent_view(workspace, parent, request["assignments"], manifest, request)
        state = prepare_parent(
            state, namespace, approved, policy_sha256=load_capture_policy(parent).sha256
        )
        if canonical(state.to_dict()) != canonical(envelope["state"]):
            envelope, etag = _commit(authority, envelope, etag, state)
        if state.to_dict()["operations"][namespace]["phase"] != "committed":
            slot = {
                "room_id": parent_room,
                "logical_jat_id": operation["plan"]["parent_logical_jat_id"],
            }
            descriptor, scan = _capture(
                parent,
                store,
                private,
                slot,
                dimension,
                authority.binding["encryption_domain_id"],
                claim=lambda: claim(slot),
            )
            # Verify actual encrypted Restic bytes, not merely intended files.
            restored = private / ("parent-proof-" + uuid.uuid4().hex)
            store.restore(descriptor.to_dict()["workspace"]["snapshot_id"], restored)
            if (restored / MANIFEST).read_bytes() != canonical(manifest) or (
                restored / ".josh-roomignore"
            ).read_bytes() != (parent / ".josh-roomignore").read_bytes():
                raise ValueError("saved parent metadata verification failed")
            entries = _validate_snapshot_entries(
                store.entries(descriptor.to_dict()["workspace"]["snapshot_id"])
            )
            if any(
                path == row["path"] or path.startswith(row["path"] + "/")
                for row in manifest["children"]
                for path in entries
            ):
                raise ValueError("saved parent contains child payload")
            if (
                capture_plan(workspace, dimension, namespace, parent_room, assignments, **options)["approval_sha256"]
                != approval
            ):
                raise ValueError(
                    "source changed before parent commit; child history retained"
                )
            state = record_parent(
                state,
                namespace,
                approved,
                descriptor=descriptor,
                object_ref=authority.put_descriptor(descriptor),
                workspace_signature=scan.signature,
                display_name=request.get("parent_name", "Catalog Room"),
            )
            envelope, etag = _commit(authority, envelope, etag, state)
        catalog = Catalog.from_body(state.to_dict()["dimension_catalog"])
        saved_children = []
        for child in manifest["children"]:
            record = catalog.resolve_snapshot(child["room_id"], child["snapshot_id"])
            saved_children.append({
                "path": child["path"], "snapshot_id": child["snapshot_id"],
                "capture_mode": request["child_evidence"][child["path"]]["capture_mode"],
                "components": sorted(name for name, ref in record["component_refs"].items() if ref),
            })
        return {
            "ok": True,
            "status": "saved",
            "namespace": namespace,
            "parent_room_id": parent_room,
            "parent_snapshot_id": operation["plan"]["parent_logical_jat_id"],
            "child_count": len(manifest["children"]),
            "children": saved_children,
            "source_modified": False,
            "retention": "append-only-composition-namespace",
        }


def _verify_descriptor_contract(state, descriptor):
    from .composition_safety import snapshot_capture_contract, verify_snapshot_artifacts

    value = descriptor.to_dict()
    mode, policy_digest = snapshot_capture_contract(state, value["room_id"], value["logical_jat_id"])
    verify_snapshot_artifacts(state, descriptor)
    if value.get("capture_mode") != mode or (
        policy_digest is not None and value["capture_policy_sha256"] != policy_digest
    ):
        raise ValueError("descriptor mode or policy differs from authenticated capture")


def _restore(
    store,
    repository,
    descriptor,
    destination,
    private,
    dimension,
    display_name,
    before_promote=None,
    child_namespace=None,
    namespace=None,
    *,
    receipt_evidence_out=None,
    root_files_only=False,
    expected_manifest_sha256=None,
):
    metadata = descriptor.to_dict()
    promoted_evidence: dict = {}
    operations = RoomStoreOperations(
        workspace=Path(destination).parent,
        repository="unused",
        cache_dir=private,
        password_dir=private,
        dimension=dimension,
        backend=None,
        read_latest=lambda: (descriptor, None),
        publish_descriptor=lambda *_a, **_k: None,
        write_marker=lambda *_a, **_k: None,
        descriptor_metadata={
            "dimension_id": dimension.dimension_id,
            "encryption_domain_id": metadata["encryption_domain_id"],
            "room_id": metadata["room_id"],
        },
    )

    def marker(stage, target, selected):
        if before_promote:
            before_promote(stage.parent)
        if child_namespace:
            with (stage / ".josh-room-split.json").open("xb") as guard:
                guard.write(
                    canonical(
                        {
                            "namespace": child_namespace,
                            "room_id": metadata["room_id"],
                            "snapshot_id": metadata["logical_jat_id"],
                        }
                    )
                )
        scan = scan_workspace_for_status(stage)
        if namespace or child_namespace:
            validate_child_git(stage.resolve(strict=True), scan.paths, metadata["capture_mode"])
            verify_staged_git(stage, scan.paths, metadata["capture_mode"], private)
        if (load_capture_policy(stage).capture_mode != metadata["capture_mode"]
                or scan.capture_policy_sha256 != metadata["capture_policy_sha256"]):
            raise ValueError("restored policy differs from descriptor")
        if receipt_evidence_out is not None:
            from .composition_safety import MAX_BYTES
            from .composition_updates import (
                _live_content_digest,
                _live_parent_content_digest,
                _read_regular,
            )

            staging_fd = os.open(
                stage.parent.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
            try:
                stage_fd = os.open(
                    stage.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=staging_fd
                )
            finally:
                os.close(staging_fd)
            try:
                stage_stat = os.fstat(stage_fd)
                stage_policy = load_capture_policy(stage, directory_fd=stage_fd)
                is_parent = bool(namespace and not child_namespace)
                receipt_scan = (
                    _catalog_root_scan(stage_policy, stage_fd, [])
                    if is_parent and root_files_only
                    else scan
                )
                stage_records = _records(stage, receipt_scan.paths, stage_fd)
                if is_parent:
                    p_paths = set(receipt_scan.paths) - {MANIFEST, ".josh-roomignore"}
                    if root_files_only:
                        p_paths = {p for p in p_paths if stat.S_ISREG(stage_records[p][2])}
                    raw_manifest = _read_regular(stage_fd, MANIFEST, MAX_BYTES)
                    actual_manifest_sha = hashlib.sha256(raw_manifest).hexdigest()
                    if expected_manifest_sha256 is not None and actual_manifest_sha != expected_manifest_sha256:
                        raise ValueError("restored parent manifest differs from committed history")
                    ignore_bytes = _read_ignore(stage, directory_fd=stage_fd) or b""
                    content_sha256 = _live_parent_content_digest(
                        stage_fd, p_paths, stage_records, raw_manifest, ignore_bytes
                    )
                else:
                    actual_manifest_sha = None
                    content_sha256 = _live_content_digest(stage_fd, receipt_scan.paths, stage_records)
                if _records(stage, receipt_scan.paths, stage_fd) != stage_records:
                    raise ValueError("restored stage changed before promotion")
                promoted_evidence.update(
                    source_identity=[stage_stat.st_dev, stage_stat.st_ino],
                    marker_signature=scan.signature,
                    source_signature=receipt_scan.signature,
                    source_records_sha256=plan_digest({**stage_records, ".": stage_records["."][:3]}),
                    receipt_paths=tuple(receipt_scan.paths),
                    content_sha256=content_sha256,
                    manifest_sha256=actual_manifest_sha,
                    root_files_only=bool(root_files_only),
                )
            finally:
                os.close(stage_fd)
        write_stat_workspace_marker(
            stage,
            dimension_id=dimension.dimension_id,
            encryption_domain_id=metadata["encryption_domain_id"],
            project_id=metadata["room_id"],
            snapshot_id=metadata["logical_jat_id"],
            display_name=display_name,
            workspace_signature=scan.signature,
            signature_algorithm=scan.signature_algorithm,
            capture_policy_sha256=scan.capture_policy_sha256,
            path_binding=target,
            composition_namespace=namespace or child_namespace,
        )

    def prepare_components(stage, selected, opened):
        from .cli import _jat_root
        from .composition_oci import verify_oci_archive
        from .room_store_bridge import _prepare_restored_components
        _prepare_restored_components(stage, selected, opened, private, _jat_root(), verify_hauler=verify_oci_archive)

    destination = Path(os.path.abspath(destination))
    parent_fd = _directory(destination.parent)
    try:
        operations.restore(
            descriptor,
            destination,
            restic_store=store,
            repository_info=repository,
            write_restore_marker=marker,
            prepare_restored_workspace=prepare_components if any(metadata["components"].values()) else None,
            destination_parent_fd=parent_fd,
        )
    finally:
        os.close(parent_fd)
    result = context_status(destination)
    scan = scan_workspace_for_status(destination)
    if (not result["ok"] or not result.get("path_matches")
            or result.get("project_id") != metadata["room_id"]
            or result.get("snapshot_id") != metadata["logical_jat_id"]
            or result.get("dimension_id") != dimension.dimension_id
            or result.get("encryption_domain_id") != metadata["encryption_domain_id"]
            or result.get("composition_namespace") != (namespace or child_namespace)
            or result.get("capture_policy_sha256") != scan.capture_policy_sha256
            or scan.capture_policy_sha256 != metadata["capture_policy_sha256"]):
        raise ValueError("restored marker is unverified; preserve destination")
    if result.get("workspace_signature") != scan.signature:
        result["local_changes"] = True
    if promoted_evidence and not result.get("local_changes"):
        try:
            dest_fd = _directory(destination)
            try:
                dest_stat = os.fstat(dest_fd)
                if (
                    [dest_stat.st_dev, dest_stat.st_ino] != promoted_evidence["source_identity"]
                    or scan.signature != promoted_evidence["marker_signature"]
                ):
                    result["local_changes"] = True
                else:
                    dest_records = _records(destination, promoted_evidence["receipt_paths"], dest_fd)
                    dest_evidence_sha = plan_digest({**dest_records, ".": dest_records["."][:3]})
                    if dest_evidence_sha != promoted_evidence["source_records_sha256"]:
                        result["local_changes"] = True
            finally:
                os.close(dest_fd)
        except (OSError, ValueError):
            result["local_changes"] = True
    if receipt_evidence_out is not None and promoted_evidence and not result.get("local_changes"):
        receipt_evidence_out.update(promoted_evidence)
    return result


def _record_restored_receipt(
    authority,
    destination,
    *,
    kind,
    namespace,
    repository_id,
    record,
    descriptor,
    evidence=None,
    manifest_sha256=None,
    root_files_only=False,
):
    receipt_dir = getattr(authority, "receipt_dir", None)
    if receipt_dir is None or not isinstance(evidence, dict) or not evidence:
        return
    if kind == "parent" and evidence.get("manifest_sha256") != manifest_sha256:
        return
    from .composition_receipt import write_composition_receipt

    workspace = Path(os.path.abspath(destination))
    value = descriptor.to_dict()
    fd = _directory(workspace)
    try:
        opened = os.fstat(fd)
        if [opened.st_dev, opened.st_ino] != evidence.get("source_identity"):
            return
        policy = load_capture_policy(workspace, directory_fd=fd)
        if policy.sha256 != value["capture_policy_sha256"] or policy.capture_mode != value["capture_mode"]:
            return
        scan = (
            _catalog_root_scan(policy, fd, [])
            if kind == "parent" and root_files_only
            else scan_workspace_for_status(workspace)
        )
        if scan.signature != evidence.get("source_signature"):
            return
        records = _records(workspace, scan.paths, fd)
        evidence_sha = plan_digest({**records, ".": records["."][:3]})
        if evidence_sha != evidence.get("source_records_sha256"):
            return
        if kind == "parent":
            from .composition_safety import MAX_BYTES
            from .composition_updates import _read_regular

            raw_manifest = _read_regular(fd, MANIFEST, MAX_BYTES)
            if hashlib.sha256(raw_manifest).hexdigest() != manifest_sha256:
                return
    except (OSError, ValueError, RuntimeError):
        return
    finally:
        os.close(fd)
    # Persist ONLY the pre-promotion verified evidence; never mint from an arbitrary fresh scan.
    write_composition_receipt(
        receipt_dir,
        workspace,
        binding=authority.binding,
        namespace=namespace,
        repository_id=repository_id,
        kind=kind,
        room_id=value["room_id"],
        snapshot_id=value["logical_jat_id"],
        descriptor_sha256=record["ciphertext_sha256"],
        workspace_snapshot_id=value["workspace"]["snapshot_id"],
        tree_id=value["workspace"]["tree_id"],
        capture_mode=value["capture_mode"],
        capture_policy_sha256=value["capture_policy_sha256"],
        components=value["components"],
        source_identity=evidence["source_identity"],
        source_signature=evidence["source_signature"],
        source_records_sha256=evidence["source_records_sha256"],
        content_sha256=evidence["content_sha256"],
        manifest_sha256=evidence["manifest_sha256"] if kind == "parent" else None,
        root_files_only=bool(evidence["root_files_only"]) if kind == "parent" else None,
    )


def _hydrate_pinned_child(dimension, namespace, root, authority, store, repository,
                          private, catalog, state, child, pin, parent_current):
    policy = load_capture_policy(root)
    if not policy.is_excluded(child["path"]):
        raise ValueError("child payload is not excluded from parent capture")
    target = root / child["path"]
    fd = _directory(target.parent)
    os.close(fd)
    if target.is_symlink():
        raise ValueError(
            "child destination must be absent or an exact clean materialization"
        )
    record = catalog.resolve_snapshot(child["room_id"], child["snapshot_id"])
    if record["ciphertext_sha256"] != pin["descriptor_sha256"]:
        raise ValueError("child descriptor differs from historical pin")
    descriptor = authority.descriptor(record)
    corroborate_logical_snapshot(child["room_id"], record, descriptor)
    _verify_descriptor_contract(state, descriptor)
    if target.exists():
        existing = context_status(target)
        guard_fd = _directory(target)
        try:
            guard = os.open(
                ".josh-room-split.json",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=guard_fd,
            )
            try:
                if not stat.S_ISREG(os.fstat(guard).st_mode):
                    raise ValueError("child namespace guard is invalid")
                guard_bytes = os.read(guard, 1025)
            finally:
                os.close(guard)
        finally:
            os.close(guard_fd)
        expected_guard = canonical(
            {
                "namespace": namespace,
                "room_id": child["room_id"],
                "snapshot_id": child["snapshot_id"],
            }
        )
        if (
            guard_bytes != expected_guard
            or existing.get("composition_namespace") != namespace
        ):
            raise ValueError(
                "child namespace guard or marker differs; no ordinary Save is permitted"
            )
        scan = scan_workspace_for_status(target)
        if (
            not existing["ok"]
            or existing.get("project_id") != child["room_id"]
            or existing.get("snapshot_id") != child["snapshot_id"]
            or existing.get("dimension_id") != dimension.dimension_id
            or existing.get("encryption_domain_id")
            != authority.binding["encryption_domain_id"]
            or existing.get("workspace_signature") != scan.signature
            or scan.capture_policy_sha256 != descriptor.to_dict()["capture_policy_sha256"]
            or existing.get("capture_policy_sha256")
            != scan.capture_policy_sha256
        ):
            raise ValueError(
                "child destination has local changes or a different marker; no clobber or unload"
            )
        return {
            "ok": True,
            "status": "loaded",
            "namespace": namespace,
            "room_id": child["room_id"],
            "snapshot_id": child["snapshot_id"],
            "marker_verified": True,
            "unit": "whole-child",
        }
    receipt_evidence: dict = {}
    result = _restore(
        store,
        repository,
        descriptor,
        target,
        private,
        dimension,
        "Child Room",
        parent_current,
        namespace,
        receipt_evidence_out=receipt_evidence,
    )
    if not result.get("local_changes") and receipt_evidence:
        _record_restored_receipt(
            authority,
            target,
            kind="child",
            namespace=namespace,
            repository_id=repository.repository_id,
            record=record,
            descriptor=descriptor,
            evidence=receipt_evidence,
        )
    return {
        "ok": True,
        "status": "hydrated",
        "namespace": namespace,
        "room_id": result["project_id"],
        "snapshot_id": result["snapshot_id"],
        "marker_verified": True,
        "unit": "whole-child",
        **({"local_changes": True} if result.get("local_changes") else {}),
    }


def hydrate_composition(
    dimension,
    namespace,
    room,
    snapshot,
    destination,
    authority,
    store_factory,
    private,
    *,
    child_path=None,
    child_paths=None,
):
    batch = child_paths is not None
    if batch and (child_path is not None or not 1 <= len(child_paths) <= MAX_CHILDREN):
        raise ValueError("select between 1 and 32 child Rooms in a batch")
    paths = child_paths if batch else [] if child_path is None else [child_path]
    validate_paths(paths)
    if not sys.platform.startswith("linux"):
        raise ValueError("catalog entry is not yet qualified on this platform")
    if namespace != authority.namespace:
        raise ValueError("requested namespace differs from selected authority")
    _identifier(snapshot)
    if snapshot.casefold() == "latest":
        raise ValueError("composition entry requires an immutable parent pin")
    envelope, _etag = authority.read()
    if envelope is None or envelope["state"] is None:
        raise ValueError("composition namespace is unavailable")
    from .composition_retirement import require_active
    require_active(envelope, room, snapshot)
    state = CompositionSafetyState.from_envelope(envelope)
    body = state.to_dict()
    operation = next(
        (
            op
            for op in body["operations"].values()
            if op["phase"] == "committed"
            and op["parent_pin"]["room_id"] == room
            and op["parent_pin"]["logical_jat_id"] == snapshot
        ),
        None,
    )
    if operation is None:
        raise ValueError("parent pin is not committed in this namespace")
    catalog = Catalog.from_body(body["dimension_catalog"])
    parent_record = catalog.resolve_snapshot(room, snapshot)
    if parent_record["ciphertext_sha256"] != operation["parent_pin"]["descriptor_sha256"]:
        raise ValueError("parent descriptor differs from the committed pin")
    parent_descriptor = authority.descriptor(parent_record)
    corroborate_logical_snapshot(room, parent_record, parent_descriptor)
    _verify_descriptor_contract(state, parent_descriptor)
    with store_factory(envelope["secret"]) as store:
        repository = store.open_existing()
        if repository.repository_id != envelope["repository_id"]:
            raise ValueError("composition repository differs")
        if not paths:
            receipt_evidence: dict = {}
            root_files_only = envelope["request"].get("root_files_only", False)
            result = _restore(
                store,
                repository,
                parent_descriptor,
                Path(destination),
                private,
                dimension,
                catalog.body["projects"][room]["display_name"],
                namespace=namespace,
                receipt_evidence_out=receipt_evidence,
                root_files_only=root_files_only,
                expected_manifest_sha256=operation["manifest_sha256"],
            )
            if not result.get("local_changes") and receipt_evidence:
                _record_restored_receipt(
                    authority,
                    destination,
                    kind="parent",
                    namespace=namespace,
                    repository_id=repository.repository_id,
                    record=parent_record,
                    descriptor=parent_descriptor,
                    evidence=receipt_evidence,
                    manifest_sha256=operation["manifest_sha256"],
                    root_files_only=root_files_only,
                )
        else:
            root = Path(os.path.abspath(destination))
            fd = _directory(root)
            try:
                root_stat = os.fstat(fd)
            finally:
                os.close(fd)
            original = context_status(root)
            if (
                not original["ok"]
                or original.get("composition_namespace") != namespace
                or original.get("project_id") != room
                or original.get("snapshot_id") != snapshot
                or original.get("dimension_id") != dimension.dimension_id
                or original.get("encryption_domain_id")
                != authority.binding["encryption_domain_id"]
            ):
                raise ValueError("parent marker does not match selected immutable pin")

            def parent_current(_transient=None):
                from .composition_updates import _read_regular

                current = context_status(root)
                parent_fd = _directory(root)
                try:
                    info = os.fstat(parent_fd)
                    policy = load_capture_policy(root, directory_fd=parent_fd)
                    local_manifest = _read_regular(parent_fd, MANIFEST, 1024 * 1024)
                finally:
                    os.close(parent_fd)
                if (current != original or (info.st_dev, info.st_ino) != (root_stat.st_dev, root_stat.st_ino)
                        or policy.sha256 != parent_descriptor.to_dict()["capture_policy_sha256"]
                        or hashlib.sha256(local_manifest).hexdigest() != operation["manifest_sha256"]):
                    raise CompositionAdmissionError("composition-parent-binding-changed",
                        "The Catalog folder, manifest, or capture policy changed. No child was promoted.")

            parent_current()
            # Recover the manifest from the authenticated immutable parent, then
            # compare local bytes. Local metadata alone never grants authority.
            proof = private / ("parent-entry-proof-" + uuid.uuid4().hex)
            parent_workspace = parent_descriptor.to_dict()["workspace"]
            if (
                store.snapshot(parent_workspace["snapshot_id"]).tree_id
                != parent_workspace["tree_id"]
            ):
                raise ValueError("parent snapshot tree differs from descriptor")
            _validate_snapshot_entries(
                _store_entries(
                    store,
                    parent_workspace["snapshot_id"],
                    expected_tree_id=parent_workspace["tree_id"],
                )
            )
            store.restore(parent_workspace["snapshot_id"], proof)
            raw = (proof / MANIFEST).read_bytes()
            if hashlib.sha256(raw).hexdigest() != operation["manifest_sha256"]:
                raise ValueError("parent manifest digest differs from committed state")
            local = root / MANIFEST
            if local.is_symlink() or local.read_bytes() != raw:
                raise ValueError("local parent manifest differs from saved parent")
            manifest = parse_manifest(raw)
            manifest_by_path = {row["path"]: row for row in manifest["children"]}
            selected = []
            for path in paths:
                child = manifest_by_path.get(path)
                if child is None or any(
                    child[k] != authority.binding[k]
                    for k in ("provider", "connection_id", "dimension_id")
                ):
                    raise ValueError("child is not in the selected authority")
                pin = operation["child_pins"].get(path)
                if (
                    pin is None
                    or pin["room_id"] != child["room_id"]
                    or pin["logical_jat_id"] != child["snapshot_id"]
                ):
                    raise ValueError("child pin differs from committed operation")
                require_active(envelope, child["room_id"], child["snapshot_id"])
                selected.append((child, pin))
            restored = []
            for index, (child, pin) in enumerate(selected):
                if batch:
                    report_progress("catalog-restore", f"Restoring child Room {index + 1} of {len(selected)}",
                                    current=index, total=len(selected))
                try:
                    loaded = _hydrate_pinned_child(dimension, namespace, root, authority, store, repository,
                                                  private, catalog, state, child, pin, parent_current)
                except (BotoCoreError, ClientError, OSError, RuntimeError, ValueError) as error:
                    if not batch:
                        raise
                    reason = "child-validation-failed"
                    if isinstance(error, FileExistsError) or (root / child["path"]).exists():
                        reason = "child-destination-present"
                    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
                        reason = "child-insufficient-space"
                    if isinstance(error, CompositionAdmissionError) and error.result["error_code"] == "composition-parent-binding-changed":
                        reason = "parent-binding-changed"
                    return {"ok": True, "status": "partial", "namespace": namespace,
                            "parent_snapshot_id": snapshot, "restored": restored, "failed_index": index,
                            "failure": reason}
                if not batch:
                    return loaded
                restored.append(loaded)
            report_progress("catalog-restore", "Child Rooms restored", current=len(selected), total=len(selected))
            return {"ok": True, "status": "hydrated", "namespace": namespace,
                    "parent_snapshot_id": snapshot, "restored": restored}
        return {
            "ok": True,
            "status": "hydrated",
            "namespace": namespace,
            "room_id": result["project_id"],
            "snapshot_id": result["snapshot_id"],
            "marker_verified": True,
            "unit": "parent",
            **({"local_changes": True} if result.get("local_changes") else {}),
        }

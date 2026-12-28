"""Append-only whole-child updates and explicit immutable parent pin refresh.

No deletion, unload, implicit latest selection or legacy repository mutation.
"""
from __future__ import annotations

import copy
import hashlib
import inspect
import json
import os
import stat
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from .cancellation import CLICancelled, defer_sigterm_cancellation
from .catalog import Catalog, corroborate_logical_snapshot
from .composition import (
    MANIFEST,
    parse_manifest,
    portable_path,
    validate_child_git,
    validate_manifest,
    validate_payload_path,
)
from .composition_child_admission import admit_catalog_child
from .composition_component_contract import verify_component_snapshots
from .composition_git_integrity import verify_staged_git
from .composition_lifecycle import (
    CONTENT_DIGEST_ALGORITHM,
    INHERITED_POLICY,
    CompositionAdmissionError,
    _admitted_source,
    _capture,
    _catalog_root_scan,
    _commit,
    _content_digest,
    _copy_paths,
    _finish_view,
    _record_stat,
    _records,
    _slot,
    _store_entries,
    _verify_descriptor_contract,
)
from .composition_receipt import (
    read_baseline_content_sha256,
    read_composition_receipt,
    write_composition_receipt,
)
from .composition_safety import (
    _CONTRACTS,
    MAX_BYTES,
    CompositionSafetyState,
    _identifier,
    plan_digest,
)
from .composition_save_intent import (
    ABORT_FORMAT,
    INTENT_FORMAT,
    IntentWriter,
    projected_capacity,
    require_writer,
)
from .composition_transaction import (
    canonical,
    manifest_for,
    prepare_parent,
    record_parent,
)
from .progress import report_progress
from .restic_store import ChildCapture, ResticStore, SnapshotInventoryItem
from .room_store_operations import _validate_snapshot_entries, scan_workspace_for_status
from .workspace_onboarding import _directory
from .workspace_policy import _read_ignore, load_capture_policy
from .workspace_state import context_status, write_stat_workspace_marker


def _open(authority, namespace, *, envelope=None):
    from .composition_retirement import require_active
    if not sys.platform.startswith('linux') or namespace != authority.namespace:
        raise ValueError('namespace updates require the selected Linux authority')
    if envelope is None:
        envelope, etag = authority.read()
    else:
        etag = None
    if envelope is None or envelope['state'] is None:
        raise ValueError('namespace is unavailable')
    require_active(envelope)
    return envelope, etag, CompositionSafetyState.from_envelope(envelope)


def _descriptor(authority, state, room, snapshot, *, envelope=None):
    from .composition_retirement import require_active
    if envelope is None:
        envelope, _ = authority.read()
    require_active(envelope, room, snapshot)
    _identifier(room)
    _identifier(snapshot)
    record = Catalog.from_body(state.to_dict()['dimension_catalog']).resolve_snapshot(room, snapshot)
    descriptor = authority.descriptor(record, envelope=envelope)
    corroborate_logical_snapshot(room, record, descriptor)
    value = descriptor.to_dict()
    if value['workspace']['repository_id'] != state.to_dict()['scope']['repository_id']:
        raise ValueError('descriptor repository differs from namespace')
    _verify_descriptor_contract(state, descriptor)
    return record, descriptor


def resolve_catalog_snapshot(namespace, room, snapshot, authority, *, envelope=None):
    """Authenticate the exact committed Catalog recovery point."""
    _identifier(snapshot)
    envelope, _, state = _open(authority, namespace, envelope=envelope)
    body = state.to_dict()
    pins = [pin for op in body['operations'].values() if op['phase'] == 'committed'
            for pin in (op['parent_pin'], *op['child_pins'].values())]
    pins.extend(op['pin'] for op in body.get('child_updates', {}).values() if op['phase'] == 'committed')
    record, descriptor = _descriptor(authority, state, room, snapshot, envelope=envelope)
    if not any((pin['room_id'], pin['logical_jat_id'], pin['descriptor_sha256'])
               == (room, snapshot, record['ciphertext_sha256']) for pin in pins):
        raise ValueError('selected Catalog recovery point is not committed')
    if record['repository_id'] != envelope['repository_id']:
        raise ValueError('Catalog snapshot repository differs')
    return envelope, Catalog.from_body(body['dimension_catalog']), record, descriptor


@contextmanager
def open_catalog_snapshot(dimension, namespace, room, snapshot, authority, store_factory, private, *,
                          read_only=False, exact_read=False, authority_envelope=None):
    """Resolve a committed Catalog recovery point in its own encrypted repository."""
    envelope, catalog, record, descriptor = resolve_catalog_snapshot(
        namespace, room, snapshot, authority, envelope=authority_envelope,
    )
    with store_factory(envelope['secret']) as store:
        if exact_read:
            from .restic_store import RepositoryInfo
            workspace = descriptor.to_dict()["workspace"]
            repository = store.bind_exact_reader(RepositoryInfo(envelope["repository_id"], workspace["repository_format"]))
        else:
            repository = store.open_existing(read_only=True) if read_only else store.open_existing()
        if repository.repository_id != envelope['repository_id']:
            raise ValueError('Catalog snapshot repository differs')
        yield SimpleNamespace(project_id=room, catalog=catalog,
            store=store, private_dir=private, material=authority.material, dimension=dimension,
            repository_info=repository, selected_record=record, selected_descriptor=descriptor,
            authority_envelope=envelope)


def catalog_workspace_status(workspace):
    """Compare the current local parent and its bound children without contacting storage."""
    from .workspace_state import local_status

    parent = context_status(workspace)
    if not parent.get('composition_namespace'):
        return local_status(workspace)
    result = local_status(workspace)
    if not parent.get('path_matches'):
        return result
    fd = _directory(workspace)
    try:
        try:
            manifest = parse_manifest(_read_regular(fd, MANIFEST, MAX_BYTES))
        except (OSError, ValueError):
            return result
    finally:
        os.close(fd)
    children = []
    for row in manifest['children']:
        child = workspace / row['path']
        try:
            fd = _directory(child)
        except (OSError, ValueError):
            continue
        os.close(fd)
        current = context_status(child)
        if (current.get('path_matches')
                and current.get('composition_namespace') == parent['composition_namespace']
                and current.get('dimension_id') == parent.get('dimension_id')
                and current.get('encryption_domain_id') == parent.get('encryption_domain_id')
                and current.get('project_id') == row['room_id']
                and current.get('snapshot_id') == row['snapshot_id']):
            children.append({'path': row['path'], 'room_id': row['room_id'],
                             'snapshot_id': row['snapshot_id'], 'state': local_status(child)['state']})
    return {**result, 'catalog_children': children}


def _proof(store, descriptor, private):
    value = descriptor.to_dict()['workspace']
    if store.snapshot(value['snapshot_id']).tree_id != value['tree_id']:
        raise ValueError('snapshot tree differs from descriptor')
    entries = _validate_snapshot_entries(
        store.entries(value['snapshot_id'], expected_tree_id=value['tree_id'])
    )
    target = private / ('update-proof-' + uuid.uuid4().hex)
    store.restore(value['snapshot_id'], target)
    policy = load_capture_policy(target)
    if policy.capture_mode != descriptor.to_dict()['capture_mode'] or policy.sha256 != descriptor.to_dict()['capture_policy_sha256']:
        raise ValueError('saved capture policy differs')
    scan = scan_workspace_for_status(target)
    if set(entries) - {'.'} != scan.paths:
        raise ValueError('saved inventory differs from effective policy')
    validate_child_git(target, scan.paths, policy.capture_mode)
    verify_staged_git(target, scan.paths, policy.capture_mode, private)
    verify_component_snapshots(store, descriptor, private)
    return target


def _repository(store, envelope, *, capture=None):
    open_for_save = getattr(store, 'open_for_save', None)
    if capture is not None and isinstance(store, ResticStore):
        repository = store.open_for_save(envelope['repository_id'], capture=capture)
    elif callable(open_for_save):
        repository = open_for_save(envelope['repository_id'])
    else:
        repository = store.open_existing()
    if repository.repository_id != envelope['repository_id']:
        raise ValueError('namespace repository differs')


@contextmanager
def _store_session(store_factory, secret, envelope, *, shared_store=None, capture=None):
    if shared_store is not None:
        yield shared_store
        return
    with store_factory(secret) as store:
        _repository(store, envelope, capture=capture)
        yield store


def _verify_snapshot_metadata(store, descriptor, *, snapshot_inventory=None):
    """Verify live repository snapshot, tree, validated entries and component refs without restoring."""
    body = descriptor.to_dict()
    ws = body['workspace']
    if snapshot_inventory is not None:
        item = snapshot_inventory.get(ws['snapshot_id'])
        if item is None or item.tree_id != ws['tree_id']:
            raise ValueError('snapshot tree differs from descriptor')
    else:
        if store.snapshot(ws['snapshot_id']).tree_id != ws['tree_id']:
            raise ValueError('snapshot tree differs from descriptor')
    entries = _validate_snapshot_entries(
        store.entries(ws['snapshot_id'], expected_tree_id=ws['tree_id'])
    )
    logical_bytes = sum(
        row.size or 0 for row in entries.values() if row.entry_type == 'file'
    )
    if logical_bytes != ws['logical_bytes']:
        raise ValueError('saved inventory size differs from descriptor')
    for comp in body['components'].values():
        if comp is None:
            continue
        comp_snap = comp['snapshot']
        if (
            comp_snap['repository_id'] != ws['repository_id']
            or comp_snap['repository_format'] != ws['repository_format']
        ):
            raise ValueError('component repository differs from descriptor')
        if snapshot_inventory is not None:
            citem = snapshot_inventory.get(comp_snap['snapshot_id'])
            if citem is None or citem.tree_id != comp_snap['tree_id']:
                raise ValueError('component snapshot differs from descriptor')
        else:
            if store.snapshot(comp_snap['snapshot_id']).tree_id != comp_snap['tree_id']:
                raise ValueError('component snapshot differs from descriptor')
    return entries


def _readlink_relative(fd, relative):
    parts = Path(relative).parts
    current = os.dup(fd)
    try:
        for part in parts[:-1]:
            child_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
            )
            os.close(current)
            current = child_fd
        return os.readlink(parts[-1], dir_fd=current)
    finally:
        os.close(current)


_GO_ALLOWED_FILEMODE_BITS = (
    0o777 | (1 << 20) | (1 << 22) | (1 << 23) | (1 << 27) | (1 << 31)
)


def _go_filemode_to_posix_imode(mode: int) -> int | None:
    """Convert Go io/fs.FileMode permission + special bits to POSIX stat.S_IMODE."""
    if type(mode) is not int or mode < 0 or mode > 0xFFFFFFFF:
        return None
    if mode & ~_GO_ALLOWED_FILEMODE_BITS:
        # Reject unknown bits (including raw POSIX 0o7000 or non-standard Go mode bits).
        return None
    posix = mode & 0o777
    if mode & (1 << 23):  # fs.ModeSetuid
        posix |= stat.S_ISUID
    if mode & (1 << 22):  # fs.ModeSetgid
        posix |= stat.S_ISGID
    if mode & (1 << 20):  # fs.ModeSticky
        posix |= stat.S_ISVTX
    return posix


def _entries_match_source(entries, fd, paths, records, *, ignore_paths=frozenset()):
    """Metadata-only comparison of Restic snapshot entries against live source records.

    Returns True on match, False on mismatch, or None if an entry carries a
    missing or unsupported mode encoding that requires full proof.
    """
    entry_paths = (set(entries) - {'.'}) - set(ignore_paths)
    source_paths = set(paths) - set(ignore_paths)
    if entry_paths != source_paths:
        return False
    unsupported = False
    for rel in source_paths:
        row = entries.get(rel)
        rec = records.get(rel)
        if row is None or rec is None:
            return False
        mode = rec[2]
        perm = stat.S_IMODE(mode)
        if stat.S_ISDIR(mode):
            if row.entry_type != 'dir':
                return False
        elif stat.S_ISREG(mode):
            if row.entry_type != 'file' or row.size != rec[3]:
                return False
        elif stat.S_ISLNK(mode):
            if row.entry_type != 'symlink':
                return False
            try:
                if row.link_target != _readlink_relative(fd, rel):
                    return False
            except OSError:
                return False
        else:
            return False
        if row.mode is None:
            unsupported = True
        else:
            converted = _go_filemode_to_posix_imode(row.mode)
            if converted is None:
                unsupported = True
            elif converted != perm:
                return False
    return None if unsupported else True


def _live_file_size_and_sha256(fd, relative, records):
    """Read and hash one live regular file through held dir fd with O_NOFOLLOW + record verification."""
    parts = Path(relative).parts
    current = os.dup(fd)
    try:
        for index, part in enumerate(parts[:-1]):
            child_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
            )
            expected_ancestor = records.get('/'.join(parts[: index + 1]))
            if expected_ancestor is None or _record_stat(os.fstat(child_fd)) != expected_ancestor:
                os.close(child_fd)
                raise ValueError('child ancestor changed during post-capture verification')
            os.close(current)
            current = child_fd
        info = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
        expected = records.get(relative)
        if expected is None or _record_stat(info) != expected or not stat.S_ISREG(info.st_mode):
            raise ValueError('child entry changed during post-capture verification')
        opened = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(opened, 'rb') as stream:
            if _record_stat(os.fstat(stream.fileno())) != expected:
                raise ValueError('child file changed while opening for verification')
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                size += len(chunk)
                digest.update(chunk)
            if size != info.st_size or _record_stat(os.fstat(stream.fileno())) != expected:
                raise ValueError('child file changed while verifying')
        return size, digest.hexdigest()
    finally:
        os.close(current)


def _rfc3339_ns(value):
    if not isinstance(value, str) or 'T' not in value:
        return None
    from datetime import datetime

    try:
        tz_pos = value.rfind('Z')
        if tz_pos != -1:
            main, tz = value[:tz_pos], '+00:00'
        else:
            plus = value.rfind('+')
            minus = value.rfind('-', value.index('T'))
            split = max(plus, minus)
            if split == -1:
                return None
            main, tz = value[:split], value[split:]
        if '.' in main:
            sec_part, frac = main.split('.', 1)
            nanos = int(frac.ljust(9, '0')[:9])
        else:
            sec_part, nanos = main, 0
        dt = datetime.fromisoformat(sec_part + tz)
        return int(dt.timestamp()) * 1_000_000_000 + nanos
    except (ValueError, TypeError):
        return None


def _mismatched_stat_ancestors(records, new_entries):
    """Return the set of directory paths containing any live file with missing or mismatched stat in new_entries.

    Computed once in O(total entries * depth) so subtree checks are O(1) lookups.
    """
    ancestors: set[str] = set()
    has_entries = isinstance(new_entries, dict)
    for path, rec in records.items():
        if path == '.' or not stat.S_ISREG(rec[2]):
            continue
        entry = new_entries.get(path) if has_entries else None
        if (
            entry is None
            or entry.inode is None
            or entry.mtime_ns is None
            or entry.ctime_ns is None
            or entry.inode != rec[1]
            or entry.size != rec[3]
            or entry.mtime_ns != rec[4]
            or entry.ctime_ns != rec[5]
        ):
            parts = path.split('/')
            for depth in range(1, len(parts)):
                ancestors.add('/'.join(parts[:depth]))
    return ancestors


# Bound tree and blob requests on both reader paths. Older runtimes also
# start a Restic process per read, even for tiny directory listings.
_MAX_INCREMENTAL_READS = 64


def _verify_captured_child_bytes(
    store, previous, descriptor, fd, records, plan, private, *, baseline_content=None, post_match=True, new_entries=None
):
    """Verify newly captured child bytes match approved live source before descriptor publication.

    Uses Merkle tree diff + streaming Restic blob verification for changed/added/tampered
    files when backed by ResticStore with verified baseline content; also recurses into any
    nested subtree whose subtree ID matches baseline if any live file under that subtree has
    changed or unverified stat metadata; falls back to full _proof restore whenever metadata
    is indeterminate, baseline content is unavailable, or the store adapter does not expose
    tree/blob verification.
    """
    tree_nodes = getattr(store, 'tree_nodes', None)
    verify_blobs = getattr(store, 'verify_file_blobs', None)

    def verify_full_child():
        verified = _proof(store, descriptor, private)
        if _content_digest(verified) != plan['content_sha256']:
            raise ValueError('saved child bytes differ from approved inventory')

    if post_match is None or baseline_content is None or not (callable(tree_nodes) and callable(verify_blobs)):
        return verify_full_child()
    prev_tree_id = previous.to_dict()['workspace']['tree_id']
    new_tree_id = descriptor.to_dict()['workspace']['tree_id']
    if new_tree_id == prev_tree_id:
        if plan['content_sha256'] != baseline_content:
            raise ValueError('saved child bytes differ from approved inventory')
        return
    dirty_ancestors = _mismatched_stat_ancestors(records, new_entries)
    # Defer blob reads until the entire diff fits the budget. A wide edit
    # can then go straight to a single restore without downloading data twice.
    pending = []
    remaining = _MAX_INCREMENTAL_READS - 2  # both roots
    stack = [('', prev_tree_id, new_tree_id)]
    while stack:
        prefix, prev_tid, new_tid = stack.pop()
        new_nodes = tree_nodes(new_tid)
        prev_nodes = tree_nodes(prev_tid) if prev_tid else {}
        for name, node in new_nodes.items():
            rel = name if not prefix else f'{prefix}/{name}'
            prev_node = prev_nodes.get(name)
            ntype = node.get('type')
            if ntype == 'dir':
                sub_new = node.get('subtree')
                sub_prev = (
                    prev_node.get('subtree')
                    if isinstance(prev_node, dict) and prev_node.get('type') == 'dir'
                    else None
                )
                if sub_new != sub_prev or rel in dirty_ancestors:
                    remaining -= 2 if sub_prev else 1
                    if remaining < 0:
                        return verify_full_child()
                    stack.append((rel, sub_prev, sub_new))
            elif ntype == 'file':
                new_content = node.get('content') or []
                prev_content = (
                    (prev_node.get('content') or [])
                    if isinstance(prev_node, dict) and prev_node.get('type') == 'file'
                    else None
                )
                needs_read = new_content != prev_content
                if not needs_read and len(new_content) == 1:
                    live_size, live_sha = _live_file_size_and_sha256(fd, rel, records)
                    if live_sha != new_content[0] or live_size != node.get('size'):
                        raise ValueError('saved child bytes differ from approved inventory')
                elif not needs_read and len(new_content) > 1:
                    rec = records.get(rel)
                    prev_mtime = _rfc3339_ns(prev_node.get('mtime')) if isinstance(prev_node, dict) else None
                    prev_ctime = _rfc3339_ns(prev_node.get('ctime')) if isinstance(prev_node, dict) else None
                    stat_unchanged = (
                        rec is not None
                        and isinstance(prev_node, dict)
                        and prev_node.get('inode') == rec[1]
                        and prev_node.get('size') == rec[3]
                        and prev_mtime == rec[4]
                        and prev_ctime == rec[5]
                    )
                    needs_read = not stat_unchanged
                if needs_read:
                    remaining -= len(new_content)
                    if remaining < 0:
                        return verify_full_child()
                    pending.append((rel, new_content))

    for rel, content in pending:
        if verify_blobs(content) != _live_file_size_and_sha256(fd, rel, records):
            raise ValueError('saved child bytes differ from approved inventory')


def _live_content_digest(fd, paths, records, *, overrides=None):
    """Compute sha256-framed-v2 directly through held dir fd without staging copies."""
    overrides = overrides or {}
    digest = hashlib.sha256(CONTENT_DIGEST_ALGORITHM.encode() + b'\0')
    for relative in sorted(set(paths) | set(overrides)):
        if relative in overrides:
            data, mode_bits = overrides[relative]
            header = canonical([relative, 'file', mode_bits, len(data)])
            digest.update(len(header).to_bytes(8, 'big') + header)
            digest.update(data)
            continue
        parts = Path(relative).parts
        current = os.dup(fd)
        try:
            for index, part in enumerate(parts[:-1]):
                child_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
                )
                expected_ancestor = records.get('/'.join(parts[: index + 1]))
                if expected_ancestor is None or _record_stat(os.fstat(child_fd)) != expected_ancestor:
                    os.close(child_fd)
                    raise ValueError('capture digest ancestor changed')
                os.close(current)
                current = child_fd
            info = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
            expected = records.get(relative)
            if expected is None or _record_stat(info) != expected:
                raise ValueError('capture digest entry changed')
            if stat.S_ISLNK(info.st_mode):
                target = os.fsencode(os.readlink(parts[-1], dir_fd=current))
                if _record_stat(os.stat(parts[-1], dir_fd=current, follow_symlinks=False)) != expected:
                    raise ValueError('capture digest symlink changed')
                header = canonical([relative, 'symlink', stat.S_IMODE(info.st_mode), len(target)])
                digest.update(len(header).to_bytes(8, 'big') + header + target)
                continue
            kind = 'file' if stat.S_ISREG(info.st_mode) else 'directory'
            header = canonical([
                relative,
                kind,
                stat.S_IMODE(info.st_mode),
                info.st_size if kind == 'file' else 0,
            ])
            digest.update(len(header).to_bytes(8, 'big') + header)
            if stat.S_ISREG(info.st_mode):
                opened = os.open(
                    parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current
                )
                with os.fdopen(opened, 'rb') as stream:
                    if _record_stat(os.fstat(stream.fileno())) != expected:
                        raise ValueError('capture digest file changed while opening')
                    size = 0
                    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                        size += len(chunk)
                        digest.update(chunk)
                    if size != info.st_size or _record_stat(os.fstat(stream.fileno())) != expected:
                        raise ValueError('capture digest file changed while reading')
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError('linked capture payload is unsupported')
        finally:
            os.close(current)
    return digest.hexdigest()


def _committed_child_evidence(state, room, baseline, descriptor_sha256):
    """Return authenticated committed child_updates plan for this exact baseline if present."""
    for update in state.to_dict().get('child_updates', {}).values():
        if update.get('phase') != 'committed':
            continue
        pin = update.get('pin') or {}
        plan = update.get('plan') or {}
        if (
            pin.get('room_id') == room
            and pin.get('logical_jat_id') == baseline
            and pin.get('descriptor_sha256') == descriptor_sha256
            and plan.get('content_digest_algorithm') == CONTENT_DIGEST_ALGORITHM
        ):
            return plan
    return None


def _claim(authority, envelope, etag, slot):
    key = slot['logical_jat_id']
    if key in envelope['capture_claims']:
        raise ValueError('capture claimed without a completed snapshot; reconcile stopped writer')
    updated = copy.deepcopy(envelope)
    updated['capture_claims'][key] = uuid.uuid4().hex
    return updated, authority.put(updated, etag)


def _read_regular(fd, name, limit=65536):
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        if not stat.S_ISREG(os.fstat(opened).st_mode):
            raise ValueError('namespace metadata must be a regular file')
        raw = os.read(opened, limit + 1)
        if len(raw) > limit:
            raise ValueError('namespace metadata exceeds limit')
        return raw
    finally:
        os.close(opened)


def _baseline_policy(workspace, expected, *, directory_fd=None):
    fd = _directory(workspace) if directory_fd is None else os.dup(directory_fd)
    try:
        policy = load_capture_policy(workspace, directory_fd=fd)
        if policy.sha256 != expected:
            raise ValueError('child policy differs from authenticated baseline; policy reconciliation is unsupported')
        return policy
    finally:
        os.close(fd)


def _child_view(workspace, private, namespace, room, baseline, accepted, expected_policy, expected_mode):
    """Stage only admitted records through one held source directory descriptor."""
    workspace = Path(os.path.abspath(workspace))
    fd = _directory(workspace)
    try:
        marker = context_status(workspace)
        if (not marker['ok'] or marker.get('composition_namespace') != namespace
                or marker.get('project_id') != room or marker.get('snapshot_id') not in accepted):
            raise ValueError('child marker does not match selected exact baseline')
        guard = json.loads(_read_regular(fd, '.josh-room-split.json'))
        if set(guard) != {'namespace', 'room_id', 'snapshot_id'} or guard['namespace'] != namespace or guard['room_id'] != room or guard['snapshot_id'] not in accepted:
            raise ValueError('child namespace guard differs')
        policy = _baseline_policy(workspace, expected_policy, directory_fd=fd)
        if policy.capture_mode != expected_mode or not policy.is_excluded('.josh-room-split.json'):
            raise ValueError('child policy must preserve the authenticated capture mode and namespace fence')
        scan = scan_workspace_for_status(workspace, catalog_child=True)
        validate_child_git(workspace, scan.paths, policy.capture_mode)
        for path in scan.paths:
            if path != '.josh-roomignore':
                validate_payload_path(path, allow_nested_policy=True)
        records = _records(workspace, scan.paths, fd)
        # Marker/guard replacement changes the root's mtime but no payload.
        evidence_records = {**records, '.': records['.'][:3]}
        view = private / ('child-update-view-' + uuid.uuid4().hex)
        view.mkdir(mode=0o700)
        ignore, modes = _copy_paths(workspace, view, scan.paths, source_fd=fd, records=records)
        (view / '.josh-roomignore').write_text(ignore)
        _finish_view(view, set(scan.paths), modes)
        after = scan_workspace_for_status(workspace, catalog_child=True)
        if scan.signature != after.signature or policy.sha256 != after.capture_policy_sha256:
            raise ValueError('child changed during staging')
        return view, {
            'room_id': room, 'expected_logical_jat_id': baseline,
            'source_path_sha256': hashlib.sha256(str(workspace).encode()).hexdigest(),
            'source_identity': [os.fstat(fd).st_dev, os.fstat(fd).st_ino],
            'source_records_sha256': plan_digest(evidence_records),
            'source_signature': scan.signature, 'capture_policy_sha256': policy.sha256,
            'capture_mode': policy.capture_mode, 'content_sha256': _content_digest(view),
            'content_digest_algorithm': CONTENT_DIGEST_ALGORITHM,
        }
    finally:
        os.close(fd)


def _child_origin(state, room):
    return any(slot['room_id'] == room for op in state.to_dict()['operations'].values()
               if op['phase'] == 'committed' for slot in op['plan']['children'])


def _recheck_source(workspace, fd, plan):
    policy = _baseline_policy(workspace, plan['capture_policy_sha256'], directory_fd=fd)
    now = scan_workspace_for_status(workspace, catalog_child=True)
    records = _records(workspace, now.paths, fd)
    if (policy.capture_mode != plan['capture_mode'] or now.signature != plan['source_signature']
            or now.capture_policy_sha256 != policy.sha256
            or plan_digest({**records, '.': records['.'][:3]}) != plan['source_records_sha256']):
        raise CompositionAdmissionError(
            'composition-child-source-changed',
            'The child source changed after approval. Pause edits and background Git activity before saving again.',
        )
    return now


def _inspect_child_source(workspace, namespace, room, baseline, accepted, expected_policy, expected_mode):
    """Validate child metadata, policy, guard, Git, and records without copying payload files."""
    workspace = Path(os.path.abspath(workspace))
    fd = _directory(workspace)
    try:
        marker = context_status(workspace)
        if (not marker['ok'] or marker.get('composition_namespace') != namespace
                or marker.get('project_id') != room or marker.get('snapshot_id') not in accepted):
            raise ValueError('child marker does not match selected exact baseline')
        guard = json.loads(_read_regular(fd, '.josh-room-split.json'))
        if (set(guard) != {'namespace', 'room_id', 'snapshot_id'}
                or guard['namespace'] != namespace or guard['room_id'] != room
                or guard['snapshot_id'] not in accepted):
            raise ValueError('child namespace guard differs')
        policy = _baseline_policy(workspace, expected_policy, directory_fd=fd)
        if policy.capture_mode != expected_mode or not policy.is_excluded('.josh-room-split.json'):
            raise ValueError('child policy must preserve the authenticated capture mode and namespace fence')
        scan = scan_workspace_for_status(workspace, catalog_child=True)
        validate_child_git(workspace, scan.paths, policy.capture_mode)
        for path in scan.paths:
            if path != '.josh-roomignore':
                validate_payload_path(path, allow_nested_policy=True)
        records = _records(workspace, scan.paths, fd)
        evidence_records = {**records, '.': records['.'][:3]}
        source_identity = [os.fstat(fd).st_dev, os.fstat(fd).st_ino]
        meta = {
            'room_id': room,
            'expected_logical_jat_id': baseline,
            'source_path_sha256': hashlib.sha256(str(workspace).encode()).hexdigest(),
            'source_identity': source_identity,
            'source_records_sha256': plan_digest(evidence_records),
            'source_signature': scan.signature,
            'capture_policy_sha256': policy.sha256,
            'capture_mode': policy.capture_mode,
            'content_digest_algorithm': CONTENT_DIGEST_ALGORITHM,
        }
        return fd, workspace, marker, policy, scan, records, meta
    except BaseException:
        os.close(fd)
        raise


def _write_child_receipt(workspace, authority, namespace, room, snapshot_id, plan, descriptor, record, repository_id, content_sha256):
    desc_body = descriptor.to_dict()
    write_composition_receipt(
        getattr(authority, 'receipt_dir', None),
        Path(workspace),
        binding=authority.binding,
        namespace=namespace,
        repository_id=repository_id,
        kind='child',
        room_id=room,
        snapshot_id=snapshot_id,
        descriptor_sha256=record['ciphertext_sha256'],
        workspace_snapshot_id=desc_body['workspace']['snapshot_id'],
        tree_id=desc_body['workspace']['tree_id'],
        capture_mode=desc_body['capture_mode'],
        capture_policy_sha256=desc_body['capture_policy_sha256'],
        components=desc_body['components'],
        source_identity=plan['source_identity'],
        source_signature=plan['source_signature'],
        source_records_sha256=plan['source_records_sha256'],
        content_sha256=content_sha256,
    )


def _bind_child(workspace, dimension, namespace, room, output, plan, authority):
    # Recheck live evidence before rebinding local metadata. A process loss
    # between guard and marker is resumable only by this committed operation.
    with _admitted_source(Path(workspace), plan) as fd:
        accepted = {plan['expected_logical_jat_id'], output}
        marker = context_status(workspace)
        guard = json.loads(_read_regular(fd, '.josh-room-split.json'))
        if (not marker['ok'] or marker.get('composition_namespace') != namespace
                or marker.get('project_id') != room or marker.get('snapshot_id') not in accepted
                or marker.get('dimension_id') != dimension.dimension_id
                or marker.get('encryption_domain_id') != authority.binding['encryption_domain_id']
                or set(guard) != {'namespace', 'room_id', 'snapshot_id'}
                or guard['namespace'] != namespace or guard['room_id'] != room or guard['snapshot_id'] not in accepted):
            raise ValueError('local namespace metadata changed before rebinding')
        now = _recheck_source(workspace, fd, plan)
        temp = '.josh-room-update-' + uuid.uuid4().hex
        opened = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(opened, 'wb') as stream:
                stream.write(canonical({'namespace': namespace, 'room_id': room, 'snapshot_id': output}))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, '.josh-room-split.json', src_dir_fd=fd, dst_dir_fd=fd)
            write_stat_workspace_marker(Path(f'/proc/{os.getpid()}/fd/{fd}'), dimension_id=dimension.dimension_id,
                encryption_domain_id=authority.binding['encryption_domain_id'], project_id=room, snapshot_id=output,
                display_name='Child Room', workspace_signature=now.signature, signature_algorithm=now.signature_algorithm,
                capture_policy_sha256=now.capture_policy_sha256, path_binding=Path(workspace), composition_namespace=namespace)
            os.fsync(fd)
        finally:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass


def _binding_failure(namespace, room, snapshot, operation_id, new_snapshot):
    return {'ok': False, 'status': 'saved-local-binding-unverified', 'namespace': namespace,
            'room_id': room, 'snapshot_id': snapshot, 'operation_id': operation_id,
            'snapshot_verified': True, 'marker_verified': False, 'new_snapshot_committed': new_snapshot,
            'parent_refreshed': False,
            'error': f'Child recovery point {snapshot} is saved; local binding is unverified. Preserve edits and reconcile operation {operation_id}.'}


def save_child(workspace, dimension, namespace, room, baseline, operation_id,
               authority, store_factory, private, *, approval=None, component_options=None, before_publish=None,
               _shared_store=None, _snapshot_inventory=None, _preflight=None, _preflight_meta=None,
               _review_envelope=None):
    """Plan or apply an independent child Save; never refresh a parent implicitly."""
    _identifier(operation_id)
    if approval is not None and _review_envelope is not None:
        raise ValueError('child publication requires a fresh authority read')
    envelope, etag, state = _open(authority, namespace, envelope=_review_envelope)
    from .composition_retirement import require_active
    require_active(envelope, room, baseline)
    if approval is not None:
        require_writer(envelope, getattr(authority, "operation_id", None))
    if not _child_origin(state, room):
        raise ValueError('Room is not a child in this namespace')
    old = state.to_dict().get('child_updates', {}).get(operation_id)
    if old and old['phase'] == 'aborted':
        raise CompositionAdmissionError(
            'composition-save-aborted',
            'child update operation was aborted; start a new operation ID',
        )
    if old and old['plan'].get('content_digest_algorithm') != CONTENT_DIGEST_ALGORITHM:
        raise ValueError('legacy child update digest requires reconciliation; immutable history was not changed')
    output = 'jat-' + _slot(namespace, 'child-update:' + operation_id)
    if old and (old['plan']['room_id'], old['plan']['expected_logical_jat_id'], old['plan']['logical_jat_id']) != (room, baseline, output):
        raise ValueError('operation ID already binds another child update')
    accepted = {baseline, output} if old and old['phase'] == 'committed' else {baseline}
    from .composition_retirement import active_inventory
    latest = active_inventory(envelope)['rooms'].get(room, {}).get('latest')
    if latest not in accepted:
        raise ValueError('child latest advanced; select its exact baseline')
    record, previous = _descriptor(authority, state, room, baseline, envelope=_review_envelope)
    if previous.to_dict()['source'].get('composition_policy') != INHERITED_POLICY:
        raise ValueError('legacy child baseline lacks verified inherited-rule provenance; safe policy reconciliation is required before any update')
    if Path(workspace).resolve() == private.resolve() or Path(workspace).resolve() in private.resolve().parents:
        raise ValueError('private runtime must be outside child source')
    prev_body = previous.to_dict()
    expected_policy = prev_body['capture_policy_sha256']
    mode = prev_body['capture_mode']
    prior_components = prev_body['components']
    fd, abs_workspace, marker, _policy, scan, records, plan = _inspect_child_source(
        workspace, namespace, room, baseline, accepted, expected_policy, mode
    )
    try:
        if old is None or 'plan_version' in old['plan']:
            plan['plan_version'] = 3
        from .composition_component_contract import artifacts_digest
        from .composition_components import component_plan
        selected = component_plan(
            abs_workspace, dimension, room, expected_policy, component_options, previous,
            source=abs_workspace, admitted_paths=scan.paths,
        )
        if selected is not None:
            plan.update(component_plan=selected, plan_version=4)
        if marker.get('dimension_id') != dimension.dimension_id or marker.get('encryption_domain_id') != authority.binding['encryption_domain_id']:
            raise ValueError('child marker authority differs')
        plan['logical_jat_id'] = output
        component_change = selected is not None and selected['artifacts_sha256'] != artifacts_digest(prior_components)
        capture = None
        if approval is not None and _shared_store is None and selected is None and old is None and not scan.has_worktrees:
            capture = ChildCapture(
                abs_workspace, private.resolve(), prev_body['workspace']['snapshot_id'], 'composition:' + output,
            )
        with _store_session(
            store_factory, envelope['secret'], envelope, shared_store=_shared_store, capture=capture,
        ) as store:
            prev_entries = _verify_snapshot_metadata(store, previous, snapshot_inventory=_snapshot_inventory)
            entries_match = _entries_match_source(prev_entries, fd, scan.paths, records)
            remote_evidence = _committed_child_evidence(state, room, baseline, record['ciphertext_sha256'])
            receipt_dir = getattr(authority, 'receipt_dir', None)
            prev_ws = prev_body['workspace']
            fast_unchanged = False
            has_receipt = False
            verified_content_sha256 = None
            if old is None and not component_change and entries_match is True:
                receipt = read_composition_receipt(
                    receipt_dir,
                    abs_workspace,
                    binding=authority.binding,
                    namespace=namespace,
                    repository_id=envelope['repository_id'],
                    kind='child',
                    room_id=room,
                    snapshot_id=baseline,
                    descriptor_sha256=record['ciphertext_sha256'],
                    workspace_snapshot_id=prev_ws['snapshot_id'],
                    tree_id=prev_ws['tree_id'],
                    capture_mode=mode,
                    capture_policy_sha256=expected_policy,
                    components=prior_components,
                    source_identity=plan['source_identity'],
                    source_signature=plan['source_signature'],
                    source_records_sha256=plan['source_records_sha256'],
                )
                has_receipt = receipt is not None
                if (
                    remote_evidence is not None
                    and remote_evidence.get('source_path_sha256') == plan['source_path_sha256']
                    and remote_evidence.get('source_identity') == plan['source_identity']
                    and remote_evidence.get('source_signature') == plan['source_signature']
                    and remote_evidence.get('source_records_sha256') == plan['source_records_sha256']
                    and remote_evidence.get('capture_policy_sha256') == expected_policy
                    and remote_evidence.get('capture_mode') == mode
                ):
                    fast_unchanged = True
                    verified_content_sha256 = remote_evidence['content_sha256']
                    plan['content_sha256'] = verified_content_sha256
                elif receipt is not None:
                    fast_unchanged = True
                    verified_content_sha256 = receipt['content_sha256']
                    plan['content_sha256'] = verified_content_sha256
            if _preflight_meta is not None:
                _preflight_meta['has_receipt'] = has_receipt
            if fast_unchanged:
                after_scan = scan_workspace_for_status(abs_workspace, catalog_child=True)
                if after_scan.signature != scan.signature or after_scan.capture_policy_sha256 != expected_policy:
                    raise ValueError('child changed during inspection')
                changed = False
            else:
                preflight_plan = (
                    _preflight.get('request', {}).get('plan')
                    if isinstance(_preflight, dict)
                    else None
                )
                if (
                    old is None
                    and preflight_plan is not None
                    and all(
                        preflight_plan.get(k) == plan.get(k)
                        for k in (
                            'room_id', 'expected_logical_jat_id', 'logical_jat_id',
                            'source_path_sha256', 'source_identity', 'source_records_sha256',
                            'source_signature', 'capture_policy_sha256', 'capture_mode',
                            'content_digest_algorithm',
                        )
                    )
                    and preflight_plan.get('component_plan') == plan.get('component_plan')
                    and isinstance(preflight_plan.get('content_sha256'), str)
                ):
                    plan['content_sha256'] = preflight_plan['content_sha256']
                    changed = bool(_preflight.get('changed', True))
                    verified_content_sha256 = plan['content_sha256']
                else:
                    plan['content_sha256'] = _live_content_digest(fd, scan.paths, records)
                    after_scan = scan_workspace_for_status(abs_workspace, catalog_child=True)
                    if after_scan.signature != scan.signature or after_scan.capture_policy_sha256 != expected_policy:
                        raise ValueError('child changed during inspection')
                    verified_content_sha256 = plan['content_sha256']
                    if component_change or entries_match is False:
                        changed = True
                    else:
                        baseline_content = (
                            remote_evidence['content_sha256']
                            if remote_evidence is not None
                            else read_baseline_content_sha256(
                                receipt_dir,
                                abs_workspace,
                                binding=authority.binding,
                                namespace=namespace,
                                repository_id=envelope['repository_id'],
                                kind='child',
                                room_id=room,
                                snapshot_id=baseline,
                                descriptor_sha256=record['ciphertext_sha256'],
                                workspace_snapshot_id=prev_ws['snapshot_id'],
                                tree_id=prev_ws['tree_id'],
                                capture_mode=mode,
                                capture_policy_sha256=expected_policy,
                                components=prior_components,
                            )
                        )
                        if baseline_content is not None and entries_match is True:
                            changed = plan['content_sha256'] != baseline_content
                        else:
                            proof = _proof(store, previous, private)
                            changed = _content_digest(proof) != plan['content_sha256']
            request = {'action': 'save-child', 'namespace': namespace, 'binding': authority.binding,
                       'operation_id': operation_id, 'plan': plan}
            digest = plan_digest(request)
            if old and canonical(old['plan']) != canonical(plan):
                raise CompositionAdmissionError(
                    'composition-save-pending',
                    'The child update no longer matches the interrupted Save. Review recovery before starting a fresh Save.',
                )
            if approval is None:
                return {'ok': True, 'status': 'approval-required', 'approval_sha256': digest,
                        'request': request, 'changed': changed, 'snapshot_id': output if changed else baseline}
            if approval != digest:
                raise ValueError('child Save approval is stale')
            _baseline_policy(abs_workspace, expected_policy)
            if not changed and old is None:
                if (
                    marker.get('snapshot_id') == baseline
                    and marker.get('workspace_signature') == scan.signature
                ):
                    try:
                        _recheck_source(abs_workspace, fd, plan)
                        if not has_receipt and verified_content_sha256 is not None:
                            _write_child_receipt(
                                abs_workspace, authority, namespace, room, baseline, plan,
                                previous, record, envelope['repository_id'], verified_content_sha256,
                            )
                    except (OSError, ValueError):
                        return _binding_failure(namespace, room, baseline, operation_id, False)
                    return {'ok': True, 'status': 'unchanged', 'snapshot_id': baseline,
                            'namespace': namespace, 'capture_mode': mode, 'components': prior_components,
                            'catalog_writes': False, 'parent_refreshed': False,
                            'marker_verified': context_status(abs_workspace).get('snapshot_id') == baseline}
                try:
                    _bind_child(abs_workspace, dimension, namespace, room, baseline, plan, authority)
                    _write_child_receipt(
                        abs_workspace, authority, namespace, room, baseline, plan,
                        previous, record, envelope['repository_id'], verified_content_sha256,
                    )
                except (OSError, ValueError):
                    return _binding_failure(namespace, room, baseline, operation_id, False)
                return {'ok': True, 'status': 'unchanged', 'snapshot_id': baseline,
                        'namespace': namespace, 'capture_mode': mode, 'components': prior_components,
                        'catalog_writes': False, 'parent_refreshed': False,
                        'marker_verified': context_status(abs_workspace).get('snapshot_id') == baseline}
            try:
                if before_publish is not None:
                    before_publish()
                if old is None:
                    body = state.to_dict()
                    required_contract = 'composition-safety-v4' if selected is not None else 'composition-safety-v3'
                    body['contract'] = max(required_contract, body['contract'], key=_CONTRACTS.index)
                    body.setdefault('child_updates', {})
                    body['child_updates'][operation_id] = {'plan': plan, 'plan_sha256': plan_digest(plan), 'phase': 'reserved', 'pin': None}
                    body['revision'] += 1
                    state = state.replace(body)
                    envelope, etag = _commit(authority, envelope, etag, state)
                if state.to_dict()['child_updates'][operation_id]['phase'] != 'committed':
                    def claim(name=None):
                        nonlocal envelope, etag
                        slot = plan if name is None else {'logical_jat_id': _slot(namespace, output + ':' + name)}
                        envelope, etag = _claim(authority, envelope, etag, slot)
                    _baseline_policy(abs_workspace, expected_policy)
                    _recheck_source(abs_workspace, fd, plan)
                    fresh_stats = {'expected_tree_id', 'use_cached_inventory'} <= inspect.signature(store.entries).parameters.keys()
                    new_entries = {} if fresh_stats else None
                    source = abs_workspace
                    if scan.has_worktrees:
                        source, staged = _child_view(
                            abs_workspace, private, namespace, room, baseline, accepted, expected_policy, mode,
                        )
                        if any(plan[key] != value for key, value in staged.items()):
                            raise ValueError("child changed during worktree exclusion")
                    descriptor, saved_scan = _capture(
                        source, store, private, plan, dimension,
                        authority.binding['encryption_domain_id'], claim=claim, parent=previous, inherited_policy=INHERITED_POLICY,
                        fresh_entries=new_entries,
                        **({'component_options': component_options, 'component_workspace': abs_workspace, 'component_claim': claim}
                           if selected is not None else {}),
                    )
                    value = descriptor.to_dict()
                    if (value['capture_mode'] != mode or value['capture_policy_sha256'] != expected_policy
                            or value['source'].get('composition_policy') != INHERITED_POLICY):
                        raise ValueError('captured policy differs from authenticated inherited baseline')
                    if value['parent_logical_jat_id'] != baseline or value['workspace']['parent_snapshot_id'] != record['workspace_snapshot_id']:
                        raise ValueError('child update lineage differs')
                    new_ws = value['workspace']
                    if new_entries is None:
                        rows = _store_entries(store, new_ws['snapshot_id'], expected_tree_id=new_ws['tree_id'])
                        new_entries = _validate_snapshot_entries(rows)
                    if '.josh-room.json' in new_entries or '.josh-room-split.json' in new_entries:
                        raise ValueError('saved child contains reserved metadata')
                    _baseline_policy(abs_workspace, expected_policy)
                    _recheck_source(abs_workspace, fd, plan)
                    post_match = _entries_match_source(new_entries, fd, scan.paths, records)
                    if post_match is False:
                        raise ValueError('saved child inventory differs from approved source')
                    known_baseline = (
                        remote_evidence['content_sha256']
                        if remote_evidence is not None
                        else read_baseline_content_sha256(
                            receipt_dir,
                            abs_workspace,
                            binding=authority.binding,
                            namespace=namespace,
                            repository_id=envelope['repository_id'],
                            kind='child',
                            room_id=room,
                            snapshot_id=baseline,
                            descriptor_sha256=record['ciphertext_sha256'],
                            workspace_snapshot_id=prev_ws['snapshot_id'],
                            tree_id=prev_ws['tree_id'],
                            capture_mode=mode,
                            capture_policy_sha256=expected_policy,
                            components=prior_components,
                        )
                    )
                    _verify_captured_child_bytes(
                        store, previous, descriptor, fd, records, plan, private,
                        baseline_content=known_baseline, post_match=post_match,
                        new_entries=new_entries if fresh_stats else None,
                    )
                    if _snapshot_inventory is not None:
                        _snapshot_inventory[new_ws['snapshot_id']] = SnapshotInventoryItem(
                            new_ws['snapshot_id'], new_ws['tree_id'], value['created_at'], new_ws.get('parent_snapshot_id'),
                        )
                        for comp in value['components'].values():
                            if comp is not None:
                                cs = comp['snapshot']
                                _snapshot_inventory[cs['snapshot_id']] = SnapshotInventoryItem(
                                    cs['snapshot_id'], cs['tree_id'], value['created_at'], None,
                                )
                    if capture is not None and isinstance(store, ResticStore):
                        store.finish_child_capture()
                    ref = authority.put_descriptor(descriptor)
                    body = state.to_dict()
                    catalog = Catalog.from_body(body['dimension_catalog']).add_logical_snapshot(
                        room, 'Child Room', descriptor, ref, saved_scan.signature
                    )
                    body['dimension_catalog'] = catalog.body
                    body['child_updates'][operation_id].update(
                        phase='committed',
                        pin={'room_id': room, 'logical_jat_id': output, 'descriptor_sha256': ref.sha256},
                    )
                    body['revision'] += 1
                    state = state.replace(body)
                    with _admitted_source(abs_workspace, plan) as commit_fd:
                        if selected is not None and component_plan(
                            abs_workspace, dimension, room, expected_policy, component_options, previous,
                            source=abs_workspace, admitted_paths=scan.paths,
                        ) != selected:
                            raise ValueError("child component source changed before publication")
                        _recheck_source(abs_workspace, commit_fd, plan)
                        if before_publish is not None:
                            before_publish()
                        envelope, etag = _commit(authority, envelope, etag, state)
                    saved_record = state.to_dict()['dimension_catalog']['projects'][room]['snapshots'][output]
                else:
                    saved_record, descriptor = _descriptor(authority, state, room, output)
                    if descriptor.to_dict().get('parent_logical_jat_id') != baseline or _content_digest(_proof(store, descriptor, private)) != plan['content_sha256']:
                        raise ValueError('committed child output differs; preserve history')
            except (CLICancelled, KeyboardInterrupt):
                if not isinstance(authority, IntentWriter):
                    with defer_sigterm_cancellation():
                        try:
                            _abort_own_standalone_operation(authority, namespace, operation_id, kind='child')
                        except (OSError, RuntimeError, ValueError):
                            pass
                raise
            try:
                _bind_child(abs_workspace, dimension, namespace, room, output, plan, authority)
                _write_child_receipt(
                    abs_workspace, authority, namespace, room, output, plan,
                    descriptor, saved_record, envelope['repository_id'], plan['content_sha256'],
                )
            except (OSError, ValueError):
                return _binding_failure(namespace, room, output, operation_id, True)
            return {'ok': True, 'status': 'saved', 'namespace': namespace, 'room_id': room,
                    'snapshot_id': output, 'capture_mode': mode, 'components': descriptor.to_dict()['components'],
                    'parent_refreshed': False, 'marker_verified': context_status(abs_workspace).get('snapshot_id') == output}
    finally:
        os.close(fd)


def _verify_parent_workspace(workspace, authority, room, snapshot, operation, *alternate_manifest_digests):
    marker = context_status(workspace)
    if (not marker.get('path_matches') or marker.get('composition_namespace') != authority.namespace
            or marker.get('dimension_id') != authority.binding['dimension_id']
            or marker.get('encryption_domain_id') != authority.binding['encryption_domain_id']
            or marker.get('project_id') != room or marker.get('snapshot_id') != snapshot):
        raise ValueError('open the restored parent at its exact saved location')
    fd = _directory(workspace)
    try:
        raw = _read_regular(fd, MANIFEST, MAX_BYTES)
    finally:
        os.close(fd)
    if hashlib.sha256(raw).hexdigest() not in (operation['manifest_sha256'], *alternate_manifest_digests):
        raise ValueError('local parent manifest differs from its saved recovery point')


def parent_children(workspace, authority, namespace, room, snapshot, *, child_path=None, offset=0, revision=None):
    """Read immutable choices for the exact entered parent from its namespace ledger."""
    envelope, _, state = _open(authority, namespace)
    from .composition_retirement import active_inventory, require_active
    require_active(envelope, room, snapshot)
    active = active_inventory(envelope)['rooms']
    body = state.to_dict()
    picker_revision = body['revision'] + len(envelope.get('retirements', []))
    if ((revision is not None and revision != picker_revision)
            or (offset or child_path is not None) and revision is None):
        raise CompositionAdmissionError('composition-picker-stale', 'Catalog choices changed; reopen the picker')
    committed = [op for op in body['operations'].values() if op['phase'] == 'committed']
    parent = next((op for op in committed if (op['parent_pin']['room_id'],
                   op['parent_pin']['logical_jat_id']) == (room, snapshot)), None)
    if parent is None:
        raise ValueError('parent recovery point is unavailable')
    _verify_parent_workspace(workspace, authority, room, snapshot, parent)
    history = {}
    for op in committed:
        for pin in op['child_pins'].values():
            history.setdefault(pin['room_id'], set()).add(pin['logical_jat_id'])
    for update in body.get('child_updates', {}).values():
        if update['phase'] == 'committed':
            pin = update['pin']
            history.setdefault(pin['room_id'], set()).add(pin['logical_jat_id'])
    history = {child: points.intersection(active.get(child, {}).get('recovery_points', []))
               for child, points in history.items()}
    projects = body['dimension_catalog']['projects']
    result = {'ok': True, 'namespace': namespace, 'parent_room_id': room, 'parent_snapshot_id': snapshot,
              'revision': picker_revision, 'current_parent': active[room]['latest'] == snapshot}
    if child_path is None:
        rows = [{'path': path, 'room_id': pin['room_id'], 'snapshot_id': pin['logical_jat_id'],
                 'other_point_count': len(history[pin['room_id']]) - 1}
                for path, pin in sorted(parent['child_pins'].items())]
        key = 'children'
    else:
        pin = parent['child_pins'].get(child_path)
        if pin is None:
            raise ValueError('selected child path is absent from the saved parent')
        child, current = pin['room_id'], pin['logical_jat_id']
        records = projects[child]['snapshots']
        points = sorted(history[child] - {current}, key=lambda point: (records[point]['created_at'], point), reverse=True)
        rows = [{'snapshot_id': point, 'created_at': records[point]['created_at']} for point in points]
        result.update(child_path=child_path, child_room_id=child, pinned_snapshot_id=current)
        key = 'recovery_points'
    return _picker_page(result, key, rows, offset)


def _picker_page(result, key, rows, offset):
    if type(offset) is not int or offset < 0 or offset >= len(rows) and offset != 0:
        raise ValueError('invalid Catalog picker offset')
    # Leave room under the CLI/extension 64 KiB ceiling for the envelope and
    # escaped Unicode, and under the JSON sanitizer's 128-item array limit.
    page = []
    size = 0
    for row in rows[offset:offset + 64]:
        row_size = len(json.dumps(row, ensure_ascii=True)) + 2
        if size + row_size > 48 * 1024:
            break
        page.append(row)
        size += row_size
    end = offset + len(page)
    return {**result, key: page, 'next_offset': end if end < len(rows) else None}


def _inspect_parent_source(workspace, manifest, policy_sha256, root_files_only, *alternate_manifests):
    """Validate parent policy, manifest, paths, and records without copying payload files."""
    workspace = Path(os.path.abspath(workspace))
    fd = _directory(workspace)
    try:
        policy = load_capture_policy(workspace, directory_fd=fd)
        if policy.sha256 != policy_sha256 or any(
            not policy.is_excluded(row['path']) for row in manifest['children']
        ):
            raise ValueError('Catalog capture policy differs from the saved parent')
        raw_manifest = _read_regular(fd, MANIFEST, MAX_BYTES)
        if raw_manifest not in (
            canonical(manifest), *(canonical(value) for value in alternate_manifests),
        ):
            raise ValueError('local Catalog manifest differs from the saved parent')
        scan = _catalog_root_scan(policy, fd, []) if root_files_only else scan_workspace_for_status(workspace)
        records = _records(workspace, scan.paths, fd)
        paths = set(scan.paths) - {MANIFEST, '.josh-roomignore'}
        if root_files_only:
            paths = {path for path in paths if stat.S_ISREG(records[path][2])}
        for path in paths:
            validate_payload_path(path, allow_nested_policy=True)
        ignore_bytes = _read_ignore(workspace, directory_fd=fd) or b''
        evidence_records = {**records, '.': records['.'][:3]}
        source_identity = [os.fstat(fd).st_dev, os.fstat(fd).st_ino]
        return fd, workspace, policy, scan, records, paths, evidence_records, source_identity, raw_manifest, ignore_bytes
    except BaseException:
        os.close(fd)
        raise


def _live_parent_content_digest(fd, paths, records, manifest_bytes, ignore_bytes):
    manifest_mode = stat.S_IMODE(records[MANIFEST][2]) if MANIFEST in records else 0o644
    ignore_mode = stat.S_IMODE(records['.josh-roomignore'][2]) if '.josh-roomignore' in records else 0o644
    overrides = {
        MANIFEST: (manifest_bytes, manifest_mode),
        '.josh-roomignore': (ignore_bytes, ignore_mode),
    }
    return _live_content_digest(fd, paths, records, overrides=overrides)


def _parent_save_view(workspace, private, manifest, policy_sha256, root_files_only, *alternate_manifests):
    fd = _directory(workspace)
    try:
        policy = load_capture_policy(workspace, directory_fd=fd)
        if policy.sha256 != policy_sha256 or any(
            not policy.is_excluded(row['path']) for row in manifest['children']
        ):
            raise ValueError('Catalog capture policy differs from the saved parent')
        if _read_regular(fd, MANIFEST, MAX_BYTES) not in (
            canonical(manifest), *(canonical(value) for value in alternate_manifests),
        ):
            raise ValueError('local Catalog manifest differs from the saved parent')
        scan = _catalog_root_scan(policy, fd, []) if root_files_only else scan_workspace_for_status(workspace)
        records = _records(workspace, scan.paths, fd)
        paths = set(scan.paths) - {MANIFEST, '.josh-roomignore'}
        if root_files_only:
            paths = {path for path in paths if stat.S_ISREG(records[path][2])}
        for path in paths:
            validate_payload_path(path, allow_nested_policy=True)
        view = private / ('parent-save-view-' + uuid.uuid4().hex)
        view.mkdir(mode=0o700)
        ignore, modes = _copy_paths(workspace, view, paths, source_fd=fd, records=records)
        ignore_path = view / '.josh-roomignore'
        ignore_path.write_text(ignore)
        ignore_path.chmod(stat.S_IMODE(records['.josh-roomignore'][2]) if '.josh-roomignore' in records else 0o644)
        manifest_path = view / MANIFEST
        manifest_path.write_bytes(canonical(manifest))
        manifest_path.chmod(stat.S_IMODE(records[MANIFEST][2]) if MANIFEST in records else 0o644)
        _finish_view(view, paths | {'.josh-roomignore', MANIFEST}, modes)
        if load_capture_policy(view).sha256 != policy_sha256:
            raise ValueError('staged Catalog capture policy differs')
        if _records(workspace, scan.paths, fd) != records:
            raise ValueError('Catalog source changed during staging')
        return view
    finally:
        os.close(fd)


def _bind_parent_save(workspace, dimension, authority, namespace, room, snapshot, display_name,
                      private, original_manifest, policy_sha256, root_files_only, accepted,
                      previous_op, committed_manifest, content_sha256, replace_manifest=None,
                      *, descriptor=None, record=None, repository_id=None, saved_content_sha256=None,
                      expected_manifest_sha256=None):
    workspace = Path(os.path.abspath(workspace))
    fd = _directory(workspace)
    try:
        opened = os.fstat(fd)
        scan = scan_workspace_for_status(workspace)
        policy = load_capture_policy(workspace, directory_fd=fd)
        if policy.sha256 != policy_sha256 or any(
            not policy.is_excluded(row['path']) for row in original_manifest['children']
        ):
            raise ValueError('Catalog capture policy differs from the saved parent')
        accepted_manifests = (canonical(original_manifest),) + (
            (canonical(parse_manifest(replace_manifest)),) if committed_manifest and replace_manifest else ()
        )
        if _read_regular(fd, MANIFEST, MAX_BYTES) not in accepted_manifests:
            raise ValueError('local Catalog manifest differs from the saved parent')
        p_scan = _catalog_root_scan(policy, fd, []) if root_files_only else scan
        p_records = _records(workspace, p_scan.paths, fd)
        p_paths = set(p_scan.paths) - {MANIFEST, '.josh-roomignore'}
        if root_files_only:
            p_paths = {p for p in p_paths if stat.S_ISREG(p_records[p][2])}
        for p in p_paths:
            validate_payload_path(p, allow_nested_policy=True)
        p_ignore = _read_ignore(workspace, directory_fd=fd) or b''
        live_digest = _live_parent_content_digest(
            fd, p_paths, p_records, canonical(original_manifest), p_ignore
        )
        if _records(workspace, p_scan.paths, fd) != p_records:
            raise ValueError('Catalog source changed during verification')
        after = scan_workspace_for_status(workspace)
        _verify_parent_workspace(workspace, authority, room, accepted, previous_op, *committed_manifest)
        current = workspace.lstat()
        if (scan.signature != after.signature or after.capture_policy_sha256 != policy_sha256
                or live_digest != content_sha256
                or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)):
            raise ValueError('Catalog was saved, but its local files changed before the marker could be updated')
        held = Path(f'/proc/{os.getpid()}/fd/{fd}')
        if replace_manifest:
            current_manifest = _read_regular(fd, MANIFEST, MAX_BYTES)
            if current_manifest != replace_manifest:
                if current_manifest != canonical(original_manifest):
                    raise ValueError('Catalog was saved, but its local manifest changed before binding')
                with tempfile.NamedTemporaryFile(prefix='.catalog-manifest-', dir=held, delete=False) as handle:
                    temporary = Path(handle.name)
                    orig_fd = None
                    try:
                        handle.write(replace_manifest)
                        handle.flush()
                        os.fsync(handle.fileno())
                        if MANIFEST in p_records:
                            temporary.chmod(stat.S_IMODE(p_records[MANIFEST][2]))
                        orig_fd = os.open(MANIFEST, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                        orig_stat = os.fstat(orig_fd)
                        orig_bytes = os.pread(orig_fd, MAX_BYTES + 1, 0)
                        if (
                            (MANIFEST in p_records and _record_stat(orig_stat) != p_records[MANIFEST])
                            or orig_bytes != canonical(original_manifest)
                        ):
                            raise ValueError('Catalog was saved, but its local manifest changed before binding')
                        os.replace(temporary, held / MANIFEST)
                        # Detect an in-place write to orig_fd raced across os.replace and restore
                        # the full file without truncation (streaming to EOF).
                        # Note: unlinking orig_fd via os.replace updates st_ctime_ns (st_nlink 1->0),
                        # so compare size, mtime_ns, and full bytes rather than ctime_ns.
                        after_orig_stat = os.fstat(orig_fd)
                        raced_probe = os.pread(orig_fd, len(orig_bytes) + 1, 0)
                        if (
                            after_orig_stat.st_size != orig_stat.st_size
                            or after_orig_stat.st_mtime_ns != orig_stat.st_mtime_ns
                            or raced_probe != orig_bytes
                        ):
                            with tempfile.NamedTemporaryFile(prefix='.catalog-restore-', dir=held, delete=False) as restore_handle:
                                restore_tmp = Path(restore_handle.name)
                                try:
                                    offset = 0
                                    while True:
                                        chunk = os.pread(orig_fd, 1024 * 1024, offset)
                                        if not chunk:
                                            break
                                        restore_handle.write(chunk)
                                        offset += len(chunk)
                                    restore_handle.flush()
                                    os.fsync(restore_handle.fileno())
                                    restore_tmp.chmod(stat.S_IMODE(after_orig_stat.st_mode))
                                    os.replace(restore_tmp, held / MANIFEST)
                                finally:
                                    restore_tmp.unlink(missing_ok=True)
                            raise ValueError('Catalog was saved, but its local manifest changed before binding')
                    finally:
                        if orig_fd is not None:
                            os.close(orig_fd)
                        temporary.unlink(missing_ok=True)
        final_manifest_raw = _read_regular(fd, MANIFEST, MAX_BYTES)
        actual_manifest_sha = hashlib.sha256(final_manifest_raw).hexdigest()
        if expected_manifest_sha256 is not None and actual_manifest_sha != expected_manifest_sha256:
            raise ValueError('Catalog was saved, but its local manifest changed before binding')
        post_policy = load_capture_policy(workspace, directory_fd=fd)
        after = scan_workspace_for_status(workspace)
        post_scan = _catalog_root_scan(post_policy, fd, []) if root_files_only else after
        post_records = _records(workspace, post_scan.paths, fd)
        post_paths = set(post_scan.paths) - {MANIFEST, '.josh-roomignore'}
        if root_files_only:
            post_paths = {p for p in post_paths if stat.S_ISREG(post_records[p][2])}
        post_ignore = _read_ignore(workspace, directory_fd=fd) or b''
        expected_post_content = saved_content_sha256 if saved_content_sha256 is not None else content_sha256
        post_live_digest = _live_parent_content_digest(
            fd, post_paths, post_records, final_manifest_raw, post_ignore
        )
        current_post = workspace.lstat()
        if (
            post_policy.sha256 != policy_sha256
            or after.capture_policy_sha256 != policy_sha256
            or post_live_digest != expected_post_content
            or _records(workspace, post_scan.paths, fd) != post_records
            or (current_post.st_dev, current_post.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise ValueError('Catalog was saved, but its local files changed before the marker could be updated')
        write_stat_workspace_marker(held, dimension_id=dimension.dimension_id,
            encryption_domain_id=authority.binding['encryption_domain_id'], project_id=room, snapshot_id=snapshot,
            display_name=display_name,
            workspace_signature=after.signature, signature_algorithm=after.signature_algorithm,
            capture_policy_sha256=after.capture_policy_sha256, path_binding=workspace, composition_namespace=namespace)
        os.fsync(fd)
        if descriptor is not None and record is not None and repository_id is not None:
            # Verify no live mutation slipped in during marker write before persisting verified receipt.
            # Strip '.' mtime/ctime because write_stat_workspace_marker updates '.josh-room.json' in '.'.
            end_stat = workspace.lstat()
            post_evidence = {**post_records, '.': post_records['.'][:3]}
            end_records = _records(workspace, post_scan.paths, fd)
            end_evidence = {**end_records, '.': end_records['.'][:3]}
            if (
                (end_stat.st_dev, end_stat.st_ino) != (opened.st_dev, opened.st_ino)
                or end_evidence != post_evidence
                or _read_regular(fd, MANIFEST, MAX_BYTES) != final_manifest_raw
            ):
                raise ValueError('Catalog was saved, but its local files changed before the receipt could be recorded')
            desc_body = descriptor.to_dict()
            write_composition_receipt(
                getattr(authority, 'receipt_dir', None),
                workspace,
                binding=authority.binding,
                namespace=namespace,
                repository_id=repository_id,
                kind='parent',
                room_id=room,
                snapshot_id=snapshot,
                descriptor_sha256=record['ciphertext_sha256'],
                workspace_snapshot_id=desc_body['workspace']['snapshot_id'],
                tree_id=desc_body['workspace']['tree_id'],
                capture_mode=desc_body['capture_mode'],
                capture_policy_sha256=desc_body['capture_policy_sha256'],
                components=desc_body['components'],
                source_identity=[opened.st_dev, opened.st_ino],
                source_signature=post_scan.signature,
                source_records_sha256=plan_digest(post_evidence),
                content_sha256=expected_post_content,
                manifest_sha256=actual_manifest_sha,
                root_files_only=root_files_only,
            )
    finally:
        os.close(fd)


def _parent_plan(request, policy_sha256, mode, output, children):
    return {
        "source_path_sha256": plan_digest(request), "capture_policy_sha256": policy_sha256,
        "parent_room_id": request["room_id"], "parent_logical_jat_id": output,
        "expected_parent_logical_jat_id": request["baseline"], "capture_mode": mode,
        "children": [{"path": row["path"], "room_id": row["room_id"], "logical_jat_id": row["snapshot_id"]}
                     for row in children],
    }


def refresh_parent(dimension, namespace, room, baseline, operation_id, pins,
                   authority, store_factory, private, *, approval=None, workspace=None, save_root=False,
                   expected_content=None, before_publish=None,
                   _shared_store=None, _snapshot_inventory=None, _preflight_root=None, _review_envelope=None):
    """Publish a new immutable parent from saved bytes and explicitly selected pins."""
    _identifier(operation_id)
    if approval is not None and _review_envelope is not None:
        raise ValueError('parent publication requires a fresh authority read')
    envelope, etag, state = _open(authority, namespace, envelope=_review_envelope)
    from .composition_retirement import require_active
    require_active(envelope, room, baseline)
    if approval is not None:
        require_writer(envelope, getattr(authority, "operation_id", None))
    body = state.to_dict()
    previous_op_key, previous_op = next(
        ((k, op) for k, op in body['operations'].items() if op['phase'] == 'committed'
         and op['parent_pin']['room_id'] == room and op['parent_pin']['logical_jat_id'] == baseline),
        (None, None),
    )
    if previous_op is None:
        raise ValueError('parent baseline is not committed')
    old = body['operations'].get(operation_id)
    if old and old['phase'] == 'aborted':
        raise CompositionAdmissionError(
            'composition-save-aborted',
            'parent operation was aborted; start a new operation ID',
        )
    committed_manifest = (old['manifest_sha256'],) if save_root and old and old['phase'] == 'committed' else ()
    action = 'save-catalog-root' if save_root else 'refresh-parent'
    output = 'jat-' + _slot(namespace, ('parent-save:' if save_root else 'parent-refresh:') + operation_id)
    if old and (old['plan']['expected_parent_logical_jat_id'], old['plan']['parent_logical_jat_id']) != (baseline, output):
        raise ValueError('operation ID already binds another parent refresh')
    if workspace is not None:
        marker_snapshot = context_status(workspace).get('snapshot_id')
        accepted = output if save_root and old and old['phase'] == 'committed' and marker_snapshot == output else baseline
        _verify_parent_workspace(workspace, authority, room, accepted, previous_op, *committed_manifest)
    from .composition_retirement import active_inventory
    latest = active_inventory(envelope)['rooms'].get(room, {}).get('latest')
    if latest != baseline and not (old and old['phase'] == 'committed' and latest == output):
        raise ValueError('parent latest advanced; select its exact baseline')
    prev_record, previous = _descriptor(authority, state, room, baseline, envelope=_review_envelope)
    if not isinstance(pins, dict) or (save_root and workspace is None) or (not save_root and not pins):
        raise ValueError('select at least one exact child pin')
    original_manifest = manifest_for(state, previous_op_key, previous_op['plan_sha256'])
    raw = canonical(original_manifest)
    if hashlib.sha256(raw).hexdigest() != previous_op['manifest_sha256']:
        raise ValueError('saved parent manifest differs from committed history')
    with _store_session(store_factory, envelope['secret'], envelope, shared_store=_shared_store) as store:
        prev_entries = _verify_snapshot_metadata(store, previous, snapshot_inventory=_snapshot_inventory)
        manifest = copy.deepcopy(original_manifest)
        rows = {row['path']: row for row in manifest['children']}
        if not pins.keys() <= rows.keys():
            raise ValueError('refresh cannot add or remap child paths')
        for path, snapshot in sorted(pins.items()):
            portable_path(path)
            _, child = _descriptor(authority, state, rows[path]['room_id'], snapshot)
            if save_root:
                # Catalog Save already verified/saved these child pins; confirm snapshot/tree metadata.
                _verify_snapshot_metadata(store, child, snapshot_inventory=_snapshot_inventory)
            else:
                # Explicit Refresh Catalog Child Pins proves full restorability of each selected pin.
                _proof(store, child, private)
            rows[path]['snapshot_id'] = snapshot
        manifest = validate_manifest(manifest)
        changed = canonical(manifest) != raw
        request = {'action': action, 'namespace': namespace, 'binding': authority.binding,
                   'operation_id': operation_id, 'room_id': room, 'baseline': baseline, 'pins': pins}
        view = None
        fast_root_unchanged = False
        verified_root_content_sha256 = None
        if save_root:
            root_files_only = envelope['request'].get('root_files_only', False)
            prev_body = previous.to_dict()
            prev_ws = prev_body['workspace']
            policy_sha256 = prev_body['capture_policy_sha256']
            workspace = Path(workspace).resolve(strict=True)
            alt_manifests = (manifest,) if committed_manifest else ()
            p_fd, abs_ws, _p_policy, p_scan, p_records, p_paths, p_evidence, p_identity, _raw_m, p_ignore = _inspect_parent_source(
                workspace, original_manifest, policy_sha256, root_files_only, *alt_manifests
            )
            try:
                p_evidence_sha = plan_digest(p_evidence)
                receipt_dir = getattr(authority, 'receipt_dir', None)
                check_paths = p_paths | ({'.josh-roomignore'} if '.josh-roomignore' in p_records else set())
                ignore_paths = {MANIFEST} | ({'.josh-roomignore'} if '.josh-roomignore' not in p_records else set())
                parent_entries_match = _entries_match_source(
                    prev_entries, p_fd, check_paths, p_records, ignore_paths=ignore_paths
                )
                if old is None and parent_entries_match is True:
                    receipt = read_composition_receipt(
                        receipt_dir,
                        abs_ws,
                        binding=authority.binding,
                        namespace=namespace,
                        repository_id=envelope['repository_id'],
                        kind='parent',
                        room_id=room,
                        snapshot_id=baseline,
                        descriptor_sha256=prev_record['ciphertext_sha256'],
                        workspace_snapshot_id=prev_ws['snapshot_id'],
                        tree_id=prev_ws['tree_id'],
                        capture_mode=prev_body['capture_mode'],
                        capture_policy_sha256=policy_sha256,
                        components=prev_body['components'],
                        source_identity=p_identity,
                        source_signature=p_scan.signature,
                        source_records_sha256=p_evidence_sha,
                        manifest_sha256=previous_op['manifest_sha256'],
                        root_files_only=root_files_only,
                    )
                    if receipt is not None:
                        fast_root_unchanged = True
                        verified_root_content_sha256 = receipt['content_sha256']
                        request['content_sha256'] = verified_root_content_sha256
                if not fast_root_unchanged:
                    request['content_sha256'] = _live_parent_content_digest(
                        p_fd, p_paths, p_records, raw, p_ignore
                    )
                    if _records(abs_ws, p_scan.paths, p_fd) != p_records:
                        raise ValueError('Catalog source changed during inspection')
                    verified_root_content_sha256 = request['content_sha256']
                    preflight_req = (
                        _preflight_root.get('request')
                        if isinstance(_preflight_root, dict)
                        else None
                    )
                    if (
                        old is None
                        and preflight_req is not None
                        and preflight_req.get('baseline') == baseline
                        and preflight_req.get('room_id') == room
                        and preflight_req.get('content_sha256') == request['content_sha256']
                    ):
                        changed = changed or bool(_preflight_root.get('changed', True))
                    elif parent_entries_match is False:
                        changed = True
                    else:
                        baseline_content = read_baseline_content_sha256(
                            receipt_dir,
                            abs_ws,
                            binding=authority.binding,
                            namespace=namespace,
                            repository_id=envelope['repository_id'],
                            kind='parent',
                            room_id=room,
                            snapshot_id=baseline,
                            descriptor_sha256=prev_record['ciphertext_sha256'],
                            workspace_snapshot_id=prev_ws['snapshot_id'],
                            tree_id=prev_ws['tree_id'],
                            capture_mode=prev_body['capture_mode'],
                            capture_policy_sha256=policy_sha256,
                            components=prev_body['components'],
                            manifest_sha256=previous_op['manifest_sha256'],
                            root_files_only=root_files_only,
                        )
                        if baseline_content is not None and parent_entries_match is True:
                            changed = changed or request['content_sha256'] != baseline_content
                        else:
                            proof_view = _proof(store, previous, private)
                            if (proof_view / MANIFEST).read_bytes() != raw:
                                raise ValueError('saved parent manifest differs from committed history')
                            changed = changed or request['content_sha256'] != _content_digest(proof_view)
            finally:
                os.close(p_fd)
            if expected_content is not None and request['content_sha256'] != expected_content:
                raise ValueError('Catalog root files changed after approval')
            request['workspace_sha256'] = hashlib.sha256(os.fsencode(workspace)).hexdigest()
        digest = plan_digest(request)
        if approval is None:
            return {'ok': True, 'status': 'approval-required', 'request': request, 'approval_sha256': digest,
                    'changed': changed, 'snapshot_id': output if changed else baseline,
                    'capture_policy_sha256': previous.to_dict()['capture_policy_sha256']}
        if approval != digest:
            raise ValueError('parent refresh approval differs')
        display_name = body['dimension_catalog']['projects'][room]['display_name']
        if not changed and old is None:
            if save_root:
                marker = context_status(workspace)
                if (
                    fast_root_unchanged
                    and marker.get('snapshot_id') == baseline
                    and marker.get('workspace_signature') == scan_workspace_for_status(workspace).signature
                ):
                    return {'ok': True, 'status': 'unchanged', 'snapshot_id': baseline, 'catalog_writes': False,
                            'marker_verified': True}
                _bind_parent_save(
                    workspace, dimension, authority, namespace, room, baseline, display_name,
                    private, original_manifest, policy_sha256, root_files_only, accepted,
                    previous_op, committed_manifest, request['content_sha256'],
                    descriptor=previous, record=prev_record, repository_id=envelope['repository_id'],
                    saved_content_sha256=verified_root_content_sha256,
                    expected_manifest_sha256=previous_op['manifest_sha256'],
                )
            return {'ok': True, 'status': 'unchanged', 'snapshot_id': baseline, 'catalog_writes': False,
                    **({'marker_verified': True} if save_root else {})}
        staged_original_digest = None
        if save_root:
            view = _parent_save_view(workspace, private, original_manifest, policy_sha256, root_files_only,
                                     *((manifest,) if committed_manifest else ()))
            # Bind staged original-manifest bytes to exact approved digest BEFORE any reservation or publication.
            staged_original_digest = _content_digest(view)
            if staged_original_digest != request['content_sha256']:
                raise ValueError('Catalog root files changed after approval')
        else:
            view = _proof(store, previous, private)
            if (view / MANIFEST).read_bytes() != raw:
                raise ValueError('saved parent manifest differs from committed history')
        (view / MANIFEST).write_bytes(canonical(manifest))
        expected_saved_content = _content_digest(view)
        scan = scan_workspace_for_status(view)
        plan = _parent_plan(request, scan.capture_policy_sha256, previous.to_dict()["capture_mode"], output,
                            manifest["children"])
        if old and canonical(old['plan']) != canonical(plan):
            raise ValueError('reserved parent refresh pins differ')
        try:
            if old is None:
                candidate = copy.deepcopy(body)
                candidate['operations'][operation_id] = {'plan': plan, 'plan_sha256': plan_digest(plan), 'phase': 'reserved',
                    'child_pins': {path: {'room_id': row['room_id'], 'logical_jat_id': row['snapshot_id'],
                        'descriptor_sha256': body['dimension_catalog']['projects'][row['room_id']]['snapshots'][row['snapshot_id']]['ciphertext_sha256']}
                        for path, row in rows.items()}, 'parent_pin': None, 'manifest_sha256': None, 'parent_policy_sha256': None}
                candidate['revision'] += 1
                state = state.replace(candidate)
                if before_publish is not None:
                    before_publish()
                envelope, etag = _commit(authority, envelope, etag, state)
            op = state.to_dict()['operations'][operation_id]
            if op['phase'] == 'reserved':
                candidate = state.to_dict()
                candidate['operations'][operation_id]['phase'] = 'children-recorded'
                candidate['revision'] += 1
                state = state.replace(candidate)
                envelope, etag = _commit(authority, envelope, etag, state)
            state = prepare_parent(state, operation_id, plan_digest(plan), policy_sha256=scan.capture_policy_sha256)
            if canonical(state.to_dict()) != canonical(envelope['state']):
                envelope, etag = _commit(authority, envelope, etag, state)
            if state.to_dict()['operations'][operation_id]['phase'] != 'committed':
                slot = {'room_id': room, 'logical_jat_id': output}
                def claim():
                    nonlocal envelope, etag
                    envelope, etag = _claim(authority, envelope, etag, slot)
                descriptor, saved_scan = _capture(view, store, private, slot, dimension,
                    authority.binding['encryption_domain_id'], claim=claim, parent=previous)
                verified = _proof(store, descriptor, private)
                if any(
                    (verified / row['path']).exists() or (verified / row['path']).is_symlink()
                    for row in manifest['children']
                ):
                    raise ValueError('refreshed parent contains child payload')
                if (verified / MANIFEST).read_bytes() != canonical(manifest):
                    raise ValueError('refreshed parent manifest differs')
                if _content_digest(verified) != expected_saved_content:
                    raise ValueError('refreshed parent bytes differ from approved capture')
                ref = authority.put_descriptor(descriptor)
                state = record_parent(state, operation_id, plan_digest(plan), descriptor=descriptor,
                    object_ref=ref, workspace_signature=saved_scan.signature,
                    display_name=state.to_dict()['dimension_catalog']['projects'][room]['display_name'])
                if before_publish is not None:
                    before_publish()
                envelope, etag = _commit(authority, envelope, etag, state)
                committed_descriptor = descriptor
                committed_record = state.to_dict()['dimension_catalog']['projects'][room]['snapshots'][output]
            else:
                committed_record, committed_descriptor = _descriptor(authority, state, room, output)
                if _content_digest(_proof(store, committed_descriptor, private)) != expected_saved_content:
                    raise ValueError('committed parent output differs; preserve history')
        except (CLICancelled, KeyboardInterrupt):
            if not isinstance(authority, IntentWriter):
                with defer_sigterm_cancellation():
                    try:
                        _abort_own_standalone_operation(authority, namespace, operation_id, kind='parent')
                    except (OSError, RuntimeError, ValueError):
                        pass
            raise
        if save_root:
            _bind_parent_save(
                workspace, dimension, authority, namespace, room, output, display_name,
                private, original_manifest, policy_sha256, root_files_only, accepted,
                previous_op, committed_manifest, staged_original_digest,
                canonical(manifest) if canonical(manifest) != raw else None,
                descriptor=committed_descriptor, record=committed_record,
                repository_id=envelope['repository_id'],
                saved_content_sha256=expected_saved_content,
                expected_manifest_sha256=hashlib.sha256(canonical(manifest)).hexdigest(),
            )
        return {'ok': True, 'status': 'saved', 'namespace': namespace, 'room_id': room,
                'snapshot_id': output, 'workspace_modified': save_root, 'previous_parent_snapshot_id': baseline,
                **({'marker_verified': context_status(workspace).get('snapshot_id') == output} if save_root else {})}


def _admit_aggregate_children(workspace, manifest, envelope, operation_id):
    body = envelope["state"]
    children, missing = [], []
    namespace = envelope["namespace"]
    for row in manifest["children"]:
        child_operation = _slot(namespace, operation_id + ":child:" + row["path"])
        pending = body.get("child_updates", {}).get(child_operation)
        split = None
        if pending and pending["phase"] == "committed":
            plan = pending["plan"]
            split = (plan["expected_logical_jat_id"], plan["logical_jat_id"])
        try:
            marker = admit_catalog_child(workspace, row, envelope["binding"], namespace, split)
        except ValueError:
            raise CompositionAdmissionError(
                "composition-child-occupied",
                "A Catalog child folder is occupied, unreadable or has a mismatched Room binding.",
                child=row["path"],
            ) from None
        if marker is None:
            missing.append(row["path"])
        else:
            child_baseline = pending["plan"]["expected_logical_jat_id"] if pending else marker["snapshot_id"]
            children.append((row, child_operation, child_baseline))
    return children, missing


def _pending_save_status(envelope):
    intent = envelope.get("save_intent")
    state = envelope["state"]
    pending_ops = sorted(
        key for key, op in state["operations"].items() if op["phase"] not in ("committed", "aborted")
    )
    pending_updates = sorted(
        key for key, cu in state.get("child_updates", {}).items() if cu["phase"] not in ("committed", "aborted")
    )
    if intent is None:
        if not pending_ops and not pending_updates:
            return {"ok": True, "status": "no-pending-save"}
        return {
            "ok": True, "status": "pending-operation", "intent": None,
            "pending_operations": pending_ops, "pending_child_updates": pending_updates,
        }
    outputs = state.get("child_updates", {})
    claims = envelope["capture_claims"]
    children = []
    for row in intent["children"]:
        update = outputs.get(row["operation_id"], {})
        phase = update.get("phase", "pending" if row["writes_snapshot"] else "retained")
        children.append({
            "path": row["path"], "snapshot_id": row["approved_output"], "status": phase,
            "capture_claimed": row["approved_output"] in claims,
        })
    return {
        "ok": True, "status": "pending-save", "intent": intent,
        "parent_committed": state["operations"].get(intent["operation_id"], {}).get("phase") == "committed",
        "parent_capture_claimed": intent["parent_output"] in claims,
        "children": children,
    }


def inspect_catalog_save(authority, namespace):
    envelope, _, _ = _open(authority, namespace)
    return _pending_save_status(envelope)


def _abort_pending_plan(authority, namespace):
    envelope, etag, _ = _open(authority, namespace)
    if not isinstance(etag, str) or not etag:
        raise ValueError("authenticated namespace is unavailable")
    state = envelope["state"]
    intent = envelope.get("save_intent")
    pending_ops = sorted(
        key for key, op in state["operations"].items() if op["phase"] not in ("committed", "aborted")
    )
    pending_updates = sorted(
        key for key, cu in state.get("child_updates", {}).items() if cu["phase"] not in ("committed", "aborted")
    )
    if intent is None and not pending_ops and not pending_updates:
        return {"ok": True, "status": "no-pending-save", "can_apply": False}, envelope, etag, None
    parent_committed = bool(
        intent is not None and state["operations"].get(intent["operation_id"], {}).get("phase") == "committed"
    )
    action = "finalize-committed-save" if parent_committed else "abort-pending-save"
    candidate = copy.deepcopy(envelope)
    if parent_committed:
        candidate["save_intent"] = None
        candidate["completed_saves"] = {**envelope["completed_saves"], intent["operation_id"]: intent["approval_sha256"]}
    else:
        candidate["format"] = ABORT_FORMAT
        candidate.setdefault("retirements", [])
        candidate.setdefault("completed_saves", {})
        aborted_saves = dict(candidate.get("aborted_saves", {}))
        if intent is not None:
            aborted_saves[intent["operation_id"]] = intent["approval_sha256"]
        candidate["save_intent"] = None
        candidate["aborted_saves"] = aborted_saves
        for oid in pending_ops:
            candidate["state"]["operations"][oid]["phase"] = "aborted"
        for cid in pending_updates:
            candidate["state"]["child_updates"][cid]["phase"] = "aborted"
        if pending_ops or pending_updates:
            candidate["state"]["revision"] += 1
    from .composition_retirement import resolved_capture_claims

    unresolved = sorted(set(candidate.get("capture_claims", {})) - resolved_capture_claims(candidate))
    plan = {
        "format": "composition-abort-plan-v1",
        "action": action,
        "namespace": namespace,
        "binding": envelope["binding"],
        "operation_id": intent["operation_id"] if intent is not None else None,
        "pending_operations": pending_ops,
        "pending_child_updates": pending_updates,
        "authority_etag": etag,
        "authority_sha256": hashlib.sha256(canonical(envelope)).hexdigest(),
    }
    preview = {
        "ok": True,
        "status": "approval-required",
        "can_apply": not unresolved,
        "plan": plan,
        "approval_sha256": hashlib.sha256(canonical(plan)).hexdigest(),
        **({"unresolved_capture_claims": unresolved} if unresolved else {}),
    }
    return preview, envelope, etag, candidate


def preview_abort_pending_save(authority, namespace):
    """Inspect a pending Catalog Save or incomplete reservation and return an exact CAS approval."""
    return _abort_pending_plan(authority, namespace)[0]


def abort_pending_save(authority, namespace, *, approved_plan_sha256):
    """Atomically abort an interrupted Save (or finalize it if its parent already committed)."""
    preview, envelope, etag, candidate = _abort_pending_plan(authority, namespace)
    if preview.get("status") == "no-pending-save":
        return {"ok": True, "status": "no-pending-save", "namespace": namespace}
    if approved_plan_sha256 != preview["approval_sha256"]:
        raise ValueError("abort approval is stale; review a fresh preview")
    if not preview["can_apply"]:
        raise ValueError("pending operation has unresolved capture claims that cannot be aborted automatically")
    observed, observed_etag = authority.read()
    if (observed_etag != preview["plan"]["authority_etag"]
            or hashlib.sha256(canonical(observed)).hexdigest() != preview["plan"]["authority_sha256"]):
        raise ValueError("abort preview is stale; review a fresh preview")
    intent = envelope.get("save_intent")
    if preview["plan"]["action"] == "finalize-committed-save":
        _finish_saved_intent(authority, envelope, etag, intent["operation_id"], intent["approval_sha256"])
        return {
            "ok": True, "status": "finalized", "namespace": namespace,
            "operation_id": intent["operation_id"],
        }
    CompositionSafetyState.from_envelope(candidate)
    authority.put(candidate, etag, intent_id=intent["operation_id"] if intent is not None else None)
    return {
        "ok": True,
        "status": "aborted",
        "namespace": namespace,
        "operation_id": preview["plan"]["operation_id"],
        "aborted_operations": preview["plan"]["pending_operations"],
        "aborted_child_updates": preview["plan"]["pending_child_updates"],
    }


def _abort_or_finalize_own_save(authority, namespace, operation_id, approval):
    """Best-effort atomic cleanup of this caller's own whole-Catalog Save on cancellation."""
    envelope, etag = authority.read()
    if envelope is None or envelope.get("state") is None:
        return
    intent = envelope.get("save_intent")
    if intent is None or (intent.get("operation_id"), intent.get("approval_sha256")) != (operation_id, approval):
        return
    if envelope["state"]["operations"].get(operation_id, {}).get("phase") == "committed":
        _finish_saved_intent(authority, envelope, etag, operation_id, approval)
        return
    preview = preview_abort_pending_save(authority, namespace)
    if preview.get("can_apply") and preview["plan"].get("operation_id") == operation_id:
        abort_pending_save(authority, namespace, approved_plan_sha256=preview["approval_sha256"])


def _abort_own_standalone_operation(authority, namespace, operation_id, *, kind):
    """Best-effort atomic cleanup of a standalone child/parent operation on cancellation."""
    envelope, etag = authority.read()
    if envelope is None or envelope.get("state") is None or envelope.get("save_intent") is not None:
        return
    state = envelope["state"]
    if kind == "child":
        entry = state.get("child_updates", {}).get(operation_id)
        if not entry or entry.get("phase") != "reserved":
            return
    else:
        entry = state["operations"].get(operation_id)
        if not entry or entry.get("phase") in ("committed", "aborted"):
            return
    candidate = copy.deepcopy(envelope)
    candidate["format"] = ABORT_FORMAT
    candidate.setdefault("retirements", [])
    candidate.setdefault("completed_saves", {})
    candidate.setdefault("aborted_saves", {})
    candidate["save_intent"] = None
    if kind == "child":
        candidate["state"]["child_updates"][operation_id]["phase"] = "aborted"
    else:
        candidate["state"]["operations"][operation_id]["phase"] = "aborted"
    candidate["state"]["revision"] += 1
    CompositionSafetyState.from_envelope(candidate)
    authority.put(candidate, etag)


def _start_save(authority, envelope, etag, intent, child_plans, parent_plan):
    previous = envelope.get("save_intent")
    if previous is not None:
        if previous != intent:
            raise CompositionAdmissionError(
                "composition-save-pending",
                "The Catalog no longer matches the interrupted Save. Review recovery before starting a fresh Save.",
            )
        return IntentWriter(authority, intent["operation_id"])
    state = envelope["state"]
    if (any(op["phase"] not in ("committed", "aborted") for op in state["operations"].values())
            or any(op["phase"] not in ("committed", "aborted") for op in state.get("child_updates", {}).values())):
        raise CompositionAdmissionError(
            "composition-save-pending",
            "reconcile the pending namespace operation before saving the Catalog",
        )
    from .composition_retirement import resolved_capture_claims

    if set(envelope["capture_claims"]) - resolved_capture_claims(envelope):
        raise CompositionAdmissionError(
            "composition-save-pending",
            "reconcile the incomplete capture claim before saving the Catalog",
        )
    projected_capacity(envelope, intent, child_plans, parent_plan)
    target_format = ABORT_FORMAT if envelope.get("format") == ABORT_FORMAT else INTENT_FORMAT
    candidate = {
        **envelope, "format": target_format, "save_intent": intent,
        "retirements": envelope.get("retirements", []),
        "completed_saves": envelope.get("completed_saves", {}),
        **({"aborted_saves": envelope.get("aborted_saves", {})} if target_format == ABORT_FORMAT else {}),
    }
    try:
        authority.put(candidate, etag, intent_id=intent["operation_id"])
    except ValueError:
        observed, _ = authority.read()
        if observed is None or observed.get("save_intent") != intent:
            raise ValueError("Catalog Save authority changed before exclusive admission; review again") from None
    return IntentWriter(authority, intent["operation_id"])


def _finish_saved_intent(authority, envelope, etag, operation_id, approval):
    if envelope.get("completed_saves", {}).get(operation_id) == approval:
        return envelope
    intent = envelope.get("save_intent")
    if not intent or (intent["operation_id"], intent["approval_sha256"]) != (operation_id, approval):
        raise ValueError("terminal Catalog Save intent differs from its approved operation")
    writer = IntentWriter(authority, operation_id)
    receipts = {**envelope["completed_saves"], operation_id: approval}
    completed = {**envelope, "save_intent": None, "completed_saves": receipts}
    try:
        writer.put(completed, etag)
    except ValueError:
        observed, _ = authority.read()
        if observed is None or observed.get("completed_saves", {}).get(operation_id) != approval:
            raise
        return observed
    return completed


def _repair_completed_save(authority, envelope, etag, operation, approval, parent_args, runtime, workspace, original):
    operation_id = parent_args[-1]
    baseline = parent_args[-2]
    intent = envelope.get("save_intent")
    if intent is not None and intent["operation_id"] != operation_id:
        raise ValueError("another Catalog Save intent is pending")
    expected = intent["approval_sha256"] if intent else envelope.get("completed_saves", {}).get(operation_id)
    if expected is None:
        raise ValueError("operation ID already belongs to a committed Catalog operation")
    if operation["plan"]["expected_parent_logical_jat_id"] != baseline:
        raise ValueError("committed Catalog Save baseline differs")
    output = operation["parent_pin"]["logical_jat_id"]
    if approval is None:
        return {"ok": True, "status": "approval-required", "approval_sha256": expected,
                "changed": False, "snapshot_id": output, "children_to_update": [],
                "retained_missing_children": []}
    if approval != expected:
        raise ValueError("Catalog Save approval differs from the committed intent")
    if intent is not None:
        # Release the completed publication before inspecting edited local files.
        _finish_saved_intent(authority, envelope, etag, operation_id, approval)
    prior = {row["path"]: row["snapshot_id"] for row in original["children"]}
    pins = {path: pin["logical_jat_id"] for path, pin in operation["child_pins"].items()
            if pin["logical_jat_id"] != prior[path]}
    options = {"workspace": workspace, "save_root": True}
    try:
        preview = refresh_parent(*parent_args, pins, *runtime, **options)
        return refresh_parent(*parent_args, pins, *runtime, approval=preview["approval_sha256"], **options)
    except (OSError, ValueError, RuntimeError):
        raise CompositionAdmissionError(
            "composition-save-local-binding",
            "Catalog recovery point is saved. Local metadata could not be rebound. Preserve local edits.",
        ) from None


def save_catalog_workspace(workspace, dimension, namespace, room, baseline, operation_id,
                           authority, store_factory, private, *, approval=None):
    """Review, reserve capacity, and publish one parent with exact child pins."""
    _identifier(operation_id)
    workspace = Path(workspace)
    envelope, etag, state = _open(authority, namespace)
    require_writer(envelope, operation_id)
    body = state.to_dict()
    if (operation_id in envelope.get("aborted_saves", {})
            or body["operations"].get(operation_id, {}).get("phase") == "aborted"):
        raise CompositionAdmissionError(
            "composition-save-aborted",
            "Catalog Save operation was aborted; start a new operation ID",
        )
    if envelope.get("save_intent") is None:
        if (any(key != operation_id and op["phase"] not in ("committed", "aborted") for key, op in body["operations"].items())
                or any(cu["phase"] not in ("committed", "aborted") for cu in body.get("child_updates", {}).values())):
            raise CompositionAdmissionError(
                "composition-save-pending",
                "reconcile the pending namespace operation before saving the Catalog",
            )
        from .composition_retirement import resolved_capture_claims

        if set(envelope["capture_claims"]) - resolved_capture_claims(envelope):
            raise CompositionAdmissionError(
                "composition-save-pending",
                "reconcile the incomplete capture claim before saving the Catalog",
            )
    origin = next(((key, op) for key, op in body['operations'].items() if op['phase'] == 'committed'
                   and (op['parent_pin']['room_id'], op['parent_pin']['logical_jat_id']) == (room, baseline)), None)
    if origin is None:
        raise ValueError('Catalog baseline is not committed')
    key, original_operation = origin
    manifest = manifest_for(state, key, original_operation['plan_sha256'])
    parent_args = dimension, namespace, room, baseline, operation_id
    runtime = authority, store_factory, private
    committed = body['operations'].get(operation_id)
    if committed is not None and committed["phase"] == "committed":
        return _repair_completed_save(authority, envelope, etag, committed, approval, parent_args, runtime, workspace, manifest)
    candidates, missing = _admit_aggregate_children(workspace, manifest, envelope, operation_id)
    previous = {row['path']: row['snapshot_id'] for row in manifest['children']}
    root_options = {'workspace': workspace, 'save_root': True}
    with store_factory(envelope['secret']) as shared_store:
        _repository(shared_store, envelope)
        snapshot_inventory = {item.snapshot_id: item for item in shared_store.snapshots()}
        shared_kwargs = {'_shared_store': shared_store, '_snapshot_inventory': snapshot_inventory}
        root_preview = refresh_parent(*parent_args, {}, *runtime, _review_envelope=envelope, **root_options, **shared_kwargs)
        content = root_preview['request']['content_sha256']
        workspace_digest = root_preview['request']['workspace_sha256']
        root_approval = plan_digest({'content_sha256': content, 'workspace_sha256': workspace_digest, 'baseline': baseline})
        reviews = []
        for row, child_operation, child_baseline in candidates:
            args = workspace / row['path'], dimension, namespace, row['room_id'], child_baseline, child_operation
            meta = {}
            preview = save_child(*args, *runtime, _preflight_meta=meta, _review_envelope=envelope, **shared_kwargs)
            reviews.append((row, args, preview, meta))
        pins = {row['path']: preview['snapshot_id'] for row, _, preview, _ in reviews
                if preview['snapshot_id'] != previous[row['path']]}
        request = {'action': 'save-catalog', 'binding': authority.binding, 'namespace': namespace,
                   'operation_id': operation_id, 'room_id': room, 'baseline': baseline,
                   'root_approval': root_approval, 'retained_missing_children': missing,
                   'children': [{'path': row['path'], 'approval_sha256': preview['approval_sha256'],
                                 'snapshot_id': preview['snapshot_id']} for row, _, preview, _ in reviews]}
        digest = plan_digest(request)
        changed = root_preview['changed'] or bool(pins)
        output = 'jat-' + _slot(namespace, 'parent-save:' + operation_id) if changed else baseline
        # All descriptors were checked against one authenticated revision. Reject
        # drift before returning a review or using it to start a write.
        current, current_etag = authority.read()
        if current_etag != etag or current != envelope:
            raise CompositionAdmissionError(
                'composition-review-stale', 'The Catalog changed during review. Review the Catalog again.',
            )
        if approval is None:
            return {'ok': True, 'status': 'approval-required', 'approval_sha256': digest,
                    'changed': changed, 'snapshot_id': output, 'children_to_update': list(pins),
                    'retained_missing_children': missing}
        if approval != digest:
            raise ValueError('Catalog Save approval is stale')
        writer = None
        if changed:
            parent_request = {**root_preview["request"], "pins": pins}
            parent_manifest = [{**row, "snapshot_id": pins.get(row["path"], row["snapshot_id"])}
                               for row in manifest["children"]]
            parent_plan = _parent_plan(parent_request, root_preview["capture_policy_sha256"],
                                       original_operation["plan"]["capture_mode"], output, parent_manifest)
            intent = {
                "operation_id": operation_id, "room_id": room, "baseline": baseline, "approval_sha256": digest,
                "root_approval": root_approval, "parent_output": output, "retained_missing_children": missing,
                "parent_plan_sha256": plan_digest(parent_plan),
                "children": [{"path": row["path"], "room_id": row["room_id"], "operation_id": args[-1],
                               "approved_output": preview["snapshot_id"], "approval_sha256": preview["approval_sha256"],
                               "writes_snapshot": preview["changed"]} for row, args, preview, _ in reviews],
            }

        def check_occupancy(*, terminal=False):
            current, _, _ = _open(authority, namespace)
            present, still_missing = _admit_aggregate_children(workspace, manifest, current, operation_id)
            if still_missing != missing or [row["path"] for row, _, _ in present] != [row["path"] for row, _, _, _ in reviews]:
                raise ValueError("Catalog child occupancy changed after approval")
            for _, args, preview, _ in reviews:
                snapshot = context_status(args[0]).get("snapshot_id")
                expected = {preview["snapshot_id"]}
                if not terminal:
                    expected.add(args[-2])
                if snapshot not in expected:
                    raise ValueError("Catalog child marker changed after approval")

        ordered = [(row, args, preview) for row, args, preview, _ in reviews if row['path'] in pins]
        try:
            if changed:
                writer = _start_save(authority, envelope, etag, intent,
                                     {args[-1]: preview["request"]["plan"] for _, args, preview, _ in reviews}, parent_plan)
                runtime = writer, store_factory, private
            check_occupancy()
            for index, (_, args, preview) in enumerate(ordered):
                report_progress('catalog-save', 'Saving child Room', current=index, total=len(ordered))
                if preview['changed']:
                    saved = save_child(
                        *args, *runtime, approval=preview['approval_sha256'],
                        before_publish=check_occupancy, _preflight=preview, **shared_kwargs,
                    )
                    if not saved.get('ok') or not saved.get('marker_verified') or saved['snapshot_id'] != preview['snapshot_id']:
                        raise ValueError('one child recovery point requires reconciliation before publishing the Catalog')
            # A byte-identical rewrite can make the stat marker stale, or a legacy
            # hydrated child may lack a private verification receipt. Rebind/bootstrap
            # against the already verified preflight evidence without publishing a point.
            for row, args, preview, meta in reviews:
                if preview["changed"]:
                    continue
                marker = context_status(args[0])
                plan = preview["request"]["plan"]
                if marker.get("workspace_signature") != plan["source_signature"] or not meta.get("has_receipt"):
                    saved = save_child(
                        *args, *runtime, approval=preview["approval_sha256"],
                        _preflight=preview, **shared_kwargs,
                    )
                    if not saved.get("ok") or not saved.get("marker_verified"):
                        raise ValueError("unchanged child marker could not be rebound")
            if ordered:
                report_progress('catalog-save', 'Saving Catalog parent', current=len(ordered), total=len(ordered))
            check_occupancy(terminal=True)
            parent_approval = plan_digest({**root_preview['request'], 'pins': pins})
            result = refresh_parent(
                *parent_args, pins, *runtime, approval=parent_approval,
                expected_content=content, before_publish=lambda: check_occupancy(terminal=True),
                _preflight_root=root_preview, **root_options, **shared_kwargs,
            )
            if writer is not None and result.get("ok") and result.get("marker_verified"):
                terminal, terminal_etag = authority.read()
                _finish_saved_intent(authority, terminal, terminal_etag, operation_id, approval)
            return {**result, "retained_missing_children": missing}
        except (CLICancelled, KeyboardInterrupt):
            if changed:
                with defer_sigterm_cancellation():
                    try:
                        _abort_or_finalize_own_save(authority, namespace, operation_id, approval)
                    except (OSError, RuntimeError, ValueError):
                        pass
            raise
        except (ValueError, OSError, RuntimeError) as error:
            if writer is None:
                raise
            latest, _ = authority.read()
            pending = _pending_save_status(latest)
            if pending.get("parent_committed") and writer is not None and latest["save_intent"]["operation_id"] == operation_id:
                terminal, terminal_etag = authority.read()
                if terminal.get("save_intent") == pending["intent"]:
                    _finish_saved_intent(authority, terminal, terminal_etag, operation_id, approval)
                pending["status"] = "saved-local-binding-unverified"
            reason = "Catalog Save stopped. Inspect the operation and resume the same operation ID."
            if isinstance(error, CompositionAdmissionError) and error.result["error_code"] == "composition-child-source-changed":
                reason = str(error)
            reported = CompositionAdmissionError("composition-save-pending", reason)
            reported.result.update(pending)
            reported.result.pop("ok", None)
            raise reported from error

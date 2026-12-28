"""Incremental Catalog Save & child Save parity regressions (issue #254).

Uses real pinned Restic 0.19.1 + real age with synthetic data and deterministic
operation/byte-count assertions. No production storage or network access.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_composition_live_tools import DOMAIN, NAMESPACE, SQLiteS3

from josh_room import composition_lifecycle, composition_updates
from josh_room.composition_authority import CompositionAuthority
from josh_room.composition_lifecycle import (
    _composition_cache_directory,
    capture_plan,
    hydrate_composition,
    provider_runtime,
    save_composition,
)
from josh_room.composition_updates import save_catalog_workspace, save_child
from josh_room.config import DimensionConfig
from josh_room.crypto import derive_recipient, generate_identity
from josh_room.restic_store import (
    BackupSummary,
    ResticStore,
    ResticStoreError,
    SnapshotInfo,
)
from josh_room.workspace_state import context_status, local_status

pytest_plugins = ("test_composition_live_tools",)


class CounterProbe:
    """Record exact Restic subprocesses, restores, staging copies, and bytes."""

    def __init__(self, monkeypatch):
        self.reset()
        orig_spawn = ResticStore._spawn
        orig_restore = ResticStore.restore
        orig_backup = ResticStore.backup
        orig_copy = composition_lifecycle._copy_paths

        def wrapped_spawn(store_self, args, *, cwd=None, **kwargs):
            cmd = args[2] if args and args[0] == "-o" and len(args) >= 3 else (args[0] if args else "unknown")
            self.restic_cmds[cmd] += 1
            return orig_spawn(store_self, args, cwd=cwd, **kwargs)

        def wrapped_restore(store_self, snapshot_id, destination):
            self.restore_calls += 1
            result = orig_restore(store_self, snapshot_id, destination)
            for root, _dirs, files in os.walk(destination):
                for name in files:
                    path = Path(root) / name
                    if not path.is_symlink():
                        self.restore_bytes += path.stat().st_size
            return result

        def wrapped_backup(store_self, *args, **kwargs):
            self.backup_calls += 1
            summary = orig_backup(store_self, *args, **kwargs)
            self.backup_data_added += summary.data_added
            return summary

        def wrapped_copy(source, target, paths, *args, **kwargs):
            self.staging_copy_calls += 1
            result = orig_copy(source, target, paths, *args, **kwargs)
            for rel in paths:
                path = Path(target) / rel
                if path.is_file() and not path.is_symlink():
                    self.staging_bytes_copied += path.stat().st_size
            return result

        monkeypatch.setattr(ResticStore, "_spawn", wrapped_spawn)
        monkeypatch.setattr(ResticStore, "restore", wrapped_restore)
        monkeypatch.setattr(ResticStore, "backup", wrapped_backup)
        monkeypatch.setattr(composition_lifecycle, "_copy_paths", wrapped_copy)
        monkeypatch.setattr(composition_updates, "_copy_paths", wrapped_copy)

    def reset(self):
        self.restic_cmds = Counter()
        self.restore_calls = 0
        self.restore_bytes = 0
        self.backup_calls = 0
        self.backup_data_added = 0
        self.staging_copy_calls = 0
        self.staging_bytes_copied = 0


@pytest.fixture
def multi_child_runtime(tmp_path):
    if not all(shutil.which(tool) for tool in ("restic", "age", "age-keygen")):
        pytest.skip("requires actual local Restic and age")
    executable = os.environ.get("JOSH_ROOM_TEST_RESTIC", shutil.which("restic"))
    version = subprocess.run([executable, "version"], capture_output=True, text=True, check=False)
    if version.returncode or version.stdout.split()[:2] != ["restic", "0.19.1"]:
        pytest.skip("requires the repository-pinned Restic 0.19.1; set JOSH_ROOM_TEST_RESTIC")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir(mode=0o700)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(mode=0o700)
    identity = generate_identity(private / "op.age")
    recovery = generate_identity(private / "rec.age")
    material = SimpleNamespace(
        identity=identity,
        recipient=derive_recipient(identity),
        encryption_domain_id=DOMAIN,
        keyset=SimpleNamespace(recovery_recipients=(derive_recipient(recovery),)),
    )
    dimension = DimensionConfig(
        "dimension", "Synthetic", "minio", "https://storage.example.invalid",
        "synthetic-bucket", "synthetic-profile",
        encryption_domain_id=DOMAIN, connection_id="connection",
    )
    transport = SQLiteS3(tmp_path / "objects.sqlite")
    authority = CompositionAuthority(
        SimpleNamespace(client=transport), dimension, NAMESPACE, material, private, receipt_dir=receipt_dir
    )

    def factory(secret):
        pw = private / "password"
        pw.write_text(secret)
        pw.chmod(0o600)
        return ResticStore(
            repository=tmp_path / "comp-repo",
            password_file=pw,
            cache_dir=cache_dir,
            executable=executable,
        )

    source = tmp_path / "source"
    source.mkdir()
    (source / "notes.txt").write_text("parent root note\n")
    for name in ("a", "b", "c", "d"):
        (source / name).mkdir()
        (source / name / "file.txt").write_bytes(f"child {name} original payload\n".encode() * 64)
        (source / name / "extra.bin").write_bytes(os.urandom(16 * 1024))
    # Give child 'a' an executable script and real Git repo, and child 'b' a relative symlink.
    script = source / "a" / "run.sh"
    script.write_text("#!/bin/sh\necho v1\n")
    script.chmod(0o755)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Synthetic",
        "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
        "GIT_COMMITTER_NAME": "Synthetic",
        "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
    }
    subprocess.run(["git", "init", "-q"], cwd=source / "a", env=git_env, check=True)
    subprocess.run(["git", "add", "."], cwd=source / "a", env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=source / "a", env=git_env, check=True)
    initial_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source / "a", text=True).strip()
    os.symlink("file.txt", source / "b" / "link.txt")
    assignments = [
        {"path": ".", "outcome": "local-only"},
        {"path": "notes.txt", "outcome": "parent"},
        {"path": "a", "outcome": "child"},
        {"path": "b", "outcome": "child"},
        {"path": "c", "outcome": "child"},
        {"path": "d", "outcome": "child"},
    ]
    preview = capture_plan(source, dimension, NAMESPACE, "parent", assignments)
    saved = save_composition(source, dimension, NAMESPACE, "parent", assignments, preview["approval_sha256"], authority, factory, private)
    baseline = saved["parent_snapshot_id"]
    root = tmp_path / "entered"
    hydrate_composition(dimension, NAMESPACE, "parent", baseline, root, authority, factory, private)
    children = {}
    # Hydrate a, b, c; leave d unhydrated/missing.
    for name in ("a", "b", "c"):
        children[name] = hydrate_composition(dimension, NAMESPACE, "parent", baseline, root, authority, factory, private, child_path=name)
    yield SimpleNamespace(
        tmp=tmp_path, root=root, baseline=baseline, children=children,
        dimension=dimension, authority=authority, factory=factory,
        private=private, receipt_dir=receipt_dir, cache_dir=cache_dir,
        transport=transport, executable=executable,
        initial_head=initial_head, git_env=git_env,
    )
    transport.db.close()


def test_composition_cache_directory_is_private_and_isolated_by_scope(tmp_path):
    dim_a = DimensionConfig(
        "dim-a", "A", "minio", "https://storage-a.example.invalid", "bucket-a", "prof-a",
        encryption_domain_id=DOMAIN, connection_id="conn-a",
    )
    dim_b = DimensionConfig(
        "dim-b", "B", "minio", "https://storage-b.example.invalid", "bucket-b", "prof-b",
        encryption_domain_id=DOMAIN, connection_id="conn-b",
    )
    ns1 = "1" * 32
    ns2 = "2" * 32
    repo1 = f"s3:https://storage-a.example.invalid/bucket-a/composition/v1/{ns1}/payload-restic-v1"
    repo2 = f"s3:https://storage-a.example.invalid/bucket-a/composition/v1/{ns2}/payload-restic-v1"
    repo_b = f"s3:https://storage-b.example.invalid/bucket-b/composition/v1/{ns1}/payload-restic-v1"
    c1 = _composition_cache_directory(dim_a, DOMAIN, ns1, repo1, cache_root=tmp_path)
    c1_again = _composition_cache_directory(dim_a, DOMAIN, ns1, repo1, cache_root=tmp_path)
    c2 = _composition_cache_directory(dim_a, DOMAIN, ns2, repo2, cache_root=tmp_path)
    c3 = _composition_cache_directory(dim_a, "00000000-0000-4000-8000-000000000002", ns1, repo1, cache_root=tmp_path)
    c4 = _composition_cache_directory(dim_b, DOMAIN, ns1, repo_b, cache_root=tmp_path)
    assert c1 == c1_again
    assert len({c1, c2, c3, c4}) == 4
    for path in (c1, c2, c3, c4):
        assert path.is_dir()
        assert (path.stat().st_mode & 0o077) == 0


def test_provider_runtime_uses_persistent_scoped_cache_and_receipt_dir(tmp_path, monkeypatch):
    from josh_room import room_store_bridge

    instance = tmp_path / "instance"
    instance.mkdir(mode=0o700)
    cache_home = tmp_path / "xdg-cache"
    cache_home.mkdir(mode=0o700)
    config_home = tmp_path / "xdg-config"
    config_home.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(config_home))

    dim = DimensionConfig(
        "dim", "Synthetic", "minio", "https://storage.example.invalid", "bucket", "prof",
        encryption_domain_id=DOMAIN, connection_id="conn",
    )
    material = SimpleNamespace(
        identity=tmp_path / "id.age",
        recipient="age1syntheticop",
        encryption_domain_id=DOMAIN,
        keyset=SimpleNamespace(recovery_recipients=("age1syntheticrec",), binding="minio|https://storage.example.invalid|bucket"),
    )
    observed = []
    monkeypatch.setattr(room_store_bridge, "_resolve_material", lambda d, m, s, **kw: (m, None))
    monkeypatch.setattr(room_store_bridge, "_scope", lambda d, m: DOMAIN)
    monkeypatch.setattr(room_store_bridge, "_create_backend", lambda d, i: SimpleNamespace(client=None))
    monkeypatch.setattr(room_store_bridge, "_provider_environment", lambda d: {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b"})
    monkeypatch.setattr(room_store_bridge, "_verified_restic_executable", lambda **kw: Path("/usr/bin/true"))
    monkeypatch.setattr(room_store_bridge, "_restic_store_factory", lambda **kw: observed.append(kw) or kw)

    for _ in range(2):
        with provider_runtime(instance, dim, material, NAMESPACE) as (authority, factory, private):
            assert authority.receipt_dir == instance / "composition-receipts"
            factory("A" * 43)
            assert observed[-1]["cache_dir"] != private / "cache"
            assert observed[-1]["cache_dir"].is_relative_to(cache_home / "josh-room" / "composition-store")
    assert observed[0]["cache_dir"] == observed[1]["cache_dir"]
    assert observed[0]["cache_dir"].is_dir()


def test_provider_runtime_refuses_cache_inside_workspace_without_creating_directory(tmp_path, monkeypatch):
    """Astra Medium #3: cache containment must fail closed BEFORE creating any directory inside workspace."""
    from josh_room import room_store_bridge

    ws = tmp_path / "workspace"
    ws.mkdir()
    inside_cache = ws / "nested-xdg-cache"
    instance = tmp_path / "instance"
    instance.mkdir(mode=0o700)
    config_home = tmp_path / "xdg-config"
    config_home.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_CACHE_HOME", str(inside_cache))
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(config_home))
    dim = DimensionConfig(
        "dim", "Synthetic", "minio", "https://storage.example.invalid", "bucket", "prof",
        encryption_domain_id=DOMAIN, connection_id="conn",
    )
    material = SimpleNamespace(
        identity=tmp_path / "id.age",
        recipient="age1syntheticop",
        encryption_domain_id=DOMAIN,
        keyset=SimpleNamespace(recovery_recipients=("age1syntheticrec",), binding="minio|https://storage.example.invalid|bucket"),
    )
    monkeypatch.setattr(room_store_bridge, "_resolve_material", lambda d, m, s, **kw: (m, None))
    monkeypatch.setattr(room_store_bridge, "_scope", lambda d, m: DOMAIN)
    monkeypatch.setattr(room_store_bridge, "_create_backend", lambda d, i: SimpleNamespace(client=None))
    with (
        pytest.raises(ValueError, match="outside the capture workspace"),
        provider_runtime(instance, dim, material, NAMESPACE, capture_workspace=ws),
    ):
        pass
    assert not inside_cache.exists()

    # An existing symlink at the final cache directory must be rejected without chmod'ing its target!
    if os.name != "nt":
        outside_cache = tmp_path / "outside-cache"
        target_dir = tmp_path / "symlink-target"
        target_dir.mkdir(mode=0o755)
        os.chmod(target_dir, 0o755)
        repo = f"s3:https://storage.example.invalid/bucket/composition/v1/{NAMESPACE}/payload-restic-v1"
        from josh_room.composition_lifecycle import _composition_cache_directory as _ccd
        expected_dir = _ccd(dim, DOMAIN, NAMESPACE, repo, cache_root=outside_cache)
        expected_dir.rmdir()
        os.symlink(target_dir, expected_dir)
        with pytest.raises((ValueError, room_store_bridge.RoomStoreBridgeError)):
            _ccd(dim, DOMAIN, NAMESPACE, repo, cache_root=outside_cache, capture_workspace=ws)
        assert (target_dir.stat().st_mode & 0o777) == 0o755


def test_go_filemode_decoder_rejects_out_of_range_and_missing_modes(tmp_path):
    """Astra Medium #4: real mode decoder rejects >32-bit, raw POSIX 0o7000, and missing modes so they route to full proof."""
    from josh_room.composition_lifecycle import _directory, _records
    from josh_room.composition_updates import (
        _entries_match_source,
        _go_filemode_to_posix_imode,
    )
    from josh_room.restic_store import SnapshotEntry

    assert _go_filemode_to_posix_imode((1 << 32) | 0o755) is None
    assert _go_filemode_to_posix_imode(-1) is None
    assert _go_filemode_to_posix_imode(0o2755) is None  # raw POSIX special bits
    assert _go_filemode_to_posix_imode((1 << 22) | 0o755) == 0o2755
    assert _go_filemode_to_posix_imode((1 << 23) | 0o755) == 0o4755
    assert _go_filemode_to_posix_imode((1 << 20) | 0o755) == 0o1755

    ws = tmp_path / "mode-ws"
    ws.mkdir()
    f = ws / "app.txt"
    f.write_text("hello\n")
    os.chmod(f, 0o644)
    fd = _directory(ws)
    try:
        recs = _records(ws, ["app.txt"], fd)
        # >32-bit mode -> indeterminate (None), routing to full proof!
        assert _entries_match_source(
            {"app.txt": SnapshotEntry("app.txt", "file", 6, (1 << 32) | 0o644, None)},
            fd, ["app.txt"], recs,
        ) is None
        # Missing mode (None) on ordinary file -> indeterminate (None), routing to full proof!
        assert _entries_match_source(
            {"app.txt": SnapshotEntry("app.txt", "file", 6, None, None)},
            fd, ["app.txt"], recs,
        ) is None
    finally:
        os.close(fd)


@pytest.mark.parametrize("nested_stat", ["matching", "stale", "missing"])
def test_verify_captured_child_bytes_checks_equal_subtree_when_stats_differ(tmp_path, nested_stat):
    import hashlib as _hl

    from josh_room.composition_lifecycle import _directory, _records
    from josh_room.composition_updates import _verify_captured_child_bytes
    from josh_room.restic_store import SnapshotEntry

    ws = tmp_path / "nested-ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "top.txt").write_bytes(b"new-top!\n")
    nested = ws / "sub" / "nested.txt"
    nested.write_bytes(b"old-nest\n")
    old_nested_sha = _hl.sha256(b"old-nest\n").hexdigest()
    os.utime(nested, ns=(1_000_000_000, 1_000_000_000))
    old_nested_st = nested.lstat()
    if nested_stat != "matching":
        nested.write_bytes(b"NEW-nest\n")
        os.utime(nested, ns=(old_nested_st.st_atime_ns, old_nested_st.st_mtime_ns))
        assert nested.stat().st_ctime_ns != old_nested_st.st_ctime_ns
    new_top_sha = _hl.sha256(b"new-top!\n").hexdigest()

    prev_root_id = "1" * 64
    new_root_id = "2" * 64
    stale_sub_id = "3" * 64

    visited = []

    class StaleSubtreeStore:
        def tree_nodes(self, tid):
            visited.append(tid)
            if tid == prev_root_id:
                return {
                    "top.txt": {"name": "top.txt", "type": "file", "size": 9, "content": ["4" * 64]},
                    "sub": {"name": "sub", "type": "dir", "subtree": stale_sub_id},
                }
            if tid == new_root_id:
                return {
                    "top.txt": {"name": "top.txt", "type": "file", "size": 9, "content": [new_top_sha]},
                    "sub": {"name": "sub", "type": "dir", "subtree": stale_sub_id},
                }
            if tid == stale_sub_id:
                return {
                    "nested.txt": {"name": "nested.txt", "type": "file", "size": 9, "content": [old_nested_sha]},
                }
            raise AssertionError(tid)

        def verify_file_blobs(self, blob_ids):
            if blob_ids == [new_top_sha]:
                return 9, new_top_sha
            if blob_ids == [old_nested_sha]:
                return 9, old_nested_sha
            raise AssertionError(blob_ids)

    prev_desc = SimpleNamespace(to_dict=lambda: {"workspace": {"tree_id": prev_root_id}})
    new_desc = SimpleNamespace(to_dict=lambda: {"workspace": {"tree_id": new_root_id}})
    fd = _directory(ws)
    try:
        recs = _records(ws, ["top.txt", "sub", "sub/nested.txt"], fd)
        stale_entries = {
            "top.txt": SnapshotEntry("top.txt", "file", 9, 0o644, None),
            "sub": SnapshotEntry("sub", "dir", None, 0o755, None),
            "sub/nested.txt": SnapshotEntry(
                "sub/nested.txt", "file", 9, 0o644, None,
                inode=old_nested_st.st_ino if nested_stat != "missing" else None,
                mtime_ns=old_nested_st.st_mtime_ns if nested_stat != "missing" else None,
                ctime_ns=old_nested_st.st_ctime_ns if nested_stat != "missing" else None,
            ),
        }
        def verify():
            _verify_captured_child_bytes(
                StaleSubtreeStore(), prev_desc, new_desc, fd, recs,
                {"content_sha256": "a" * 64}, tmp_path,
                baseline_content="b" * 64, post_match=True, new_entries=stale_entries,
            )
        if nested_stat == "matching":
            verify()
            assert visited == [new_root_id, prev_root_id]
        else:
            with pytest.raises(ValueError, match="saved child bytes differ from approved inventory"):
                verify()
            assert stale_sub_id in visited
    finally:
        os.close(fd)


def test_verify_file_blobs_enforces_command_timeout(tmp_path):
    """Astra Medium #4 follow-up: a stalled restic cat blob pipe must time out cleanly."""
    import time as _time

    from josh_room.restic_store import (
        RepositoryInfo,
        ResticStoreError,
        ResticStoreErrorCode,
    )

    pw = tmp_path / "pw"
    pw.write_text("secret\n")
    pw.chmod(0o600)
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    r_fd, w_fd = os.pipe()
    terminated = {"called": False}

    class StalledProc:
        def __init__(self):
            self.stdout = os.fdopen(r_fd, "rb", buffering=0)
            self.stderr = None
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            terminated["called"] = True
            self.returncode = -15

        def kill(self):
            terminated["called"] = True
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode or 0

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self.stdout.close()

    store = ResticStore(
        repository=tmp_path / "repo",
        password_file=pw,
        cache_dir=cache,
        executable="/usr/bin/true",
        command_timeout=0.05,
        terminate_process=lambda p: p.terminate(),
    )
    store._process = lambda args, cwd=None: StalledProc()
    try:
        t0 = _time.monotonic()
        with store:
            store._repository_info = RepositoryInfo("a" * 64, 2)
            with pytest.raises(ResticStoreError) as err:
                store.verify_file_blobs(["a" * 64])
        assert err.value.code == ResticStoreErrorCode.TIMED_OUT
        assert terminated["called"]
        assert (_time.monotonic() - t0) < 2.0
    finally:
        os.close(w_fd)


@pytest.mark.integration
def test_unchanged_multi_child_catalog_save_zero_staging_zero_restore(multi_child_runtime, monkeypatch):
    r = multi_child_runtime
    probe = CounterProbe(monkeypatch)
    args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "noop-multi", r.authority, r.factory, r.private)
    writes_before = r.transport.writes
    env_before, _ = r.authority.read()
    snap_counts_before = {
        room: len(entry["snapshots"])
        for room, entry in env_before["state"]["dimension_catalog"]["projects"].items()
    }

    from unittest.mock import patch

    with patch.object(r.authority, "read", wraps=r.authority.read) as reads:
        plan = save_catalog_workspace(*args)
        assert reads.call_count == 2  # initial revision and final drift check
    assert plan["ok"] and not plan["changed"]
    assert plan["children_to_update"] == []
    assert plan["retained_missing_children"] == ["d"]
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
    assert probe.staging_copy_calls == 0 and probe.staging_bytes_copied == 0
    assert probe.backup_calls == 0
    assert r.transport.writes == writes_before

    envelope, etag = r.authority.read()
    with (
        patch.object(r.authority, "read", side_effect=[(envelope, etag), (envelope, "changed")]),
        pytest.raises(composition_lifecycle.CompositionAdmissionError, match="changed during review"),
    ):
        save_catalog_workspace(*args)
    assert r.transport.writes == writes_before

    probe.reset()
    applied = save_catalog_workspace(*args, approval=plan["approval_sha256"])
    assert applied["ok"] and applied["status"] == "unchanged"
    assert applied["snapshot_id"] == r.baseline
    assert applied["retained_missing_children"] == ["d"]
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
    assert probe.staging_copy_calls == 0 and probe.staging_bytes_copied == 0
    assert probe.backup_calls == 0
    assert r.transport.writes == writes_before
    # Exact child pins remain unchanged, absent child is not hydrated, and no extra recovery points exist.
    for name in ("a", "b", "c"):
        assert context_status(r.root / name)["snapshot_id"] == r.children[name]["snapshot_id"]
    assert not (r.root / "d").exists()
    env_after, _ = r.authority.read()
    snap_counts_after = {
        room: len(entry["snapshots"])
        for room, entry in env_after["state"]["dimension_catalog"]["projects"].items()
    }
    assert snap_counts_after == snap_counts_before

    # Cold Restic cache unchanged fast path: wipe cache dir and verify still zero restores/staging/backups.
    shutil.rmtree(r.cache_dir)
    r.cache_dir.mkdir(mode=0o700)
    probe.reset()
    cold_args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "noop-cold-cache", r.authority, r.factory, r.private)
    cold_plan = save_catalog_workspace(*cold_args)
    assert cold_plan["ok"] and not cold_plan["changed"]
    cold_applied = save_catalog_workspace(*cold_args, approval=cold_plan["approval_sha256"])
    assert cold_applied["ok"] and cold_applied["status"] == "unchanged"
    assert cold_applied["snapshot_id"] == r.baseline
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
    assert probe.staging_copy_calls == 0 and probe.staging_bytes_copied == 0
    assert probe.backup_calls == 0
    assert r.transport.writes == writes_before


@pytest.mark.integration
def test_one_modified_child_updates_only_changed_child_without_restoring_siblings(multi_child_runtime, monkeypatch):
    r = multi_child_runtime
    (r.root / "a/file.txt").write_text("edited child a payload\n")
    (r.root / "a/run.sh").write_text("#!/bin/sh\necho v2\n")
    (r.root / "a/run.sh").chmod(0o755)
    subprocess.run(["git", "add", "file.txt", "run.sh"], cwd=r.root / "a", env=r.git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v2"], cwd=r.root / "a", env=r.git_env, check=True)
    updated_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r.root / "a", text=True).strip()
    assert updated_head != r.initial_head

    probe = CounterProbe(monkeypatch)
    verify_child = composition_updates._verify_captured_child_bytes
    verified_stats = []

    def verify_with_capture_stats(*args, **kwargs):
        entry = kwargs["new_entries"]["file.txt"]
        verified_stats.append((entry.inode, entry.mtime_ns, entry.ctime_ns))
        return verify_child(*args, **kwargs)

    monkeypatch.setattr(composition_updates, "_verify_captured_child_bytes", verify_with_capture_stats)
    args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "one-child-edit", r.authority, r.factory, r.private)
    writes_before = r.transport.writes

    plan = save_catalog_workspace(*args)
    assert plan["changed"] and plan["children_to_update"] == ["a"]
    assert plan["retained_missing_children"] == ["d"]
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
    assert probe.staging_copy_calls == 0 and probe.staging_bytes_copied == 0
    assert probe.backup_calls == 0
    assert r.transport.writes == writes_before

    probe.reset()
    applied = save_catalog_workspace(*args, approval=plan["approval_sha256"])
    assert applied["ok"] and applied["status"] == "saved" and applied["marker_verified"]
    file_stat = (r.root / "a/file.txt").stat()
    assert verified_stats == [(file_stat.st_ino, file_stat.st_mtime_ns, file_stat.st_ctime_ns)]
    assert applied["retained_missing_children"] == ["d"]
    # Zero child restores: only 1 tiny post-capture parent proof restore (~root + manifest, <= 4 KiB).
    assert probe.restore_calls == 1 and probe.restore_bytes <= 4096
    # Only the tiny parent root (notes.txt) is staged for manifest replacement; zero child files staged!
    assert probe.staging_bytes_copied <= 128
    assert probe.backup_calls == 2  # 1 child backup + 1 parent backup
    # Unchanged siblings keep exact original pins; absent child stays absent.
    assert context_status(r.root / "b")["snapshot_id"] == r.children["b"]["snapshot_id"]
    assert context_status(r.root / "c")["snapshot_id"] == r.children["c"]["snapshot_id"]
    assert context_status(r.root / "a")["snapshot_id"] != r.children["a"]["snapshot_id"]
    assert not (r.root / "d").exists()

    # Restore both old and new Catalog points and verify bytes, modes, symlinks, pins, and Git integrity.
    for label, pin, expected_a, expected_head in (
        ("old", r.baseline, "child a original payload\n" * 64, r.initial_head),
        ("new", applied["snapshot_id"], "edited child a payload\n", updated_head),
    ):
        cold = r.tmp / f"verify-{label}"
        hydrate_composition(r.dimension, NAMESPACE, "parent", pin, cold, r.authority, r.factory, r.private)
        ca = hydrate_composition(r.dimension, NAMESPACE, "parent", pin, cold, r.authority, r.factory, r.private, child_path="a")
        cb = hydrate_composition(r.dimension, NAMESPACE, "parent", pin, cold, r.authority, r.factory, r.private, child_path="b")
        assert (cold / "a/file.txt").read_text() == expected_a
        assert ((cold / "a/run.sh").stat().st_mode & 0o777) == 0o755
        assert (cold / "b/link.txt").is_symlink()
        assert os.readlink(cold / "b/link.txt") == "file.txt"
        assert cb["snapshot_id"] == r.children["b"]["snapshot_id"]
        assert not (cold / "d").exists()
        assert (ca["snapshot_id"] == r.children["a"]["snapshot_id"]) == (label == "old")
        subprocess.run(["git", "fsck", "--full"], cwd=cold / "a", check=True, capture_output=True)
        assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cold / "a", text=True).strip() == expected_head
        assert subprocess.check_output(["git", "status", "--short", "--untracked-files=no"], cwd=cold / "a", text=True).strip() == ""


@pytest.mark.integration
def test_parent_only_edit_and_individual_child_save_are_incremental(multi_child_runtime, monkeypatch):
    r = multi_child_runtime
    # 1. Parent-only edit: zero child backups, zero child staging/restores.
    (r.root / "notes.txt").write_text("edited parent root only\n")
    probe = CounterProbe(monkeypatch)
    args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "parent-only", r.authority, r.factory, r.private)
    plan = save_catalog_workspace(*args)
    assert plan["changed"] and plan["children_to_update"] == []
    assert probe.restore_calls == 0 and probe.staging_copy_calls == 0

    probe.reset()
    applied = save_catalog_workspace(*args, approval=plan["approval_sha256"])
    assert applied["status"] == "saved" and applied["marker_verified"]
    assert probe.restore_calls == 1 and probe.restore_bytes <= 4096  # parent proof only; zero child restores
    assert probe.backup_calls == 1  # parent only!
    for name in ("a", "b", "c"):
        assert context_status(r.root / name)["snapshot_id"] == r.children[name]["snapshot_id"]
    assert not (r.root / "d").exists()

    # 2. Individual unchanged child Save: zero copies/restores/writes.
    probe.reset()
    writes = r.transport.writes
    c_args = (r.root / "a", r.dimension, NAMESPACE, r.children["a"]["room_id"], r.children["a"]["snapshot_id"], "indiv-noop", r.authority, r.factory, r.private)
    c_plan = save_child(*c_args)
    assert not c_plan["changed"]
    assert save_child(*c_args, approval=c_plan["approval_sha256"])["status"] == "unchanged"
    assert probe.restore_calls == 0 and probe.staging_copy_calls == 0 and probe.backup_calls == 0
    assert r.transport.writes == writes

    # 3. Individual changed child Save: zero copies/restores, parent & sibling pins unchanged, no implicit hydration.
    (r.root / "a/file.txt").write_text("individual child edit\n")
    probe.reset()
    c_edit_args = (r.root / "a", r.dimension, NAMESPACE, r.children["a"]["room_id"], r.children["a"]["snapshot_id"], "indiv-edit", r.authority, r.factory, r.private)
    ce_plan = save_child(*c_edit_args)
    assert ce_plan["changed"]
    assert probe.restore_calls == 0 and probe.staging_copy_calls == 0
    ce_res = save_child(*c_edit_args, approval=ce_plan["approval_sha256"])
    assert ce_res["status"] == "saved" and not ce_res["parent_refreshed"]
    assert probe.restore_calls == 0 and probe.staging_copy_calls == 0 and probe.backup_calls == 1
    assert context_status(r.root)["snapshot_id"] == applied["snapshot_id"]
    assert context_status(r.root / "b")["snapshot_id"] == r.children["b"]["snapshot_id"]
    assert context_status(r.root / "c")["snapshot_id"] == r.children["c"]["snapshot_id"]
    assert not (r.root / "d").exists()


@pytest.mark.integration
def test_legacy_unreceipted_workspace_fallback_then_fast_path_and_old_point_readable(multi_child_runtime, monkeypatch):
    """Concern (1): legacy un-receipted workspaces have zero plan side effects, bootstrap receipts on apply (both no-op and 1-child edit), and converge to zero-restore fast paths for ALL hydrated children + parent."""
    r = multi_child_runtime
    # Scenario A: All unchanged legacy hydrated children with valid old markers, no receipts, no child_updates.
    for receipt_file in list(r.receipt_dir.glob("*.json")):
        receipt_file.unlink()
    assert list(r.receipt_dir.glob("*.json")) == []
    probe = CounterProbe(monkeypatch)
    writes_before = r.transport.writes
    legacy_args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "legacy-noop", r.authority, r.factory, r.private)
    # Plan must fall back cleanly to prove unchanged AND write zero receipts (no side effects during plan).
    plan = save_catalog_workspace(*legacy_args)
    assert plan["ok"] and not plan["changed"]
    assert probe.restore_calls >= 1
    assert list(r.receipt_dir.glob("*.json")) == []
    assert r.transport.writes == writes_before

    # Apply the no-op Catalog Save: bootstraps missing private receipts for parent + all hydrated siblings
    # without redundant full proof restores or remote writes.
    probe.reset()
    applied = save_catalog_workspace(*legacy_args, approval=plan["approval_sha256"])
    assert applied["ok"] and applied["status"] == "unchanged"
    assert applied["snapshot_id"] == r.baseline
    assert r.transport.writes == writes_before
    # Preflight already proved unchanged -> apply runs one proof pass during re-plan, then bootstraps without extra proofs.
    assert len(list(r.receipt_dir.glob("*.json"))) == 4  # parent + a + b + c

    # Next Catalog Save (new operation_id, plan + apply) must now have ZERO restores, copies, backups, or writes!
    probe.reset()
    next_args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "legacy-noop-2", r.authority, r.factory, r.private)
    next_plan = save_catalog_workspace(*next_args)
    assert next_plan["ok"] and not next_plan["changed"]
    next_applied = save_catalog_workspace(*next_args, approval=next_plan["approval_sha256"])
    assert next_applied["ok"] and next_applied["status"] == "unchanged"
    assert next_applied["snapshot_id"] == r.baseline
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
    assert probe.staging_copy_calls == 0 and probe.staging_bytes_copied == 0
    assert probe.backup_calls == 0
    assert r.transport.writes == writes_before
    for name in ("a", "b", "c"):
        assert context_status(r.root / name)["snapshot_id"] == r.children[name]["snapshot_id"]

    # Scenario B: Legacy upgrade with 1 edited child + unchanged siblings (all receipts removed).
    for receipt_file in list(r.receipt_dir.glob("*.json")):
        receipt_file.unlink()
    (r.root / "c/file.txt").write_text("post-legacy edit\n")
    edit_args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "post-legacy-edit", r.authority, r.factory, r.private)
    e_plan = save_catalog_workspace(*edit_args)
    assert e_plan["changed"] and e_plan["children_to_update"] == ["c"]
    assert list(r.receipt_dir.glob("*.json")) == []  # still zero side effects during plan!
    e_saved = save_catalog_workspace(*edit_args, approval=e_plan["approval_sha256"])
    assert e_saved["status"] == "saved" and e_saved["marker_verified"]
    assert len(list(r.receipt_dir.glob("*.json"))) == 4  # parent + edited c + unchanged siblings a, b!

    # Second no-op Catalog Save across ALL children + parent now takes the zero-restore fast path!
    probe.reset()
    writes_after_edit = r.transport.writes
    fast_args = (r.root, r.dimension, NAMESPACE, "parent", e_saved["snapshot_id"], "post-legacy-fast-all", r.authority, r.factory, r.private)
    f_plan = save_catalog_workspace(*fast_args)
    assert f_plan["ok"] and not f_plan["changed"]
    f_applied = save_catalog_workspace(*fast_args, approval=f_plan["approval_sha256"])
    assert f_applied["ok"] and f_applied["status"] == "unchanged"
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
    assert probe.staging_copy_calls == 0 and probe.staging_bytes_copied == 0
    assert probe.backup_calls == 0
    assert r.transport.writes == writes_after_edit

    # Original pre-legacy recovery point remains cold-restorable and intact.
    cold_old = r.tmp / "verify-legacy-old"
    hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, cold_old, r.authority, r.factory, r.private)
    hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, cold_old, r.authority, r.factory, r.private, child_path="c")
    assert (cold_old / "c/file.txt").read_bytes() == b"child c original payload\n" * 64


@pytest.mark.integration
def test_hydrate_receipt_race_same_size_mutation_detected(multi_child_runtime, monkeypatch):
    """Concern (2): same-size mutation injected after _restore returns and before _record_restored_receipt runs must NEVER be minted as clean."""
    r = multi_child_runtime
    cold = r.tmp / "hydrate-race"
    orig_record = composition_lifecycle._record_restored_receipt

    def mutate_then_record(authority, destination, **kwargs):
        dest = Path(destination)
        target = dest / ("notes.txt" if kwargs.get("kind") == "parent" else "file.txt")
        original = target.read_bytes()
        mutated = (b"Z" if original[:1] != b"Z" else b"Y") + original[1:]
        assert len(mutated) == len(original)
        target.write_bytes(mutated)
        return orig_record(authority, destination, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(composition_lifecycle, "_record_restored_receipt", mutate_then_record)
        hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, cold, r.authority, r.factory, r.private)
        child_a = hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, cold, r.authority, r.factory, r.private, child_path="a")

    # Next Save must detect BOTH the mutated child and the mutated parent root!
    c_plan = save_child(cold / "a", r.dimension, NAMESPACE, child_a["room_id"], child_a["snapshot_id"], "race-child-check", r.authority, r.factory, r.private)
    assert c_plan["changed"] is True
    cat_plan = save_catalog_workspace(cold, r.dimension, NAMESPACE, "parent", r.baseline, "race-cat-check", r.authority, r.factory, r.private)
    assert cat_plan["changed"] is True and cat_plan["children_to_update"] == ["a"]


@pytest.mark.integration
def test_parent_publication_races_block_unapproved_payload_and_falsely_clean_receipt(multi_child_runtime, monkeypatch):
    """Concern (3): root same-size edits between validation/staging, between stage/commit, and during bind must never publish unapproved payloads or mint falsely clean receipts."""
    r = multi_child_runtime
    from josh_room.composition_lifecycle import CompositionAdmissionError

    def same_size_mutate(path: Path, byte: bytes):
        raw = path.read_bytes()
        mutated = byte + raw[1:]
        assert len(mutated) == len(raw) and mutated != raw
        path.write_bytes(mutated)
        return mutated

    # Race 3A: Same-size root edit between approval validation and _parent_save_view staging.
    # Trigger parent publication by editing child a; keep root unchanged at plan time (receipt fast path!).
    (r.root / "a/file.txt").write_text("child edit for race 3A\n")
    args_3a = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "race-3a", r.authority, r.factory, r.private)
    plan_3a = save_catalog_workspace(*args_3a)
    assert plan_3a["changed"] and plan_3a["children_to_update"] == ["a"]
    orig_parent_view = composition_updates._parent_save_view
    orig_notes = (r.root / "notes.txt").read_bytes()

    def mutate_before_stage(ws, *a, **kw):
        same_size_mutate(Path(ws) / "notes.txt", b"Q")
        return orig_parent_view(ws, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(composition_updates, "_parent_save_view", mutate_before_stage)
        with pytest.raises(CompositionAdmissionError):
            save_catalog_workspace(*args_3a, approval=plan_3a["approval_sha256"])
    # Parent must NOT have been reserved or committed with unapproved bytes!
    env_3a, _ = r.authority.read()
    assert "race-3a" not in env_3a["state"]["operations"]
    # Restore original notes & finish cleanly on a fresh workspace for 3B and 3C.
    (r.root / "notes.txt").write_bytes(orig_notes)
    finished_3a = save_catalog_workspace(*args_3a, approval=plan_3a["approval_sha256"])
    assert finished_3a["ok"] and finished_3a["marker_verified"]
    base_3b = finished_3a["snapshot_id"]

    # Race 3B: Same-size root edit between staging and remote parent commit (via before_publish).
    (r.root / "b/file.txt").write_text("child edit for race 3B\n")
    args_3b = (r.root, r.dimension, NAMESPACE, "parent", base_3b, "race-3b", r.authority, r.factory, r.private)
    plan_3b = save_catalog_workspace(*args_3b)
    orig_commit = composition_updates._commit
    mutated_3b = {"done": False}

    def mutate_before_parent_commit(authority, envelope, etag, state):
        op = state.to_dict()["operations"].get("race-3b")
        if op and op.get("phase") == "committed" and not mutated_3b["done"]:
            mutated_3b["done"] = True
            same_size_mutate(r.root / "notes.txt", b"W")
        return orig_commit(authority, envelope, etag, state)

    with monkeypatch.context() as mp:
        mp.setattr(composition_updates, "_commit", mutate_before_parent_commit)
        with pytest.raises(CompositionAdmissionError) as err:
            save_catalog_workspace(*args_3b, approval=plan_3b["approval_sha256"])
        assert err.value.result["status"] == "saved-local-binding-unverified"
    assert mutated_3b["done"]
    # Verify committed parent contains ONLY the approved pre-edit bytes (never unapproved W...)!
    cold_3b = r.tmp / "verify-race-3b"
    hydrate_composition(r.dimension, NAMESPACE, "parent", plan_3b["snapshot_id"], cold_3b, r.authority, r.factory, r.private)
    assert (cold_3b / "notes.txt").read_bytes() == orig_notes
    # Local edit W... is preserved on disk and NO falsely clean receipt was minted for it.
    assert (r.root / "notes.txt").read_bytes().startswith(b"W")
    assert composition_updates.inspect_catalog_save(r.authority, NAMESPACE)["status"] == "no-pending-save"

    # Race 3C: Same-size root edit injected inside _bind_parent_save right during marker write!
    cold_3c = r.tmp / "race-3c-ws"
    hydrate_composition(r.dimension, NAMESPACE, "parent", plan_3b["snapshot_id"], cold_3c, r.authority, r.factory, r.private)
    hydrate_composition(r.dimension, NAMESPACE, "parent", plan_3b["snapshot_id"], cold_3c, r.authority, r.factory, r.private, child_path="c")
    (cold_3c / "notes.txt").write_text("approved edit 3c\n")
    args_3c = (cold_3c, r.dimension, NAMESPACE, "parent", plan_3b["snapshot_id"], "race-3c", r.authority, r.factory, r.private)
    plan_3c = save_catalog_workspace(*args_3c)
    orig_write_marker = composition_updates.write_stat_workspace_marker
    mutated_3c = {"done": False}

    def mutate_during_marker(*m_args, **m_kwargs):
        result = orig_write_marker(*m_args, **m_kwargs)
        if m_kwargs.get("project_id") == "parent" and not mutated_3c["done"]:
            mutated_3c["done"] = True
            same_size_mutate(cold_3c / "notes.txt", b"K")
        return result

    with monkeypatch.context() as mp:
        mp.setattr(composition_updates, "write_stat_workspace_marker", mutate_during_marker)
        with pytest.raises(CompositionAdmissionError) as err:
            save_catalog_workspace(*args_3c, approval=plan_3c["approval_sha256"])
        assert err.value.result["status"] == "saved-local-binding-unverified"
    assert mutated_3c["done"]
    # Even though marker was written before mutation, no falsely clean receipt was minted -> next Save detects K...!
    next_3c = save_catalog_workspace(cold_3c, r.dimension, NAMESPACE, "parent", plan_3c["snapshot_id"], "race-3c-after", r.authority, r.factory, r.private)
    assert next_3c["changed"] is True


@pytest.mark.integration
def test_crash_retry_original_ticket_unchanged_root_edited_child_all_parent_phases(multi_child_runtime, monkeypatch):
    """Verify original-ticket crash recovery after every parent phase (reserved, children-recorded, parent-prepared, put_descriptor, committed-before-bind) on freshly hydrated unchanged root + edited child, even when receipts & cache are wiped before retry."""
    r = multi_child_runtime

    class ProcessLoss(BaseException):
        pass

    phases = ("reserved", "children-recorded", "parent-prepared", "after-put-descriptor", "after-remote-commit")
    current_base = r.baseline
    for idx, phase in enumerate(phases):
        ws = r.tmp / f"crash-{idx}"
        hydrate_composition(r.dimension, NAMESPACE, "parent", current_base, ws, r.authority, r.factory, r.private)
        for child_name in ("a", "b"):
            hydrate_composition(r.dimension, NAMESPACE, "parent", current_base, ws, r.authority, r.factory, r.private, child_path=child_name)
        # Keep parent root UNCHANGED (freshly hydrated with receipt!) and edit child 'a'.
        expected_a = f"crash recovery payload phase {phase}\n"
        (ws / "a/file.txt").write_text(expected_a)
        op_id = f"crash-op-{idx}"
        args = (ws, r.dimension, NAMESPACE, "parent", current_base, op_id, r.authority, r.factory, r.private)

        # Verify approval identity is 100% invariant to receipts and Restic cache!
        plan_warm = save_catalog_workspace(*args)
        assert plan_warm["changed"] and plan_warm["children_to_update"] == ["a"]
        if idx == 0:
            for rf in list(r.receipt_dir.glob("*.json")):
                rf.unlink()
            shutil.rmtree(r.cache_dir)
            r.cache_dir.mkdir(mode=0o700)
            plan_cold = save_catalog_workspace(*args)
            assert plan_cold["approval_sha256"] == plan_warm["approval_sha256"]

        approval = plan_warm["approval_sha256"]
        orig_commit = composition_updates._commit
        orig_put_desc = r.authority.put_descriptor
        orig_bind_parent = composition_updates._bind_parent_save
        tripped = {"done": False}

        with monkeypatch.context() as mp:
            if phase in ("reserved", "children-recorded", "parent-prepared"):
                def crash_after_commit(
                    authority, envelope, etag, state,
                    _target=phase, _orig=orig_commit, _op=op_id, _trip=tripped,
                ):
                    res = _orig(authority, envelope, etag, state)
                    op = state.to_dict()["operations"].get(_op)
                    if op and op.get("phase") == _target and not _trip["done"]:
                        _trip["done"] = True
                        raise ProcessLoss(f"crash after {_target}")
                    return res
                mp.setattr(composition_updates, "_commit", crash_after_commit)
            elif phase == "after-put-descriptor":
                def crash_after_put(descriptor, *p_args, _orig=orig_put_desc, _trip=tripped, **p_kwargs):
                    ref = _orig(descriptor, *p_args, **p_kwargs)
                    if descriptor.to_dict().get("room_id") == "parent" and not _trip["done"]:
                        _trip["done"] = True
                        raise ProcessLoss("crash after parent put_descriptor")
                    return ref
                mp.setattr(r.authority, "put_descriptor", crash_after_put)
            elif phase == "after-remote-commit":
                def crash_before_bind(*b_args, _orig=orig_bind_parent, _trip=tripped, **b_kwargs):
                    if not _trip["done"]:
                        _trip["done"] = True
                        raise ProcessLoss("crash after remote parent commit before local bind")
                    return _orig(*b_args, **b_kwargs)
                mp.setattr(composition_updates, "_bind_parent_save", crash_before_bind)

            with pytest.raises(ProcessLoss):
                save_catalog_workspace(*args, approval=approval)
        assert tripped["done"]

        # Wipe private receipts AND Restic cache before retrying with the EXACT original ticket!
        for rf in list(r.receipt_dir.glob("*.json")):
            rf.unlink()
        shutil.rmtree(r.cache_dir)
        r.cache_dir.mkdir(mode=0o700)

        recovered = save_catalog_workspace(*args, approval=approval)
        assert recovered["ok"] and recovered["marker_verified"]
        assert recovered["snapshot_id"] == plan_warm["snapshot_id"]
        assert composition_updates.inspect_catalog_save(r.authority, NAMESPACE)["status"] == "no-pending-save"

        # Cold restore proves exact output bytes!
        verify_dir = r.tmp / f"verify-crash-{idx}"
        hydrate_composition(r.dimension, NAMESPACE, "parent", recovered["snapshot_id"], verify_dir, r.authority, r.factory, r.private)
        hydrate_composition(r.dimension, NAMESPACE, "parent", recovered["snapshot_id"], verify_dir, r.authority, r.factory, r.private, child_path="a")
        assert (verify_dir / "notes.txt").read_text() == "parent root note\n"
        assert (verify_dir / "a/file.txt").read_text() == expected_a
        current_base = recovered["snapshot_id"]


@pytest.mark.integration
def test_missing_pack_and_corrupt_parent_capture_fail_closed(multi_child_runtime, monkeypatch):
    """Concern (4): explicit Refresh Catalog Child Pins fails closed on real missing/corrupt data packs even with valid snapshot/tree/warm cache; parent post-capture proof rejects wrong same-size captured bytes."""
    r = multi_child_runtime
    # 1. Create a second child 'a' version first (before corrupting/aborting parent ops).
    (r.root / "a/file.txt").write_text("child a second version for pack test\n")
    c_args = (r.root / "a", r.dimension, NAMESPACE, r.children["a"]["room_id"], r.children["a"]["snapshot_id"], "pack-child-v2", r.authority, r.factory, r.private)
    c_plan = save_child(*c_args)
    c_saved = save_child(*c_args, approval=c_plan["approval_sha256"])
    assert c_saved["status"] == "saved"

    # 2. Inject wrong same-size captured bytes in parent post-capture proof -> must fail closed BEFORE publication!
    (r.root / "notes.txt").write_text("parent edit check\n")
    p_args = (r.dimension, NAMESPACE, "parent", r.baseline, "corrupt-parent-bytes", {}, r.authority, r.factory, r.private)
    p_plan = composition_updates.refresh_parent(*p_args, workspace=r.root, save_root=True)
    orig_proof = composition_updates._proof

    def corrupt_parent_proof(store, descriptor, private):
        verified = orig_proof(store, descriptor, private)
        if descriptor.to_dict().get("room_id") == "parent":
            notes = verified / "notes.txt"
            raw = notes.read_bytes()
            notes.write_bytes(b"X" + raw[1:])
        return verified

    with monkeypatch.context() as mp:
        mp.setattr(composition_updates, "_proof", corrupt_parent_proof)
        with pytest.raises(ValueError, match="refreshed parent bytes differ"):
            composition_updates.refresh_parent(
                *p_args, approval=p_plan["approval_sha256"], workspace=r.root, save_root=True
            )
    env_bad, _ = r.authority.read()
    assert env_bad["state"]["operations"]["corrupt-parent-bytes"]["phase"] != "committed"

    # 3. Real missing/corrupt data pack with valid snapshot/tree/warm cache:
    # Warm cache already holds snapshots/trees; now delete all data packs in comp-repo/data!
    repo_data = r.tmp / "comp-repo" / "data"
    pack_files = [p for p in repo_data.rglob("*") if p.is_file()]
    assert pack_files
    for pk in pack_files:
        pk.unlink()
    # Explicit Refresh Catalog Child Pins (save_root=False) MUST fail closed on missing data packs!
    from josh_room.restic_store import ResticStoreError
    from josh_room.room_store_operations import RoomStoreOperationsError

    with pytest.raises((ResticStoreError, RoomStoreOperationsError, ValueError)):
        composition_updates.refresh_parent(
            r.dimension, NAMESPACE, "parent", r.baseline, "explicit-pin-refresh-corrupt",
            {"a": c_saved["snapshot_id"]}, r.authority, r.factory, r.private,
        )
    # Cold hydrate also fails closed on missing data packs.
    with pytest.raises((ResticStoreError, RoomStoreOperationsError, ValueError)):
        hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, r.tmp / "corrupt-hydrate", r.authority, r.factory, r.private)


@pytest.mark.integration
def test_special_posix_mode_bits_unchanged_edit_and_fallback(multi_child_runtime, monkeypatch):
    """Concern (5): setgid/sticky special POSIX mode bits work natively on unchanged + modified child Save, mode changes are detected, and unsupported mode encodings fall back safely to _proof."""
    r = multi_child_runtime
    # Create a fresh child setup with special POSIX mode bits (0o2755 setgid dir, 0o1755 sticky dir, 0o2755 file).
    sgid_dir = r.root / "c" / "shared"
    sgid_dir.mkdir()
    os.chmod(sgid_dir, 0o2755)
    sticky_dir = r.root / "c" / "scratch"
    sticky_dir.mkdir()
    os.chmod(sticky_dir, 0o1755)
    special_file = sgid_dir / "tool.sh"
    special_file.write_text("#!/bin/sh\necho special\n")
    os.chmod(special_file, 0o2755)

    # 1. Save changed child containing special POSIX mode bits -> must succeed cleanly (never fail post-capture!).
    c_args = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], r.children["c"]["snapshot_id"], "special-mode-add", r.authority, r.factory, r.private)
    c_plan = save_child(*c_args)
    assert c_plan["changed"] is True
    c_saved = save_child(*c_args, approval=c_plan["approval_sha256"])
    assert c_saved["ok"] and c_saved["status"] == "saved" and c_saved["marker_verified"]
    pin_v2 = c_saved["snapshot_id"]

    # 2. Subsequent unchanged Save with special mode bits -> zero restores, zero copies!
    probe = CounterProbe(monkeypatch)
    c_noop = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], pin_v2, "special-mode-noop", r.authority, r.factory, r.private)
    n_plan = save_child(*c_noop)
    assert n_plan["ok"] and not n_plan["changed"]
    assert save_child(*c_noop, approval=n_plan["approval_sha256"])["status"] == "unchanged"
    assert probe.restore_calls == 0 and probe.staging_copy_calls == 0 and probe.backup_calls == 0

    # 3. Changing ONLY the special mode bit (0o2755 -> 0o0755) must be detected as changed=True!
    os.chmod(special_file, 0o0755)
    c_mod = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], pin_v2, "special-mode-drop", r.authority, r.factory, r.private)
    assert save_child(*c_mod)["changed"] is True
    os.chmod(special_file, 0o2755)

    # 4. Real decoder fallback: feed >32-bit mode and missing mode through actual store.entries (not mocked comparator)!
    from dataclasses import replace as dc_replace
    orig_entries = ResticStore.entries

    def entries_with_unsupported_mode(store_self, snapshot_id, *, expected_tree_id=None):
        for row in orig_entries(store_self, snapshot_id, expected_tree_id=expected_tree_id):
            if row.path == "file.txt":
                yield dc_replace(row, mode=(1 << 32) | 0o644)
            elif row.path == "extra.bin":
                yield dc_replace(row, mode=None)
            else:
                yield row

    with monkeypatch.context() as mp:
        mp.setattr(ResticStore, "entries", entries_with_unsupported_mode)
        probe.reset()
        fb_plan = save_child(r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], pin_v2, "special-fallback-noop", r.authority, r.factory, r.private)
        assert fb_plan["ok"] and not fb_plan["changed"]
        assert probe.restore_calls == 1
        # Also verify modified child post-capture fallback succeeds cleanly!
        special_file.write_text("#!/bin/sh\necho special v2\n")
        os.chmod(special_file, 0o2755)
        fb_edit = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], pin_v2, "special-fallback-edit", r.authority, r.factory, r.private)
        fe_plan = save_child(*fb_edit)
        assert fe_plan["changed"] is True
        fe_saved = save_child(*fb_edit, approval=fe_plan["approval_sha256"])
        assert fe_saved["ok"] and fe_saved["status"] == "saved"


@pytest.mark.parametrize("kind", ["directories", "chunks"])
def test_large_diff_requires_matching_full_child_proof(tmp_path, monkeypatch, kind):
    old = SimpleNamespace(to_dict=lambda: {"workspace": {"tree_id": "old"}})
    new = SimpleNamespace(to_dict=lambda: {"workspace": {"tree_id": "new"}})
    count = composition_updates._MAX_INCREMENTAL_READS
    nodes = ({str(i): {"type": "dir", "subtree": str(i)} for i in range(count)}
             if kind == "directories" else {"large": {"type": "file", "content": ["a"] * count}})
    trees = {"old": {}, "new": nodes}
    store = SimpleNamespace(tree_nodes=trees.__getitem__, verify_file_blobs=lambda _: pytest.fail("unexpected read"))
    (tmp_path / "payload").write_bytes(b"good")
    plan = {"content_sha256": composition_updates._content_digest(tmp_path)}
    (tmp_path / "payload").write_bytes(b"evil")

    def proof(actual_store, descriptor, private):
        assert actual_store is store and descriptor is new
        return tmp_path

    monkeypatch.setattr(composition_updates, "_proof", proof)
    with pytest.raises(ValueError, match="saved child bytes differ"):
        composition_updates._verify_captured_child_bytes(
            store, old, new, None, {}, plan, tmp_path, baseline_content="baseline",
        )


@pytest.mark.integration
def test_wide_child_save_bounds_restic_reads(multi_child_runtime, monkeypatch):
    r = multi_child_runtime
    child = r.root / "c"
    for i in range(80):
        (child / f"added-{i}").write_text(f"payload {i}")
    pin = r.children["c"]
    args = (child, r.dimension, NAMESPACE, pin["room_id"], pin["snapshot_id"],
            "wide-edit", r.authority, r.factory, r.private)
    plan = save_child(*args)
    probe = CounterProbe(monkeypatch)
    result = save_child(*args, approval=plan["approval_sha256"])
    assert result["status"] == "saved" and not result["parent_refreshed"]
    assert probe.restic_cmds["cat"] <= 32
    assert sum(probe.restic_cmds[cmd] for cmd in ("ls", "room-inspect", "room-append")) == 1
    assert probe.restic_cmds["backup"] + probe.restic_cmds["room-append"] == 1
    assert probe.restore_calls == 1
    assert context_status(r.root)["snapshot_id"] == r.baseline
    assert not (r.root / "d").exists()


@pytest.mark.integration
def test_child_writer_exit_failure_blocks_descriptor_and_resumes_exact_snapshot(multi_child_runtime, monkeypatch):
    r = multi_child_runtime
    child = r.root / "a"
    (child / "file.txt").write_text("edited in the approved source\n")
    pin = r.children["a"]
    operation = "child-writer-exit"
    args = (child, r.dimension, NAMESPACE, pin["room_id"], pin["snapshot_id"], operation,
            r.authority, r.factory, r.private)
    approval = save_child(*args)["approval_sha256"]
    finish = ResticStore.finish_child_capture

    def fail_exit(store):
        session = store._save_session
        if session is not None and session.capture is not None:
            # Lose the real writer after verification, before its final exit.
            assert session.snapshot_id
            session.process.kill()
            with pytest.raises(ResticStoreError) as failure:
                finish(store)
            assert failure.value.exit_code < 0
            assert failure.value.orphan_snapshot_id == session.snapshot_id
        else:
            finish(store)
        raise RuntimeError("synthetic writer exit failure")

    with monkeypatch.context() as mp:
        mp.setattr(ResticStore, "finish_child_capture", fail_exit)
        mp.setattr(r.authority, "put_descriptor", lambda *_: pytest.fail("premature descriptor"))
        with pytest.raises(RuntimeError, match="synthetic writer exit failure"):
            save_child(*args, approval=approval)
    envelope, _ = r.authority.read()
    assert envelope["state"]["child_updates"][operation]["phase"] != "committed"
    assert context_status(child)["snapshot_id"] == pin["snapshot_id"]
    probe = CounterProbe(monkeypatch)
    restore = ResticStore.restore

    def damage_recovery(store, snapshot_id, destination):
        restore(store, snapshot_id, destination)
        recovered = destination / "file.txt"
        if recovered.is_file() and recovered.read_bytes() == (child / "file.txt").read_bytes():
            recovered.write_bytes(b"x" * recovered.stat().st_size)

    with monkeypatch.context() as mp:
        mp.setattr(ResticStore, "restore", damage_recovery)
        mp.setattr(r.authority, "put_descriptor", lambda *_: pytest.fail("unverified recovery"))
        with pytest.raises(ValueError, match="interrupted capture differs"):
            save_child(*args, approval=approval)
    assert probe.backup_calls == 0 and probe.restore_calls >= 1
    assert context_status(child)["snapshot_id"] == pin["snapshot_id"]
    probe.reset()
    result = save_child(*args, approval=approval)
    assert probe.backup_calls == 0 and probe.restore_calls >= 1
    assert result["status"] == "saved" and result["marker_verified"]
    assert context_status(child)["snapshot_id"] == result["snapshot_id"]
    assert context_status(r.root)["snapshot_id"] == r.baseline


@pytest.mark.integration
def test_changed_child_wrong_same_size_captured_bytes_rejected_before_publication(multi_child_runtime, monkeypatch):
    """Astra High #1: a changed child whose captured bytes differ (same size, matching metadata) must be rejected BEFORE put_descriptor."""
    r = multi_child_runtime
    (r.root / "a/file.txt").write_text("approved child edit bytes\n")
    c_args = (r.root / "a", r.dimension, NAMESPACE, r.children["a"]["room_id"], r.children["a"]["snapshot_id"], "wrong-child-bytes", r.authority, r.factory, r.private)
    c_plan = save_child(*c_args)
    assert c_plan["changed"] is True

    # Inject wrong same-size blob SHA-256 on verify_file_blobs (simulating a corrupt/wrong same-size captured file!).
    put_called = {"count": 0}
    orig_put = r.authority.put_descriptor

    def spy_put(*p_args, **p_kwargs):
        put_called["count"] += 1
        return orig_put(*p_args, **p_kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(r.authority, "put_descriptor", spy_put)
        mp.setattr(ResticStore, "verify_file_blobs", lambda self, blob_ids: (26, "0" * 64))
        with pytest.raises(ValueError, match="saved child bytes differ from approved inventory"):
            save_child(*c_args, approval=c_plan["approval_sha256"])
    assert put_called["count"] == 0
    env, _ = r.authority.read()
    assert env["state"]["child_updates"]["wrong-child-bytes"]["phase"] != "committed"


@pytest.mark.integration
def test_parent_binding_preserves_concurrent_local_manifest_edit(multi_child_runtime, monkeypatch):
    """Astra Medium #2: a concurrent local manifest edit between initial verification and os.replace must be preserved and report saved-local-binding-unverified."""
    from josh_room.composition import MANIFEST
    from josh_room.composition_lifecycle import CompositionAdmissionError

    r = multi_child_runtime
    (r.root / "a/file.txt").write_text("edit child to trigger parent manifest replace\n")
    args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "manifest-race-op", r.authority, r.factory, r.private)
    plan = save_catalog_workspace(*args)
    assert plan["changed"] and plan["children_to_update"] == ["a"]

    manifest_path = r.root / MANIFEST
    local_edit_bytes = b'{"local_edit":"preserve-me"}\n'
    orig_fsync = os.fsync
    mutated = {"done": False}

    def edit_manifest_right_before_replace(fd_num):
        result = orig_fsync(fd_num)
        # Trigger inside _bind_parent_save right after temp manifest fsync, immediately before orig_fd + os.replace!
        try:
            fd_target = os.readlink(f"/proc/self/fd/{fd_num}")
        except OSError:
            fd_target = ""
        if ".catalog-manifest-" in fd_target and not mutated["done"]:
            mutated["done"] = True
            manifest_path.write_bytes(local_edit_bytes)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(os, "fsync", edit_manifest_right_before_replace)
        with pytest.raises(CompositionAdmissionError) as err:
            save_catalog_workspace(*args, approval=plan["approval_sha256"])
        assert err.value.result["status"] == "saved-local-binding-unverified"
    assert mutated["done"]
    # Local manifest edit must NOT have been overwritten!
    assert manifest_path.read_bytes() == local_edit_bytes

    # Also verify in-place edit > MAX_BYTES raced directly across os.replace is restored in full without truncation!
    from josh_room.composition_safety import MAX_BYTES

    big_edit = b"{" + (b"x" * (MAX_BYTES + 4096)) + b"}\n"
    ws2 = r.tmp / "manifest-big-race"
    hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, ws2, r.authority, r.factory, r.private)
    # Direct _bind_parent_save check on ws2 for an in-place edit > MAX_BYTES raced across os.replace!
    manifest2 = ws2 / MANIFEST
    orig_manifest_bytes = manifest2.read_bytes()
    orig_manifest_obj = json.loads(orig_manifest_bytes)
    new_manifest_bytes = orig_manifest_bytes + b" "
    orig_replace = os.replace
    raced = {"done": False}

    def race_inplace_across_replace(src, dst):
        if str(dst).endswith(MANIFEST) and not raced["done"]:
            raced["done"] = True
            # Write > MAX_BYTES in-place to the existing manifest inode right BEFORE os.replace!
            with manifest2.open("r+b") as stream:
                stream.write(big_edit)
                stream.flush()
        return orig_replace(src, dst)

    env_now, _ = r.authority.read()
    op_key, prev_op = next(
        (k, op) for k, op in env_now["state"]["operations"].items()
        if op["phase"] == "committed" and op["parent_pin"]["logical_jat_id"] == r.baseline
    )
    assert op_key
    prev_rec = env_now["state"]["dimension_catalog"]["projects"]["parent"]["snapshots"][r.baseline]
    prev_desc = r.authority.descriptor(prev_rec)
    pol_sha = prev_desc.to_dict()["capture_policy_sha256"]
    live_root_sha = composition_updates._content_digest(ws2)
    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", race_inplace_across_replace)
        with pytest.raises(ValueError, match="local manifest changed before binding"):
            composition_updates._bind_parent_save(
                ws2, r.dimension, r.authority, NAMESPACE, "parent", r.baseline, "Catalog",
                r.private, orig_manifest_obj, pol_sha, False, r.baseline, prev_op, (),
                live_root_sha, new_manifest_bytes,
            )
    assert raced["done"]
    assert len(manifest2.read_bytes()) == len(big_edit)
    assert manifest2.read_bytes() == big_edit


@pytest.mark.integration
def test_symlink_target_edit_stale_pin_and_component_change_bypass_fast_path(multi_child_runtime, monkeypatch):
    r = multi_child_runtime

    # 1. Symlink target edit on child b must be detected as changed (never false unchanged).
    link = r.root / "b/link.txt"
    assert link.is_symlink() and os.readlink(link) == "file.txt"
    link.unlink()
    os.symlink("extra.bin", link)
    b_args = (r.root / "b", r.dimension, NAMESPACE, r.children["b"]["room_id"], r.children["b"]["snapshot_id"], "symlink-edit", r.authority, r.factory, r.private)
    assert save_child(*b_args)["changed"] is True
    link.unlink()
    os.symlink("file.txt", link)

    # 2. Stale pin / stale latest on fast path must fail closed even when receipts exist.
    (r.root / "a/file.txt").write_text("advance latest\n")
    a_adv = (r.root / "a", r.dimension, NAMESPACE, r.children["a"]["room_id"], r.children["a"]["snapshot_id"], "advance-a", r.authority, r.factory, r.private)
    adv_plan = save_child(*a_adv)
    adv_res = save_child(*a_adv, approval=adv_plan["approval_sha256"])
    assert adv_res["status"] == "saved"
    # Now try saving again with the OLD (stale) snapshot_id baseline!
    a_stale = (r.root / "a", r.dimension, NAMESPACE, r.children["a"]["room_id"], r.children["a"]["snapshot_id"], "stale-a", r.authority, r.factory, r.private)
    with pytest.raises(ValueError, match="latest|baseline|current"):
        save_child(*a_stale)

    # 3. Component change with unchanged workspace bytes must bypass unchanged fast path and advance pin.
    from josh_room import room_store_bridge
    from josh_room.component_selection import COMPONENTS
    from josh_room.room_store_hauler_runner import _preflight_brew_archive

    class LocalValidator:
        validate_brew_archive = staticmethod(_preflight_brew_archive)

    monkeypatch.setattr(room_store_bridge, "create_managed_hauler_adapter", lambda *a, **kw: LocalValidator())
    monkeypatch.setenv("JOSH_ROOM_JAT_ROOT", str(r.private))
    recipe = r.tmp / "brew-recipe"
    recipe.mkdir()
    (recipe / "Brewfile").write_text('brew "jq"\n')
    modes = dict.fromkeys(COMPONENTS, "omit")
    modes["homebrew_recovery"] = "refresh"
    comp_opts = {"component_selection": {"format_version": 1, "components": modes}, "homebrew_directory": str(recipe)}
    c_comp = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], r.children["c"]["snapshot_id"], "comp-refresh", r.authority, r.factory, r.private)
    comp_plan = save_child(*c_comp, component_options=comp_opts)
    assert comp_plan["changed"] is True
    comp_saved = save_child(*c_comp, component_options=comp_opts, approval=comp_plan["approval_sha256"])
    assert comp_saved["status"] == "saved"
    assert comp_saved["snapshot_id"] != r.children["c"]["snapshot_id"]


@pytest.mark.integration
def test_adversarial_edits_forged_markers_bad_receipts_and_missing_backend_fail_closed(multi_child_runtime, monkeypatch):
    r = multi_child_runtime

    # 1. Same-size edit with preserved mtime (ctime still changes -> must detect!)
    target_file = r.root / "a/file.txt"
    before_bytes = target_file.read_bytes()
    before_stat = target_file.stat()
    mutated = b"X" + before_bytes[1:]
    assert len(mutated) == len(before_bytes)
    target_file.write_bytes(mutated)
    os.utime(target_file, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
    c_args = (r.root / "a", r.dimension, NAMESPACE, r.children["a"]["room_id"], r.children["a"]["snapshot_id"], "same-size", r.authority, r.factory, r.private)
    assert save_child(*c_args)["changed"] is True

    # Restore exact bytes and test forged .josh-room.json marker on child b:
    # Attacker edits b/file.txt AND rewrites b/.josh-room.json with new signature!
    target_file.write_bytes(before_bytes)
    b_file = r.root / "b/file.txt"
    b_file.write_text("tampered content with forged marker\n")
    from josh_room.room_store_operations import scan_workspace_for_status
    forged_scan = scan_workspace_for_status(r.root / "b")
    marker_path = r.root / "b/.josh-room.json"
    marker_data = json.loads(marker_path.read_text())
    marker_data["workspace_signature"] = forged_scan.signature
    marker_path.write_text(json.dumps(marker_data))
    assert local_status(r.root / "b")["state"] == "clean"  # marker claims clean!
    b_args = (r.root / "b", r.dimension, NAMESPACE, r.children["b"]["room_id"], r.children["b"]["snapshot_id"], "forged-marker", r.authority, r.factory, r.private)
    assert save_child(*b_args)["changed"] is True  # private receipt + live scan catch the tamper!

    # 2. Mode change on child c -> detected!
    c_file = r.root / "c/file.txt"
    orig_mode = c_file.stat().st_mode & 0o777
    c_file.chmod(0o755 if orig_mode != 0o755 else 0o600)
    c_check = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], r.children["c"]["snapshot_id"], "mode-change", r.authority, r.factory, r.private)
    assert save_child(*c_check)["changed"] is True
    c_file.chmod(orig_mode)

    # 3. Tampered / world-writable receipt -> falls back cleanly (never trusts unsafe receipt).
    for receipt_file in r.receipt_dir.glob("*.json"):
        receipt_file.chmod(0o666)
    c_fallback = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], r.children["c"]["snapshot_id"], "unsafe-receipt-fallback", r.authority, r.factory, r.private)
    probe = CounterProbe(monkeypatch)
    res = save_child(*c_fallback)
    assert not res["changed"]
    assert probe.restore_calls == 1  # proved via full fallback because unsafe receipt was rejected!

    # 4. Replaced workspace directory (new inode) -> bypasses stat fast path and hashes full live bytes!
    c_dir = r.root / "c"
    c_backup = r.tmp / "c-copy"
    shutil.copytree(c_dir, c_backup)
    shutil.rmtree(c_dir)
    shutil.move(str(c_backup), str(c_dir))
    for receipt_file in r.receipt_dir.glob("*.json"):
        receipt_file.chmod(0o600)
    digest_calls = {"count": 0}
    orig_live_digest = composition_updates._live_content_digest

    def spy_live_digest(*d_args, **d_kwargs):
        digest_calls["count"] += 1
        return orig_live_digest(*d_args, **d_kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(composition_updates, "_live_content_digest", spy_live_digest)
        assert not save_child(*c_fallback)["changed"]
        assert digest_calls["count"] == 1  # inode mismatch bypassed stat fast-path and hashed live bytes!
        # Same-size mutation inside the replaced directory is immediately caught!
        c_file_path = c_dir / "file.txt"
        raw_c = c_file_path.read_bytes()
        c_file_path.write_bytes(b"Q" + raw_c[1:])
        assert save_child(*c_fallback)["changed"] is True
        c_file_path.write_bytes(raw_c)

    # 5. Missing/corrupt backend snapshot -> fails closed even when receipt & cache exist!
    orig_snapshot = ResticStore.snapshot
    monkeypatch.setattr(
        ResticStore, "snapshot",
        lambda store_self, sid: SnapshotInfo(sid, "0" * 64, None, "2026-01-01T00:00:00Z", (".",)),
    )
    with pytest.raises(ValueError, match="tree differs"):
        save_child(*c_fallback)
    monkeypatch.setattr(ResticStore, "snapshot", orig_snapshot)


def test_capture_handles_restic_noop_null_snapshot_id_safely(tmp_path, monkeypatch):
    """_capture must never blindly call store.snapshot(None) if a backend returns snapshot_id=None."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "f.txt").write_text("hello\n")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    from josh_room.logical_jat import LogicalJat
    from josh_room.restic_store import RepositoryInfo, SnapshotEntry
    from josh_room.workspace_policy import load_capture_policy

    policy = load_capture_policy(ws)
    parent_snap = "a" * 64
    parent_tree = "b" * 64
    repo_id = "c" * 64
    parent_desc = LogicalJat.from_dict({
        "format_version": 1, "payload_kind": "room-store-v1", "logical_jat_id": "jat-parent",
        "dimension_id": "dim", "encryption_domain_id": DOMAIN, "room_id": "child",
        "created_at": "2026-01-01T00:00:00Z", "capture_policy_sha256": policy.sha256,
        "capture_mode": policy.capture_mode,
        "workspace": {
            "engine": "restic", "repository_id": repo_id, "repository_format": 2,
            "snapshot_id": parent_snap, "tree_id": parent_tree, "source_path": ".",
            "logical_bytes": 6, "data_added": 0, "data_added_packed": 0,
        },
        "components": {"rcc_environment": None, "homebrew_recovery": None, "hauler_content": None},
        "source": {}, "producer": {"josh_room_version": "1.0.4", "restic_version": "0.19.1", "source_platform": "linux-x64", "restore_platforms": ["linux-x64"]},
    })

    class FakeNoopStore:
        _repository_info = RepositoryInfo(repo_id, 2)
        repository_info = _repository_info

        def snapshots(self, **_kw):
            return ()

        def backup(self, *_a, **_kw):
            return BackupSummary(None, 0, 0, 1, 0, 0, 6, 0, force_scan=False, effective_parent_id=parent_snap)

        def snapshot(self, sid):
            assert sid == parent_snap, "must never call snapshot(None)"
            return SnapshotInfo(parent_snap, parent_tree, None, "2026-01-01T00:00:00Z", (".",))

        def entries(self, sid, *, expected_tree_id=None):
            return [SnapshotEntry(".", "dir", None, 0o755, None), SnapshotEntry("f.txt", "file", 6, 0o644, None)]

    dim = DimensionConfig("dim", "D", "minio", "https://example.invalid", "b", "p", encryption_domain_id=DOMAIN)
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_VERSION", "1.0.4")
    desc, _scan = composition_lifecycle._capture(
        ws, FakeNoopStore(), private, {"room_id": "child", "logical_jat_id": "jat-next"},
        dim, DOMAIN, claim=lambda: None, parent=parent_desc,
    )
    assert desc.to_dict()["workspace"]["snapshot_id"] == parent_snap
    assert desc.to_dict()["workspace"]["tree_id"] == parent_tree


@pytest.mark.integration
def test_catalog_save_keeps_branch_and_refuses_unsaved_linked_work(multi_child_runtime, monkeypatch):
    from josh_room.workspace_state import local_status

    r = multi_child_runtime
    monkeypatch.setenv("HOME", str(r.tmp))
    repo = r.root / "a"
    linked = r.tmp / ".t3/worktrees/repo/feature"
    subprocess.run(["git", "worktree", "add", "-qb", "feature", linked], cwd=repo, check=True)
    args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "linked-save", r.authority, r.factory, r.private)
    writes = r.transport.writes
    (linked / "unfinished").write_text("local only")
    with pytest.raises(composition_updates.CompositionAdmissionError) as failure:
        save_catalog_workspace(*args)
    assert failure.value.result["error_code"] == "composition-worktree-dirty"
    assert r.transport.writes == writes
    subprocess.run(["git", "add", "unfinished"], cwd=linked, check=True)
    subprocess.run(["git", "commit", "-qm", "local branch"], cwd=linked, env=r.git_env, check=True)
    (repo / "file.txt").write_text("main edit")
    plan = save_catalog_workspace(*args)
    assert plan["children_to_update"] == ["a"]
    applied = save_catalog_workspace(*args, approval=plan["approval_sha256"])
    assert local_status(repo)["state"] == "clean"
    cold = r.tmp / "cold-linked"
    restore = (r.dimension, NAMESPACE, "parent", applied["snapshot_id"], cold, r.authority, r.factory, r.private)
    hydrate_composition(*restore)
    hydrate_composition(*restore, child_path="a")
    assert (cold / "a/file.txt").read_text() == "main edit"
    assert not (cold / "a/.git/worktrees").exists()
    assert subprocess.check_output(["git", "show", "feature:unfinished"], cwd=cold / "a") == b"local only"
    subprocess.run(["git", "fsck", "--full"], cwd=cold / "a", check=True)
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=linked) == b""

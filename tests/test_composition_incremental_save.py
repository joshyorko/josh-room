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
from josh_room.restic_store import BackupSummary, ResticStore, SnapshotInfo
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

        def wrapped_spawn(store_self, args, *, cwd=None):
            cmd = args[2] if args and args[0] == "-o" and len(args) >= 3 else (args[0] if args else "unknown")
            self.restic_cmds[cmd] += 1
            return orig_spawn(store_self, args, cwd=cwd)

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

    plan = save_catalog_workspace(*args)
    assert plan["ok"] and not plan["changed"]
    assert plan["children_to_update"] == []
    assert plan["retained_missing_children"] == ["d"]
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
    assert probe.staging_copy_calls == 0 and probe.staging_bytes_copied == 0
    assert probe.backup_calls == 0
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
    assert applied["retained_missing_children"] == ["d"]
    assert probe.restore_calls == 0 and probe.restore_bytes == 0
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
    assert probe.restore_calls == 0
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
    r = multi_child_runtime
    # Simulate a legacy pre-PR hydrated workspace with zero private verification receipts.
    for receipt_file in list(r.receipt_dir.glob("*.json")):
        receipt_file.unlink()
    probe = CounterProbe(monkeypatch)
    legacy_args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "legacy-fallback", r.authority, r.factory, r.private)
    # First unchanged inspection must fall back cleanly to verified baseline restore.
    plan = save_catalog_workspace(*legacy_args)
    assert plan["ok"] and not plan["changed"]
    assert probe.restore_calls >= 1

    # Edit child c and save through the normal incremental write path, which records fresh private receipts.
    (r.root / "c/file.txt").write_text("post-legacy edit\n")
    edit_args = (r.root, r.dimension, NAMESPACE, "parent", r.baseline, "post-legacy-edit", r.authority, r.factory, r.private)
    e_plan = save_catalog_workspace(*edit_args)
    assert e_plan["changed"] and e_plan["children_to_update"] == ["c"]
    e_saved = save_catalog_workspace(*edit_args, approval=e_plan["approval_sha256"])
    assert e_saved["status"] == "saved" and e_saved["marker_verified"]

    # Subsequent unchanged Save for child c and parent now takes the zero-restore fast path!
    # (Re-hydrate siblings or verify child c directly after its receipt was written.)
    probe.reset()
    c_new_pin = context_status(r.root / "c")["snapshot_id"]
    c_fast = (r.root / "c", r.dimension, NAMESPACE, r.children["c"]["room_id"], c_new_pin, "post-legacy-fast", r.authority, r.factory, r.private)
    c_plan = save_child(*c_fast)
    assert c_plan["ok"] and not c_plan["changed"]
    assert save_child(*c_fast, approval=c_plan["approval_sha256"])["status"] == "unchanged"
    assert probe.restore_calls == 0 and probe.staging_copy_calls == 0 and probe.backup_calls == 0

    # Original pre-legacy recovery point remains cold-restorable and intact.
    cold_old = r.tmp / "verify-legacy-old"
    hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, cold_old, r.authority, r.factory, r.private)
    hydrate_composition(r.dimension, NAMESPACE, "parent", r.baseline, cold_old, r.authority, r.factory, r.private, child_path="c")
    assert (cold_old / "c/file.txt").read_bytes() == b"child c original payload\n" * 64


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

    # 4. Replaced workspace directory (new inode) -> falls back to full verification.
    c_dir = r.root / "c"
    c_backup = r.tmp / "c-copy"
    shutil.copytree(c_dir, c_backup)
    shutil.rmtree(c_dir)
    shutil.move(str(c_backup), str(c_dir))
    for receipt_file in r.receipt_dir.glob("*.json"):
        receipt_file.chmod(0o600)
    probe.reset()
    assert not save_child(*c_fallback)["changed"]
    assert probe.restore_calls == 1  # inode mismatch forced fallback!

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

"""Container-only synthetic enrollment and read-only/restore postconditions.

Run with the installed controller's managed environment. No credentials leave
this process/keyring and no real provider or inherited host configuration exists.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from josh_room import keyring
from josh_room.config import save_private_config

ROOT = Path("/pilot")
DIMENSION = "pilot-synthetic"
PERFORMANCE = os.environ.get("PILOT_PERF_MODE")


def cli(*args):
    result = subprocess.run([sys.executable, "-m", "josh_room", *args, "--json"], capture_output=True, text=True, timeout=180)
    if result.returncode:
        try:
            failure = json.loads(result.stdout)
        except ValueError:
            failure = {}
        codes = [value for field in ("error", "error_code", "stage") if isinstance(value := failure.get(field), str)
                 and re.fullmatch(r"[a-z0-9-]{1,64}", value)] if isinstance(failure, dict) else []
        raise RuntimeError(f"Fixture CLI failed: {'/'.join(args[:2])} (exit {result.returncode}, {', '.join(codes)})")
    return json.loads(result.stdout)


def git_state(root):
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return [subprocess.check_output(["git", "-C", str(root), *probe], text=True, env=environment)
            for probe in [("rev-parse", "HEAD"), ("ls-files", "--stage"), ("status", "--porcelain=v1")]]


def enroll():
    assert hashlib.sha256((ROOT / "minio").read_bytes()).hexdigest() == "7c5bd8512c6e966455b1d198209358b2d191c77a83ab377c4073281065fb855f"
    assert keyring.backend_status().available
    access, secret = "fixture" + secrets.token_hex(10), secrets.token_hex(24)
    environment = {**os.environ, "MINIO_ROOT_USER": access, "MINIO_ROOT_PASSWORD": secret, "MINIO_BROWSER": "off"}
    audit = None
    data = ROOT / "minio-data"
    if PERFORMANCE:
        from performance_fixture import Audit, SEED, copy_sealed
        if PERFORMANCE == "clone":
            copy_sealed(SEED / "minio-data", data)
        audit = Audit()
        environment.update(MINIO_AUDIT_WEBHOOK_ENABLE_FIXTURE="on",
                           MINIO_AUDIT_WEBHOOK_ENDPOINT_FIXTURE=f"http://127.0.0.1:{audit.server.server_port}")
    log = (ROOT / "minio.log").open("wb")
    def start_minio():
        return subprocess.Popen([str(ROOT / "minio"), "server", str(data), "--address", "127.0.0.1:19400",
                                "--console-address", "127.0.0.1:19401", "--quiet"], env=environment, stdout=log, stderr=log)
    def ready():
        for _ in range(100):
            try:
                with urllib.request.urlopen("http://127.0.0.1:19400/minio/health/ready", timeout=1) as reply:
                    if reply.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("Synthetic MinIO readiness")

    service = start_minio()
    recovery = ROOT / "keyring-runtime/recovery.identity"
    try:
        ready()
        keyring.store("pilot-synthetic-profile", {"access-key-id": access, "secret-access-key": secret})
        del access, secret
        save_private_config({"default_dimension": DIMENSION, "default_backend": "minio", "connections": {
            "pilot-synthetic-connection": {"provider": "minio", "endpoint": "http://127.0.0.1:19400", "credential_profile": "pilot-synthetic-profile", "region": "us-east-1", "path_style": True}},
            "dimensions": {DIMENSION: {"provider": "minio", "connection": "pilot-synthetic-connection", "bucket": DIMENSION, "display_name": "Synthetic Catalog Pilot"}}})
        if PERFORMANCE == "clone":
            status = cli("encryption", "status", "--dimension", DIMENSION)
        else:
            cli("provider", "bucket", "create", "--connection", "pilot-synthetic-connection", "--bucket", DIMENSION)
            fd = os.open(recovery, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                subprocess.run(["age-keygen"], stdout=stream, stderr=subprocess.DEVNULL, check=True)
            status = cli("encryption", "initialize", "--dimension", DIMENSION, "--recovery-handoff", str(recovery))
        (ROOT / "source-before.json").write_text(json.dumps({"git": git_state(ROOT / "workspace/a"),
            "readme_sha256": hashlib.sha256((ROOT / "workspace/a/README.md").read_bytes()).hexdigest()}))
        (ROOT / "provider-ready.json").write_text(json.dumps({"ok": True, "provider": "loopback-minio", "keyring": "private-native-secret-service", "encryption_domain_id": status["encryption_domain_id"]}))
        while not (ROOT / "stop-provider").exists():
            request = ROOT / "seal-provider"
            if PERFORMANCE == "seed" and request.exists():
                request.unlink()
                service.terminate()
                service.wait(timeout=10)
                copy_sealed(data, SEED / "minio-data")
                service = start_minio()
                ready()
                (ROOT / "sealed-provider").touch()
            time.sleep(0.5)
    finally:
        recovery.unlink(missing_ok=True)
        service.terminate()
        service.wait(timeout=10)
        log.close()
        if audit:
            audit.close()


def cold_restore(*, seeded=False):
    point = json.loads((ROOT / ("fixture-split_seed.json" if seeded else "ui-recovery-receipt.json")).read_text())
    assert point["dimension_id"] == DIMENSION
    parent, snapshot, namespace = point["parent_room_id"], point["parent_snapshot_id"], point["namespace"]
    assert parent == "catalog-" + namespace
    destination = ROOT / "cold/parent"
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    assert not destination.exists()
    cli("composition", "restore-parent", "--dimension", DIMENSION, "--namespace", namespace, "--parent-room", parent,
        "--parent-snapshot", snapshot, "--destination", str(destination))
    assert not (destination / "a").exists() and not (destination / "projects/a").exists()
    if seeded:
        assert (ROOT / "workspace/b").is_dir() and not os.path.lexists(destination / "b")
    children = cli("composition", "parent-children", "--dimension", DIMENSION, "--namespace", namespace,
        "--parent-room", parent, "--parent-snapshot", snapshot, "--workspace", str(destination))["children"]
    assert len(children) == 1 and children[0]["path"] in {"a", "projects/a"}
    receipt = {"ok": True, "parent_snapshot": snapshot, "namespace": namespace, "parent_room": parent,
               "child_snapshot": children[0]["snapshot_id"], "child_path": children[0]["path"], "cold_children_absent": True,
               "fixture_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               "boundary": "normal managed CLI cold parent restore; child awaits installed UI"}
    (ROOT / "cold-receipt.json").write_text(json.dumps(receipt))
    if seeded:
        receipt["setup"] = "managed synthetic split seed"
        (ROOT / "fixture-child_baseline.json").write_text(json.dumps(receipt))
    print(json.dumps(receipt))


def verify_child():
    receipt = json.loads((ROOT / "cold-receipt.json").read_text())
    baseline = json.loads((ROOT / "source-before.json").read_text())
    child = ROOT / "cold/parent" / receipt["child_path"]
    assert hashlib.sha256((child / "README.md").read_bytes()).hexdigest() == baseline["readme_sha256"]
    assert git_state(child) == baseline["git"]
    assert hashlib.sha256((ROOT / "workspace/a/README.md").read_bytes()).hexdigest() == baseline["readme_sha256"]
    assert git_state(ROOT / "workspace/a") == baseline["git"]
    sibling = ROOT / "cold/parent/b"
    assert not os.path.lexists(ROOT / "cold/parent/projects/b")
    if receipt.get("setup") or receipt["child_path"] == "projects/a":
        assert not os.path.lexists(sibling)
    else:
        assert (sibling / "README.md").read_bytes() == b"Synthetic project b\n"
    marker = json.loads((child / ".josh-room.json").read_text())
    assert marker["snapshot_id"] == receipt["child_snapshot"]
    subprocess.run(["git", "-C", str(child), "fsck", "--full"], capture_output=True, check=True)
    linked = ROOT / "home/.t3/worktrees/a/topic"
    if linked.exists():
        assert not os.path.lexists(child / ".git/worktrees")
        assert git_state(linked) == baseline["git"]
        for branch in ("topic", "stale"):
            assert (ROOT / "workspace/a/.git/worktrees" / branch / "gitdir").is_file()
            assert subprocess.check_output(["git", "-C", child, "rev-parse", branch], text=True) == baseline["git"][0]
        receipt["worktree_branches_verified"] = True
    receipt.update(child_pin_verified=True, child_bytes_verified=True, git_identity_verified=True,
                   source_readme_and_git_unchanged=True, readme_sha256=baseline["readme_sha256"], sibling_absent=not sibling.exists())
    (ROOT / "hydration-receipt.json").write_text(json.dumps(receipt))
    print(json.dumps(receipt))


def verify_saved_child():
    """Restore the committed Save into a new destination independently of the marker."""
    from josh_room.auth import resolve_encryption_material
    from josh_room.cli import _scoped_encryption_material
    from josh_room.composition_lifecycle import provider_runtime
    from josh_room.composition_updates import resolve_catalog_snapshot
    from josh_room.config import persisted_config, resolve_dimension
    from josh_room.room_store_bridge import _create_backend

    receipt = json.loads((ROOT / "hydration-receipt.json").read_bytes())
    baseline = json.loads((ROOT / "source-before.json").read_bytes())
    assert receipt["child_pin_verified"] and receipt["child_path"] in {"a", "projects/a"}
    parent = ROOT / "cold/parent"
    child = parent / receipt["child_path"]
    marker = json.loads((child / ".josh-room.json").read_bytes())
    snapshot = marker["snapshot_id"]
    namespace = receipt["namespace"]
    assert snapshot != receipt["child_snapshot"] and marker["composition_namespace"] == namespace
    assert json.loads((parent / ".josh-room.json").read_bytes())["snapshot_id"] == receipt["parent_snapshot"]
    children = cli("composition", "parent-children", "--dimension", DIMENSION, "--namespace", namespace,
                   "--parent-room", receipt["parent_room"], "--parent-snapshot", receipt["parent_snapshot"],
                   "--workspace", str(parent))["children"]
    assert len(children) == 1 and children[0]["snapshot_id"] == receipt["child_snapshot"]
    assert children[0]["room_id"] == marker["project_id"]
    instance = Path(os.environ["JOSH_ROOM_INSTANCE"])
    dimension = resolve_dimension(persisted_config(), DIMENSION)
    assert dimension.provider == "minio" and dimension.endpoint == "http://127.0.0.1:19400"
    backend = _create_backend(dimension, instance)
    destination = ROOT / "cold/verified-save"
    assert not os.path.lexists(destination)

    def resolve(identity):
        return resolve_encryption_material(dimension, backend, allow_initialize=False, identity_path=identity)

    with _scoped_encryption_material(instance, resolve) as material:
        with provider_runtime(instance, dimension, material, namespace) as (authority, factory, _private):
            envelope, _, _, descriptor = resolve_catalog_snapshot(namespace, marker["project_id"], snapshot, authority)
            workspace = descriptor.to_dict()["workspace"]
            with factory(envelope["secret"]) as store:
                assert store.open_existing().repository_id == envelope["repository_id"]
                assert store.snapshot(workspace["snapshot_id"]).tree_id == workspace["tree_id"]
                store.restore(workspace["snapshot_id"], destination)
    source = ROOT / "workspace/a"
    assert git_state(source) == baseline["git"]
    assert hashlib.sha256((source / "README.md").read_bytes()).hexdigest() == baseline["readme_sha256"]
    expected = (source / "README.md").read_bytes() + b"Room draft durability control\n"
    assert (destination / "README.md").read_bytes() == (child / "README.md").read_bytes() == expected
    assert git_state(destination) == git_state(child)
    assert git_state(destination)[:2] == baseline["git"][:2]
    subprocess.run(["git", "-C", str(destination), "fsck", "--full"], capture_output=True, check=True)
    assert not (parent / "b").exists() and not (parent / "projects/b").exists()
    result = {"child_snapshot": snapshot, "prior_snapshot": receipt["child_snapshot"], "restored": True,
              "readme_sha256": hashlib.sha256(expected).hexdigest(), "git_fsck": True, "git_state_matches": True,
              "parent_pin_unchanged": True, "source_unchanged": True, "sibling_absent": True}
    (ROOT / "fixture-child_verify.json").write_text(json.dumps(result))


def publish_draft_fixture(scope, *, performance=False):
    """Seed fixed synthetic inputs. This receipt does not qualify UI Save."""
    if scope == "ordinary":
        from josh_room.auth import resolve_encryption_material
        from josh_room.cli import _scoped_encryption_material
        from josh_room.config import persisted_config, resolve_dimension
        from josh_room.room_store_bridge import _create_backend, save_room_store
        instance = ROOT / "perf-seed-state" if performance else Path(os.environ["JOSH_ROOM_INSTANCE"])
        dimension = resolve_dimension(persisted_config(), DIMENSION)
        assert dimension.provider == "minio" and dimension.endpoint == "http://127.0.0.1:19400"
        backend = _create_backend(dimension, instance)
        def resolve(identity):
            return resolve_encryption_material(dimension, backend, allow_initialize=False, identity_path=identity)
        with _scoped_encryption_material(instance, resolve) as material:
            saved = save_room_store(instance, dimension, "synthetic-draft-ordinary", ROOT / "workspace/a", material,
                                    components=[], display_name="Synthetic Draft Ordinary")
        receipt = {field: saved[field] for field in ("dimension_id", "project_id", "snapshot_id")}
    else:
        namespace = "c" * 32 if scope == "catalog" else "d" * 32
        name = "Synthetic Zero Catalog" if scope == "catalog" else "Synthetic Split Catalog"
        arguments = ["--workspace", str(ROOT / "workspace"), "--namespace", namespace, "--dimension", DIMENSION,
                     "--parent-room", "catalog-" + namespace, "--parent-name", name,
                     "--preserve-content", "--assign", ".=parent"]
        if scope == "split":
            # The hydration and Save checks require b to stay in the source.
            assert (ROOT / "workspace/b").is_dir()
            arguments.extend(["--assign", "a=child", "--assign", "b=local-only"])
        plan = cli("composition", "capture-plan", *arguments)
        assert plan["local_only_acknowledgement_required"] == (scope == "split")
        acknowledgement = ["--ack-local-only"] if scope == "split" else []
        saved = cli("composition", "save", *arguments, *acknowledgement, "--approve", plan["approval_sha256"])
        receipt = {"dimension_id": DIMENSION, **{field: saved[field] for field in ("namespace", "parent_room_id", "parent_snapshot_id")}}
        (ROOT / "fixture-catalog-publication.json").write_text(json.dumps(receipt))
    (ROOT / f"fixture-{scope}_seed.json").write_text(json.dumps({**receipt, "publication": "managed synthetic fixture"}))
    return receipt


def seed_performance():
    from performance_fixture import SEED, prepare_payload
    content = prepare_payload()
    receipt = {**publish_draft_fixture("ordinary", performance=True), **content}
    (ROOT / "seal-provider").touch()
    for _ in range(120):
        if (ROOT / "sealed-provider").exists():
            break
        time.sleep(.25)
    else:
        raise TimeoutError("Synthetic provider seed did not seal")
    payload = json.dumps(receipt)
    (SEED / "seed.json").write_text(payload)
    (ROOT / "fixture-perf_seed.json").write_text(payload)


if __name__ == "__main__":
    try:
        mode = sys.argv[1]
        operations = {"enroll": enroll, "cold_restore": cold_restore, "verify_child": verify_child,
                      "child_baseline": lambda: cold_restore(seeded=True), "child_verify": verify_saved_child}
        if mode in operations:
            operations[mode]()
        elif mode in {"ordinary_seed", "catalog_seed", "split_seed"}:
            publish_draft_fixture(mode.removesuffix("_seed"))
        elif mode == "perf_seed" and PERFORMANCE == "seed":
            seed_performance()
        elif mode.startswith("perf_") and PERFORMANCE:
            from performance_fixture import evidence
            evidence(mode)
        else:
            from draft_fixture import evidence
            evidence(mode)
    except Exception as error:
        (ROOT / "fixture-failure.json").write_text(json.dumps({"ok": False, "stage": sys.argv[1], "type": type(error).__name__, "diagnostic": str(error)[:200]}))
        raise

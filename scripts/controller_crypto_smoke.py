#!/usr/bin/env python3
"""Prove managed age encryption and decryption through the controller runtime."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from josh_room.crypto import _managed_executable, decrypt_file, encrypt_file
from josh_room.private_paths import protect_private_file
from josh_room.restic_store import (
    ChildCapture,
    RepositoryInfo,
    ResticStore,
    ResticStoreError,
)


def _restic_reader_smoke(root: Path, payload: bytes) -> None:
    """Exercise the admitted artifact's actual reader against a disposable repository."""
    prefix = Path(sys.prefix)
    if not (prefix / "josh-room-restic-reader.json").is_file():
        if os.environ.get("JOSH_ROOM_VERIFY_RESTIC_READER") == "1":
            raise RuntimeError("artifact is missing its pinned Restic reader")
        return
    windows = sys.platform == "win32"
    tool = prefix / ("Scripts/josh-room-restic.exe" if windows else "bin/josh-room-restic")
    repository = root / "repository"
    password = root / "synthetic-password"
    password.write_text("controller test fixture\n", encoding="ascii")
    protect_private_file(password)
    workspace = root / "source"
    workspace.mkdir()
    (workspace / "ordinary.txt").write_bytes(payload)
    (workspace / "directory").mkdir()

    def run(*args):
        return subprocess.check_output([
            str(tool), "--repo", str(repository), "--password-file", str(password), "--no-cache", *args,
        ], cwd=workspace, timeout=45)

    run("init", "--repository-version", "2")
    run("backup", ".")
    config = json.loads(run("cat", "config"))
    point, = json.loads(run("snapshots", "--json"))
    expected = RepositoryInfo(config["id"], config["version"])
    with ResticStore(repository=repository, cache_dir=root / "cache", password_file=password) as store:
        store.bind_exact_reader(expected)
        snapshot, tree = point["id"], point["tree"]
        if store.read_snapshot_file(snapshot, tree, "/ordinary.txt", max_bytes=len(payload)) != payload:
            raise RuntimeError("artifact Restic reader returned unexpected bytes")
        for target, tree_id, limit in (
            ("/directory", tree, len(payload)), ("/ordinary.txt", tree, len(payload) - 1),
            ("/ordinary.txt", "0" * 64, len(payload)),
        ):
            try:
                store.read_snapshot_file(snapshot, tree_id, target, max_bytes=limit)
            except ResticStoreError:
                continue
            raise RuntimeError("artifact Restic reader admitted an invalid recovery request")

    with ResticStore(repository=repository, cache_dir=root / "cache", password_file=password, executable=str(tool)) as store:
        if store.open_for_save(expected.repository_id) != expected or store._save_session is None:
            raise RuntimeError("artifact did not open its bound Save reader")
        if store.snapshot(snapshot).tree_id != tree or store.snapshots(tags=("missing",)):
            raise RuntimeError("artifact Save reader returned unexpected snapshot metadata")
        paths = {entry.path for entry in store.entries(snapshot, expected_tree_id=tree)}
        if "ordinary.txt" not in paths or "directory" not in paths:
            raise RuntimeError("artifact Save reader returned incomplete inventory")
        blobs = store.tree_nodes(tree)["ordinary.txt"]["content"]
        if store.verify_file_blobs(blobs) != (len(payload), hashlib.sha256(payload).hexdigest()):
            raise RuntimeError("artifact Save reader returned unexpected bytes")

    for repo_id, request in (
        ("0" * 64, b"config\n"),
        (expected.repository_id, b"snapshot latest\n"),
        (expected.repository_id, b"backup excludes-" + b"d" * 32 + b"\n"),
    ):
        refused = subprocess.run(
            [str(tool), "--repo", str(repository), "--password-file", str(password), "--no-cache",
             "room-inspect", repo_id],
            input=request, capture_output=True, timeout=45, check=False,
        )
        if not refused.returncode or refused.stdout:
            raise RuntimeError("artifact Save reader admitted an unbound request")

    if sys.platform == "linux":
        private = root / "capture"
        private.mkdir(mode=0o700)
        exclusions = private / ("excludes-" + "d" * 32)
        exclusions.write_text("local-only.txt\n")
        (workspace / "local-only.txt").write_text("excluded")
        changed = payload + b"-edited"
        (workspace / "ordinary.txt").write_bytes(changed)
        binding = ChildCapture(workspace.resolve(), private.resolve(), snapshot, "composition:jat-" + "a" * 32)
        with ResticStore(repository=repository, cache_dir=root / "cache", password_file=password, executable=str(tool)) as store:
            store.open_for_save(expected.repository_id, capture=binding)
            if store._save_session is None or store._save_session.capture != binding:
                raise RuntimeError("artifact did not bind its child capture session")
            if store.snapshot(snapshot).tree_id != tree or store.snapshots(tags=(binding.tag,)):
                raise RuntimeError("artifact child capture found unexpected history")
            saved = store.backup(workspace, parent=snapshot, excludes=exclusions,
                                 tags=(binding.tag,), skip_if_unchanged=False)
            point = store.snapshot(saved.snapshot_id)
            nodes = store.tree_nodes(point.tree_id)
            if point.parent_snapshot_id != snapshot or "local-only.txt" in nodes:
                raise RuntimeError("artifact child capture lost its lineage or exclusions")
            if store.verify_file_blobs(nodes["ordinary.txt"]["content"]) != (len(changed), hashlib.sha256(changed).hexdigest()):
                raise RuntimeError("artifact child capture returned unexpected bytes")
            store.finish_child_capture()
        if run("dump", saved.snapshot_id, "/ordinary.txt") != changed:
            raise RuntimeError("artifact could not recover the committed child in a fresh process")


def _recipient(keygen: Path, identity: Path) -> str:
    created = subprocess.run(
        [str(keygen), "-o", str(identity)],
        capture_output=True,
        text=True,
        check=False,
    )
    if created.returncode:
        raise RuntimeError(f"age-keygen failed: {created.stderr.strip()}")
    identity.chmod(0o600)
    derived = subprocess.run(
        [str(keygen), "-y", str(identity)],
        capture_output=True,
        text=True,
        check=False,
    )
    if derived.returncode or not derived.stdout.strip().startswith("age1"):
        raise RuntimeError(f"age-keygen recipient derivation failed: {derived.stderr.strip()}")
    return derived.stdout.strip()


def _startup_smoke() -> None:
    from josh_room.controller_startup import use_managed_bytecode

    use_managed_bytecode()
    import boto3

    from josh_room import cli, composition_updates

    for module in (cli, composition_updates):
        if Path(module.__file__).resolve().parent != Path(os.environ["JOSH_ROOM_CONTROLLER_ROOT"]).resolve() / "josh_room":
            raise RuntimeError("controller did not load from the installed extension")
    loader = boto3.__loader__
    if type(loader).__name__ != "CheckedSource":
        raise RuntimeError("shared environment did not select prepared imports")
    loader.get_data(boto3.__cached__)  # Require an entry for this exact source.


def main() -> int:
    if os.environ.get("JOSH_ROOM_VERIFY_STARTUP") == "1":
        _startup_smoke()
    age = _managed_executable("age")
    keygen = _managed_executable("age-keygen")
    payload = b"josh-room-controller-managed-age-smoke\n"
    with tempfile.TemporaryDirectory(prefix="josh-room-controller-crypto-") as directory:
        root = Path(directory)
        identity_one = root / "identity-one.txt"
        identity_two = root / "identity-two.txt"
        recipients = [_recipient(keygen, identity_one), _recipient(keygen, identity_two)]
        source = root / "source.bin"
        encrypted = root / "source.bin.age"
        decrypted = root / "decrypted.bin"
        source.write_bytes(payload)
        encrypt_file(source, recipients, encrypted)
        size, digest = decrypt_file(encrypted, [identity_one], decrypted)
        if decrypted.read_bytes() != payload or size != len(payload) or digest != hashlib.sha256(payload).hexdigest():
            raise RuntimeError("managed age round trip did not preserve the controller payload")
        _restic_reader_smoke(root, payload)
    print(json.dumps({"age": str(age), "age_keygen": str(keygen), "ok": True}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

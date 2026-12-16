from __future__ import annotations

import bz2
import copy
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from synthetic_identity import synthetic_identity

from josh_room import auth, crypto, keyring
from josh_room import room_store_bridge as bridge
from josh_room.catalog import Catalog
from josh_room.encryption_domain import EncryptionKeyset, EncryptionMaterial
from josh_room.git_worktree_repair import StaleWorktreeRecord, proposal_digest
from josh_room.local_store import ObjectRef
from josh_room.private_paths import protect_private_directory
from josh_room.restic_store import RepositoryInfo, ResticStore
from josh_room.room_store_operations import WorkspaceValidationError
from josh_room.workspace_init import initialize_workspace


def _load_copied_room_store_bridge():
    path = (
        Path(__file__).parents[1]
        / "vscode-extension/runtime/controller/josh_room/room_store_bridge.py"
    )
    name = "josh_room._copied_room_store_bridge_test"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cold_restic_runtime(tmp_path, monkeypatch):
    """Exercise the real installer with a checksum-pinned synthetic release."""
    if bridge._runtime_platform() != "linux-x64":
        pytest.skip("synthetic executable fixture requires Linux")
    binary = b"#!/bin/sh\nprintf 'restic 0.19.1\\n'\n"
    archive = bz2.compress(binary)
    asset = "restic_0.19.1_linux_amd64.bz2"
    url = f"https://github.com/restic/restic/releases/download/v0.19.1/{asset}"
    manifest = tmp_path / "synthetic-restic-manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1,
        "version": "0.19.1",
        "repository_format": 2,
        "platforms": {"linux-x64": {
            "asset": asset,
            "url": url,
            "sha256": hashlib.sha256(archive).hexdigest(),
            "size": len(archive),
            "binary": "restic",
        }},
    }), encoding="utf-8")
    installer = Path(__file__).parents[1] / "scripts/install_restic.py"
    monkeypatch.setattr(bridge, "_managed_runtime_assets", lambda: (manifest, installer))
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("JOSH_ROOM_RESTIC_EXE", raising=False)
    monkeypatch.delenv("JOSH_ROOM_RESTIC_RUNTIME", raising=False)
    downloads = []

    class ReleaseResponse(io.BytesIO):
        def geturl(self):
            return url

    def download(request, **_kwargs):
        assert request.full_url == url
        downloads.append(url)
        return ReleaseResponse(archive)

    monkeypatch.setattr(urllib.request, "urlopen", download)
    executable = tmp_path / "josh-room-runtime/restic/0.19.1/linux-x64/restic"
    assert not (tmp_path / "josh-room-runtime").exists()
    return SimpleNamespace(executable=executable, binary=binary, downloads=downloads)


def test_cold_preview_prepares_pinned_restic_and_warm_retry_stays_read_only(
    tmp_path, monkeypatch, cold_restic_runtime
):
    domain_id = str(uuid.uuid4())
    dimension = bridge.DimensionConfig(
        dimension_id="minio-main",
        display_name="Synthetic MinIO",
        provider="minio",
        endpoint="https://minio.example.test:9443",
        bucket="synthetic-room-store",
        credential_profile="synthetic-profile",
        encryption_domain_id=domain_id,
    )
    recipient = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq"
    keyset = EncryptionKeyset.create(
        "minio", dimension.endpoint, dimension.bucket,
        synthetic_identity("operational"), recipient,
        ["age1qgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpquuzgag"],
        encryption_domain_id=domain_id,
    )
    monkeypatch.setattr(crypto, "derive_recipient", lambda _identity: recipient)
    material = EncryptionMaterial(keyset, tmp_path / "synthetic.age")
    backend = FakeS3(keyset, dimension)
    initial_control = copy.deepcopy(backend.control)
    monkeypatch.setattr(bridge, "_create_backend", lambda *_args: backend)
    monkeypatch.setattr(bridge, "_provider_environment", lambda _dimension: {})
    monkeypatch.setattr(bridge, "_cache_directory", lambda _dimension: tmp_path / "cache")
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_VERSION", "0.1.27")
    monkeypatch.delenv("ROBOCORP_HOME", raising=False)
    monkeypatch.setattr(
        auth, "ensure_room_store_keyset",
        lambda *_args: pytest.fail("preview must not create keysets"),
    )
    monkeypatch.setattr(
        auth, "bind_room_store_repository",
        lambda *_args, **_kwargs: pytest.fail("preview must not bind repositories"),
    )
    monkeypatch.setattr(
        bridge, "_restic_store_factory",
        lambda **_kwargs: pytest.fail("first preview must not initialize a repository"),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("first capture\n", encoding="utf-8")

    for _attempt in range(2):
        preview = bridge.preview_room_store(
            tmp_path / "instance", dimension, "room-synthetic", workspace, material,
            components=[],
        )
        assert preview["ok"] is True
        assert preview["scanned_bytes"] == len(b"first capture\n")
        assert preview["current_entry_count"] == 1
        assert preview["previous_entry_count"] == 0
        assert preview["deleted_paths"] == []
        assert cold_restic_runtime.executable.read_bytes() == cold_restic_runtime.binary
        marker = cold_restic_runtime.executable.with_name("restic.sha256")
        assert marker.read_text().strip() == hashlib.sha256(cold_restic_runtime.binary).hexdigest()
        assert len(cold_restic_runtime.downloads) == 1
        assert backend.control == initial_control
        assert backend.catalog is None and backend.objects == {}
        assert all(call[0] == "read_catalog" for call in backend.calls)


def test_copied_controller_uses_extension_version_without_dist_metadata(monkeypatch):
    copied = _load_copied_room_store_bridge()
    monkeypatch.setattr(
        copied,
        "version",
        lambda _name: (_ for _ in ()).throw(copied.PackageNotFoundError("josh-room")),
    )
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_VERSION", "0.1.26")

    assert Path(copied.__file__) == (
        Path(__file__).parents[1]
        / "vscode-extension/runtime/controller/josh_room/room_store_bridge.py"
    )
    assert copied._room_version() == "0.1.26"


@pytest.mark.parametrize("value", ["latest", "0.1.26\n"])
def test_extension_version_handoff_rejects_invalid_version(monkeypatch, value):
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_VERSION", value)

    with pytest.raises(bridge.RoomStoreBridgeError) as error:
        bridge._room_version()

    assert error.value.code == "runtime-version-invalid"


def test_standalone_cli_keeps_installed_distribution_version(monkeypatch):
    monkeypatch.delenv("JOSH_ROOM_EXTENSION_VERSION", raising=False)
    monkeypatch.setattr(bridge, "version", lambda name: "0.1.26" if name == "josh-room" else "")

    assert bridge._room_version() == "0.1.26"


class FakeS3:
    def __init__(self, keyset: EncryptionKeyset, dimension):
        self.config = SimpleNamespace(
            endpoint=dimension.endpoint,
            bucket=dimension.bucket,
            catalog_key=dimension.catalog_key,
            dimension_id=dimension.dimension_id,
            verify_tls=dimension.option("verify_tls", True),
            ca_bundle=dimension.option("ca_bundle"),
        )
        self.control = {auth.KEYSET_CONTROL_KEY: keyset.to_json()}
        self.control_etag = '"control-1"'
        self.catalog = None
        self.catalog_etag = None
        self.objects = {}
        self.calls = []

    def read_control(self, key, _max_bytes):
        self.calls.append(("read_control", key))
        body = self.control.get(key)
        return body, self.control_etag if body is not None else None

    def replace_control(self, key, body, expected_etag):
        self.calls.append(("replace_control", key, expected_etag))
        if expected_etag != self.control_etag:
            raise RuntimeError("synthetic control conflict")
        self.control[key] = body.encode() if isinstance(body, str) else body
        self.control_etag = (
            f'"control-{int(self.control_etag.split("-")[1].strip(chr(34))) + 1}"'
        )
        return self.control_etag

    def read_catalog(self):
        self.calls.append(("read_catalog",))
        return self.catalog, self.catalog_etag

    def conditional_catalog_put(self, body, expected_etag):
        self.calls.append(("conditional_catalog_put", expected_etag))
        if expected_etag != self.catalog_etag:
            from josh_room.r2 import R2Conflict

            raise R2Conflict("synthetic catalog conflict")
        self.catalog = bytes(body)
        self.catalog_etag = f'"catalog-{len([call for call in self.calls if call[0] == "conditional_catalog_put"])}"'
        return self.catalog_etag

    def put_file(self, key, path):
        self.calls.append(("put_file", key))
        body = Path(path).read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        if key != f"objects/sha256/{digest}":
            raise ValueError("object key mismatch")
        if key in self.objects and self.objects[key] != body:
            raise ValueError("immutable object conflict")
        self.objects[key] = body
        return ObjectRef(key, digest, len(body))

    def download_file(self, key, destination, expected_digest, expected_size):
        self.calls.append(("download_file", key))
        body = self.objects[key]
        if (
            len(body) != expected_size
            or hashlib.sha256(body).hexdigest() != expected_digest
        ):
            raise ValueError("synthetic object integrity failure")
        Path(destination).write_bytes(body)


def _age_identity(tmp_path: Path, name: str) -> tuple[Path, str, str]:
    executable = crypto._managed_executable("age-keygen")
    completed = subprocess.run([str(executable)], capture_output=True, check=True)
    identity = tmp_path / name
    identity.write_bytes(completed.stdout)
    identity.chmod(0o600)
    identity_value = next(
        line
        for line in completed.stdout.decode().splitlines()
        if line.startswith("AGE-SECRET-KEY-")
    )
    return identity, identity_value, crypto.derive_recipient(identity)


def _fixture(tmp_path: Path, monkeypatch):
    operational_identity, operational_secret, operational_recipient = _age_identity(
        tmp_path, "operational.age"
    )
    recovery_identity, _recovery_secret, recovery_recipient = _age_identity(
        tmp_path, "recovery.age"
    )
    domain_id = str(uuid.uuid4())
    endpoint = "https://minio.example.test:9443"
    bucket = "synthetic-room-store"
    dimension = bridge.DimensionConfig(
        dimension_id="minio-main",
        display_name="Synthetic MinIO",
        provider="minio",
        endpoint=endpoint,
        bucket=bucket,
        credential_profile="synthetic-profile",
        encryption_domain_id=domain_id,
        options=(("verify_tls", True),),
    )
    v1_keyset = EncryptionKeyset.create(
        "minio",
        endpoint,
        bucket,
        operational_secret,
        operational_recipient,
        [recovery_recipient],
        encryption_domain_id=domain_id,
    )
    material = EncryptionMaterial(v1_keyset, operational_identity)
    backend = FakeS3(v1_keyset, dimension)
    monkeypatch.setattr(
        bridge, "_create_backend", lambda _dimension, _instance: backend
    )
    monkeypatch.setattr(
        bridge.keyring,
        "lookup",
        lambda _profile, **_kwargs: {
            "access-key-id": "synthetic-access",
            "secret-access-key": "synthetic-secret",
            "session-token": "synthetic-temporary-token",
        },
    )
    monkeypatch.setattr(auth, "store_room_store_secret", lambda *_args: None)

    def room_secret(_domain_id, _generation):
        return EncryptionKeyset.from_json(
            backend.control[auth.KEYSET_CONTROL_KEY]
        ).room_store.secret

    monkeypatch.setattr(keyring, "lookup_room_store_secret", room_secret)
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "josh-config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache-home"))
    local_repository = tmp_path / "restic-repository"
    restic_executable = os.environ.get("JOSH_ROOM_TEST_RESTIC") or shutil.which(
        "restic"
    )
    if restic_executable is None:
        pytest.skip("restic is unavailable")

    provider_environments = []

    def local_restic_store(
        *,
        repository,
        cache_dir,
        password_file,
        provider_env=None,
        ca_bundle=None,
        executable,
    ):
        provider_environments.append(dict(provider_env or {}))
        return ResticStore(
            repository=local_repository,
            cache_dir=cache_dir,
            password_file=password_file,
            provider_env=provider_env,
            executable=str(executable),
        )

    monkeypatch.setattr(bridge, "_restic_store_factory", local_restic_store)
    backend.provider_environments = provider_environments
    monkeypatch.setattr(
        bridge,
        "_verified_restic_executable",
        lambda *, runtime_root, install: Path(restic_executable),
    )
    return dimension, material, backend, operational_identity, recovery_identity


@pytest.mark.integration
@pytest.mark.parametrize("entry_count", [1, 2048])
def test_managed_robot_capture_reaches_local_room_store_and_failure_never_publishes(
    tmp_path, monkeypatch, entry_count
):
    from josh_room import room_store_components

    rcc = os.environ.get("JOSH_ROOM_TEST_RCC")
    jat_root = os.environ.get("JOSH_ROOM_TEST_JAT_ROOT")
    if not rcc or not jat_root or bridge._runtime_platform() != "linux-x64":
        pytest.skip("exact managed RCC/JAT fixture runtime is unavailable")
    dimension, material, backend, _identity, _recovery = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / "synthetic-workspace"
    workspace.mkdir()
    shutil.copyfile(
        Path(jat_root) / "environment_linux_amd64_freeze.yaml",
        workspace / "environment_linux_amd64_freeze.yaml",
    )
    for relative in ("scripts/install_hauler.sh", "scripts/install_hauler.py", "runtime/hauler.json"):
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(jat_root) / relative, target)
    robot = workspace / "robot.yaml"
    robot.write_text(
        "tasks:\n  Example:\n    shell: python -c \"print('synthetic')\"\n"
        "environmentConfigs:\n  - environment_linux_amd64_freeze.yaml\n"
    )
    for index in range(entry_count):
        (workspace / f"entry-{index}.txt").write_text(f"synthetic entry {index}\n")
    rcc_home = tmp_path / "private-rcc-home"
    rcc_home.mkdir(mode=0o700)
    monkeypatch.delenv("ROBOCORP_HOME", raising=False)
    monkeypatch.delenv("RCC_HOLOTREE_MODE", raising=False)
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_MODE", "1")
    monkeypatch.setenv("JOSH_ROOM_RCC_EXE", rcc)
    monkeypatch.setenv("JOSH_ROOM_RCC_HOME", str(rcc_home))
    captured = []
    original = bridge.capture_rcc_component

    def capture(**kwargs):
        result = original(**kwargs)
        captured.append(result)
        return result

    monkeypatch.setattr(bridge, "capture_rcc_component", capture)
    preview = bridge.preview_room_store(
        tmp_path / "instance", dimension, "synthetic-room", workspace, material, components=[],
    )
    assert preview["ok"] and captured == []
    assert backend.catalog is None and backend.objects == {}
    saved = bridge.save_room_store(
        tmp_path / "instance", dimension, "synthetic-room", workspace, material,
        components=[], rcc_runtime=rcc,
    )
    assert saved["status"] == "saved"
    assert captured[0]["kind"] == "rcca" and captured[0]["archive_size"] > 0
    assert captured[0]["rcc_version"] == "v18.19.9"
    assert backend.catalog is not None and backend.objects
    before = copy.deepcopy((backend.catalog, backend.objects, backend.control))
    robot.write_text(robot.read_text() + "\n# changed synthetic capture input\n")

    def fail_capture(*_args, **_kwargs):
        raise room_store_components.RoomStoreComponentError(
            "RCC synthetic preflight failure",
            result={"stage": "rcc-component-capture", "exit_status": 2,
                    "diagnostic": "RCC synthetic preflight failure"},
        )

    monkeypatch.setattr(room_store_components, "_run", fail_capture)
    with pytest.raises(bridge.RoomStoreBridgeError) as error:
        bridge.save_room_store(
            tmp_path / "instance", dimension, "synthetic-room", workspace, material,
            components=[], rcc_runtime=rcc,
        )
    assert error.value.code == "rcc-capture-failed"
    assert error.value.result["exit_status"] == 2
    assert (backend.catalog, backend.objects, backend.control) == before


@pytest.mark.parametrize("reason,has_receipt", [
    ("Restic store could not be opened", True),
    ("snapshot contains an unsafe symlink", False),
])
def test_save_surfaces_safe_restic_store_open_diagnostic(tmp_path, monkeypatch, reason, has_receipt):
    from josh_room import local_save_receipt
    from josh_room.room_store_operations import RoomStoreOperationsError

    dimension = bridge.DimensionConfig(
        dimension_id="minio-main",
        display_name="Synthetic MinIO",
        provider="minio",
        endpoint="https://minio.example.test:9443",
        bucket="synthetic-room-store",
        credential_profile="synthetic-profile",
        encryption_domain_id=str(uuid.uuid4()),
        options=(("verify_tls", True),),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("synthetic workspace\n", encoding="utf-8")
    selected_material = object()
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "config"))
    diagnostic = {
        "stage": "restic-store-open",
        "command": "restic-store.open",
        "restic_error_code": "invalid-configuration",
        "cause": "restic store configuration is invalid",
    }

    class FailingSave:
        save_stage = "snapshot-verification"

        def save(self, **_kwargs):
            raise RoomStoreOperationsError(
                reason, result=diagnostic if has_receipt else None
            )

    monkeypatch.setattr(local_save_receipt, "invalidate", lambda *_args: None)
    monkeypatch.setattr(
        bridge,
        "_resolve_material",
        lambda *_args, **_kwargs: (selected_material, None),
    )
    monkeypatch.setattr(
        bridge,
        "_operation_inputs",
        lambda *_args: (workspace, dimension.encryption_domain_id, object()),
    )
    monkeypatch.setattr(
        bridge,
        "_verified_restic_executable",
        lambda **_kwargs: Path("/synthetic/restic"),
    )
    monkeypatch.setattr(
        bridge,
        "_build_operations",
        lambda **_kwargs: (FailingSave(), {}, "Synthetic Room"),
    )

    with pytest.raises(bridge.RoomStoreBridgeError) as failure:
        bridge.save_room_store(
            tmp_path / "instance",
            dimension,
            "synthetic-room",
            workspace,
            selected_material,
            components=[],
        )

    assert failure.value.code == "save-failed"
    expected_stage = "restic-store-open" if has_receipt else "snapshot-verification"
    assert failure.value.result == {
        "ok": False, "error": "save-failed",
        **(diagnostic if has_receipt else {}),
        "stage": expected_stage,
        "diagnostic": f"Save failed at {expected_stage}: {reason}",
    }


@pytest.mark.parametrize("existing_store", [False, True])
@pytest.mark.parametrize("failed_command", ["publish", "export", "acquire"])
def test_rcc_preparation_failure_never_opens_restic_or_mutates_provider(
    tmp_path, monkeypatch, existing_store, failed_command
):
    from josh_room import room_store_components

    dimension, material, backend, _identity, _recovery = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("synthetic workspace\n")
    if existing_store:
        bridge.save_room_store(
            tmp_path / "instance", dimension, "synthetic-room", workspace,
            material, components=[],
        )
    (workspace / "robot.yaml").write_text("condaConfigFile: conda.yaml\n")
    (workspace / "conda.yaml").write_text("dependencies: [python=3.13]\n")
    before = copy.deepcopy((backend.catalog, backend.objects, backend.control))
    backend.calls.clear()
    restic_commands = []
    original_spawn = ResticStore._spawn

    def observe_spawn(self, args, **kwargs):
        restic_commands.append(args)
        return original_spawn(self, args, **kwargs)

    monkeypatch.setattr(ResticStore, "_spawn", observe_spawn)

    def rcc(argv, **_kwargs):
        if argv[1:] == ["--version"]:
            return f"RCC version: {room_store_components.RCC_VERSION}\n".encode()
        if argv[2] == failed_command:
            raise room_store_components.RoomStoreComponentError(
                "synthetic RCC preparation failed",
                result={"stage": "rcc-component-capture", "command": f"rcc env {failed_command}", "exit_status": 1},
            )
        if argv[2] == "publish":
            return json.dumps({
                "artifactDigest": "sha256:" + "1" * 64,
                "specificationDigest": "sha256:" + "2" * 64,
                "legacyBlueprintKey": "synthetic-blueprint",
            }).encode()
        if argv[2] == "export":
            Path(argv[-1]).write_bytes(b"synthetic rcca archive")
            return b""
        raise AssertionError(argv)

    monkeypatch.setattr(room_store_components, "_run", rcc)
    with pytest.raises(bridge.RoomStoreBridgeError) as caught:
        bridge.save_room_store(
            tmp_path / "instance", dimension, "synthetic-room", workspace,
            material, components=[], rcc_runtime="/synthetic/rcc",
        )

    assert caught.value.code == "rcc-capture-failed"
    assert caught.value.result["command"] == f"rcc env {failed_command}"
    assert restic_commands == []
    assert (backend.catalog, backend.objects, backend.control) == before
    assert not any(call[0] in {"create_control", "replace_control", "put_file", "conditional_catalog_put"} for call in backend.calls)


@pytest.mark.parametrize("existing_store", [False, True])
@pytest.mark.parametrize("failure_type", [FileExistsError, TypeError])
def test_unexpected_rcc_preparation_failure_has_safe_receipt_and_zero_writes(
    tmp_path, monkeypatch, existing_store, failure_type
):
    from josh_room import local_save_receipt

    dimension, material, backend, *_ = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("synthetic workspace\n")
    instance = tmp_path / "instance"
    if existing_store:
        bridge.save_room_store(instance, dimension, "synthetic-room", workspace, material, components=[])
    (workspace / "robot.yaml").write_text("condaConfigFile: conda.yaml\n")
    (workspace / "conda.yaml").write_text("dependencies: [python=3.13]\n")
    before = copy.deepcopy((backend.catalog, backend.objects, backend.control))
    backend.calls.clear()

    def fail_preparation(**_kwargs):
        raise failure_type("synthetic-secret /private/customer/workspace access-key=fixture-credential")

    monkeypatch.setattr(bridge, "prepare_rcc_component", fail_preparation)
    monkeypatch.setattr(bridge, "_restic_store_factory", lambda **_kwargs: pytest.fail("capture failure must precede store opening"))
    monkeypatch.setattr(local_save_receipt, "write_verified_receipt", lambda *_args: pytest.fail("failed Save must not write a success receipt"))
    with pytest.raises(bridge.RoomStoreBridgeError) as caught:
        bridge.save_room_store(instance, dimension, "synthetic-room", workspace, material, components=[])

    assert caught.value.result == {
        "ok": False,
        "error": "save-failed",
        "stage": "rcc-component-prepare",
        "cause_type": failure_type.__name__,
        "diagnostic": f"Save failed at rcc-component-prepare ({failure_type.__name__})",
    }
    assert "synthetic-secret" not in str(caught.value)
    assert (backend.catalog, backend.objects, backend.control) == before
    assert not any(call[0] in {"create_control", "replace_control", "put_file", "conditional_catalog_put"} for call in backend.calls)


def test_unexpected_save_setup_failure_never_formats_arbitrary_exception(tmp_path, monkeypatch):
    dimension, material, backend, *_ = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("synthetic workspace\n")

    class PrivateException(RuntimeError):
        def __str__(self) -> str:
            pytest.fail("unexpected exceptions must never be formatted")
            return "unreachable"

    PrivateException.__name__ = "secret-class-name-" + "x" * 8192

    def fail_runtime(**_kwargs):
        raise PrivateException()

    monkeypatch.setattr(bridge, "_verified_restic_executable", fail_runtime)
    with pytest.raises(bridge.RoomStoreBridgeError) as caught:
        bridge.save_room_store(tmp_path / "instance", dimension, "synthetic-room", workspace, material, components=[])
    assert caught.value.result == {
        "ok": False,
        "error": "save-failed",
        "stage": "restic-runtime",
        "cause_type": "UnexpectedError",
        "diagnostic": "Save failed at restic-runtime (UnexpectedError)",
    }
    assert backend.catalog is None and backend.objects == {}


@pytest.mark.parametrize("boundary,stage", [
    ("_build_operations", "operations-build"),
    ("_restic_store_factory", "restic-store-open"),
])
def test_unexpected_save_failure_identifies_the_inner_boundary(tmp_path, monkeypatch, boundary, stage):
    dimension, material, backend, *_ = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("synthetic workspace\n")

    def fail(**_kwargs):
        raise KeyError("fixture-credential /private/customer/workspace")

    monkeypatch.setattr(bridge, boundary, fail)
    with pytest.raises(bridge.RoomStoreBridgeError) as caught:
        bridge.save_room_store(tmp_path / "instance", dimension, "synthetic-room", workspace, material, components=[])
    assert caught.value.result["stage"] == stage
    assert caught.value.result["cause_type"] == "KeyError"
    assert caught.value.result["diagnostic"] == f"Save failed at {stage} (KeyError)"
    assert "fixture-credential" not in repr(caught.value.result)
    assert backend.catalog is None and backend.objects == {}


def test_loopback_http_minio_locator_is_accepted_by_restic_store(tmp_path):
    dimension = bridge.DimensionConfig(
        dimension_id="minio-loopback",
        display_name="Synthetic Local MinIO",
        provider="minio",
        endpoint="http://127.0.0.1:9000",
        bucket="synthetic-room-store",
        credential_profile="synthetic-profile",
        encryption_domain_id=str(uuid.uuid4()),
    )
    repository = bridge._repository_locator(dimension)
    password = tmp_path / "password"
    password.write_text("synthetic-password\n", encoding="utf-8")
    password.chmod(0o600)

    store = ResticStore(
        repository=repository,
        cache_dir=tmp_path / "cache",
        password_file=password,
    )

    assert repository == "s3:http://127.0.0.1:9000/synthetic-room-store/room-store/v1"
    assert store._repository == repository


@pytest.mark.integration
def test_new_room_same_folder_content_has_own_initial_snapshot(tmp_path, monkeypatch):
    dimension, material, _backend, _identity, _recovery = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("synthetic identical contents\n")
    instance = tmp_path / "instance"
    bootstrap = bridge.save_room_store(instance, dimension, "synthetic-bootstrap", workspace, material, components=[])
    created = bridge.save_room_store(instance, dimension, "synthetic-new", workspace, material, components=[])
    assert bootstrap["status"] == created["status"] == "saved"
    assert created["project_id"] == "synthetic-new"
    assert created["workspace_snapshot_id"] != bootstrap["workspace_snapshot_id"]
    assert created["workspace_parent_snapshot_id"] is None
    unchanged = bridge.save_room_store(instance, dimension, "synthetic-new", workspace, material, components=[])
    assert unchanged["status"] == "already-saved"
    assert unchanged["snapshot_id"] == created["snapshot_id"]


@pytest.mark.integration
@pytest.mark.parametrize("native_cache", [True, False])
def test_fake_s3_real_restic_and_age_save_noop_incremental_hydrate(
    tmp_path, monkeypatch, native_cache
):
    try:
        crypto._managed_executable("age")
        crypto._managed_executable("age-keygen")
    except crypto.CryptoError:
        pytest.skip("managed age runtime is unavailable")
    native_lookup = keyring.lookup_room_store_secret
    dimension, material, backend, _identity, _recovery = _fixture(tmp_path, monkeypatch)
    if not native_cache:
        monkeypatch.setattr(auth, "store_room_store_secret", keyring.store_room_store_secret)
        monkeypatch.setattr(keyring, "lookup_room_store_secret", native_lookup)
        monkeypatch.setattr(keyring, "available", lambda: False)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "package.json").write_text(
        json.dumps({"scripts": {"test": "node -e 'process.exit(0)'"}}) + "\n",
        encoding="utf-8",
    )
    source = workspace / "notes.txt"
    source.write_text("first small capture\n", encoding="utf-8")
    (workspace / "robot.yaml").write_text("tasks: []\n", encoding="utf-8")
    initialize_workspace(workspace)
    onboarding_files = {
        name: (workspace / name).read_bytes()
        for name in ("AGENTS.md", ".vscode/tasks.json")
    }
    rcc_captures = []
    rcc_acquisitions = []
    synthetic_archive = b"synthetic rcca archive"
    synthetic_archive_sha256 = hashlib.sha256(synthetic_archive).hexdigest()
    synthetic_metadata = {
        "format_version": 1,
        "source_input_sha256": bridge.source_input_sha256(workspace),
        "artifact_digest": "sha256:" + "1" * 64,
        "specification_digest": "sha256:" + "2" * 64,
        "legacy_blueprint_key": "synthetic-rcca-key",
        "archive_sha256": synthetic_archive_sha256,
        "archive_size": len(synthetic_archive),
        "rcc_version": bridge.active_rcc_version(),
        "platform": "linux-x64",
        "robot_relative_path": "robot.yaml",
    }

    def capture_rcc_component(
        *,
        workspace,
        prior_component,
        repository_id,
        repository_format,
        restic,
        cancellation,
        rcc_runtime,
        prepared=None,
    ):
        if not (workspace / "robot.yaml").exists():
            rcc_captures.append("cleared")
            return None
        if prior_component is not None:
            rcc_captures.append("reused")
            return copy.deepcopy(prior_component)
        stage = tmp_path / "synthetic-rcca"
        stage.mkdir()
        (stage / "rcc-environment.rcca").write_bytes(synthetic_archive)
        (stage / "metadata.json").write_text(
            json.dumps(synthetic_metadata, sort_keys=True), encoding="utf-8"
        )
        summary = restic.backup(stage, parent=None, cancellation=cancellation)
        snapshot = restic.snapshot(summary.snapshot_id)
        rcc_captures.append("captured")
        return {
            "kind": "rcca",
            "snapshot": {
                "repository_id": repository_id,
                "repository_format": repository_format,
                "snapshot_id": snapshot.snapshot_id,
                "tree_id": snapshot.tree_id,
            },
            "archive_sha256": synthetic_archive_sha256,
            "archive_size": len(synthetic_archive),
            "member_basename": "rcc-environment.rcca",
            "artifact_digest": "sha256:" + "1" * 64,
            "specification_digest": "sha256:" + "2" * 64,
            "platform": "linux-x64",
            "rcc_version": bridge.active_rcc_version(),
            "robot_relative_path": "robot.yaml",
            "source_input_sha256": bridge.source_input_sha256(workspace),
        }

    monkeypatch.setattr(bridge, "capture_rcc_component", capture_rcc_component)
    # This local Restic vertical uses a synthetic RCC archive, not an RCC runtime.
    monkeypatch.setattr(bridge, "prepare_rcc_component", lambda **_kwargs: None)

    class SyntheticManagedRccAdapter:
        def acquire_rcc(self, archive, metadata, restored_workspace, robot_file):
            # This boundary verifies only Room's handoff; the synthetic archive
            # is not a real RCCA and this test does not prove RCC acquisition.
            assert archive.name == "rcc-environment.rcca"
            assert archive.read_bytes() == synthetic_archive
            assert json.loads(metadata.read_text(encoding="utf-8")) == synthetic_metadata
            assert robot_file == restored_workspace / "robot.yaml"
            assert robot_file.read_bytes() == b"tasks: []\n"
            rcc_acquisitions.append("synthetic-handoff-verified")

    monkeypatch.setattr(
        bridge,
        "create_managed_hauler_adapter",
        lambda *_args, **_kwargs: SyntheticManagedRccAdapter(),
    )

    try:
        first = bridge.save_room_store(
            tmp_path / "instance",
            dimension,
            "room-synthetic",
            workspace,
            material,
            components={
                "rcc_environment": None,
                "homebrew_recovery": None,
                "hauler_content": None,
            },
        )
    except bridge.RoomStoreBridgeError as error:
        raise AssertionError(error.result) from error
    calls_before_preview = list(backend.calls)
    object_writes_before_preview = len(
        [call for call in calls_before_preview if call[0] == "put_file"]
    )
    catalog_writes_before_preview = len(
        [call for call in calls_before_preview if call[0] == "conditional_catalog_put"]
    )
    preview = bridge.preview_room_store(
        tmp_path / "instance",
        dimension,
        "room-synthetic",
        workspace,
        material,
        components={
            "rcc_environment": None,
            "homebrew_recovery": None,
            "hauler_content": None,
        },
    )
    assert preview["deleted_paths"] == []
    assert preview["restic_data_added_bytes"] is None
    assert preview["rcc_capture_pending"] is False
    preview_actions = [call[0] for call in backend.calls[len(calls_before_preview) :]]
    assert set(preview_actions) <= {"read_catalog", "download_file", "read_control"}
    assert (
        len([call for call in backend.calls if call[0] == "put_file"])
        == object_writes_before_preview
    )
    assert (
        len([call for call in backend.calls if call[0] == "conditional_catalog_put"])
        == catalog_writes_before_preview
    )
    unchanged = bridge.save_room_store(
        tmp_path / "instance",
        dimension,
        "room-synthetic",
        workspace,
        material,
        components={
            "rcc_environment": None,
            "homebrew_recovery": None,
            "hauler_content": None,
        },
    )
    source.write_text("second capture with changed bytes\n", encoding="utf-8")
    second = bridge.save_room_store(
        tmp_path / "instance",
        dimension,
        "room-synthetic",
        workspace,
        material,
        components={
            "rcc_environment": None,
            "homebrew_recovery": None,
            "hauler_content": None,
        },
    )
    restore_parent = tmp_path / "restore-targets"
    restore_parent.mkdir()
    destination = restore_parent / "restored"
    try:
        restored = bridge.hydrate_room_store(
            tmp_path / "instance",
            dimension,
            "room-synthetic",
            destination,
            material,
            snapshot_id=first["snapshot_id"],
        )
    except bridge.RoomStoreBridgeError as error:
        raise AssertionError(error.result) from error

    assert first["status"] == "saved"
    assert unchanged["status"] == "already-saved"
    assert unchanged["data_added_bytes"] == 0
    assert second["status"] == "saved"
    assert second["workspace_parent_snapshot_id"] == first["workspace_snapshot_id"]
    assert rcc_captures == ["captured", "reused", "reused"]
    assert rcc_acquisitions == ["synthetic-handoff-verified"]
    assert restored["snapshot_id"] == first["snapshot_id"]
    assert (destination / "notes.txt").read_text(
        encoding="utf-8"
    ) == "first small capture\n"
    assert {name: (destination / name).read_bytes() for name in onboarding_files} == onboarding_files
    assert all(
        environment["AWS_SESSION_TOKEN"] == "synthetic-temporary-token"
        for environment in backend.provider_environments
    )
    assert len([call for call in backend.calls if call[0] == "put_file"]) == 2
    assert (
        len([call for call in backend.calls if call[0] == "conditional_catalog_put"])
        == 2
    )
    assert backend.calls.index(
        next(call for call in backend.calls if call[0] == "put_file")
    ) < backend.calls.index(
        next(call for call in backend.calls if call[0] == "conditional_catalog_put")
    )
    marker = json.loads((destination / ".josh-room.json").read_text(encoding="utf-8"))
    assert marker["format_version"] == 3
    assert marker["snapshot_id"] == first["snapshot_id"]
    assert all("synthetic-secret" not in repr(call) for call in backend.calls)

    (workspace / "robot.yaml").unlink()
    cleared = bridge.save_room_store(
        tmp_path / "instance",
        dimension,
        "room-synthetic",
        workspace,
        material,
        components={
            "rcc_environment": None,
            "homebrew_recovery": None,
            "hauler_content": None,
        },
    )
    catalog, _etag = bridge._read_catalog(
        backend, tmp_path / "instance", dimension, material
    )
    with bridge._private_operation_directory() as private_dir:
        latest = bridge._load_descriptor(
            backend,
            tmp_path / "instance",
            material,
            "room-synthetic",
            catalog.latest("room-synthetic"),
            private_dir,
        )
    assert cleared["status"] == "saved"
    assert latest.to_dict()["components"]["rcc_environment"] is None
    assert rcc_captures == ["captured", "reused", "reused", "cleared"]


def test_repository_locator_and_cache_scope_are_physical_binding_scoped(tmp_path):
    dimension = bridge.DimensionConfig(
        dimension_id="alias-a",
        display_name="Alias A",
        provider="minio",
        endpoint="https://minio.example.test:9443",
        bucket="synthetic-room-store",
        credential_profile="synthetic-profile",
        encryption_domain_id=str(uuid.uuid4()),
        options=(("verify_tls", True),),
    )
    alias = bridge.DimensionConfig(
        dimension_id="alias-b",
        display_name="Alias B",
        provider="minio",
        endpoint=dimension.endpoint,
        bucket=dimension.bucket,
        credential_profile="other-profile",
        encryption_domain_id=dimension.encryption_domain_id,
        options=dimension.options,
    )

    assert (
        bridge._repository_locator(dimension)
        == "s3:https://minio.example.test:9443/synthetic-room-store/room-store/v1"
    )
    assert bridge._cache_directory(dimension, tmp_path) == bridge._cache_directory(
        alias, tmp_path
    )


def test_requested_uncaptured_component_fails_before_provider_or_runtime_work(
    tmp_path, monkeypatch
):
    dimension = bridge.DimensionConfig(
        dimension_id="minio-main",
        display_name="Synthetic MinIO",
        provider="minio",
        endpoint="https://minio.example.test:9443",
        bucket="synthetic-room-store",
        credential_profile="synthetic-profile",
        encryption_domain_id=str(uuid.uuid4()),
        options=(("verify_tls", True),),
    )
    material = SimpleNamespace(
        keyset=SimpleNamespace(
            binding=bridge.physical_bucket_identity(
                "minio", dimension.endpoint, dimension.bucket
            ),
            recovery_recipients=("age1synthetic",),
        ),
        encryption_domain_id=dimension.encryption_domain_id,
        recipient="age1synthetic-operational",
    )
    monkeypatch.setattr(
        bridge,
        "_create_backend",
        lambda *_args: pytest.fail("must fail before provider access"),
    )

    with pytest.raises(bridge.RoomStoreBridgeError) as failure:
        bridge.save_room_store(
            tmp_path / "instance",
            dimension,
            "room-synthetic",
            tmp_path,
            material,
            components=[],
            required_components=("hauler_content",),
        )

    assert failure.value.code == "components-unsupported"


@pytest.mark.parametrize("cache_mode", ["available", "unavailable", "wrong-domain"])
def test_cold_existing_room_store_bootstraps_and_warm_retry_is_read_only(
    tmp_path, monkeypatch, cold_restic_runtime, cache_mode
):
    domain_id = str(uuid.uuid4())
    endpoint = "https://minio.example.test:9443"
    bucket = "synthetic-room-store"
    dimension = bridge.DimensionConfig(
        dimension_id="minio-main",
        display_name="Synthetic MinIO",
        provider="minio",
        endpoint=endpoint,
        bucket=bucket,
        credential_profile="synthetic-profile",
        encryption_domain_id=domain_id,
        options=(("verify_tls", True),),
    )
    operational_recipient = (
        "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq"
    )
    recovery_recipient = (
        "age1qgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpquuzgag"
    )
    keyset = EncryptionKeyset.create(
        "minio",
        endpoint,
        bucket,
        synthetic_identity("operational"),
        operational_recipient,
        [recovery_recipient],
        encryption_domain_id=domain_id,
    ).upgrade_for_room_store()
    keyset = keyset.bind_repository(
        "a" * 64, expected_generation=keyset.room_store.generation
    )

    class ReadOnlyBackend:
        config = SimpleNamespace(
            endpoint=endpoint, bucket=bucket, catalog_key="catalog.jroom.age"
        )

        def __init__(self):
            self.control = keyset.to_json()
            self.calls = []

        def read_control(self, key, _limit):
            self.calls.append(("read_control", key))
            return self.control, '"control-read"'

    class ExistingStore:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.closed = True

        def open_existing(self):
            return RepositoryInfo("a" * 64, 2)

    backend = ReadOnlyBackend()
    store = ExistingStore()
    password_paths = []
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(bridge, "_scope", lambda *_args: domain_id)
    monkeypatch.setattr(bridge, "_create_backend", lambda *_args: backend)
    monkeypatch.setattr(
        bridge,
        "_repository_locator",
        lambda _dimension: (
            "s3:https://minio.example.test:9443/synthetic-room-store/room-store/v1"
        ),
    )
    monkeypatch.setattr(
        bridge, "_cache_directory", lambda _dimension: tmp_path / "cache"
    )
    monkeypatch.setattr(bridge, "_provider_environment", lambda _dimension: {})
    monkeypatch.setattr(
        bridge,
        "_read_catalog",
        lambda *_args: (
            Catalog.empty(dimension.dimension_id, domain_id),
            '"catalog-read"',
        ),
    )
    monkeypatch.setattr(
        keyring, "lookup_room_store_secret", lambda *_args: keyset.room_store.secret
    )

    def create_store(*, password_file, executable, **_kwargs):
        assert executable == cold_restic_runtime.executable
        assert executable.read_bytes() == cold_restic_runtime.binary
        password_paths.append(password_file)
        return store

    monkeypatch.setattr(bridge, "_restic_store_factory", create_store)
    monkeypatch.setattr(
        auth,
        "ensure_room_store_keyset",
        lambda *_args: pytest.fail("context must not ensure keysets"),
    )
    monkeypatch.setattr(
        auth,
        "bind_room_store_repository",
        lambda *_args, **_kwargs: pytest.fail("context must not bind repositories"),
    )

    if cache_mode != "available":
        monkeypatch.setattr(keyring, "available", lambda: False)

        def unavailable(*_args):
            raise keyring.NativeSecretBackendUnavailable("unavailable")

        monkeypatch.setattr(keyring, "lookup_room_store_secret", unavailable)
    if cache_mode == "wrong-domain":
        body = json.loads(backend.control)
        body["encryption_domain_id"] = str(uuid.uuid4())
        backend.control = json.dumps(body)
        with (
            pytest.raises(bridge.RoomStoreBridgeError),
            bridge.open_existing_room_store(
                tmp_path / "instance", dimension,
                SimpleNamespace(encryption_domain_id=domain_id),
            ),
        ):
            pytest.fail("foreign domain must not open")
        assert password_paths == []
        return

    for _attempt in range(2):
        with bridge.open_existing_room_store(
            tmp_path / "instance",
            dimension,
            SimpleNamespace(encryption_domain_id=domain_id),
        ) as context:
            assert context.repository_info.repository_id == "a" * 64
            assert context.catalog.body["format_version"] == 2
            assert context.catalog_etag == '\"catalog-read\"'
            assert context.selected_descriptor is None
            assert context.private_dir.is_dir()
            assert not any(
                path.name == "restic-password" for path in context.private_dir.rglob("*")
            )
            assert password_paths[-1].exists()
        assert store.closed
        assert not password_paths[-1].exists()
        assert len(cold_restic_runtime.downloads) == 1

    assert backend.calls == [("read_control", auth.KEYSET_CONTROL_KEY)] * 2


def test_writable_room_store_context_initializes_and_binds_only_on_explicit_open(
    tmp_path, monkeypatch
):
    domain_id = str(uuid.uuid4())
    dimension = bridge.DimensionConfig(
        dimension_id="minio-main",
        display_name="Synthetic MinIO",
        provider="minio",
        endpoint="https://minio.example.test:9443",
        bucket="synthetic-room-store",
        credential_profile="synthetic-profile",
        encryption_domain_id=domain_id,
        options=(("verify_tls", True),),
    )
    material = SimpleNamespace(encryption_domain_id=domain_id)
    keyset = SimpleNamespace(
        encryption_domain_id=domain_id,
        recovery_recipients=("age1synthetic-recovery",),
        room_store=SimpleNamespace(
            repository_id=None,
            repository_format=2,
            repository_prefix=bridge.ROOM_STORE_PREFIX,
        ),
    )
    backend = object()
    calls = []

    class Store:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            calls.append("closed")

        def initialize(self):
            calls.append("initialized")
            return RepositoryInfo("a" * 64, 2)

    class Operations:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def _open_store(self):
            selected = self.kwargs["ensure_keyset"](dimension, backend)
            return selected, tmp_path / "credentials" / "password", Store()

        def _bind_repository(self, selected, repository_id):
            calls.append("bound")
            return self.kwargs["bind_repository"](
                dimension,
                backend,
                repository_id,
                expected_generation=1,
            )

    monkeypatch.setattr(bridge, "RoomStoreOperations", Operations)
    monkeypatch.setattr(bridge, "_scope", lambda *_args: domain_id)
    monkeypatch.setattr(bridge, "_create_backend", lambda *_args: backend)
    monkeypatch.setattr(
        bridge, "_repository_locator", lambda _dimension: "synthetic-repository"
    )
    monkeypatch.setattr(
        bridge, "_cache_directory", lambda _dimension: tmp_path / "cache"
    )
    monkeypatch.setattr(bridge, "_private_cache", lambda _directory: None)
    monkeypatch.setattr(bridge, "_provider_environment", lambda _dimension: {})
    monkeypatch.setattr(
        bridge,
        "_verified_restic_executable",
        lambda **kwargs: (
            calls.append(("runtime", kwargs["install"])) or tmp_path / "restic"
        ),
    )
    monkeypatch.setattr(bridge.auth, "ensure_room_store_keyset", lambda *_args: keyset)

    def bind(_dimension, _backend, repository_id, *, expected_generation):
        assert expected_generation == 1
        keyset.room_store.repository_id = repository_id
        return keyset

    monkeypatch.setattr(bridge.auth, "bind_room_store_repository", bind)
    monkeypatch.setattr(
        bridge,
        "_read_catalog",
        lambda *_args: (
            Catalog.empty(dimension.dimension_id, domain_id),
            '"catalog-1"',
        ),
    )
    monkeypatch.setattr(bridge, "_restic_store_factory", lambda **_kwargs: Store())

    @contextmanager
    def private_operation_directory():
        operation = tmp_path / "operation"
        operation.mkdir()
        yield operation

    monkeypatch.setattr(
        bridge, "_private_operation_directory", private_operation_directory
    )

    with bridge.open_writable_room_store(
        tmp_path / "instance", dimension, material, snapshot_id="latest"
    ) as context:
        assert context.writable is True
        assert context.repository_info.repository_id == "a" * 64
        assert context.catalog_etag == '"catalog-1"'
        assert callable(context.publish_descriptor)

    assert "initialized" in calls
    assert "bound" in calls
    assert ("runtime", True) in calls
    assert calls[-1] == "closed"


def test_r2_existing_context_uses_read_only_authority_and_exposes_physical_binding(
    tmp_path, monkeypatch
):
    domain_id = str(uuid.uuid4())
    endpoint = "https://auth.example.invalid"
    bucket = "synthetic-room-store"
    dimension = bridge.DimensionConfig(
        dimension_id="r2-main",
        display_name="Synthetic R2",
        provider="r2",
        endpoint=endpoint,
        bucket=bucket,
        credential_profile="oauth-runtime",
        encryption_domain_id=domain_id,
    )
    binding = bridge.physical_bucket_identity("r2", endpoint, bucket)
    material = SimpleNamespace(encryption_domain_id=domain_id)
    room_store = SimpleNamespace(
        secret="s" * 43,
        generation=3,
        repository_id="a" * 64,
        physical_binding=binding,
        encryption_domain_id=domain_id,
        keyset=SimpleNamespace(
            repository_id="a" * 64,
            repository_format=2,
            repository_prefix=bridge.ROOM_STORE_PREFIX,
        ),
    )
    authority = SimpleNamespace(
        room_store=room_store,
        encryption_material=material,
    )

    class ExistingStore:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.closed = True

        def open_existing(self):
            return RepositoryInfo("a" * 64, 2)

    backend = object()
    store = ExistingStore()
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(
        bridge, "_r2_authority_session", lambda *args, **kwargs: (authority, material)
    )
    monkeypatch.setattr(bridge, "_scope", lambda *_args: domain_id)
    monkeypatch.setattr(bridge, "_create_backend", lambda *_args: backend)
    monkeypatch.setattr(
        bridge,
        "_repository_locator",
        lambda _dimension: "s3://r2/synthetic/room-store/v1",
    )
    monkeypatch.setattr(
        bridge, "_cache_directory", lambda _dimension: tmp_path / "cache"
    )
    monkeypatch.setattr(bridge, "_provider_environment", lambda _dimension: {})
    monkeypatch.setattr(
        bridge, "_verified_restic_executable", lambda **_kwargs: tmp_path / "restic"
    )
    monkeypatch.setattr(
        bridge,
        "_read_catalog",
        lambda *_args: (
            Catalog.empty(dimension.dimension_id, domain_id),
            '"catalog-1"',
        ),
    )
    monkeypatch.setattr(bridge, "_restic_store_factory", lambda **_kwargs: store)
    monkeypatch.setattr(
        keyring, "lookup_room_store_secret", lambda *_args: room_store.secret
    )
    monkeypatch.setattr(
        auth,
        "_read_keyset_record_from_backend",
        lambda *_args: pytest.fail("R2 must use its broker authority"),
    )

    with bridge.open_existing_room_store(
        tmp_path / "instance",
        dimension,
        material,
        authority_session=authority,
    ) as context:
        assert context.authority_session is authority
        assert context.material is material
        assert context.physical_binding == binding
        assert context.repository_info.repository_id == "a" * 64

    assert store.closed


def test_r2_writable_context_uses_explicit_authority_ensure_and_bind(
    tmp_path, monkeypatch
):
    domain_id = str(uuid.uuid4())
    endpoint = "https://auth.example.invalid"
    bucket = "synthetic-room-store"
    dimension = bridge.DimensionConfig(
        dimension_id="r2-main",
        display_name="Synthetic R2",
        provider="r2",
        endpoint=endpoint,
        bucket=bucket,
        credential_profile="oauth-runtime",
        encryption_domain_id=domain_id,
    )
    binding = bridge.physical_bucket_identity("r2", endpoint, bucket)
    material = SimpleNamespace(
        encryption_domain_id=domain_id,
        recipient="age1synthetic-operational",
        keyset=SimpleNamespace(recovery_recipients=("age1synthetic-recovery",)),
    )
    room_store = SimpleNamespace(
        secret="s" * 43,
        generation=3,
        repository_id=None,
        physical_binding=binding,
        encryption_domain_id=domain_id,
        keyset=SimpleNamespace(
            repository_id=None,
            repository_format=2,
            repository_prefix=bridge.ROOM_STORE_PREFIX,
        ),
    )
    calls = []

    class Authority:
        def ensure_material_details(self):
            calls.append("ensure")
            return room_store

        def bind_repository_details(self, repository_id, *, expected_generation):
            calls.append(("bind", repository_id, expected_generation))
            room_store.repository_id = repository_id
            room_store.keyset.repository_id = repository_id
            return room_store

        def read_material_details(self):
            calls.append("readback")
            return room_store

    session = auth.R2RoomStoreSession(Authority(), room_store, material)

    class Store:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            calls.append("closed")

        def initialize(self):
            calls.append("initialized")
            return RepositoryInfo("a" * 64, 2)

    class Operations:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def _open_store(self):
            selected = self.kwargs["ensure_keyset"](dimension, object())
            return selected, tmp_path / "credentials" / "password", Store()

        def _bind_repository(self, selected, repository_id):
            return self.kwargs["bind_repository"](
                dimension,
                object(),
                repository_id,
                expected_generation=selected.room_store.generation,
            )

    monkeypatch.setattr(bridge, "RoomStoreOperations", Operations)
    monkeypatch.setattr(
        bridge, "_r2_authority_session", lambda *args, **kwargs: (session, material)
    )
    monkeypatch.setattr(bridge, "_scope", lambda *_args: domain_id)
    monkeypatch.setattr(bridge, "_create_backend", lambda *_args: object())
    monkeypatch.setattr(
        bridge,
        "_repository_locator",
        lambda _dimension: "s3://r2/synthetic/room-store/v1",
    )
    monkeypatch.setattr(
        bridge, "_cache_directory", lambda _dimension: tmp_path / "cache"
    )
    monkeypatch.setattr(bridge, "_private_cache", lambda _directory: None)
    monkeypatch.setattr(bridge, "_provider_environment", lambda _dimension: {})
    monkeypatch.setattr(
        bridge, "_verified_restic_executable", lambda **kwargs: tmp_path / "restic"
    )
    monkeypatch.setattr(
        bridge,
        "_read_catalog",
        lambda *_args: (
            Catalog.empty(dimension.dimension_id, domain_id),
            '"catalog-1"',
        ),
    )
    monkeypatch.setattr(bridge, "_restic_store_factory", lambda **_kwargs: Store())

    @contextmanager
    def private_operation_directory():
        operation = tmp_path / "operation"
        operation.mkdir()
        yield operation

    monkeypatch.setattr(
        bridge, "_private_operation_directory", private_operation_directory
    )

    with bridge.open_writable_room_store(
        tmp_path / "instance",
        dimension,
        material,
        authority_session=session,
    ) as context:
        assert context.writable is True
        assert context.authority_session.room_store.repository_id == "a" * 64
        assert context.physical_binding == binding

    assert "ensure" in calls
    assert ("bind", "a" * 64, 3) in calls
    assert calls[-1] == "closed"


def test_r2_backend_uses_the_selected_bucket_and_runtime_credentials(monkeypatch):
    dimension = bridge.DimensionConfig(
        dimension_id="r2-main",
        display_name="Synthetic R2",
        provider="r2",
        endpoint="https://auth.example.invalid",
        bucket="synthetic-room-store",
        credential_profile="oauth-runtime",
        encryption_domain_id=str(uuid.uuid4()),
    )
    credentials = {
        "access-key-id": "synthetic-access",
        "secret-access-key": "synthetic-secret",
        "session-token": "synthetic-session",
    }
    observed = []
    monkeypatch.setattr(
        bridge.keyring,
        "lookup",
        lambda profile, *, allow_runtime: (
            observed.append((profile, allow_runtime)) or credentials
        ),
    )
    monkeypatch.setattr(bridge, "R2Backend", lambda config: ("r2-backend", config))

    backend, config = bridge._create_backend(dimension, Path("/tmp/instance"))
    environment = bridge._provider_environment(dimension)

    assert backend == "r2-backend"
    assert config.bucket == dimension.bucket
    assert bridge._repository_locator(dimension).endswith(
        "/synthetic-room-store/room-store/v1"
    )
    assert observed == [("oauth-runtime", True)]
    assert environment["AWS_SESSION_TOKEN"] == "synthetic-session"


def test_r2_existing_authority_requests_read_only_material(monkeypatch):
    domain_id = str(uuid.uuid4())
    dimension = bridge.DimensionConfig(
        dimension_id="r2-main",
        display_name="Synthetic R2",
        provider="r2",
        endpoint="https://auth.example.invalid",
        bucket="synthetic-room-store",
        credential_profile="oauth-runtime",
        encryption_domain_id=domain_id,
    )

    class Material:
        encryption_domain_id = domain_id
        recipient = "age1synthetic-operational"
        keyset = SimpleNamespace(
            binding=bridge.physical_bucket_identity(
                "r2", dimension.endpoint, dimension.bucket
            )
        )

    material = Material()
    room_store = SimpleNamespace(
        secret="s" * 43,
        physical_binding="d" * 64,
        encryption_domain_id=domain_id,
    )
    session = SimpleNamespace(
        encryption_material=material,
        room_store=room_store,
        authority=SimpleNamespace(physical_binding="d" * 64),
    )
    observed = []
    monkeypatch.setattr(bridge, "EncryptionMaterial", Material)
    monkeypatch.setattr(
        bridge.auth,
        "create_r2_room_store_authority",
        lambda _dimension, *, allow_initialize: (
            observed.append(allow_initialize) or session
        ),
    )

    resolved, selected = bridge._r2_authority_session(
        dimension, material, None, allow_initialize=False
    )

    assert resolved is session
    assert selected is material
    assert observed == [False]

    room_store.physical_binding = "e" * 64
    with pytest.raises(bridge.RoomStoreBridgeError, match="authority is unavailable"):
        bridge._r2_authority_session(
            dimension, material, session, allow_initialize=False
        )


def test_restic_runtime_handoff_rejects_arbitrary_path_and_noninstall_lookup_stays_cold(
    tmp_path, monkeypatch
):
    private_runtime = tmp_path / "private-runtime"
    monkeypatch.setenv("JOSH_ROOM_RESTIC_EXE", str(tmp_path / "untrusted-restic"))

    with pytest.raises(bridge.RoomStoreBridgeError) as invalid:
        bridge._verified_restic_executable(runtime_root=private_runtime, install=True)
    assert invalid.value.code == "restic-runtime-invalid"
    assert not private_runtime.exists()

    monkeypatch.delenv("JOSH_ROOM_RESTIC_EXE")
    private_runtime.mkdir(mode=0o700)
    protect_private_directory(private_runtime)
    with pytest.raises(bridge.RoomStoreBridgeError) as missing:
        bridge._verified_restic_executable(runtime_root=private_runtime, install=False)
    assert missing.value.code == "restic-runtime-unavailable"
    assert list(private_runtime.iterdir()) == []


def test_restore_materializes_components_and_acquires_rcc_in_staged_workspace(
    tmp_path, monkeypatch
):
    stage = tmp_path / "stage"
    stage.mkdir()
    robot = stage / "robot.yaml"
    robot.write_text("tasks: {}\n", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    archive = private / "environment.rcca"
    archive.write_bytes(b"verified archive")
    metadata = private / "metadata.json"
    metadata.write_text(
        json.dumps({"robot_relative_path": "robot.yaml"}), encoding="utf-8"
    )
    calls = []

    class Lease:
        rcc_archive = archive
        rcc_metadata = metadata

        def __enter__(self):
            calls.append(("materialized",))
            return self

        def __exit__(self, *_args):
            calls.append(("closed",))

    class Adapter:
        def acquire_rcc(self, *args):
            calls.append(("acquire", *args))

    monkeypatch.setattr(bridge, "materialize_components", lambda *_args: Lease())
    monkeypatch.setattr(
        bridge, "create_managed_hauler_adapter", lambda *_args: Adapter()
    )
    descriptor = SimpleNamespace(
        to_dict=lambda: {"components": {"rcc_environment": {}}}
    )
    restic = object()

    bridge._prepare_restored_components(
        stage, descriptor, restic, private, tmp_path / "jat"
    )

    assert [call[0] for call in calls] == ["materialized", "acquire", "closed"]
    assert calls[1][1:] == (archive, metadata, stage, robot)


def test_hydrate_allows_cache_sibling_to_destination_and_marks_before_promotion(
    tmp_path, monkeypatch
):
    from josh_room import room_store_operations

    domain_id = str(uuid.uuid4())
    dimension = bridge.DimensionConfig(
        dimension_id="minio-main",
        display_name="Synthetic MinIO",
        provider="minio",
        endpoint="https://minio.example.test:9443",
        bucket="synthetic-room-store",
        credential_profile="synthetic-profile",
        encryption_domain_id=domain_id,
        options=(("verify_tls", True),),
    )
    parent = tmp_path / "restore-parent"
    parent.mkdir()
    destination = parent / "restored"
    cache_dir = parent / "cache"
    material = SimpleNamespace(encryption_domain_id=domain_id)
    tree_id = "b" * 64
    descriptor_body = {
        "logical_jat_id": "logical-selected",
        "dimension_id": dimension.dimension_id,
        "encryption_domain_id": domain_id,
        "room_id": "room-synthetic",
        "workspace": {
            "repository_id": "a" * 64,
            "repository_format": 2,
            "snapshot_id": "c" * 64,
            "tree_id": tree_id,
        },
        "components": {
            "rcc_environment": None,
            "homebrew_recovery": None,
            "hauler_content": None,
        },
        "source": {},
        "producer": {},
    }
    descriptor = SimpleNamespace(to_dict=lambda: descriptor_body)

    class ExistingContext:
        selected_descriptor = descriptor
        catalog = SimpleNamespace(
            body={
                "revision": 2,
                "projects": {"room-synthetic": {"display_name": "Synthetic"}},
            }
        )
        repository_info = RepositoryInfo("a" * 64, 2)
        backend = object()
        private_dir = tmp_path / "private"
        store = None

        def __enter__(self):
            self.private_dir.mkdir(mode=0o700)
            return self

        def __exit__(self, *_args):
            return None

    class ExistingStore:
        def snapshot(self, snapshot_id):
            return SimpleNamespace(
                snapshot_id=snapshot_id,
                tree_id=tree_id,
                parent_snapshot_id=None,
            )

        def entries(self, _snapshot_id):
            return [
                bridge.SnapshotEntry(".", "dir", 0, 0o700, None),
                bridge.SnapshotEntry("notes.txt", "file", 5, 0o600, None),
            ]

        def restore(self, _snapshot_id, stage, **_kwargs):
            stage.mkdir()
            (stage / "notes.txt").write_text("hello", encoding="utf-8")

    store = ExistingStore()
    ExistingContext.store = store
    calls = []
    promote = room_store_operations._rename_directory_noreplace

    def checked_promote(stage, target):
        assert (stage / ".josh-room.json").is_file()
        calls.append("marker-before-promotion")
        promote(stage, target)

    monkeypatch.setattr(bridge, "_scope", lambda *_args: domain_id)
    monkeypatch.setattr(
        bridge, "_resolve_material", lambda *_args, **_kwargs: (material, None)
    )
    monkeypatch.setattr(
        bridge,
        "open_existing_room_store",
        lambda *_args, **_kwargs: ExistingContext(),
    )
    monkeypatch.setattr(
        bridge, "_repository_locator", lambda _dimension: "synthetic-repository"
    )
    monkeypatch.setattr(bridge, "_cache_directory", lambda _dimension: cache_dir)
    monkeypatch.setattr(
        bridge,
        "_private_cache",
        lambda path: path.mkdir(mode=0o700, exist_ok=True),
    )
    monkeypatch.setattr(
        bridge,
        "_prepare_restored_components",
        lambda *_args: calls.append("components"),
    )
    monkeypatch.setattr(
        room_store_operations, "_rename_directory_noreplace", checked_promote
    )

    restored = bridge.hydrate_room_store(
        tmp_path / "instance",
        dimension,
        "room-synthetic",
        destination,
        material,
        snapshot_id="logical-selected",
    )

    assert cache_dir.is_dir()
    assert destination.joinpath("notes.txt").read_text(encoding="utf-8") == "hello"
    assert calls == ["components", "marker-before-promotion"]
    assert restored["destination"] == str(destination)


@pytest.mark.parametrize("provider", ["minio", "r2"])
def test_native_room_store_cache_mismatch_remains_fatal(monkeypatch, provider):
    monkeypatch.setattr(keyring, "lookup_room_store_secret", lambda *_args: "wrong-secret")
    with pytest.raises(bridge.RoomStoreBridgeError, match="does not match"):
        bridge._verify_native_room_store_cache(SimpleNamespace(provider=provider), "domain", 1, "secret")


@pytest.mark.parametrize("provider", ["minio", "s3"])
def test_fresh_client_can_open_with_authenticated_remote_room_store_secret(monkeypatch, provider):
    def missing(*_args):
        raise keyring.NativeSecretNotFound("no matching entry")

    monkeypatch.setattr(keyring, "lookup_room_store_secret", missing)
    bridge._verify_native_room_store_cache(SimpleNamespace(provider=provider), "domain", 1, "secret")
    with pytest.raises(keyring.NativeSecretNotFound):
        bridge._verify_native_room_store_cache(SimpleNamespace(provider="r2"), "domain", 1, "secret")


def test_r2_authenticated_material_needs_no_unavailable_native_cache(monkeypatch):
    monkeypatch.setattr(keyring, "available", lambda: False)
    bridge._verify_native_room_store_cache(
        SimpleNamespace(provider="r2"), "00000000-0000-4000-8000-000000000001", 1, "secret"
    )


@pytest.mark.parametrize("provider", ["minio", "r2"])
def test_native_room_store_cache_read_error_remains_fatal(monkeypatch, provider):
    def fail_read(*_args):
        raise RuntimeError("synthetic native read failure")

    monkeypatch.setattr(keyring, "lookup_room_store_secret", fail_read)
    with pytest.raises(RuntimeError, match="native read failure"):
        bridge._verify_native_room_store_cache(SimpleNamespace(provider=provider), "domain", 1, "secret")


def test_save_preview_repair_error_carries_digest_for_extension_approval(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    records = (StaleWorktreeRecord(
        str(workspace / "repo"),
        str(workspace / "repo" / ".git" / "worktrees" / "stale"),
        str(workspace / "stale-worktree"),
    ),)

    class SyntheticRoomStoreOperations:
        def preview(self):
            raise bridge.RoomStoreOperationsError("Git storage is not self-contained: linked worktrees")

    monkeypatch.setattr(bridge, "_resolve_material", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(bridge, "_operation_inputs", lambda *_args: (workspace, "domain", object()))
    monkeypatch.setattr(bridge, "_verified_restic_executable", lambda **_kwargs: tmp_path / "restic")
    monkeypatch.setattr(bridge, "_private_operation_directory", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(bridge, "_build_operations", lambda **_kwargs: (SyntheticRoomStoreOperations(), {}, None))
    monkeypatch.setattr(bridge, "inspect_workspace", lambda _workspace: records)

    with pytest.raises(bridge.RoomStoreBridgeError) as caught:
        bridge.preview_room_store(
            tmp_path / "instance", object(), "synthetic-room", workspace, None, components=[],
        )

    result = caught.value.result
    assert caught.value.code == "stale-worktree-repair-available"
    assert result["repair_records"] == [records[0].to_dict()]
    assert result["proposal_digest"] == proposal_digest(records)


def test_save_preview_preserves_workspace_validation_diagnostic(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    class SyntheticRoomStoreOperations:
        def preview(self):
            raise WorkspaceValidationError(
                "Git storage is not self-contained; linked worktrees are unsupported"
            )

    monkeypatch.setattr(bridge, "_resolve_material", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(bridge, "_operation_inputs", lambda *_args: (workspace, "domain", object()))
    monkeypatch.setattr(bridge, "_verified_restic_executable", lambda **_kwargs: tmp_path / "restic")
    monkeypatch.setattr(bridge, "_private_operation_directory", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(bridge, "_build_operations", lambda **_kwargs: (SyntheticRoomStoreOperations(), {}, None))

    with pytest.raises(bridge.RoomStoreBridgeError) as caught:
        bridge.preview_room_store(
            tmp_path / "instance", object(), "synthetic-room", workspace, None, components=[],
        )

    assert caught.value.code == "preview-invalid"
    assert caught.value.result["diagnostic"] == (
        "Git storage is not self-contained; linked worktrees are unsupported"
    )


def test_explicit_selection_omits_rcc_and_preserves_historical_descriptor(tmp_path, monkeypatch):
    from josh_room.component_selection import COMPONENTS

    dimension, material, _backend, *_ = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "synthetic.txt").write_text("synthetic workspace")
    request = {"format_version": 1, "components": dict.fromkeys(COMPONENTS, "keep")}
    first = bridge.save_room_store(tmp_path / "instance", dimension, "synthetic-room", workspace, material, components=[], component_selection=request)
    assert first["status"] == "saved"
    # A newly present robot must not override an explicit omit or invoke RCC.
    (workspace / "robot.yaml").write_text("synthetic: invalid-robot\n")
    request["components"]["rcc_environment"] = "omit"
    preview = bridge.preview_room_store(tmp_path / "instance", dimension, "synthetic-room", workspace, material, components=[], component_selection=request)
    assert preview["component_plan"]["rcc_environment"]["state"] == "excluded"
    assert preview["rcc_capture_pending"] is False
    second = bridge.save_room_store(tmp_path / "instance", dimension, "synthetic-room", workspace, material, components=[], component_selection=request)
    assert second["status"] == "saved"
    assert second["component_receipt"]["rcc_environment"]["status"] == "excluded"
    third = bridge.save_room_store(tmp_path / "instance", dimension, "synthetic-room", workspace, material, components=[], component_selection=request)
    assert third["status"] == "already-saved"
    assert third["component_selection_sha256"] == preview["component_selection_sha256"]
    assert first["snapshot_id"] != second["snapshot_id"]


def test_component_preview_token_refuses_new_latest_before_capture(tmp_path, monkeypatch):
    from josh_room.component_selection import COMPONENTS
    dimension, material, _backend, *_ = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'notes.txt').write_text('synthetic one')
    request = {'format_version': 1, 'components': dict.fromkeys(COMPONENTS, 'keep')}
    preview = bridge.preview_room_store(tmp_path / 'instance', dimension, 'synthetic-room', workspace, material, components=[], component_selection=request)
    from josh_room.cli import _bounded_json_result
    preview = json.loads(json.dumps(_bounded_json_result(preview)))
    assert len(preview['component_plan_token']) == 64
    first = bridge.save_room_store(tmp_path / 'instance', dimension, 'synthetic-room', workspace, material, components=[], component_selection=request, component_plan_token=preview['component_plan_token'])
    assert first['status'] == 'saved'
    with pytest.raises(bridge.RoomStoreBridgeError, match='stale'):
        bridge.save_room_store(tmp_path / 'instance', dimension, 'synthetic-room', workspace, material, components=[], component_selection=request, component_plan_token=preview['component_plan_token'])


def test_changed_selected_homebrew_bytes_bypass_noop_and_omit_keeps_history(tmp_path, monkeypatch):
    from josh_room.component_selection import COMPONENTS
    from josh_room.room_store_homebrew import prepare_recipe_archive
    dimension, material, backend, *_ = _fixture(tmp_path, monkeypatch)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'notes.txt').write_text('unchanged synthetic workspace')
    recipe = tmp_path / 'recipe'
    recipe.mkdir()
    (recipe / 'Brewfile').write_text('brew "hello"\n')
    archive = prepare_recipe_archive(recipe, tmp_path / 'synthetic.tar.zst')

    class FixtureValidator:
        def validate_brew_archive(self, path):
            # This test qualifies Restic and selection semantics, not managed JAT.
            assert path.name == 'homebrew-recovery.tar.zst'
            assert path.stat().st_size > 0

    monkeypatch.setattr(bridge, 'create_managed_hauler_adapter', lambda *_args, **_kwargs: FixtureValidator())
    request = {'format_version': 1, 'components': {**dict.fromkeys(COMPONENTS, 'keep'), 'homebrew_recovery': 'refresh'}}

    def save(selected, **options):
        return bridge.save_room_store(tmp_path / 'instance', dimension, 'synthetic-room', workspace, material, components=[], component_selection=selected, **options)

    first = save(request, homebrew_archive=archive, jat_root=tmp_path / 'fixture-jat')
    assert first['status'] == 'saved'
    assert save(request, homebrew_archive=archive, jat_root=tmp_path / 'fixture-jat')['status'] == 'already-saved'
    (recipe / 'Brewfile').write_text('brew "jq"\n')
    archive.unlink()
    prepare_recipe_archive(recipe, archive)
    changed = save(request, homebrew_archive=archive, jat_root=tmp_path / 'fixture-jat')
    assert changed['status'] == 'saved'
    assert changed['workspace_signature'] == first['workspace_signature']
    assert changed['component_receipt']['homebrew_recovery']['reference']['archive_sha256'] != first['component_receipt']['homebrew_recovery']['reference']['archive_sha256']
    keep = {'format_version': 1, 'components': dict.fromkeys(COMPONENTS, 'keep')}
    assert save(keep)['status'] == 'already-saved'
    historical_objects = set(backend.objects)
    omit = {'format_version': 1, 'components': {**keep['components'], 'homebrew_recovery': 'omit'}}
    omitted = save(omit)
    assert omitted['status'] == 'saved'
    assert omitted['component_receipt']['homebrew_recovery']['status'] == 'excluded'
    assert historical_objects <= set(backend.objects)


def test_restore_progress_reporter_publishes_whole_percent_changes(monkeypatch):
    from josh_room import room_store_bridge as bridge
    from josh_room.restic_store import RestoreProgress

    published = []
    monkeypatch.setattr(
        bridge, "report_progress", lambda stage, message, **kw: published.append((stage, message, kw))
    )
    report = bridge._restore_progress_reporter()
    for done in (None, 0, 10, 14, 50, 1000):
        report(RestoreProgress(None, None, done, 1000))
    report(RestoreProgress(None, None, 5, 0))

    assert [message for _, message, _ in published] == [
        "Restoring Room workspace • 0%",
        "Restoring Room workspace • 1%",
        "Restoring Room workspace • 5%",
        "Restoring Room workspace • 100%",
    ]
    assert {stage for stage, _, _ in published} == {"restore"}
    assert published[-1][2] == {"current": 1000, "total": 1000}

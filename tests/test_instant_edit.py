import base64
import hashlib
import io
import json
import shutil
import subprocess
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from josh_room.instant_edit import EditError, EditObjects, InstantEdit, managed_edit


class ConditionalStorage:
    def __init__(self):
        self.objects = {}
        self.deny_write = False
        self.lose_response = False
        self.deny_read = False

    def get_object(self, *, Bucket, Key):
        if self.deny_read:
            raise EndpointConnectionError(endpoint_url="http://127.0.0.1")
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body = self.objects[Key]
        return {"Body": io.BytesIO(body), "ContentLength": len(body), "ETag": self.etag(body)}

    def put_object(self, *, Bucket, Key, Body, ContentLength, IfNoneMatch=None, IfMatch=None):
        if self.deny_write:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
        assert ContentLength == len(Body)
        current = self.objects.get(Key)
        condition_holds = IfNoneMatch == "*" if current is None else IfMatch == self.etag(current)
        if not condition_holds:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body
        if self.lose_response:
            self.deny_read = True
            raise EndpointConnectionError(endpoint_url="http://127.0.0.1")

    @staticmethod
    def etag(body):
        return '"' + hashlib.sha256(body).hexdigest() + '"'


@pytest.fixture
def edit_session(tmp_path):
    if not shutil.which("age") or not shutil.which("age-keygen"):
        pytest.skip("age and age-keygen are required")
    identity = tmp_path / "operational"
    recovery = tmp_path / "recovery"
    for path in (identity, recovery):
        subprocess.run(["age-keygen", "-o", path], check=True, capture_output=True)
    operational, offline = (
        subprocess.check_output(["age-keygen", "-y", path], text=True).strip()
        for path in (identity, recovery)
    )
    keyset = SimpleNamespace(
        operational_identity=identity.read_text().splitlines()[-1], recovery_recipients=(offline,),
    )
    material = SimpleNamespace(identity=identity, keyset=keyset, recipient=operational)
    storage = ConditionalStorage()
    backend = SimpleNamespace(client=storage, config=SimpleNamespace(bucket="synthetic"))
    record = {
        "dimension_id": "synthetic", "encryption_domain_id": "synthetic-domain",
        "room_id": "synthetic-room", "snapshot_id": "a" * 64, "repository_id": "b" * 64, "tree_id": "c" * 64,
        "workspace_snapshot_id": "d" * 64, "ciphertext_sha256": "e" * 64,
    }

    def edit(pin=record):
        return InstantEdit(EditObjects(backend, material), pin, lambda: pytest.fail("Restic opened"))

    source = edit()
    path = "private-synthetic/entry.txt"
    header = source._header("entry", path)
    contents = "base text\n"
    original = hashlib.sha256(contents.encode()).hexdigest()
    storage.objects[source.objects.key("entry", header)] = source.objects.encode(header, contents, original)
    return edit, storage, path, contents, recovery


def test_managed_controller_commits_a_pinned_version_across_requests(edit_session, monkeypatch, tmp_path):
    edit, storage, path, original, _offline = edit_session
    record = edit().record

    @contextmanager
    def open_edit(_instance, _dimension, _project, snapshot, **_kwargs):
        assert snapshot in {"latest", record["snapshot_id"]}
        yield edit()

    monkeypatch.setattr("josh_room.instant_edit.open_published_edit", open_edit)
    dimension = SimpleNamespace(provider="minio")

    def request(action, body, snapshot=record["snapshot_id"]):
        return managed_edit(tmp_path, dimension, record["room_id"], snapshot, action,
                            io.BytesIO(json.dumps(body).encode()))

    opened = request("open", {"path": path}, "latest")
    assert base64.b64decode(opened["text_b64"]).decode() == original
    assert opened["snapshot_id"] == record["snapshot_id"]
    edited = base64.b64encode(b"new edit\n").decode()
    body = {"path": path, "version": opened["version"], "text_b64": edited}
    with pytest.raises(EditError, match="exact recovery point"):
        request("commit", body, "latest")
    with pytest.raises(EditError, match="does not match this pinned file"):
        request("commit", {**body, "path": "other.txt"})
    storage.deny_write = True
    with pytest.raises(EditError, match="could not confirm"):
        request("commit", body)
    storage.deny_write = False
    committed = request("commit", body)
    assert committed["version"] != opened["version"]
    with pytest.raises(EditError, match="Another writer"):
        request("commit", body)
    assert request("open", {"path": path}) == {**committed, "text_b64": edited}


def test_catalog_commit_checks_pin_without_preparing_the_payload_store(edit_session, monkeypatch, tmp_path):
    new_edit, storage, path, original, _offline = edit_session
    ordinary = new_edit()
    record = ordinary.record
    namespace = "f" * 32
    catalog = InstantEdit(ordinary.objects, record, None, namespace=namespace)
    catalog.open_files[path] = (hashlib.sha256(original.encode()).hexdigest(), None)
    version = catalog.version(path)
    authority = SimpleNamespace(backend=ordinary.objects.backend)
    admitted = True

    @contextmanager
    def runtime(_instance, _dimension, _material, actual_namespace, *, authority_only, memory_only, backend):
        assert (actual_namespace, authority_only, memory_only) == (namespace, True, True)
        yield authority, None, None

    def resolve(actual_namespace, room, snapshot, actual_authority):
        assert (actual_namespace, room, snapshot, actual_authority) == (
            namespace, record["room_id"], record["snapshot_id"], authority,
        )
        if not admitted:
            raise ValueError("selected Catalog recovery point is not committed")
        return None, None, record, None

    monkeypatch.setattr("josh_room.instant_edit._create_backend", lambda *_args: authority.backend)
    monkeypatch.setattr("josh_room.instant_edit.resolve_encryption_material", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("josh_room.composition_lifecycle.provider_runtime", runtime)
    monkeypatch.setattr("josh_room.composition_updates.resolve_catalog_snapshot", resolve)
    monkeypatch.setattr("josh_room.instant_edit.EditObjects", lambda *_args: ordinary.objects)

    def commit():
        frame = {"path": path, "version": version, "text_b64": base64.b64encode(b"saved\n").decode()}
        return managed_edit(
            tmp_path, SimpleNamespace(provider="minio"), record["room_id"], record["snapshot_id"],
            "commit", io.BytesIO(json.dumps(frame).encode()), namespace=namespace,
        )

    admitted = False
    with pytest.raises(ValueError, match="not committed"):
        commit()
    draft_keys = [key for key in storage.objects if "/draft/" in key]
    assert draft_keys == []
    admitted = True
    result = commit()
    assert result["ok"] and result["version"] != version
    with pytest.raises(EditError, match="Another writer"):
        commit()


def test_catalog_drafts_bind_namespace_and_do_not_alias_room_drafts(edit_session):
    edit, storage, path, original, offline = edit_session
    ordinary = edit()
    namespace = "f" * 32
    catalog = InstantEdit(ordinary.objects, ordinary.record, ordinary.open_snapshot, namespace=namespace)
    header = catalog._header("entry", path)
    storage.objects[catalog.objects.key("entry", header)] = catalog.objects.encode(
        header, original, hashlib.sha256(original.encode()).hexdigest(),
    )
    assert ordinary.open(path) == catalog.open(path) == original
    with pytest.raises(EditError, match="does not match this pinned file"):
        catalog.save_version(path, "other scope", ordinary.version(path))
    catalog.save_version(path, "catalog text", catalog.version(path))
    assert catalog.last_draft.startswith(f"composition/v1/{namespace}/edit/v2/draft/")
    assert ordinary.open(path) == original
    recovered = json.loads(subprocess.check_output(["age", "-d", "-i", offline], input=storage.objects[catalog.last_draft]))
    assert recovered["namespace"] == namespace and recovered["text"] == "catalog text"


def test_pinned_remote_edit_survives_without_any_client_state(edit_session):
    edit, storage, path, original, offline = edit_session
    writer, stale = edit(), edit()
    assert writer.open(path) == stale.open(path) == original
    writer.save(path, "saved from Neovim\n")
    draft = storage.objects[writer.last_draft]
    assert path.encode() not in draft
    recovered = json.loads(subprocess.check_output(["age", "-d", "-i", offline], input=draft))
    assert recovered["path"] == path
    assert recovered["snapshot_id"] == writer.record["snapshot_id"]
    assert recovered["original_sha256"] == hashlib.sha256(original.encode()).hexdigest()
    assert recovered["text"] == edit().open(path) == "saved from Neovim\n"
    with pytest.raises(EditError, match="Another writer"):
        stale.save(path, "stale\n")
    assert storage.objects[writer.last_draft] == draft


def test_failed_write_and_lost_response_leave_retryable_buffer(edit_session):
    edit, storage, path, original, _offline = edit_session
    writer = edit()
    assert writer.open(path) == original
    storage.deny_write = True
    with pytest.raises(EditError, match="could not confirm"):
        writer.save(path, "edit")
    assert edit().open(path) == original
    storage.deny_write = False
    storage.lose_response = True
    with pytest.raises(EditError, match="could not confirm"):
        writer.save(path, "edit")
    storage.lose_response = storage.deny_read = False
    writer.save(path, "edit")
    assert edit().open(path) == "edit"


def test_entry_ciphertext_is_bound_to_the_pin(edit_session):
    edit, storage, path, _original, _offline = edit_session
    session = edit()
    original_key = session.objects.key("entry", session._header("entry", path))
    moved = edit({**session.record, "snapshot_id": "d" * 64})
    storage.objects[moved.objects.key("entry", moved._header("entry", path))] = storage.objects[original_key]
    with pytest.raises(EditError, match="does not match the pinned file"):
        moved.open(path)


def _age_encrypt(raw: bytes, recipients: list[str]) -> bytes:
    flags = [flag for recipient in recipients for flag in ("-r", recipient)]
    return subprocess.run(["age", *flags], input=raw, capture_output=True, check=True).stdout


def _session_fixture(tmp_path):
    from josh_room import config, encryption_domain
    from josh_room.catalog import Catalog
    from josh_room.logical_jat import LogicalJat

    if not shutil.which("age") or not shutil.which("age-keygen"):
        pytest.skip("age and age-keygen are required")
    op_path = tmp_path / "op.key"
    rec_path = tmp_path / "rec.key"
    for p in (op_path, rec_path):
        subprocess.run(["age-keygen", "-o", str(p)], check=True, capture_output=True)
        p.chmod(0o600)
    op_rec = subprocess.check_output(["age-keygen", "-y", str(op_path)], text=True).strip()
    rec_rec = subprocess.check_output(["age-keygen", "-y", str(rec_path)], text=True).strip()
    op_secret = next(line for line in op_path.read_text().splitlines() if not line.startswith("#"))
    dim_id = "dimension"
    bucket = "synth-bucket"
    endpoint = "http://127.0.0.1:19400"
    repo_id = "b" * 64
    ws_snap_id = "d" * 64
    tree_blob = json.dumps({"nodes": [{"name": "README.md", "type": "file", "size": 12}]}).encode()
    tree_id = hashlib.sha256(tree_blob).hexdigest()
    snap_id = "a" * 32
    keyset = (
        encryption_domain.EncryptionKeyset.create(
            provider="minio",
            endpoint=endpoint,
            bucket=bucket,
            operational_identity=op_secret,
            operational_recipient=op_rec,
            recovery_recipients=[rec_rec],
        )
        .upgrade_for_room_store()
        .bind_repository(repo_id, expected_generation=1)
    )
    dimension = config.DimensionConfig(
        dimension_id=dim_id,
        display_name="Synthetic MinIO",
        provider="minio",
        connection_id="connection",
        endpoint=endpoint,
        bucket=bucket,
        credential_profile="synth-cred",
        encryption_domain_id=keyset.encryption_domain_id,
        options=(("verify_tls", True),),
    )

    class TrackedStorage(ConditionalStorage):
        def __init__(self):
            super().__init__()
            self.gets = []

        def get_object(self, *, Bucket, Key):
            self.gets.append(Key)
            return super().get_object(Bucket=Bucket, Key=Key)

        def list_objects_v2(self, *, Bucket, Prefix="", Delimiter="", MaxKeys=16, ContinuationToken=None):
            if Delimiter == "/":
                prefixes = sorted({
                    key[: key.index("/", len(Prefix)) + 1]
                    for key in self.objects
                    if key.startswith(Prefix) and "/" in key[len(Prefix):]
                })
                return {"CommonPrefixes": [{"Prefix": p} for p in prefixes[:MaxKeys]], "IsTruncated": False}
            return {"Contents": [], "IsTruncated": False}

    storage = TrackedStorage()
    raw_keyset = keyset.to_json()
    storage.objects[encryption_domain.KEYSET_CONTROL_KEY] = (
        raw_keyset if isinstance(raw_keyset, bytes) else raw_keyset.encode("utf-8")
    )
    descriptor = {
        "format_version": 1,
        "payload_kind": "room-store-v1",
        "logical_jat_id": snap_id,
        "dimension_id": dim_id,
        "encryption_domain_id": keyset.encryption_domain_id,
        "room_id": "room-a",
        "created_at": "2026-12-07T00:00:00Z",
        "capture_mode": "source-only",
        "capture_policy_sha256": "1" * 64,
        "workspace": {
            "engine": "restic",
            "repository_id": repo_id,
            "repository_format": 2,
            "snapshot_id": ws_snap_id,
            "tree_id": tree_id,
            "source_path": ".",
            "logical_bytes": 12,
            "data_added": 12,
            "data_added_packed": 12,
        },
        "components": {"rcc_environment": None, "homebrew_recovery": None, "hauler_content": None},
        "source": {},
        "producer": {
            "josh_room_version": "1.0.7",
            "restic_version": "0.19.1",
            "source_platform": "linux-x64",
            "restore_platforms": ["linux-x64"],
        },
    }
    LogicalJat.from_dict(descriptor)
    desc_cipher = _age_encrypt(json.dumps(descriptor, sort_keys=True).encode(), [op_rec, rec_rec])
    desc_sha = hashlib.sha256(desc_cipher).hexdigest()
    desc_key = f"objects/sha256/{desc_sha}"
    storage.objects[desc_key] = desc_cipher
    catalog_body = {
        "format_version": 3,
        "dimension_id": dim_id,
        "encryption_domain_id": keyset.encryption_domain_id,
        "revision": 1,
        "projects": {
            "room-a": {
                "display_name": "Room A",
                "latest": snap_id,
                "snapshots": {
                    snap_id: {
                        "snapshot_id": snap_id,
                        "created_at": "2026-12-07T00:00:00Z",
                        "payload_kind": "room-store-v1",
                        "object_key": desc_key,
                        "ciphertext_sha256": desc_sha,
                        "ciphertext_size": len(desc_cipher),
                        "dimension_id": dim_id,
                        "encryption_domain_id": keyset.encryption_domain_id,
                        "room_id": "room-a",
                        "repository_id": repo_id,
                        "repository_format": 2,
                        "workspace_snapshot_id": ws_snap_id,
                        "tree_id": tree_id,
                        "capture_policy_sha256": "1" * 64,
                        "workspace_signature": "2" * 64,
                        "signature_algorithm": "josh-room-stat-v1",
                        "logical_bytes": 12,
                        "data_added": 12,
                        "data_added_packed": 12,
                        "component_refs": {"rcc_environment": None, "homebrew_recovery": None, "hauler_content": None},
                    }
                },
            }
        },
    }
    Catalog.from_body(catalog_body, dim_id, keyset.encryption_domain_id)
    storage.objects["catalog.jroom.age"] = _age_encrypt(
        json.dumps(catalog_body, sort_keys=True).encode(), [op_rec, rec_rec]
    )

    class Backend:
        def __init__(self):
            self.client = storage
            self.config = SimpleNamespace(
                bucket=bucket, catalog_key="catalog.jroom.age",
                endpoint=endpoint, verify_tls=True, ca_bundle=None,
            )

        def read_control(self, key, max_bytes):
            try:
                resp = self.client.get_object(Bucket=bucket, Key=key)
            except ClientError:
                return None, None
            with resp["Body"] as stream:
                return stream.read(max_bytes + 1), resp["ETag"]

    class FakeStore:
        def __init__(self, r_id=repo_id):
            self.repository_info = SimpleNamespace(repository_id=r_id, repository_format=2)

        def snapshot(self, sid):
            return SimpleNamespace(snapshot_id=sid, tree_id=tree_id)

        def _capture(self, args):
            assert args[:2] == ["cat", "blob"]
            return 0, tree_blob

        def read_snapshot_file(self, _sid, _tid, _path, *, max_bytes):
            return b"hello world\n"

        def open_existing(self, read_only=False):
            return self.repository_info

        def bind_exact_reader(self, expected):
            return expected

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

    class Registry:
        def select(self, ident):
            assert ident == dim_id
            return dimension

        def __iter__(self):
            return iter([(dim_id, dimension)])

    return SimpleNamespace(
        dimension=dimension,
        storage=storage,
        backend_cls=Backend,
        store_cls=FakeStore,
        registry=Registry(),
        snap_id=snap_id,
        keyset=keyset,
        catalog_body=catalog_body,
        op_rec=op_rec,
        rec_rec=rec_rec,
        rec_path=rec_path,
        desc_key=desc_key,
    )


def _drive_foreground(instance, frames, registry, on_after_open=None):
    import os
    import sys
    import threading

    from josh_room.instant_edit import room_file_session

    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    responses = []

    def driver():
        version = None
        with os.fdopen(w_in, "wb", buffering=0) as writer, os.fdopen(r_out, "rb", buffering=0) as reader:
            for frame in frames:
                payload = json.loads(json.dumps(frame))
                if payload.get("action") == "commit":
                    payload["body"]["version"] = version
                writer.write((json.dumps(payload) + "\n").encode())
                if payload.get("action") == "close":
                    break
                reply = json.loads(reader.readline())
                responses.append(reply)
                if payload.get("action") == "open" and reply.get("ok"):
                    version = reply["version"]
                    if on_after_open is not None:
                        on_after_open()

    thread = threading.Thread(target=driver)
    thread.start()
    saved = sys.stdout
    try:
        with (
            pytest.MonkeyPatch.context() as patch,
            os.fdopen(r_in, "rb", buffering=0) as in_s,
            os.fdopen(w_out, "w", encoding="utf-8", buffering=1) as out_s,
        ):
            patch.setattr("josh_room.config.private_config", dict)
            patch.setattr("josh_room.config.DimensionRegistry", lambda _c: registry)
            sys.stdout = out_s
            rc = room_file_session(instance, in_s, foreground=True)
    finally:
        sys.stdout = saved
    thread.join(timeout=10)
    return rc, responses


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="native Room editing uses Linux memfd")
def test_foreground_session_reuses_selection_reads_and_revalidates_fresh_on_commit(tmp_path, monkeypatch):
    import os

    from josh_room import encryption_domain, instant_edit, private_paths

    fx = _session_fixture(tmp_path)
    backends = []
    opened_fds = []
    real_open = private_paths.AnonymousSecret.open

    @contextmanager
    def tracked_secret(data):
        with real_open(data) as secret:
            opened_fds.append(secret.fd)
            yield secret

    monkeypatch.setattr(private_paths.AnonymousSecret, "open", staticmethod(tracked_secret))
    monkeypatch.setattr(instant_edit, "_create_backend", lambda *_a: (backends.append(1), fx.backend_cls())[1])

    @contextmanager
    def open_pinned(*_a, **_kw):
        yield fx.store_cls()

    monkeypatch.setattr(instant_edit, "open_pinned_room_store_files", open_pinned)
    frames = [
        {"action": "choices"},
        {"action": "list", "project": "room-a", "dimension": fx.dimension.dimension_id,
         "snapshot": "latest", "namespace": None, "body": {"path": ".", "offset": 0}},
        {"action": "open", "project": "room-a", "dimension": fx.dimension.dimension_id,
         "snapshot": fx.snap_id, "namespace": None, "body": {"path": "README.md"}},
        {"action": "commit", "project": "room-a", "dimension": fx.dimension.dimension_id,
         "snapshot": fx.snap_id, "namespace": None,
         "body": {"path": "README.md", "version": "", "text_b64": base64.b64encode(b"updated\n").decode()}},
    ]
    rc, responses = _drive_foreground(tmp_path / "inst", frames, fx.registry)
    assert rc == 0
    assert [r["ok"] for r in responses] == [True, True, True, True]
    # 1 backend for selection (choices+list+open), 1 fresh backend on commit.
    assert len(backends) == 2
    # 1 keyset/catalog read during selection, 1 fresh keyset/catalog read on commit.
    assert fx.storage.gets.count(encryption_domain.KEYSET_CONTROL_KEY) == 2
    assert fx.storage.gets.count("catalog.jroom.age") == 2
    assert fx.storage.gets.count(fx.desc_key) == 1
    # AnonymousSecret was created once and closed on session exit.
    assert len(opened_fds) == 1
    with pytest.raises(OSError):
        os.fstat(opened_fds[0])
    # Offline recovery identity decrypts the committed draft cleanly.
    draft_keys = [k for k in fx.storage.objects if k.startswith("edit/v2/draft/")]
    assert len(draft_keys) == 1
    recovered = json.loads(subprocess.check_output(
        ["age", "-d", "-i", str(fx.rec_path)], input=fx.storage.objects[draft_keys[0]]
    ))
    assert recovered["text"] == "updated\n" and recovered["snapshot_id"] == fx.snap_id


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="native Room editing uses Linux memfd")
@pytest.mark.parametrize("mutation", ["snapshot_removed", "credentials_revoked", "keyset_rotated"])
def test_foreground_session_commit_fails_closed_on_freshness_mutation(tmp_path, monkeypatch, mutation):
    from josh_room import encryption_domain, instant_edit

    fx = _session_fixture(tmp_path)
    revoke_backend = False

    def create_backend(*_a):
        if revoke_backend:
            raise RuntimeError("credentials revoked")
        return fx.backend_cls()

    @contextmanager
    def open_pinned(*_a, **_kw):
        yield fx.store_cls()

    monkeypatch.setattr(instant_edit, "_create_backend", create_backend)
    monkeypatch.setattr(instant_edit, "open_pinned_room_store_files", open_pinned)

    def mutate_before_commit():
        nonlocal revoke_backend
        if mutation == "snapshot_removed":
            empty_catalog = {**fx.catalog_body, "projects": {}}
            fx.storage.objects["catalog.jroom.age"] = _age_encrypt(
                json.dumps(empty_catalog, sort_keys=True).encode(), [fx.op_rec, fx.rec_rec]
            )
        elif mutation == "credentials_revoked":
            revoke_backend = True
        elif mutation == "keyset_rotated":
            new_op = tmp_path / "rotated.key"
            subprocess.run(["age-keygen", "-o", str(new_op)], check=True, capture_output=True)
            new_op.chmod(0o600)
            new_rec = subprocess.check_output(["age-keygen", "-y", str(new_op)], text=True).strip()
            new_secret = next(line for line in new_op.read_text().splitlines() if not line.startswith("#"))
            rotated = encryption_domain.EncryptionKeyset.create(
                provider="minio",
                endpoint=fx.dimension.endpoint,
                bucket=fx.dimension.bucket,
                operational_identity=new_secret,
                operational_recipient=new_rec,
                recovery_recipients=[fx.rec_rec],
                encryption_domain_id=fx.keyset.encryption_domain_id,
                key_generation=fx.keyset.key_generation + 1,
            ).upgrade_for_room_store().bind_repository(fx.keyset.room_store.repository_id, expected_generation=1)
            raw = rotated.to_json()
            fx.storage.objects[encryption_domain.KEYSET_CONTROL_KEY] = raw if isinstance(raw, bytes) else raw.encode()

    frames = [
        {"action": "open", "project": "room-a", "dimension": fx.dimension.dimension_id,
         "snapshot": fx.snap_id, "namespace": None, "body": {"path": "README.md"}},
        {"action": "commit", "project": "room-a", "dimension": fx.dimension.dimension_id,
         "snapshot": fx.snap_id, "namespace": None,
         "body": {"path": "README.md", "version": "", "text_b64": base64.b64encode(b"blocked\n").decode()}},
    ]
    rc, responses = _drive_foreground(tmp_path / "inst", frames, fx.registry, on_after_open=mutate_before_commit)
    assert rc == 0
    assert [r["ok"] for r in responses] == [True, False]
    assert [k for k in fx.storage.objects if k.startswith("edit/v2/draft/")] == []


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="native Room editing uses Linux memfd")
def test_catalog_resolution_reads_authority_once_and_rejects_retired_commit(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from pathlib import Path

    from test_composition_safety import fixture as comp_fixture

    from josh_room import instant_edit, room_store_bridge
    from josh_room.auth import resolve_encryption_material
    from josh_room.composition_authority import CompositionAuthority, dimension_binding
    from josh_room.composition_updates import resolve_catalog_snapshot
    from josh_room.logical_jat import LogicalJat

    fx = _session_fixture(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-cfg"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    namespace = "f" * 32
    comp_state, comp_descs, _ = comp_fixture()
    cat_repo_id = comp_state["scope"]["repository_id"]
    comp_state["scope"]["dimension_id"] = fx.dimension.dimension_id
    comp_state["scope"]["encryption_domain_id"] = fx.keyset.encryption_domain_id
    comp_state["dimension_catalog"]["dimension_id"] = fx.dimension.dimension_id
    comp_state["dimension_catalog"]["encryption_domain_id"] = fx.keyset.encryption_domain_id
    op = comp_state["operations"]["operation"]
    for (r_id, s_id), desc_obj in comp_descs.items():
        d_body = desc_obj.to_dict()
        d_body["dimension_id"] = fx.dimension.dimension_id
        d_body["encryption_domain_id"] = fx.keyset.encryption_domain_id
        LogicalJat.from_dict(d_body)
        d_cipher = _age_encrypt(json.dumps(d_body, sort_keys=True).encode(), [fx.op_rec, fx.rec_rec])
        d_sha = hashlib.sha256(d_cipher).hexdigest()
        d_key = f"objects/sha256/{d_sha}"
        fx.storage.objects[f"composition/v1/{namespace}/{d_key}"] = d_cipher
        rec = comp_state["dimension_catalog"]["projects"][r_id]["snapshots"][s_id]
        rec.update(
            dimension_id=fx.dimension.dimension_id,
            encryption_domain_id=fx.keyset.encryption_domain_id,
            object_key=d_key,
            ciphertext_sha256=d_sha,
            ciphertext_size=len(d_cipher),
        )
        if op["parent_pin"]["room_id"] == r_id and op["parent_pin"]["logical_jat_id"] == s_id:
            op["parent_pin"]["descriptor_sha256"] = d_sha
        for cpin in op["child_pins"].values():
            if cpin["room_id"] == r_id and cpin["logical_jat_id"] == s_id:
                cpin["descriptor_sha256"] = d_sha
    authority_key = f"composition/v1/{namespace}/authority.age"
    authority_body = {
        "format": "composition-authority-v1",
        "namespace": namespace,
        "binding": dimension_binding(fx.dimension, fx.keyset.encryption_domain_id),
        "request": "req-1",
        "secret": base64.urlsafe_b64encode(b"s" * 32).decode().rstrip("="),
        "repository_id": cat_repo_id,
        "capture_claims": {},
        "state": comp_state,
    }
    fx.storage.objects[authority_key] = _age_encrypt(
        json.dumps(authority_body, sort_keys=True).encode(), [fx.op_rec, fx.rec_rec]
    )
    parent_room = op["parent_pin"]["room_id"]
    parent_snap = op["parent_pin"]["logical_jat_id"]

    monkeypatch.setattr(instant_edit, "_create_backend", lambda *_a: fx.backend_cls())
    monkeypatch.setattr(room_store_bridge, "_create_backend", lambda *_a: fx.backend_cls())
    monkeypatch.setattr(room_store_bridge, "_restic_store_factory", lambda **_kw: fx.store_cls(cat_repo_id))
    monkeypatch.setattr(room_store_bridge, "_verified_restic_executable", lambda **_kw: Path("/bin/true"))
    monkeypatch.setattr(room_store_bridge, "_provider_environment", lambda _d: {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b"})

    # 1) Direct resolve_catalog_snapshot reads authority.age exactly once (not 3x).
    fx.storage.gets.clear()
    with ExitStack() as scope:
        mat = resolve_encryption_material(fx.dimension, fx.backend_cls(), allow_initialize=False, identity_scope=scope)
        auth_obj = CompositionAuthority(fx.backend_cls(), fx.dimension, namespace, mat, tmp_path, memory_only=True)
        resolve_catalog_snapshot(namespace, parent_room, parent_snap, auth_obj)
    assert fx.storage.gets.count(authority_key) == 1

    # 2) Foreground choices -> open -> commit reads authority.age twice total (1 discovery + 1 fresh commit),
    # and retiring the Catalog between open and commit fails closed with zero draft writes.
    fx.storage.gets.clear()

    def retire_catalog():
        retired = {
            **authority_body,
            "format": "composition-authority-v2",
            "retirements": {"catalog_retired": True, "rooms": [], "recovery_points": []},
        }
        fx.storage.objects[authority_key] = _age_encrypt(
            json.dumps(retired, sort_keys=True).encode(), [fx.op_rec, fx.rec_rec]
        )

    frames = [
        {"action": "choices"},
        {"action": "open", "project": parent_room, "dimension": fx.dimension.dimension_id,
         "snapshot": parent_snap, "namespace": namespace, "body": {"path": "README.md"}},
        {"action": "commit", "project": parent_room, "dimension": fx.dimension.dimension_id,
         "snapshot": parent_snap, "namespace": namespace,
         "body": {"path": "README.md", "version": "", "text_b64": base64.b64encode(b"retired\n").decode()}},
    ]
    rc, responses = _drive_foreground(tmp_path / "inst", frames, fx.registry, on_after_open=retire_catalog)
    assert rc == 0
    assert [r["ok"] for r in responses] == [True, True, False]
    assert fx.storage.gets.count(authority_key) == 2
    assert [k for k in fx.storage.objects if "/edit/v2/draft/" in k] == []


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="native Room editing requires Linux")
def test_room_edit_module_entrypoint_skips_cli_import():
    import sys

    probe = (
        "import io, sys\n"
        "from josh_room.instant_edit import run_room_edit_cli\n"
        "sys.stdin = io.TextIOWrapper(io.BytesIO(b'{\"action\":\"close\"}\\n'))\n"
        "rc = run_room_edit_cli(['foreground', '--json'])\n"
        "assert rc == 0, rc\n"
        "assert 'josh_room.cli' not in sys.modules, 'room-edit imported monolithic cli'\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    direct = subprocess.run(
        [sys.executable, "-m", "josh_room", "room-edit", "foreground", "--json"],
        input=b'{"action":"close"}\n',
        capture_output=True,
        check=False,
    )
    assert direct.returncode == 0, direct.stderr.decode()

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
    def open_edit(_instance, _dimension, _project, snapshot):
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
    def runtime(_instance, _dimension, _material, actual_namespace, *, authority_only, memory_only):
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

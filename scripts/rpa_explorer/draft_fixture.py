"""Independent byte and pin checks for the disposable MinIO target."""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from josh_room import cli, instant_edit
from josh_room.config import persisted_config, resolve_dimension
from josh_room.minio import MinioBackend, MinioConfig

ROOT = Path("/pilot")
DIMENSION = "pilot-synthetic"
SOURCE = ROOT / "workspace"
SAVED_LINE = b"Room draft durability control\n"
FILE = "README.md"
PIN_FIELDS = ("dimension_id", "encryption_domain_id", "room_id", "snapshot_id", "repository_id", "tree_id")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def download(client, key):
    response = client.get_object(Bucket=DIMENSION, Key=key)
    with response["Body"] as body:
        data = body.read(8 * 1024 * 1024 + 1)
    assert len(data) == response["ContentLength"] <= 8 * 1024 * 1024
    return data


def decrypt(raw):
    # Standalone age with the fixture's offline recovery recipient. Its process
    # sees no editor/cache, provider credentials, or operational identity.
    return json.loads(subprocess.run(["age", "--decrypt", "-i", str(ROOT / "keyring-runtime/recovery.identity")],
        input=raw, capture_output=True, check=True, timeout=15, env={"PATH": os.environ["PATH"]}, cwd="/").stdout)


def published(client, scope):
    if scope == "ordinary":
        marker = json.loads((SOURCE / "a/.josh-room.json").read_text())
        assert marker["dimension_id"] == DIMENSION
        expected = {"a": (marker["project_id"], marker["snapshot_id"])}
        namespace = None
        authority = download(client, "catalog.jroom.age")
        catalog = decrypt(authority)
    else:
        publication = ROOT / "ui-recovery-receipt.json"
        if not publication.exists():
            publication = ROOT / "fixture-catalog-publication.json"
        receipt = json.loads(publication.read_text())
        assert receipt["dimension_id"] == DIMENSION
        namespace = receipt["namespace"]
        assert re.fullmatch(r"[a-z0-9-]{1,100}", namespace)
        parent = (receipt["parent_room_id"], receipt["parent_snapshot_id"])
        authority = download(client, f"composition/v1/{namespace}/authority.age")
        state = decrypt(authority)["state"]
        catalog = state["dimension_catalog"]
        operations = [op for op in state["operations"].values()
                      if op["phase"] == "committed" and op["parent_pin"]["logical_jat_id"] == parent[1]]
        assert len(operations) == 1 and operations[0]["parent_pin"]["room_id"] == parent[0]
        children = operations[0]["child_pins"]
        assert set(children) == ({"a"} if scope == "split" else set())
        expected = {".": parent, **{path: (pin["room_id"], pin["logical_jat_id"]) for path, pin in children.items()}}
    return namespace, digest(authority), catalog, expected


def snapshot_record(catalog, room, snapshot):
    from josh_room.catalog import Catalog
    return Catalog.from_body(catalog).resolve_snapshot(room, snapshot)


def observations(scope, confirm):
    dimension = resolve_dimension(persisted_config(), DIMENSION)
    assert dimension.provider == "minio" and dimension.endpoint == "http://127.0.0.1:19400"
    client = MinioBackend(MinioConfig.from_dimension(dimension)).client
    namespace, authority_sha, catalog, expected = published(client, scope)
    prefix = f"composition/v1/{namespace}/" if namespace else ""
    listing = client.list_objects_v2(Bucket=DIMENSION, Prefix=prefix + "edit/v2/draft/", MaxKeys=8)
    assert not listing["IsTruncated"]
    files = {folder: (SOURCE / folder / FILE).read_bytes() for folder in expected}
    assert all(raw in (b"Synthetic project a\n", b"Synthetic Catalog parent\n") for raw in files.values())
    assert not (ROOT / "cold").exists()
    view = {"namespace": namespace, "authority_sha256": authority_sha,
            "pins": {folder: list(pin) for folder, pin in expected.items()},
            "sources": {name: digest(raw) for name, raw in files.items()}, "cold_destination_absent": True}
    keys = [item["Key"] for item in listing.get("Contents", [])]
    baseline = ROOT / f"fixture-{scope}_baseline.json"
    if not confirm:
        assert not keys, "Published fixture must start without draft objects"
        return {"publication": view, "drafts": []}
    assert view == json.loads(baseline.read_text())["publication"], "Draft changed authority, pins, or source bytes"
    assert len(keys) == len(expected), "Expected exactly one encrypted draft per selected pin"
    drafts = []
    for key in keys:
        raw = download(client, key)
        assert SAVED_LINE.strip() not in raw
        body = decrypt(raw)
        matches = [folder for folder, pin in expected.items() if pin == (body["room_id"], body["snapshot_id"])]
        assert len(matches) == 1
        folder = matches[0]
        record = snapshot_record(catalog, *expected.pop(folder))
        assert all(body[field] == record[field] for field in PIN_FIELDS)
        assert body["kind"] == "draft" and body["version"] == 2
        assert body.get("namespace") == namespace and body["path"] == FILE
        expected_text = files[folder] + SAVED_LINE
        assert body["original_sha256"] == digest(files[folder]) and body["text"].encode() == expected_text
        drafts.append({"pin": {field: body[field] for field in PIN_FIELDS}, "path": FILE,
                       "text_sha256": digest(expected_text), "ciphertext_sha256": digest(raw)})
    return {"publication": view, "drafts": drafts, "storage_only_age_recovery": True}


def evidence(mode):
    if mode == "runtime_source":
        from josh_room import composition_updates, restic_store, save_session
        modules = [cli, instant_edit, composition_updates, restic_store, save_session]
        result = {"python": sys.version.split()[0], "source": {module.__name__: {
            "path": str(Path(module.__file__).resolve()), "sha256": digest(Path(module.__file__).read_bytes())}
            for module in modules}}
    else:
        scope, action = mode.split("_")
        assert scope in {"ordinary", "catalog", "split"} and action in {"baseline", "verify"}
        result = observations(scope, action == "verify")
    (ROOT / f"fixture-{mode}.json").write_text(json.dumps(result))

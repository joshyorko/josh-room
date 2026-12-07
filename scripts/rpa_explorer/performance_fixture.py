"""Bounded same-pin performance fixtures for two sequential disposable targets."""
import hashlib
import json
import os
import secrets
import shutil
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from botocore.exceptions import ClientError

ROOT = Path("/pilot")
SEED = Path("/pilot-seed")
BUCKET = "pilot-synthetic"
ROOM = "synthetic-draft-ordinary"
SOURCE = ROOT / "workspace/a"
HYDRATED = ROOT / "materialized" / ROOM
SIZE = 8 * 1024 * 1024
PHASES = {"open_start", "open_end", "save_start", "save_end"}
OPERATIONS = {"GetObject", "HeadObject", "PutObject", "ListObjectsV2", "DeleteObject"}


class Audit:
    """Adapt the loopback checkpoint pattern in scripts/minio_acceptance_audit.py."""

    def __init__(self):
        self.counts = Counter()
        self.checkpoint = None
        self.lock = threading.Lock()
        audit = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024 * 1024:
                    self.send_error(400)
                    return
                events = json.loads(self.rfile.read(length))
                with audit.lock:
                    for event in events if isinstance(events, list) else [events]:
                        audit.record(event.get("api", {}))
                    temporary = ROOT / "audit-aggregate.tmp"
                    temporary.write_text(json.dumps({"counter": audit.counts, "checkpoint": audit.checkpoint}))
                    temporary.replace(ROOT / "audit-aggregate.json")
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def record(self, api):
        if api.get("bucket") != BUCKET:
            return
        name = api.get("name")
        key = api.get("object", "")
        if name == "HeadObject" and key.startswith("rpa-audit-check-"):
            self.checkpoint = key.removeprefix("rpa-audit-check-")
            return
        name = name if name in OPERATIONS else "other"
        self.counts[name + ".requests"] += 1
        for wire, field in (("rx", "request_bytes"), ("tx", "response_bytes"), ("txHeaders", "response_header_bytes")):
            value = api.get(wire, 0)
            if type(value) is int and 0 <= value <= 64 * 1024 * 1024:
                self.counts[name + "." + field] += value

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def checkpoint(client):
    token = secrets.token_hex(12)
    try:
        client.head_object(Bucket=BUCKET, Key="rpa-audit-check-" + token)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        path = ROOT / "audit-aggregate.json"
        if path.exists():
            state = json.loads(path.read_text())
            if state["checkpoint"] == token:
                return Counter(state["counter"])
        time.sleep(.05)
    raise TimeoutError("MinIO audit checkpoint was not observed")


def measured(client, operation, name, request_bytes, response_bytes):
    before = checkpoint(client)
    operation()
    delta = checkpoint(client) - before
    observed = [delta[name + "." + field] for field in ("requests", "request_bytes", "response_bytes")]
    if observed != [1, request_bytes, response_bytes]:
        raise AssertionError(f"Audit calibration mismatch for {name}: {observed}")
    return dict(delta)


def calibrate(client):
    key = "rpa-audit-calibration"
    payload = bytes(range(32))
    options = {"Bucket": BUCKET, "Key": key}

    def get(**options):
        with client.get_object(**options)["Body"] as body:
            return body.read()

    def require_bytes(actual, expected):
        assert actual == expected

    put = measured(client, lambda: client.put_object(**options, Body=payload), "PutObject", len(payload), 0)
    exact = measured(client, lambda: require_bytes(get(**options), payload), "GetObject", 0, len(payload))
    span = measured(client, lambda: require_bytes(get(**options, Range="bytes=2-8"), payload[2:9]), "GetObject", 0, 7)
    head = measured(client, lambda: client.head_object(**options), "HeadObject", 0, 0)
    client.delete_object(**options)
    return {"put": put, "get": exact, "range": span, "head": head}


def copy_sealed(source, destination):
    # Both paths are fixed mounts owned by this task. Export only after MinIO stops.
    assert not destination.exists()
    assert sum(path.stat().st_size for path in source.rglob("*") if path.is_file()) <= 64 * 1024 * 1024
    shutil.copytree(source, destination)


def prepare_payload():
    data = hashlib.shake_256(b"Josh Room matched synthetic payload").digest(SIZE)
    (SOURCE / "payload.bin").write_bytes(data)
    return {"readme_sha256": digest((SOURCE / "README.md").read_bytes()), "payload_sha256": digest(data),
            "payload_bytes": len(data)}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hydrate_receipt(seed):
    marker = json.loads((HYDRATED / ".josh-room.json").read_text())
    assert marker["project_id"] == ROOM and marker["snapshot_id"] == seed["snapshot_id"]
    for name, expected in (("README.md", seed["readme_sha256"]), ("payload.bin", seed["payload_sha256"])):
        assert digest((HYDRATED / name).read_bytes()) == expected
    files = [p for p in HYDRATED.rglob("*") if p.is_file() and not p.is_symlink()]
    return {"snapshot_id": marker["snapshot_id"], "materialized_regular_files": len(files),
            "materialized_regular_bytes": sum(p.stat().st_size for p in files),
            "fixture_files": 2, "fixture_logical_bytes": seed["payload_bytes"] + (HYDRATED / "README.md").stat().st_size}


def evidence(mode):
    from josh_room.config import persisted_config, resolve_dimension
    from josh_room.instant_edit import open_published_edit
    from josh_room.minio import MinioBackend, MinioConfig

    phase = mode.removeprefix("perf_")
    dimension = resolve_dimension(persisted_config(), BUCKET)
    assert dimension.provider == "minio" and dimension.endpoint == "http://127.0.0.1:19400"
    client = MinioBackend(MinioConfig.from_dimension(dimension)).client
    seed = json.loads((SEED / "seed.json").read_text())
    if phase == "calibrate":
        result = calibrate(client)
    elif phase in PHASES:
        current = checkpoint(client)
        start = ROOT / f"perf-{phase.split('_')[0]}-start.json"
        if phase.endswith("_start"):
            start.write_text(json.dumps(current))
            result = {"checkpoint": phase}
            if phase == "open_start":
                assert not HYDRATED.exists()
                result["snapshot_id"] = seed["snapshot_id"]
                cache = ROOT / "cache/josh-room/room-store"
                result["room_store_cache_files"] = sum(path.is_file() for path in cache.rglob("*"))
        else:
            result = {"checkpoint": phase, "audit_delta": dict(current - Counter(json.loads(start.read_text())))}
    elif phase == "hydrated":
        result = hydrate_receipt(seed)
    elif phase == "selective":
        assert not HYDRATED.exists()
        result = {"snapshot_id": seed["snapshot_id"], "hydration_destination_absent": True, "materialized_regular_files": 0}
    elif phase == "draft":
        assert not HYDRATED.exists()
        with open_published_edit(ROOT / "perf-proof", dimension, ROOM, seed["snapshot_id"]) as edit:
            text = edit.open("README.md").encode()
        assert text == b"Synthetic project a\nRoom draft durability control\n"
        objects = client.list_objects_v2(Bucket=BUCKET, Prefix="edit/v2/draft/", MaxKeys=2)["Contents"]
        assert len(objects) == 1
        with client.get_object(Bucket=BUCKET, Key=objects[0]["Key"])["Body"] as body:
            ciphertext = body.read(8192)
        assert b"Room draft durability control" not in ciphertext and len(ciphertext) == objects[0]["Size"]
        result = {"snapshot_id": seed["snapshot_id"], "remote_readme_sha256": digest(text),
                  "ciphertext_sha256": digest(ciphertext), "hydration_destination_absent": True}
    elif phase == "published":
        marker = json.loads((HYDRATED / ".josh-room.json").read_text())
        assert marker["project_id"] == ROOM and marker["snapshot_id"] != seed["snapshot_id"]
        with open_published_edit(ROOT / "perf-proof", dimension, ROOM, "latest") as edit:
            assert edit.record["snapshot_id"] == marker["snapshot_id"]
            text = edit.open("README.md").encode()
            assert text == b"Synthetic project a\nRoom draft durability control\n"
        assert digest((HYDRATED / "payload.bin").read_bytes()) == seed["payload_sha256"]
        result = {"original_snapshot": seed["snapshot_id"], "published_snapshot": marker["snapshot_id"],
                  "remote_readme_sha256": digest(text), "unrelated_file_unchanged": True}
    elif phase == "diagnose_hydrate":
        from josh_room.auth import resolve_encryption_material
        from josh_room.cli import _scoped_encryption_material
        from josh_room.room_store_bridge import RoomStoreBridgeError, _create_backend, hydrate_room_store
        instance = ROOT / "perf-diagnostic"
        backend = _create_backend(dimension, instance)
        def resolve(identity):
            return resolve_encryption_material(dimension, backend, allow_initialize=False, identity_path=identity)
        with _scoped_encryption_material(instance, resolve) as material:
            try:
                hydrate_room_store(instance, dimension, ROOM, HYDRATED, material, snapshot_id=seed["snapshot_id"])
                result = {"fixture_only": True, "restore": hydrate_receipt(seed)}
            except RoomStoreBridgeError as failure:
                fields = ("error_type", "error_site", "error_line", "missing_attribute")
                result = {"fixture_only": True, "code": failure.code,
                          **{key: failure.result[key] for key in fields if key in (failure.result or {})}}
    else:
        raise ValueError("Unknown performance fixture")
    (ROOT / f"fixture-{mode}.json").write_text(json.dumps(result))

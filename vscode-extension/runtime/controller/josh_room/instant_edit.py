"""Foreground editing of bounded text files in one pinned Room Store snapshot."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError

from .auth import resolve_encryption_material
from .catalog import Catalog, corroborate_logical_snapshot
from .crypto import _identity_input, _managed_executable
from .logical_jat import LogicalJat
from .r2 import _is_precondition, _not_found
from .recovery import Recovery
from .room_store_bridge import (
    _create_backend,
    _scope,
    open_pinned_room_store_files,
)
from .room_store_lifecycle import _selected_logical_record
from .room_store_operations import _relative_parts

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_MESSAGE_BYTES = 6 * MAX_FILE_BYTES + 16 * 1024
MAX_EDIT_OBJECT_BYTES = MAX_MESSAGE_BYTES + 32 * 1024
MAX_EDIT_CATALOG_BYTES = 16 * 1024 * 1024
ROOM_CONTROL_FILES = {".josh-room.json", ".josh-room-composition.json", ".josh-room-split.json"}


class EditError(ValueError):
    pass


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _text(data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES or b"\0" in data:
        raise EditError("Only UTF-8 text files up to 2 MiB can be edited")
    try:
        return data.decode("utf-8")
    except UnicodeError:
        raise EditError("Only UTF-8 text files can be edited") from None


def _edit_path(path: str) -> str:
    parts = _relative_parts(path)
    if len(path.encode("utf-8")) > 4096 or ROOM_CONTROL_FILES.intersection(parts):
        raise EditError("Invalid Room file path")
    return path


class EditObjects:
    def __init__(self, backend, material):
        self.backend = backend
        self.age = str(_managed_executable("age"))
        self.identity, self.identity_fds = _identity_input(material.identity)
        recipients = (material.recipient, *material.keyset.recovery_recipients)
        self.flags = [flag for recipient in recipients for flag in ("-r", recipient)]
        secret = material.keyset.operational_identity.encode("ascii")
        self.locator_key = hmac.digest(secret, b"josh-room edit object locator v2", "sha256")
        self.auth_key = hmac.digest(secret, b"josh-room edit object authentication v2", "sha256")

    def key(self, kind: str, header: dict) -> str:
        token = hmac.digest(self.locator_key, _json(header), "sha256").hex()
        namespace = header.get("namespace")
        prefix = f"composition/v1/{namespace}/" if namespace else ""
        return f"{prefix}edit/v2/{kind}/{token}.age"

    def read(self, key: str, limit: int = MAX_EDIT_OBJECT_BYTES) -> tuple[bytes | None, str | None]:
        try:
            response = self.backend.client.get_object(Bucket=self.backend.config.bucket, Key=key)
        except ClientError as error:
            if _not_found(error):
                return None, None
            raise
        with response["Body"] as stream:
            size = response.get("ContentLength")
            etag = response.get("ETag")
            if type(size) is not int or not 0 < size <= limit or not etag:
                raise EditError("Invalid encrypted Room edit object")
            data = stream.read(limit + 1)
        if len(data) != size:
            raise EditError("Incomplete encrypted Room edit object")
        return data, etag

    def commit(self, key: str, data: bytes, expected: str | None) -> str:
        if not data or len(data) > MAX_EDIT_OBJECT_BYTES:
            raise EditError("Encrypted Room edit object exceeds the size limit")
        precondition = {"IfNoneMatch": "*"} if expected is None else {"IfMatch": expected}
        conflict = False
        try:
            self.backend.client.put_object(
                Bucket=self.backend.config.bucket, Key=key, Body=data, ContentLength=len(data), **precondition,
            )
        except ClientError as error:
            conflict = _is_precondition(error)
        except (BotoCoreError, OSError):
            pass  # Read back the exact bytes even if the provider's reply was lost.
        try:
            observed, etag = self.read(key)
        except (BotoCoreError, ClientError, OSError):
            raise EditError("Room storage could not confirm the encrypted write") from None
        if data == observed and etag is not None:
            return etag
        if conflict:
            raise EditError("Another writer changed this Room edit object")
        raise EditError("Room storage could not confirm the encrypted write")

    def _age(self, flags: list[str], data: bytes, *, pass_fds: tuple[int, ...] = ()) -> bytes:
        result = subprocess.run(
            [self.age, *flags], input=data, capture_output=True, timeout=15, check=False, pass_fds=pass_fds,
        )
        if result.returncode:
            raise EditError("Room edit encryption or recovery failed")
        return result.stdout

    def decrypt(self, data: bytes) -> bytes:
        return self._age(["--decrypt", "-i", self.identity], data, pass_fds=self.identity_fds)

    def encode(self, header: dict, text: str, original: str) -> bytes:
        body = {**header, "original_sha256": original, "text": text}
        auth_tag = hmac.digest(self.auth_key, _json(body), "sha256").hex()
        return self._age(self.flags, _json({**body, "auth_tag": auth_tag}))

    def decode(self, data: bytes, header: dict) -> tuple[str, str]:
        body = json.loads(self.decrypt(data))
        if not isinstance(body, dict):
            raise EditError("Invalid encrypted Room edit object")
        tag = body.pop("auth_tag", None)
        if not isinstance(tag, str) or not hmac.compare_digest(tag, hmac.digest(self.auth_key, _json(body), "sha256").hex()):
            raise EditError("Room edit object authentication failed")
        original = body.pop("original_sha256", None)
        text = body.pop("text", None)
        if body != header or not isinstance(text, str) or not isinstance(original, str):
            raise EditError("Room edit object does not match the pinned file")
        _text(text.encode("utf-8"))
        return text, original


def room_file_hierarchy(instance, dimension):
    """Resolve navigation with the same bounded, in-memory catalog read as opening."""
    from .composition_discovery import discover_catalogs

    backend = _create_backend(dimension, instance)
    with ExitStack() as scope:
        material = resolve_encryption_material(dimension, backend, allow_initialize=False, identity_scope=scope)
        objects = EditObjects(backend, material)
        with ThreadPoolExecutor(max_workers=1) as worker:
            discovery = worker.submit(discover_catalogs, backend, dimension, material, memory_only=True)
            catalog = _read_edit_catalog(objects, dimension, material.encryption_domain_id)
            related = discovery.result()
        projects = catalog.body["projects"] if catalog else {}
        return {
            "id": dimension.dimension_id, "display_name": dimension.display_name, "provider": dimension.provider,
            "encryption_domain_id": material.encryption_domain_id, "key_generation": material.key_generation,
            "rooms": [{"id": project, "display_name": value["display_name"], "latest": value["latest"],
                       "jats": list(value["snapshots"].values())} for project, value in projects.items()],
            **related,
        }


def _read_edit_catalog(objects, dimension, domain):
    cipher, _etag = objects.read(objects.backend.config.catalog_key, MAX_EDIT_CATALOG_BYTES)
    if cipher is None:
        return None
    return Catalog.from_body(json.loads(objects.decrypt(cipher)), dimension.dimension_id, domain)


class InstantEdit:
    def __init__(self, objects: EditObjects, record: dict, open_snapshot, *, namespace=None):
        self.objects = objects
        self.record = record
        self.open_snapshot = open_snapshot
        self.namespace = namespace
        self.open_files: dict[str, tuple[str, str | None]] = {}
        self.pending: dict[str, tuple[str, bytes]] = {}
        self.last_draft: str | None = None

    def _header(self, kind: str, path: str) -> dict:
        fields = ("dimension_id", "encryption_domain_id", "room_id", "snapshot_id", "repository_id", "tree_id")
        namespace = {"namespace": self.namespace} if self.namespace is not None else {}
        return {"version": 2, "kind": kind, **namespace, **{key: self.record[key] for key in fields}, "path": path}

    def _read_snapshot_file(self, path: str) -> str:
        context = self.open_snapshot()
        record, _descriptor = _selected_logical_record(context)
        if record != self.record:
            raise EditError("Published recovery point changed")
        base = context.store.read_snapshot_file(
            record["workspace_snapshot_id"], record["tree_id"], "/" + path, max_bytes=MAX_FILE_BYTES,
        )
        return _text(base)

    def prepare(self, path: str) -> None:
        path = _edit_path(path)
        header = self._header("entry", path)
        key = self.objects.key("entry", header)
        text = self._read_snapshot_file(path)
        original = hashlib.sha256(text.encode("utf-8")).hexdigest()
        current, _etag = self.objects.read(key)
        if current is not None:
            if self.objects.decode(current, header) != (text, original):
                raise EditError("Published entry does not match the pinned file")
            return
        data = self.objects.encode(header, text, original)
        try:
            self.objects.commit(key, data, None)
        except EditError:
            current, _etag = self.objects.read(key)
            if current is None or self.objects.decode(current, header) != (text, original):
                raise

    def open(self, path: str) -> str:
        path = _edit_path(path)
        entry = self._header("entry", path)
        sealed, _etag = self.objects.read(self.objects.key("entry", entry))
        if sealed is None:
            text = self._read_snapshot_file(path)
            original = hashlib.sha256(text.encode("utf-8")).hexdigest()
        else:
            text, original = self.objects.decode(sealed, entry)
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != original:
                raise EditError("Published entry does not match the pinned file digest")
        header = self._header("draft", path)
        draft, etag = self.objects.read(self.objects.key("draft", header))
        if draft is not None:
            text, pinned_digest = self.objects.decode(draft, header)
            if pinned_digest != original:
                raise EditError("Room draft does not match the pinned file digest")
        self.open_files[path] = (original, etag)
        self.pending.pop(path, None)
        return text

    def save(self, path: str, text: str) -> None:
        _text(text.encode("utf-8"))
        original, expected = self.open_files[path]
        header = self._header("draft", path)
        key = self.objects.key("draft", header)
        pending = self.pending.get(path)
        data = pending[1] if pending is not None and pending[0] == text else self.objects.encode(header, text, original)
        self.pending[path] = (text, data)
        etag = self.objects.commit(key, data, expected)
        self.open_files[path] = (original, etag)
        self.pending.pop(path, None)
        self.last_draft = key

    def version(self, path: str) -> str:
        original, etag = self.open_files[path]
        body = _json([original, etag])
        return base64.urlsafe_b64encode(body + self._version_tag(path, body)).decode("ascii")

    def _version_tag(self, path: str, body: bytes) -> bytes:
        key = self.objects.auth_key
        scope = {
            **self._header("draft", path),
            "workspace_snapshot_id": self.record["workspace_snapshot_id"],
            "descriptor_sha256": self.record["ciphertext_sha256"],
        }
        return hmac.digest(key, b"josh-room edit version v1\0" + _json(scope) + b"\0" + body, "sha256")

    def save_version(self, path: str, text: str, version: str) -> str:
        path = _edit_path(path)
        try:
            if not isinstance(version, str) or not 0 < len(version) <= 2048:
                raise ValueError
            raw = base64.b64decode(version, altchars=b"-_", validate=True)
            body, tag = raw[:-32], raw[-32:]
            if not hmac.compare_digest(tag, self._version_tag(path, body)):
                raise ValueError
            original, etag = json.loads(body)
            if not isinstance(original, str) or re.fullmatch(r"[a-f0-9]{64}", original) is None:
                raise ValueError
            if etag is not None and (
                not isinstance(etag, str) or re.fullmatch(r'"[a-fA-F0-9-]{1,128}"', etag) is None
            ):
                raise ValueError
        except (TypeError, ValueError):
            raise EditError("Room draft version does not match this pinned file") from None
        self.open_files[path] = (original, etag)
        self.save(path, text)
        return self.version(path)

    def request(self, request: dict) -> dict:
        action = request["action"]
        path = request["path"]
        if action == "open":
            return {"text": self.open(path)}
        if action == "save":
            self.save(path, request["text"])
            return {}
        if action == "browse":
            offset = request.get("offset", 0)
            listing = Recovery(self.open_snapshot()).tree(path, offset=offset)
            return {"entries": listing["entries"], "next_offset": listing["next_offset"]}
        raise ValueError("Unknown Room editor action")


def editor_executable() -> str:
    executable = shutil.which("nvim")
    if executable is None:
        raise ValueError("Neovim is required for on-demand editing")
    return executable


def edit_from_snapshot(context) -> InstantEdit:
    record, _descriptor = _selected_logical_record(context)
    return InstantEdit(EditObjects(context.backend, context.material), record, lambda: context)


@contextmanager
def open_published_edit(instance: Path, dimension, project: str, snapshot: str, *, exact_read=False):
    with ExitStack() as scope:
        backend = _create_backend(dimension, instance)
        identity = os.environ.get("JOSH_ROOM_ENCRYPTION_MATERIAL")
        material = resolve_encryption_material(
            dimension, backend, allow_initialize=False,
            identity_scope=scope, identity_path=Path(identity) if identity else None,
            require_existing_identity=bool(identity),
        )
        domain = _scope(dimension, material)
        room_store = material.keyset.room_store
        if room_store is None or room_store.repository_id is None:
            raise EditError("Bound Room Store keyset is unavailable")
        objects = EditObjects(backend, material)
        catalog = _read_edit_catalog(objects, dimension, domain)
        if catalog is None:
            raise EditError("Published Room catalog is unavailable")
        try:
            record = catalog.resolve_snapshot(project, snapshot)
        except (KeyError, ValueError):
            raise EditError("Published Room recovery point is unavailable") from None
        if (
            catalog.body["format_version"] != 3 or record.get("payload_kind") != "room-store-v1"
            or record["repository_id"] != room_store.repository_id
        ):
            raise EditError("Published recovery point is outside this Room Store")
        context = None

        def open_snapshot():
            nonlocal context
            if context is None:
                encrypted, _ = objects.read(record["object_key"])
                if (
                    encrypted is None or len(encrypted) != record["ciphertext_size"]
                    or hashlib.sha256(encrypted).hexdigest() != record["ciphertext_sha256"]
                ):
                    raise EditError("Published recovery point descriptor is unavailable")
                descriptor = LogicalJat.from_json(objects.decrypt(encrypted))
                corroborate_logical_snapshot(project, record, descriptor)
                store = scope.enter_context(open_pinned_room_store_files(
                    instance, dimension, material, **({"exact_read": True} if exact_read else {}),
                ))
                context = SimpleNamespace(
                    catalog=catalog, dimension=dimension, material=material, project_id=project,
                    repository_info=store.repository_info, selected_record=record,
                    selected_descriptor=descriptor, store=store,
                )
            return context

        yield InstantEdit(objects, record, open_snapshot)


@contextmanager
def open_managed_edit(instance, dimension, project, snapshot, namespace=None, *, commit_only=False, exact_read=False):
    if namespace is None:
        with open_published_edit(instance, dimension, project, snapshot, **({"exact_read": True} if exact_read else {})) as edit:
            yield edit
        return

    from .composition_authority import namespace_prefix
    from .composition_lifecycle import provider_runtime
    from .composition_updates import open_catalog_snapshot, resolve_catalog_snapshot

    namespace_prefix(namespace)
    if snapshot == "latest":
        raise EditError("Choose an exact Catalog recovery point")
    with ExitStack() as scope:
        backend = _create_backend(dimension, instance)
        material = resolve_encryption_material(
            dimension, backend, allow_initialize=False, identity_scope=scope,
        )
        authority, factory, private = scope.enter_context(provider_runtime(
            instance, dimension, material, namespace, memory_only=True, authority_only=commit_only,
            **({"exact_read": True} if exact_read else {}),
        ))
        if commit_only:
            _, _, record, _ = resolve_catalog_snapshot(namespace, project, snapshot, authority)
            yield InstantEdit(EditObjects(authority.backend, material), record, None, namespace=namespace)
            return

        context = scope.enter_context(open_catalog_snapshot(
            dimension, namespace, project, snapshot, authority, factory, private, read_only=True,
            **({"exact_read": True} if exact_read else {}),
        ))
        record, _descriptor = _selected_logical_record(context)
        yield InstantEdit(EditObjects(authority.backend, context.material), record, lambda: context, namespace=namespace)


def managed_edit(instance, dimension, project, snapshot, action, stream, *, namespace=None):
    """One bounded controller operation. Its input and response travel over pipes."""
    if dimension is None or dimension.provider not in {"minio", "s3"}:
        raise EditError("Native Room editing requires a MinIO or S3 Dimension")
    if action == "commit" and snapshot == "latest":
        raise EditError("Saving a Room draft requires its exact recovery point")
    frame = stream.read(MAX_MESSAGE_BYTES + 1)
    if len(frame) > MAX_MESSAGE_BYTES:
        raise EditError("Room edit request exceeds the size limit")
    try:
        request = json.loads(frame)
        path = request["path"]
        if not isinstance(path, str):
            raise TypeError
        fields = {"list": {"path", "offset"}, "open": {"path"}, "commit": {"path", "version", "text_b64"}}
        if set(request) != fields[action]:
            raise ValueError
        if action == "commit":
            text = _text(base64.b64decode(request["text_b64"], validate=True))
    except EditError:
        raise
    except (KeyError, TypeError, ValueError):
        raise EditError("Invalid Room edit request") from None
    exact_read = action == "open" and os.environ.get("JOSH_ROOM_EXTENSION_MODE") == "1"
    with open_managed_edit(instance, dimension, project, snapshot, namespace, commit_only=action == "commit",
                           **({"exact_read": True} if exact_read else {})) as edit:
        result = {"ok": True, "snapshot_id": edit.record["snapshot_id"]}
        if action == "list":
            if path != ".":
                _edit_path(path)
            listing = edit.request({"action": "browse", "path": path, "offset": request["offset"]})
            listing["entries"] = [row for row in listing["entries"] if row["name"] not in ROOM_CONTROL_FILES]
            return {**result, **listing}
        if action == "open":
            data = edit.open(path).encode("utf-8")
            return {**result, "text_b64": base64.b64encode(data).decode("ascii"), "version": edit.version(path)}
        return {**result, "version": edit.save_version(path, text, request["version"])}


def run_instant_edit(edit: InstantEdit, executable: str, path: str | None) -> dict:
    initial_path = _edit_path(path) if path is not None else ""
    parent, child = socket.socketpair()
    with parent, child:
        environment = {
            name: value for name, value in os.environ.items()
            if name in {"PATH", "HOME", "TERM", "COLORTERM", "LANG", "TERMINFO", "TERMINFO_DIRS"}
            or name.startswith("LC_")
        }
        environment.update(
            JOSH_ROOM_EDIT_FD=str(child.fileno()), JOSH_ROOM_EDIT_PATH=initial_path, NVIM_LOG_FILE="/dev/null",
        )
        process = subprocess.Popen(
            [executable, "-u", "NONE", "--noplugin", "-i", "NONE", "-n", "-S",
             str(Path(__file__).with_name("instant_edit.lua"))],
            env=environment, pass_fds=(child.fileno(),),
        )
        try:
            child.close()
            with parent.makefile("rwb") as stream:
                while line := stream.readline(MAX_MESSAGE_BYTES + 1):
                    if len(line) > MAX_MESSAGE_BYTES or not line.endswith(b"\n"):
                        raise EditError("Invalid Room editor message")
                    request = json.loads(line)
                    try:
                        response = {"ok": True, **edit.request(request)}
                    except EditError as error:
                        response = {"ok": False, "error": str(error)}
                    except (BotoCoreError, ClientError, OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
                        response = {"ok": False, "error": "Room file unavailable or draft could not be saved"}
                    stream.write(_json(response) + b"\n")
                    stream.flush()
            if process.wait(timeout=5):
                raise EditError("Room editor exited with an error")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    return {"ok": True, "mode": "on-demand edit", "draft_object": edit.last_draft}

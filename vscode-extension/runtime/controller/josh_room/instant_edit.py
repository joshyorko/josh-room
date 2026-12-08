"""Foreground editing of bounded text files in one pinned Room Store snapshot."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_MESSAGE_BYTES = 6 * MAX_FILE_BYTES + 16 * 1024
MAX_EDIT_OBJECT_BYTES = MAX_MESSAGE_BYTES + 32 * 1024
MAX_EDIT_CATALOG_BYTES = 16 * 1024 * 1024
ROOM_CONTROL_FILES = {".josh-room.json", ".josh-room-composition.json", ".josh-room-split.json"}


class EditError(ValueError):
    pass


def _botocore_errors():
    from botocore.exceptions import BotoCoreError, ClientError

    return BotoCoreError, ClientError


def resolve_encryption_material(*args, **kwargs):
    from .auth import resolve_encryption_material as resolve

    return resolve(*args, **kwargs)


def _create_backend(dimension, instance):
    from .room_store_bridge import _create_backend as create

    return create(dimension, instance)


def _scope(dimension, material):
    from .room_store_bridge import _scope as scope

    return scope(dimension, material)


def open_pinned_room_store_files(*args, **kwargs):
    from .room_store_bridge import open_pinned_room_store_files as open_files

    return open_files(*args, **kwargs)


@dataclass
class _DimensionCache:
    backend: Any
    material: Any
    objects: EditObjects
    catalog: Any = None
    catalog_envelopes: dict[str, dict] = field(default_factory=dict)
    descriptors: dict[tuple[str, str], Any] = field(default_factory=dict)
    stores: dict[tuple[str | None, str], Any] = field(default_factory=dict)


class _EditSession:
    """Foreground picker cache; never reused as write authority on commit."""

    def __init__(self) -> None:
        self.scope = ExitStack()
        self.dimensions: dict[Any, _DimensionCache] = {}

    @staticmethod
    def _key(dimension):
        try:
            hash(dimension)
        except TypeError:
            return None
        return dimension

    def lookup(self, dimension) -> _DimensionCache | None:
        key = self._key(dimension)
        return self.dimensions.get(key) if key is not None else None

    def get_dimension(self, instance, dimension) -> _DimensionCache | None:
        key = self._key(dimension)
        if key is None:
            return None
        cached = self.dimensions.get(key)
        if cached is not None:
            return cached
        backend = _create_backend(dimension, instance)
        material = resolve_encryption_material(
            dimension, backend, allow_initialize=False, identity_scope=self.scope,
        )
        objects = EditObjects(backend, material)
        cached = _DimensionCache(backend=backend, material=material, objects=objects)
        self.dimensions[key] = cached
        return cached

    def close(self) -> None:
        try:
            self.scope.close()
        finally:
            self.dimensions.clear()


_ACTIVE_SESSION: ContextVar[_EditSession | None] = ContextVar("_josh_room_edit_session", default=None)


@contextmanager
def _edit_session():
    session = _EditSession()
    token = _ACTIVE_SESSION.set(session)
    try:
        yield session
    finally:
        _ACTIVE_SESSION.reset(token)
        session.close()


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
    from .room_store_operations import _relative_parts

    parts = _relative_parts(path)
    if len(path.encode("utf-8")) > 4096 or ROOM_CONTROL_FILES.intersection(parts):
        raise EditError("Invalid Room file path")
    return path


class EditObjects:
    def __init__(self, backend, material):
        from .crypto import _identity_input, _managed_executable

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
        _, client_error = _botocore_errors()
        from .r2 import _not_found

        try:
            response = self.backend.client.get_object(Bucket=self.backend.config.bucket, Key=key)
        except client_error as error:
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
        boto_error, client_error = _botocore_errors()
        from .r2 import _is_precondition

        if not data or len(data) > MAX_EDIT_OBJECT_BYTES:
            raise EditError("Encrypted Room edit object exceeds the size limit")
        precondition = {"IfNoneMatch": "*"} if expected is None else {"IfMatch": expected}
        conflict = False
        try:
            self.backend.client.put_object(
                Bucket=self.backend.config.bucket, Key=key, Body=data, ContentLength=len(data), **precondition,
            )
        except client_error as error:
            conflict = _is_precondition(error)
        except (boto_error, OSError):
            pass  # Read back the exact bytes even if the provider's reply was lost.
        try:
            observed, etag = self.read(key)
        except (boto_error, client_error, OSError):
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

    session = _ACTIVE_SESSION.get()
    cached = session.get_dimension(instance, dimension) if session is not None else None
    with ExitStack() as scope:
        if cached is not None:
            backend, material, objects = cached.backend, cached.material, cached.objects
            envelopes = cached.catalog_envelopes
        else:
            backend = _create_backend(dimension, instance)
            material = resolve_encryption_material(dimension, backend, allow_initialize=False, identity_scope=scope)
            objects = EditObjects(backend, material)
            envelopes = None
        with ThreadPoolExecutor(max_workers=1) as worker:
            discovery = worker.submit(
                discover_catalogs, backend, dimension, material, memory_only=True, envelopes=envelopes,
            )
            catalog = _read_edit_catalog(objects, dimension, material.encryption_domain_id)
            related = discovery.result()
        if cached is not None:
            cached.catalog = catalog
        projects = catalog.body["projects"] if catalog else {}
        return {
            "id": dimension.dimension_id, "display_name": dimension.display_name, "provider": dimension.provider,
            "encryption_domain_id": material.encryption_domain_id, "key_generation": material.key_generation,
            "rooms": [{"id": project, "display_name": value["display_name"], "latest": value["latest"],
                       "jats": list(value["snapshots"].values())} for project, value in projects.items()],
            **related,
        }


def _read_edit_catalog(objects, dimension, domain):
    from .catalog import Catalog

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
        from .room_store_lifecycle import _selected_logical_record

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
            from .recovery import Recovery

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
    from .room_store_lifecycle import _selected_logical_record

    record, _descriptor = _selected_logical_record(context)
    return InstantEdit(EditObjects(context.backend, context.material), record, lambda: context)


@contextmanager
def _open_published_edit(
    instance: Path, dimension, project: str, snapshot: str, *, exact_read=False, commit_only=False,
):
    from .catalog import corroborate_logical_snapshot
    from .logical_jat import LogicalJat

    with ExitStack() as scope:
        identity = os.environ.get("JOSH_ROOM_ENCRYPTION_MATERIAL")
        session = _ACTIVE_SESSION.get()
        cached = session.get_dimension(instance, dimension) if (session is not None and not commit_only and not identity) else None
        if cached is not None:
            material = cached.material
            objects = cached.objects
        else:
            backend = _create_backend(dimension, instance)
            prior_cache = session.lookup(dimension) if (session is not None and not identity) else None
            prior_material = prior_cache.material if prior_cache is not None else None
            material = resolve_encryption_material(
                dimension, backend, allow_initialize=False,
                identity_scope=scope, identity_path=Path(identity) if identity else None,
                require_existing_identity=bool(identity),
                **({"prior_material": prior_material} if prior_material is not None else {}),
            )
            objects = EditObjects(backend, material)
        domain = _scope(dimension, material)
        room_store = material.keyset.room_store
        if room_store is None or room_store.repository_id is None:
            raise EditError("Bound Room Store keyset is unavailable")
        if cached is not None and cached.catalog is not None:
            catalog = cached.catalog
        else:
            catalog = _read_edit_catalog(objects, dimension, domain)
            if cached is not None:
                cached.catalog = catalog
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
                desc_key = (record["object_key"], record["ciphertext_sha256"])
                descriptor = cached.descriptors.get(desc_key) if cached is not None else None
                if descriptor is None:
                    encrypted, _ = objects.read(record["object_key"])
                    if (
                        encrypted is None or len(encrypted) != record["ciphertext_size"]
                        or hashlib.sha256(encrypted).hexdigest() != record["ciphertext_sha256"]
                    ):
                        raise EditError("Published recovery point descriptor is unavailable")
                    descriptor = LogicalJat.from_json(objects.decrypt(encrypted))
                    corroborate_logical_snapshot(project, record, descriptor)
                    if cached is not None:
                        cached.descriptors[desc_key] = descriptor
                if cached is not None and not exact_read:
                    store_key = (None, room_store.repository_id)
                    store = cached.stores.get(store_key)
                    if store is None:
                        store = session.scope.enter_context(open_pinned_room_store_files(instance, dimension, material))
                        cached.stores[store_key] = store
                else:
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
def open_published_edit(instance: Path, dimension, project: str, snapshot: str, *, exact_read=False):
    with _open_published_edit(instance, dimension, project, snapshot, exact_read=exact_read) as edit:
        yield edit


_DEFAULT_OPEN_PUBLISHED_EDIT = open_published_edit


@contextmanager
def open_managed_edit(instance, dimension, project, snapshot, namespace=None, *, commit_only=False, exact_read=False):
    if namespace is None:
        if open_published_edit is _DEFAULT_OPEN_PUBLISHED_EDIT:
            with _open_published_edit(
                instance, dimension, project, snapshot, exact_read=exact_read, commit_only=commit_only,
            ) as edit:
                yield edit
        else:
            with open_published_edit(
                instance, dimension, project, snapshot, **({"exact_read": True} if exact_read else {}),
            ) as edit:
                yield edit
        return

    from .composition_authority import namespace_prefix
    from .composition_lifecycle import provider_runtime
    from .composition_updates import open_catalog_snapshot, resolve_catalog_snapshot
    from .room_store_lifecycle import _selected_logical_record

    namespace_prefix(namespace)
    if snapshot == "latest":
        raise EditError("Choose an exact Catalog recovery point")
    with ExitStack() as scope:
        session = _ACTIVE_SESSION.get()
        cached = session.get_dimension(instance, dimension) if (session is not None and not commit_only) else None
        if cached is not None:
            backend = cached.backend
            material = cached.material
            authority_envelope = cached.catalog_envelopes.get(namespace)
        else:
            backend = _create_backend(dimension, instance)
            prior_cache = session.lookup(dimension) if session is not None else None
            prior_material = prior_cache.material if prior_cache is not None else None
            material = resolve_encryption_material(
                dimension, backend, allow_initialize=False, identity_scope=scope,
                **({"prior_material": prior_material} if prior_material is not None else {}),
            )
            authority_envelope = None
        runtime_extra = (
            {"backend": backend}
            if getattr(provider_runtime, "__module__", "").endswith(".composition_lifecycle")
            else {}
        )
        authority, factory, private = scope.enter_context(provider_runtime(
            instance, dimension, material, namespace, memory_only=True, authority_only=commit_only,
            **({"exact_read": True} if exact_read else {}),
            **runtime_extra,
        ))
        if commit_only:
            _, _, record, _ = resolve_catalog_snapshot(namespace, project, snapshot, authority)
            yield InstantEdit(EditObjects(authority.backend, material), record, None, namespace=namespace)
            return

        open_extra = {"authority_envelope": authority_envelope} if authority_envelope is not None else {}
        context = scope.enter_context(open_catalog_snapshot(
            dimension, namespace, project, snapshot, authority, factory, private, read_only=True,
            **({"exact_read": True} if exact_read else {}),
            **open_extra,
        ))
        if cached is not None and authority_envelope is None and getattr(context, "authority_envelope", None) is not None:
            cached.catalog_envelopes[namespace] = context.authority_envelope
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
                    except (*_botocore_errors(), OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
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


def room_file_choices(instance, *, private_config_fn=None, registry_factory=None, hierarchy_fn=None):
    from .config import DimensionRegistry, private_config

    get_config = private_config if private_config_fn is None else private_config_fn
    make_registry = DimensionRegistry if registry_factory is None else registry_factory
    get_hierarchy = room_file_hierarchy if hierarchy_fn is None else hierarchy_fn
    dimensions = []
    unavailable = False
    for _, dimension in make_registry(get_config() or {}):
        if dimension.provider not in {"minio", "s3"}:
            continue
        try:
            hierarchy = get_hierarchy(instance, dimension)
        except Exception as error:
            if not isinstance(error, (*_botocore_errors(), OSError, RuntimeError, ValueError)):
                raise
            unavailable = True
            continue
        for room in hierarchy["rooms"]:
            room["jats"] = [row for row in room["jats"] if row.get("snapshot_id") == room["latest"]]
        dimensions.append(hierarchy)
    if unavailable and not dimensions:
        raise EditError("Room file choices are unavailable")
    return {"ok": True, "dimensions": dimensions, "offer_synthetic_r2": False, "partial": unavailable}


def room_file_session(
    instance,
    stream,
    *,
    foreground=False,
    private_config_fn=None,
    registry_factory=None,
    choices_fn=None,
    managed_edit_fn=None,
):
    """Bounded picker and optional one-shot commit. Revalidate authority on commit."""
    from .config import DimensionRegistry, private_config

    get_config = private_config if private_config_fn is None else private_config_fn
    make_registry = DimensionRegistry if registry_factory is None else registry_factory
    get_choices = room_file_choices if choices_fn is None else choices_fn
    run_edit = managed_edit if managed_edit_fn is None else managed_edit_fn
    binding = None
    opened_file = None
    commit_attempted = False
    sent_choices = False
    opened = False
    with _edit_session():
        for _ in range(131 if foreground else 129):
            limit = 3 * 1024 * 1024 if opened_file and not commit_attempted else 8192
            line = stream.readline(limit + 1)
            if not line:
                return 2
            if len(line) > limit or not line.endswith(b"\n"):
                return 2
            try:
                req = json.loads(line)
                if req == {"action": "close"}:
                    return 0
                action = req["action"]
                if req == {"action": "choices"} and not sent_choices and binding is None:
                    result = get_choices(instance)
                    sent_choices = True
                elif (
                    action in {"list", "open"} and (sent_choices or foreground) and not opened
                    or action == "commit" and opened_file and not commit_attempted
                ):
                    if action == "commit":
                        commit_attempted = True
                    if set(req) != {"action", "project", "dimension", "snapshot", "namespace", "body"}:
                        raise ValueError("Invalid picker request")
                    project, dim, snapshot, namespace = (
                        req[k] for k in ("project", "dimension", "snapshot", "namespace")
                    )
                    if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in (project, dim, snapshot)):
                        raise ValueError("Invalid picker binding")
                    if namespace is not None and (not isinstance(namespace, str) or len(namespace) != 32):
                        raise ValueError("Invalid picker namespace")
                    if binding is not None and binding != (project, dim, snapshot, namespace):
                        raise EditError("Room file selection changed its recovery point")
                    dimension = make_registry(get_config() or {}).select(dim)
                    body = req["body"]
                    if action == "commit" and (body["path"], body["version"], dimension) != opened_file:
                        raise EditError("Room draft differs from the opened file or Dimension")
                    result = run_edit(
                        instance, dimension, project, snapshot, action,
                        BytesIO(json.dumps(body).encode()), namespace=namespace,
                    )
                    binding = (project, dim, result["snapshot_id"], namespace)
                    if action == "open":
                        opened = True
                        if foreground:
                            opened_file = (body["path"], result["version"], dimension)
                else:
                    raise EditError("This picker only opens one Room file")
            except EditError as error:
                result = {"ok": False, "error": str(error)}
            except Exception as error:
                if not isinstance(
                    error,
                    (*_botocore_errors(), IndexError, KeyError, OSError, RuntimeError, ValueError, TypeError,
                     subprocess.SubprocessError),
                ):
                    raise
                result = {"ok": False, "error": "Room edit could not be verified"}
            response = json.dumps(result)
            if len(response) >= 3 * 1024 * 1024:
                response = '{"ok":false,"error":"Room edit response exceeded the size limit"}'
            print(response, flush=True)
            if commit_attempted:
                return 0
    return 2


def _room_edit_instance_root() -> Path:
    explicit = os.environ.get("JOSH_ROOM_INSTANCE")
    if explicit:
        return Path(explicit)
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return state_home / "josh-room"


def dispatch_room_edit(
    args,
    *,
    instance_fn=_room_edit_instance_root,
    dimension_fn=None,
    choices_fn=None,
    session_fn=None,
    managed_edit_fn=None,
) -> int:
    from .cancellation import CLICancelled, sigterm_cancellation

    get_choices = room_file_choices if choices_fn is None else choices_fn
    run_session = room_file_session if session_fn is None else session_fn
    run_edit = managed_edit if managed_edit_fn is None else managed_edit_fn
    try:
        with sigterm_cancellation():
            if sys.platform != "linux" or not args.json:
                raise EditError("Native Room editing requires Linux and the managed JSON transport")
            instance = instance_fn()
            if args.edit_action in {"choices", "session", "foreground"}:
                if args.project or args.dimension or args.namespace or args.snapshot != "latest":
                    raise EditError("Room file choices do not accept a recovery point")
                if args.edit_action != "choices":
                    return run_session(instance, sys.stdin.buffer, foreground=args.edit_action == "foreground")
                result = get_choices(instance)
            else:
                if not args.project or not args.dimension:
                    raise EditError("Room editing requires a Room and a Dimension")
                if dimension_fn is not None:
                    dimension = dimension_fn(args)
                else:
                    from .config import DimensionRegistry, private_config

                    dimension = DimensionRegistry(private_config() or {}).select(args.dimension)
                result = run_edit(
                    instance, dimension, args.project, args.snapshot, args.edit_action,
                    sys.stdin.buffer, namespace=args.namespace,
                )
    except CLICancelled:
        print(json.dumps({"ok": False, "error": "Room edit cancelled"}))
        return 130
    except EditError as error:
        result = {"ok": False, "error": str(error)}
    except Exception as error:
        if not isinstance(
            error,
            (*_botocore_errors(), OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError),
        ):
            raise
        result = {"ok": False, "error": "Room edit could not be verified"}
    response = json.dumps(result)
    if len(response) >= 3 * 1024 * 1024:
        result = {"ok": False, "error": "Room edit response exceeded the size limit"}
        response = json.dumps(result)
    print(response)
    return 0 if result.get("ok") else 2


def run_room_edit_cli(argv: list[str]) -> int:
    """Fast entry point for `python -m josh_room room-edit ...` without importing cli.py."""
    from .tls import initialize_system_trust

    initialize_system_trust()
    parser = argparse.ArgumentParser(prog="josh-room room-edit")
    parser.add_argument("edit_action", choices=("choices", "list", "open", "commit", "session", "foreground"))
    parser.add_argument("project", nargs="?")
    parser.add_argument("--dimension")
    parser.add_argument("--snapshot", default="latest")
    parser.add_argument("--namespace")
    parser.add_argument("--json", action="store_true")
    return dispatch_room_edit(parser.parse_args(argv))

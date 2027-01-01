"""Concrete MinIO, age, v3-catalog, and Restic bridge for Room Store JATs."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from . import auth, keyring
from .cancellation import CLICancelled
from .catalog import Catalog, corroborate_logical_snapshot
from .config import DimensionConfig, config_dir
from .crypto import decrypt_file, encrypt
from .encryption_domain import (
    ROOM_STORE_PREFIX,
    EncryptionMaterial,
    physical_bucket_identity,
    validate_minio_transport,
)
from .git_worktree_repair import inspect_workspace, proposal_digest
from .logical_jat import MAX_LOGICAL_JAT_BYTES, LogicalJat
from .minio import MinioBackend, MinioConfig, validate_bucket_name
from .operations import _display_name, _encrypt_catalog, _read_remote_catalog
from .private_paths import (
    AnonymousSecret,
    PrivatePathError,
    protect_private_directory,
    protect_private_file,
    secure_private_file,
    validate_private_directory,
    verify_private_path,
)
from .progress import report_progress
from .r2 import R2Backend, R2Config
from .restic_store import ResticStore, ResticStoreError, RestoreProgress, SnapshotEntry
from .room_store_components import (
    RccComponentPreparation,
    RoomStoreComponentError,
    _host_platform,
    active_rcc_version,
    capture_rcc_component,
    prepare_rcc_component,
    source_input_sha256,
)
from .room_store_export import PortableExportError, materialize_components
from .room_store_hauler import RoomStoreHaulerError, capture_hauler_component
from .room_store_hauler_runner import ManagedHaulerError, create_managed_hauler_adapter
from .room_store_homebrew import RoomStoreHomebrewError, capture_homebrew_component
from .room_store_operations import (
    SAVE_STAGES,
    RoomStoreOperations,
    RoomStoreOperationsError,
    RoomStorePublicationError,
    SavePreview,
    SaveResult,
    WorkspaceValidationError,
    scan_workspace_for_status,
)
from .s3_backend import S3Backend, S3Config
from .workspace_state import write_stat_workspace_marker

_COMPONENTS = {"rcc_environment", "homebrew_recovery", "hauler_content"}
MAX_CONTEXT_LOGICAL_DESCRIPTORS = 1024
_ROOM_VERSION = re.compile(
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z"
)

_SAVE_CAUSE_TYPES = {
    error_type: error_type.__name__ for error_type in (
        OSError, FileExistsError, FileNotFoundError, PermissionError, TimeoutError,
        TypeError, ValueError, RuntimeError, KeyError, AttributeError,
        ImportError, ModuleNotFoundError,
    )
}


def _save_failure_receipt(error: Exception, stage: str) -> dict[str, str]:
    """Never format exception text, arguments, custom type names, or paths."""
    stage = stage if isinstance(stage, str) and stage in SAVE_STAGES else "operation-save"
    cause_type = _SAVE_CAUSE_TYPES.get(type(error), "UnexpectedError")
    return {
        "stage": stage,
        "cause_type": cause_type,
        "diagnostic": f"Save failed at {stage} ({cause_type})",
    }


class RoomStoreBridgeError(RuntimeError):
    """Public-safe error and optional deletion-confirmation receipt."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "room-store-failed",
        confirmation_token: str | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.confirmation_token = confirmation_token
        self.result = {"ok": False, "error": code}
        if result:
            self.result.update(result)
        if confirmation_token is not None:
            self.result.update(
                {
                    "requires_confirmation": True,
                    "confirmation_token": confirmation_token,
                }
            )
        super().__init__(message)


class _CatalogPublicationError(RuntimeError):
    def __init__(
        self, published: bool | None, descriptor_object_key: str | None = None
    ):
        self.published = published
        self.descriptor_object_key = descriptor_object_key
        super().__init__("Room Store catalog publication failed")


@dataclass(frozen=True, slots=True)
class ExistingRoomStoreContext:
    instance: Path
    backend: MinioBackend
    catalog: Catalog
    catalog_etag: str | None
    store: ResticStore
    private_dir: Path
    material: EncryptionMaterial
    dimension: DimensionConfig
    project_id: str | None
    repository_info: Any
    selected_record: dict | None
    selected_descriptor: LogicalJat | None
    publish_descriptor: Callable[..., None] | None = None
    writable: bool = False
    physical_binding: str = ""
    authority_session: Any | None = None


@dataclass(frozen=True, slots=True)
class _RoomStorePasswordBinding:
    secret: str = field(repr=False)
    generation: int
    repository_id: str | None
    repository_format: int = 2
    repository_prefix: str = ROOM_STORE_PREFIX


@dataclass(frozen=True, slots=True)
class _RoomStoreOperationsKeyset:
    encryption_domain_id: str
    room_store: _RoomStorePasswordBinding
    recovery_recipients: tuple[str, ...]


def _scope(dimension: DimensionConfig, material: EncryptionMaterial) -> str:
    if not isinstance(dimension, DimensionConfig) or dimension.provider not in {
        "minio",
        "r2",
        "s3",
    }:
        raise RoomStoreBridgeError(
            "Room Store requires a supported object-store Dimension",
            code="provider-unsupported",
        )
    if not isinstance(material, EncryptionMaterial):
        raise RoomStoreBridgeError(
            "selected Dimension encryption material is required",
            code="material-required",
        )
    if (
        dimension.encryption_domain_id
        and dimension.encryption_domain_id != material.encryption_domain_id
    ):
        raise RoomStoreBridgeError(
            "selected material does not match the Dimension encryption domain",
            code="domain-mismatch",
        )
    try:
        validate_bucket_name(dimension.bucket)
        validate_minio_transport(
            dimension.endpoint,
            verify_tls=dimension.option("verify_tls", True),
            ca_bundle=dimension.option("ca_bundle"),
        )
        if (
            physical_bucket_identity(
                dimension.provider, dimension.endpoint, dimension.bucket
            )
            != material.keyset.binding
        ):
            raise ValueError("physical binding mismatch")
    except (TypeError, ValueError) as error:
        raise RoomStoreBridgeError(
            "selected storage binding is invalid", code="storage-binding-invalid"
        ) from error
    return material.encryption_domain_id


def _r2_authority_session(
    dimension: DimensionConfig,
    selected_material: EncryptionMaterial | None,
    authority_session: Any | None,
    *,
    allow_initialize: bool,
) -> tuple[Any, EncryptionMaterial]:
    try:
        session = authority_session or auth.create_r2_room_store_authority(
            dimension, allow_initialize=allow_initialize
        )
        material = session.encryption_material
        room_store = session.room_store
        binding = physical_bucket_identity("r2", dimension.endpoint, dimension.bucket)
        if (
            not isinstance(material, EncryptionMaterial)
            or not isinstance(room_store.secret, str)
            or material.keyset.binding != binding
            or room_store.physical_binding != session.authority.physical_binding
            or room_store.encryption_domain_id != material.encryption_domain_id
            or (
                selected_material is not None
                and (
                    selected_material.encryption_domain_id
                    != material.encryption_domain_id
                    or selected_material.recipient != material.recipient
                )
            )
        ):
            raise ValueError(
                "R2 Room Store authority does not match the selected Dimension"
            )
        return session, material
    except RoomStoreBridgeError:
        raise
    except CLICancelled:
        raise
    except auth.R2RoomStoreError as error:
        code = {
            "r2_authorization_session_unavailable": "r2-authorization-required",
            "room_store_capability_unavailable": "r2-authorization-required",
            "room_store_capability_expired": "r2-authorization-required",
            "room_store_capability_invalid": "r2-authorization-required",
            "r2_authorization_scope_mismatch": "storage-binding-invalid",
            "room_store_scope_mismatch": "storage-binding-invalid",
            "room_store_physical_binding_mismatch": "storage-binding-invalid",
            "r2_encryption_domain_mismatch": "encryption-domain-mismatch",
            "r2_encryption_recipient_mismatch": "encryption-recipient-mismatch",
            "room_store_material_missing": "r2-room-store-setup-required",
        }.get(str(error), "r2-room-store-unavailable")
        raise RoomStoreBridgeError("R2 Room Store authority is unavailable",
            code="r2-room-store-unavailable", result={"error_code": code}) from None
    except Exception:  # noqa: BLE001 - auth transport and broker diagnostics are private.
        raise RoomStoreBridgeError(
            "R2 Room Store authority is unavailable", code="r2-room-store-unavailable"
        ) from None


def _r2_operations_keyset(room_store: Any, material: EncryptionMaterial):
    keyset = room_store.keyset
    return _RoomStoreOperationsKeyset(
        encryption_domain_id=material.encryption_domain_id,
        room_store=_RoomStorePasswordBinding(
            secret=room_store.secret,
            generation=room_store.generation,
            repository_id=room_store.repository_id,
            repository_format=keyset.repository_format,
            repository_prefix=keyset.repository_prefix,
        ),
        recovery_recipients=tuple(material.keyset.recovery_recipients),
    )


def _resolve_material(
    dimension: DimensionConfig,
    selected_material: EncryptionMaterial | None,
    authority_session: Any | None,
    *,
    allow_initialize: bool,
) -> tuple[EncryptionMaterial, Any | None]:
    if dimension.provider == "r2":
        session, material = _r2_authority_session(
            dimension,
            selected_material,
            authority_session,
            allow_initialize=allow_initialize,
        )
        return material, session
    if authority_session is not None:
        raise RoomStoreBridgeError(
            "R2 authority cannot be used with this Dimension provider",
            code="provider-binding-mismatch",
        )
    if not isinstance(selected_material, EncryptionMaterial):
        raise RoomStoreBridgeError(
            "selected Dimension encryption material is required",
            code="material-required",
        )
    return selected_material, None


def _repository_locator(dimension: DimensionConfig) -> str:
    if dimension.provider not in {"minio", "r2", "s3"}:
        raise RoomStoreBridgeError(
            "Room Store requires a MinIO, R2, or S3 Dimension",
            code="provider-unsupported",
        )
    try:
        validate_bucket_name(dimension.bucket)
        if dimension.provider == "s3" and urlsplit(dimension.endpoint).scheme != "https":
            raise ValueError("S3 endpoint must use HTTPS")
        validate_minio_transport(
            dimension.endpoint,
            verify_tls=dimension.option("verify_tls", True),
            ca_bundle=dimension.option("ca_bundle"),
        )
        endpoint = urlsplit(dimension.endpoint)
        if endpoint.query or endpoint.fragment:
            raise ValueError("endpoint query or fragment is unsupported")
        base = dimension.endpoint.rstrip("/")
        return f"s3:{base}/{dimension.bucket}/{ROOM_STORE_PREFIX}"
    except (TypeError, ValueError) as error:
        raise RoomStoreBridgeError(
            "Room Store repository locator is invalid",
            code="repository-locator-invalid",
        ) from error


def _cache_directory(
    dimension: DimensionConfig, cache_root: Path | None = None
) -> Path:
    if cache_root is None:
        if os.name == "nt":
            base = (
                Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
                / "josh-room"
                / "cache"
            )
        else:
            base = (
                Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
                / "josh-room"
            )
    else:
        base = Path(cache_root)
    binding = physical_bucket_identity(
        dimension.provider, dimension.endpoint, dimension.bucket
    )
    suffix = hashlib.sha256(binding.encode("utf-8")).hexdigest()
    return base / "room-store" / suffix


@contextmanager
def _private_operation_directory():
    root = config_dir() / "room-store-runtime"
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        protect_private_directory(root)
    except (OSError, PrivatePathError) as error:
        raise RoomStoreBridgeError(
            "private Room Store runtime directory is unavailable",
            code="private-runtime-unavailable",
        ) from error
    with tempfile.TemporaryDirectory(prefix="operation-", dir=root) as path:
        private = Path(path)
        try:
            protect_private_directory(private)
        except PrivatePathError as error:
            raise RoomStoreBridgeError(
                "private Room Store operation directory is unsafe",
                code="private-runtime-unsafe",
            ) from error
        yield private


def _private_cache(directory: Path) -> None:
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        protect_private_directory(directory)
    except (OSError, PrivatePathError) as error:
        raise RoomStoreBridgeError(
            "private Restic cache is unavailable", code="cache-unavailable"
        ) from error


def _create_backend(
    dimension: DimensionConfig, _instance: Path
) -> MinioBackend | R2Backend:
    _repository_locator(dimension)
    try:
        if dimension.provider == "r2":
            return R2Backend(R2Config.from_dimension(dimension))
        if dimension.provider == "s3":
            return S3Backend(S3Config.from_dimension(dimension))
        return MinioBackend(MinioConfig.from_dimension(dimension))
    except Exception:  # noqa: BLE001 - sanitize SDK, TLS, and credential diagnostics at this boundary.
        raise RoomStoreBridgeError(
            "object storage connection is unavailable", code="provider-unavailable"
        ) from None


def _provider_environment(dimension: DimensionConfig) -> dict[str, str]:
    try:
        credentials = keyring.lookup(
            dimension.credential_profile, allow_runtime=dimension.provider == "r2"
        )
    except Exception:  # noqa: BLE001 - native keyring errors may contain backend details.
        raise RoomStoreBridgeError(
            "object storage credential profile is unavailable",
            code="credentials-unavailable",
        ) from None
    values = {
        "AWS_ACCESS_KEY_ID": credentials.get("access-key-id"),
        "AWS_SECRET_ACCESS_KEY": credentials.get("secret-access-key"),
        "AWS_DEFAULT_REGION": dimension.region,
    }
    if credentials.get("session-token"):
        values["AWS_SESSION_TOKEN"] = credentials["session-token"]
    if not values["AWS_ACCESS_KEY_ID"] or not values["AWS_SECRET_ACCESS_KEY"]:
        raise RoomStoreBridgeError(
            "object storage credential profile is incomplete",
            code="credentials-unavailable",
        )
    return {key: value for key, value in values.items() if value}


def _s3_lookup_option(dimension: DimensionConfig) -> dict[str, str]:
    if dimension.provider != "s3":
        return {}
    path_style = dimension.option("path_style", False)
    if "." in dimension.bucket and dimension.endpoint.startswith("https://"):
        # Match the SDK: wildcard TLS certificates cannot cover dotted buckets.
        path_style = True
    return {"s3_bucket_lookup": "path" if path_style else "dns"}


def _restic_store_factory(
    *,
    repository: str,
    cache_dir: Path,
    password_file: Path | AnonymousSecret,
    provider_env: Mapping[str, str],
    ca_bundle: str | None,
    executable: Path,
    s3_bucket_lookup: str | None = None,
) -> ResticStore:
    return ResticStore(
        repository=repository,
        cache_dir=cache_dir,
        password_file=password_file,
        provider_env=provider_env,
        s3_bucket_lookup=s3_bucket_lookup,
        ca_bundle=ca_bundle,
        executable=str(executable),
    )


def _managed_runtime_assets() -> tuple[Path, Path]:
    module = Path(__file__).resolve()
    candidates = (
        (
            module.parent / "_runtime" / "restic-manifest.json",
            module.parent / "_runtime" / "install_restic.py",
        ),
        (
            module.parents[2] / "restic-manifest.json",
            module.parents[1] / "install_restic.py",
        ),
        (
            module.parents[2] / "vscode-extension" / "runtime" / "restic-manifest.json",
            module.parents[2] / "scripts" / "install_restic.py",
        ),
    )
    for manifest, installer in candidates:
        if manifest.is_file() and installer.is_file():
            return manifest, installer
    raise RoomStoreBridgeError(
        "verified Restic runtime assets are unavailable",
        code="restic-runtime-unavailable",
    )


def _runtime_platform() -> str:
    if os.name == "nt" and __import__("sys").maxsize > 2**32:
        return "win32-x64"
    if (
        os.name == "posix"
        and __import__("sys").platform.startswith("linux")
        and __import__("sys").maxsize > 2**32
    ):
        return "linux-x64"
    raise RoomStoreBridgeError(
        "managed Restic runtime platform is unsupported", code="platform-unsupported"
    )


def _shared_restic_executable(platform: str) -> Path:
    prefix = Path(sys.prefix).resolve()
    executable = prefix / ("Scripts/restic.exe" if platform == "win32-x64" else "bin/restic")
    receipt = prefix / "jat-restic.json"
    try:
        if (executable.is_symlink() or not executable.resolve().is_relative_to(prefix)
                or receipt.is_symlink() or receipt.stat().st_size > 4096
                or not executable.is_file() or not os.access(executable, os.X_OK)):
            raise ValueError
        metadata = json.loads(receipt.read_bytes())
        if metadata["version"] != "0.19.1" or metadata["binary_sha256"] != os.environ["JOSH_ROOM_RESTIC_SHA256"]:
            raise ValueError
        with executable.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != metadata["binary_sha256"]:
                raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        raise RoomStoreBridgeError(
            "Shared Restic does not match the verified JAT release", code="restic-runtime-invalid",
        ) from None
    return executable


def _verified_restic_executable(*, runtime_root: Path, install: bool) -> Path:
    """Return only a version/checksum-verified binary beneath its private runtime root."""
    platform = _runtime_platform()
    hinted = os.environ.get("JOSH_ROOM_RESTIC_EXE")
    runtime_root = Path(runtime_root).expanduser()
    runtime_value = os.environ.get("JOSH_ROOM_RESTIC_RUNTIME")
    if os.environ.get("JOSH_ROOM_RESTIC_SHA256") and os.environ.get("JOSH_ROOM_CONTROLLER_ARTIFACT"):
        if hinted or runtime_value:
            raise RoomStoreBridgeError(
                "Shared Restic cannot be overridden", code="restic-runtime-invalid",
            )
        return _shared_restic_executable(platform)
    manifest, installer_path = _managed_runtime_assets()
    if (
        runtime_value
        and Path(runtime_value).expanduser().resolve() != runtime_root.resolve()
    ):
        raise RoomStoreBridgeError(
            "Restic runtime handoff is outside the selected instance",
            code="restic-runtime-invalid",
        )
    binary_name = "restic.exe" if platform == "win32-x64" else "restic"
    expected_path = runtime_root / "restic" / "0.19.1" / platform / binary_name
    if hinted and Path(hinted).expanduser().resolve() != expected_path.resolve():
        raise RoomStoreBridgeError(
            "Restic runtime handoff does not match its private runtime",
            code="restic-runtime-invalid",
        )
    if runtime_root.exists() or runtime_root.is_symlink():
        try:
            verify_private_path(runtime_root, directory=True)
        except PrivatePathError as error:
            raise RoomStoreBridgeError(
                "Restic runtime root is unsafe", code="restic-runtime-invalid"
            ) from error
    elif not install:
        raise RoomStoreBridgeError(
            "verified Restic runtime has not been prepared",
            code="restic-runtime-unavailable",
        )
    else:
        runtime_root.mkdir(parents=True, mode=0o700)
        protect_private_directory(runtime_root)
    if not install and (
        not expected_path.is_file()
        or not expected_path.with_name(binary_name + ".sha256").is_file()
    ):
        raise RoomStoreBridgeError(
            "verified Restic runtime has not been prepared",
            code="restic-runtime-unavailable",
        )
    runtime_dirs = (
        runtime_root / "restic",
        runtime_root / "restic" / "0.19.1",
        runtime_root / "restic" / "0.19.1" / platform,
    )
    try:
        for directory in runtime_dirs:
            if install:
                directory.mkdir(mode=0o700, exist_ok=True)
                protect_private_directory(directory)
            else:
                verify_private_path(directory, directory=True)
    except (OSError, PrivatePathError) as error:
        raise RoomStoreBridgeError(
            "Restic runtime path is unsafe", code="restic-runtime-invalid"
        ) from error
    spec = importlib.util.spec_from_file_location(
        "_josh_room_install_restic", installer_path
    )
    if spec is None or spec.loader is None:
        raise RoomStoreBridgeError(
            "Restic runtime installer is unavailable", code="restic-runtime-unavailable"
        )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        result = module.install_restic(manifest, runtime_root, platform)
        executable = Path(result["executable"]).resolve(strict=True)
    except Exception:  # noqa: BLE001 - installer diagnostics may include private runtime paths.
        raise RoomStoreBridgeError(
            "verified Restic runtime could not be prepared",
            code="restic-runtime-invalid",
        ) from None
    expected = (
        runtime_root
        / "restic"
        / "0.19.1"
        / platform
        / ("restic.exe" if platform == "win32-x64" else "restic")
    ).resolve(strict=True)
    digest_marker = expected.with_name(expected.name + ".sha256")
    try:
        if install:
            protect_private_file(digest_marker)
        else:
            verify_private_path(digest_marker, directory=False)
        binary_info = expected.lstat()
        if not stat.S_ISREG(binary_info.st_mode) or stat.S_ISLNK(binary_info.st_mode):
            raise ValueError("managed binary is not a regular file")
        if os.name == "nt":
            protect_private_file(expected)
        elif (
            binary_info.st_uid != os.getuid()
            or binary_info.st_mode & 0o077
            or not os.access(expected, os.X_OK)
        ):
            raise ValueError("managed binary permissions are unsafe")
    except (OSError, PrivatePathError, ValueError) as error:
        raise RoomStoreBridgeError(
            "verified Restic binary path is unsafe", code="restic-runtime-invalid"
        ) from error
    if executable != expected or (
        hinted and Path(hinted).expanduser().resolve(strict=True) != expected
    ):
        raise RoomStoreBridgeError(
            "Restic runtime handoff does not match its verified pin",
            code="restic-runtime-invalid",
        )
    return executable


def _components(value: Mapping[str, Any] | Sequence[Any]) -> dict[str, Any]:
    if isinstance(value, Mapping):
        if set(value) != _COMPONENTS:
            raise RoomStoreBridgeError(
                "component references must contain the three named slots",
                code="components-invalid",
            )
        result = deepcopy(dict(value))
    elif (
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes))
        and len(value) == 0
    ):
        result = {name: None for name in _COMPONENTS}
    else:
        raise RoomStoreBridgeError(
            "native component references are required; automatic JAT/Hauler capture is not available",
            code="components-required",
        )
    if any(
        component is not None and not isinstance(component, dict)
        for component in result.values()
    ):
        raise RoomStoreBridgeError(
            "component references are invalid", code="components-invalid"
        )
    return result


def _check_required_components(
    components: Mapping[str, Any], required: Sequence[str]
) -> None:
    if any(name not in _COMPONENTS for name in required):
        raise RoomStoreBridgeError(
            "required component selection is invalid", code="components-invalid"
        )
    unresolved = [
        name
        for name in required
        if name != "rcc_environment" and components[name] is None
    ]
    if unresolved:
        raise RoomStoreBridgeError(
            "selected native component capture is unavailable",
            code="components-unsupported",
        )


def _load_descriptor(
    backend,
    instance: Path,
    material: EncryptionMaterial,
    project_id: str,
    index_record: dict,
    private_dir: Path,
) -> LogicalJat:
    if index_record.get("payload_kind") != "room-store-v1":
        raise RoomStoreBridgeError(
            "selected recovery point is a portable JAT, not a logical Room Store JAT",
            code="legacy-snapshot",
        )
    encrypted_path = private_dir / "logical-jat.age"
    plain_path = private_dir / "logical-jat.json"
    try:
        backend.download_file(
            index_record["object_key"],
            encrypted_path,
            index_record["ciphertext_sha256"],
            index_record["ciphertext_size"],
        )
        decrypt_file(
            encrypted_path, [material.identity], plain_path, MAX_LOGICAL_JAT_BYTES
        )
        descriptor = LogicalJat.from_json(plain_path.read_bytes())
        corroborate_logical_snapshot(project_id, index_record, descriptor)
        return descriptor
    except RoomStoreBridgeError:
        raise
    except Exception:  # noqa: BLE001 - age/S3/parser errors can contain private paths.
        raise RoomStoreBridgeError(
            "logical JAT descriptor could not be verified", code="descriptor-invalid"
        ) from None
    finally:
        encrypted_path.unlink(missing_ok=True)
        plain_path.unlink(missing_ok=True)


def _read_catalog(
    backend, instance: Path, dimension: DimensionConfig, material: EncryptionMaterial
):
    try:
        return _read_remote_catalog(
            backend,
            material.identity,
            instance,
            dimension.dimension_id,
            material.encryption_domain_id,
        )
    except Exception:  # noqa: BLE001 - age and provider diagnostics are not public-safe.
        raise RoomStoreBridgeError(
            "encrypted Room catalog is unavailable", code="catalog-unavailable"
        ) from None


def _latest_descriptor(
    backend, instance: Path, dimension, material, project_id, private_dir
):
    catalog, etag = _read_catalog(backend, instance, dimension, material)
    project = catalog.body["projects"].get(project_id)
    if project is None or project.get("latest") is None:
        return catalog, etag, None
    record = catalog.latest(project_id)
    if record.get("payload_kind") != "room-store-v1":
        return catalog, etag, None
    return (
        catalog,
        etag,
        _load_descriptor(backend, instance, material, project_id, record, private_dir),
    )


@contextmanager
def open_pinned_room_store_files(instance, dimension, material, *, exact_read=False):
    """Open a read-only file reader using the already selected keyset."""
    _scope(dimension, material)
    keyset = material.keyset.room_store
    if (
        dimension.provider not in {"minio", "s3"}
        or keyset is None
        or keyset.repository_id is None
        or keyset.repository_format != 2
        or keyset.repository_prefix != ROOM_STORE_PREFIX
    ):
        raise RoomStoreBridgeError("bound Room Store keyset is unavailable", code="room-store-unavailable")
    executable = (
        _verified_restic_executable(runtime_root=Path(instance).parent / "josh-room-runtime", install=True)
        if not exact_read else None
    )
    cache_dir = _cache_directory(dimension)
    _private_cache(cache_dir)
    with (
        AnonymousSecret.open(keyset.secret.encode("ascii") + b"\n") as password,
        _restic_store_factory(
            repository=_repository_locator(dimension),
            cache_dir=cache_dir,
            password_file=password,
            provider_env=_provider_environment(dimension),
            **_s3_lookup_option(dimension),
            ca_bundle=dimension.option("ca_bundle"),
            executable=executable,
        ) as opened,
    ):
        if exact_read:
            from .restic_store import RepositoryInfo
            info = opened.bind_exact_reader(RepositoryInfo(keyset.repository_id, keyset.repository_format))
        else:
            info = opened.open_existing(read_only=True)
        if info.repository_id != keyset.repository_id or info.repository_format != keyset.repository_format:
            raise RoomStoreBridgeError(
                "Restic repository does not match its bound identity", code="repository-binding-mismatch",
            )
        yield opened


@contextmanager
def open_existing_room_store(
    instance: Path,
    dimension: DimensionConfig,
    selected_material: EncryptionMaterial | None,
    *,
    project_id: str | None = None,
    snapshot_id: str = "latest",
    authority_session: Any | None = None,
    anonymous_password: bool = False,
):
    """Open an already-bound store, preparing local tools without remote writes."""
    if dimension.provider == "r2":
        authority_session, material = _r2_authority_session(
            dimension, selected_material, authority_session, allow_initialize=False
        )
    else:
        material = selected_material
    domain_id = _scope(dimension, material)
    physical_binding = physical_bucket_identity(
        dimension.provider, dimension.endpoint, dimension.bucket
    )
    instance = Path(instance)
    backend = _create_backend(dimension, instance)
    repository = _repository_locator(dimension)
    cache_dir = _cache_directory(dimension)
    _private_cache(cache_dir)
    provider_env = _provider_environment(dimension)
    executable = _verified_restic_executable(
        runtime_root=instance.parent / "josh-room-runtime",
        install=True,
    )
    with _private_operation_directory() as operation_dir, ExitStack() as password_scope:
        credential_dir = operation_dir / "credentials"
        staging_dir = operation_dir / "staging"
        credential_dir.mkdir(mode=0o700)
        staging_dir.mkdir(mode=0o700)
        protect_private_directory(credential_dir)
        protect_private_directory(staging_dir)
        password_file = credential_dir / "restic-password"
        try:
            if dimension.provider == "r2":
                room_store = authority_session.room_store
                room_keyset = room_store.keyset
                bound_repository_id = room_store.repository_id
                key_generation = room_store.generation
                repository_format = room_keyset.repository_format
                repository_prefix = room_keyset.repository_prefix
                secret = room_store.secret
            else:
                keyset, _keyset_etag = auth._read_keyset_record_from_backend(
                    dimension, backend
                )
                if keyset is None or keyset.room_store is None:
                    raise RoomStoreBridgeError(
                        "bound Room Store keyset is unavailable",
                        code="room-store-unavailable",
                    )
                if keyset.encryption_domain_id != domain_id:
                    raise RoomStoreBridgeError(
                        "Room Store domain does not match selected material",
                        code="encryption-domain-mismatch",
                    )
                bound_repository_id = keyset.room_store.repository_id
                key_generation = keyset.room_store.generation
                repository_format = keyset.room_store.repository_format
                repository_prefix = keyset.room_store.repository_prefix
                secret = keyset.room_store.secret
            if (
                bound_repository_id is None
                or repository_format != 2
                or repository_prefix != ROOM_STORE_PREFIX
            ):
                raise RoomStoreBridgeError(
                    "bound Room Store keyset is unavailable",
                    code="room-store-unavailable",
                )
            if anonymous_password and dimension.provider in {"minio", "s3"}:
                if keyset != material.keyset:
                    raise RoomStoreBridgeError(
                        "Room Store keyset changed while opening the recovery point",
                        code="room-store-keyset-changed",
                    )
            else:
                _verify_native_room_store_cache(dimension, domain_id, key_generation, secret)
            password = secret.encode("ascii") + b"\n"
            if anonymous_password:
                password_input = password_scope.enter_context(AnonymousSecret.open(password))
            else:
                password_input = password_file
                password_fd = os.open(password_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    secure_private_file(password_fd, password_file)
                    with os.fdopen(password_fd, "wb") as output:
                        password_fd = -1
                        output.write(password)
                        output.flush()
                        os.fsync(output.fileno())
                finally:
                    if password_fd >= 0:
                        os.close(password_fd)
            store = _restic_store_factory(
                repository=repository,
                cache_dir=cache_dir,
                password_file=password_input,
                provider_env=provider_env,
                **_s3_lookup_option(dimension),
                ca_bundle=dimension.option("ca_bundle"),
                executable=executable,
            )
            with store as opened:
                repository_info = opened.open_existing(read_only=True) if anonymous_password else opened.open_existing()
                if (
                    repository_info.repository_id != bound_repository_id
                    or repository_info.repository_format != repository_format
                ):
                    raise RoomStoreBridgeError(
                        "Restic repository does not match its bound identity",
                        code="repository-binding-mismatch",
                    )
                catalog, etag = _read_catalog(backend, instance, dimension, material)
                selected_record = None
                selected_descriptor = None
                if project_id is not None:
                    project = catalog.body["projects"].get(project_id)
                    if project is None:
                        raise RoomStoreBridgeError(
                            "Room Store is unavailable", code="room-unavailable"
                        )
                    selector = (
                        project.get("latest")
                        if snapshot_id == "latest"
                        else snapshot_id
                    )
                    if selector is not None:
                        try:
                            selected_record = catalog.resolve_snapshot(
                                project_id, selector
                            )
                        except ValueError:
                            raise RoomStoreBridgeError(
                                "selected recovery point is unavailable",
                                code="snapshot-unavailable",
                            ) from None
                        if selected_record.get("payload_kind") == "room-store-v1":
                            selected_descriptor = _load_descriptor(
                                backend,
                                instance,
                                material,
                                project_id,
                                selected_record,
                                staging_dir,
                            )
                            descriptor_body = selected_descriptor.to_dict()
                            if (
                                descriptor_body["workspace"]["repository_id"]
                                != repository_info.repository_id
                                or descriptor_body["dimension_id"]
                                != dimension.dimension_id
                                or descriptor_body["encryption_domain_id"] != domain_id
                            ):
                                raise RoomStoreBridgeError(
                                    "selected JAT is outside this Room Store",
                                    code="snapshot-scope-mismatch",
                                )
                yield ExistingRoomStoreContext(
                    instance=instance,
                    backend=backend,
                    catalog=catalog,
                    catalog_etag=etag,
                    store=opened,
                    private_dir=staging_dir,
                    material=material,
                    dimension=dimension,
                    project_id=project_id,
                    repository_info=repository_info,
                    selected_record=selected_record,
                    selected_descriptor=selected_descriptor,
                    physical_binding=physical_binding,
                    authority_session=authority_session,
                )
        finally:
            password_file.unlink(missing_ok=True)


@contextmanager
def open_writable_room_store(
    instance: Path,
    dimension: DimensionConfig,
    selected_material: EncryptionMaterial | None,
    *,
    project_id: str | None = None,
    snapshot_id: str = "latest",
    cancellation: Any = None,
    authority_session: Any | None = None,
):
    """Open or initialize this Dimension's Room Store for an explicit write action."""
    if dimension.provider == "r2":
        authority_session, selected_material = _r2_authority_session(
            dimension, selected_material, authority_session, allow_initialize=True
        )
    domain_id = _scope(dimension, selected_material)
    physical_binding = physical_bucket_identity(
        dimension.provider, dimension.endpoint, dimension.bucket
    )
    instance = Path(instance)
    backend = _create_backend(dimension, instance)
    repository = _repository_locator(dimension)
    cache_dir = _cache_directory(dimension)
    _private_cache(cache_dir)
    provider_env = _provider_environment(dimension)
    executable = _verified_restic_executable(
        runtime_root=instance.parent / "josh-room-runtime",
        install=True,
    )
    with _private_operation_directory() as operation_dir:
        credential_dir = operation_dir / "credentials"
        staging_dir = operation_dir / "staging"
        credential_dir.mkdir(mode=0o700)
        staging_dir.mkdir(mode=0o700)
        protect_private_directory(credential_dir)
        protect_private_directory(staging_dir)

        def ensure_keyset(selected_dimension, selected_backend):
            if dimension.provider == "r2":
                room_store = authority_session.authority.ensure_material_details()
                selected = _r2_operations_keyset(room_store, selected_material)
                if selected.encryption_domain_id != domain_id:
                    raise RoomStoreBridgeError(
                        "Room Store keyset belongs to another encryption domain",
                        code="domain-mismatch",
                    )
                return selected
            keyset = auth.ensure_room_store_keyset(selected_dimension, selected_backend)
            if keyset.encryption_domain_id != domain_id:
                raise RoomStoreBridgeError(
                    "Room Store keyset belongs to another encryption domain",
                    code="domain-mismatch",
                )
            return keyset

        def bind_repository(
            selected_dimension, selected_backend, repository_id, *, expected_generation
        ):
            if dimension.provider == "r2":
                room_store = authority_session.authority.bind_repository_details(
                    repository_id, expected_generation=expected_generation
                )
                return _r2_operations_keyset(room_store, selected_material)
            keyset = auth.bind_room_store_repository(
                selected_dimension,
                selected_backend,
                repository_id,
                expected_generation=expected_generation,
            )
            if keyset.encryption_domain_id != domain_id:
                raise RoomStoreBridgeError(
                    "Room Store keyset belongs to another encryption domain",
                    code="domain-mismatch",
                )
            return keyset

        unused = lambda *_args, **_kwargs: None
        operations = RoomStoreOperations(
            workspace=staging_dir,
            repository=repository,
            cache_dir=cache_dir,
            password_dir=credential_dir,
            store_factory=lambda **kwargs: _restic_store_factory(
                **kwargs,
                provider_env=provider_env,
                **_s3_lookup_option(dimension),
                ca_bundle=dimension.option("ca_bundle"),
                executable=executable,
            ),
            dimension=dimension,
            backend=backend,
            ensure_keyset=ensure_keyset,
            bind_repository=bind_repository,
            read_latest=lambda: (None, None),
            publish_descriptor=unused,
            write_marker=unused,
            descriptor_metadata={
                "dimension_id": dimension.dimension_id,
                "encryption_domain_id": domain_id,
                "room_id": project_id or "room-store-context",
                "components": {name: None for name in _COMPONENTS},
                "source": {},
                "producer": {},
            },
            secure_private_file=secure_private_file,
            validate_private_directory=validate_private_directory,
        )
        keyset, password_file, store = operations._open_store()
        try:
            with store as opened:
                cancelled = (
                    getattr(cancellation, "cancelled", False)
                    if cancellation is not None
                    else False
                )
                if callable(cancelled):
                    cancelled = cancelled()
                if cancelled:
                    raise RoomStoreOperationsError(
                        "Room Store initialization was cancelled"
                    )
                repository_info = opened.initialize()
                keyset = operations._bind_repository(
                    keyset, repository_info.repository_id
                )
                if (
                    keyset.encryption_domain_id != domain_id
                    or keyset.room_store.repository_id != repository_info.repository_id
                    or keyset.room_store.repository_format
                    != repository_info.repository_format
                    or keyset.room_store.repository_prefix != ROOM_STORE_PREFIX
                ):
                    raise RoomStoreBridgeError(
                        "Restic repository does not match its bound identity",
                        code="repository-binding-mismatch",
                    )
                catalog, etag = _read_catalog(
                    backend, instance, dimension, selected_material
                )
                selected_record = None
                selected_descriptor = None
                if project_id is not None:
                    project = catalog.body["projects"].get(project_id)
                    selector = (
                        project.get("latest")
                        if snapshot_id == "latest" and project is not None
                        else snapshot_id if snapshot_id != "latest" else None
                    )
                    if selector is not None:
                        try:
                            selected_record = catalog.resolve_snapshot(project_id, selector)
                        except ValueError:
                            raise RoomStoreBridgeError(
                                "selected recovery point is unavailable",
                                code="snapshot-unavailable",
                            ) from None
                        if selected_record.get("payload_kind") == "room-store-v1":
                            selected_descriptor = _load_descriptor(
                                backend,
                                instance,
                                selected_material,
                                project_id,
                                selected_record,
                                staging_dir,
                            )
                            if (
                                selected_descriptor.to_dict()["workspace"][
                                    "repository_id"
                                ]
                                != repository_info.repository_id
                            ):
                                raise RoomStoreBridgeError(
                                    "catalog points to another Restic repository",
                                    code="repository-binding-mismatch",
                                )

                state = {"catalog": catalog, "etag": etag}

                def publish_descriptor(
                    descriptor: LogicalJat,
                    *,
                    expected_etag: str | None,
                    workspace_signature: str,
                    signature_algorithm: str,
                ) -> None:
                    if not isinstance(descriptor, LogicalJat):
                        raise _CatalogPublicationError(False)
                    body = descriptor.to_dict()
                    if (
                        body["dimension_id"] != dimension.dimension_id
                        or body["encryption_domain_id"] != domain_id
                        or body["workspace"]["repository_id"]
                        != repository_info.repository_id
                        or signature_algorithm != "josh-room-stat-v1"
                        or expected_etag != state["etag"]
                    ):
                        raise _CatalogPublicationError(False)
                    ciphertext_path = staging_dir / "logical-jat.age"
                    descriptor_object_key = None
                    try:
                        recipients = [
                            selected_material.recipient,
                            *keyset.recovery_recipients,
                        ]
                        if len(set(recipients)) < 2:
                            raise ValueError
                        encrypt(
                            descriptor.to_json().encode("utf-8"),
                            recipients,
                            ciphertext_path,
                        )
                        ciphertext_digest = _digest_file(ciphertext_path)
                        descriptor_object_key = f"objects/sha256/{ciphertext_digest}"
                        object_ref = backend.put_file(
                            descriptor_object_key, ciphertext_path
                        )
                        if (
                            object_ref.sha256 != ciphertext_digest
                            or object_ref.size != ciphertext_path.stat().st_size
                        ):
                            raise ValueError
                        candidate = state["catalog"].add_logical_snapshot(
                            body["room_id"],
                            state["catalog"]
                            .body["projects"]
                            .get(body["room_id"], {})
                            .get("display_name", _display_name(body["room_id"])),
                            descriptor,
                            object_ref,
                            workspace_signature,
                        )
                        encrypted_catalog = _encrypt_catalog(
                            candidate, recipients, instance
                        )
                    except Exception:  # noqa: BLE001 - suppress age and provider diagnostics.
                        raise _CatalogPublicationError(
                            False, descriptor_object_key
                        ) from None
                    finally:
                        ciphertext_path.unlink(missing_ok=True)
                    try:
                        new_etag = backend.conditional_catalog_put(
                            encrypted_catalog, expected_etag
                        )
                    except Exception as error:  # noqa: BLE001 - preserve only publication outcome.
                        raise _CatalogPublicationError(
                            getattr(error, "published", None), descriptor_object_key
                        ) from None
                    state.update(catalog=candidate, etag=new_etag)

                if dimension.provider == "r2":
                    bound_material = authority_session.authority.read_material_details()
                    authority_session = replace(
                        authority_session,
                        room_store=bound_material,
                    )
                    if bound_material.repository_id != repository_info.repository_id:
                        raise RoomStoreBridgeError(
                            "R2 repository binding was not durably verified",
                            code="repository-binding-mismatch",
                        )
                yield ExistingRoomStoreContext(
                    instance=instance,
                    backend=backend,
                    catalog=catalog,
                    catalog_etag=etag,
                    store=opened,
                    private_dir=staging_dir,
                    material=selected_material,
                    dimension=dimension,
                    project_id=project_id,
                    repository_info=repository_info,
                    selected_record=selected_record,
                    selected_descriptor=selected_descriptor,
                    publish_descriptor=publish_descriptor,
                    writable=True,
                    physical_binding=physical_binding,
                    authority_session=authority_session,
                )
        finally:
            password_file.unlink(missing_ok=True)


def load_logical_descriptors(
    context: ExistingRoomStoreContext,
) -> dict[tuple[str, str], LogicalJat]:
    """Load every cataloged logical descriptor for a reference planner."""
    if not isinstance(context, ExistingRoomStoreContext):
        raise TypeError("existing Room Store context is invalid")
    result: dict[tuple[str, str], LogicalJat] = {}
    for room_id, project in context.catalog.body["projects"].items():
        for logical_id, record in project["snapshots"].items():
            if record.get("payload_kind") != "room-store-v1":
                continue
            if len(result) >= MAX_CONTEXT_LOGICAL_DESCRIPTORS:
                raise RoomStoreBridgeError(
                    "logical descriptor inventory exceeds the planning limit",
                    code="descriptor-inventory-too-large",
                )
            descriptor = _load_descriptor(
                context.backend,
                context.instance,
                context.material,
                room_id,
                record,
                context.private_dir,
            )
            if (
                descriptor.to_dict()["workspace"]["repository_id"]
                != context.repository_info.repository_id
            ):
                raise RoomStoreBridgeError(
                    "catalog descriptor uses another Restic repository",
                    code="repository-binding-mismatch",
                )
            result[(room_id, logical_id)] = descriptor
    return result


def _prepare_restored_components(
    stage: Path,
    descriptor: LogicalJat,
    restic: ResticStore,
    private_dir: Path,
    jat_root: Path,
    *, verify_hauler=None,
) -> None:
    """Materialize verified components and acquire saved RCC into staged workspace."""
    try:
        with materialize_components(descriptor, restic, private_dir) as components:
            if verify_hauler is not None and components.hauler_archive is not None:
                verify_hauler(components.hauler_archive, descriptor.to_dict()["components"]["hauler_content"]["references"])
            if components.rcc_archive is None:
                return
            if components.rcc_metadata is None:
                raise RoomStoreBridgeError(
                    "saved RCC component metadata is unavailable",
                    code="restore-component-invalid",
                )
            try:
                value = json.loads(components.rcc_metadata.read_text(encoding="utf-8"))
                relative = (
                    value["robot_relative_path"] if isinstance(value, dict) else None
                )
                if not isinstance(relative, str) or not relative or "\\" in relative:
                    raise ValueError
                robot_path = PurePosixPath(relative)
                if robot_path.is_absolute() or any(
                    part in {"", ".", ".."} for part in robot_path.parts
                ):
                    raise ValueError
                resolved_stage = stage.resolve(strict=True)
                robot_file = stage.joinpath(*robot_path.parts)
                current = stage
                for part in robot_path.parts:
                    current = current / part
                    if current.is_symlink():
                        raise ValueError
                robot_file = robot_file.resolve(strict=True)
                robot_file.relative_to(resolved_stage)
                if not robot_file.is_file():
                    raise ValueError
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                raise RoomStoreBridgeError(
                    "saved RCC component does not identify a workspace robot",
                    code="restore-component-invalid",
                ) from None
            adapter = create_managed_hauler_adapter(Path(jat_root))
            adapter.acquire_rcc(
                components.rcc_archive, components.rcc_metadata, stage, robot_file
            )
    except PortableExportError:
        raise RoomStoreBridgeError(
            "saved Room Store components could not be verified",
            code="restore-component-invalid",
        ) from None


def _read_only_snapshot_entries(
    *,
    dimension,
    material,
    backend,
    repository,
    cache_dir,
    runtime_dir,
    provider_env,
    executable,
    snapshot_id,
    authority_session=None,
) -> list[SnapshotEntry]:
    try:
        if dimension.provider == "r2":
            authority_session, _resolved = _r2_authority_session(
                dimension, material, authority_session, allow_initialize=False
            )
            room_store = authority_session.room_store
            keyset = room_store.keyset
            repository_id = room_store.repository_id
            generation = room_store.generation
            secret = room_store.secret
            keyset_domain = room_store.encryption_domain_id
        else:
            keyset, _etag = auth._read_keyset_record_from_backend(dimension, backend)
            if keyset is None or keyset.room_store is None:
                raise ValueError("Room Store repository is not bound")
            repository_id = keyset.room_store.repository_id
            generation = keyset.room_store.generation
            secret = keyset.room_store.secret
            keyset_domain = keyset.encryption_domain_id
        if repository_id is None:
            raise ValueError("Room Store repository is not bound")
        if keyset_domain != material.encryption_domain_id:
            raise ValueError("Room Store domain mismatch")
        _verify_native_room_store_cache(
            dimension, material.encryption_domain_id, generation, secret
        )
        password_file = runtime_dir / "preview-password"
        descriptor = os.open(password_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            secure_private_file(descriptor, password_file)
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(secret.encode("ascii") + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        store = _restic_store_factory(
            repository=repository,
            cache_dir=cache_dir,
            password_file=password_file,
            provider_env=provider_env,
            **_s3_lookup_option(dimension),
            ca_bundle=dimension.option("ca_bundle"),
            executable=executable,
        )
        with store as opened:
            repository_info = opened.open_existing()
            if repository_info.repository_id != repository_id:
                raise ValueError("Room Store repository binding mismatch")
            return list(opened.entries(snapshot_id))
    except Exception:  # noqa: BLE001 - keep backend/path diagnostics out of Preview results.
        raise RoomStoreBridgeError(
            "read-only Restic preview is unavailable", code="preview-unavailable"
        ) from None
    finally:
        (runtime_dir / "preview-password").unlink(missing_ok=True)


def _verify_native_room_store_cache(dimension, domain_id, generation, secret):
    """Check an available native cache against authenticated remote material."""
    try:
        cached_secret = keyring.lookup_room_store_secret(domain_id, generation)
    except keyring.NativeSecretNotFound:
        if dimension.provider not in {"minio", "s3"}:
            raise
        # Fresh clients can have provider credentials without this optional
        # cache entry. The validated, bound remote keyset remains authoritative.
        return
    except keyring.NativeSecretBackendUnavailable:
        if dimension.provider not in {"minio", "s3", "r2"}:
            raise
        return
    if not hmac.compare_digest(cached_secret, secret):
        raise RoomStoreBridgeError(
            "cached Room Store secret does not match its keyset",
            code="room-store-secret-mismatch",
        )


def _component_inputs(workspace, modes, *, homebrew_archive, homebrew_directory,
                      homebrew_installed, hauler_selection):
    installed_capture = None
    if homebrew_installed is not None:
        if not modes or modes["homebrew_recovery"] != "refresh":
            raise ValueError("installed Homebrew capture requires explicit refresh selection")
        if homebrew_archive is not None or homebrew_directory is not None:
            raise ValueError("select one Homebrew recovery input")
        from .homebrew_prefix import capture
        installed_prefix = Path(homebrew_installed["prefix"]).resolve()
        if installed_prefix.is_relative_to(workspace.resolve()) or workspace.resolve().is_relative_to(installed_prefix):
            raise ValueError("installed Homebrew closure must be separate from the workspace baseline")
        installed_capture = capture(homebrew_installed["prefix"], homebrew_installed["formula"])
    if homebrew_directory is not None:
        if homebrew_archive is not None:
            raise ValueError("select one Homebrew recovery input")
        from .room_store_homebrew import recipe_bytes
        recipe_bytes(homebrew_directory)

    if modes:
        if (homebrew_archive is not None or homebrew_directory is not None or homebrew_installed is not None) and modes["homebrew_recovery"] != "refresh":
            raise ValueError("Homebrew input requires refresh selection")
        if hauler_selection is not None and modes["hauler_content"] != "refresh":
            raise ValueError("Hauler input requires refresh selection")
        if modes["homebrew_recovery"] == "refresh" and homebrew_archive is None and homebrew_directory is None and homebrew_installed is None:
            raise ValueError("Homebrew refresh requires a prepared archive")
        if modes["hauler_content"] == "refresh" and hauler_selection is None:
            raise ValueError("Hauler refresh requires explicit content")
    return installed_capture


def _component_hooks(workspace, runtime_dir, modes, *, component_value, required_components,
                     check_component_plan, installed_capture, homebrew_archive, homebrew_directory,
                     hauler_selection, rcc_runtime, jat_root, cancellation, normalize_hauler=None):
    """Prepare local artifacts and resolve them against the caller's open repository."""
    prepared_rcc: RccComponentPreparation | None = None

    def prepare_components(latest_descriptor):
        nonlocal prepared_rcc, homebrew_archive
        check_component_plan(latest_descriptor)
        if installed_capture is not None:
            from .homebrew_prefix import prepare_archive
            homebrew_archive = prepare_archive(installed_capture, runtime_dir / "homebrew-recovery.tar.zst")
        if homebrew_directory is not None:
            from .room_store_homebrew import prepare_recipe_archive
            homebrew_archive = prepare_recipe_archive(homebrew_directory, runtime_dir / "homebrew-recovery.tar.zst")
        if modes and modes["rcc_environment"] != "refresh":
            return
        prior_rcc = (
            latest_descriptor.to_dict()["components"]["rcc_environment"]
            if latest_descriptor is not None else None
        )
        try:
            prepared_rcc = prepare_rcc_component(
                workspace=workspace,
                prior_component=prior_rcc,
                directory=runtime_dir / "rcc-component",
                cancellation=cancellation,
                rcc_runtime=rcc_runtime,
            )
        except RoomStoreComponentError as error:
            raise RoomStoreBridgeError(
                str(error), code="rcc-capture-failed", result=error.result
            ) from None

    def resolve_components(opened_store, latest_descriptor):
        prior_components = (
            latest_descriptor.to_dict()["components"]
            if latest_descriptor is not None
            else {name: None for name in _COMPONENTS}
        )
        prior_rcc = prior_components["rcc_environment"]
        if modes and modes["rcc_environment"] != "refresh":
            rcc_component = prior_rcc if modes["rcc_environment"] == "keep" else None
        elif (workspace / "robot.yaml").exists() or prior_rcc is not None:
            try:
                rcc_component = capture_rcc_component(
                    workspace=workspace,
                    prior_component=prior_rcc,
                    repository_id=opened_store.repository_info.repository_id,
                    repository_format=opened_store.repository_info.repository_format,
                    restic=opened_store,
                    cancellation=cancellation,
                    rcc_runtime=rcc_runtime,
                    prepared=prepared_rcc,
                )
            except RoomStoreComponentError as error:
                raise RoomStoreBridgeError(
                    str(error), code="rcc-capture-failed", result=error.result
                ) from None
        else:
            rcc_component = component_value["rcc_environment"]
        resolved = {**component_value, "rcc_environment": rcc_component}
        if modes:
            for name in ("homebrew_recovery", "hauler_content"):
                resolved[name] = prior_components[name] if modes[name] == "keep" else None
        managed_adapter = None

        def adapter():
            nonlocal managed_adapter
            if jat_root is None:
                raise RoomStoreOperationsError("selected native components require the managed JAT runtime")
            if managed_adapter is None:
                managed_adapter = create_managed_hauler_adapter(Path(jat_root), cancellation=cancellation)
            return managed_adapter

        try:
            if homebrew_archive is not None:
                installed_options = {}
                if installed_capture is not None:
                    from .homebrew_prefix import manifest_digest
                    installed_options["installed_manifest_sha256"] = manifest_digest(installed_capture[0])
                resolved["homebrew_recovery"] = capture_homebrew_component(
                    archive=homebrew_archive, prior_component=prior_components["homebrew_recovery"],
                    repository_id=opened_store.repository_info.repository_id,
                    repository_format=opened_store.repository_info.repository_format,
                    restic=opened_store, validator=adapter, cancellation=cancellation,
                    **installed_options,
                )
            if hauler_selection is not None:
                selected_adapter = adapter()
                local_images = selected_adapter.local_images(
                    hauler_selection["images"], all_images=hauler_selection["all_images"],
                ) if hauler_selection["images"] or hauler_selection["all_images"] else []
                resolved["hauler_content"] = capture_hauler_component(
                    workspace=workspace, prior_component=prior_components["hauler_content"],
                    repository_id=opened_store.repository_info.repository_id,
                    repository_format=opened_store.repository_info.repository_format,
                    restic=opened_store, hauler=selected_adapter, hauler_version=selected_adapter.hauler_version,
                    local_images=local_images, manifests=hauler_selection["manifests"],
                    files=hauler_selection["files"], cancellation=cancellation,
                    **({"normalize_archive": normalize_hauler} if normalize_hauler else {}),
                )
                if local_images != (selected_adapter.local_images(
                    hauler_selection["images"], all_images=hauler_selection["all_images"],
                ) if hauler_selection["images"] or hauler_selection["all_images"] else []):
                    raise RoomStoreOperationsError("local image selection changed during capture")
        except (ManagedHaulerError, RoomStoreHaulerError, RoomStoreHomebrewError) as error:
            raise RoomStoreOperationsError(str(error)) from None
        missing = [name for name in required_components if resolved[name] is None]
        if missing:
            raise RoomStoreOperationsError(
                "selected native component capture is unavailable"
            )
        check_component_plan(latest_descriptor)
        return resolved

    return prepare_components, resolve_components


def _build_operations(
    *,
    instance: Path,
    dimension: DimensionConfig,
    project_id: str,
    workspace: Path,
    material: EncryptionMaterial,
    components,
    display_name: str | None,
    backend,
    runtime_dir: Path,
    executable: Path,
    rcc_runtime: Path | str | None = None,
    required_components: Sequence[str] = (),
    cancellation=None,
    active_runtime_root: Path | None = None,
    authority_session: Any | None = None,
    hauler_selection: Mapping[str, Any] | None = None,
    component_selection: Mapping[str, Any] | None = None,
    homebrew_installed: Mapping[str, Any] | None = None,
    homebrew_directory: Path | None = None,
    homebrew_archive: Path | None = None,
    jat_root: Path | None = None,
    component_plan_token: str | None = None,
    agent_plan: Mapping[str, Any] | None = None,
    publication_hook: Any = None,
):
    from .component_selection import selection_request
    component_selection = selection_request(component_selection)
    modes = component_selection["components"] if component_selection else None
    installed_capture = _component_inputs(
        workspace, modes, homebrew_archive=homebrew_archive, homebrew_directory=homebrew_directory,
        homebrew_installed=homebrew_installed, hauler_selection=hauler_selection,
    )
    original_archive = homebrew_archive

    def check_component_plan(latest):
        if component_plan_token is None:
            return
        from .component_selection import plan_token
        from .workspace_policy import load_capture_policy
        actual = plan_token(component_selection, dimension=dimension.dimension_id, project=project_id, workspace=workspace, policy_sha256=load_capture_policy(workspace, active_runtime_root=active_runtime_root).sha256, archive=original_archive, directory=homebrew_directory, hauler=hauler_selection, installed=homebrew_installed, installed_manifest=installed_capture[0] if installed_capture else None, prior_snapshot=latest.to_dict()["logical_jat_id"] if latest else None, agent_plan=agent_plan)
        if actual != component_plan_token:
            raise RoomStoreBridgeError("component preview is stale", code="component-plan-stale")

    domain_id = _scope(dimension, material)
    repository = _repository_locator(dimension)
    cache_dir = _cache_directory(dimension)
    _private_cache(cache_dir)
    provider_env = _provider_environment(dimension)
    component_value = _components(components)
    _check_required_components(component_value, required_components)
    recipients = [material.recipient, *material.keyset.recovery_recipients]
    if len(set(recipients)) < 2:
        raise RoomStoreBridgeError(
            "two distinct age recipients are required", code="recipients-unavailable"
        )
    metadata = {
        "dimension_id": dimension.dimension_id,
        "encryption_domain_id": domain_id,
        "room_id": project_id,
        "components": component_value,
        "source": {},
        "producer": {
            "josh_room_version": _room_version(),
            "restic_version": "0.19.1",
            "source_platform": _source_platform(),
            "restore_platforms": [_source_platform()],
        },
    }
    state: dict[str, Any] = {
        "catalog": None,
        "etag": None,
        "object_ref": None,
        "display_name": None,
        "latest_descriptor": None,
        "installed_capture": installed_capture,
        "workspace_evidence": None,
    }

    def read_latest():
        catalog, etag, descriptor = _latest_descriptor(
            backend,
            instance,
            dimension,
            material,
            project_id,
            runtime_dir,
        )
        state["catalog"] = catalog
        state["etag"] = etag
        state["latest_descriptor"] = descriptor
        project = catalog.body["projects"].get(project_id)
        if project is not None and project.get("latest") is not None:
            latest_record = project["snapshots"].get(project["latest"])
            if (
                isinstance(latest_record, dict)
                and latest_record.get("payload_kind") == "room-store-v1"
            ):
                state["workspace_evidence"] = (
                    latest_record.get("workspace_signature"),
                    latest_record.get("signature_algorithm"),
                    latest_record.get("capture_policy_sha256"),
                )
            else:
                state["workspace_evidence"] = None
        state["display_name"] = (
            display_name
            or (project["display_name"] if project else None)
            or _display_name(project_id)
        )
        return descriptor, etag

    def read_snapshot_entries(snapshot_id: str):
        return _read_only_snapshot_entries(
            dimension=dimension,
            material=material,
            backend=backend,
            repository=repository,
            cache_dir=cache_dir,
            runtime_dir=runtime_dir,
            provider_env=provider_env,
            executable=executable,
            snapshot_id=snapshot_id,
            authority_session=authority_session,
        )

    def publish_descriptor(
        descriptor: LogicalJat,
        *,
        expected_etag: str | None,
        workspace_signature: str,
        signature_algorithm: str,
        before_catalog_cas=None,
    ) -> None:
        check_component_plan(state.get("latest_descriptor"))
        if signature_algorithm != "josh-room-stat-v1":
            raise _CatalogPublicationError(False)
        if state["catalog"] is None or state["etag"] != expected_etag:
            raise _CatalogPublicationError(False)
        if agent_plan is not None and descriptor.to_dict()["logical_jat_id"] in state["catalog"].body["projects"].get(project_id, {}).get("snapshots", {}):
            raise _CatalogPublicationError(False)
        ciphertext_path = runtime_dir / "logical-jat.age"
        descriptor_object_key = None
        try:
            encrypt(descriptor.to_json().encode("utf-8"), recipients, ciphertext_path)
            ciphertext_digest = _digest_file(ciphertext_path)
            descriptor_object_key = f"objects/sha256/{ciphertext_digest}"
            object_ref = backend.put_file(descriptor_object_key, ciphertext_path)
            if (
                object_ref.sha256 != ciphertext_digest
                or object_ref.size != ciphertext_path.stat().st_size
            ):
                raise ValueError("logical descriptor object metadata mismatch")
        except Exception:  # noqa: BLE001 - provider errors may contain endpoint or request details.
            ciphertext_path.unlink(missing_ok=True)
            raise _CatalogPublicationError(False, descriptor_object_key) from None
        finally:
            ciphertext_path.unlink(missing_ok=True)
        try:
            candidate = state["catalog"].add_logical_snapshot(
                project_id,
                display_name or state["display_name"] or _display_name(project_id),
                descriptor,
                object_ref,
                workspace_signature,
            )
            encrypted_catalog = _encrypt_catalog(candidate, recipients, instance)
        except Exception:  # noqa: BLE001 - catalog/age errors can include local paths.
            raise _CatalogPublicationError(False, descriptor_object_key) from None
        if before_catalog_cas is not None:
            try:
                before_catalog_cas(descriptor, object_ref, workspace_signature)
            except CLICancelled as error:
                error.result.update(publication_state="rejected", candidate_logical_jat_id=descriptor.to_dict()["logical_jat_id"])
                raise
            except BaseException as error:
                raise _CatalogPublicationError(False, descriptor_object_key) from error
        try:
            etag = backend.conditional_catalog_put(encrypted_catalog, expected_etag)
        except Exception as error:  # noqa: BLE001 - preserve tri-state outcome and redact diagnostics.
            raise _CatalogPublicationError(
                getattr(error, "published", None), descriptor_object_key
            ) from None
        state.update(catalog=candidate, etag=etag, object_ref=object_ref)

    prepare_components, resolve_components = _component_hooks(
        workspace, runtime_dir, modes, component_value=component_value,
        required_components=required_components, check_component_plan=check_component_plan,
        installed_capture=installed_capture, homebrew_archive=homebrew_archive,
        homebrew_directory=homebrew_directory, hauler_selection=hauler_selection,
        rcc_runtime=rcc_runtime, jat_root=jat_root, cancellation=cancellation,
    )

    def write_marker(
        descriptor,
        *,
        clean,
        workspace_signature,
        signature_algorithm,
        capture_policy_sha256,
    ):
        write_stat_workspace_marker(
            workspace,
            dimension_id=dimension.dimension_id,
            encryption_domain_id=domain_id,
            project_id=project_id,
            snapshot_id=descriptor.to_dict()["logical_jat_id"],
            display_name=state["display_name"]
            or display_name
            or _display_name(project_id),
            workspace_signature=workspace_signature,
            signature_algorithm=signature_algorithm,
            capture_policy_sha256=capture_policy_sha256,
            path_binding=workspace,
        )

    def ensure_keyset(selected_dimension, selected_backend):
        if dimension.provider == "r2":
            room_store = authority_session.authority.ensure_material_details()
            selected = _r2_operations_keyset(room_store, material)
            if selected.encryption_domain_id != domain_id:
                raise RoomStoreBridgeError(
                    "Room Store keyset belongs to another encryption domain",
                    code="domain-mismatch",
                )
            return selected
        keyset = auth.ensure_room_store_keyset(selected_dimension, selected_backend)
        if keyset.encryption_domain_id != domain_id:
            raise RoomStoreBridgeError(
                "Room Store keyset belongs to another encryption domain",
                code="domain-mismatch",
            )
        return keyset

    def bind_repository(
        selected_dimension, selected_backend, repository_id, *, expected_generation
    ):
        if dimension.provider == "r2":
            room_store = authority_session.authority.bind_repository_details(
                repository_id, expected_generation=expected_generation
            )
            return _r2_operations_keyset(room_store, material)
        keyset = auth.bind_room_store_repository(
            selected_dimension,
            selected_backend,
            repository_id,
            expected_generation=expected_generation,
        )
        if keyset.encryption_domain_id != domain_id:
            raise RoomStoreBridgeError(
                "Room Store keyset belongs to another encryption domain",
                code="domain-mismatch",
            )
        return keyset

    def store_factory(*, repository, cache_dir, password_file):
        return _restic_store_factory(
            repository=repository,
            cache_dir=cache_dir,
            password_file=password_file,
            provider_env=provider_env,
            **_s3_lookup_option(dimension),
            ca_bundle=dimension.option("ca_bundle"),
            executable=executable,
        )

    operations = RoomStoreOperations(
        workspace=workspace,
        repository=repository,
        cache_dir=cache_dir,
        password_dir=runtime_dir,
        store_factory=store_factory,
        dimension=dimension,
        backend=backend,
        ensure_keyset=ensure_keyset,
        bind_repository=bind_repository,
        read_latest=read_latest,
        read_catalog_signature=lambda: state["workspace_evidence"],
        read_snapshot_entries=read_snapshot_entries,
        publish_descriptor=publish_descriptor,
        write_marker=write_marker,
        descriptor_metadata=metadata,
        resolve_components=resolve_components,
        prepare_components=prepare_components,
        **({"publication_hook": publication_hook} if publication_hook is not None else {}),
        **({"descriptor_id": agent_plan["workspace_candidate_id"]} if agent_plan is not None else {}),
        active_runtime_root=active_runtime_root,
        secure_private_file=secure_private_file,
        validate_private_directory=validate_private_directory,
    )
    return operations, state, display_name or _display_name(project_id)


def _room_version() -> str:
    extension_version = os.environ.get("JOSH_ROOM_EXTENSION_VERSION")
    if extension_version is not None:
        if not _ROOM_VERSION.fullmatch(extension_version):
            raise RoomStoreBridgeError(
                "Josh Room extension version is invalid",
                code="runtime-version-invalid",
            )
        return extension_version
    try:
        return version("josh-room")
    except PackageNotFoundError:
        raise RoomStoreBridgeError(
            "Josh Room package version is unavailable",
            code="runtime-version-unavailable",
        ) from None


def _source_platform() -> str:
    if os.name == "nt":
        return "win32-x64"
    if os.name == "posix" and os.uname().machine in {"x86_64", "amd64"}:
        return "linux-x64"
    raise RoomStoreBridgeError(
        "Room Store source platform is unsupported", code="platform-unsupported"
    )


def _digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _operation_inputs(instance, dimension, project_id, source, material):
    if (
        not isinstance(project_id, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", project_id) is None
    ):
        raise RoomStoreBridgeError("Room ID is invalid", code="room-invalid")
    domain_id = _scope(dimension, material)
    workspace = Path(source)
    if not workspace.is_dir():
        raise RoomStoreBridgeError(
            "workspace directory is unavailable", code="workspace-unavailable"
        )
    backend = _create_backend(dimension, Path(instance))
    return workspace, domain_id, backend


def _preview_output(preview: SavePreview, *, rcc_capture_pending: bool = False) -> dict:
    return {
        "ok": True,
        "scanned_bytes": preview.scanned_bytes,
        "restic_data_added_bytes": preview.restic_added_bytes,
        "previous_entry_count": preview.previous_entry_count,
        "current_entry_count": preview.current_entry_count,
        "deleted_paths": list(preview.deleted_paths),
        "deletion_confirmation_token": preview.deletion_confirmation_token,
        "workspace_signature": preview.workspace_signature,
        "signature_algorithm": preview.signature_algorithm,
        "capture_policy_sha256": preview.capture_policy_sha256,
        "rcc_capture_pending": rcc_capture_pending,
    }


def _rcc_capture_pending(workspace: Path, parent: LogicalJat | None) -> bool:
    if not (workspace / "robot.yaml").exists():
        return False
    if parent is None:
        return True
    prior = parent.to_dict()["components"]["rcc_environment"]
    if prior is None:
        return True
    try:
        rcc_version = active_rcc_version()
        current_input = source_input_sha256(workspace, rcc_version)
    except (RoomStoreComponentError, OSError, ValueError):
        return True
    return not (
        prior.get("source_input_sha256") == current_input
        and prior.get("rcc_version") == rcc_version
        and prior.get("platform") == _host_platform()
    )


def preview_room_store(
    instance: Path,
    dimension: DimensionConfig,
    project_id: str,
    source: Path,
    selected_material: EncryptionMaterial | None,
    *,
    snapshot_id: str = "latest",
    components: Mapping[str, Any] | Sequence[Any],
    rcc_runtime: Path | str | None = None,
    required_components: Sequence[str] = (),
    authority_session: Any | None = None,
    hauler_selection: Mapping[str, Any] | None = None,
    component_selection: Mapping[str, Any] | None = None,
    homebrew_installed: Mapping[str, Any] | None = None,
    homebrew_directory: Path | None = None,
    homebrew_archive: Path | None = None,
    agent_selection: Mapping[str, Any] | None = None,
) -> dict:
    """Preview an explicit Save, preparing local tools without remote writes."""
    from .composition import require_uncomposed_workspace

    require_uncomposed_workspace(source)
    from .component_selection import selection_digest, selection_plan, selection_request
    component_selection = selection_request(component_selection)
    component_value = _components(components)
    _check_required_components(component_value, required_components)
    selected_material, authority_session = _resolve_material(
        dimension,
        selected_material,
        authority_session,
        allow_initialize=False,
    )
    workspace, _domain_id, backend = _operation_inputs(
        instance, dimension, project_id, source, selected_material
    )
    try:
        active_runtime = (
            Path(os.environ["ROBOCORP_HOME"])
            if os.environ.get("ROBOCORP_HOME")
            else None
        )
        runtime_root = Path(instance).parent / "josh-room-runtime"
        executable = _verified_restic_executable(
            runtime_root=runtime_root, install=True
        )
        with _private_operation_directory() as runtime_dir:
            operations, state, _display = _build_operations(
                instance=Path(instance),
                dimension=dimension,
                project_id=project_id,
                workspace=workspace,
                material=selected_material,
                components=component_value,
                display_name=None,
                backend=backend,
                runtime_dir=runtime_dir,
                executable=executable,
                rcc_runtime=rcc_runtime,
                required_components=required_components,
                active_runtime_root=active_runtime
                if active_runtime and active_runtime.is_dir()
                else None,
                authority_session=authority_session,
                component_selection=component_selection,
                hauler_selection=hauler_selection,
                homebrew_installed=homebrew_installed,
                homebrew_directory=homebrew_directory,
                homebrew_archive=homebrew_archive,
            )
            if snapshot_id == "latest":
                preview = operations.preview()
                latest = state["latest_descriptor"]
                output = _preview_output(
                    preview, rcc_capture_pending=_rcc_capture_pending(workspace, latest)
                )
                output.update(hauler_capture_pending=hauler_selection is not None,
                              homebrew_capture_pending=homebrew_archive is not None or homebrew_directory is not None or homebrew_installed is not None)
                agent_plan = None
                if agent_selection is not None:
                    from .native_agent_save import preview as preview_agents
                    if not component_selection:
                        raise ValueError("agent Save requires explicit workspace component selection")
                    agent_plan = preview_agents(instance, dimension, selected_material, project_id, workspace,
                                                agent_selection, output, latest.to_dict()["logical_jat_id"] if latest else None)
                    output["agent_plan"] = agent_plan
                if component_selection:
                    prior = latest.to_dict()["components"] if latest else {}
                    output["component_selection_sha256"] = selection_digest(component_selection)
                    from .component_selection import plan_token
                    output["component_plan_token"] = plan_token(component_selection, dimension=dimension.dimension_id, project=project_id, workspace=workspace, policy_sha256=output["capture_policy_sha256"], archive=homebrew_archive, directory=homebrew_directory, hauler=hauler_selection, installed=homebrew_installed, installed_manifest=state["installed_capture"][0] if homebrew_installed else None, prior_snapshot=latest.to_dict()["logical_jat_id"] if latest else None, agent_plan=agent_plan)
                    output["component_plan"] = selection_plan(component_selection, prior, rcc_present=(workspace / "robot.yaml").is_file(), homebrew=homebrew_archive is not None or homebrew_directory is not None or homebrew_installed is not None, hauler=hauler_selection is not None)
                    output["rcc_capture_pending"] = output["component_plan"]["rcc_environment"]["state"] == "pending"
                if homebrew_installed is not None:
                    from .homebrew_prefix import manifest_digest
                    installed, _data = state["installed_capture"]
                    output["component_plan"]["homebrew_recovery"].update(
                        restore_mode="same-platform-exact-prefix-bundled-libc",
                        manifest_sha256=manifest_digest(installed),
                        platform=installed["platform"], prefix=installed["prefix"],
                        estimated_logical_bytes=sum(record["bytes"] for record in installed["files"].values()),
                    )
                    if "packages" in installed:
                        output["component_plan"]["homebrew_recovery"].update(
                            restore_mode="same-platform-exact-prefix-bundled-runtime",
                            packages=[{"name": name, "version": package["version"], "role": package["role"]}
                                      for name, package in installed["packages"].items()],
                        )
                return output
            else:
                catalog, _catalog_etag = _read_catalog(
                    backend, Path(instance), dimension, selected_material
                )
                try:
                    record = catalog.resolve_snapshot(project_id, snapshot_id)
                except ValueError:
                    raise RoomStoreBridgeError(
                        "selected logical JAT is unavailable",
                        code="snapshot-unavailable",
                    ) from None
                parent = _load_descriptor(
                    backend,
                    Path(instance),
                    selected_material,
                    project_id,
                    record,
                    runtime_dir,
                )
            return _preview_output(
                operations.preview(parent),
                rcc_capture_pending=_rcc_capture_pending(workspace, parent),
            )
    except WorkspaceValidationError as error:
        raise RoomStoreBridgeError(
            str(error),
            code="preview-invalid",
            result={"diagnostic": str(error)},
        ) from None
    except RoomStoreOperationsError as error:
        if "Git storage is not self-contained" in str(error) or "linked worktrees" in str(error):
            try:
                records = inspect_workspace(workspace)
            except (OSError, RuntimeError, ValueError):
                records = ()
            if records:
                raise RoomStoreBridgeError(
                    "stale Git worktree records can be cleaned before retrying Save",
                    code="stale-worktree-repair-available",
                    result={
                        "repair_records": [record.to_dict() for record in records],
                        "repair_repository": records[0].repository,
                        "proposal_digest": proposal_digest(records),
                    },
                ) from None
        raise RoomStoreBridgeError(str(error), code="preview-invalid") from None


def save_room_store(instance, dimension, project_id, source, selected_material, *, agent_selection=None, agent_plan=None, **options):
    if agent_selection is None:
        if agent_plan is not None:
            raise ValueError("agent plan requires explicit agent selection")
        return _save_room_store_workspace(instance, dimension, project_id, source, selected_material, **options)
    from .native_agent_save import save
    return save(instance, dimension, selected_material, project_id, source, agent_selection, agent_plan,
                lambda attempt: _save_room_store_workspace(instance, dimension, project_id, source, selected_material,
                    agent_plan=agent_plan, publication_hook=attempt, **options))


def _save_room_store_workspace(
    instance: Path,
    dimension: DimensionConfig,
    project_id: str,
    source: Path,
    selected_material: EncryptionMaterial | None,
    *,
    components: Mapping[str, Any] | Sequence[Any],
    display_name: str | None = None,
    confirmation_token: str | None = None,
    on_progress=None,
    cancellation=None,
    rcc_runtime: Path | str | None = None,
    required_components: Sequence[str] = (),
    authority_session: Any | None = None,
    hauler_selection: Mapping[str, Any] | None = None,
    component_selection: Mapping[str, Any] | None = None,
    homebrew_installed: Mapping[str, Any] | None = None,
    homebrew_directory: Path | None = None,
    homebrew_archive: Path | None = None,
    jat_root: Path | None = None,
    preflight_scan: Any = None,
    component_plan_token: str | None = None,
    agent_plan: Mapping[str, Any] | None = None,
    publication_hook: Any = None,
) -> dict:
    from .composition import require_uncomposed_workspace
    from .local_save_receipt import invalidate, read_noop, write_verified_receipt

    require_uncomposed_workspace(source)
    from .component_selection import selection_digest, selection_request
    component_selection = selection_request(component_selection)

    if cancellation is not None and cancellation.cancelled:
        raise CLICancelled
    component_value = _components(components)
    _check_required_components(component_value, required_components)
    if (
        not any(component_value.values())
        and not required_components
        and hauler_selection is None
        and homebrew_archive is None
        and homebrew_directory is None
        and homebrew_installed is None
        and component_selection is None
        and component_plan_token is None
        and publication_hook is None
        and rcc_runtime is None
        and confirmation_token is None
        and authority_session is None
        and dimension.provider in {"minio", "s3"}
        and isinstance(selected_material, EncryptionMaterial)
    ):
        _scope(dimension, selected_material)
        cached = read_noop(instance, source, dimension, project_id)
        if cached is not None:
            if cancellation is not None and cancellation.cancelled:
                raise CLICancelled
            return cached
    invalidate(instance, source)
    selected_material, authority_session = _resolve_material(
        dimension,
        selected_material,
        authority_session,
        allow_initialize=dimension.provider == "r2",
    )
    workspace, _domain_id, backend = _operation_inputs(
        instance, dimension, project_id, source, selected_material
    )
    active_runtime = (
        Path(os.environ["ROBOCORP_HOME"]) if os.environ.get("ROBOCORP_HOME") else None
    )
    stage = "restic-runtime"
    operations = None
    try:
        runtime_root = Path(instance).parent / "josh-room-runtime"
        executable = _verified_restic_executable(
            runtime_root=runtime_root, install=True
        )
        stage = "private-runtime"
        with _private_operation_directory() as runtime_dir:
            stage = "operations-build"
            operations, state, resolved_display_name = _build_operations(
                instance=Path(instance),
                dimension=dimension,
                project_id=project_id,
                workspace=workspace,
                material=selected_material,
                components=component_value,
                display_name=display_name,
                backend=backend,
                runtime_dir=runtime_dir,
                executable=executable,
                rcc_runtime=rcc_runtime,
                required_components=required_components,
                cancellation=cancellation,
                active_runtime_root=active_runtime
                if active_runtime and active_runtime.is_dir()
                else None,
                authority_session=authority_session,
                hauler_selection=hauler_selection,
                homebrew_installed=homebrew_installed,
                homebrew_directory=homebrew_directory,
                homebrew_archive=homebrew_archive,
                component_selection=component_selection,
                jat_root=jat_root,
                component_plan_token=component_plan_token,
                agent_plan=agent_plan,
                publication_hook=publication_hook,
            )
            stage = "operation-save"
            result: SaveResult = operations.save(
                deletion_confirmation_token=confirmation_token,
                on_progress=on_progress,
                cancellation=cancellation,
                preflight_scan=preflight_scan,
            )
            stage = "save-result"
            descriptor = result.descriptor
            logical_id = descriptor.to_dict()["logical_jat_id"] if descriptor else None
            output = {
                "ok": True,
                "status": result.status,
                "dimension_id": dimension.dimension_id,
                "encryption_domain_id": selected_material.encryption_domain_id,
                "project_id": project_id,
                "snapshot_id": logical_id,
                "workspace_snapshot_id": result.snapshot_id,
                "workspace_parent_snapshot_id": (
                    descriptor.to_dict()["workspace"].get("parent_snapshot_id")
                    if descriptor
                    else None
                ),
                "data_added_bytes": result.data_added_bytes,
                "scanned_bytes": result.scanned_bytes,
                "workspace_signature": result.workspace_signature,
                "signature_algorithm": result.signature_algorithm,
                "capture_policy_sha256": result.capture_policy_sha256,
                "display_name": resolved_display_name,
                "has_external_components": bool(descriptor and any(
                    descriptor.to_dict()["components"][name] is not None
                    for name in ("homebrew_recovery", "hauler_content")
                )),
            }
            if component_selection and descriptor:
                output["component_selection_sha256"] = selection_digest(component_selection)
                output["component_receipt"] = {name: {
                    "status": "excluded" if mode == "omit" else "absent" if descriptor.to_dict()["components"][name] is None else "reused" if mode == "keep" or result.status == "already-saved" else "captured-or-reused",
                    "reference": descriptor.to_dict()["components"][name],
                } for name, mode in component_selection["components"].items()}
            object_ref = state.get("object_ref")
            if object_ref is not None:
                output["object_key"] = object_ref.key
                output["ciphertext_sha256"] = object_ref.sha256
                output["ciphertext_size"] = object_ref.size
            if result.status == "saved" and result.publication_state == "committed":
                stage = "save-receipt"
                write_verified_receipt(instance, workspace, dimension, descriptor.to_dict(), output)
            stage = "private-runtime-cleanup"
            return output
    except RoomStoreBridgeError:
        raise
    except RoomStorePublicationError as error:
        raise RoomStoreBridgeError(
            "Room Store catalog publication needs reconciliation",
            code="catalog-publication-" + error.publication_state,
            result=error.result,
        ) from None
    except RoomStoreOperationsError as error:
        if error.deletion_confirmation_token:
            raise RoomStoreBridgeError(
                "suspicious workspace deletions need confirmation",
                code="deletion-confirmation-required",
                confirmation_token=error.deletion_confirmation_token,
            ) from None
        failure_stage = error.result.get("stage", getattr(operations, "save_stage", stage))
        if failure_stage not in SAVE_STAGES:
            failure_stage = "operation-save"
        diagnostic = f"Save failed at {failure_stage}: {error}"
        raise RoomStoreBridgeError(
            diagnostic, code="save-failed",
            result={**error.result, "stage": failure_stage, "diagnostic": diagnostic},
        ) from None
    except Exception as error:  # noqa: BLE001 - emit only program-owned stage and allowlisted type.
        if stage == "operation-save":
            stage = getattr(operations, "save_stage", stage)
        receipt = _save_failure_receipt(error, stage)
        raise RoomStoreBridgeError(
            receipt["diagnostic"], code="save-failed", result=receipt
        ) from None


def _restore_progress_reporter() -> Callable[[RestoreProgress], None]:
    """Publish whole-percent workspace restore progress without flooding the log."""
    last_percent: list[int | None] = [None]

    def report(progress: RestoreProgress) -> None:
        done, total = progress.bytes_restored, progress.total_bytes
        if done is None or not total:
            return
        percent = min(100, done * 100 // total)
        if percent == last_percent[0]:
            return
        last_percent[0] = percent
        report_progress(
            "restore",
            f"Restoring Room workspace • {percent}%",
            current=done,
            total=total,
        )

    return report


def hydrate_room_store(
    instance: Path,
    dimension: DimensionConfig,
    project_id: str,
    destination: Path,
    selected_material: EncryptionMaterial | None,
    *,
    snapshot_id: str = "latest",
    jat_root: Path | None = None,
    authority_session: Any | None = None,
) -> dict:
    selected_material, authority_session = _resolve_material(
        dimension,
        selected_material,
        authority_session,
        allow_initialize=False,
    )
    domain_id = _scope(dimension, selected_material)
    try:
        with open_existing_room_store(
            Path(instance),
            dimension,
            selected_material,
            project_id=project_id,
            snapshot_id=snapshot_id,
            authority_session=authority_session,
        ) as context:
            descriptor = context.selected_descriptor
            if descriptor is None:
                raise RoomStoreBridgeError(
                    "selected recovery point is not a logical JAT",
                    code="snapshot-unavailable",
                )
            project_name = context.catalog.body["projects"][project_id]["display_name"]
            repository = _repository_locator(dimension)
            cache_dir = _cache_directory(dimension)
            _private_cache(cache_dir)

            def unused_save_marker(*_args, **_kwargs):
                raise RoomStoreBridgeError(
                    "Save marker callback is unavailable during restore",
                    code="restore-callback-invalid",
                )

            # Restore consumes the existing repository; the unused save callbacks
            # are intentionally closed over the selected catalog revision.
            operations = RoomStoreOperations(
                workspace=Path(destination).parent,
                repository=repository,
                cache_dir=cache_dir,
                password_dir=context.private_dir,
                store_factory=lambda **kwargs: context.store,
                dimension=dimension,
                backend=context.backend,
                read_latest=lambda: (descriptor, context.catalog.body["revision"]),
                publish_descriptor=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    _CatalogPublicationError(False)
                ),
                write_marker=unused_save_marker,
                descriptor_metadata={
                    "dimension_id": dimension.dimension_id,
                    "encryption_domain_id": selected_material.encryption_domain_id,
                    "room_id": project_id,
                    "components": descriptor.to_dict()["components"],
                    "source": descriptor.to_dict()["source"],
                    "producer": descriptor.to_dict()["producer"],
                },
                secure_private_file=secure_private_file,
                validate_private_directory=validate_private_directory,
            )
            root = (
                Path(jat_root)
                if jat_root is not None
                else Path.home() / ".local/share/josh-room/josh-all-the-things"
            )

            def prepare_restored_workspace(
                stage: Path, selected: LogicalJat, opened: ResticStore
            ) -> None:
                _prepare_restored_components(
                    stage, selected, opened, context.private_dir, root
                )

            def write_restore_marker(
                stage: Path, target: Path, selected: LogicalJat
            ) -> None:
                staged_scan = scan_workspace_for_status(stage)
                write_stat_workspace_marker(
                    stage,
                    dimension_id=dimension.dimension_id,
                    encryption_domain_id=domain_id,
                    project_id=project_id,
                    snapshot_id=selected.to_dict()["logical_jat_id"],
                    display_name=project_name,
                    workspace_signature=staged_scan.signature,
                    signature_algorithm=staged_scan.signature_algorithm,
                    capture_policy_sha256=staged_scan.capture_policy_sha256,
                    path_binding=target,
                )

            restored = operations.restore(
                descriptor,
                Path(destination),
                prepare_restored_workspace=prepare_restored_workspace,
                write_restore_marker=write_restore_marker,
                restic_store=context.store,
                repository_info=context.repository_info,
                on_restore_progress=_restore_progress_reporter(),
            )
            scan = scan_workspace_for_status(Path(destination))
            output = {
                "ok": True,
                "dimension_id": dimension.dimension_id,
                "encryption_domain_id": domain_id,
                "project_id": project_id,
                "snapshot_id": descriptor.to_dict()["logical_jat_id"],
                "workspace_snapshot_id": descriptor.to_dict()["workspace"][
                    "snapshot_id"
                ],
                "destination": str(restored.destination),
                "workspace_signature": scan.signature,
                "signature_algorithm": scan.signature_algorithm,
                "capture_policy_sha256": scan.capture_policy_sha256,
                "display_name": project_name,
            }
            from .local_save_receipt import write_verified_receipt

            write_verified_receipt(
                instance, Path(destination), dimension, descriptor.to_dict(), output,
                restored=True,
            )
            return output
    except RoomStoreBridgeError:
        raise
    except RoomStoreOperationsError as error:
        raise RoomStoreBridgeError(str(error), code="restore-failed") from None
    except ResticStoreError as error:
        raise RoomStoreBridgeError(
            f"logical JAT restore failed: {error}",
            code="restore-failed",
            result={"error_type": type(error).__name__, "restic_error_code": error.code.value},
        ) from None
    except Exception as error:  # noqa: BLE001 - suppress provider, identity, and filesystem diagnostics.
        frame = error.__traceback__
        while frame is not None and frame.tb_next is not None:
            frame = frame.tb_next
        raise RoomStoreBridgeError(
            "logical JAT restore failed",
            code="restore-failed",
            result={
                "error_type": type(error).__name__,
                **(
                    {"missing_attribute": error.name}
                    if isinstance(error, AttributeError) and isinstance(error.name, str)
                    else {}
                ),
                **(
                    {
                        "error_site": frame.tb_frame.f_code.co_name,
                        "error_line": frame.tb_lineno,
                    }
                    if frame
                    else {}
                ),
            },
        ) from None

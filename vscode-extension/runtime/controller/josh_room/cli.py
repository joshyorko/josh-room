import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from . import device as _device
from . import r2 as _r2
from . import scheduler as _scheduler
from .auth import (
    EncryptionStateError,
    _keyset_from_backend,
    _resolve_recovery_recipients,
    _valid_identity,
    cancel_oauth_session,
    encryption_status,
    ensure_minio_domain,
    ensure_runtime_session,  # noqa: F401 - retained as an observable interactive-auth boundary.
    load_runtime_session,
    logout_runtime_session,
    poll_oauth_session,
    r2_room_store_session_state,
    r2_session_state,
    resolve_encryption_material,
    runtime_capabilities,
    runtime_session_state,
    start_oauth_session,
    wait_oauth_session,
)
from .cancellation import CLICancelled, sigterm_cancellation
from .catalog import Catalog
from .config import (
    ConnectionConfig,
    DimensionRegistry,
    auth_status,
    connection_configs,
    default_s3_endpoint,
    persisted_config,
    private_config,
    save_private_config,
)
from .crypto import CryptoError, _managed_executable, decrypt, generate_identity
from .encryption_domain import validate_recipient
from .harvest import HarvestController
from .harvest_bridge import HostHarvestBridge, HostHarvestConfig, load_host_policy
from .jat import (
    _jat_contract,
    run_build,
    run_copy,
    run_doctor,
    run_export,
    run_extract,
    run_inspect,
    run_restore,
    run_serve,
)
from .keyring import backend_status as _keyring_backend_status
from .keyring import lookup_value as lookup_keyring_value
from .keyring import secure_lookup as lookup_secure_value
from .keyring import store as store_keyring
from .keyring import store_value as store_keyring_value
from .local_store import ImmutableLocalStore
from .minio import MinioBackend, MinioConfig
from .minio import check_bucket_access as check_minio_bucket
from .minio import create_bucket as create_minio_bucket
from .minio import list_buckets as list_minio_buckets
from .operations import (
    _legacy_migration_source_binding,
    _material_recipients,
    _migration_result,
    _new_journal,
    _read_journal,
    _read_legacy_migration_catalog,
    _read_remote_catalog,
    _safe_journal_update,
    _validate_journal_identity,
    _validate_journal_mapping_set,
    copy_snapshot_stream,
    create_snapshot,
    hydrate,
    link_workspace,
    migrate_encryption,
    plan_encryption_migration,
    reconcile_encryption_migration,
    remove_room,
    remove_snapshot,
    repair_workspace,
    serve_snapshot,
    snapshot_payload_kind,
)
from .pcc_hooks import (
    codex_hook_main,
    codex_hook_status,
    install_codex_hooks,
    process_codex_hook,
    remove_codex_hooks,
    repair_codex_hooks,
)
from .pcc_outbox import PccOutbox
from .pcc_replay import ReplayLimits, ReplayReader
from .policy import CaptureRequest, PolicyContext, decide
from .progress import report_progress
from .s3_backend import sdk_error_boundary
from .tls import initialize_system_trust
from .workspace_state import context_status, local_status


def _deferred_room_store_call(module, name):
    def invoke(*args, **kwargs):
        operation = getattr(importlib.import_module(module, __package__), name)
        globals()[name] = operation
        return operation(*args, **kwargs)

    return invoke


hydrate_room_store = _deferred_room_store_call('.room_store_bridge', 'hydrate_room_store')
open_existing_room_store = _deferred_room_store_call('.room_store_bridge', 'open_existing_room_store')
open_writable_room_store = _deferred_room_store_call('.room_store_bridge', 'open_writable_room_store')
preview_room_store = _deferred_room_store_call('.room_store_bridge', 'preview_room_store')
save_room_store = _deferred_room_store_call('.room_store_bridge', 'save_room_store')
complete_logical_catalog_removal = _deferred_room_store_call('.room_store_lifecycle', 'complete_logical_catalog_removal')
copy_logical_jat_as_new = _deferred_room_store_call('.room_store_lifecycle', 'copy_logical_jat_as_new')
copy_logical_jat_to_dimension = _deferred_room_store_call('.room_store_lifecycle', 'copy_logical_jat_to_dimension')
export_logical_jat = _deferred_room_store_call('.room_store_lifecycle', 'export_logical_jat')
extract_logical_jat = _deferred_room_store_call('.room_store_lifecycle', 'extract_logical_jat')
inspect_logical_jat = _deferred_room_store_call('.room_store_lifecycle', 'inspect_logical_jat')
optimize_room_store = _deferred_room_store_call('.room_store_lifecycle', 'optimize_room_store')
reconcile_room_store = _deferred_room_store_call('.room_store_lifecycle', 'reconcile_room_store')
remove_logical_catalog_records = _deferred_room_store_call('.room_store_lifecycle', 'remove_logical_catalog_records')
serve_logical_jat = _deferred_room_store_call('.room_store_lifecycle', 'serve_logical_jat')
verify_room_store = _deferred_room_store_call('.room_store_lifecycle', 'verify_room_store')

R2Backend = _r2.R2Backend
R2Config = _r2.R2Config
_HUMAN_DIAGNOSTIC_LIMIT = 4096


def _store_credentials(profile, credentials):
    if os.environ.get("JOSH_ROOM_EXTENSION_MODE") != "1":
        store_keyring(profile, credentials)


def _store_identity(profile, value):
    if os.environ.get("JOSH_ROOM_EXTENSION_MODE") != "1":
        store_keyring_value(profile, "age-identity", value, label="Josh Room age identity")


def _json_option(parser):
    parser.add_argument("--json", action="store_true")


def _assert_delete_inventory(catalog, project, args):
    expected_revision = getattr(args, "expected_revision", None)
    expected_snapshots = getattr(args, "expected_snapshots", None)
    if expected_revision is not None and catalog.body.get("revision") != expected_revision:
        raise ValueError("catalog changed after deletion confirmation; reload and confirm again")
    if project is None:
        raise ValueError("room is not present in the encrypted catalog")
    if expected_snapshots is not None:
        expected = [value for value in expected_snapshots.split(",") if value]
        current = list(project.get("snapshots", {}))
        if current != expected:
            raise ValueError("recovery point inventory changed after deletion confirmation; reload and confirm again")


def _add_serve_options(parser):
    parser.add_argument("--fileserver-port", type=int, default=0, help="0 selects an automatic fileserver port")
    parser.add_argument("--registry-port", type=int, default=0, help="0 selects an automatic registry port")
    parser.add_argument("--startup-file", type=Path, help="private JAT endpoint startup receipt")


def _serve_options(args):
    return {name: getattr(args, name, default) for name, default in (
        ("fileserver_port", 0), ("registry_port", 0), ("startup_file", None))}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="josh-room")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("agents", help="inspect and manage opt-in isolated native agent profiles")
    workspace = commands.add_parser("workspace", help="inspect or repair workspace metadata")
    workspace_commands = workspace.add_subparsers(dest="workspace_command", required=True)
    for action in ("init", "exclude"):
        operation = workspace_commands.add_parser(action)
        operation.add_argument("--workspace", type=Path, required=True)
        if action == "init":
            operation.add_argument("--editor", choices=("vscode", "none"), default="vscode")
            operation.add_argument("--policy-only", action="store_true", help=argparse.SUPPRESS)
            files = operation.add_mutually_exclusive_group()
            files.add_argument("--editor-file", dest="editor_files", action="append",
                               choices=("tasks.json", "launch.json", "extensions.json", "settings.json"))
            files.add_argument("--no-editor-files", action="store_true")
        if action == "exclude":
            operation.add_argument("--rule", action="append", default=[])
            operation.add_argument("--expected-token", required=True)
            operation.add_argument("--source-only", action="store_true")
        _json_option(operation)
    worktree = workspace_commands.add_parser("worktree-repair", help="propose or apply stale Git worktree record cleanup")
    worktree.add_argument("--workspace", type=Path, required=True)
    worktree.add_argument("--approve", action="store_true", help="apply the exact dry-run proposal")
    worktree.add_argument("--proposal-digest")
    _json_option(worktree)

    doctor = commands.add_parser("doctor")
    doctor.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    doctor.add_argument("--dimension")
    doctor.add_argument("--ide", choices=("vscode-insiders", "vscode", "terminal"), default="vscode-insiders")
    _json_option(doctor)
    connections = commands.add_parser("connections", help="legacy compatibility alias for provider connection")
    connection_commands = connections.add_subparsers(dest="connection_command", required=True)
    connection_list = connection_commands.add_parser("list")
    _json_option(connection_list)
    connection_setup = connection_commands.add_parser("setup")
    connection_setup.add_argument("provider", nargs="?", choices=("minio", "s3", "r2"))
    connection_setup.add_argument("--provider", dest="provider_option", choices=("minio", "s3", "r2"))
    connection_setup.add_argument("--connection", "--id", dest="connection_id")
    connection_setup.add_argument("--display-name")
    connection_setup.add_argument("--credential-profile", "--profile", dest="credential_profile")
    connection_setup.add_argument("--endpoint")
    connection_setup.add_argument("--region")
    connection_setup.add_argument("--path-style", action="store_true")
    connection_setup.add_argument("--virtual-host-style", action="store_true")
    _json_option(connection_setup)
    buckets = commands.add_parser("buckets", help="legacy compatibility alias for provider bucket")
    bucket_commands = buckets.add_subparsers(dest="bucket_command", required=True)
    bucket_list = bucket_commands.add_parser("list")
    bucket_list.add_argument("--connection", required=True)
    _json_option(bucket_list)
    bucket_create = bucket_commands.add_parser("create")
    bucket_create.add_argument("--connection", required=True)
    bucket_create.add_argument("--bucket", required=True)
    _json_option(bucket_create)
    bucket_check = bucket_commands.add_parser("check")
    bucket_check.add_argument("--connection", required=True)
    bucket_check.add_argument("--bucket", required=True)
    _json_option(bucket_check)
    provider = commands.add_parser("provider", help="canonical provider-connection and bucket boundary")
    provider_commands = provider.add_subparsers(dest="provider_command", required=True)
    provider_connection = provider_commands.add_parser("connection")
    provider_connection_commands = provider_connection.add_subparsers(dest="provider_connection_command", required=True)
    provider_connection_create = provider_connection_commands.add_parser("create")
    provider_connection_create.add_argument("--provider", required=True, choices=("minio", "s3", "r2"))
    provider_connection_create.add_argument("--endpoint")
    provider_connection_create.add_argument("--region")
    provider_connection_create.add_argument("--path-style", action="store_true")
    provider_connection_create.add_argument("--virtual-host-style", action="store_true")
    provider_connection_create.add_argument("--connection", "--id", dest="connection_id")
    provider_connection_create.add_argument("--credential-profile", "--profile", dest="credential_profile")
    _json_option(provider_connection_create)
    provider_connection_list = provider_connection_commands.add_parser("list")
    _json_option(provider_connection_list)
    for action in ("update", "reconnect", "disconnect"):
        provider_connection_edit = provider_connection_commands.add_parser(action, help="stdin carries credentials; legacy alias is also supported")
        provider_connection_edit.add_argument("--connection", required=True)
        provider_connection_edit.add_argument("--endpoint")
        provider_connection_edit.add_argument("--region")
        provider_connection_edit.add_argument("--path-style", action="store_true")
        provider_connection_edit.add_argument("--virtual-host-style", action="store_true")
        provider_connection_edit.add_argument("--credential-profile", "--profile", dest="credential_profile")
        _json_option(provider_connection_edit)
    provider_bucket = provider_commands.add_parser("bucket")
    provider_bucket_commands = provider_bucket.add_subparsers(dest="provider_bucket_command", required=True)
    provider_bucket_list = provider_bucket_commands.add_parser("list")
    provider_bucket_list.add_argument("--connection")
    provider_bucket_list.add_argument("--provider", choices=("r2", "minio", "s3"))
    provider_bucket_list.add_argument("--dimension")
    _json_option(provider_bucket_list)
    provider_bucket_create = provider_bucket_commands.add_parser("create")
    provider_bucket_create.add_argument("--connection")
    provider_bucket_create.add_argument("--provider", choices=("r2", "minio", "s3"))
    provider_bucket_create.add_argument("--dimension")
    provider_bucket_create.add_argument("--bucket", required=True)
    _json_option(provider_bucket_create)
    provider_bucket_check = provider_bucket_commands.add_parser("check")
    provider_bucket_check.add_argument("--connection")
    provider_bucket_check.add_argument("--provider", choices=("r2", "minio", "s3"))
    provider_bucket_check.add_argument("--dimension")
    provider_bucket_check.add_argument("--bucket", required=True)
    _json_option(provider_bucket_check)
    dimensions = commands.add_parser("dimensions")
    dimension_commands = dimensions.add_subparsers(dest="dimension_command", required=True)
    dimension_list = dimension_commands.add_parser("list")
    dimension_list.add_argument("--dimension")
    dimension_list.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    dimension_list.add_argument("--with-hierarchy", action="store_true", help="read Rooms and JATs from each selected Dimension catalog")
    _json_option(dimension_list)
    for action in ("add", "update"):
        dimension_edit = dimension_commands.add_parser(action)
        dimension_edit.add_argument("dimension")
        dimension_edit.add_argument("--display-name")
        dimension_edit.add_argument("--provider", choices=("r2", "minio", "s3"))
        dimension_edit.add_argument("--connection", "--connection-id", dest="connection_id")
        dimension_edit.add_argument("--endpoint")
        dimension_edit.add_argument("--bucket")
        dimension_edit.add_argument("--credential-profile")
        dimension_edit.add_argument("--region")
        dimension_edit.add_argument("--catalog-key")
        _json_option(dimension_edit)
    auth = commands.add_parser("auth")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    auth_start = auth_commands.add_parser("start")
    auth_start.add_argument("--dimension")
    auth_start.add_argument("--purpose", choices=("encryption", "r2"), default="r2")
    _json_option(auth_start)
    auth_poll = auth_commands.add_parser("poll")
    auth_poll.add_argument("session_id")
    auth_poll.add_argument("--dimension")
    auth_poll.add_argument("--purpose", choices=("encryption", "r2"))
    auth_poll.add_argument("--legacy-source-handoff", type=Path)
    auth_poll.add_argument("--legacy-r2-source", action="store_true", help="explicit legacy R2 source custody; requires --legacy-source-handoff and --purpose r2")
    _json_option(auth_poll)
    auth_wait = auth_commands.add_parser("wait", help="wait for one OAuth session in this process")
    auth_wait.add_argument("session_id")
    auth_wait.add_argument("--dimension")
    auth_wait.add_argument("--purpose", choices=("encryption", "r2"))
    auth_wait.add_argument("--timeout", type=int, default=600)
    auth_wait.add_argument("--poll-interval", type=int, default=2)
    auth_wait.add_argument("--legacy-source-handoff", type=Path)
    auth_wait.add_argument("--legacy-r2-source", action="store_true", help="explicit legacy R2 source custody; requires --legacy-source-handoff and --purpose r2")
    _json_option(auth_wait)
    auth_cancel = auth_commands.add_parser("cancel", help="invalidate one pending OAuth session")
    auth_cancel.add_argument("session_id")
    auth_cancel.add_argument("--preserve-runtime-session", action="store_true")
    _json_option(auth_cancel)
    auth_status = auth_commands.add_parser("status")
    auth_status.add_argument("--dimension")
    _json_option(auth_status)
    auth_logout = auth_commands.add_parser("logout", help="clear the local Cloudflare session")
    auth_logout.add_argument("--dimension")
    auth_logout.add_argument("--purpose", choices=("all", "r2"), default="all")
    _json_option(auth_logout)
    encryption = commands.add_parser("encryption")
    encryption_commands = encryption.add_subparsers(dest="encryption_command", required=True)
    recovery = encryption_commands.add_parser("recovery")
    recovery_commands = recovery.add_subparsers(dest="recovery_command", required=True)
    recovery_generate = recovery_commands.add_parser("generate")
    recovery_generate.add_argument("--output", type=Path, required=True)
    _json_option(recovery_generate)
    for action in ("status", "migrate", "resume"):
        encryption_action = encryption_commands.add_parser(action)
        encryption_action.add_argument("--dimension", required=True)
        if action in {"migrate", "resume"}:
            encryption_action.add_argument("--source-identity", type=Path)
            encryption_action.add_argument("--expected-catalog-etag", help="require the source catalog version shown in the confirmed preview")
            encryption_action.add_argument("--expected-source-binding", help="confirm the legacy Dimension adoption and selected physical catalog shown in the preview")
            encryption_action.add_argument("--recovery-recipient", action="append", dest="recovery_recipients")
            encryption_action.add_argument("--recovery-handoff", type=Path)
        _json_option(encryption_action)
    encryption_initialize = encryption_commands.add_parser("initialize")
    encryption_initialize.add_argument("--dimension", required=True)
    encryption_initialize.add_argument("--recovery-recipient", action="append", dest="recovery_recipients")
    encryption_initialize.add_argument("--recovery-handoff", type=Path)
    encryption_initialize.add_argument("--material-handoff", type=Path)
    _json_option(encryption_initialize)
    harvest = commands.add_parser("harvest")
    harvest_commands = harvest.add_subparsers(dest="harvest_command", required=True)
    harvest_hooks = harvest_commands.add_parser("hooks")
    harvest_hook_commands = harvest_hooks.add_subparsers(dest="harvest_hooks_command", required=True)
    for action in ("install", "status", "repair", "remove"):
        hook_action = harvest_hook_commands.add_parser(action)
        hook_action.add_argument("--tool", required=True, choices=("codex",))
        _json_option(hook_action)
    for action in ("plan", "run", "drain", "status", "inspect", "retry", "quarantine", "discard", "reconcile"):
        command = harvest_commands.add_parser(action)
        command.add_argument("--outbox-root", type=Path)
        if action in {"run", "drain", "reconcile"}:
            command.add_argument("--limit", type=int, default=1 if action != "reconcile" else 1000)
            command.add_argument("--drain", action="store_true", help="deliver prepared records after offline preparation")
            command.add_argument("--max-seconds", type=float)
        if action == "run":
            command.add_argument("--offline", action="store_true")
            command.add_argument("--tool", choices=("codex",), default="codex", help="host source tool")
            command.add_argument("--profile", required=False, help="host-owned capture/device profile")
            command.add_argument("--policy-config", type=Path, help="explicit private policy file")
            command.add_argument("--config-home", type=Path, help="private XDG config home containing josh-room/policy.json")
            command.add_argument("--codex-active-root", type=Path, required=False, help="explicit Codex active transcript root")
            command.add_argument("--codex-archived-root", type=Path, required=False, help="explicit Codex archived transcript root")
            command.add_argument("--scheduler-context-id", help="opaque installed scheduler context identifier")
            command.add_argument("--workspace-id")
            command.add_argument("--workspace-path")
            command.add_argument("--repository", help="host-observed repository remote (credential-free form)")
            command.add_argument("--path-kind", choices=("directory", "worktree", "remote", "wsl", "symlink", "unknown"), default="unknown")
            command.add_argument("--age-executable", type=Path)
        if action == "drain":
            command.add_argument("--profile", help="optional host-owned capture/device profile")
            command.add_argument("--policy-config", type=Path)
            command.add_argument("--config-home", type=Path)
            command.add_argument("--codex-active-root", type=Path)
            command.add_argument("--codex-archived-root", type=Path)
            command.add_argument("--workspace-id")
            command.add_argument("--workspace-path")
            command.add_argument("--repository")
            command.add_argument("--path-kind", default="unknown")
            command.add_argument("--age-executable", type=Path)
            command.add_argument("--dimension")
            command.add_argument("--index-file", type=Path, help="encrypted #11 R2 index object")
        if action in {"plan", "status"}:
            command.add_argument("--profile")
            command.add_argument("--policy-config", type=Path)
            command.add_argument("--config-home", type=Path)
            command.add_argument("--codex-active-root", type=Path)
            command.add_argument("--codex-archived-root", type=Path)
            command.add_argument("--workspace-id")
            command.add_argument("--workspace-path")
            command.add_argument("--repository")
            command.add_argument("--path-kind", default="unknown")
        if action in {"plan", "inspect"}:
            command.add_argument("event_id", nargs="?")
        elif action in {"retry", "quarantine", "discard"}:
            command.add_argument("event_id", nargs="?" if action in {"retry", "quarantine"} else None)
        if action == "retry":
            command.add_argument("--all-retryable", action="store_true")
        if action == "quarantine":
            command.add_argument("--inspect", action="store_true")
            command.add_argument("--list", action="store_true")
        if action in {"retry", "quarantine"}:
            command.add_argument("--reason", default=None)
        _json_option(command)
    schedule = harvest_commands.add_parser("schedule")
    schedule_commands = schedule.add_subparsers(dest="schedule_command", required=True)
    for action in ("install", "status", "remove"):
        schedule_action = schedule_commands.add_parser(action)
        schedule_action.add_argument("--interval", type=int, default=900)
        schedule_action.add_argument("--platform", dest="platform_name")
        schedule_action.add_argument("--home", type=Path)
        schedule_action.add_argument("--executable")
        schedule_action.add_argument("--profile")
        schedule_action.add_argument("--codex-active-root", type=Path)
        schedule_action.add_argument("--codex-archived-root", type=Path)
        schedule_action.add_argument("--policy-config", type=Path)
        schedule_action.add_argument("--config-home", type=Path)
        schedule_action.add_argument("--workspace-id")
        schedule_action.add_argument("--workspace-path")
        schedule_action.add_argument("--repository")
        schedule_action.add_argument("--path-kind", choices=("directory", "worktree", "remote", "wsl", "symlink", "unknown"), default="unknown")
        schedule_action.add_argument("--age-executable", type=Path)
        _json_option(schedule_action)
    replay = commands.add_parser("replay", help="bounded PCC raw-evidence reader/export")
    replay_commands = replay.add_subparsers(dest="replay_command", required=True)
    for action in ("inspect", "export"):
        replay_action = replay_commands.add_parser(action)
        replay_action.add_argument("--profile", required=True)
        replay_action.add_argument("--destination", required=True)
        replay_action.add_argument("--workspace-id")
        replay_action.add_argument("--policy-config", type=Path)
        replay_action.add_argument("--config-home", type=Path)
        replay_action.add_argument("--dimension")
        replay_action.add_argument("--cursor")
        replay_action.add_argument("--limit", type=int, default=8)
        replay_action.add_argument("--page-size", type=int, default=8)
        replay_action.add_argument("--max-indexes", type=int, default=1000)
        replay_action.add_argument("--identity", type=Path, action="append")
        replay_action.add_argument("--age-executable", type=Path)
        if action == "export":
            replay_action.add_argument("--max-scan-bytes", type=int, default=ReplayLimits().max_scan_bytes)
            replay_action.add_argument("--jsonl", action="store_true", help="emit one contract object per line")
        _json_option(replay_action)
    hook = commands.add_parser("hook")
    hook_commands = hook.add_subparsers(dest="hook_command", required=True)
    hook_codex = hook_commands.add_parser("codex")
    _json_option(hook_codex)
    status = commands.add_parser("status")
    status.add_argument("--workspace", type=Path, default=Path.cwd())
    status.add_argument("--include-context", action="store_true")
    status.add_argument("--catalog-children", action="store_true", help="include local status for bound Catalog child Rooms")
    _json_option(status)
    check = commands.add_parser("workspace-check", help="validate workspace metadata without changing it")
    check.add_argument("--workspace", type=Path, default=Path.cwd())
    _json_option(check)
    composition = commands.add_parser("composition", help="explicit catalog capture, pinned entry and offline discovery")
    composition_commands = composition.add_subparsers(dest="composition_command", required=True)
    for action in ('retirement-preview', 'retire', 'retirement-batch-preview', 'retire-batch'):
        operation = composition_commands.add_parser(action)
        operation.add_argument('--dimension', required=True)
        operation.add_argument('--namespace', required=True)
        if 'batch' not in action:
            operation.add_argument('--kind', choices=('recovery-point', 'room', 'catalog'), required=True)
            operation.add_argument('--room')
            operation.add_argument('--snapshot')
        if action in ('retire', 'retire-batch'):
            operation.add_argument('--approve', required=True)
        _json_option(operation)
    composition_plan = composition_commands.add_parser("plan")
    composition_plan.add_argument("--workspace", type=Path, required=True)
    composition_plan.add_argument("--child", action="append", default=[])
    _json_option(composition_plan)
    inventory = composition_commands.add_parser("inventory", help="local paged JSON-lines discovery session")
    inventory.add_argument("--workspace", type=Path, required=True)
    _json_option(inventory)
    composition_reconcile = composition_commands.add_parser("reconcile", help="inspect offline evidence; never repair")
    composition_reconcile.add_argument("--evidence-file", type=Path, required=True)
    _json_option(composition_reconcile)
    for action in ('capture-plan', 'save', 'restore-parent', 'enter-child', 'enter-children', 'parent-children'):
        operation = composition_commands.add_parser(action)
        operation.add_argument('--dimension', required=True)
        operation.add_argument('--namespace', required=True)
        operation.add_argument('--parent-room', required=True)
        if action in ('capture-plan', 'save'):
            operation.add_argument('--expected-domain', help='optional canonical UUID4 assertion for the enrolled destination domain')
            operation.add_argument('--workspace', type=Path, required=True)
            operation.add_argument('--child-components', action='append', nargs=2, default=[],
                                   metavar=('CHILD', 'OPTIONS_JSON'), help='component selection and explicit inputs for one child')
            operation.add_argument('--child-source-only', action='append', default=[], metavar='CHILD',
                                   help='exclude Git history for this selected child; otherwise use its capture policy')
            operation.add_argument('--assign', action='append', default=[], help='relative-path=child|parent|local-only; subtree choice outside root-files-only mode')
            operation.add_argument('--root-files-only', action='store_true',
                                   help='save policy-eligible root files with the Catalog parent; assignments select child directories only')
            operation.add_argument('--preserve-content', action='store_true',
                                   help='preserve all policy-eligible content unless explicitly split or left local')
            operation.add_argument('--parent-name', help='display name for the Catalog parent shown in Rooms')
        if action == 'save':
            operation.add_argument('--approve', required=True, help='exact capture-plan approval_sha256')
            operation.add_argument('--ack-local-only', action='store_true')
        if action in ('restore-parent', 'enter-child', 'enter-children', 'parent-children'):
            operation.add_argument('--parent-snapshot', required=True)
        if action == 'restore-parent':
            operation.add_argument('--destination', type=Path, required=True)
        if action in ('enter-child', 'enter-children', 'parent-children'):
            operation.add_argument('--workspace', type=Path, required=True)
        if action == 'enter-child':
            operation.add_argument('--child-path', required=True)
        if action == 'enter-children':
            operation.add_argument('--child-path', dest='child_paths', action='append', required=True)
        if action == 'parent-children':
            operation.add_argument('--child-path', help='list alternative exact recovery points for this child')
            operation.add_argument('--offset', type=int, default=0)
            operation.add_argument('--revision', type=int, help='namespace revision from the child list')
        _json_option(operation)
    for action in ('plan-child-save', 'save-child', 'plan-parent-refresh', 'refresh-parent-pins',
                   'plan-catalog-save', 'save-catalog-root', 'plan-whole-catalog-save', 'save-whole-catalog'):
        operation = composition_commands.add_parser(action)
        operation.add_argument('--dimension', required=True)
        operation.add_argument('--namespace', required=True)
        operation.add_argument('--operation-id', required=True, help='stable ID retained for crash retry')
        if action in ('plan-child-save', 'save-child'):
            operation.add_argument('--workspace', type=Path, required=True)
            operation.add_argument('--room', required=True)
            operation.add_argument('--component-options', metavar='OPTIONS_JSON', help='explicit component selection and inputs for this child')
            operation.add_argument('--child-snapshot', required=True, help='specific saved baseline, never latest')
        else:
            operation.add_argument('--parent-room', required=True)
            operation.add_argument('--parent-snapshot', required=True)
            operation.add_argument('--workspace', type=Path, required=action in (
                'plan-catalog-save', 'save-catalog-root', 'plan-whole-catalog-save', 'save-whole-catalog'),
                                   help='verify the entered parent marker and manifest')
            if action in ('plan-parent-refresh', 'refresh-parent-pins'):
                operation.add_argument('--set-child', action='append', required=True, help='relative-path=exact-logical-snapshot')
        if action in ('save-child', 'refresh-parent-pins', 'save-catalog-root', 'save-whole-catalog'):
            operation.add_argument('--approve', required=True)
        _json_option(operation)
    save_intent = composition_commands.add_parser("save-intent", help="inspect a pending whole-Catalog Save")
    save_intent.add_argument("--dimension", required=True)
    save_intent.add_argument("--namespace", required=True)
    _json_option(save_intent)
    for action in ("abort-save-preview", "abort-save"):
        operation = composition_commands.add_parser(action, help="preview or abort an interrupted Catalog Save")
        operation.add_argument("--dimension", required=True)
        operation.add_argument("--namespace", required=True)
        if action == "abort-save":
            operation.add_argument("--approve", required=True)
        _json_option(operation)
    context = commands.add_parser("context", help="read offline workspace linkage context")
    context.add_argument("--workspace", type=Path, required=True)
    _json_option(context)
    for action in ("link", "repair"):
        state_command = commands.add_parser(action)
        state_command.add_argument("--workspace", type=Path, default=Path.cwd())
        state_command.add_argument("--dimension")
        state_command.add_argument("--project")
        state_command.add_argument("--snapshot")
        state_command.add_argument("--workspace-fingerprint")
        state_command.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
        _json_option(state_command)
    projects = commands.add_parser("projects")
    project_commands = projects.add_subparsers(dest="project_command", required=True)
    project_list = project_commands.add_parser("list")
    project_list.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    project_list.add_argument("--dimension")
    _json_option(project_list)
    rooms = commands.add_parser("rooms")
    room_commands = rooms.add_subparsers(dest="room_command", required=True)
    room_remove = room_commands.add_parser("remove")
    room_remove.add_argument("project")
    room_remove.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    room_remove.add_argument("--dimension")
    room_remove.add_argument("--expected-revision", type=int)
    room_remove.add_argument("--expected-snapshots", help="comma-separated snapshot IDs from the confirmed inventory")
    _json_option(room_remove)
    snapshots = commands.add_parser("snapshots")
    snapshot_commands = snapshots.add_subparsers(dest="snapshots_command", required=True)
    snapshot_list = snapshot_commands.add_parser("list")
    snapshot_list.add_argument("project")
    snapshot_list.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    snapshot_list.add_argument("--dimension")
    _json_option(snapshot_list)
    snapshot_remove = snapshot_commands.add_parser("remove")
    snapshot_remove.add_argument("project")
    snapshot_remove.add_argument("snapshot")
    snapshot_remove.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    snapshot_remove.add_argument("--dimension")
    snapshot_remove.add_argument("--expected-revision", type=int)
    snapshot_remove.add_argument("--expected-snapshots", help="comma-separated snapshot IDs from the confirmed inventory")
    _json_option(snapshot_remove)
    snapshot = commands.add_parser("snapshot")
    homebrew = commands.add_parser("homebrew")
    homebrew_commands = homebrew.add_subparsers(dest="homebrew_command", required=True)
    for action in ("plan-restore", "restore"):
        command = homebrew_commands.add_parser(action)
        command.add_argument("--archive", type=Path, required=True)
        command.add_argument("--prefix", type=Path, required=True)
        if action == "restore":
            command.add_argument("--confirm-manifest-sha256", required=True)
        _json_option(command)
    snapshot_commands = snapshot.add_subparsers(dest="snapshot_command", required=True)
    snapshot_create = snapshot_commands.add_parser("create")
    snapshot_create.add_argument("project")
    snapshot_create.add_argument("--source", type=Path)
    snapshot_create.add_argument("--image", dest="images", action="append", default=[])
    snapshot_create.add_argument("--all-images", action="store_true")
    snapshot_create.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    snapshot_create.add_argument("--dimension")
    snapshot_create.add_argument("--editor-dirty", action="store_true", help=argparse.SUPPRESS)
    snapshot_create.add_argument(
        "--confirm-deletion",
        help="confirm the exact mass-deletion plan returned by snapshot preview",
    )
    snapshot_create.add_argument("--component-plan-token", help="validate reviewed component inputs and target")
    _json_option(snapshot_create)
    snapshot_preview = snapshot_commands.add_parser("preview")
    snapshot_preview.add_argument("project")
    snapshot_preview.add_argument("--source", type=Path)
    snapshot_preview.add_argument("--image", dest="images", action="append", default=[])
    snapshot_preview.add_argument("--all-images", action="store_true")
    snapshot_preview.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    snapshot_preview.add_argument("--dimension")
    _json_option(snapshot_preview)
    for command in (snapshot_create, snapshot_preview):
        command.add_argument("--hauler-manifest", dest="hauler_manifests", type=Path, action="append", default=[])
        command.add_argument("--hauler-file", dest="hauler_files", nargs=2, action="append", default=[], metavar=("PATH", "NAME"))
        command.add_argument("--brew-installed-prefix", type=Path, help="explicit qualified installed Homebrew closure; not a Brewfile recipe")
        command.add_argument("--brew-formula", help="qualified installed Hello or jq with its declared library/runtime closure")
        command.add_argument("--brew-directory", type=Path, help="Brewfile-only recipe export directory; never installed binaries")
        command.add_argument("--component-selection", help="versioned explicit Save component selection JSON")
        command.add_argument("--agent-selection", help="explicit history-only agent Save selection JSON")
        command.add_argument("--agent-plan", help="bounded public reviewed agent plan from preview")
        command.add_argument("--brew-archive", type=Path, help="reuse a saved Homebrew recovery archive in the native Room Store")
    agent_capabilities = snapshot_commands.add_parser("agent-save-status")
    agent_capabilities.add_argument("project")
    agent_capabilities.add_argument("--source", type=Path, required=True)
    agent_capabilities.add_argument("--dimension", required=True)
    # Dimension routing removes the legacy backend hint, as for native Save.
    agent_capabilities.add_argument("--backend", choices=("minio", "s3", "r2"), default="r2")
    _json_option(agent_capabilities)
    installed_capabilities = snapshot_commands.add_parser("homebrew-capabilities")
    _json_option(installed_capabilities)
    brew_export = snapshot_commands.add_parser("export-homebrew")
    brew_export.add_argument("project")
    brew_export.add_argument("--snapshot", required=True)
    brew_export.add_argument("--dimension", required=True)
    brew_export.add_argument("--backend", choices=("r2","minio","s3"), default="minio")
    brew_export.add_argument("--output", type=Path, required=True)
    _json_option(brew_export)
    for action in ("inspect", "export", "serve", "extract"):
        snapshot_action = snapshot_commands.add_parser(action)
        snapshot_action.add_argument("project")
        snapshot_action.add_argument("--snapshot", default="latest")
        snapshot_action.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
        snapshot_action.add_argument("--dimension")
        snapshot_action.add_argument("--namespace", help="authenticated Catalog namespace for this exact recovery point")
        if action == "export":
            snapshot_action.add_argument("--output", type=Path, required=True)
        elif action == "serve":
            snapshot_action.add_argument("--mode", choices=("auto", "files", "registry", "both"), default="auto")
            _add_serve_options(snapshot_action)
        elif action == "extract":
            snapshot_action.add_argument("reference")
            snapshot_action.add_argument("--destination", type=Path, required=True)
        _json_option(snapshot_action)
    snapshot_copy = snapshot_commands.add_parser("copy")
    snapshot_copy.add_argument("project", nargs="?")
    snapshot_copy.add_argument("--source-folder", type=Path)
    snapshot_copy.add_argument("--source-dimension", "--from-dimension", dest="source_dimension")
    snapshot_copy.add_argument("--destination-dimension", "--to-dimension", dest="destination_dimension", required=True)
    snapshot_copy.add_argument("--destination-room", "--destination-project", dest="destination_project", required=True)
    snapshot_copy.add_argument("--snapshot", default="latest")
    _json_option(snapshot_copy)
    hydration = commands.add_parser("hydrate")
    hydration.add_argument("project")
    hydration.add_argument("--snapshot", default="latest")
    hydration.add_argument("--destination", type=Path, required=True)
    hydration.add_argument("--ide", choices=("vscode-insiders", "vscode", "terminal"), default="terminal")
    hydration.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    hydration.add_argument("--dimension")
    _json_option(hydration)
    enter = commands.add_parser("enter")
    enter.add_argument("project", nargs="?")
    enter.add_argument("--snapshot", default="latest")
    enter.add_argument("--ide", choices=("vscode-insiders", "vscode", "terminal", "nvim"), default="vscode-insiders")
    enter.add_argument("--path", help="Edit one saved Room Store text file on demand with --ide nvim")
    enter.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    enter.add_argument("--dimension")
    _json_option(enter)
    room_edit = commands.add_parser("room-edit")
    room_edit.add_argument("edit_action", choices=("choices", "list", "open", "commit", "session", "foreground"))
    room_edit.add_argument("project", nargs="?")
    room_edit.add_argument("--dimension")
    room_edit.add_argument("--snapshot", default="latest")
    room_edit.add_argument("--namespace")
    _json_option(room_edit)
    serve = commands.add_parser("serve")
    serve.add_argument("project")
    serve.add_argument("--snapshot", default="latest")
    serve.add_argument("--backend", choices=("local", "r2", "minio", "s3"), default="r2")
    serve.add_argument("--dimension")
    _add_serve_options(serve)
    _json_option(serve)
    recovery = commands.add_parser("recovery")
    recovery_commands = recovery.add_subparsers(dest="recovery_command", required=True)
    for action in ("tree", "inspect", "observe", "diff", "extract"):
        command = recovery_commands.add_parser(action)
        command.add_argument("--namespace", help="explicit composition namespace for a committed child Room pin")
        command.add_argument("--expected-domain", help="verify the current child marker encryption domain")
        command.add_argument("project")
        command.add_argument("--dimension", required=True)
        command.add_argument("--snapshot", required=True)
        command.add_argument("--path", default=".")
        if action == "tree":
            command.add_argument("--offset", type=int, default=0)
            command.add_argument("--limit", type=int, default=100)
        if action in {"inspect", "observe", "diff"}:
            command.add_argument("--include-text", action="store_true")
        if action == "observe":
            command.add_argument("--expected-ciphertext")
            command.add_argument("--expected-tree")
            command.add_argument("--expected-workspace-snapshot")
        if action == "diff":
            comparison = command.add_mutually_exclusive_group(required=True)
            comparison.add_argument("--compare-snapshot")
            comparison.add_argument("--workspace", type=Path)
        if action == "extract":
            command.add_argument("--destination", type=Path, required=True)
            command.add_argument("--dry-run", action="store_true")
        _json_option(command)
    room_store = commands.add_parser("room-store")
    room_store_commands = room_store.add_subparsers(dest="room_store_command", required=True)
    for action in ("verify", "optimize", "reconcile", "prepare-edit"):
        room_store_action = room_store_commands.add_parser(action)
        room_store_action.add_argument("--dimension", required=True)
        if action == "verify":
            room_store_action.add_argument("--read-data", action="store_true")
            room_store_action.add_argument("--read-data-subset")
        elif action == "optimize":
            room_store_action.add_argument("--confirm", action="store_true")
        elif action == "prepare-edit":
            room_store_action.add_argument("project")
            room_store_action.add_argument("--snapshot", required=True)
            room_store_action.add_argument("--path", action="append", required=True)
        _json_option(room_store_action)
    jat = commands.add_parser("jat")
    jat_commands = jat.add_subparsers(dest="jat_command", required=True)
    jat_build = jat_commands.add_parser("build")
    jat_build.add_argument("--source", type=Path, required=True)
    jat_build.add_argument("--output", type=Path, required=True)
    jat_build.add_argument("--image", dest="images", action="append", default=[])
    jat_build.add_argument("--all-images", action="store_true")
    jat_build.add_argument("--images-file", dest="images_files", action="append", default=[])
    jat_build.add_argument("--hauler-manifest", dest="hauler_manifests", action="append", default=[])
    jat_build.add_argument("--chunk-size", dest="chunk_size")
    jat_build.add_argument("--exclude-extras", action="store_true")
    jat_build.add_argument("--retries", type=int)
    _json_option(jat_build)
    jat_restore = jat_commands.add_parser("restore")
    jat_restore.add_argument("--haul", type=Path, required=True)
    jat_restore.add_argument("--destination", type=Path, required=True)
    _json_option(jat_restore)
    jat_inspect = jat_commands.add_parser("inspect")
    jat_inspect.add_argument("--haul", type=Path, required=True)
    _json_option(jat_inspect)
    jat_extract = jat_commands.add_parser("extract")
    jat_extract.add_argument("--haul", type=Path, required=True)
    jat_extract.add_argument("--reference", required=True)
    jat_extract.add_argument("--destination", type=Path, required=True)
    _json_option(jat_extract)
    jat_serve = jat_commands.add_parser("serve")
    jat_serve.add_argument("--haul", type=Path, required=True)
    jat_serve.add_argument("--mode", choices=("auto", "files", "registry", "both"), default="auto")
    _add_serve_options(jat_serve)
    _json_option(jat_serve)
    jat_export = jat_commands.add_parser("export")
    jat_export.add_argument("--haul", type=Path, required=True)
    jat_export.add_argument("--output", type=Path, required=True)
    _json_option(jat_export)
    jat_copy = jat_commands.add_parser("copy")
    jat_copy.add_argument("--haul", type=Path, required=True)
    jat_copy.add_argument("--to", required=True)
    jat_copy.add_argument("--retries", type=int)
    jat_copy.add_argument("--plain-http", dest="plain_http", action="store_true")
    jat_copy.add_argument("--insecure", action="store_true")
    _json_option(jat_copy)
    setup = commands.add_parser("setup")
    setup.add_argument("--profile", required=True)
    setup.add_argument("--age-profile", required=True)
    _json_option(setup)
    device = commands.add_parser("device", help="secure device enrollment and recipient authority")
    device_commands = device.add_subparsers(dest="device_command", required=True)
    device_inspect = device_commands.add_parser("inspect")
    device_inspect.add_argument("--profile")
    _json_option(device_inspect)
    device_doctor = device_commands.add_parser("doctor")
    _json_option(device_doctor)
    for action in ("setup", "enroll"):
        device_enroll = device_commands.add_parser(action, help="stdin carries credentials and age identity")
        device_enroll.add_argument("--profile")
        device_enroll.add_argument("--credential-profile", "--r2-credential-profile", dest="credential_profile")
        device_enroll.add_argument("--age-profile")
        device_enroll.add_argument("--recovery-profile")
        device_enroll.add_argument("--device-id")
        _json_option(device_enroll)
    device_rotate = device_commands.add_parser("rotate-new-writes", help="activate a recipient set for new writes")
    device_rotate.add_argument("--profile", required=True)
    device_rotate.add_argument("--credential-profile")
    _json_option(device_rotate)
    device_remove = device_commands.add_parser("remove-local", help="remove local enrollment and native-store secrets")
    device_remove.add_argument("--profile")
    _json_option(device_remove)
    view = commands.add_parser(
        "view",
        help="localhost read-only Room View dashboard and single-file offline HTML export",
    )
    view_commands = view.add_subparsers(dest="view_command", required=True)
    view_serve = view_commands.add_parser("serve", help="serve a localhost-only read-only Room View dashboard")
    view_serve.add_argument(
        "--provider",
        required=True,
        help="provider name (room, capsule-manifest, synthetic-unix, synthetic, entry point, or module:attr)",
    )
    view_serve.add_argument("--port", type=int, default=0, help="localhost port (0 = auto)")
    view_serve.add_argument("--interval", type=float, default=5.0, help="poll interval in seconds")
    view_serve.add_argument("--workspace", type=Path, help="Room workspace root (required for --provider room; also sensitivity policy)")
    view_serve.add_argument("--manifest", type=Path, help="LogicalJat JSON manifest path (required for --provider capsule-manifest)")
    view_serve.add_argument("--require-token", action="store_true", help="require a random per-session URL token")
    view_serve.add_argument("--stop-on-stdin-eof", action="store_true", help=argparse.SUPPRESS)
    view_serve.add_argument("--comparison-socket", type=Path, help=argparse.SUPPRESS)
    view_serve.add_argument("--expected-workspace-binding", type=json.loads, help=argparse.SUPPRESS)
    view_serve.add_argument("--expected-room-id", help="require this live Room identity before serving")
    view_serve.add_argument("--expected-dimension-id", help="require this live Dimension identity before serving")
    view_serve.add_argument("--max-seconds", type=float, help=argparse.SUPPRESS)
    _json_option(view_serve)
    view_export = view_commands.add_parser("export", help="export a single self-contained offline HTML view snapshot")
    view_source = view_export.add_mutually_exclusive_group(required=True)
    view_source.add_argument(
        "--provider",
        help="provider name (room, capsule-manifest, synthetic-unix, synthetic, entry point, or module:attr)",
    )
    view_source.add_argument("--from-state", type=Path, dest="from_state", help="offline/CI state JSON file")
    view_export.add_argument("--attachments-dir", type=Path, dest="attachments_dir", help="attachments directory for --from-state")
    view_export.add_argument("--output", type=Path, required=True, help="destination .html file path")
    view_export.add_argument("--no-attachments", action="store_true", help="omit attachment payloads")
    view_export.add_argument("--max-size", default="50MB", help="maximum allowed HTML snapshot size (e.g. 50MB)")
    view_export.add_argument("--sensitivity-ack", action="store_true", help="acknowledge exporting sensitive Room data")
    view_export.add_argument("--workspace", type=Path, help="Room workspace root (required for --provider room; also sensitivity policy)")
    view_export.add_argument("--manifest", type=Path, help="LogicalJat JSON manifest path (required for --provider capsule-manifest)")
    view_export.add_argument("--room-id", dest="room_id", help="optional sanitized Room identifier")
    _json_option(view_export)
    view_inspect = view_commands.add_parser("inspect", help="inspect an offline view snapshot without rendering")
    view_inspect.add_argument("file", type=Path, help="exported .html view snapshot")
    _json_option(view_inspect)
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["agents"]:
        from .native_agents_cli import main as agents_main

        return agents_main(argv[1:])
    if argv[:1] == ["composition"] and argv[1:2] in (["inventory"], ["plan"], ["reconcile"]):
        args = build_parser().parse_args(argv)
        try:
            result = dispatch(args, Path("."))
        except (OSError, RuntimeError, TypeError, ValueError):
            result = {"ok": False, "error": "Composition preview refused unsafe or unavailable input"}
        result = _bounded_json_result(result)
        _write_runtime_result(result)
        emit(result, True)
        return _exit_code(result)
    if argv[:2] == ["hook", "codex"]:
        return codex_hook_main()
    if argv[:1] == ["context"]:
        args = build_parser().parse_args(argv)
        result = context_status(args.workspace)
        emit(result, True)
        return _exit_code(result)
    initialize_system_trust()
    args = build_parser().parse_args(argv)
    if args.command == "room-edit":
        from .instant_edit import EditError, managed_edit

        try:
            with sigterm_cancellation():
                if sys.platform != "linux" or not args.json:
                    raise EditError("Native Room editing requires Linux and the managed JSON transport")
                if args.edit_action in {"choices", "session", "foreground"}:
                    if args.project or args.dimension or args.namespace or args.snapshot != "latest":
                        raise EditError("Room file choices do not accept a recovery point")
                    if args.edit_action != "choices":
                        return _room_file_session(_instance_root(), sys.stdin.buffer,
                                                  foreground=args.edit_action == "foreground")
                    result = _room_file_choices(_instance_root())
                else:
                    if not args.project or not args.dimension:
                        raise EditError("Room editing requires a Room and a Dimension")
                    result = managed_edit(
                        _instance_root(), _effective_dimension(args), args.project,
                        args.snapshot, args.edit_action, sys.stdin.buffer, namespace=args.namespace,
                    )
        except CLICancelled:
            result = {"ok": False, "error": "Room edit cancelled"}
            print(json.dumps(result))
            return 130
        except EditError as error:
            result = {"ok": False, "error": str(error)}
        except (BotoCoreError, ClientError, OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
            result = {"ok": False, "error": "Room edit could not be verified"}
        response = json.dumps(result)
        if len(response) >= 3 * 1024 * 1024:
            result = {"ok": False, "error": "Room edit response exceeded the size limit"}
            response = json.dumps(result)
        print(response)
        return _exit_code(result)
    if args.command == "homebrew":
        import tarfile

        import zstandard

        from .homebrew_prefix import PrefixError, plan_restore, restore

        try:
            with sigterm_cancellation():
                if args.homebrew_command == "plan-restore":
                    value = plan_restore(args.archive, args.prefix)
                else:
                    value = restore(
                        args.archive, args.prefix,
                        expected_manifest_sha256=args.confirm_manifest_sha256,
                    )
        except (KeyboardInterrupt, CLICancelled):
            value = {"ok": False, "status": "cancelled"}
        except PrefixError as error:
            value = {"ok": False, "error": "installed-homebrew-unavailable", "reason": str(error)}
        except (OSError, ValueError, TypeError, RuntimeError, tarfile.TarError, zstandard.ZstdError):
            value = {"ok": False, "error": "installed Homebrew restore refused invalid, incompatible or colliding input"}
        emit(value, getattr(args, "json", False))
        return 0 if value.get("ok") else 1
    if args.command == "snapshot" and args.snapshot_command == "homebrew-capabilities":
        from .homebrew_prefix import capabilities

        emit({"ok": True, "homebrew_installed": capabilities()}, getattr(args, "json", False))
        return 0
    if args.command == "snapshot" and args.snapshot_command in {"create", "preview"}:
        from .composition import require_uncomposed_workspace
        try:
            require_uncomposed_workspace(args.source or Path.cwd())
        except (OSError, ValueError):
            result = {"ok": False, "error": "Composed Save admission refused; preserve the workspace and reconcile its operation"}
            _write_runtime_result(result)
            emit(result, getattr(args, "json", False))
            return _exit_code(result)
    cancelled = False
    try:
        with sigterm_cancellation():
            instance = _instance_root()
            try:
                preflight = _local_save_preflight(args, instance)
                if preflight is not None:
                    preflight = _bounded_json_result(preflight)
                    _write_runtime_result(preflight)
                    emit(preflight, getattr(args, "json", False))
                    return _exit_code(preflight)
                runtime_loaded = False
                scoped_minio = _uses_minio_encryption(args)
                on_demand_edit = args.command == "enter" and args.ide == "nvim"
                published_edit = on_demand_edit and scoped_minio
                prepare_edit = args.command == "room-store" and args.room_store_command == "prepare-edit"
                identity_free_commands = {"auth", "setup", "status", "workspace", "workspace-check", "encryption", "device", "harvest", "hook", "view"}
                identity_context = nullcontext() if args.command in identity_free_commands or scoped_minio or on_demand_edit else _identity_environment()
                with _provider_error_boundary(args), identity_context:
                    if args.command not in identity_free_commands and not scoped_minio:
                        runtime_loaded = load_runtime_session()
                    with _selected_encryption_environment(args, instance) if scoped_minio and not published_edit else nullcontext() as selected_material:
                        if selected_material is not None:
                            args._selected_encryption_material = selected_material
                        if _requires_oauth(args):
                            if not load_runtime_session(require_r2=True):
                                raise _r2_authorization_required()
                        elif (_requires_encryption(args) and args.command != "dimensions" and not runtime_loaded
                              and not published_edit and not (prepare_edit and selected_material is not None)
                              and not _encryption_material_ready()):
                            raise _encryption_authorization_required()
                        result = dispatch(args, instance)
            except (OSError, RuntimeError, TypeError, ValueError) as error:
                details = getattr(error, "result", None)
                if getattr(args, "composition_command", None) in ("capture-plan", "save"):
                    from .composition_lifecycle import CompositionAdmissionError
                    from .s3_backend import S3ProviderError

                    if isinstance(error, (CompositionAdmissionError, EncryptionStateError, S3ProviderError)):
                        result = {"ok": False, "error": str(error), **details}
                    elif isinstance(details, dict) and details.get("authorization_required") is True:
                        result = {"ok": False, "error": "Connect encryption for the selected provider",
                                  "error_code": "r2-authorization-required" if details.get("authorization_purpose") == "r2"
                                                else "encryption-authorization-required",
                                  "authorization_required": True}
                    else:
                        result = {"ok": False, "error": "Catalog capture could not verify the selected destination or input",
                                  "error_code": "composition-capture-unavailable"}
                else:
                    result = {"ok": False, "error": str(error)}
                    if isinstance(details, dict):
                        result.update(details)
    except CLICancelled as error:
        cancelled = True
        result = {"ok": False, "state": "cancelled", "cancelled": True}
        result.update(error.result)
        result.update({"ok": False, "state": "cancelled", "cancelled": True})
    if cancelled:
        result = _bounded_json_result(result)
        try:
            _write_runtime_result(result)
        except (OSError, RuntimeError) as error:
            result["runtime_result_error_type"] = type(error).__name__
        emit(result, True)
        return 130
    if getattr(args, "jsonl", False) and isinstance(result, dict) and "_jsonl_lines" in result:
        lines = tuple(result.pop("_jsonl_lines"))
        record_count = len(result.pop("records", ()))
        quarantine_count = len(result.pop("quarantines", ()))
        result["records"] = record_count
        result["quarantined"] = quarantine_count
        result = _bounded_json_result(result)
        _write_runtime_result(result)
        for line in lines:
            print(line)
        return _exit_code(result)
    if getattr(args, "command", None) == "view" and getattr(args, "view_command", None) == "serve" and result.get("ok"):
        _write_runtime_result(_bounded_json_result(result))
        return 0
    result = _bounded_json_result(result)
    _write_runtime_result(result)
    emit(result, getattr(args, "json", False))
    return _exit_code(result)

def _exit_code(result: dict) -> int:
    if result.get("ok") is True:
        return 0
    error = result.get("error")
    if error in {"backlog", "not-prepared"}:
        return 3
    if error in {"quarantined", "not-quarantinable"}:
        return 4
    if error in {"capture-gap", "child-lease-unavailable"}:
        return 5
    if error in {"policy-denied", "not-retryable"}:
        return 6
    if error in {"config-invalid", "scheduler-path-invalid", "capture-authority-unavailable", "index-builder-unavailable"}:
        return 78
    if error in {"internal", "storage-unavailable", "corrupt-record"}:
        return 70
    if result.get("command") == "status":
        states = result.get("states", {})
        if isinstance(states, dict):
            if states.get("capture-gap", 0):
                return 5
            if states.get("quarantined", 0):
                return 4
            if states.get("policy-denied", 0):
                return 6
            if any(states.get(value, 0) for value in ("queued", "retryable-failure")):
                return 3
    return 2

def _write_runtime_result(result):
    target_value = os.environ.get("JOSH_ROOM_RESULT_FILE")
    if not target_value:
        return
    from .recovery_text import without_text_envelopes
    result = without_text_envelopes(result)
    target = Path(target_value)
    if target.is_symlink():
        raise RuntimeError("runtime result path must not be a symlink")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(_bounded_json_result(result), handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _requires_oauth(args) -> bool:
    if args.command == "snapshot" and getattr(args, "snapshot_command", None) == "preview":
        return False
    if args.command == "provider" and args.provider_command == "bucket":
        if getattr(args, "provider", None) == "r2":
            return True
        if getattr(args, "dimension", None):
            try:
                return DimensionRegistry(private_config() or {}).select(args.dimension).provider == "r2"
            except ValueError:
                return args.dimension == "r2"
        return False
    if args.command == "dimensions":
        if not getattr(args, "with_hierarchy", False):
            return False
        try:
            registry = DimensionRegistry(private_config() or {})
            if getattr(args, "dimension", None):
                return registry.select(args.dimension).provider == "r2"
            return any(dimension.provider == "r2" for dimension in registry.dimensions.values())
        except ValueError:
            return getattr(args, "backend", "r2") == "r2"
    if args.command not in {"projects", "rooms", "snapshots", "snapshot", "hydrate", "enter", "serve", "link", "repair", "room-store", "composition", "recovery"}:
        return False
    if getattr(args, "snapshot_command", None) == "copy":
        source_dimension = _copy_source_dimension(args)
        dimensions = [dimension for dimension in (source_dimension, args.destination_dimension) if dimension]
        try:
            registry = DimensionRegistry(private_config() or {})
            return any(registry.select(dimension).provider == "r2" for dimension in dimensions)
        except ValueError:
            return "r2" in dimensions
    dimension = getattr(args, "dimension", None)
    if dimension:
        try:
            return DimensionRegistry(private_config() or {}).select(dimension).provider == "r2"
        except ValueError:
            return dimension == "r2"
    try:
        selected = _effective_dimension(args)
    except ValueError:
        selected = None
    if selected is not None:
        return selected.provider == "r2"
    return getattr(args, "backend", "r2") == "r2"


def _provider_error_boundary(args):
    try:
        if args.command == "provider" and args.provider_command == "bucket":
            _provider, dimension, connection = _bucket_target(args, private_config() or {})
            selected = dimension or connection
        elif args.command == "buckets":
            selected = connection_configs(private_config() or {}).get(args.connection)
        elif args.command in {
            "encryption", "doctor", "projects", "rooms", "snapshots", "snapshot",
            "hydrate", "enter", "serve", "link", "repair", "room-store", "composition", "recovery",
        }:
            selected = _effective_dimension(args)
        else:
            return nullcontext()
    except ValueError:
        return nullcontext()
    if getattr(args, "composition_command", None) in ("capture-plan", "save") or (
        getattr(args, "encryption_command", None) == "status" and getattr(selected, "provider", None) == "minio"
    ):
        return sdk_error_boundary(selected, include_compatible_providers=True)
    return sdk_error_boundary(selected)


def _requires_encryption(args) -> bool:
    if args.command == "dimensions":
        return getattr(args, "with_hierarchy", False) and (_dimensions_have_provider(args, "minio") or _dimensions_have_provider(args, "s3"))
    if args.command not in {"projects", "rooms", "snapshots", "snapshot", "hydrate", "enter", "serve", "link", "repair", "room-store", "composition", "recovery"}:
        return False
    if getattr(args, "snapshot_command", None) == "copy":
        return False
    if args.command == "snapshots" and getattr(args, "snapshots_command", None) not in {"list", "remove"}:
        return False
    dimension = getattr(args, "dimension", None)
    if dimension:
        try:
            return DimensionRegistry(private_config() or {}).select(dimension).provider in {"minio", "s3"}
        except ValueError:
            return dimension in {"minio", "s3"}
    if getattr(args, "snapshot_command", None) == "copy":
        dimensions = [_copy_source_dimension(args), getattr(args, "destination_dimension", None)]
        try:
            registry = DimensionRegistry(private_config() or {})
            return any(value and registry.select(value).provider in {"minio", "s3"} for value in dimensions)
        except ValueError:
            return "minio" in dimensions or "s3" in dimensions
    try:
        selected = _effective_dimension(args)
    except ValueError:
        selected = None
    if selected is not None:
        return selected.provider in {"minio", "s3"}
    return getattr(args, "backend", "r2") in {"minio", "s3"}


def _uses_minio_encryption(args) -> bool:
    if args.command == "encryption":
        return False
    if args.command == "dimensions":
        return False
    if getattr(args, "snapshot_command", None) == "copy":
        return False
    if not _requires_encryption(args):
        return False
    try:
        selected = _effective_dimension(args)
    except ValueError:
        return False
    return selected is not None and selected.provider in {"minio", "s3"}


@contextmanager
def _selected_encryption_environment(args, instance: Path):
    selected = _effective_dimension(args)
    backend = _backend_for_args(args, instance)
    handoff = os.environ.get("JOSH_ROOM_ENCRYPTION_MATERIAL")
    if handoff:
        material = resolve_encryption_material(
            selected, backend, identity_path=Path(handoff),
            require_existing_identity=True, allow_initialize=False,
        )
        with _encryption_material_environment(material):
            yield material
        return
    if args.command == "room-store" and args.room_store_command == "prepare-edit":
        with ExitStack() as identity_scope:
            yield resolve_encryption_material(selected, backend, allow_initialize=False, identity_scope=identity_scope)
        return
    def resolve_selected(identity_path):
        return resolve_encryption_material(selected, backend, identity_path=identity_path, allow_initialize=False)

    with _scoped_encryption_material(instance, resolve_selected) as material, _encryption_material_environment(material):
        yield material


@contextmanager
def _scoped_encryption_material(instance: Path, resolver):
    instance = Path(instance)
    instance.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".josh-room-encryption-", dir=instance) as temporary:
        material = resolver(Path(temporary) / "identity")
        try:
            yield material
        finally:
            identity = getattr(material, "identity", None)
            if identity is not None:
                Path(identity).unlink(missing_ok=True)


@contextmanager
def _encryption_material_environment(material):
    previous = {
        name: os.environ.get(name)
        for name in ("JOSH_ROOM_IDENTITY", "JOSH_ROOM_ENCRYPTION_MATERIAL", "JOSH_ROOM_SELECTED_RECIPIENTS", "JOSH_ROOM_SELECTED_DOMAIN")
    }
    os.environ["JOSH_ROOM_IDENTITY"] = str(material.identity)
    os.environ["JOSH_ROOM_ENCRYPTION_MATERIAL"] = str(material.identity)
    os.environ["JOSH_ROOM_SELECTED_RECIPIENTS"] = ",".join(
        (material.recipient, *material.keyset.recovery_recipients)
    )
    os.environ["JOSH_ROOM_SELECTED_DOMAIN"] = material.encryption_domain_id
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextmanager
def _open_room_store_context(
    args,
    instance: Path,
    *,
    project_id: str | None = None,
    snapshot_id: str = "latest",
    writable: bool = False,
    dimension_id: str | None = None,
    material=None,
    anonymous_password: bool = False,
):
    dimension = (
        DimensionRegistry(private_config() or {}).select(dimension_id)
        if dimension_id is not None
        else _effective_dimension(args)
    )
    if dimension is None or dimension.provider not in {"minio", "s3", "r2"}:
        raise ValueError("Room Store operations require a configured object-store Dimension")
    if material is None:
        material = getattr(args, "_selected_encryption_material", None)
    opener = open_writable_room_store if writable else open_existing_room_store
    with sdk_error_boundary(dimension), opener(
        instance,
        dimension,
        material,
        project_id=project_id,
        snapshot_id=snapshot_id,
        **({"anonymous_password": True} if anonymous_password else {}),
    ) as context:
        yield context


def _encryption_material_ready() -> bool:
    identity = os.environ.get("JOSH_ROOM_IDENTITY")
    if not identity:
        return False
    try:
        path = Path(identity)
        identity_ready = path.is_file() and not path.is_symlink()
        if identity_ready:
            if os.name == "nt":
                from .private_paths import verify_private_path
                verify_private_path(path, directory=False)
            else:
                identity_ready = not (path.stat().st_mode & 0o077)
        identity_ready = identity_ready and _valid_identity(path.read_text())
    except (OSError, RuntimeError):
        identity_ready = False
    recipients = _recipients()
    return identity_ready and len(recipients) >= 2 and len(set(recipients)) >= 2


def _copy_source_dimension(args) -> str | None:
    source_folder = getattr(args, "source_folder", None)
    if not source_folder:
        return getattr(args, "source_dimension", None)
    status = local_status(source_folder)
    if not status.get("ok") or status.get("state") != "clean" or not status.get("dimension_id"):
        return None
    return status["dimension_id"]


def _copy_dimension_ids(args) -> list[str]:
    return [value for value in (_copy_source_dimension(args), getattr(args, "destination_dimension", None)) if value]


def _copy_has_minio_dimension(args) -> bool:
    dimensions = _copy_dimension_ids(args)
    try:
        registry = DimensionRegistry(private_config() or {})
        return any(registry.select(value).provider in {"minio", "s3"} for value in dimensions)
    except ValueError:
        return "minio" in dimensions or "s3" in dimensions


def _reject_minio_copy(args):
    dimensions = _copy_dimension_ids(args)
    if not dimensions:
        return
    try:
        registry = DimensionRegistry(private_config() or {})
        selected = [registry.select(value) for value in dimensions]
    except ValueError:
        selected = []
    if any(dimension.provider in {"minio", "s3"} for dimension in selected) or "minio" in dimensions or "s3" in dimensions:
        raise EncryptionStateError(
            "copy across encryption domains is not supported yet",
            error_code="unsupported-mixed-domain",
            state="unsupported-mixed-domain",
            dimension_id=dimensions[0],
            dimension_ids=dimensions,
        )


def _dimensions_have_provider(args, provider: str) -> bool:
    try:
        registry = DimensionRegistry(private_config() or {})
        if getattr(args, "dimension", None):
            return registry.select(args.dimension).provider == provider
        return any(dimension.provider == provider for dimension in registry.dimensions.values())
    except ValueError:
        return getattr(args, "backend", None) == provider


def _marker_dimension(args) -> str | None:
    if getattr(args, "command", None) not in {"link", "repair"} or getattr(args, "dimension", None):
        return None
    status = local_status(args.workspace)
    if status.get("ok") and status.get("dimension_id"):
        return status["dimension_id"]
    return None


def _bucket_target(args, config):
    dimension_id = getattr(args, "dimension", None)
    if dimension_id:
        dimension = DimensionRegistry(config).select(dimension_id)
        if getattr(args, "provider", None) and args.provider != dimension.provider:
            raise ValueError("bucket provider does not match the selected Dimension")
        return dimension.provider, dimension, None
    if getattr(args, "provider", None) == "r2":
        return "r2", DimensionRegistry(config).select("r2"), None
    connection_id = getattr(args, "connection", None)
    if not connection_id:
        raise ValueError("bucket operations require --connection or a Dimension")
    connection = connection_configs(config).get(connection_id)
    if connection is None:
        raise ValueError(f"connection {connection_id} is missing")
    return connection.provider, None, connection


def _bucket_operation(args, config):
    provider, dimension, connection = _bucket_target(args, config)
    if provider == "r2":
        if dimension is None:
            raise ValueError("R2 bucket operations require a Dimension")
        target = _r2.R2Config.from_dimension(dimension)
        connection_id = dimension.dimension_id
        if args.provider_bucket_command == "list":
            buckets = [target.bucket] if dimension.credential_profile == "oauth-runtime" else _r2.list_buckets(target)
        elif args.provider_bucket_command == "create":
            if dimension.credential_profile == "oauth-runtime":
                raise ValueError("Cloudflare sign-in authorizes an existing bucket; create a Room in that storage instead")
            buckets = _r2.create_bucket(target, args.bucket)
        else:
            buckets = _r2.check_bucket_access(target, args.bucket)
    else:
        target = connection
        if dimension is not None:
            connection_id = dimension.dimension_id
            target = ConnectionConfig(
                connection_id=dimension.dimension_id,
                display_name=dimension.display_name,
                provider=dimension.provider,
                endpoint=dimension.endpoint,
                credential_profile=dimension.credential_profile,
                region=dimension.region,
                options=dimension.options,
                auth_state=dimension.auth_state,
            )
        else:
            connection_id = connection.connection_id
        if provider == "s3":
            from . import s3_backend
            list_buckets, create_bucket, check_bucket_access = (
                s3_backend.list_buckets, s3_backend.create_bucket, s3_backend.check_bucket_access
            )
        else:
            list_buckets, create_bucket, check_bucket_access = (
                list_minio_buckets, create_minio_bucket, check_minio_bucket
            )
        if args.provider_bucket_command == "list":
            buckets = list_buckets(target)
        elif args.provider_bucket_command == "create":
            buckets = create_bucket(target, args.bucket)
        else:
            buckets = check_bucket_access(target, args.bucket)
    if args.provider_bucket_command == "list":
        result = {"ok": True, "connection_id": connection_id, "provider": provider, "buckets": buckets}
        if dimension is not None:
            result.update({
                "endpoint": dimension.endpoint,
                "credential_profile": dimension.credential_profile,
                "region": dimension.region,
            })
        return result
    return {
        "ok": True,
        "connection_id": connection_id,
        "provider": provider,
        "bucket": buckets,
        "created": args.provider_bucket_command == "create",
        "accessible": args.provider_bucket_command == "check",
    }


def _harvest_outbox_root(value: Path | None) -> Path:
    if value is not None:
        if not value.is_absolute():
            raise ValueError("outbox root must be absolute")
        return value
    explicit = os.environ.get("JOSH_ROOM_HOOK_OUTBOX") or os.environ.get("JOSH_ROOM_OUTBOX_ROOT")
    if explicit:
        root = Path(explicit)
    else:
        state_home = os.environ.get("XDG_STATE_HOME")
        root = (Path(state_home) if state_home else Path.home() / ".local" / "state") / "josh-room" / "pcc-outbox"
    if not root.is_absolute():
        raise ValueError("outbox root must be absolute")
    return root


def _harvest_host_status(args, outbox, policy=None, profile=None):
    """Return secret-free, network-free readiness for the harvest operator."""
    if policy is None:
        try:
            policy = load_host_policy(
                policy_config=getattr(args, "policy_config", None),
                config_home=getattr(args, "config_home", None),
            )
        except Exception:  # noqa: BLE001 - unconfigured policy is an explicit state
            policy = None
    profile_name = getattr(args, "profile", None)
    if profile is None and policy is not None and isinstance(profile_name, str):
        profile = policy.profiles.get(profile_name)
    policy_state = (
        {"state": "ready", "profile": profile_name}
        if profile is not None
        else {"state": "available" if policy is not None else "unavailable", "reason": "profile-unconfigured" if policy is not None else "policy-config-unavailable"}
    )

    active = getattr(args, "codex_active_root", None)
    archived = getattr(args, "codex_archived_root", None)
    if active is None or archived is None:
        codex_home = os.environ.get("CODEX_HOME")
        base = Path(codex_home) if codex_home else Path.home() / ".codex"
        active = active or Path(os.environ.get("JOSH_ROOM_CODEX_ACTIVE_ROOT", base / "sessions"))
        archived = archived or Path(os.environ.get("JOSH_ROOM_CODEX_ARCHIVED_ROOT", base / "archived_sessions"))
    source_state = (
        {"state": "ready"}
        if active.is_absolute() and archived.is_absolute() and active.is_dir() and archived.is_dir() and active != archived
        else {"state": "unavailable", "reason": "source-roots-unavailable"}
    )
    try:
        hook = codex_hook_status()
        hook_state = "ready" if hook.get("state") == "healthy" and hook.get("trust") == "trusted" else "unavailable"
        hook = {"state": hook_state, **({"reason": "hook-not-ready"} if hook_state != "ready" else {})}
    except Exception:  # noqa: BLE001 - diagnostics fail closed
        hook = {"state": "error", "reason": "hook-status-unavailable"}
    try:
        keyring = _keyring_backend_status().to_dict()
        keyring["state"] = "ready" if keyring.get("available") else "unavailable"
    except Exception:  # noqa: BLE001 - diagnostics fail closed
        keyring = {"state": "error", "reason": "keyring-status-unavailable"}
    try:
        device = _device.doctor()
        device = {"state": "ready" if device.get("prepare_allowed") else "unavailable", "reason": "device-not-ready"} if not device.get("prepare_allowed") else {"state": "ready"}
    except Exception:  # noqa: BLE001 - diagnostics fail closed
        device = {"state": "error", "reason": "device-status-unavailable"}
    try:
        scheduler = _scheduler.status()
        scheduler = {"state": "ready" if scheduler.get("installed") and scheduler.get("active") and not scheduler.get("stale") else "unavailable", "reason": scheduler.get("error", "scheduler-not-ready")}
    except Exception:  # noqa: BLE001 - diagnostics fail closed
        scheduler = {"state": "error", "reason": "scheduler-status-unavailable"}
    return {
        "policy": policy_state,
        "source": source_state,
        "hook": hook,
        "keyring": keyring,
        "device": device,
        "scheduler": scheduler,
    }


def _harvest_estimate(record):
    metadata = record.metadata
    result = {}
    for target, keys in (("estimated_records", ("estimated_records", "records")), ("estimated_bytes", ("estimated_bytes", "bytes", "content_size"))):
        for key in keys:
            value = metadata.get(key)
            if type(value) is int and 0 <= value <= 1_000_000_000_000:
                result[target] = value
                break
    return result


def _harvest_controller_context(args, outbox, *, policy=None, profile=None):
    return {
        "host_status": lambda: _harvest_host_status(args, outbox, policy, profile),
        "estimate": _harvest_estimate,
    }



def _harvest_bridge_controller(args, outbox: PccOutbox) -> HarvestController:
    if getattr(args, "tool", "codex") != "codex":
        raise ValueError("unsupported harvest tool")
    policy = load_host_policy(
        policy_config=getattr(args, "policy_config", None),
        config_home=getattr(args, "config_home", None),
    )
    from .codex_adapter import CodexRoots


    roots = CodexRoots(args.codex_active_root, args.codex_archived_root)
    bridge = HostHarvestBridge(
        HostHarvestConfig(
            roots=roots,
            policy=policy,
            profile_name=args.profile,
            workspace_id=args.workspace_id,
            workspace_path=args.workspace_path,
            repository=args.repository,
            path_kind=args.path_kind,
            age_executable=args.age_executable,
        )
    )
    profile = policy.profiles[args.profile]
    outbox.max_bytes = min(outbox.max_bytes, profile.limits.local_outbox_bytes)
    return HarvestController(
        outbox,
        prepare=bridge.prepare,
        profile=profile,
        **_harvest_controller_context(args, outbox, policy=policy, profile=profile),
    )
def _drain_policy_check(policy, profile, args):
    def check(record):
        destination = getattr(profile, "destination", None)
        expected_binding = getattr(destination, "binding_id", None)
        if (
            record.metadata.get("workspace_id") != profile.workspace_id
            or record.metadata.get("destination_class") != destination.kind
            or (
                destination.kind == "private-r2"
                and record.metadata.get("destination_binding_id") != expected_binding
            )
            or (
                destination.kind == "local-only"
                and "destination_binding_id" in record.metadata
            )
        ):
            return {"decision": "deny", "destination": "local-only", "reason": "scope-binding-mismatch"}
        trigger = record.metadata.get("trigger")
        if trigger not in {"stop", "subagent-stop", "session-end"}:
            return {"decision": "deny", "destination": "local-only"}
        context = PolicyContext.from_values(
            workspace_id=args.workspace_id or profile.workspace_id,
            remote=args.repository,
            workspace_path=args.workspace_path,
            path_kind=args.path_kind,
        )
        decision = decide(
            policy,
            CaptureRequest(context=context, logical_sources=("codex.transcript",), trigger=trigger),
        )
        return {"decision": decision.kind, "destination": decision.destination_class}
    return check


def _resolve_drain_profile(policy, args):
    profile_name = getattr(args, "profile", None)
    if profile_name:
        profile = policy.profiles.get(profile_name)
        if profile is None:
            raise ValueError("profile-unavailable")
        return profile
    workspace_id = getattr(args, "workspace_id", None)
    if not workspace_id:
        raise ValueError("profile-unavailable")
    matches = [profile for profile in policy.profiles.values() if profile.workspace_id == workspace_id]
    if len(matches) != 1:
        raise ValueError("profile-unavailable")
    return matches[0]


def _harvest_backend(
    args,
    instance: Path,
    profile=None,
    policy=None,
    *,
    bound_dimension_id: str | None = None,
):
    if profile is None:
        raise ValueError("profile-unavailable")
    destination = getattr(profile, "destination", None)
    if getattr(destination, "kind", None) != "private-r2":
        return None
    binding_id = getattr(destination, "binding_id", None)
    if not isinstance(binding_id, str) or not binding_id:
        raise ValueError("destination-binding-unavailable")
    binding = policy.r2_bindings.get(binding_id) if policy is not None else None
    expected_credential = getattr(binding, "credential_profile_ref", None)
    if binding is None or not expected_credential:
        raise ValueError("destination-binding-unavailable")
    if bound_dimension_id is not None and getattr(args, "dimension", None) not in {None, bound_dimension_id}:
        raise ValueError("destination-binding-mismatch")
    try:
        if bound_dimension_id is None:
            selected = _effective_dimension(args)
        else:
            selected = DimensionRegistry(private_config() or {}).select(bound_dimension_id)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("destination-binding-unavailable") from error
    if (
        selected is None
        or selected.provider != "r2"
        or getattr(selected, "credential_profile", None) != expected_credential
        or (bound_dimension_id is not None and selected.dimension_id != bound_dimension_id)
    ):
        raise ValueError("destination-binding-mismatch")
    try:
        return _backend(selected.provider, instance, selected.dimension_id)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("destination-binding-unavailable") from error
@contextmanager
def _replay_identity_paths(args):
    explicit = tuple(getattr(args, "identity", None) or ())
    if explicit:
        yield explicit
        return
    try:
        age_profile = _device.active_age_profile(profile=args.profile)
        if not isinstance(age_profile, str) or not age_profile:
            raise ValueError
        identity = lookup_secure_value(age_profile, "age-identity")
    except Exception as error:  # identity authority fails closed
        raise ValueError("identity-unavailable") from error
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".pcc-replay-identity-", mode="w", delete=False) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            handle.write(identity)
            handle.write("\n")
        yield (temporary,)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _replay_dispatch(args, instance: Path) -> dict:
    policy = load_host_policy(
        policy_config=getattr(args, "policy_config", None),
        config_home=getattr(args, "config_home", None),
    )
    profile = policy.profiles.get(args.profile)
    if profile is None:
        raise ValueError("profile-unavailable")
    workspace_id = profile.workspace_id
    requested_workspace = getattr(args, "workspace_id", None)
    if requested_workspace is not None and requested_workspace != workspace_id:
        raise ValueError("workspace-binding-mismatch")
    destination = getattr(profile.destination, "kind", None)
    if args.destination != destination:
        raise ValueError("destination-binding-mismatch")
    if destination != "private-r2":
        raise ValueError("replay-destination-unavailable")
    binding_id = getattr(profile.destination, "binding_id", None)
    if not isinstance(binding_id, str) or not binding_id:
        raise ValueError("destination-binding-unavailable")
    requested_dimension = getattr(args, "dimension", None)
    if requested_dimension is not None and requested_dimension != binding_id:
        raise ValueError("destination-binding-mismatch")
    backend = _harvest_backend(
        args,
        instance,
        profile=profile,
        policy=policy,
        bound_dimension_id=binding_id,
    )
    identities = () if args.replay_command == "inspect" else None
    identity_context = nullcontext(identities) if identities is not None else _replay_identity_paths(args)
    with identity_context as identity_paths:
        reader = ReplayReader(
            backend,
            profile_id=profile.profile_id,
            destination=destination,
            workspace_id=workspace_id,
            identity_paths=identity_paths,
            age_executable=getattr(args, "age_executable", None),
            authorize=lambda selected_profile, selected_destination: selected_profile == profile.profile_id and selected_destination == destination,
            limits=ReplayLimits(
                page_size=args.page_size,
                max_indexes=args.max_indexes,
                max_scan_bytes=getattr(args, "max_scan_bytes", ReplayLimits().max_scan_bytes),
            ),
        )
        if args.replay_command == "inspect":
            return reader.inspect(cursor=args.cursor, limit=args.limit)
        page = reader.export(cursor=args.cursor, limit=args.limit)
        result = {
            "schema": "josh-room.pcc-replay",
            "schema_version": {"major": 1, "minor": 0},
            "ok": True,
            "profile_id": profile.profile_id,
            "workspace_id": workspace_id,
            "destination": destination,
            "next_cursor": page.cursor,
            "complete": page.complete,
            "inspected_indexes": page.inspected_indexes,
            "records": list(page.records),
            "quarantines": list(page.quarantines),
        }
        if getattr(args, "jsonl", False):
            result["_jsonl_lines"] = tuple(page.jsonl())
        return result


def _harvest_index_file(value: Path | None, default_root: Path | None = None) -> Path | None:
    candidate = value
    if candidate is None and default_root is not None:
        candidate = default_root / "prepared" / "index.age"
    if candidate is None:
        return None
    if not candidate.is_absolute() or candidate.is_symlink() or not candidate.is_file():
        if value is None:
            return None
        raise ValueError("index file is unavailable")
    return candidate

def _load_scheduler_context(args) -> None:
    context_id = getattr(args, "scheduler_context_id", None)
    if not context_id:
        return
    context = _scheduler.launch_context(context_id)
    args.profile = context.profile
    args.codex_active_root = Path(context.codex_active_root)
    args.codex_archived_root = Path(context.codex_archived_root)
    args.policy_config = Path(context.policy_config) if context.policy_config is not None else None
    args.config_home = Path(context.config_home) if context.config_home is not None else None
    args.workspace_id = context.workspace_id
    args.workspace_path = context.workspace_path
    args.repository = context.repository
    args.path_kind = context.path_kind
    args.age_executable = Path(context.age_executable) if context.age_executable is not None else None


def _harvest_dispatch(args, instance: Path | None = None) -> dict:
    if args.harvest_command == "run":
        _load_scheduler_context(args)
    if args.harvest_command == "hooks":
        if args.tool != "codex":
            raise ValueError("unsupported harvest hook")
        action = args.harvest_hooks_command
        if action == "install":
            return install_codex_hooks()
        if action == "status":
            return codex_hook_status()
        if action == "repair":
            return repair_codex_hooks()
        if action == "remove":
            return remove_codex_hooks()
    if args.harvest_command == "schedule":
        options = {
            "interval": args.interval,
            "platform_name": args.platform_name,
            "home": args.home,
            "executable": args.executable,
            "profile": args.profile,
            "codex_active_root": args.codex_active_root,
            "codex_archived_root": args.codex_archived_root,
            "policy_config": args.policy_config,
            "config_home": args.config_home,
            "workspace_id": args.workspace_id,
            "workspace_path": args.workspace_path,
            "repository": args.repository,
            "path_kind": args.path_kind,
            "age_executable": args.age_executable,
        }
        if args.schedule_command == "install":
            return _scheduler.install(**options)
        if args.schedule_command == "status":
            return _scheduler.status(platform_name=args.platform_name, home=args.home)
        if args.schedule_command == "remove":
            return _scheduler.remove(platform_name=args.platform_name, home=args.home)
        raise ValueError("unsupported schedule action")
    outbox = PccOutbox(_harvest_outbox_root(args.outbox_root))
    controller = HarvestController(outbox, **_harvest_controller_context(args, outbox))
    action = args.harvest_command
    if action == "run":
        if args.offline and args.drain:
            raise ValueError("offline-drain-conflict")
        controller = _harvest_bridge_controller(args, outbox)
        result = controller.run(limit=args.limit, offline=args.offline, max_seconds=args.max_seconds)
        if args.drain and result.get("ok"):
            policy = load_host_policy(
                policy_config=getattr(args, "policy_config", None),
                config_home=getattr(args, "config_home", None),
            )
            profile = policy.profiles.get(args.profile)
            if profile is None:
                raise ValueError("profile-unavailable")
            drain_controller = HarvestController(
                outbox,
                backend=_harvest_backend(args, instance or _instance_root(), profile, policy),
                index_ciphertext=_harvest_index_file(getattr(args, "index_file", None), outbox.root),
                profile=profile,
                policy_check=_drain_policy_check(policy, profile, args),
                **_harvest_controller_context(args, outbox, policy=policy, profile=profile),
            )
            return drain_controller.drain(limit=args.limit, max_seconds=args.max_seconds)
        return result
    if action == "drain":

        policy = load_host_policy(
            policy_config=getattr(args, "policy_config", None),
            config_home=getattr(args, "config_home", None),
        )
        profile = _resolve_drain_profile(policy, args)
        controller = HarvestController(
            outbox,
            backend=_harvest_backend(args, instance or _instance_root(), profile, policy),
            index_ciphertext=_harvest_index_file(getattr(args, "index_file", None), outbox.root),
            profile=profile,
            policy_check=_drain_policy_check(policy, profile, args),
            **_harvest_controller_context(args, outbox, policy=policy, profile=profile),
        )
        return controller.drain(limit=args.limit, max_seconds=args.max_seconds)
    if action == "plan":
        return controller.plan(args.event_id)
    if action == "status":
        return controller.status()
    if action == "inspect":
        return controller.inspect(args.event_id)
    if action == "retry":
        if args.all_retryable:
            return controller.retry_all(args.reason or "operator-retry")
        return controller.retry(args.event_id, args.reason or "operator-retry")
    if action == "quarantine":
        if args.list:
            return controller.quarantine_list()
        if args.inspect:
            return controller.quarantine_inspect(args.event_id)
        return controller.quarantine(args.event_id, args.reason or "operator-quarantine")
    if action == "discard":
        return controller.discard(args.event_id)
    if action == "reconcile":
        return controller.reconcile(limit=args.limit, max_seconds=args.max_seconds)


def _composition_component_options(encoded):
    try:
        options = json.loads(encoded)
    except (TypeError, ValueError):
        raise ValueError("component options require a JSON object") from None
    if not isinstance(options, dict):
        raise ValueError("component options require a JSON object")  # noqa: TRY004 - invalid CLI input
    return options


def dispatch(args, instance: Path) -> dict:
    if args.command == "composition":
        if args.composition_command in ('retirement-preview', 'retire', 'retirement-batch-preview', 'retire-batch'):
            from .composition_lifecycle import provider_runtime
            from .composition_retirement import (
                preview_retirement,
                preview_retirement_batch,
                retire,
                retire_batch,
            )
            dimension = _effective_dimension(args)
            if dimension is None or dimension.provider not in ('minio', 's3', 'r2'):
                raise ValueError('retirement requires an explicit provider Dimension')
            with sdk_error_boundary(dimension), provider_runtime(
                    instance, dimension, getattr(args, '_selected_encryption_material', None),
                    args.namespace, authority_only=True) as (authority, _factory, _private):
                if args.composition_command == 'retirement-batch-preview':
                    return preview_retirement_batch(authority, args.namespace)
                if args.composition_command == 'retire-batch':
                    return retire_batch(authority, args.namespace, approved_plan_sha256=args.approve)
                arguments = (authority, args.namespace, args.kind, args.room, args.snapshot)
                if args.composition_command == 'retirement-preview':
                    return preview_retirement(*arguments)
                return retire(*arguments, approved_plan_sha256=args.approve)
        if args.composition_command == "save-intent":
            from .composition_lifecycle import provider_runtime
            from .composition_updates import inspect_catalog_save

            dimension = _effective_dimension(args)
            if dimension is None or dimension.provider not in ("minio", "s3", "r2"):
                raise ValueError("Save intent inspection requires an explicit provider Dimension")
            with sdk_error_boundary(dimension), provider_runtime(
                    instance, dimension, getattr(args, "_selected_encryption_material", None),
                    args.namespace, authority_only=True) as (authority, _factory, _private):
                return inspect_catalog_save(authority, args.namespace)
        if args.composition_command in ("abort-save-preview", "abort-save"):
            from .composition_lifecycle import provider_runtime
            from .composition_updates import (
                abort_pending_save,
                preview_abort_pending_save,
            )

            dimension = _effective_dimension(args)
            if dimension is None or dimension.provider not in ("minio", "s3", "r2"):
                raise ValueError("Catalog Save abort requires an explicit provider Dimension")
            with sdk_error_boundary(dimension), provider_runtime(
                    instance, dimension, getattr(args, "_selected_encryption_material", None),
                    args.namespace, authority_only=True) as (authority, _factory, _private):
                if args.composition_command == "abort-save-preview":
                    return preview_abort_pending_save(authority, args.namespace)
                return abort_pending_save(authority, args.namespace, approved_plan_sha256=args.approve)
        if args.composition_command in ('plan-child-save', 'save-child', 'plan-parent-refresh', 'refresh-parent-pins',
                                        'plan-catalog-save', 'save-catalog-root', 'plan-whole-catalog-save', 'save-whole-catalog'):
            from .composition_lifecycle import (
                CompositionAdmissionError,
                provider_runtime,
            )
            from .composition_updates import (
                refresh_parent,
                save_catalog_workspace,
                save_child,
            )
            dimension = _effective_dimension(args)
            if dimension is None or dimension.provider not in ('minio', 's3', 'r2'):
                raise ValueError('composition requires an explicit provider Dimension')
            encoded = getattr(args, 'component_options', None)
            options = _composition_component_options(encoded) if encoded is not None else None
            try:
                with provider_runtime(
                    instance,
                    dimension,
                    getattr(args, '_selected_encryption_material', None),
                    args.namespace,
                    capture_workspace=getattr(args, 'workspace', None),
                ) as (authority, factory, private):
                    if args.composition_command in ('plan-whole-catalog-save', 'save-whole-catalog'):
                        return save_catalog_workspace(args.workspace, dimension, args.namespace, args.parent_room,
                            args.parent_snapshot, args.operation_id, authority, factory, private,
                            approval=getattr(args, 'approve', None))
                    if args.composition_command in ('plan-child-save', 'save-child'):
                        return save_child(args.workspace, dimension, args.namespace, args.room, args.child_snapshot,
                            args.operation_id, authority, factory, private, approval=getattr(args, 'approve', None),
                            component_options=options)
                    pins = {}
                    for value in getattr(args, 'set_child', []):
                        path, separator, snapshot = value.rpartition('=')
                        if not separator or path in pins:
                            raise ValueError('select distinct child-path=exact-pin entries')
                        pins[path] = snapshot
                    return refresh_parent(dimension, args.namespace, args.parent_room, args.parent_snapshot,
                        args.operation_id, pins, authority, factory, private, approval=getattr(args, 'approve', None),
                            workspace=args.workspace, save_root=args.composition_command in ('plan-catalog-save', 'save-catalog-root'))
            except (CLICancelled, CompositionAdmissionError):
                raise
            except Exception:  # noqa: BLE001 - bounded credential-free provider failure boundary.
                raise ValueError('Composition update could not be verified; preserve source and retry the same operation ID') from None
        if args.composition_command in ('capture-plan', 'save', 'restore-parent', 'enter-child', 'enter-children', 'parent-children'):
            from .composition_lifecycle import (
                CompositionAdmissionError,
                capture_plan,
                hydrate_composition,
                provider_runtime,
                resolve_capture_destination,
                save_composition,
            )
            dimension = _effective_dimension(args)
            if dimension is None or dimension.provider not in ('minio', 's3', 'r2'):
                raise CompositionAdmissionError('provider-unsupported', 'Catalog capture requires an explicit provider Dimension')
            material = getattr(args, '_selected_encryption_material', None)
            session = None
            if args.composition_command in ('capture-plan', 'save'):
                assignments = []
                for value in args.assign:
                    path, separator, outcome = value.rpartition('=')
                    if not separator:
                        raise ValueError('capture assignment requires path=outcome')
                    assignments.append({'path': path, 'outcome': outcome})
                overrides = set(args.child_source_only)
                children = {row['path'] for row in assignments if row['outcome'] == 'child'}
                if len(overrides) != len(args.child_source_only) or not overrides <= children:
                    raise ValueError('--child-source-only requires distinct selected child paths')
                child_components = {}
                for path, encoded in args.child_components:
                    if path not in children or path in child_components:
                        raise ValueError('--child-components requires distinct selected child paths')
                    child_components[path] = _composition_component_options(encoded)
                for row in assignments:
                    if row['path'] in child_components:
                        row['component_options'] = child_components[row['path']]
                    if row['path'] in overrides:
                        row['capture_mode'] = 'source-only'
                dimension, material, session = resolve_capture_destination(dimension, material,
                    expected_domain=args.expected_domain)
                capture_options = {"root_files_only": True} if args.root_files_only else {}
                if args.preserve_content:
                    capture_options["preserve_content"] = True
                if args.parent_name is not None:
                    capture_options["parent_name"] = args.parent_name
                try:
                    preview = capture_plan(args.workspace, dimension, args.namespace, args.parent_room,
                                           assignments, **capture_options)
                except (OSError, RuntimeError):
                    raise CompositionAdmissionError('composition-input-unavailable',
                        'Catalog preview could not verify the selected workspace or components') from None
                if args.composition_command == 'capture-plan':
                    return preview
                if args.approve != preview['approval_sha256']:
                    raise CompositionAdmissionError('composition-approval-stale', 'Capture approval is stale or missing')
                if preview['local_only_acknowledgement_required'] and not args.ack_local_only:
                    raise ValueError('explicit acknowledgement of unprotected local-only content is required')
            try:
                staging = ({'capture_workspace': args.workspace, 'staging_bytes': preview['staging_bytes']}
                           if args.composition_command == 'save' else {})
                with provider_runtime(instance, dimension, material, args.namespace, authority_session=session,
                                      authority_only=args.composition_command == 'parent-children',
                                      **staging) as (authority, factory, private):
                    if args.composition_command == 'save':
                        return save_composition(args.workspace, dimension, args.namespace, args.parent_room, assignments,
                                                args.approve, authority, factory, private, **capture_options)
                    if args.composition_command == 'parent-children':
                        from .composition_updates import parent_children
                        return parent_children(args.workspace, authority, args.namespace, args.parent_room, args.parent_snapshot,
                                               child_path=args.child_path, offset=args.offset, revision=args.revision)
                    return hydrate_composition(dimension, args.namespace, args.parent_room, args.parent_snapshot,
                                               args.destination if args.composition_command == 'restore-parent' else args.workspace,
                                               authority, factory, private, child_path=getattr(args, 'child_path', None),
                                               child_paths=getattr(args, 'child_paths', None))
            except (CLICancelled, CompositionAdmissionError):
                raise
            except (BotoCoreError, ClientError):
                if args.composition_command == 'save':
                    raise
                raise ValueError('Composition storage request failed') from None
            except Exception:  # noqa: BLE001 - never expose provider or identity diagnostics from composition transport.
                raise ValueError('Composition operation could not be verified; preserve source and resume using the same namespace') from None
        if args.composition_command == "inventory":
            from .directory_inventory import serve
            serve(args.workspace, sys.stdin, sys.stdout)
            return {"ok": True, "can_apply": False, "status": "closed"}
        if args.composition_command == "plan":
            from .composition import plan_split
            return plan_split(args.workspace, args.child)
        from .composition_safety import inspect_evidence_file
        return inspect_evidence_file(args.evidence_file)
    if args.command == "workspace":
        if args.workspace_command == "init":
            from .workspace_init import initialize_capture_policy, initialize_workspace
            if args.policy_only:
                return initialize_capture_policy(args.workspace)
            files = [] if args.no_editor_files else args.editor_files
            return initialize_workspace(args.workspace, editor=args.editor, files=files)
        if args.workspace_command == "exclude":
            from .workspace_init import append_exclusions
            return append_exclusions(args.workspace, args.rule, expected_token=args.expected_token, source_only=args.source_only)
        if args.workspace_command != "worktree-repair":
            raise ValueError("unsupported workspace operation")
        from .git_worktree_repair import (
            inspect_workspace,
            proposal_digest,
        )
        from .git_worktree_repair import repair_workspace as repair_worktree_records
        proposal = inspect_workspace(args.workspace)
        digest = proposal_digest(proposal)
        if not args.approve:
            return {"ok": True, "state": "approval-required", "proposal_digest": digest, "records": [record.to_dict() for record in proposal]}
        if not args.proposal_digest:
            raise ValueError("proposal digest is required for approved worktree repair")
        repaired = repair_worktree_records(args.workspace, args.proposal_digest)
        return {"ok": True, "state": "repaired", "proposal_digest": digest, "records": [record.to_dict() for record in repaired]}
    if args.command == "hook":
        if args.hook_command != "codex":
            raise ValueError("unsupported hook")
        return process_codex_hook(json.load(sys.stdin))
    if args.command == "harvest":
        return _harvest_dispatch(args, instance)
    if args.command == "replay":
        return _replay_dispatch(args, instance)
    if args.command == "encryption":
        if args.encryption_command == "recovery":
            if args.recovery_command != "generate":
                raise ValueError("unsupported recovery action")
            output = Path(args.output)
            if output.is_symlink() or output.exists():
                raise ValueError("recovery identity output already exists")
            generate_identity(output)
            return {"ok": True, "state": "generated"}
        config = private_config() or {}
        dimension = DimensionRegistry(config).select(args.dimension)
        backend = _backend(dimension.provider, instance, dimension.dimension_id)
        if args.encryption_command == "status":
            from .auth import encryption_status

            return {"ok": True, **encryption_status(dimension, backend)}
        if args.encryption_command == "initialize":
            if dimension.provider not in {"minio", "s3"}:
                raise ValueError("encryption initialization is only available for MinIO Dimensions")
            recipients = args.recovery_recipients or []
            material = ensure_minio_domain(
                dimension,
                backend,
                recovery_recipients=recipients,
                recovery_handoff=args.recovery_handoff,
                identity_path=args.material_handoff,
                preserve_identity_path=args.material_handoff is not None,
            )
            try:
                return {
                    "ok": True,
                    "state": "ready",
                    "provider": dimension.provider,
                    "dimension_id": dimension.dimension_id,
                    "encryption_domain_id": material.encryption_domain_id,
                    "key_generation": material.key_generation,
                }
            finally:
                if args.material_handoff is None:
                    Path(material.identity).unlink(missing_ok=True)
        if args.encryption_command in {"migrate", "resume"}:
            if dimension.provider not in {"minio", "s3"}:
                raise ValueError("encryption migration is only available for MinIO Dimensions")
            if args.expected_catalog_etag is not None:
                _body, observed_etag = backend.read_catalog()
                _check_migration_catalog_etag(args, observed_etag)
            with ExitStack() as stack:
                material = None
                keyset = _keyset_from_backend(dimension, backend)
                if keyset is not None:
                    def resolve_existing(identity_path):
                        return resolve_encryption_material(
                            dimension, backend, identity_path=identity_path, allow_initialize=False,
                        )
                    material = stack.enter_context(_scoped_encryption_material(instance, resolve_existing))
                journal, _journal_etag = _read_journal(backend)
                if material is not None and journal is not None and journal.get("status") == "committed":
                    catalog, catalog_etag = _read_remote_catalog(
                        backend, material.identity, instance,
                        dimension.dimension_id, material.encryption_domain_id,
                    )
                    if catalog_etag is not None:
                        return {
                            **_migration_result(journal, catalog),
                            "read_only": True, "requires_confirmation": False,
                        }
                # A published cutover can be reconciled with destination authority
                # alone. Resolving an existing keyset above must never enroll one.
                if args.encryption_command == "resume" and material is not None:
                    can_reconcile = True
                    if journal is not None and journal.get("status") == "ready-to-commit":
                        # This state can precede catalog publication. Probe without
                        # allowing reconciliation to mark the journal conflicted
                        # before the legacy prerequisites have been checked.
                        try:
                            _read_remote_catalog(
                                backend, material.identity, instance,
                                dimension.dimension_id, material.encryption_domain_id,
                            )
                        except CryptoError:
                            can_reconcile = False
                    if can_reconcile:
                        recovered = reconcile_encryption_migration(
                            instance,
                            destination_backend=backend,
                            destination_material=material,
                            destination_dimension=dimension,
                        )
                        if recovered is not None:
                            return recovered
                with _legacy_migration_identity(args, instance) as source_identity:
                    encrypted_catalog, _etag = backend.read_catalog()
                    if encrypted_catalog is None:
                        raise EncryptionStateError(
                            "MinIO encryption migration requires an existing legacy catalog",
                            error_code="legacy-catalog-missing",
                            state="uninitialized",
                            dimension_id=dimension.dimension_id,
                        )
                    try:
                        catalog, catalog_etag = _read_legacy_migration_catalog(
                            backend,
                            source_identity,
                            instance,
                            dimension,
                        )
                    except CryptoError as error:
                        raise _legacy_source_identity_error(args) from error
                    _check_migration_catalog_etag(args, catalog_etag)
                    if catalog_etag is None:
                        raise EncryptionStateError(
                            "MinIO encryption migration requires an existing legacy catalog",
                            error_code="legacy-catalog-missing",
                            state="uninitialized",
                            dimension_id=dimension.dimension_id,
                        )
                    source_dimension = catalog.dimension_id
                    adoption = source_dimension != dimension.dimension_id
                    source_binding = None
                    actual_binding = _legacy_migration_source_binding(backend, dimension, catalog, catalog_etag) \
                        if adoption or args.expected_source_binding is not None else None
                    if args.expected_source_binding is not None and args.expected_source_binding != actual_binding:
                        raise EncryptionStateError(
                            "the selected storage or catalog changed since the adoption preview",
                            error_code="legacy-dimension-adoption-confirmation-required",
                            state="legacy", dimension_id=dimension.dimension_id,
                        )
                    if adoption:
                        known_source = DimensionRegistry(config).get(source_dimension)
                        if known_source is not None and (known_source.provider != "minio" or any(
                            getattr(known_source, field) != getattr(dimension, field)
                            for field in ("endpoint", "bucket", "catalog_key")
                        )):
                            raise ValueError("legacy source Dimension belongs to a different storage binding")
                        source_binding = actual_binding
                        if journal is not None and journal.get("status") in {"planned", "running", "interrupted", "ready-to-commit", "cutover-published"} \
                                and journal.get("source_storage_binding") != source_binding:
                            raise ValueError("migration journal source storage binding mismatch")
                        if args.encryption_command == "resume" and args.expected_source_binding is None \
                                and not (journal is not None and journal.get("source_storage_binding") == source_binding):
                            raise EncryptionStateError(
                                "legacy Dimension adoption requires confirmation of the selected storage binding from a fresh preview",
                                error_code="legacy-dimension-adoption-confirmation-required",
                                state="legacy", dimension_id=dimension.dimension_id,
                            )
                    else:
                        source_dimension = dimension
                    recipients = _migration_recovery_recipients(args) if material is None else []
                    active_journal = journal is not None and journal.get("status") in {
                        "planned", "running", "interrupted", "ready-to-commit", "cutover-published",
                    }
                    if active_journal:
                        _validate_journal_identity(
                            journal, catalog, backend, source_dimension, backend, dimension,
                            catalog.encryption_domain_id,
                            material.encryption_domain_id if material else dimension.encryption_domain_id,
                            None, material.key_generation if material else 1, catalog_etag,
                        )
                        _validate_journal_mapping_set(catalog, journal)
                    # The operations planner persists its journal. Build only a
                    # preview and check disk here, before destination enrollment.
                    plan = _new_journal(
                        catalog, backend, backend, source_dimension, dimension,
                        catalog.encryption_domain_id,
                        material.encryption_domain_id if material else dimension.encryption_domain_id,
                        None, material.key_generation if material else 1, None,
                        source_catalog_etag=catalog_etag,
                        journal_exists=journal is not None,
                        source_storage_binding=source_binding,
                    )
                    instance.mkdir(parents=True, exist_ok=True, mode=0o700)
                    if shutil.disk_usage(instance).free < plan["temporary_disk_bytes"]:
                        raise EncryptionStateError(
                            "insufficient temporary disk for encryption migration",
                            error_code="encryption-migration-insufficient-disk",
                            state="legacy",
                            dimension_id=dimension.dimension_id,
                        )
                    if args.encryption_command == "migrate":
                        if active_journal:
                            plan = dict(journal)
                        return {
                            "ok": True, **plan, "journal_status": plan["status"],
                            "journal_exists": journal is not None,
                            "source_catalog_etag": catalog_etag,
                            "dimension_adoption_required": adoption,
                            **({"source_binding_verification": "authenticated-selected-catalog-read"} if adoption else {}),
                            "read_only": True, "requires_confirmation": True,
                        }
                    if material is None:
                        def resolve_destination(identity_path):
                            return ensure_minio_domain(
                                dimension, backend, recovery_recipients=recipients,
                                identity_path=identity_path, preserve_identity_path=True,
                                allow_legacy_migration=True,
                            )
                        material = stack.enter_context(_scoped_encryption_material(instance, resolve_destination))
                    if journal is not None and journal.get("status") in {"cancelled", "conflict", "failed"}:
                        plan_encryption_migration(
                            catalog, backend, backend,
                            source_dimension=source_dimension, destination_dimension=dimension,
                            source_domain_id=catalog.encryption_domain_id,
                            destination_material=material, source_catalog_etag=catalog_etag,
                            source_storage_binding=source_binding,
                        )
                    elif active_journal and journal.get("status") == "ready-to-commit":
                        # Destination-only recovery returned no committed catalog;
                        # the validated legacy catalog still owns the bucket.
                        # Retain verified mappings and retry publication on resume.
                        _safe_journal_update(backend, journal, _journal_etag, "interrupted")
                    return migrate_encryption(
                        instance,
                        catalog,
                        source_backend=backend,
                        destination_backend=backend,
                        source_dimension=source_dimension,
                        destination_dimension=dimension,
                        source_identity=source_identity,
                        source_material=None,
                        destination_material=material,
                        source_catalog_etag=catalog_etag,
                        destination_catalog_etag=catalog_etag,
                        resume=True,
                        source_storage_binding=source_binding,
                    )
        raise EncryptionStateError(
            "encryption migration actions are handled by the migration workflow",
            error_code="encryption-migration-not-implemented",
            state="legacy",
            dimension_id=dimension.dimension_id,
        )
    if args.command == "auth":
        if args.auth_command == "start":
            started = start_oauth_session() if args.purpose == "r2" else start_oauth_session(args.purpose)
            return {"ok": True, **started}
        if args.auth_command == "poll":
            kwargs = {"dimension_id": args.dimension}
            if args.purpose is not None:
                kwargs["purpose"] = args.purpose
            if getattr(args, "legacy_source_handoff", None) is not None:
                kwargs["legacy_source_handoff"] = args.legacy_source_handoff
            if args.legacy_r2_source:
                kwargs["legacy_r2_source"] = True
            return {"ok": True, **poll_oauth_session(args.session_id, **kwargs)}
        if args.auth_command == "wait":
            kwargs = {
                "timeout": args.timeout,
                "poll_interval": args.poll_interval,
                "dimension_id": args.dimension,
            }
            if args.purpose is not None:
                kwargs["purpose"] = args.purpose
            if args.legacy_source_handoff is not None:
                kwargs["legacy_source_handoff"] = args.legacy_source_handoff
            if args.legacy_r2_source:
                kwargs["legacy_r2_source"] = True
            return {"ok": True, **wait_oauth_session(args.session_id, **kwargs)}
        if args.auth_command == "cancel":
            if args.preserve_runtime_session:
                return {"ok": True, **cancel_oauth_session(args.session_id, preserve_runtime_session=True)}
            return {"ok": True, **cancel_oauth_session(args.session_id)}
        if args.auth_command == "logout":
            return {"ok": True, **logout_runtime_session(args.purpose), "logged_out": True, "dimension_id": args.dimension}
        state = runtime_session_state()
        capabilities = list(runtime_capabilities()) if state == "connected" else []
        return {
            "ok": True,
            "state": state,
            "encryption_state": state,
            "r2_state": r2_session_state(),
            "r2_room_store_state": r2_room_store_session_state(),
            "capabilities": capabilities,
            "dimension_id": args.dimension,
        }
    if args.command == "provider":
        config = private_config() or {}
        if args.provider_command == "connection":
            action = args.provider_connection_command
            if action == "list":
                return {"ok": True, "connections": [_connection_metadata(key, value) for key, value in connection_configs(config).items()]}
            config = persisted_config() or {}
            if action == "create":
                payload = json.load(sys.stdin)
                if args.path_style and args.virtual_host_style:
                    raise ValueError("choose one S3 addressing style")
                if not isinstance(payload, dict) or args.provider not in {"minio", "s3"}:
                    raise ValueError("provider connection create supports MinIO and S3 JSON credentials")
                endpoint = args.endpoint or payload.get("endpoint") or (default_s3_endpoint(args.region or payload.get("region")) if args.provider == "s3" else None)
                if not endpoint:
                    raise ValueError("MinIO connection requires an HTTPS endpoint")
                connection_id = args.connection_id or (
                    f"s3-{uuid.uuid4().hex}" if args.provider == "s3" else _minio_connection_id(endpoint)
                )
                profile = args.credential_profile or f"josh-room-{connection_id}"
                credentials = _connection_credentials(payload)
                records = dict(config.get("connections", {}))
                if args.provider == "s3" and connection_id in records:
                    raise ValueError("S3 connection already exists; choose update or reconnect")
                connection = {
                    "display_name": payload.get("display_name", "Amazon S3" if args.provider == "s3" else "MinIO"),
                    "provider": args.provider,
                    "endpoint": endpoint,
                    "credential_profile": profile,
                    **({"region": args.region or payload.get("region")} if args.provider == "s3" else {"region": args.region or payload.get("region", "us-east-1")}),
                    **({"path_style": True} if args.path_style else {}),
                }
                if args.provider == "s3" and not connection["region"]:
                    raise ValueError("S3 connection setup requires an explicit region")
                connection_configs({"connections": {connection_id: connection}})
                _store_credentials(profile, credentials)
                config["connections"] = {**records, connection_id: connection}
                save_private_config(config)
                return {"ok": True, "connection": {"id": connection_id, **connection}, "stored": True}
            connection = connection_configs(config).get(args.connection)
            if connection is None:
                raise ValueError(f"connection {args.connection} is missing")
            if action == "disconnect":
                records = dict(config.get("connections", {}))
                records[connection.connection_id] = {**connection.to_private(), "auth_state": "disconnected"}
                config["connections"] = records
                save_private_config(config)
                return {"ok": True, "connection": connection.connection_id, "disconnected": True}
            payload = json.load(sys.stdin)
            if args.path_style and args.virtual_host_style:
                raise ValueError("choose one S3 addressing style")
            credentials = _connection_credentials(payload)
            endpoint = args.endpoint or connection.endpoint
            profile = args.credential_profile or connection.credential_profile
            updated = {
                **connection.to_private(),
                "endpoint": endpoint,
                "credential_profile": profile,
                "auth_state": "configured",
                **({"region": args.region} if args.region else {}),
                **({"path_style": args.path_style} if args.path_style or args.virtual_host_style else {}),
            }
            connection_configs({"connections": {connection.connection_id: updated}})
            _store_credentials(profile, credentials)
            records = dict(config.get("connections", {}))
            records[connection.connection_id] = updated
            config["connections"] = records
            save_private_config(config)
            return {"ok": True, "connection": connection.connection_id, "reconnected": action == "reconnect", "updated": action == "update"}
        if args.provider_bucket_command == "list":
            return _bucket_operation(args, config)
        return _bucket_operation(args, config) | ({"accessible": True} if args.provider_bucket_command == "check" else {})
    if args.command == "connections":
        config = private_config() or {}
        if args.connection_command == "list":
            return {
                "ok": True,
                "connections": [
                    {
                        "id": key,
                        "display_name": value.display_name,
                        "provider": value.provider,
                        "endpoint": value.endpoint,
                        "credential_profile": value.credential_profile,
                        "auth_state": value.auth_state,
                    }
                    for key, value in connection_configs(config).items()
                ],
            }
        config = persisted_config() or {}
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("connection setup input must be an object")
        provider = args.provider_option or args.provider or payload.get("provider")
        if args.path_style and args.virtual_host_style:
            raise ValueError("choose one S3 addressing style")
        if provider not in {"minio", "s3"}:
            raise ValueError("connections setup currently supports MinIO and S3")
        connection_id = args.connection_id or payload.get("connection_id") or payload.get("id")
        profile = args.credential_profile or payload.get("credential_profile") or payload.get("profile")
        endpoint = args.endpoint or payload.get("endpoint") or (default_s3_endpoint(args.region or payload.get("region")) if provider == "s3" else None)
        region = args.region or payload.get("region")
        access_key = payload.get("access-key-id", payload.get("access_key_id"))
        secret_key = payload.get("secret-access-key", payload.get("secret_access_key"))
        if not all(isinstance(value, str) and value for value in (connection_id, profile, endpoint, access_key, secret_key)) or (provider == "s3" and not region):
            raise ValueError("connection setup requires id, credential profile, endpoint, S3 region, access key, and secret key")
        records = dict(config.get("connections", {}))
        if connection_id in records:
            raise ValueError(f"connection {connection_id} already exists")
        connection = {
            "display_name": args.display_name or payload.get("display_name") or ("Amazon S3" if provider == "s3" else "MinIO"),
            "provider": provider,
            "endpoint": endpoint,
            "credential_profile": profile,
            "region": region or "us-east-1",
            **({"path_style": args.path_style} if args.path_style or args.virtual_host_style else {}),
        }
        connection_configs({"connections": {connection_id: connection}})
        credential_values = {"access-key-id": access_key, "secret-access-key": secret_key}
        session_token = payload.get("session-token", payload.get("session_token"))
        if session_token:
            credential_values["session-token"] = session_token
        _store_credentials(profile, credential_values)
        config["connections"] = {**records, connection_id: connection}
        save_private_config(config)
        return {"ok": True, "connection": connection_id, "stored": True}
    if args.command == "buckets":
        connection = connection_configs(private_config() or {}).get(args.connection)
        if connection is None:
            raise ValueError(f"connection {args.connection} is missing")
        if connection.provider not in {"minio", "s3"}:
            raise ValueError("bucket operations currently support MinIO and S3 connections only")
        if connection.provider == "s3":
            from . import s3_backend as provider_backend
        else:
            provider_backend = None
        list_buckets = provider_backend.list_buckets if provider_backend else list_minio_buckets
        create_bucket = provider_backend.create_bucket if provider_backend else create_minio_bucket
        check_access = provider_backend.check_bucket_access if provider_backend else check_minio_bucket
        if args.bucket_command == "list":
            return {"ok": True, "connection_id": connection.connection_id, "buckets": list_buckets(connection)}
        if args.bucket_command == "check":
            return {
                "ok": True,
                "connection_id": connection.connection_id,
                "bucket": check_access(connection, args.bucket),
                "accessible": True,
            }
        return {
            "ok": True,
            "connection_id": connection.connection_id,
            "bucket": create_bucket(connection, args.bucket),
            "created": True,
        }
    if args.command == "dimensions":
        config = private_config() or {}
        if args.dimension_command == "list":
            registry = DimensionRegistry(config)
            dimensions = list(registry)
            if args.with_hierarchy:
                if args.dimension:
                    dimensions = [(args.dimension, registry.select(args.dimension))]
                return {
                    "ok": True,
                    "dimensions": [
                        _dimension_hierarchy_with_encryption(instance, dimension)
                        for dimension_id, dimension in dimensions
                    ],
                }
            return {"ok": True, "dimensions": [_dimension_metadata(key, value) for key, value in dimensions]}
        config = persisted_config() or {}
        records = dict(config.get("dimensions", {}))
        current = records.get(args.dimension, {})
        values = {**current}
        for field, key in (("display_name", "display_name"), ("provider", "provider"), ("connection_id", "connection_id"), ("endpoint", "endpoint"), ("bucket", "bucket"), ("credential_profile", "credential_profile"), ("region", "region"), ("catalog_key", "catalog_key")):
            value = getattr(args, field.replace("-", "_"), None)
            if value is not None:
                values[key] = value
        if args.dimension_command == "add" and args.dimension in records:
            if values != current:
                raise ValueError(f"Dimension {args.dimension} already exists")
            DimensionRegistry(config).get(args.dimension)
            return {"ok": True, "dimension": args.dimension, "updated": False}
        records[args.dimension] = values
        DimensionRegistry({**config, "dimensions": records}).get(args.dimension)
        config["dimensions"] = records
        save_private_config(config)
        return {"ok": True, "dimension": args.dimension, "updated": True}
    if args.command == "status":
        if getattr(args, "catalog_children", False):
            from .composition_updates import catalog_workspace_status

            result = catalog_workspace_status(args.workspace)
        else:
            result = {"ok": True, **local_status(args.workspace)}
        if getattr(args, "include_context", False):
            return {"format_version": 1, **result, "context": context_status(args.workspace)}
        return result
    if args.command == "workspace-check":
        from .workspace_report import workspace_report
        return workspace_report(args.workspace)
    if args.command in {"link", "repair"}:
        from .workspace_state import read_workspace_marker
        marker = None
        marker_path = Path(args.workspace) / ".josh-room.json"
        if marker_path.is_file():
            try:
                marker = read_workspace_marker(args.workspace)
            except ValueError:
                if not all((args.project, args.snapshot, args.dimension)):
                    raise
        selected = _effective_dimension(args)
        selected_dimension = args.dimension or (marker or {}).get("dimension_id") or (selected.dimension_id if selected else None)
        backend = _backend(args.backend, instance, selected_dimension)
        catalog = load_catalog(instance, backend)
        project_id = args.project or (marker or {}).get("project_id")
        snapshot_id = args.snapshot or (marker or {}).get("snapshot_id")
        dimension_id = selected_dimension or catalog.dimension_id
        if not project_id or not snapshot_id or not dimension_id:
            raise ValueError("Link and Repair require project, snapshot, and Dimension evidence")
        snapshot = catalog.resolve_snapshot(project_id, snapshot_id)
        object_evidence = {
            "project_id": project_id,
            "snapshot_id": snapshot["snapshot_id"],
            "object_key": snapshot["object_key"],
            "ciphertext_sha256": snapshot["ciphertext_sha256"],
            "ciphertext_size": snapshot["ciphertext_size"],
        }
        if backend:
            backend.verify_object(object_evidence["object_key"], object_evidence["ciphertext_sha256"], object_evidence["ciphertext_size"])
        else:
            ImmutableLocalStore(instance).verify(object_evidence["object_key"], object_evidence["ciphertext_sha256"], object_evidence["ciphertext_size"])
        if args.command == "link":
            return link_workspace(
                args.workspace,
                catalog,
                object_evidence,
                project_id=project_id,
                snapshot_id=snapshot_id,
                dimension_id=dimension_id,
                verified_workspace_fingerprint=args.workspace_fingerprint,
            )
        return repair_workspace(
            args.workspace,
            catalog,
            object_evidence,
            project_id=project_id,
            snapshot_id=snapshot_id,
            dimension_id=dimension_id,
        )
    if args.command == "doctor":
        selected = _effective_dimension(args)
        return _doctor(instance, args.backend, args.ide, dimension=selected.dimension_id if selected else None)
    if args.command == "projects":
        backend = _backend_for_args(args, instance)
        projects = list_projects(instance, backend)
        dimension_id = getattr(getattr(backend, "config", None), "dimension_id", None) or getattr(args, "dimension", None) or ("local" if backend is None else None)
        return {"ok": True, "dimension_id": dimension_id, "projects": [{"id": project_id, "display_name": name} for project_id, name in projects]}
    if args.command == "rooms":
        dimension = _effective_dimension(args)
        if dimension is not None and dimension.provider in {"minio", "s3", "r2"}:
            backend = _backend_for_args(args, instance)
            catalog = load_catalog(instance, backend)
            project = catalog.body["projects"].get(args.project)
            _assert_delete_inventory(catalog, project, args)
            if project and any(
                snapshot_payload_kind(record) == "room-store-v1"
                for record in project.get("snapshots", {}).values()
            ):
                identities = [(args.project, snapshot_id) for snapshot_id in project["snapshots"]]
                with _open_room_store_context(
                    args, instance, project_id=args.project, writable=True
                ) as context:
                    pending = remove_logical_catalog_records(context, identities, expected_revision=args.expected_revision, expected_snapshots=[value for value in args.expected_snapshots.split(",") if value] if args.expected_snapshots is not None else None)
                with _open_room_store_context(args, instance) as fresh:
                    return complete_logical_catalog_removal(fresh, pending)
        recipients = _recipients()
        if len(recipients) < 2:
            raise ValueError("room removal requires two age recipients")
        identity = os.environ.get("JOSH_ROOM_IDENTITY")
        if not identity:
            raise ValueError("room removal requires an age identity")
        return {
            "ok": True,
            **remove_room(instance, args.project, Path(identity), recipients, _backend_for_args(args, instance), expected_revision=args.expected_revision, expected_snapshots=[value for value in args.expected_snapshots.split(",") if value] if args.expected_snapshots is not None else None),
        }
    if args.command == "snapshots":
        if args.snapshots_command == "remove":
            dimension = _effective_dimension(args)
            if dimension is not None and dimension.provider in {"minio", "s3", "r2"}:
                backend = _backend_for_args(args, instance)
                catalog = load_catalog(instance, backend)
                _assert_delete_inventory(catalog, catalog.body["projects"].get(args.project), args)
                record = catalog.resolve_snapshot(args.project, args.snapshot)
                if snapshot_payload_kind(record) == "room-store-v1":
                    identity = (args.project, record["snapshot_id"])
                    with _open_room_store_context(
                        args,
                        instance,
                        project_id=args.project,
                        snapshot_id=args.snapshot,
                        writable=True,
                    ) as context:
                        pending = remove_logical_catalog_records(context, [identity], expected_revision=args.expected_revision, expected_snapshots=[value for value in args.expected_snapshots.split(",") if value] if args.expected_snapshots is not None else None)
                    with _open_room_store_context(args, instance) as fresh:
                        return complete_logical_catalog_removal(fresh, pending)
            recipients = _recipients()
            identity = os.environ.get("JOSH_ROOM_IDENTITY")
            if len(recipients) < 2 or not identity:
                raise ValueError("snapshot removal requires an age identity and two recipients")
            return {
                "ok": True,
                **remove_snapshot(
                    instance,
                    args.project,
                    args.snapshot,
                    Path(identity),
                    recipients,
                    _backend_for_args(args, instance),
                    expected_revision=args.expected_revision,
                    expected_snapshots=[value for value in args.expected_snapshots.split(",") if value] if args.expected_snapshots is not None else None,
                ),
            }
        backend = _backend_for_args(args, instance)
        catalog = load_catalog(instance, backend)
        project = catalog.body["projects"].get(args.project)
        if not project:
            raise ValueError("project is not present in the encrypted catalog")
        dimension_id = catalog.dimension_id or getattr(getattr(backend, "config", None), "dimension_id", None) or getattr(args, "dimension", None) or ("local" if backend is None else None)
        return {"ok": True, "dimension_id": dimension_id, "revision": catalog.body["revision"], "project": args.project, "latest": project["latest"], "snapshots": list(project["snapshots"].values())}
    if args.command == "snapshot":
        if args.snapshot_command == "export-homebrew":
            if args.snapshot == "latest":
                raise ValueError("Homebrew component export requires an immutable snapshot identity")
            from .room_store_export import materialize_components
            with _open_room_store_context(args, instance, project_id=args.project, snapshot_id=args.snapshot) as context:
                if context.selected_descriptor is None:
                    raise ValueError("selected logical snapshot is unavailable")
                with materialize_components(context.selected_descriptor, context.store, context.private_dir) as material:
                    if material.brew_archive is None:
                        raise ValueError("selected snapshot has no Homebrew recovery component")
                    from .homebrew_prefix import export_archive

                    return export_archive(material.brew_archive, args.output)
        if args.snapshot_command in {"inspect", "export", "serve", "extract"}:
            jat_root = _jat_root()
            namespace = getattr(args, 'namespace', None)
            with ExitStack() as stack:
                if namespace:
                    from .composition_lifecycle import provider_runtime
                    from .composition_updates import open_catalog_snapshot

                    dimension = _effective_dimension(args)
                    if dimension is None or dimension.provider not in {'r2', 'minio', 's3'}:
                        raise ValueError('Catalog recovery requires an explicit provider Dimension')
                    stack.enter_context(sdk_error_boundary(dimension))
                    authority, factory, private = stack.enter_context(provider_runtime(
                        instance, dimension, getattr(args, '_selected_encryption_material', None), namespace))
                    context = stack.enter_context(open_catalog_snapshot(
                        dimension, namespace, args.project, args.snapshot, authority, factory, private))
                else:
                    context = stack.enter_context(_open_room_store_context(
                        args, instance, project_id=args.project, snapshot_id=args.snapshot))
                if context.selected_record is None or context.selected_descriptor is None:
                    raise ValueError("selected recovery point is not a native logical JAT")
                if args.snapshot_command == "inspect":
                    if namespace:
                        from .room_store_lifecycle import inspect_catalog_room_store

                        return {"ok": True, **inspect_catalog_room_store(context)}
                    return {"ok": True, **inspect_logical_jat(context.selected_record, context.selected_descriptor)}
                if args.snapshot_command == "export":
                    return export_logical_jat(
                        context,
                        jat_root=jat_root,
                        output=args.output,
                        **({"include_agent_recovery": False} if namespace else {}),
                    )
                if args.snapshot_command == "serve":
                    return serve_logical_jat(context, jat_root=jat_root, mode=args.mode, **_serve_options(args))
                return extract_logical_jat(
                    context,
                    args.reference,
                    args.destination,
                    jat_root=jat_root,
                )
        if args.snapshot_command == "copy":
            config = private_config() or {}
            registry = DimensionRegistry(config)
            recipients = _recipients()
            source_project = args.project
            source_snapshot = args.snapshot
            source_dimension = args.source_dimension
            if args.source_folder:
                if args.project or args.source_dimension or args.snapshot != "latest":
                    raise ValueError("source-folder cannot be combined with source project or dimension")
                folder_status = local_status(args.source_folder)
                if not folder_status.get("ok") or folder_status.get("state") != "clean" or not folder_status.get("dimension_id"):
                    raise ValueError("source folder must have a clean saved v2 workspace marker")
                source_project = folder_status["project_id"]
                source_snapshot = folder_status["snapshot_id"]
                source_dimension = folder_status["dimension_id"]
            elif not source_project or not source_dimension:
                raise ValueError("source project and source dimension are required unless --source-folder is used")
            source_dimension_config = registry.select(source_dimension)
            destination_dimension_config = registry.select(args.destination_dimension)
            source_backend = _backend(source_dimension_config.provider, instance, source_dimension)
            destination_backend = _backend(destination_dimension_config.provider, instance, args.destination_dimension)
            identity = _identity() if "r2" in {source_dimension_config.provider, destination_dimension_config.provider} else None
            with ExitStack() as stack:
                source_material = None
                destination_material = None
                if source_dimension_config.provider in {"minio", "s3"}:
                    source_material = stack.enter_context(_scoped_encryption_material(
                        instance,
                        lambda identity_path: resolve_encryption_material(
                            source_dimension_config,
                            source_backend,
                            allow_initialize=False,
                            identity_path=identity_path,
                            preserve_identity_path=True,
                        ),
                    ))
                if destination_dimension_config.provider in {"minio", "s3"}:
                    destination_material = stack.enter_context(_scoped_encryption_material(
                        instance,
                        lambda identity_path: resolve_encryption_material(
                            destination_dimension_config,
                            destination_backend,
                            allow_initialize=False,
                            identity_path=identity_path,
                            preserve_identity_path=True,
                        ),
                    ))
                source_identity = source_material.identity if source_material is not None else identity
                destination_identity = destination_material.identity if destination_material is not None else identity
                if source_identity is None or destination_identity is None:
                    raise ValueError("copy requires source and destination encryption identities")
                source_catalog, _source_etag = _read_remote_catalog(
                    source_backend, source_identity, instance,
                    source_dimension_config.dimension_id,
                    getattr(source_material, "encryption_domain_id", None),
                )
                destination_catalog, destination_etag = _read_remote_catalog(
                    destination_backend, destination_identity, instance,
                    destination_dimension_config.dimension_id,
                    getattr(destination_material, "encryption_domain_id", None),
                )
                try:
                    source_record = source_catalog.resolve_snapshot(source_project, source_snapshot)
                except (KeyError, ValueError):
                    source_record = None
                if source_record is not None and snapshot_payload_kind(source_record) == "room-store-v1":
                    display_name = _room_identity(args.destination_project)[1]
                    with ExitStack() as contexts:
                        source_context = contexts.enter_context(_open_room_store_context(
                            args,
                            instance,
                            project_id=source_project,
                            snapshot_id=source_snapshot,
                            dimension_id=source_dimension_config.dimension_id,
                            material=source_material,
                        ))
                        destination_context = contexts.enter_context(_open_room_store_context(
                            args,
                            instance,
                            project_id=args.destination_project,
                            dimension_id=destination_dimension_config.dimension_id,
                            material=destination_material,
                            writable=True,
                        ))
                        if source_dimension_config.dimension_id == destination_dimension_config.dimension_id:
                            return copy_logical_jat_as_new(
                                source_context,
                                destination_context,
                                args.destination_project,
                                display_name,
                            )
                        return copy_logical_jat_to_dimension(
                            source_context,
                            destination_context,
                            args.destination_project,
                            display_name,
                        )
                return copy_snapshot_stream(
                    instance, source_catalog, destination_catalog, source_backend, destination_backend,
                    source_project, args.destination_project, source_snapshot,
                    _material_recipients(destination_material, recipients),
                    destination_etag=destination_etag,
                    source_domain_id=getattr(source_material, "encryption_domain_id", None) or source_catalog.encryption_domain_id,
                    destination_domain_id=getattr(destination_material, "encryption_domain_id", None) or destination_catalog.encryption_domain_id,
                    source_key_generation=getattr(source_material, "key_generation", None),
                    destination_key_generation=getattr(destination_material, "key_generation", None),
                    source_identity=source_identity,
                    destination_material=destination_material,
                    source_material=source_material,
                )
        project_id, display_name = _room_identity(args.project)
        source = args.source or Path.cwd()
        dimension = _effective_dimension(args)
        selected_material = getattr(args, "_selected_encryption_material", None)
        if dimension is not None and dimension.provider in {"minio", "s3", "r2"}:
            if dimension.provider in {"minio", "s3"} and selected_material is None:
                raise ValueError("selected MinIO encryption material is required for native Save")
            if args.snapshot_command == "agent-save-status":
                from .native_agent_save import status as agent_save_status
                return agent_save_status(instance, dimension, selected_material, project_id, source)
            components = _native_component_inputs(args, source)
            capture_options = _native_capture_options(args)
            if args.snapshot_command == "preview":
                result = preview_room_store(
                    instance,
                    dimension,
                    project_id,
                    source,
                    selected_material,
                    components=components,
                    **capture_options,
                )
                if not capture_options.get("component_selection") and (Path(source) / "robot.yaml").is_file():
                    result["rcc_capture_pending"] = True
                if result.get("agent_plan") is not None:
                    result["project_id"] = project_id
                return result
            return save_room_store(
                instance,
                dimension,
                project_id,
                source,
                selected_material,
                components=components,
                display_name=display_name,
                confirmation_token=getattr(args, "confirm_deletion", None),
                preflight_scan=getattr(args, "_local_workspace_evidence", None),
                component_plan_token=getattr(args, "component_plan_token", None),
                rcc_runtime=(
                    os.environ.get("JOSH_ROOM_RCC_EXE")
                    if os.environ.get("JOSH_ROOM_EXTENSION_MODE") == "1"
                    and (source / "robot.yaml").is_file()
                    else None
                ),
                **capture_options,
                **({"jat_root": _jat_root()} if capture_options else {}),
            )
        if args.snapshot_command == "agent-save-status":
            raise ValueError("agent Save status requires a native Room Store Dimension")
        if any(
            getattr(args, name, None) is not None
            for name in ("agent_selection", "agent_plan")
        ):
            raise ValueError("agent history Save requires a native Room Store backend")
        if getattr(args, "component_selection", None) is not None:
            raise ValueError("explicit component selection requires a native Room Store backend")
        if args.snapshot_command == "preview":
            raise ValueError("snapshot preview is available for native Room Store saves")
        recipients = _recipients()
        jat_root = _jat_root()
        if len(recipients) < 2 or len(set(recipients)) < 2:
            raise ValueError("snapshot create requires encryption authorization with two age recipients")
        return {
            "ok": True,
            **create_snapshot(
                instance,
                project_id,
                source,
                jat_root,
                recipients,
                _backend_for_args(args, instance),
                display_name=display_name,
                images=args.images,
                all_images=args.all_images,
            ),
        }
    if args.command == "hydrate":
        return hydrate_command(args, instance)
    if args.command == "enter":
        path = getattr(args, "path", None)
        if args.ide == "nvim":
            if sys.platform != "linux" or getattr(args, "json", False) or not os.isatty(0) or not os.isatty(1):
                raise ValueError("On-demand editing requires a Linux terminal")
            if not args.project:
                raise ValueError("On-demand editing requires a Room ID")
            from .instant_edit import (
                edit_from_snapshot,
                editor_executable,
                open_published_edit,
                run_instant_edit,
            )

            executable = editor_executable()
            dimension = _effective_dimension(args)
            if dimension is not None and dimension.provider in {"minio", "s3"}:
                with open_published_edit(instance, dimension, args.project, args.snapshot) as edit:
                    return run_instant_edit(edit, executable, path)
            with _open_room_store_context(args, instance, project_id=args.project, snapshot_id=args.snapshot, anonymous_password=True) as context:
                return run_instant_edit(edit_from_snapshot(context), executable, path)
        if path is not None:
            raise ValueError("--path requires --ide nvim")
        backend = _backend_for_args(args, instance)
        project = args.project or choose_project(instance, backend)
        destination = _workspace_root() / project
        result = hydrate_command(
            argparse.Namespace(
                project=project,
                snapshot=args.snapshot,
                destination=destination,
                ide=args.ide,
                backend=args.backend,
                dimension=getattr(args, "dimension", None),
                _selected_encryption_material=getattr(args, "_selected_encryption_material", None),
            ),
            instance,
            backend,
        )
        if result["ok"] and args.ide != "terminal":
            executable = "code-insiders" if args.ide == "vscode-insiders" else "code"
            if not shutil.which(executable):
                return {"ok": False, "error": f"IDE executable unavailable: {executable}", "hydrated": True}
            resolved = shutil.which(executable)
            _launch_ide(resolved, destination)
            result["launch"] = executable
        return result
    if args.command == "serve":
        identity = os.environ.get("JOSH_ROOM_IDENTITY")
        if not identity:
            raise ValueError("serve requires an age identity")
        return {
            "ok": True,
            **serve_snapshot(
                instance,
                args.project,
                args.snapshot,
                Path(identity),
                _jat_root(),
                _backend_for_args(args, instance),
                **_serve_options(args),
            ),
        }
    if args.command == "recovery":
        from .recovery import run_recovery
        if args.namespace is not None:
            from .composition_authority import namespace_prefix
            from .composition_lifecycle import provider_runtime
            from .recovery import recover_namespace_child

            namespace_prefix(args.namespace)
            dimension = _effective_dimension(args)
            if dimension is None or dimension.provider not in {"minio", "s3", "r2"}:
                raise ValueError("child recovery requires an explicit object-store Dimension")
            material = getattr(args, "_selected_encryption_material", None)
            with sdk_error_boundary(dimension), provider_runtime(
                instance, dimension, material, args.namespace
            ) as (authority, factory, _private):
                return recover_namespace_child(args, dimension, authority, factory)
        if args.expected_domain is not None and args.recovery_command != "observe":
            raise ValueError("a child marker domain requires an explicit namespace")
        if args.snapshot == "latest":
            raise ValueError("historical recovery requires an exact recovery point")
        with _open_room_store_context(args, instance, project_id=args.project,
                                      snapshot_id=args.snapshot) as context:
            if args.recovery_command == "diff" and args.compare_snapshot:
                from .recovery import Recovery
                if args.compare_snapshot == "latest":
                    raise ValueError("comparison requires an exact recovery point")
                with _open_room_store_context(args, instance, project_id=args.project,
                                              snapshot_id=args.compare_snapshot) as other:
                    if (context.selected_record.get("snapshot_id") != args.snapshot
                            or other.selected_record.get("snapshot_id") != args.compare_snapshot):
                        raise ValueError("historical comparison identity mismatch")
                    return Recovery(context).diff(args.path, other=Recovery(other), include_text=args.include_text)
            return run_recovery(context, args)
    if args.command == "room-store":
        if args.room_store_command == "prepare-edit":
            from .instant_edit import edit_from_snapshot

            if args.snapshot == "latest":
                raise ValueError("Preparing Room entry files requires an exact snapshot ID")
            dimension = _effective_dimension(args)
            if dimension is None or dimension.provider not in {"minio", "s3"}:
                raise ValueError("Preparing Room entry files requires a MinIO or S3 Dimension")
            with _open_room_store_context(
                args, instance, project_id=args.project, snapshot_id=args.snapshot, anonymous_password=True,
            ) as context:
                edit = edit_from_snapshot(context)
                paths = tuple(dict.fromkeys(args.path))
                for path in paths:
                    edit.prepare(path)
                return {"ok": True, "snapshot_id": args.snapshot, "prepared_count": len(paths)}
        with _open_room_store_context(args, instance) as context:
            if args.room_store_command == "verify":
                return verify_room_store(
                    context.store,
                    read_data=args.read_data,
                    read_data_subset=args.read_data_subset,
                )
            if args.room_store_command == "optimize":
                return optimize_room_store(context.store, confirmed=args.confirm)
            return reconcile_room_store(context)
    if args.command == "jat":
        jat_root = _jat_root()
        if args.jat_command == "build":
            return {
                "ok": True,
                **run_build(
                    jat_root,
                    args.source,
                    args.output,
                    images=args.images,
                    all_images=args.all_images,
                    images_files=args.images_files,
                    hauler_manifests=args.hauler_manifests,
                    chunk_size=args.chunk_size,
                    exclude_extras=args.exclude_extras,
                    retries=args.retries,
                ),
            }
        if args.jat_command == "restore":
            return {"ok": True, **run_restore(jat_root, args.haul, args.destination)}
        if args.jat_command == "inspect":
            return {"ok": True, **run_inspect(jat_root, args.haul)}
        if args.jat_command == "extract":
            return {"ok": True, **run_extract(jat_root, args.haul, args.reference, args.destination)}
        if args.jat_command == "serve":
            return {"ok": True, **run_serve(jat_root, args.haul, mode=args.mode, **_serve_options(args))}
        if args.jat_command == "export":
            return {"ok": True, **run_export(jat_root, args.haul, args.output)}
        if args.jat_command == "copy":
            return {
                "ok": True,
                **run_copy(
                    jat_root,
                    args.haul,
                    args.to,
                    retries=args.retries,
                    plain_http=args.plain_http,
                    insecure=args.insecure,
                ),
            }
    if args.command == "view":
        from .view.cli_entry import dispatch_view

        return dispatch_view(args)
    if args.command == "setup":
        credentials = json.load(sys.stdin)
        required = {
            "access-key-id",
            "secret-access-key",
            "endpoint",
            "bucket",
            "age-identity",
            "age-recipients",
        }
        if not required.issubset(credentials) or len(credentials["age-recipients"]) < 2:
            raise ValueError("setup input requires R2 credentials, endpoint, bucket, age identity, and two recipients")
        _store_credentials(args.profile, credentials)
        _store_identity(args.age_profile, credentials["age-identity"])
        config = {
            "default_backend": "r2",
            "default_ide": "vscode-insiders",
            "workspace_root": credentials.get("workspace-root", str(Path.home() / "workspaces")),
            "jat_root": credentials.get("jat-root", str(Path.home() / ".local/share/josh-room/josh-all-the-things")),
            "age_identity_profile": args.age_profile,
            "age_recipients": credentials["age-recipients"],
            "r2": {
                "endpoint": credentials["endpoint"],
                "bucket": credentials["bucket"],
                "region": credentials.get("region", "auto"),
                "credential_profile": args.profile,
                "catalog_key": "catalog.jroom.age",
                "temporary_credentials": True,
            },
        }
        save_private_config(config)
        return {"ok": True, "profile": args.profile, "age_profile": args.age_profile, "stored": True}
    if args.command == "device":
        action = args.device_command
        if action == "inspect":
            return _device.inspect(profile=args.profile)
        if action == "doctor":
            return _device.doctor()
        if action == "remove-local":
            return _device.remove_local(profile=args.profile)
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("device input must be a JSON object on stdin")
        if action in {"setup", "enroll"}:
            profile = args.profile or payload.get("profile")
            credential_profile = args.credential_profile or payload.get("credential-profile") or payload.get("credential_profile") or payload.get("r2-credential-profile")
            recipients = payload.get("age-recipients", payload.get("recipients"))
            if not profile or not credential_profile or recipients is None:
                raise ValueError("device enrollment input requires profile, credential profile, and recipients")
            raw_credentials = payload.get("credentials", payload)
            if not isinstance(raw_credentials, dict):
                raise ValueError("device credentials are invalid")
            credentials = {
                field: raw_credentials[field]
                for field in ("access-key-id", "secret-access-key", "session-token")
                if field in raw_credentials
            }
            return _device.enroll(
                profile=profile,
                credential_profile=credential_profile,
                recipients=recipients,
                credentials=credentials,
                age_identity=payload.get("age-identity"),
                age_profile=args.age_profile or payload.get("age-profile") or payload.get("age_profile"),
                recovery_identity=payload.get("recovery-identity") or payload.get("recovery_identity"),
                recovery_profile=args.recovery_profile or payload.get("recovery-profile") or payload.get("recovery_profile"),
                device_id=args.device_id or payload.get("device-id") or payload.get("device_id"),
                issued_at=payload.get("issued-at") or payload.get("issued_at"),
            )
        if action == "rotate-new-writes":
            recipients = payload.get("age-recipients", payload.get("recipients"))
            if recipients is None:
                raise ValueError("rotation input requires recipients")
            return _device.rotate_new_writes(
                profile=args.profile,
                recipients=recipients,
                credential_profile=args.credential_profile or payload.get("credential-profile") or payload.get("credential_profile"),
            )
        raise ValueError("unsupported device action")
    raise ValueError("unsupported command")


def _connection_metadata(connection_id, connection):
    return {
        "id": connection_id,
        "display_name": connection.display_name,
        "provider": connection.provider,
        "endpoint": connection.endpoint,
        "credential_profile": connection.credential_profile,
        "region": connection.region,
        "path_style": connection.option("path_style", False),
        "auth_state": connection.auth_state,
    }


def _dimension_metadata(dimension_id, dimension):
    result = {
        "id": dimension_id,
        "display_name": dimension.display_name,
        "provider": dimension.provider,
        "connection_id": dimension.connection_id,
        "bucket": dimension.bucket,
        "endpoint": dimension.endpoint,
    }
    if dimension.encryption_domain_id is not None:
        result["encryption_domain_id"] = dimension.encryption_domain_id
    return result


def _room_file_choices(instance):
    from .instant_edit import EditError, room_file_hierarchy

    dimensions = []
    unavailable = False
    for _, dimension in DimensionRegistry(private_config() or {}):
        if dimension.provider not in {"minio", "s3"}:
            continue
        try:
            hierarchy = room_file_hierarchy(instance, dimension)
        except (BotoCoreError, ClientError, OSError, RuntimeError, ValueError):
            unavailable = True
            continue
        for room in hierarchy["rooms"]:
            room["jats"] = [row for row in room["jats"] if row.get("snapshot_id") == room["latest"]]
        dimensions.append(hierarchy)
    if unavailable and not dimensions:
        raise EditError("Room file choices are unavailable")
    return {"ok": True, "dimensions": dimensions, "offer_synthetic_r2": False, "partial": unavailable}


def _room_file_session(instance, stream, *, foreground=False):
    """Bounded picker and optional one-shot commit. Recheck authority on every operation."""
    from io import BytesIO

    from .instant_edit import EditError, managed_edit

    binding = None
    opened_file = None
    commit_attempted = False
    sent_choices = False
    opened = False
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
                result = _room_file_choices(instance)
                sent_choices = True
            elif (
                action in {"list", "open"} and (sent_choices or foreground) and not opened
                or action == "commit" and opened_file and not commit_attempted
            ):
                if action == "commit":
                    commit_attempted = True
                if set(req) != {"action", "project", "dimension", "snapshot", "namespace", "body"}:
                    raise ValueError("Invalid picker request")
                project, dim, snapshot, namespace = (req[k] for k in ("project", "dimension", "snapshot", "namespace"))
                if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in (project, dim, snapshot)):
                    raise ValueError("Invalid picker binding")
                if namespace is not None and (not isinstance(namespace, str) or len(namespace) != 32):
                    raise ValueError("Invalid picker namespace")
                if binding is not None and binding != (project, dim, snapshot, namespace):
                    raise EditError("Room file selection changed its recovery point")
                dimension = DimensionRegistry(private_config() or {}).select(dim)
                body = req["body"]
                if action == "commit" and (body["path"], body["version"], dimension) != opened_file:
                    raise EditError("Room draft differs from the opened file or Dimension")
                result = managed_edit(instance, dimension, project, snapshot, action,
                                      BytesIO(json.dumps(body).encode()), namespace=namespace)
                binding = (project, dim, result["snapshot_id"], namespace)
                if action == "open":
                    opened = True
                    if foreground:
                        opened_file = (body["path"], result["version"], dimension)
            else:
                raise EditError("This picker only opens one Room file")
        except EditError as error:
            result = {"ok": False, "error": str(error)}
        except (BotoCoreError, ClientError, IndexError, KeyError, OSError, RuntimeError, ValueError, TypeError,
                subprocess.SubprocessError):
            result = {"ok": False, "error": "Room edit could not be verified"}
        response = json.dumps(result)
        if len(response) >= 3 * 1024 * 1024:
            response = '{"ok":false,"error":"Room edit response exceeded the size limit"}'
        print(response, flush=True)
        if commit_attempted:
            return 0
    return 2


def _dimension_hierarchy(instance, dimension, backend):
    catalog = load_catalog(instance, backend)
    if catalog.dimension_id is not None and catalog.dimension_id != dimension.dimension_id:
        raise ValueError(f"catalog Dimension mismatch: expected {dimension.dimension_id}, received {catalog.dimension_id}")
    rooms = []
    for project_id, project in catalog.body["projects"].items():
        rooms.append({
            "id": project_id,
            "display_name": project["display_name"],
            "latest": project["latest"],
            "jats": list(project["snapshots"].values()),
        })
    return {**_dimension_metadata(dimension.dimension_id, dimension), "rooms": rooms}


def _dimension_hierarchy_with_encryption(instance, dimension):
    from .composition_discovery import discover_catalogs

    with sdk_error_boundary(dimension):
        backend = _backend(dimension.provider, instance, dimension.dimension_id)
        if dimension.provider not in {"minio", "s3"}:
            result = _dimension_hierarchy(instance, dimension, backend)
            if dimension.provider == "r2" and hasattr(backend, "client"):
                from .room_store_bridge import _resolve_material

                try:
                    material, _session = _resolve_material(dimension, None, None, allow_initialize=False)
                    result.update(discover_catalogs(backend, dimension, material))
                except (BotoCoreError, ClientError, OSError, RuntimeError, ValueError):
                    result["catalog_discovery_partial"] = True
            return result
        def resolve_selected(identity_path):
            return resolve_encryption_material(
                dimension,
                backend,
                allow_initialize=False,
                identity_path=identity_path,
                preserve_identity_path=True,
            )

        with _scoped_encryption_material(instance, resolve_selected) as material:
            if material is None or not hasattr(backend, "read_catalog"):
                return _dimension_hierarchy(instance, dimension, backend)
            state = encryption_status(dimension, backend)
            with _encryption_material_environment(material):
                result = _dimension_hierarchy(instance, dimension, backend)
            if hasattr(backend, "client"):
                result.update(discover_catalogs(backend, dimension, material))
            result.update({
                "encryption_state": state["state"],
                "encryption_domain_id": material.encryption_domain_id,
                "key_generation": material.key_generation,
            })
            return result


def _connection_credentials(payload):
    if not isinstance(payload, dict):
        raise TypeError("connection credentials input must be an object")
    access_key = payload.get("access-key-id", payload.get("access_key_id"))
    secret_key = payload.get("secret-access-key", payload.get("secret_access_key"))
    if not all(isinstance(value, str) and value for value in (access_key, secret_key)):
        raise ValueError("connection input requires access key and secret key")
    credentials = {"access-key-id": access_key, "secret-access-key": secret_key}
    session_token = payload.get("session-token", payload.get("session_token"))
    if session_token is not None:
        if not isinstance(session_token, str) or not session_token:
            raise ValueError("connection session token must be a non-empty string")
        credentials["session-token"] = session_token
    return credentials


def _minio_connection_id(endpoint, provider="minio"):
    slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"^https?://", "", endpoint.lower())).strip("-")
    return f"{provider}-{slug or 'connection'}"


def hydrate_command(args, instance: Path, backend=None) -> dict:
    identity = os.environ.get("JOSH_ROOM_IDENTITY")
    if backend is None:
        backend = _backend_for_args(args, instance)
    selected_material = getattr(args, "_selected_encryption_material", None)
    dimension = _effective_dimension(args)
    if dimension is not None and dimension.provider in {"minio", "s3", "r2"}:
        if dimension.provider in {"minio", "s3"} and selected_material is None:
            raise ValueError("selected MinIO encryption material is required to Enter this Dimension")
        catalog = load_catalog(instance, backend)
        record = catalog.resolve_snapshot(args.project, args.snapshot)
        payload_kind = snapshot_payload_kind(record)
        if payload_kind == "room-store-v1":
            jat_root = _jat_root()
            return {
                "ok": True,
                **hydrate_room_store(
                    instance,
                    dimension,
                    args.project,
                    args.destination,
                    selected_material,
                    snapshot_id=args.snapshot,
                    jat_root=jat_root,
                ),
            }
    jat_root = _jat_root()
    if not identity:
        raise ValueError("hydrate requires JOSH_ROOM_IDENTITY and JOSH_ROOM_JAT_ROOT")
    return {
        "ok": True,
        **hydrate(
            instance,
            args.project,
            args.destination,
            Path(identity),
            jat_root,
            backend,
            snapshot_id=args.snapshot,
        ),
    }


def _local_save_preflight(args, instance: Path) -> dict | None:
    if args.command == "snapshot" and args.snapshot_command == "agent-save-status":
        from .native_agent_save import admission_preflight

        dimension = _effective_dimension(args)
        if dimension is not None:
            room, _display_name = _room_identity(args.project)
            return admission_preflight(dimension, room, args.source or Path.cwd())
    if getattr(args, "agent_selection", None) is not None:
        return None
    if args.command != "snapshot" or args.snapshot_command != "create":
        return None
    from .local_save_receipt import invalidate, read_noop

    source = args.source or Path.cwd()
    if getattr(args, "editor_dirty", False):
        invalidate(instance, source)
        return None
    try:
        dimension = _effective_dimension(args)
        if dimension is None or dimension.provider not in {"minio", "s3"}:
            return None
        if _native_capture_options(args) or getattr(args, "confirm_deletion", None):
            invalidate(instance, source)
            return None
        project_id, _display_name = _room_identity(args.project)
        scan_sink = {}
        result = read_noop(instance, source, dimension, project_id, scan_sink=scan_sink)
        args._local_workspace_evidence = scan_sink.get("workspace_evidence")
        if result is None:
            invalidate(instance, source)
        return result
    except (OSError, RuntimeError, TypeError, ValueError):
        invalidate(instance, source)
        return None


def _native_component_inputs(args, source: Path) -> list:
    return []


def _native_capture_options(args) -> dict:
    images = list(getattr(args, "images", ()) or ())
    all_images = bool(getattr(args, "all_images", False))
    manifests = list(getattr(args, "hauler_manifests", ()) or ())
    files = [(Path(path), name) for path, name in (getattr(args, "hauler_files", ()) or ())]
    if images and all_images:
        raise ValueError("select explicit local images or all local images, not both")
    from .component_selection import selection_request
    request = selection_request(getattr(args, "component_selection", None))
    if getattr(args, "component_plan_token", None) is not None and request is None:
        raise ValueError("a component plan token requires an explicit component selection")
    options = {"component_selection": request} if request is not None else {}
    from .native_agent_save import reviewed_plan
    from .native_agent_save import selection_request as agent_request
    agents = agent_request(getattr(args, "agent_selection", None))
    agent_plan = reviewed_plan(getattr(args, "agent_plan", None), agents)
    if agent_plan is not None and agents is None:
        raise ValueError("agent plan requires explicit agent selection")
    if agents is not None:
        if request is None:
            raise ValueError("agent Save requires explicit workspace component selection")
        if getattr(args, "snapshot_command", None) == "create" and (agent_plan is None or not getattr(args, "component_plan_token", None)):
            raise ValueError("agent Save requires the reviewed plan and approval token")
        if getattr(args, "snapshot_command", None) == "preview" and agent_plan is not None:
            raise ValueError("preview produces an agent plan, not consumes one")
        options["agent_selection"] = agents
        if agent_plan is not None:
            options["agent_plan"] = agent_plan

    if images or all_images or manifests or files:
        options["hauler_selection"] = {"images": images, "all_images": all_images, "manifests": manifests, "files": files}
    homebrew = getattr(args, "brew_archive", None)
    if homebrew is None and request is None:
        configured = (private_config() or {}).get("homebrew_recovery")
        if isinstance(configured, dict) and configured.get("archive"):
            homebrew = Path(configured["archive"])
    installed_prefix = getattr(args, "brew_installed_prefix", None)
    installed_formula = getattr(args, "brew_formula", None)
    if (installed_prefix is None) != (installed_formula is None):
        raise ValueError("installed Homebrew selection requires prefix and formula")
    if installed_prefix is not None:
        if not request or request["components"]["homebrew_recovery"] != "refresh":
            raise ValueError("installed Homebrew capture requires explicit refresh selection")
        options["homebrew_installed"] = {"prefix": installed_prefix, "formula": installed_formula}
    directory = getattr(args, "brew_directory", None)
    if directory is not None:
        if homebrew is not None:
            raise ValueError("select a Homebrew archive or recipe directory")
        options["homebrew_directory"] = directory
    if homebrew is not None:
        options["homebrew_archive"] = homebrew
    if sum(value is not None for value in (homebrew, directory, installed_prefix)) > 1:
        raise ValueError("select only one Homebrew recipe, archive or installed closure input")
    return options


def _backend_for_args(args, instance: Path):
    selected = _effective_dimension(args)
    if not selected:
        return _backend(args.backend, instance)
    configured = private_config() or {}
    named = isinstance(configured.get("dimensions"), dict) and selected.dimension_id in configured["dimensions"]
    if not named and not getattr(args, "dimension", None) and selected.provider == args.backend == selected.dimension_id:
        return _backend(args.backend, instance)
    return _backend(selected.provider, instance, selected.dimension_id)


def _effective_dimension(args):
    config = private_config() or {}
    requested = getattr(args, "dimension", None)
    backend = getattr(args, "backend", "r2")
    registry = DimensionRegistry(config)
    if requested:
        return registry.select(requested)
    marker = _marker_dimension(args)
    if marker:
        return registry.select(marker)
    if backend == "local":
        return None
    if backend != "r2":
        return registry.select(backend)
    if config.get("default_dimension") or config.get("dimensions") or config.get("r2"):
        return registry.select()
    return None


def _backend(name: str, instance: Path, dimension: str | None = None):
    config = private_config() or {}
    if dimension:
        selected = DimensionRegistry(config).select(dimension)
        name = selected.provider
    if name == "local":
        return None
    if name in {"minio", "s3"}:
        if name == "s3":
            from .s3_backend import S3Backend, S3Config
            return S3Backend(S3Config.from_private(config, dimension), receipt_dir=instance / "receipts")
        return MinioBackend(MinioConfig.from_private(config, dimension), receipt_dir=instance / "receipts")
    return R2Backend(R2Config.from_private(config, dimension), receipt_dir=instance / "receipts")


def _configured() -> dict:
    return private_config() or {}


def _instance_root() -> Path:
    explicit = os.environ.get("JOSH_ROOM_INSTANCE")
    if explicit:
        return Path(explicit)
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return state_home / "josh-room"


def _jat_root() -> Path:
    value = os.environ.get("JOSH_ROOM_JAT_ROOT") or _configured().get("jat_root")
    return Path(value) if value else Path.home() / ".local/share/josh-room/josh-all-the-things"


def _selected_device_profile() -> str | None:
    configured = _configured()
    value = os.environ.get("JOSH_ROOM_DEVICE_PROFILE") or configured.get("device_profile")
    return value if isinstance(value, str) and value else None

def _recipients() -> list[str]:
    configured = _configured()
    selected_profile = _selected_device_profile()
    active = _device.active_recipients(profile=selected_profile)
    if active:
        return active
    selected = os.environ.get("JOSH_ROOM_SELECTED_RECIPIENTS")
    if selected:
        return [item for item in selected.split(",") if item]
    environment = [item for item in os.environ.get("JOSH_ROOM_RECIPIENTS", "").split(",") if item]
    return environment or list(configured.get("age_recipients", []))
    environment = [item for item in os.environ.get("JOSH_ROOM_RECIPIENTS", "").split(",") if item]
    return environment or list(_configured().get("age_recipients", []))


def _workspace_root() -> Path:
    value = os.environ.get("JOSH_ROOM_WORKSPACE_ROOT") or _configured().get("workspace_root")
    if value:
        return Path(value)
    current = Path.cwd()
    if current.name == "room":
        return current.parent
    return current


@contextmanager
def _identity_environment():
    existing = os.environ.get("JOSH_ROOM_IDENTITY")
    if existing:
        yield
        return
    selected_profile = _selected_device_profile()
    profile = _device.active_age_profile(profile=selected_profile)
    if not profile and selected_profile is None:
        profile = _configured().get("age_identity_profile")
    if not profile:
        yield
        return
    try:
        identity = lookup_keyring_value(profile, "age-identity")
    except RuntimeError:
        yield
        return
    with tempfile.NamedTemporaryFile(mode="w", prefix="josh-room-age-", delete=False) as handle:
        path = Path(handle.name)
        handle.write(identity)
        handle.write("\n" if not identity.endswith("\n") else "")
    path.chmod(0o600)
    os.environ["JOSH_ROOM_IDENTITY"] = str(path)
    try:
        yield
    finally:
        os.environ.pop("JOSH_ROOM_IDENTITY", None)
        path.unlink(missing_ok=True)


def _check_migration_catalog_etag(args, observed_etag):
    expected = getattr(args, "expected_catalog_etag", None)
    if expected is not None and expected != observed_etag:
        raise EncryptionStateError(
            "source catalog changed since the migration preview; review a fresh plan before confirming",
            error_code="encryption-migration-conflict",
            state="conflict",
            dimension_id=args.dimension,
        )


def _legacy_source_identity_error(args, *, required=False):
    return EncryptionStateError(
        "legacy migration requires --source-identity with the old source age identity"
        if required else "legacy migration source identity is unsafe, invalid, or cannot decrypt the legacy catalog",
        error_code="legacy-source-identity-required" if required else "legacy-source-identity-invalid",
        state="legacy",
        dimension_id=args.dimension,
    )


def _migration_recovery_recipients(args):
    handoff = args.recovery_handoff or os.environ.get("JOSH_ROOM_RECOVERY_HANDOFF")
    recipients = args.recovery_recipients or ([] if handoff else _recipients())
    try:
        recipients = _resolve_recovery_recipients(recipients, handoff)
        for recipient in recipients:
            validate_recipient(recipient, "recovery recipient")
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise EncryptionStateError(
            "migration recovery material is unsafe, invalid, or ambiguous; provide recovery recipients or a separate recovery handoff",
            error_code="encryption-recovery-invalid",
            state="uninitialized",
            dimension_id=args.dimension,
        ) from error
    if not recipients:
        raise EncryptionStateError(
            "MinIO encryption initialization requires public recovery recipients or a separate recovery handoff",
            error_code="encryption-initialization-required",
            state="uninitialized",
            dimension_id=args.dimension,
        )
    return recipients


@contextmanager
def _legacy_migration_identity(args, instance: Path):
    def valid_identity(value):
        if not isinstance(value, str):
            return False
        return _valid_identity("\n".join(
            line.strip() for line in value.splitlines() if line.strip() and not line.lstrip().startswith("#")
        ))

    explicit = getattr(args, "source_identity", None)
    value = str(explicit) if explicit else os.environ.get("JOSH_ROOM_IDENTITY")
    if value:
        path = Path(value)
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024 \
                    or path.stat().st_mode & 0o077 or not valid_identity(path.read_text()):
                raise ValueError
        except (OSError, ValueError) as error:
            raise _legacy_source_identity_error(args) from error
        yield path
        return
    selected_profile = _selected_device_profile()
    profile = _device.active_age_profile(profile=selected_profile)
    if not profile and selected_profile is None:
        profile = (_configured() or {}).get("age_identity_profile")
    if not profile:
        raise _legacy_source_identity_error(args, required=True)
    try:
        identity = lookup_keyring_value(profile, "age-identity")
    except (OSError, RuntimeError, ValueError) as error:
        raise _legacy_source_identity_error(args, required=True) from error
    if not identity:
        raise _legacy_source_identity_error(args, required=True)
    if not valid_identity(identity):
        raise _legacy_source_identity_error(args)
    instance.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".legacy-migration-", dir=instance)
    path = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(identity.rstrip("\n") + "\n")
        path.chmod(0o600)
        yield path
    finally:
        path.unlink(missing_ok=True)


def _doctor(instance: Path, backend_name: str, ide: str, dimension: str | None = None) -> dict:
    checks = []

    def record(name, ok, remediation, detail=None):
        item = {"name": name, "ok": bool(ok)}
        if detail:
            item["detail"] = detail
        if not ok:
            item["remediation"] = remediation
        checks.append(item)

    extension_mode = os.environ.get("JOSH_ROOM_EXTENSION_MODE") == "1"
    if extension_mode:
        managed_rcc = os.environ.get("JOSH_ROOM_RCC_EXE")
        rcc_ok = False
        if managed_rcc:
            try:
                rcc_path = Path(managed_rcc)
                rcc_ok = rcc_path.is_file() and not rcc_path.is_symlink() and os.access(rcc_path, os.X_OK)
            except OSError:
                rcc_ok = False
        record("rcc", rcc_ok, "Reload Josh Room so it can acquire its managed RCC runtime.")
        try:
            managed_age = _managed_executable("age")
        except CryptoError as error:
            record("age", False, "The managed Josh Room controller environment must provide age.", str(error))
        else:
            record("age", True, "The managed Josh Room controller environment must provide age.", str(managed_age))
        jat_ready = False
        jat_error = None
        jat_root = _jat_root()
        try:
            jat_result = run_doctor(jat_root)
            jat_ready = bool(jat_result.get("success"))
            jat_error = jat_result.get("diagnostics")
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            jat_error = str(error)
        record("hauler", jat_ready, "Josh Room could not verify Hauler inside the acquired JAT Holotree.", jat_error)
        record("tar", jat_ready, "Josh Room could not verify GNU tar inside the acquired JAT Holotree.", jat_error)
    else:
        for name in ("age", "hauler", "rcc"):
            record(name, shutil.which(name), f"Run the Josh Room container bootstrap to install {name}.")
        record("tar", _tar_capable(), "Run the Josh Room container bootstrap to install GNU tar with zstd support.")
    jat_root = _jat_root()
    contract = _jat_contract(jat_root)
    record("jat-robot", contract["robot"], "Run the Josh Room bootstrap to pull a JAT checkout containing robot.yaml Build/Restore/Serve tasks.")
    record("jat-python", contract["tasks"], "Run the Josh Room bootstrap to pull the JAT Python task surface (tasks.py).")
    record("jat-interactive", contract["interactive"], "Run the Josh Room bootstrap to pull the canonical JAT interactive task.")
    identity_path = os.environ.get("JOSH_ROOM_IDENTITY")
    identity_ok = False
    if identity_path:
        path = Path(identity_path)
        identity_ok = path.is_file() and path.stat().st_mode & 0o077 == 0
    record("identity", identity_ok, "Run josh-room setup to store Josh's daily age identity in the OS keyring.")

    catalog_ok = False
    encryption_state = None
    encryption_error_code = None
    selected_dimension = None
    selected_backend = backend_name
    if backend_name in {"r2", "minio", "s3"}:
        r2_ok = False
        try:
            selected = _effective_dimension(argparse.Namespace(backend=backend_name, dimension=dimension))
        except ValueError:
            selected = None
        selected_dimension = selected.dimension_id if selected else backend_name
        selected_backend = selected.provider if selected else backend_name
        try:
            if selected:
                backend = _backend(selected.provider, instance, selected_dimension)
            else:
                backend = _backend(backend_name, instance)
            if selected and selected.provider in {"minio", "s3"}:
                state = encryption_status(selected, backend)
                encryption_state = state["state"]
                encryption_error_code = state.get("error_code")
                if encryption_state == "uninitialized":
                    encryption_error_code = "encryption-initialization-required"
                r2_ok = True
                if encryption_state == "ready":
                    with _scoped_encryption_material(
                        instance,
                        lambda identity_path: resolve_encryption_material(
                            selected,
                            backend,
                            allow_initialize=False,
                            identity_path=identity_path,
                            preserve_identity_path=True,
                        ),
                    ) as material, _encryption_material_environment(material):
                        catalog = load_catalog(instance, backend)
                    catalog_ok = bool(catalog.body.get("projects"))
            else:
                encrypted, _etag = backend.read_catalog()
                r2_ok = True
                if encrypted is not None and identity_ok:
                    catalog = load_catalog(instance, backend)
                    catalog_ok = bool(catalog.body.get("projects"))
        except EncryptionStateError as error:
            encryption_state = error.result.get("encryption_state")
            encryption_error_code = error.result.get("error_code")
            r2_ok = True
        except (OSError, RuntimeError, ValueError):
            r2_ok = False
        remediation = ("Run josh-room setup, unlock the host keyring, and verify the private R2 endpoint and bucket."
                       if selected_backend == "r2" else "Configure the private object-store endpoint, bucket, and OS keyring profile.")
        record(selected_backend, r2_ok, remediation, detail=f"private {selected_backend} reachable" if r2_ok else None)
    else:
        record("r2", True, "Select --backend local for offline use.", detail="local backend selected")
        if identity_ok:
            try:
                catalog_ok = bool(load_catalog(instance).body.get("projects"))
            except (OSError, RuntimeError, ValueError):
                catalog_ok = False
    record("catalog", catalog_ok, "Create the first snapshot or verify that the encrypted private R2 catalog is readable.")

    hook_report = codex_hook_status()
    hook_ok = hook_report.get("state") == "healthy" and hook_report.get("trust") == "trusted"
    hook_detail = hook_report.get("state", "unavailable")
    record("codex-hooks", hook_ok, "Run josh-room harvest hooks install --tool codex and trust the installed hooks in Codex.", detail=hook_detail)
    executable = None if ide == "terminal" else ("code-insiders" if ide == "vscode-insiders" else "code")
    record("ide", extension_mode or executable is None or shutil.which(executable), f"Install {executable} or use --ide terminal.")
    result = {
        "ok": all(check["ok"] for check in checks),
        "product": "josh-room",
        "format_version": 1,
        "selected_backend": selected_backend,
        "selected_dimension": selected_dimension,
        "selected_ide": ide,
        "checks": checks,
        "r2_auth": auth_status(),
        "interactive_cloudflare_login": False,
    }
    if encryption_state is not None:
        result["encryption_state"] = encryption_state
    if encryption_error_code is not None:
        result["error_code"] = encryption_error_code
    return result


def _tar_capable() -> bool:
    candidates = [shutil.which("gtar"), shutil.which("tar")]
    for candidate in candidates:
        if not candidate:
            continue
        result = subprocess.run([candidate, "--help"], capture_output=True, text=True, check=False)
        if result.returncode == 0 and "--zstd" in result.stdout:
            return True
    return False


def _room_identity(value: str) -> tuple[str, str]:
    display_name = " ".join(value.split())
    project_id = re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")
    if not project_id:
        raise ValueError("room name must contain letters or numbers")
    if display_name == project_id:
        display_name = project_id.replace("-", " ").title()
    return project_id, display_name


def _launch_ide(executable: str, destination: Path) -> None:
    subprocess.Popen([executable, str(destination)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _identity() -> Path:
    value = os.environ.get("JOSH_ROOM_IDENTITY")
    if not value:
        raise ValueError("encrypted catalog requires JOSH_ROOM_IDENTITY")
    return Path(value)


def load_catalog(instance: Path, backend=None) -> Catalog:
    report_progress("catalog", "Reading encrypted Room catalog")
    dimension_id = getattr(getattr(backend, "config", None), "dimension_id", None) if backend else None
    encryption_domain_id = os.environ.get("JOSH_ROOM_SELECTED_DOMAIN")
    if backend is None:
        path = instance / "catalog.jroom.age"
        if not path.is_file():
            return Catalog.empty(dimension_id, encryption_domain_id)
        identity = os.environ.get("JOSH_ROOM_IDENTITY")
        if not identity:
            raise _encryption_authorization_required()
        return Catalog.from_body(json.loads(decrypt(path, [Path(identity)])), dimension_id, encryption_domain_id)
    encrypted, _etag = backend.read_catalog()
    if encrypted is None:
        return Catalog.empty(dimension_id, encryption_domain_id)
    identity = os.environ.get("JOSH_ROOM_IDENTITY")
    if not identity:
        raise _encryption_authorization_required()
    instance.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=".catalog-read.", delete=False) as handle:
        path = Path(handle.name)
        handle.write(encrypted)
    try:
        catalog = Catalog.from_body(json.loads(decrypt(path, [Path(identity)])), dimension_id, encryption_domain_id)
        report_progress("catalog", "Room catalog is ready")
        return catalog
    finally:
        path.unlink(missing_ok=True)


def _encryption_authorization_required() -> RuntimeError:
    error = RuntimeError("encryption authorization required to read the Room catalog")
    error.result = {
        "error_code": "encryption-authorization-required",
        "authorization_required": True,
        "authorization_purpose": "encryption",
    }
    return error


def _r2_authorization_required() -> RuntimeError:
    error = RuntimeError(
        "R2 authorization required; connect with `josh-room auth start` before this operation"
    )
    error.result = {
        "error_code": "r2-authorization-required",
        "authorization_required": True,
        "authorization_purpose": "r2",
    }
    return error


def list_projects(instance: Path, backend=None) -> list[tuple[str, str]]:
    catalog = load_catalog(instance, backend)
    return [(project_id, project["display_name"]) for project_id, project in catalog.body["projects"].items()]


def choose_project(instance: Path, backend=None) -> str:
    if not sys.stdin.isatty():
        raise ValueError("enter requires a project in non-interactive mode")
    projects = list_projects(instance, backend)
    if not projects:
        raise ValueError("encrypted catalog contains no logical projects")
    print("What do you want to work on?")
    for index, (_, display_name) in enumerate(projects, 1):
        print(f"{index}) {display_name}")
    try:
        selected = int(input("Project: ")) - 1
        return projects[selected][0]
    except (ValueError, EOFError, IndexError) as error:
        raise ValueError("invalid project selection") from error


def _sanitize_human_diagnostic(value) -> str:
    text = " ".join(str(value or "").split())
    text = re.sub(r"\bAGE-SECRET-KEY-[A-Za-z0-9_-]+", "[REDACTED AGE IDENTITY]", text)
    text = re.sub(r"\bage1[0-9a-z]{20,}", "[REDACTED AGE RECIPIENT]", text)
    text = re.sub(r"(bearer\s+)[^\s,]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(
        r"((?:access[-_ ]?key|secret[-_ ]?key|session[-_ ]?token|password|oauth[-_ ]?code|authorization|stdin|argv|env)\s*[:=]\s*)[^\s,]+",
        r"\1[REDACTED]",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"https?://[^\s]+", "[REDACTED URL]", text, flags=re.IGNORECASE)
    return text[:_HUMAN_DIAGNOSTIC_LIMIT]


def _sanitize_json_text(value) -> str:
    text = " ".join(str(value or "").split())
    text = re.sub(r"\bAGE-SECRET-KEY-[A-Za-z0-9_-]+", "[REDACTED AGE IDENTITY]", text)
    text = re.sub(r"\bage1[0-9a-z]{20,}", "[REDACTED AGE RECIPIENT]", text)
    text = re.sub(r"(bearer\s+)[^\s,]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    return text[:_JSON_VALUE_LIMIT]


def _collect_human_diagnostics(value, key: str = "", in_diagnostic: bool = False) -> list[str]:
    diagnostic_context = in_diagnostic or "diagnostic" in key.lower()
    if isinstance(value, str):
        return [_sanitize_human_diagnostic(value)] if diagnostic_context and value else []
    if isinstance(value, list):
        result = []
        for entry in value:
            result.extend(_collect_human_diagnostics(entry, key, diagnostic_context))
        return result
    if isinstance(value, dict):
        result = []
        for entry_key, entry in value.items():
            result.extend(_collect_human_diagnostics(entry, entry_key, diagnostic_context))
        return result
    return []


def _human_failure_message(result: dict) -> str:
    base = _sanitize_human_diagnostic(result.get("error"))
    diagnostics = []
    for diagnostic in _collect_human_diagnostics(result):
        if diagnostic and diagnostic not in diagnostics:
            diagnostics.append(diagnostic)
    diagnostic = _sanitize_human_diagnostic(" ".join(diagnostics))
    linked = [
        row.get("linked_worktree") for row in result.get("findings", [])
        if isinstance(row, dict) and isinstance(row.get("linked_worktree"), dict)
    ]
    guidance = []
    for item in linked:
        workdir = _sanitize_human_diagnostic(item.get("workdir"))
        safety = _sanitize_human_diagnostic(item.get("safety"))
        if workdir and safety:
            guidance.append(f"Linked worktree {workdir}: {safety}.")
    if linked:
        guidance.append("Review the linked-worktree safety assessment before removing it.")
    if guidance:
        diagnostic = _sanitize_human_diagnostic(" ".join([diagnostic, *guidance]).strip())
    if diagnostic and diagnostic in base:
        parts = base.split(diagnostic)
        base = f"{parts[0]}{diagnostic}{''.join(parts[1:])}".strip()
    if diagnostic and diagnostic not in base:
        if len(diagnostic) + 2 >= _HUMAN_DIAGNOSTIC_LIMIT:
            return diagnostic
        available = _HUMAN_DIAGNOSTIC_LIMIT - len(diagnostic) - 2
        return f"{base[:max(0, available)]}: {diagnostic}" if base else diagnostic
    return base[:_HUMAN_DIAGNOSTIC_LIMIT]


_JSON_RESULT_LIMIT = 64 * 1024
_JSON_VALUE_LIMIT = 4096
_JSON_PUBLIC_CONFIRMATION_KEYS = frozenset({"confirmation_token", "deletion_confirmation_token"})
_JSON_SENSITIVE_KEYS = frozenset({
    "access-key-id", "access_key_id", "secret-access-key", "secret_access_key",
    "session-token", "session_token", "password", "token", "identity",
})


def _json_safe(value, *, key="", depth=0):
    if depth > 8:
        return "<result depth limit>"
    lowered = key.lower()
    if key == "component_plan_token":
        return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else "<redacted>"
    if lowered not in _JSON_PUBLIC_CONFIRMATION_KEYS and (
        lowered in _JSON_SENSITIVE_KEYS
        or any(part in lowered for part in ("secret", "password", "token"))
    ):
        return "<redacted>"
    if isinstance(value, Catalog):
        return {
            "format_version": value.body.get("format_version"),
            "revision": value.body.get("revision"),
            "dimension_id": value.dimension_id,
            "encryption_domain_id": value.encryption_domain_id,
            "room_count": len(value.body.get("projects", {})),
            "snapshot_count": sum(
                len(project.get("snapshots", {}))
                for project in value.body.get("projects", {}).values()
                if isinstance(project, dict)
            ),
        }
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Path):
        return str(value)[:_JSON_VALUE_LIMIT]
    if isinstance(value, bytes):
        return "<binary redacted>"
    if isinstance(value, str):
        return _sanitize_json_text(value)
    if isinstance(value, dict):
        return {
            str(item_key)[:256]: _json_safe(item_value, key=str(item_key), depth=depth + 1)
            for item_key, item_value in list(value.items())[:128]
        }
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, depth=depth + 1) for item in value[:128]]
    return f"<{type(value).__name__} omitted>"


def _bounded_json_result(result: dict) -> dict:
    safe = _json_safe(result)
    encoded = json.dumps(safe, sort_keys=True)
    if len(encoded.encode()) <= _JSON_RESULT_LIMIT:
        return safe
    return {"ok": False, "error": "CLI result exceeds maximum size"}


def emit(result: dict, json_mode: bool) -> None:
    if json_mode:
        print(json.dumps(_bounded_json_result(result), sort_keys=True))
    elif result.get("ok") and result.get("status") == "already-saved":
        agent_result = result.get("agent_result")
        entries = agent_result.get("entries") if isinstance(agent_result, dict) else None
        if agent_result is None:
            print("Already saved — no new backup data")
        elif isinstance(entries, list) and entries and all(
            isinstance(entry, dict)
            and type(entry.get("data_uploaded")) is int
            and entry["data_uploaded"] >= 0
            and not entry.get("upload_uncertain")
            for entry in entries
        ):
            uploaded = sum(entry["data_uploaded"] for entry in entries)
            if uploaded:
                print(f"Workspace already saved — {uploaded} bytes uploaded for agent history")
            else:
                print("Already saved — no new backup data")
        else:
            print("Workspace already saved — agent history upload size unknown")
    elif result.get("ok") and "deleted_paths" in result:
        print(f"Preview: {result.get('current_entry_count', 0)} entries, {result.get('scanned_bytes', 0)} bytes scanned")
        if result.get("rcc_capture_pending"):
            print("RCC environment capture runs during Save.")
        if result["deleted_paths"]:
            print(f"Deleted paths: {len(result['deleted_paths'])}")
        token = result.get("deletion_confirmation_token")
        if token:
            print(f"Confirm this plan with --confirm-deletion {token} when saving.")
    elif result["ok"] and {"project_id", "snapshot_id", "ciphertext_size"} <= result.keys():
        size_mib = result["ciphertext_size"] / (1024 * 1024)
        print(f'Saved "{result["project_id"]}".')
        print(f"Encrypted snapshot: {size_mib:.1f} MiB")
        print("Restore it with Josh: Enter Room.")
    elif result["ok"]:
        print("ok: " + json.dumps(result, sort_keys=True))
    elif result.get("requires_confirmation") and result.get("confirmation_token"):
        print(
            "error: suspicious workspace deletions need confirmation. "
            f"Review `snapshot preview`, then retry with --confirm-deletion {result['confirmation_token']}."
        )
    else:
        message = _human_failure_message(result)
        if not message:
            failed = [check for check in result.get("checks", []) if not check["ok"]]
            message = "; ".join(f"{check['name']}: {check['remediation']}" for check in failed)
        print("error: " + message)

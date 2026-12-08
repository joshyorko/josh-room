import argparse
import json
import os
import stat
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from synthetic_identity import synthetic_identity

from josh_room import cli
from josh_room.cli import (
    _effective_dimension,
    _requires_oauth,
    _tar_capable,
    _workspace_root,
    build_parser,
    emit,
    main,
)


def test_clean_cli_import_does_not_mutate_global_ssl_context():
    script = """
import ssl
original = ssl.SSLContext
import josh_room.cli
assert ssl.SSLContext is original
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("options", "editor", "files"), [
    ([], "vscode", None),
    (["--editor", "none"], "none", None),
    (["--editor-file", "tasks.json", "--editor-file", "settings.json"], "vscode", ["tasks.json", "settings.json"]),
    (["--no-editor-files"], "vscode", []),
])
def test_workspace_init_cli_forwards_onboarding_choices(tmp_path, monkeypatch, options, editor, files):
    captured = {}
    monkeypatch.setattr(
        "josh_room.workspace_init.initialize_workspace",
        lambda workspace, *, editor, files: captured.update(workspace=workspace, editor=editor, files=files) or {"ok": True},
    )
    args = build_parser().parse_args(["workspace", "init", "--workspace", str(tmp_path), *options])
    assert cli.dispatch(args, tmp_path) == {"ok": True}
    assert captured == {"workspace": tmp_path, "editor": editor, "files": files}


def test_extension_controller_writes_a_private_result_receipt(tmp_path, monkeypatch, capsys):
    receipt = tmp_path / "controller-result.json"
    monkeypatch.setenv("JOSH_ROOM_RESULT_FILE", str(receipt))
    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: None)

    assert main(["auth", "status", "--json"]) == 0
    json.loads(capsys.readouterr().out)
    assert json.loads(receipt.read_text())["ok"] is True
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600


def test_auth_logout_is_a_local_session_operation_and_never_requires_a_connection(tmp_path, monkeypatch, capsys):
    runtime = tmp_path / "runtime" / "josh-room" / "session"
    runtime.mkdir(parents=True)
    runtime.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    for name in ("r2.json", "age.identity", "config.json", "session.json"):
        (runtime / name).write_text("synthetic-local-session")
        (runtime / name).chmod(0o600)

    assert main(["auth", "logout", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {"dimension_id": None, "logged_out": True, "ok": True, "status": "logged_out"}
    assert not any((runtime / name).exists() for name in ("r2.json", "age.identity", "config.json", "session.json"))


def test_minio_snapshot_keeps_keyring_identity_when_expired_runtime_is_cleared(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.json").write_text(json.dumps({
        "age_identity_profile": "synthetic-age-profile",
        "age_recipients": ["age1daily", "age1recovery"],
    }))
    runtime = tmp_path / "runtime" / "josh-room" / "session"
    runtime.mkdir(parents=True)
    runtime.chmod(0o700)
    (runtime / "r2.json").write_text("synthetic-stale-credentials")
    (runtime / "r2.json").chmod(0o600)
    (runtime / "age.identity").write_text("synthetic-stale-identity")
    (runtime / "age.identity").chmod(0o600)
    (runtime / "config.json").write_text("synthetic-stale-config")
    (runtime / "config.json").chmod(0o600)
    (runtime / "session.json").write_text(json.dumps({"expires_at": 0}))
    (runtime / "session.json").chmod(0o600)
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(config))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    for name in ("JOSH_ROOM_RUNTIME_CREDENTIALS", "JOSH_ROOM_RUNTIME_CONFIG", "JOSH_ROOM_IDENTITY", "JOSH_ROOM_RUNTIME_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: None)
    monkeypatch.setattr(
        "josh_room.cli.lookup_keyring_value",
            lambda profile, field: synthetic_identity("keyring") if (profile, field) == ("synthetic-age-profile", "age-identity") else None,
    )
    captured = {}
    monkeypatch.setattr(
        "josh_room.cli.dispatch",
        lambda _args, _instance: captured.update({"identity": Path(os.environ["JOSH_ROOM_IDENTITY"]).read_text()}) or {"ok": True},
    )

    assert main(["snapshot", "create", "demo", "--backend", "minio", "--json"]) == 0
    capsys.readouterr()
    assert captured["identity"] == synthetic_identity("keyring") + "\n"


def test_auth_status_reports_encryption_only_runtime_as_r2_missing(tmp_path, monkeypatch, capsys):
    runtime = tmp_path / "runtime" / "josh-room" / "session"
    runtime.mkdir(parents=True)
    runtime.chmod(0o700)
    identity = runtime / "age.identity"
    identity.write_text(synthetic_identity("encryption-only") + "\n")
    identity.chmod(0o600)
    (runtime / "config.json").write_text(json.dumps({"age_recipients": ["age1daily", "age1recovery"]}))
    (runtime / "config.json").chmod(0o600)
    (runtime / "session.json").write_text(json.dumps({
        "expires_at": 4102444800,
        "capabilities": ["encryption"],
    }))
    (runtime / "session.json").chmod(0o600)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: None)

    assert main(["auth", "status", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "connected"
    assert result["encryption_state"] == "connected"
    assert result["r2_state"] == "missing"
    assert result["capabilities"] == ["encryption"]


def test_r2_command_uses_cached_session_after_system_trust_before_dispatch(monkeypatch, capsys):
    events = []
    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: events.append("tls"))
    monkeypatch.setattr(
        "josh_room.cli.load_runtime_session",
        lambda *, require_r2=False: events.append("r2-session" if require_r2 else "runtime-session") or True,
    )
    monkeypatch.setattr("josh_room.cli.ensure_runtime_session", lambda **_kwargs: pytest.fail("normal R2 operations must not start OAuth"))
    monkeypatch.setattr(
        "josh_room.cli.dispatch",
        lambda *_args: events.append("dispatch") or {"ok": True, "projects": []},
    )

    assert main(["projects", "list", "--backend", "r2", "--json"]) == 0
    assert events == ["tls", "runtime-session", "r2-session", "dispatch"]
    assert json.loads(capsys.readouterr().out)["projects"] == []


@pytest.mark.parametrize("operation", [["rooms", "remove", "demo"], ["snapshots", "remove", "demo", "one"]])
@pytest.mark.parametrize("authorized", [False, True])
def test_r2_deletion_resolves_controller_authority_before_dispatch(tmp_path, monkeypatch, capsys, operation, authorized):
    events = []
    argv = [*operation, "--backend", "r2", "--dimension", "r2", "--json"]
    monkeypatch.setattr(cli, "private_config", dict)
    assert cli._requires_oauth(build_parser().parse_args(argv))
    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_instance_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_identity_environment", lambda: cli.nullcontext())
    monkeypatch.setattr(cli, "_uses_minio_encryption", lambda _args: False)
    monkeypatch.setattr(cli, "load_runtime_session", lambda *, require_r2=False: events.append(require_r2) or authorized)
    monkeypatch.setattr(cli, "ensure_runtime_session", lambda **_kwargs: pytest.fail("deletion must not initiate OAuth"))
    monkeypatch.setattr(cli, "dispatch", lambda *_args: events.append("dispatch") or {"ok": True})
    monkeypatch.delenv("JOSH_ROOM_RESULT_FILE", raising=False)
    for name in ("JOSH_ROOM_IDENTITY", "JOSH_ROOM_ENCRYPTION_MATERIAL", "JOSH_ROOM_SELECTED_RECIPIENTS"):
        monkeypatch.delenv(name, raising=False)
    assert main(argv) == (0 if authorized else 2)
    result = json.loads(capsys.readouterr().out)
    assert events == ([False, True, "dispatch"] if authorized else [False, True])
    assert result["ok"] is authorized
    if not authorized:
        assert result["error_code"] == "r2-authorization-required"


def test_human_snapshot_receipt_is_concise_while_json_stays_complete(capsys):
    result = {
        "ok": True,
        "project_id": "heather-mk1-room",
        "snapshot_id": "snapshot-one",
        "ciphertext_size": 2_151_210,
        "producer": {"argv": ["rcc", "run"]},
    }

    emit(result, False)
    human = capsys.readouterr().out
    assert human == (
        'Saved "heather-mk1-room".\n'
        "Encrypted snapshot: 2.1 MiB\n"
        "Restore it with Josh: Enter Room.\n"
    )
    emit(result, True)
    assert json.loads(capsys.readouterr().out) == result

def test_replay_cli_accepts_cumulative_scan_budget_override():
    budget = 2 * 1024 * 1024 * 1024

    parsed = build_parser().parse_args([
        "replay", "export", "--profile", "personal", "--destination", "private-r2",
        "--max-scan-bytes", str(budget),
    ])

    assert parsed.max_scan_bytes == budget

def test_replay_inspect_cli_is_metadata_only_without_age_identity(tmp_path, monkeypatch, capsys):
    profile = SimpleNamespace(
        profile_id="profile-personal",
        workspace_id="workspace-synthetic",
        destination=SimpleNamespace(kind="private-r2", binding_id="personal-r2"),
    )
    policy = SimpleNamespace(profiles={"personal": profile})

    class Backend:
        def discover_evidence_indexes(self, *, max_events, page_size, max_pages):
            return []

        def get_evidence_index_bytes(self, *_args, **_kwargs):
            pytest.fail("metadata inspection fetched encrypted indexes")

        def get_evidence_bytes(self, *_args, **_kwargs):
            pytest.fail("metadata inspection fetched evidence")

    monkeypatch.delenv("JOSH_ROOM_RESULT_FILE", raising=False)
    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_instance_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_uses_minio_encryption", lambda _args: False)
    monkeypatch.setattr(cli, "_requires_oauth", lambda _args: False)
    monkeypatch.setattr(cli, "_requires_encryption", lambda _args: False)
    monkeypatch.setattr(cli, "_identity_environment", lambda: cli.nullcontext())
    monkeypatch.setattr(cli, "load_runtime_session", lambda: True)
    monkeypatch.setattr(cli, "load_host_policy", lambda **_kwargs: policy)
    monkeypatch.setattr(cli, "_harvest_backend", lambda *_args, **_kwargs: Backend())
    monkeypatch.setattr(cli, "_replay_identity_paths", lambda _args: pytest.fail("inspect requested an age identity"))

    assert main(["replay", "inspect", "--profile", "personal", "--destination", "private-r2", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)

    assert result["metadata_only"] is True
    assert result["indexes"] == []
    assert result["complete"] is True


def test_replay_inspect_uses_policy_bound_dimension_not_shared_credentials(tmp_path, monkeypatch, capsys):
    profile = SimpleNamespace(
        profile_id="profile-personal",
        workspace_id="workspace-synthetic",
        destination=SimpleNamespace(kind="private-r2", binding_id="personal-r2"),
    )
    policy = SimpleNamespace(
        profiles={"personal": profile},
        r2_bindings={
            "personal-r2": SimpleNamespace(scope="personal", credential_profile_ref="shared"),
        },
    )
    config = {
        "default_dimension": "work-r2",
        "dimensions": {
            "personal-r2": {
                "display_name": "Personal",
                "provider": "r2",
                "endpoint": "https://personal-r2.example.invalid",
                "bucket": "personal",
                "credential_profile": "shared",
            },
            "work-r2": {
                "display_name": "Work",
                "provider": "r2",
                "endpoint": "https://work-r2.example.invalid",
                "bucket": "work",
                "credential_profile": "shared",
            },
        },
    }

    class Backend:
        def discover_evidence_indexes(self, **_kwargs):
            return []

        def get_evidence_index_bytes(self, *_args, **_kwargs):
            pytest.fail("metadata inspection fetched encrypted indexes")

        def get_evidence_bytes(self, *_args, **_kwargs):
            pytest.fail("metadata inspection fetched evidence")

    selected = []
    monkeypatch.setattr(cli, "private_config", lambda: config)
    monkeypatch.setattr(cli, "load_host_policy", lambda **_kwargs: policy)
    monkeypatch.setattr(
        cli,
        "_backend",
        lambda provider, _instance, dimension: selected.append((provider, dimension)) or Backend(),
    )

    args = build_parser().parse_args([
        "replay", "inspect", "--profile", "personal", "--destination", "private-r2",
    ])
    result = cli._replay_dispatch(args, tmp_path)

    assert result["metadata_only"] is True
    assert selected == [("r2", "personal-r2")]

    overridden = build_parser().parse_args([
        "replay", "inspect", "--profile", "personal", "--destination", "private-r2",
        "--dimension", "work-r2",
    ])
    with pytest.raises(ValueError, match="destination-binding-mismatch"):
        cli._replay_dispatch(overridden, tmp_path)

    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_instance_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_identity_environment", lambda: cli.nullcontext())
    monkeypatch.setattr(cli, "load_runtime_session", lambda: False)

    def reject_oauth_preflight(**_kwargs):
        pytest.fail("replay must not open interactive Cloudflare login")

    monkeypatch.setattr(cli, "ensure_runtime_session", reject_oauth_preflight)
    monkeypatch.setattr(cli, "_requires_encryption", lambda _args: False)
    assert main([
        "replay", "inspect", "--profile", "personal", "--destination", "private-r2",
        "--dimension", "work-r2", "--json",
    ]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "destination-binding-mismatch"
    assert selected == [("r2", "personal-r2")]

def test_replay_jsonl_large_page_keeps_success_exit_and_bounded_summary(tmp_path, monkeypatch, capsys):
    profile = SimpleNamespace(
        profile_id="profile-personal",
        workspace_id="workspace-synthetic",
        destination=SimpleNamespace(kind="private-r2", binding_id="personal-r2"),
    )
    policy = SimpleNamespace(profiles={"personal": profile})
    records = [
        {
            "schema": "josh-room.pcc-replay",
            "schema_version": {"major": 1, "minor": 0},
            "type": "record",
            "idempotency_key": f"{index:064x}",
            "profile_id": profile.profile_id,
            "workspace_id": profile.workspace_id,
            "session": {},
            "source": {},
            "checkpoint": {},
            "segment": {},
            "record_index": 0,
            "record": {"text": "x" * 4096},
            "producer_trust": "untrusted",
        }
        for index in range(20)
    ]

    class Page:
        cursor = None
        complete = True
        inspected_indexes = 0
        quarantines = ()

        def __init__(self):
            self.records = tuple(records)
            self.inspected_indexes = len(self.records)

        def jsonl(self):
            for record in self.records:
                yield json.dumps(record, sort_keys=True, separators=(",", ":"))
            yield json.dumps({
                "schema": "josh-room.pcc-replay",
                "schema_version": {"major": 1, "minor": 0},
                "type": "summary",
                "next_cursor": self.cursor,
                "complete": self.complete,
                "inspected_indexes": self.inspected_indexes,
                "records": len(self.records),
                "quarantined": len(self.quarantines),
            }, sort_keys=True, separators=(",", ":"))

    class Reader:
        def __init__(self, *_args, **_kwargs):
            pass

        def export(self, **_kwargs):
            return Page()

    monkeypatch.delenv("JOSH_ROOM_RESULT_FILE", raising=False)
    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_instance_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_uses_minio_encryption", lambda _args: False)
    monkeypatch.setattr(cli, "_requires_oauth", lambda _args: False)
    monkeypatch.setattr(cli, "_requires_encryption", lambda _args: False)
    monkeypatch.setattr(cli, "_identity_environment", lambda: cli.nullcontext())
    monkeypatch.setattr(cli, "load_runtime_session", lambda: True)
    monkeypatch.setattr(cli, "load_host_policy", lambda **_kwargs: policy)
    monkeypatch.setattr(cli, "_harvest_backend", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(cli, "_replay_identity_paths", lambda _args: cli.nullcontext((tmp_path / "identity",)))
    monkeypatch.setattr(cli, "ReplayReader", Reader)

    result = main([
        "replay", "export", "--profile", "personal", "--destination", "private-r2", "--jsonl",
    ])
    output = capsys.readouterr().out.splitlines()

    assert result == 0
    assert len(output) == len(records) + 1
    assert len("\n".join(output)) > 64 * 1024
    assert json.loads(output[-1])["records"] == len(records)

def test_replay_inspect_rejects_workspace_override(tmp_path, monkeypatch, capsys):
    profile = SimpleNamespace(
        profile_id="profile-personal",
        workspace_id="workspace-synthetic",
        destination=SimpleNamespace(kind="private-r2"),
    )
    policy = SimpleNamespace(profiles={"personal": profile})

    monkeypatch.delenv("JOSH_ROOM_RESULT_FILE", raising=False)
    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_instance_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_uses_minio_encryption", lambda _args: False)
    monkeypatch.setattr(cli, "_requires_oauth", lambda _args: False)
    monkeypatch.setattr(cli, "_requires_encryption", lambda _args: False)
    monkeypatch.setattr(cli, "_identity_environment", lambda: cli.nullcontext())
    monkeypatch.setattr(cli, "load_runtime_session", lambda: True)
    monkeypatch.setattr(cli, "load_host_policy", lambda **_kwargs: policy)
    monkeypatch.setattr(cli, "_harvest_backend", lambda *_args, **_kwargs: pytest.fail("workspace override reached R2"))

    assert main([
        "replay", "inspect", "--profile", "personal", "--destination", "private-r2",
        "--workspace-id", "workspace-work", "--json",
    ]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == "workspace-binding-mismatch"
@pytest.mark.parametrize("failure", [
    {
        "ok": False,
        "error": "JAT restore failed with exit 1 " + "y" * 10000,
        "exit_status": 1,
        "diagnostic": "archive member has unsupported member type: symlink",
        "diagnostics": "archive member has unsupported member type: symlink",
    },
    {
        "ok": False,
        "error": "JAT restore failed with exit 1 " + "y" * 10000,
        "jat": {
            "exit_status": 1,
            "diagnostic": "archive member has unsupported member type: symlink",
            "diagnostics": "archive member has unsupported member type: symlink",
        },
    },
])
def test_human_failure_receipt_includes_one_bounded_redacted_jat_diagnostic(failure, capsys):
    emit({
        **failure,
        "diagnostic": failure.get("diagnostic", ""),
        "diagnostics": failure.get("diagnostics", ""),
        "controller_stderr": "Bearer synthetic-controller-token " + "x" * 10000,
    }, False)

    output = capsys.readouterr().out
    actionable = "archive member has unsupported member type: symlink"
    assert output.count(actionable) == 1
    assert "synthetic-controller-token" not in output
    assert len(output) <= 4200


def test_human_failure_message_is_at_most_4096_with_a_4095_char_diagnostic(capsys):
    diagnostic = "d" * 4095
    emit({"ok": False, "error": "restore failed", "diagnostic": diagnostic}, False)

    output = capsys.readouterr().out
    assert len(output.rstrip("\n").removeprefix("error: ")) <= 4096


def test_human_failure_message_deduplicates_diagnostic_already_in_error(capsys):
    diagnostic = "archive member has unsupported member type: symlink"
    emit({
        "ok": False,
        "error": f"JAT restore failed with exit 1: {diagnostic}; retry {diagnostic}",
        "diagnostic": diagnostic,
    }, False)

    output = capsys.readouterr().out
    assert output.count(diagnostic) == 1


def test_doctor_json_is_stable(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("JOSH_ROOM_JAT_ROOT", str(tmp_path / "jat-isolated"))
    monkeypatch.delenv("JOSH_ROOM_IDENTITY", raising=False)
    monkeypatch.setattr("josh_room.cli.shutil.which", lambda _name: None)
    assert main(["doctor", "--backend", "r2", "--ide", "vscode-insiders", "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert report["interactive_cloudflare_login"] is False
    missing = {check["name"] for check in report["checks"] if not check["ok"]}
    assert {"age", "hauler", "tar", "rcc", "jat-robot", "jat-python", "jat-interactive", "identity", "r2", "catalog", "ide"} <= missing
    assert all(check.get("remediation") for check in report["checks"] if not check["ok"])


def test_extension_doctor_uses_managed_rcc_and_jat_doctor_not_host_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_MODE", "1")
    monkeypatch.setenv("JOSH_ROOM_RCC_EXE", str(tmp_path / "runtime" / "rcc"))
    monkeypatch.setenv("JOSH_ROOM_JAT_ROOT", str(tmp_path / "jat"))
    managed = []
    monkeypatch.setattr(
        "josh_room.cli._managed_executable",
        lambda name: managed.append(name) or tmp_path / "managed" / "controller" / "bin" / "age",
        raising=False,
    )
    monkeypatch.setattr(
        "josh_room.cli.shutil.which",
        lambda name: pytest.fail("extension Doctor must not use host PATH for age") if name == "age" else None,
    )
    monkeypatch.setattr("josh_room.cli._jat_contract", lambda _root: {"robot": True, "tasks": True, "interactive": True})
    calls = []
    monkeypatch.setattr("josh_room.cli.run_doctor", lambda root: calls.append(root) or {"success": True})

    report = __import__("josh_room.cli", fromlist=["_doctor"])._doctor(tmp_path, "local", "vscode-insiders")

    assert calls == [tmp_path / "jat"]
    assert managed == ["age"]
    checks = {check["name"]: check["ok"] for check in report["checks"]}
    assert checks["rcc"] is False
    assert checks["age"] is True
    assert checks["hauler"] is True
    assert checks["tar"] is True
    assert checks["ide"] is True


def test_cli_tar_capability_does_not_probe_homebrew(monkeypatch):
    monkeypatch.setattr("josh_room.cli.shutil.which", lambda name: "/tools/brew" if name == "brew" else None)
    monkeypatch.setattr("josh_room.cli.subprocess.run", lambda *_args, **_kwargs: pytest.fail("must not invoke brew"))

    assert __import__("josh_room.cli", fromlist=["_tar_capable"])._tar_capable() is False


def test_status_does_not_load_identity_or_keyring(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.json").write_text(
        '{"age_identity_profile": "synthetic-age-profile"}'
    )
    monkeypatch.setattr(
        "josh_room.cli.lookup_keyring_value",
        lambda *_args: pytest.fail("status must not access the keyring"),
    )
    assert main(["status", "--workspace", str(tmp_path / "workspace"), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "unlinked"


def test_dimension_add_rejects_duplicate_named_dimension(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path))
    config = {
        "dimensions": {
            "archive": {
                "display_name": "Archive",
                "provider": "r2",
                "endpoint": "https://archive.example.invalid",
                "bucket": "archive",
                "credential_profile": "archive-profile",
            }
        }
    }
    (tmp_path / "config.json").write_text(json.dumps(config))
    assert main([
        "dimensions", "add", "archive", "--display-name", "Other",
        "--provider", "r2", "--endpoint", "https://other.example.invalid",
        "--bucket", "other", "--credential-profile", "other-profile", "--json",
    ]) == 2
    assert "already exists" in json.loads(capsys.readouterr().out)["error"]
    assert json.loads((tmp_path / "config.json").read_text()) == config


def test_dimension_add_reuses_identical_record_without_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path))
    config = {"dimensions": {"archive": {
        "display_name": "Archive", "provider": "r2",
        "endpoint": "https://archive.example.invalid", "bucket": "archive",
        "credential_profile": "archive-profile",
    }}}
    filename = tmp_path / "config.json"
    filename.write_text(json.dumps(config))
    before = filename.read_bytes()
    monkeypatch.setattr("josh_room.cli.save_private_config", lambda _config: pytest.fail("identical add must not rewrite config"))
    assert main([
        "dimensions", "add", "archive", "--display-name", "Archive", "--provider", "r2",
        "--endpoint", "https://archive.example.invalid", "--bucket", "archive",
        "--credential-profile", "archive-profile", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] is False
    assert filename.read_bytes() == before


def test_enter_requires_a_project_or_lists_projects(capsys):
    assert main(["enter", "--backend", "local", "--json"]) == 2
    assert "project" in json.loads(capsys.readouterr().out)["error"]


def test_documented_subcommands_and_options_parse_as_typed_arguments(tmp_path):
    parser = build_parser()
    args = parser.parse_args(["snapshot", "create", "demo", "--source", str(tmp_path), "--backend", "local", "--json"])
    assert args.command == "snapshot"
    assert args.snapshot_command == "create"
    assert args.project == "demo"
    assert args.source == tmp_path
    assert args.backend == "local"
    args = parser.parse_args(["hydrate", "demo", "--snapshot", "latest", "--destination", str(tmp_path), "--ide", "terminal", "--json"])
    assert args.command == "hydrate"
    assert args.snapshot == "latest"
    assert args.ide == "terminal"
    args = parser.parse_args(["projects", "list", "--backend", "r2", "--json"])
    assert args.backend == "r2"
    args = parser.parse_args(["auth", "start", "--dimension", "archive", "--json"])
    assert args.command == "auth" and args.auth_command == "start" and args.dimension == "archive"
    args = parser.parse_args(["auth", "poll", "session-one", "--dimension", "archive", "--json"])
    assert args.command == "auth" and args.auth_command == "poll" and args.session_id == "session-one"
    args = parser.parse_args(["rooms", "remove", "demo", "--backend", "r2", "--json"])
    assert args.command == "rooms" and args.room_command == "remove" and args.project == "demo"
    args = parser.parse_args(["snapshots", "remove", "demo", "snapshot-one", "--backend", "r2", "--json"])
    assert args.snapshots_command == "remove" and args.project == "demo" and args.snapshot == "snapshot-one"
    args = parser.parse_args(["serve", "demo", "--snapshot", "latest", "--backend", "r2"])
    assert args.command == "serve" and args.project == "demo" and args.snapshot == "latest"
    args = parser.parse_args(["jat", "build", "--source", str(tmp_path), "--output", str(tmp_path / "haul.tar.zst"), "--all-images"])
    assert args.command == "jat" and args.jat_command == "build" and args.all_images is True
    assert _requires_oauth(args) is False
    args = parser.parse_args(["jat", "restore", "--haul", str(tmp_path / "haul.tar.zst"), "--destination", str(tmp_path / "restored")])
    assert args.jat_command == "restore"
    args = parser.parse_args(["jat", "serve", "--haul", str(tmp_path / "haul.tar.zst")])
    assert args.jat_command == "serve"
    assert parser.parse_args(["enter", "hive"]).backend == "r2"
    assert parser.parse_args(["snapshot", "create", "demo"]).source is None
    image_args = parser.parse_args(["snapshot", "create", "demo", "--image", "example/image:tag"])
    assert image_args.images == ["example/image:tag"] and image_args.all_images is False
    assert parser.parse_args(["snapshot", "create", "demo", "--all-images"]).all_images is True


def test_native_auth_commands_delegate_to_existing_worker_session_helpers(tmp_path, monkeypatch):
    module = __import__("josh_room.cli", fromlist=["dispatch"])
    monkeypatch.setattr(module, "start_oauth_session", lambda: {
        "session_id": "session-one",
        "authorization_url": "https://example.invalid/auth",
        "expires_in": 600,
    })
    monkeypatch.setattr(module, "poll_oauth_session", lambda session_id, dimension_id=None: {
        "status": "authorized", "session_id": session_id, "dimension_id": dimension_id,
    })

    start = module.dispatch(build_parser().parse_args(["auth", "start", "--dimension", "archive"]), tmp_path)
    poll = module.dispatch(build_parser().parse_args(["auth", "poll", "session-one", "--dimension", "archive"]), tmp_path)

    assert start["authorization_url"] == "https://example.invalid/auth"
    assert poll == {
        "ok": True,
        "status": "authorized",
        "session_id": "session-one",
        "dimension_id": "archive",
    }


def test_legacy_auth_wait_parser_requires_encryption_and_propagates_handoff(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(cli, "wait_oauth_session", lambda session_id, **kwargs: calls.update({"id": session_id, **kwargs}) or {"status": "authorized", "purpose": "encryption"})

    args = build_parser().parse_args([
        "auth", "wait", "session-one", "--purpose", "encryption",
        "--legacy-source-handoff", str(tmp_path / "source.identity"), "--json",
    ])
    result = cli.dispatch(args, tmp_path)

    assert result == {"ok": True, "status": "authorized", "purpose": "encryption"}
    assert calls == {
        "id": "session-one", "timeout": 600, "poll_interval": 2, "dimension_id": None,
        "purpose": "encryption", "legacy_source_handoff": tmp_path / "source.identity",
    }


@pytest.mark.parametrize("operation", ["poll", "wait"])
def test_cli_explicit_legacy_r2_source_writes_only_identity_and_sanitized_receipt(operation, tmp_path, monkeypatch, capsys):
    from josh_room import auth

    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_instance_root", lambda: tmp_path)
    monkeypatch.setattr(auth, "_write_runtime", lambda *_args, **_kwargs: pytest.fail("source handoff wrote runtime"))
    identity = synthetic_identity("cli-legacy-source")
    monkeypatch.setattr(auth, "_request", lambda *_args, **_kwargs: {
        "status": "authorized", "accessKeyId": "synthetic-access", "secretAccessKey": "synthetic-secret",
        "sessionToken": "synthetic-token", "endpoint": "https://r2.example.invalid", "bucket": "synthetic-bucket",
        "ageIdentity": f"# synthetic broker comment\n{identity}\n", "ageRecipients": ["synthetic-daily", "synthetic-recovery"],
    })
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    handoff = parent / "source.identity"
    receipt = tmp_path / "receipt.json"
    monkeypatch.setenv("JOSH_ROOM_RESULT_FILE", str(receipt))
    try:
        assert main(["auth", operation, "synthetic", "--purpose", "r2", "--legacy-source-handoff", str(handoff),
                     "--legacy-r2-source", "--json"]) == 0
        output = capsys.readouterr()
        assert json.loads(output.out) == {"ok": True, "status": "authorized", "purpose": "r2"}
        assert json.loads(receipt.read_text()) == {"ok": True, "status": "authorized", "purpose": "r2"}
        assert handoff.read_text() == identity + "\n"
        assert stat.S_IMODE(handoff.stat().st_mode) == 0o600
        assert identity not in output.err and "synthetic-secret" not in output.err
    finally:
        handoff.unlink(missing_ok=True)


@pytest.mark.parametrize("operation", ["poll", "wait"])
@pytest.mark.parametrize("options", [[], ["--purpose", "r2"], ["--purpose", "encryption", "--legacy-source-handoff", "synthetic"]])
def test_cli_rejects_invalid_legacy_r2_source_combinations_before_request(operation, options, tmp_path, monkeypatch, capsys):
    from josh_room import auth

    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_instance_root", lambda: tmp_path)
    monkeypatch.delenv("JOSH_ROOM_RESULT_FILE", raising=False)
    monkeypatch.setattr(auth, "_request", lambda *_args, **_kwargs: pytest.fail("invalid mode requested broker"))

    assert main(["auth", operation, "synthetic", "--legacy-r2-source", *options, "--json"]) == 2
    assert "legacy R2 source requires" in json.loads(capsys.readouterr().out)["error"]


def test_runtime_default_r2_uses_cached_authority_without_interactive_login(tmp_path, monkeypatch):
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "config"))
    args = build_parser().parse_args(["snapshot", "create", "demo", "--dimension", "r2"])
    assert _requires_oauth(args) is True
    copy_args = build_parser().parse_args([
        "snapshot", "copy", "source", "--source-dimension", "r2",
        "--destination-dimension", "r2", "--destination-room", "destination",
    ])
    assert _requires_oauth(copy_args) is True

    events = []
    runtime_config = tmp_path / "runtime-config.json"
    runtime_config.write_text(json.dumps({
        "default_backend": "r2",
        "dimensions": {
            "r2": {
                "display_name": "Default",
                "provider": "r2",
                "endpoint": "https://r2.example.invalid",
                "bucket": "room",
                "credential_profile": "oauth-runtime",
            },
        },
        "r2": {
            "endpoint": "https://r2.example.invalid",
            "bucket": "room",
            "credential_profile": "oauth-runtime",
        },
    }))

    def load_cached_runtime(*, require_r2=False):
        events.append(require_r2)
        monkeypatch.setenv("JOSH_ROOM_RUNTIME_CONFIG", str(runtime_config))
        return require_r2

    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: None)
    monkeypatch.setattr("josh_room.cli.load_runtime_session", load_cached_runtime)
    monkeypatch.setattr("josh_room.cli.ensure_runtime_session", lambda **_kwargs: pytest.fail("normal R2 operations must not open a browser"))
    monkeypatch.setattr(
        "josh_room.cli.dispatch",
        lambda parsed, _instance: {"ok": True, "dimension_id": _effective_dimension(parsed).dimension_id},
    )

    assert main(["snapshot", "create", "demo", "--dimension", "r2", "--json"]) == 0
    assert events == [False, True]


def test_missing_r2_authority_fails_closed_without_starting_oauth(tmp_path, monkeypatch, capsys):
    events = []

    def load_cached_runtime(*, require_r2=False):
        events.append(require_r2)
        return False

    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: None)
    monkeypatch.setattr("josh_room.cli.load_runtime_session", load_cached_runtime)
    monkeypatch.setattr("josh_room.cli.ensure_runtime_session", lambda **_kwargs: pytest.fail("missing R2 authority must not start OAuth"))
    monkeypatch.setattr("josh_room.cli.dispatch", lambda *_args: pytest.fail("R2 command must stop before dispatch"))

    assert main(["snapshot", "create", "demo", "--dimension", "r2", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error_code"] == "r2-authorization-required"
    assert result["authorization_required"] is True
    assert result["authorization_purpose"] == "r2"
    assert events == [False, True]


def test_minio_snapshot_requires_explicit_encryption_authorization_without_r2_routing(monkeypatch, capsys):
    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: None)
    monkeypatch.setattr("josh_room.cli.load_runtime_session", lambda: False)
    monkeypatch.setattr("josh_room.cli.ensure_runtime_session", lambda **_kwargs: pytest.fail("MinIO must not request R2 authorization"))
    monkeypatch.setattr("josh_room.cli.dispatch", lambda *_args: pytest.fail("dispatch must wait for encryption authorization"))

    assert main(["snapshot", "create", "demo", "--backend", "minio", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error_code"] == "encryption-authorization-required"
    assert result["authorization_purpose"] == "encryption"


@pytest.mark.parametrize("material_ready", [True, False])
def test_prepare_edit_accepts_scoped_material_without_identity_environment(monkeypatch, capsys, material_ready):
    selected = object() if material_ready else None
    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_uses_minio_encryption", lambda _args: True)
    monkeypatch.setattr(cli, "_selected_encryption_environment", lambda *_args: nullcontext(selected))
    monkeypatch.setattr(cli, "_requires_encryption", lambda _args: True)
    monkeypatch.setattr(cli, "_requires_oauth", lambda _args: False)
    monkeypatch.setattr(cli, "_encryption_material_ready", lambda: False)

    def dispatch(args, _instance):
        assert material_ready and args._selected_encryption_material is selected
        return {"ok": True}

    monkeypatch.setattr(cli, "dispatch", dispatch)
    assert main(["room-store", "prepare-edit", "demo", "--dimension", "backup",
                 "--snapshot", "a" * 32, "--path", "notes.txt", "--json"]) == (0 if material_ready else 2)
    assert json.loads(capsys.readouterr().out)["ok"] is material_ready


@pytest.mark.skipif(sys.platform != "linux", reason="native Room editing uses anonymous Linux credentials")
def test_room_edit_large_response_is_pipe_only(tmp_path, monkeypatch, capsys):
    content = "A" * 150_000
    receipt = tmp_path / "result.json"
    monkeypatch.setenv("JOSH_ROOM_RESULT_FILE", str(receipt))
    monkeypatch.setattr("josh_room.tls.initialize_system_trust", lambda: None)
    monkeypatch.setattr("josh_room.config.private_config", dict)
    monkeypatch.setattr("josh_room.config.DimensionRegistry",
                        lambda _config: SimpleNamespace(select=lambda _: SimpleNamespace(provider="minio")))
    monkeypatch.setattr("josh_room.instant_edit.managed_edit",
                        lambda *_args, **_kwargs: {"ok": True, "text_b64": content})
    assert main(["room-edit", "open", "demo", "--dimension", "backup", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["text_b64"] == content
    assert not receipt.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="native Room editing requires Linux")
def test_room_file_choices_reads_only_eligible_dimensions(monkeypatch, capsys):
    monkeypatch.setattr("josh_room.tls.initialize_system_trust", lambda: None)
    monkeypatch.setattr("josh_room.config.private_config", dict)
    dimensions = [SimpleNamespace(dimension_id=name, provider=provider)
                  for name, provider in (("r2", "r2"), ("good", "minio"), ("unavailable", "s3"))]
    monkeypatch.setattr("josh_room.config.DimensionRegistry", lambda _config: [(d.dimension_id, d) for d in dimensions])
    calls = []

    def hierarchy(_instance, dimension, _session=None):
        calls.append(dimension.dimension_id)
        if dimension.dimension_id == "unavailable":
            raise ValueError("synthetic unavailable")
        return {"id": "good", "provider": "minio", "rooms": [{
            "id": "synthetic", "latest": "current", "jats": [{"snapshot_id": "previous"}, {"snapshot_id": "current"}],
        }], "catalogs": [{"namespace": "1" * 32}]}

    monkeypatch.setattr("josh_room.instant_edit.room_file_hierarchy", hierarchy)
    assert main(["room-edit", "choices", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == ["good", "unavailable"] and result["partial"] and not result["offer_synthetic_r2"]
    assert result["dimensions"][0]["rooms"][0]["jats"] == [{"snapshot_id": "current"}]
    assert result["dimensions"][0]["catalogs"] == [{"namespace": "1" * 32}]


def test_room_file_session_pins_one_selection_and_disallows_writes(monkeypatch, capsys, tmp_path):
    from io import BytesIO

    from josh_room import instant_edit

    monkeypatch.setattr(instant_edit, "room_file_choices", lambda *_args: {"ok": True, "dimensions": []})
    monkeypatch.setattr("josh_room.config.private_config", dict)
    monkeypatch.setattr("josh_room.config.DimensionRegistry", lambda _config: SimpleNamespace(select=lambda ident: ident))
    calls = []

    def edit(_instance, dimension, room, snapshot, action, stream, *, namespace, session):
        calls.append((dimension, room, snapshot, action, json.load(stream), namespace))
        return {"ok": True, "snapshot_id": "synthetic-pin"}

    monkeypatch.setattr(instant_edit, "managed_edit", edit)
    binding = {"project": "synthetic-room", "dimension": "fixture", "namespace": None}
    body = {"path": "README.md"}
    frames = [
        {"action": "choices"},
        {**binding, "action": "list", "snapshot": "latest", "body": {"path": ".", "offset": 0}},
        {**binding, "action": "open", "snapshot": "other-pin", "body": body},
        {**binding, "action": "commit", "snapshot": "synthetic-pin", "body": body},
        {**binding, "action": "open", "snapshot": "synthetic-pin", "body": body},
        {**binding, "action": "open", "snapshot": "synthetic-pin", "body": body},
        {"action": "close"},
    ]
    stream = BytesIO("".join(json.dumps(frame) + "\n" for frame in frames).encode())
    assert instant_edit.room_file_session(tmp_path, stream) == 0
    results = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["ok"] for row in results] == [True, True, False, False, True, False]
    assert [call[2:4] for call in calls] == [("latest", "list"), ("synthetic-pin", "open")]
    assert instant_edit.room_file_session(tmp_path, BytesIO(b"")) == 2


@pytest.mark.parametrize("override", [None, "snapshot", "namespace", "path", "version", "dimension-config"])
def test_foreground_session_admits_only_the_opened_draft(monkeypatch, capsys, tmp_path, override):
    from io import BytesIO

    from josh_room import instant_edit

    calls = []
    namespace = "1" * 32
    binding = {"project": "synthetic", "dimension": "synthetic-minio", "snapshot": "pin", "namespace": namespace}
    configurations = iter(["verified", "changed" if override == "dimension-config" else "verified"])
    monkeypatch.setattr("josh_room.config.private_config", dict)
    monkeypatch.setattr("josh_room.config.DimensionRegistry",
                        lambda _config: SimpleNamespace(select=lambda _: next(configurations)))

    def edit(_instance, dimension, room, pin, action, stream, *, namespace, session):
        calls.append((dimension, room, pin, action, json.load(stream), namespace))
        return {"ok": True, "snapshot_id": "pin", "version": "opened"}

    monkeypatch.setattr(instant_edit, "managed_edit", edit)
    opened = {**binding, "action": "open", "body": {"path": "README.md"}}
    commit = {**binding, "action": "commit", "body": {"path": "README.md", "version": "opened", "text_b64": "YQ=="}}
    if override in {"snapshot", "namespace"}:
        commit[override] = "2" * 32
    if override in {"path", "version"}:
        commit["body"][override] = "changed"
    stream = BytesIO("".join(json.dumps(frame) + "\n" for frame in [opened, commit, commit]).encode())
    assert instant_edit.room_file_session(tmp_path, stream, foreground=True) == 0
    assert [json.loads(line)["ok"] for line in capsys.readouterr().out.splitlines()] == [True, override is None]
    assert [call[3] for call in calls] == (["open", "commit"] if override is None else ["open"])


def test_extension_controller_returns_stable_encryption_authorization_required_result(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_MODE", "1")
    monkeypatch.setattr("josh_room.cli.initialize_system_trust", lambda: None)
    monkeypatch.setattr("josh_room.cli.load_runtime_session", lambda: False)
    monkeypatch.setattr("josh_room.cli.dispatch", lambda *_args: pytest.fail("dispatch must wait for encryption authorization"))

    assert main(["snapshot", "create", "demo", "--backend", "minio", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error_code"] == "encryption-authorization-required"
    assert result["authorization_purpose"] == "encryption"


def test_default_minio_dimension_requires_encryption_authorization(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.json").write_text(json.dumps({
        "default_dimension": "backup",
        "dimensions": {
            "backup": {
                "display_name": "Backup",
                "provider": "minio",
                "endpoint": "https://minio.example.invalid",
                "bucket": "backup",
                "credential_profile": "minio-profile",
            },
        },
    }))
    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(config))
    args = build_parser().parse_args(["snapshot", "create", "demo"])

    module = __import__("josh_room.cli", fromlist=["_requires_encryption", "_requires_oauth"])
    assert module._requires_encryption(args) is True
    assert module._requires_oauth(args) is False


def test_missing_remote_catalog_is_the_empty_first_run_state(tmp_path, monkeypatch):
    class Backend:
        config = type("Config", (), {"dimension_id": "backup"})()

        def read_catalog(self):
            return None, None

    monkeypatch.setenv("JOSH_ROOM_CONFIG_DIR", str(tmp_path / "config"))
    catalog = __import__("josh_room.cli", fromlist=["load_catalog"]).load_catalog(tmp_path / "instance", Backend())

    assert catalog.body == {"format_version": 2, "dimension_id": "backup", "revision": 0, "projects": {}}


def test_one_off_jat_commands_use_typed_service_without_room_backend(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("josh_room.cli._jat_root", lambda: tmp_path / "jat")
    monkeypatch.setattr(
        "josh_room.cli.run_build",
        lambda jat, source, output, **options: calls.append(("build", jat, source, output, options)) or {"operation": "build"},
    )
    monkeypatch.setattr(
        "josh_room.cli.run_restore",
        lambda jat, haul, destination: calls.append(("restore", jat, haul, destination)) or {"operation": "restore"},
    )
    monkeypatch.setattr(
        "josh_room.cli.run_serve",
        lambda jat, haul, **options: calls.append(("serve", jat, haul, options)) or {"operation": "serve"},
    )
    monkeypatch.setattr(
        "josh_room.cli.run_inspect",
        lambda jat, haul: calls.append(("inspect", jat, haul)) or {"operation": "inspect"},
    )
    monkeypatch.setattr(
        "josh_room.cli.run_extract",
        lambda jat, haul, reference, destination: calls.append(("extract", jat, haul, reference, destination)) or {"operation": "extract"},
    )
    monkeypatch.setattr(
        "josh_room.cli.run_export",
        lambda jat, haul, output: calls.append(("export", jat, haul, output)) or {"operation": "export"},
    )
    monkeypatch.setattr(
        "josh_room.cli.run_copy",
        lambda jat, haul, to, **options: calls.append(("copy", jat, haul, to, options)) or {"operation": "copy"},
    )
    module = __import__("josh_room.cli", fromlist=["dispatch"])

    build = build_parser().parse_args(["jat", "build", "--source", str(tmp_path), "--output", str(tmp_path / "haul"), "--all-images"])
    restore = build_parser().parse_args(["jat", "restore", "--haul", str(tmp_path / "haul"), "--destination", str(tmp_path / "restored")])
    serve = build_parser().parse_args(["jat", "serve", "--haul", str(tmp_path / "haul"), "--mode", "both"])
    inspect = build_parser().parse_args(["jat", "inspect", "--haul", str(tmp_path / "haul")])
    extract = build_parser().parse_args(["jat", "extract", "--haul", str(tmp_path / "haul"), "--reference", "hauler/app:latest", "--destination", str(tmp_path / "out")])
    export = build_parser().parse_args(["jat", "export", "--haul", str(tmp_path / "haul"), "--output", str(tmp_path / "images.tar")])
    copy = build_parser().parse_args(["jat", "copy", "--haul", str(tmp_path / "haul"), "--to", "registry://registry.example.test"])

    assert module.dispatch(build, tmp_path / "instance")["operation"] == "build"
    assert module.dispatch(restore, tmp_path / "instance")["operation"] == "restore"
    assert module.dispatch(serve, tmp_path / "instance")["operation"] == "serve"
    assert module.dispatch(inspect, tmp_path / "instance")["operation"] == "inspect"
    assert module.dispatch(extract, tmp_path / "instance")["operation"] == "extract"
    assert module.dispatch(export, tmp_path / "instance")["operation"] == "export"
    assert module.dispatch(copy, tmp_path / "instance")["operation"] == "copy"
    assert [call[0] for call in calls] == ["build", "restore", "serve", "inspect", "extract", "export", "copy"]
    assert calls[2][3] == {"mode": "both", "fileserver_port": 0, "registry_port": 0, "startup_file": None}
    assert calls[3][2] == tmp_path / "haul"
    assert calls[4][3] == "hauler/app:latest"
    assert calls[6][3] == "registry://registry.example.test"


def test_hydrate_passes_explicit_snapshot_to_operations(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setenv("JOSH_ROOM_IDENTITY", str(tmp_path / "identity"))
    monkeypatch.setattr("josh_room.cli._jat_root", lambda: tmp_path / "jat")
    monkeypatch.setattr("josh_room.cli._backend", lambda *_args: object())
    monkeypatch.setattr(
        "josh_room.cli.hydrate",
        lambda *_args, **kwargs: captured.update(kwargs) or {"snapshot_id": kwargs["snapshot_id"]},
    )
    args = build_parser().parse_args([
        "hydrate", "demo", "--snapshot", "older", "--destination", str(tmp_path / "dest"), "--backend", "r2",
    ])

    result = __import__("josh_room.cli", fromlist=["hydrate_command"]).hydrate_command(args, tmp_path / "instance")

    assert result["snapshot_id"] == "older"
    assert captured["snapshot_id"] == "older"


def test_human_enter_uses_terminal_picker(monkeypatch, capsys):
    monkeypatch.setattr("josh_room.cli.list_projects", lambda _instance, _backend=None: [("demo", "Demo Project")])
    monkeypatch.setattr("builtins.input", lambda _prompt: "1")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    result = main(["enter", "--backend", "local", "--ide", "terminal"])
    assert result == 2
    assert "hydrate" in capsys.readouterr().out


def test_documented_argv_forms_have_stable_json_exit_contract(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("JOSH_ROOM_INSTANCE", str(tmp_path / "instance"))
    monkeypatch.setattr("josh_room.cli.ensure_runtime_session", lambda **_kwargs: None)
    cases = [
        (["doctor", "--json"], 2),
        (["projects", "list", "--json"], 2),
        (["rooms", "remove", "demo", "--json"], 2),
        (["snapshots", "list", "demo", "--json"], 2),
        (["snapshot", "create", "demo", "--source", str(tmp_path), "--backend", "r2", "--json"], 2),
        (["hydrate", "demo", "--destination", str(tmp_path / "dest"), "--ide", "terminal", "--json"], 2),
        (["enter", "demo", "--ide", "terminal", "--json"], 2),
    ]
    for argv, expected in cases:
        assert main(argv) == expected
        assert isinstance(json.loads(capsys.readouterr().out), dict)
    assert main(["doctor"]) == 2
    assert capsys.readouterr().out.startswith("error: ")


def test_mixed_provider_copy_requires_distinct_r2_and_minio_material(monkeypatch, tmp_path):
    args = build_parser().parse_args([
        "snapshot", "copy", "room", "--source-dimension", "r2",
        "--destination-dimension", "archive", "--destination-room", "copy", "--json",
    ])
    dimensions = {
        "r2": type("Dimension", (), {"provider": "r2", "dimension_id": "r2"})(),
        "archive": type("Dimension", (), {"provider": "minio", "dimension_id": "archive"})(),
    }
    monkeypatch.setattr(cli, "private_config", dict)
    monkeypatch.setattr(cli, "DimensionRegistry", lambda _config: type("Registry", (), {"select": lambda _self, name: dimensions[name]})())
    monkeypatch.setattr(cli, "_backend", lambda provider, *_args: type("Backend", (), {"provider": provider})())
    monkeypatch.setattr(cli, "_identity", lambda: tmp_path / "r2.identity")
    monkeypatch.setattr(cli, "resolve_encryption_material", lambda dimension, *_args, **_kwargs: (
        pytest.fail("R2 must not resolve MinIO material") if dimension.provider == "r2" else type(
            "Material", (), {
                "identity": tmp_path / "minio.identity",
                "recipient": "minio-recipient",
                "encryption_domain_id": "11111111-1111-4111-8111-111111111111",
                "key_generation": 1,
                "keyset": type("Keyset", (), {"recovery_recipients": ()})(),
            }
        )()
    ))
    from josh_room.catalog import Catalog

    digest = "a" * 64
    source_catalog = Catalog.empty("r2").add_snapshot(
        "room", "Room", {
            "snapshot_id": "legacy-01", "object_key": f"objects/sha256/{digest}",
            "ciphertext_sha256": digest, "ciphertext_size": 10,
            "created_at": "2026-10-02T12:00:00+00:00", "workspace_fingerprint": "b" * 64,
        }
    )
    monkeypatch.setattr(cli, "_read_remote_catalog", lambda *_args, **_kwargs: (source_catalog, "etag"))
    monkeypatch.setattr(cli, "copy_snapshot_stream", lambda *_args, **_kwargs: {"ok": True})

    assert cli.dispatch(args, tmp_path / "instance")["ok"] is True


def test_mixed_provider_copy_authorizes_only_the_r2_side(monkeypatch, tmp_path):
    config = {
        "dimensions": {
            "archive": {
                "display_name": "Archive", "provider": "minio",
                "endpoint": "https://minio.example.invalid", "bucket": "archive",
                "credential_profile": "archive-profile",
            },
            "cloud": {
                "display_name": "Cloud", "provider": "r2",
                "endpoint": "https://r2.example.invalid", "bucket": "cloud",
                "credential_profile": "cloud-profile",
            },
        },
    }
    events = []
    monkeypatch.setattr(cli, "private_config", lambda: config)
    monkeypatch.setattr(
        cli,
        "load_runtime_session",
        lambda *, require_r2=False: events.append("r2-session" if require_r2 else "runtime-session") or True,
    )
    monkeypatch.setattr(cli, "ensure_runtime_session", lambda **_kwargs: pytest.fail("normal R2 Copy must not start OAuth"))
    monkeypatch.setattr(cli, "initialize_system_trust", lambda: None)
    monkeypatch.setattr(cli, "_backend", lambda provider, *_args: type("Backend", (), {"provider": provider})())
    monkeypatch.setattr(cli, "_identity", lambda: tmp_path / "r2.identity")
    monkeypatch.setattr(cli, "resolve_encryption_material", lambda dimension, *_args, **_kwargs: (
        None if dimension.provider == "r2" else type(
            "Material", (), {
                "identity": tmp_path / "minio.identity",
                "recipient": "minio-recipient",
                "encryption_domain_id": "11111111-1111-4111-8111-111111111111",
                "key_generation": 1,
                "keyset": type("Keyset", (), {"recovery_recipients": ()})(),
            }
        )()
    ))
    from josh_room.catalog import Catalog

    digest = "a" * 64
    source_catalog = Catalog.empty("archive").add_snapshot(
        "room", "Room", {
            "snapshot_id": "legacy-01", "object_key": f"objects/sha256/{digest}",
            "ciphertext_sha256": digest, "ciphertext_size": 10,
            "created_at": "2026-10-02T12:00:00+00:00", "workspace_fingerprint": "b" * 64,
        }
    )
    monkeypatch.setattr(cli, "_read_remote_catalog", lambda *_args, **_kwargs: (source_catalog, "etag"))
    monkeypatch.setattr(cli, "copy_snapshot_stream", lambda *_args, **_kwargs: {"ok": True})

    assert cli.main([
        "snapshot", "copy", "room", "--source-dimension", "archive",
        "--destination-dimension", "cloud", "--destination-room", "copy", "--json",
    ]) == 0
    assert events == ["runtime-session", "r2-session"]


def test_json_cli_output_sanitizes_catalog_objects_and_private_values(capsys):
    from josh_room.catalog import Catalog

    cli.emit(
        {"ok": True, "catalog": Catalog.empty(), "identity": "AGE-SECRET-KEY-synthetic"},
        True,
    )

    result = json.loads(capsys.readouterr().out)
    assert "AGE-SECRET-KEY-synthetic" not in json.dumps(result)
    assert "catalog" not in result or isinstance(result["catalog"], dict)


def test_selected_minio_operation_consumes_the_bounded_encryption_handoff(monkeypatch, tmp_path):
    args = build_parser().parse_args(["projects", "list", "--backend", "minio", "--json"])
    handoff = tmp_path / "handoff"
    handoff.write_text("AGE-SECRET-KEY-synthetic\n")
    captured = {}
    material = type("Material", (), {
        "identity": handoff,
        "recipient": "recipient",
        "encryption_domain_id": "11111111-1111-4111-8111-111111111111",
        "keyset": type("Keyset", (), {"recovery_recipients": ()})(),
    })()
    monkeypatch.setenv("JOSH_ROOM_ENCRYPTION_MATERIAL", str(handoff))
    monkeypatch.setattr(cli, "_effective_dimension", lambda _args: type("Dimension", (), {"provider": "minio"})())
    monkeypatch.setattr(cli, "_backend_for_args", lambda *_args: object())
    monkeypatch.setattr(cli, "resolve_encryption_material", lambda *_args, **kwargs: captured.update(kwargs) or material)

    with cli._selected_encryption_environment(args, tmp_path / "instance"):
        pass

    assert captured["identity_path"] == handoff
    assert captured["require_existing_identity"] is True


def test_encryption_initialize_does_not_leave_identity_environment_or_file(monkeypatch, tmp_path):
    identity_path = tmp_path / "scoped-identity"
    identity_path.write_text("AGE-SECRET-KEY-synthetic\n")
    args = build_parser().parse_args([
        "encryption", "initialize", "--dimension", "archive", "--recovery-recipient", "recovery", "--json",
    ])
    material = type("Material", (), {
        "identity": identity_path,
        "encryption_domain_id": "11111111-1111-4111-8111-111111111111",
        "key_generation": 1,
        "recipient": "operational",
        "keyset": type("Keyset", (), {"recovery_recipients": ("recovery",)})(),
    })()
    dimension = type("Dimension", (), {
        "provider": "minio", "dimension_id": "archive",
    })()
    monkeypatch.setattr(cli, "private_config", dict)
    monkeypatch.setattr(cli, "DimensionRegistry", lambda _config: type(
        "Registry", (), {"select": lambda _self, _name: dimension}
    )())
    monkeypatch.setattr(cli, "_backend", lambda *_args: object())
    monkeypatch.setattr(cli, "ensure_minio_domain", lambda *_args, **_kwargs: material)
    monkeypatch.delenv("JOSH_ROOM_IDENTITY", raising=False)
    monkeypatch.delenv("JOSH_ROOM_ENCRYPTION_MATERIAL", raising=False)
    monkeypatch.delenv("JOSH_ROOM_SELECTED_RECIPIENTS", raising=False)

    result = cli.dispatch(args, tmp_path / "instance")

    assert result["state"] == "ready"
    assert not identity_path.exists()
    assert "JOSH_ROOM_IDENTITY" not in os.environ
    assert "JOSH_ROOM_ENCRYPTION_MATERIAL" not in os.environ
    assert "JOSH_ROOM_SELECTED_RECIPIENTS" not in os.environ


def test_encryption_initialize_keeps_only_the_explicit_material_handoff(tmp_path, monkeypatch):
    material_handoff = tmp_path / "operational.identity"
    recovery_handoff = tmp_path / "recovery.identity"
    args = build_parser().parse_args([
        "encryption", "initialize", "--dimension", "archive",
        "--recovery-handoff", str(recovery_handoff),
        "--material-handoff", str(material_handoff), "--json",
    ])
    dimension = SimpleNamespace(provider="minio", dimension_id="archive")

    monkeypatch.setattr(cli, "private_config", dict)
    monkeypatch.setattr(cli, "DimensionRegistry", lambda _config: SimpleNamespace(select=lambda _name: dimension))
    monkeypatch.setattr(cli, "_backend", lambda *_args: object())

    def ensure(_dimension, _backend, **kwargs):
        identity_path = kwargs["identity_path"]
        identity_path.write_text("AGE-SECRET-KEY-synthetic\n")
        identity_path.chmod(0o600)
        return SimpleNamespace(
            identity=identity_path,
            encryption_domain_id="11111111-1111-4111-8111-111111111111",
            key_generation=1,
        )

    monkeypatch.setattr(cli, "ensure_minio_domain", ensure)

    result = cli.dispatch(args, tmp_path / "instance")

    assert result["state"] == "ready"
    assert material_handoff.read_text() == "AGE-SECRET-KEY-synthetic\n"


def test_resume_reconciles_published_cutover_before_legacy_identity(monkeypatch, tmp_path):
    args = build_parser().parse_args(["encryption", "resume", "--dimension", "archive", "--json"])
    dimension = SimpleNamespace(provider="minio", dimension_id="archive")
    material_path = tmp_path / "scoped-identity"
    material = SimpleNamespace(
        identity=material_path,
        encryption_domain_id="11111111-1111-4111-8111-111111111111",
        key_generation=1,
        recipient="recipient",
        keyset=SimpleNamespace(recovery_recipients=("recovery",)),
    )

    monkeypatch.setattr(cli, "private_config", dict)
    monkeypatch.setattr(cli, "DimensionRegistry", lambda _config: SimpleNamespace(select=lambda _name: dimension))
    monkeypatch.setattr(cli, "_backend", lambda *_args: object())

    def resolve(_dimension, _backend, **kwargs):
        identity_path = kwargs["identity_path"]
        identity_path.write_text("AGE-SECRET-KEY-synthetic\n")
        identity_path.chmod(0o600)
        return SimpleNamespace(**{**material.__dict__, "identity": identity_path})

    monkeypatch.setattr(cli, "_keyset_from_backend", lambda *_args: material.keyset)
    monkeypatch.setattr(cli, "resolve_encryption_material", resolve)
    monkeypatch.setattr(cli, "_read_journal", lambda *_args: (None, None))
    monkeypatch.setattr(cli, "reconcile_encryption_migration", lambda *_args, **_kwargs: {"ok": True, "status": "committed"}, raising=False)
    monkeypatch.setattr(cli, "_legacy_migration_identity", lambda *_args, **_kwargs: pytest.fail("restart reconciliation must not require the legacy identity"))

    result = cli.dispatch(args, tmp_path / "instance")

    assert result == {"ok": True, "status": "committed"}
    assert not material_path.exists()


def test_dimension_hierarchy_cleans_controller_created_identity(tmp_path, monkeypatch):
    dimension = SimpleNamespace(provider="minio", dimension_id="archive")
    captured = {}
    material = SimpleNamespace(
        identity=None,
        encryption_domain_id="11111111-1111-4111-8111-111111111111",
        key_generation=1,
        recipient="recipient",
        keyset=SimpleNamespace(recovery_recipients=("recovery",)),
    )

    monkeypatch.setattr(cli, "_backend", lambda *_args: SimpleNamespace(read_catalog=lambda: (None, None)))

    def resolve(_dimension, _backend, **kwargs):
        captured["identity_path"] = kwargs["identity_path"]
        captured["identity_path"].write_text("AGE-SECRET-KEY-synthetic\n")
        captured["identity_path"].chmod(0o600)
        return SimpleNamespace(**{**material.__dict__, "identity": captured["identity_path"]})

    monkeypatch.setattr(cli, "resolve_encryption_material", resolve)
    monkeypatch.setattr(cli, "encryption_status", lambda *_args: {"state": "ready"})
    monkeypatch.setattr(cli, "_dimension_hierarchy", lambda *_args: {"id": "archive", "rooms": []})

    result = cli._dimension_hierarchy_with_encryption(tmp_path / "instance", dimension)

    assert result["encryption_state"] == "ready"
    assert not captured["identity_path"].exists()


def test_json_result_redacts_private_material_inside_error_text():
    safe = cli._bounded_json_result({
        "ok": False,
        "error": "controller rejected AGE-SECRET-KEY-synthetic for age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq",
    })

    serialized = json.dumps(safe)
    assert "AGE-SECRET-KEY-synthetic" not in serialized
    assert "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq" not in serialized


def test_enter_launches_selected_ide_after_hydration(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setenv("JOSH_ROOM_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr("josh_room.cli.hydrate_command", lambda _args, _instance, _backend=None: {"ok": True, "destination": str(tmp_path / "demo")})
    monkeypatch.setattr("josh_room.cli.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("josh_room.cli._launch_ide", lambda executable, destination: launched.append((executable, destination)))
    args = argparse.Namespace(command="enter", project="demo", snapshot="latest", ide="vscode-insiders", backend="local", json=False)
    result = __import__("josh_room.cli", fromlist=["dispatch"]).dispatch(args, tmp_path / "instance")
    assert result["launch"] == "code-insiders"
    assert launched == [("/usr/bin/code-insiders", tmp_path / "demo")]


def test_projects_list_passes_selected_backend_to_catalog(tmp_path, monkeypatch):
    selected = object()
    monkeypatch.setattr("josh_room.cli._backend", lambda name, _instance: selected if name == "r2" else None)
    monkeypatch.setattr("josh_room.cli.list_projects", lambda _instance, backend=None: [("demo", "Demo")] if backend is selected else [])
    args = argparse.Namespace(command="projects", project_command="list", backend="r2", json=True)
    result = __import__("josh_room.cli", fromlist=["dispatch"]).dispatch(args, tmp_path)
    assert result["projects"] == [{"id": "demo", "display_name": "Demo"}]


def test_snapshot_create_preserves_human_room_name(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr("josh_room.cli._recipients", lambda: ["age1daily", "age1recovery"])
    monkeypatch.setattr("josh_room.cli._jat_root", lambda: tmp_path / "jat")
    monkeypatch.setattr("josh_room.cli._backend", lambda _name, _instance: object())

    def create(_instance, project_id, _source, _jat, _recipients, _backend, display_name=None, **_kwargs):
        captured.update(project_id=project_id, display_name=display_name)
        return {"project_id": project_id, "snapshot_id": "synthetic"}

    monkeypatch.setattr("josh_room.cli.create_snapshot", create)
    args = build_parser().parse_args(
        ["snapshot", "create", "RCC Action Server Quattro 4-2", "--source", str(tmp_path), "--backend", "r2"]
    )
    result = __import__("josh_room.cli", fromlist=["dispatch"]).dispatch(args, tmp_path / "instance")
    assert result["ok"] is True
    assert captured == {
        "project_id": "rcc-action-server-quattro-4-2",
        "display_name": "RCC Action Server Quattro 4-2",
    }


def test_snapshot_create_defaults_source_to_current_workspace(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("josh_room.cli._recipients", lambda: ["age1daily", "age1recovery"])
    monkeypatch.setattr("josh_room.cli._jat_root", lambda: tmp_path / "jat")
    monkeypatch.setattr("josh_room.cli._backend", lambda _name, _instance: object())
    monkeypatch.setattr(
        "josh_room.cli.create_snapshot",
        lambda _instance, _project, source, *_args, **_kwargs: captured.update(source=source) or {"snapshot_id": "one"},
    )

    __import__("josh_room.cli", fromlist=["dispatch"]).dispatch(
        build_parser().parse_args(["snapshot", "create", "Demo", "--backend", "r2"]),
        tmp_path / "instance",
    )

    assert captured["source"] == tmp_path


def test_workspace_root_detects_clean_room_parent(tmp_path, monkeypatch):
    room = tmp_path / "room"
    room.mkdir()
    monkeypatch.chdir(room)
    monkeypatch.delenv("JOSH_ROOM_WORKSPACE_ROOT", raising=False)
    monkeypatch.setattr("josh_room.cli._configured", dict)

    assert _workspace_root() == tmp_path


def test_tar_capability_finds_capable_host_tar_without_homebrew(monkeypatch):
    paths = {"gtar": "/tools/gtar", "tar": None, "brew": "/brew/bin/brew"}
    monkeypatch.setattr("josh_room.cli.shutil.which", lambda name: paths.get(name))

    def run(argv, **_kwargs):
        if argv[0] == "/tools/gtar":
            return __import__("subprocess").CompletedProcess(argv, 0, "--zstd", "")
        return __import__("subprocess").CompletedProcess(argv, 0, "BusyBox", "")

    monkeypatch.setattr("josh_room.cli.subprocess.run", run)
    assert _tar_capable() is True

"""The optional Linux interpreter must never turn preparation into approval."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from josh_room import save_session

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux private fork session")


def packet(root, phase, *, catalog=False):
    directory = root / phase
    directory.mkdir(mode=0o700)
    handoff = {}
    for key, filename in save_session._FILES.items():
        path = directory / filename
        if key != "JOSH_ROOM_RESULT_FILE":
            path.touch(mode=0o600)
        handoff[key] = str(path)
    command = "plan-whole-catalog-save" if catalog else "plan-child-save"
    args = ["composition", command, "--dimension", "synthetic", "--namespace", "test", "--operation-id", "op"]
    if catalog:
        args.extend(["--workspace", str(root), "--parent-room", "parent", "--parent-snapshot", "before"])
    else:
        args.extend(["--room", "child", "--child-snapshot", "before", "--workspace", str(root)])
    if phase == "apply":
        args[1] = "save-whole-catalog" if catalog else "save-child"
        args.extend(["--approve", "a" * 64])
    return {"args": args, "files": handoff}


@pytest.mark.parametrize("catalog", [False, True])
def test_review_is_bound_to_the_original_workspace_and_exact_arguments(tmp_path, catalog):
    plan = packet(tmp_path, "preview", catalog=catalog)
    plan["args"].extend(["--component-options", "{}"])
    assert save_session._request(plan, str(tmp_path))[0] == plan["args"]
    with pytest.raises(ValueError):
        save_session._request(plan, str(tmp_path / "other"))
    apply = packet(tmp_path, "apply", catalog=catalog)
    with pytest.raises(ValueError):
        save_session._request(apply, str(tmp_path))
    expected = list(apply["args"])
    for index in range(1, len(expected), 2):
        apply["args"] = expected.copy()
        apply["args"][index] += "-other"
        with pytest.raises(ValueError):
            save_session._request(apply, str(tmp_path), expected)


@pytest.mark.parametrize("damage", ["unknown", "file-mode", "directory-mode", "symlink", "existing", "different"])
def test_reject_unsafe_handoffs(tmp_path, damage):
    plan = packet(tmp_path, "preview")
    files = plan["files"]
    private = Path(files["JOSH_ROOM_ENCRYPTION_MATERIAL"])
    if damage == "unknown":
        files["PYTHONPATH"] = str(tmp_path)
    elif damage == "file-mode":
        private.chmod(0o644)
    elif damage == "directory-mode":
        private.parent.chmod(0o755)
    elif damage == "symlink":
        private.unlink()
        private.symlink_to(files["JOSH_ROOM_PROGRESS_FILE"])
    elif damage == "existing":
        Path(files["JOSH_ROOM_RESULT_FILE"]).touch()
    elif damage == "different":
        files["JOSH_ROOM_RESULT_FILE"] = str(tmp_path / "result.json")
    with pytest.raises(ValueError):
        save_session._request(plan, str(tmp_path))


def run_session(root, requests, **extra):
    package = Path(save_session.__file__).resolve().parents[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "PYTHONPATH": str(package), "CONDA_PREFIX": sys.prefix,
               "JOSH_ROOM_EXTENSION_MODE": "1", "JOSH_ROOM_CONTROLLER_ARTIFACT": "sha256:" + "b" * 64,
               "JOSH_ROOM_CONTROLLER_ROOT": str(package), "JOSH_ROOM_WORKSPACE_ROOT": str(root)}
    # Exercise the real session, fork, pipe, result files and child exit code.
    # The synthetic command records whether any prior phase state leaked.
    code = """
import json, os
from pathlib import Path
from josh_room import cli, save_session

def phase(args):
    if args[0] == "encryption":
        assert "JOSH_ROOM_IDENTITY" not in os.environ and "JOSH_ROOM_ENCRYPTION_MATERIAL" not in os.environ
        os.environ["PHASE_STATE"] = "status"
        Path(os.environ["JOSH_ROOM_RESULT_FILE"]).write_text('{"ok":true,"state":"ready"}')
        return 0
    assert os.environ["JOSH_ROOM_IDENTITY"] == os.environ["JOSH_ROOM_ENCRYPTION_MATERIAL"]
    assert "PHASE_STATE" not in os.environ
    os.environ["PHASE_STATE"] = "must not leak"
    target = Path(os.environ["JOSH_ROOM_RESULT_FILE"])
    assert target.parent.name == ("preview" if args[1].startswith("plan-") else "apply")
    target.write_text(json.dumps({"ok": True, "approval_sha256": "a" * 64, "pid": os.getpid()}))
    return int(os.environ.get("PHASE_EXIT", "0"))

cli.main = phase
raise SystemExit(save_session.serve_save())
"""
    return subprocess.run([sys.executable, "-B", "-c", code], cwd=root, env={**env, **extra},
                          input="".join(json.dumps(request) + "\n" for request in requests),
                          capture_output=True, text=True, timeout=20, check=False)


@pytest.mark.parametrize("catalog", [False, True])
def test_one_clean_parent_two_isolated_children_and_no_secret_output(tmp_path, catalog):
    requests = [packet(tmp_path, phase, catalog=catalog) for phase in ("preview", "apply")]
    result = run_session(tmp_path, requests)
    assert result.returncode == 0, result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        {"save": 1, "stage": "ready"}, {"save": 1, "stage": "review"},
    ]
    records = [json.loads(Path(request["files"]["JOSH_ROOM_RESULT_FILE"]).read_bytes()) for request in requests]
    assert records[0]["pid"] != records[1]["pid"]


@pytest.mark.parametrize("mode", ["inherited", "wrong-approval", "stop-after-preview", "nonzero"])
def test_preparation_never_approves_a_write(tmp_path, mode):
    plan, apply = packet(tmp_path, "preview"), packet(tmp_path, "apply")
    if mode == "wrong-approval":
        apply["args"][-1] = "b" * 64
    extra = {"inherited": {"JOSH_ROOM_PROVIDER_CREDENTIALS": "forbidden"}, "nonzero": {"PHASE_EXIT": "2"}}
    result = run_session(tmp_path, [plan] if mode == "stop-after-preview" else [plan, apply], **extra.get(mode, {}))
    assert result.returncode == {"stop-after-preview": 0, "nonzero": 2}.get(mode, 70)
    assert Path(plan["files"]["JOSH_ROOM_RESULT_FILE"]).exists() == (mode != "inherited")
    assert not Path(apply["files"]["JOSH_ROOM_RESULT_FILE"]).exists()


@pytest.mark.parametrize("case", ["ok", "other-dimension", "repeat", "has-key", "unexpected-flag"])
def test_optional_status_can_only_precede_one_preview_for_the_same_dimension(tmp_path, case):
    status = packet(tmp_path, "status")
    status["args"] = ["encryption", "status", "--dimension", "synthetic"]
    if case != "has-key":
        del status["files"]["JOSH_ROOM_ENCRYPTION_MATERIAL"]
    if case == "unexpected-flag":
        status["args"].append("--help")
    plan, apply = packet(tmp_path, "preview"), packet(tmp_path, "apply")
    if case == "other-dimension":
        status["args"][-1] = "other"
    if case == "repeat":
        plan["args"] = status["args"]
        del plan["files"]["JOSH_ROOM_ENCRYPTION_MATERIAL"]
    result = run_session(tmp_path, [status, plan, apply])
    assert result.returncode == (0 if case == "ok" else 70)
    assert Path(apply["files"]["JOSH_ROOM_RESULT_FILE"]).exists() == (case == "ok")
    assert Path(status["files"]["JOSH_ROOM_RESULT_FILE"]).exists() == (case not in {"has-key", "unexpected-flag"})

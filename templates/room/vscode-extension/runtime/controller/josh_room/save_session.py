"""One managed preview and its confirmed Save, over inherited private pipes."""

import json
import os
import re
import signal
import stat
import sys
import threading
from pathlib import Path

_LIMIT = 256 * 1024
_PHASES = {
    "plan-child-save": ("save-child", "--room", "--child-snapshot"),
    "plan-whole-catalog-save": ("save-whole-catalog", "--parent-room", "--parent-snapshot"),
}
_FILES = {
    "JOSH_ROOM_PROGRESS_FILE": "events.jsonl",
    "JOSH_ROOM_RESULT_FILE": "result.json",
    "JOSH_ROOM_ENCRYPTION_MATERIAL": "material.identity",
    "JOSH_ROOM_PROVIDER_CREDENTIALS": "credentials.json",
}
_PUBLIC = {"JOSH_ROOM_SELECTED_DOMAIN", "JOSH_ROOM_SELECTED_RECIPIENTS"}


def _read(timeout):
    signal.alarm(timeout)
    try:
        packet = sys.stdin.buffer.readline(_LIMIT + 1)
    finally:
        signal.alarm(0)
    if not packet:
        return None
    if len(packet) > _LIMIT or not packet.endswith(b"\n"):
        raise ValueError
    return json.loads(packet)


def _request(packet, workspace, expected=None, *, allow_status=False):
    if not isinstance(packet, dict) or packet.keys() != {"args", "files"}:
        raise ValueError
    args, files = packet["args"], packet["files"]
    if not isinstance(args, list) or not all(isinstance(value, str) and "\0" not in value for value in args):
        raise ValueError
    if allow_status and args[:3] == ["encryption", "status", "--dimension"]:
        if (len(args) != 4 or not args[3] or args[3].startswith("-") or not isinstance(files, dict)
                or not files.keys() <= {"JOSH_ROOM_PROGRESS_FILE", "JOSH_ROOM_RESULT_FILE",
                                        "JOSH_ROOM_PROVIDER_CREDENTIALS"}):
            raise ValueError
    elif expected is None:
        if len(args) not in (14, 16) or args[0] != "composition" or args[1] not in _PHASES:
            raise ValueError
        _, room, snapshot = _PHASES[args[1]]
        flags = ["--dimension", "--namespace", "--operation-id"]
        if args[1] == "plan-child-save":
            flags.extend((room, snapshot, "--workspace"))
        else:
            flags.extend(("--workspace", room, snapshot))
        if len(args) == 16:
            flags.append("--component-options")
        if args[2::2] != flags or args[3 + 2 * flags.index("--workspace")] != workspace:
            raise ValueError
    elif args != expected:
        raise ValueError
    if (not isinstance(files, dict) or not {"JOSH_ROOM_PROGRESS_FILE", "JOSH_ROOM_RESULT_FILE"} <= files.keys()
            or not files.keys() <= _FILES.keys() | _PUBLIC):
        raise ValueError
    for key, value in files.items():
        if not isinstance(value, str) or "\0" in value:
            raise ValueError
        if key in _PUBLIC:
            continue
        target = Path(value)
        directory = target.parent.stat(follow_symlinks=False)
        if (target.name != _FILES[key] or not target.is_absolute() or not stat.S_ISDIR(directory.st_mode)
                or directory.st_uid != os.getuid() or directory.st_mode & 0o077):
            raise ValueError
        if key == "JOSH_ROOM_RESULT_FILE":
            if os.path.lexists(target):
                raise ValueError
        else:
            info = target.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError
    if Path(files["JOSH_ROOM_PROGRESS_FILE"]).parent != Path(files["JOSH_ROOM_RESULT_FILE"]).parent:
        raise ValueError
    return args, files


def _run_phase(main, args, files):
    # Secrets, provider clients, file descriptors and authorization state never
    # survive a phase. Only the credential-free interpreter waits for review.
    if threading.active_count() != 1 or len(os.listdir("/proc/self/task")) != 1:
        raise RuntimeError
    pid = os.fork()
    if pid == 0:
        with open(os.devnull, "r+b", buffering=0) as null:
            os.dup2(null.fileno(), 0)
            os.dup2(null.fileno(), 1)
        os.environ.update(files)
        if "JOSH_ROOM_ENCRYPTION_MATERIAL" in files:
            os.environ["JOSH_ROOM_IDENTITY"] = files["JOSH_ROOM_ENCRYPTION_MATERIAL"]
        sys.argv[1:] = [*args, "--json"]
        try:
            code = main(sys.argv[1:])
        except BaseException:  # noqa: BLE001 - a failed fork must exit without rejoining the parent's protocol
            code = 70
        raise SystemExit(code)
    _, status = os.waitpid(pid, 0)
    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 70


def serve_save():
    if (sys.platform != "linux" or os.environ.get("JOSH_ROOM_EXTENSION_MODE") != "1"
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", os.environ.get("JOSH_ROOM_CONTROLLER_ARTIFACT", ""))
            or os.environ.get("JOSH_ROOM_CONTROLLER_ROOT") != str(Path(__file__).resolve().parents[1])
            or os.environ.get("CONDA_PREFIX") != sys.prefix
            or any(key in os.environ for key in _FILES.keys() | _PUBLIC | {"JOSH_ROOM_IDENTITY"})
            or sys.stdin.isatty() or sys.stdout.isatty()):
        return 70
    workspace = os.environ.get("JOSH_ROOM_WORKSPACE_ROOT")
    if not workspace or not Path(workspace).is_absolute():
        return 70
    import boto3  # noqa: F401

    from . import composition_updates  # noqa: F401 - warm the actual Save path before reading any credentials
    from .cli import main

    if threading.active_count() != 1 or len(os.listdir("/proc/self/task")) != 1:
        return 70
    print('{"save":1,"stage":"ready"}', flush=True)
    try:
        packet = _read(90)
        if packet is None:
            return 0
        args, files = _request(packet, workspace, allow_status=True)
        if args[0] == "encryption":
            status = _run_phase(main, args, files)
            if status:
                return status
            dimension = args[3]
            del args, files, packet
            print('{"save":1,"stage":"checked"}', flush=True)
            packet = _read(90)
            if packet is None:
                return 0
            args, files = _request(packet, workspace)
            if args[3] != dimension:
                raise ValueError
        status = _run_phase(main, args, files)
        if status:
            return status
        result = json.loads(Path(files["JOSH_ROOM_RESULT_FILE"]).read_bytes())
        approval = result.get("approval_sha256")
        if result.get("ok") is not True or not isinstance(approval, str) or not re.fullmatch("[0-9a-f]{64}", approval):
            return 70
        expected = ["composition", _PHASES[args[1]][0], *args[2:], "--approve", approval]
        del args, packet, files, result
        print('{"save":1,"stage":"review"}', flush=True)
        packet = _read(120)
        if packet is None:
            return 0
        args, files = _request(packet, workspace, expected)
        return _run_phase(main, args, files)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return 70

"""Run the JAT release in a fresh native home before admitting its Room pins."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.jat_runtime_candidate import source_digest, validate_candidate


def controller_digest(runtime: Path) -> str:
    directory = runtime / "controller"
    files = {}
    if directory.is_symlink() or not (directory / "josh_room/__main__.py").is_file():
        raise ValueError("installed controller is missing")
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("unexpected link in controller")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            files[path.relative_to(directory).as_posix()] = path.read_bytes()
    return source_digest(files)


def controller_pin(runtime: Path) -> dict[str, str]:
    probe = runtime / "verify_prefix.py"
    if probe.is_symlink() or not probe.is_file():
        raise ValueError("installed runtime verifier is missing or linked")
    return {"source_sha256": controller_digest(runtime), "probe_sha256": hashlib.sha256(probe.read_bytes()).hexdigest()}


def _identity(root, lane, source_sha, rcc, jat):
    runtime = root / "vscode-extension/runtime"
    pin = jat["environment_artifacts"][lane]
    controller = controller_pin(runtime)
    return {
        "source": source_sha, "platform": lane, "rcc_version": rcc["version"],
        "rcc_sha256": rcc["platforms"][lane]["sha256"],
        "controller_sha256": controller["source_sha256"],
        "probe_sha256": controller["probe_sha256"],
        "smoke_sha256": hashlib.sha256((root / "scripts/controller_crypto_smoke.py").read_bytes()).hexdigest(),
        "jat_source": jat["source_sha"], "archive_sha256": pin["archive"]["sha256"],
        "artifact_digest": pin["digest"], "specification_digest": pin["specification_digest"],
        "verified_shared_runtime": pin["verified_shared_runtime"],
    }


def validate_receipt(receipt, root, lane, source_sha, rcc, jat):
    identity = _identity(root, lane, source_sha, rcc, jat)
    if any(receipt.get(k) != v for k, v in identity.items()):
        raise ValueError(f"stale or mismatched {lane} shared runtime receipt")
    for step in ("acquire", "prefix", "controller", "reuse"):
        execution = receipt.get(step)
        if (not isinstance(execution, dict) or execution.get("verified") is not True
                or execution.get("artifact") != identity["artifact_digest"]
                or type(execution.get("exit")) is not int or execution["exit"] != 0):
            raise ValueError(f"{lane} shared runtime failed {step}")


def _download(pin, destination):
    with urllib.request.urlopen(pin["url"], timeout=180) as response, destination.open("xb") as stream:
        shutil.copyfileobj(response, stream)
    with destination.open("rb") as stream:
        if (destination.stat().st_size != pin["size"]
                or hashlib.file_digest(stream, "sha256").hexdigest() != pin["sha256"]):
            raise ValueError("native release asset does not match verified checksum and size")


def qualify(root, source_sha, rcc, jat, work):
    if platform.machine().lower() not in {"x86_64", "amd64"} or sys.platform not in {"linux", "win32"}:
        raise ValueError("unsupported native qualification platform")
    lane = f"{sys.platform}-x64"
    validate_candidate(jat, expected_rcc=rcc)
    if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip() != source_sha:
        raise ValueError("native qualification checkout differs from the requested source")
    record = _identity(root, lane, source_sha, rcc, jat)
    pin = jat["environment_artifacts"][lane]
    runtime = root / "vscode-extension/runtime"
    executable = work / rcc["platforms"][lane]["asset"]
    archive = work / "shared.rcca"
    _download(rcc["platforms"][lane], executable)
    executable.chmod(0o700)
    _download(pin["archive"], archive)
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "COMSPEC", "PATHEXT",
                                      "TEMP", "TMP", "TMPDIR", "LANG") if k in os.environ}
    env.update(HOME=str(work), USERPROFILE=str(work), RCC_HOLOTREE_MODE="private",
               ROBOCORP_HOME=str(work / "robocorp"), PYTHONPATH=str(runtime / "controller"),
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONSAFEPATH="1",
               JOSH_ROOM_CONTROLLER_ARTIFACT=pin["digest"], JOSH_ROOM_EXTENSION_MODE="1",
               JOSH_ROOM_CONTROLLER_ROOT=str(runtime / "controller"), JOSH_ROOM_VERIFY_RESTIC_READER="1",
               JOSH_ROOM_VERIFY_STARTUP="1" if lane == "linux-x64" else "0")

    def run(*args):
        return subprocess.check_output([str(executable), *args], cwd=work, env=env, timeout=900)

    if run("version").decode().strip() != rcc["version"]:
        raise ValueError("native RCC version differs from its release")

    def verify(step, output):
        value = json.loads(output)
        record[step] = {"verified": value["verification"]["valid"], "artifact": value["artifactDigest"],
                        "exit": 0 if step in {"acquire", "reuse"} else value["exitCode"]}
        if record[step] != {"verified": True, "artifact": pin["digest"], "exit": 0}:
            raise ValueError(f"failed {step} of shared runtime qualification")

    verify("acquire", run("--no-build", "env", "acquire", "--archive", str(archive), "--permissive-local", "--json"))
    archive.unlink()
    for step, command in (
        ("prefix", ["-I", str(runtime / "verify_prefix.py"), json.dumps(pin["verified_shared_runtime"])]),
        ("controller", [str(root / "scripts/controller_crypto_smoke.py")]),
    ):
        receipt = work / f"{step}.json"
        run("--no-build", "env", "exec", "--artifact", pin["digest"], "--permissive-local",
            "--receipt-file", str(receipt), "--inherit-streams", "--json", "--", "python", *command)
        verify(step, receipt.read_bytes())
    verify("reuse", run("--no-build", "env", "acquire", "--artifact", pin["digest"], "--permissive-local", "--json"))
    validate_receipt(record, root, lane, source_sha, rcc, jat)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--rcc-report", type=Path, required=True)
    parser.add_argument("--jat-candidate", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="room-native-") as directory:
        record = qualify(Path(__file__).resolve().parents[1], args.source_sha,
                         json.loads(args.rcc_report.read_bytes()), json.loads(args.jat_candidate.read_bytes()),
                         Path(directory).resolve())
    args.report.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

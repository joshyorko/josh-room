#!/usr/bin/env python3
"""Build and verify the Josh Room controller RCC Environment Artifact."""

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

SHA256_LENGTH = 64
RCC_RELEASE = re.compile(r"^v18\.(?:19\.\d+|20\.0)$")
RCC_ASSETS = {"linux-x64": "rcc-linux64", "win32-x64": "rcc-windows64.exe"}
PROVIDERS = {"rattler": "0.1.0", "pip": "25.0.1", "uv-runtime": "0.9.26", "uv": "0.9.26"}


def _read_yaml(path: Path) -> dict:
    # Use the repository's pinned parser. This build script also runs on bare CI Python.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from josh_room._vendor import yaml
    finally:
        sys.path.pop(0)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def validate_freeze(declared: dict, frozen: dict) -> None:
    """Verify RCC's normalized freeze against this controller's declared providers."""
    for body in (declared, frozen):
        if body.get("dependencies") != "rcc-provider-plan-v1" or body["rcc"]["schema-version"] != 1:
            raise ValueError("controller environment requires a guarded schema-v1 provider plan")
    plan = declared["rcc"]
    if "layers" in plan:
        expected = plan["layers"]
    else:
        selections = plan["package-managers"]
        listed = plan["dependencies"]
        expected = [
            {"provider": selections["conda"], "channels": plan.get("channels", []),
             "packages": [item for item in listed if isinstance(item, str)]},
            {"provider": selections["pypi"],
             "packages": [item for group in listed if isinstance(group, dict) for item in group["pip"]]},
        ]
    actual = frozen["rcc"]["layers"]
    if len(actual) != len(expected) or frozen.get("rccPostInstall", []) != declared.get("rccPostInstall", []):
        raise ValueError("controller freeze changed layers or post-install commands")
    for want, got in zip(expected, actual, strict=True):
        provider = want["provider"]
        if (
            provider not in PROVIDERS
            or got["provider"] != provider
            or got["version"] != want.get("version", PROVIDERS[provider])
            or got.get("channels", []) != want.get("channels", [])
            or not set(want["packages"]) <= set(got["packages"])
            or any(got.get(key) != want.get(key) for key in ("tool-lock", "native-tool-pin"))
        ):
            raise ValueError("controller freeze changed the declared layers, pins or channels")
        if provider == "uv-runtime" and got["packages"] != want["packages"]:
            raise ValueError("UV runtime freeze changed the Python owner")


def _execution_exit_code(value: dict | list, label: str) -> int:
    if not isinstance(value, dict):
        raise TypeError(f"{label} receipt must be a JSON object")
    if "exitCode" in value:
        exit_code = value["exitCode"]
    elif "exit_code" in value:
        exit_code = value["exit_code"]
    else:
        raise ValueError(f"{label} receipt is missing exitCode")
    if type(exit_code) is not int:
        raise ValueError(f"{label} receipt exitCode must be an integer")
    return exit_code


def _is_git_sha(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(char in "0123456789abcdef" for char in value)
    )

def _is_sha256_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == len("sha256:") + SHA256_LENGTH
        and value.startswith("sha256:")
        and all(char in "0123456789abcdef" for char in value[7:])
    )

def load_manifest(path: Path) -> dict:
    value = json.loads(Path(path).read_text())
    if value.get("schema_version") != 1:
        raise ValueError("controller artifact manifest schema must be 1")
    expected_rcc = value.get("rcc", {}).get("version")
    if not isinstance(expected_rcc, str) or not RCC_RELEASE.fullmatch(expected_rcc):
        raise ValueError("controller artifact manifest requires an allowlisted RCC release")
    controller = value.get("controller", {})
    if not controller.get("artifact_asset") and not controller.get("artifact_assets"):
        raise ValueError("controller artifact manifest is missing artifact asset naming")
    return value


def resolve_rcc_pin(manifest: dict, platform: str, checksum: str | None = None) -> dict:
    expected_rcc = manifest.get("rcc", {}).get("version")
    if not isinstance(expected_rcc, str) or not RCC_RELEASE.fullmatch(expected_rcc):
        raise ValueError("controller artifact manifest requires an allowlisted RCC release")
    pin = manifest.get("rcc", {}).get("platforms", {}).get(platform)
    if not isinstance(pin, dict):
        raise TypeError(f"no RCC pin for {platform}")
    asset = RCC_ASSETS.get(platform)
    if not asset or pin.get("asset") != asset:
        raise ValueError(f"RCC {platform} pin uses an unsupported release asset")
    value = checksum or pin.get("sha256")
    if not isinstance(value, str) or len(value) != SHA256_LENGTH or any(char not in "0123456789abcdef" for char in value.lower()):
        raise ValueError(f"RCC {platform} checksum is pending; supply the verified {expected_rcc} release SHA256")
    expected_url = f"https://github.com/joshyorko/rcc/releases/download/{expected_rcc}/{asset}"
    if pin.get("url") != expected_url:
        raise ValueError(f"RCC {platform} URL is outside the official {expected_rcc} release")
    return {**pin, "version": expected_rcc, "sha256": value}


def _reports_expected_rcc_version(output: str, expected: str) -> bool:
    found = {
        f"v{match.group(1)}"
        for match in re.finditer(r"(?<![A-Za-z0-9.])v?(18\.(?:19\.\d+|20\.0))(?![A-Za-z0-9.])", output)
    }
    return found == {expected}


def build_commands(*, rcc: str, robot: str, archive: str, artifact: str, receipt: str) -> list[list[str]]:
    del rcc
    return [
        ["env", "publish", "--robot", robot, "--provider", "local", "--json"],
        ["env", "export", "--artifact", artifact, "--provider", "local", "--output", archive],
        ["env", "acquire", "--archive", archive, "--permissive-local", "--json"],
        ["--no-build", "ht", "vars", "--robot", robot, "--json"],
        ["--no-build", "env", "exec", "--artifact", artifact, "--permissive-local", "--inherit-streams", "--receipt-file", receipt, "--", "python", "-m", "josh_room", "dimensions", "list", "--json"],
    ]


def controller_crypto_command(*, artifact: str, receipt: str, script: str) -> list[str]:
    return [
        "--no-build",
        "env",
        "exec",
        "--artifact",
        artifact,
        "--permissive-local",
        "--inherit-streams",
        "--receipt-file",
        receipt,
        "--",
        "python",
        script,
    ]


def _json_result(stdout: str) -> dict | list:
    decoder = json.JSONDecoder()
    values = []
    index = 0
    while index < len(stdout):
        try:
            value, end = decoder.raw_decode(stdout[index:])
        except json.JSONDecodeError:
            index += 1
        else:
            values.append(value)
            index += end
    for value in reversed(values):
        if isinstance(value, (dict, list)):
            return value
    raise ValueError("RCC command returned no JSON object or array")


def _run(
    rcc: Path,
    args: list[str],
    *,
    home: Path,
    cwd: Path,
    receipt: Path | None = None,
    environment_overrides: dict[str, str] | None = None,
) -> dict | list:
    environment = {
        **os.environ,
        "HOME": str(home.parent),
        "MAMBA_ROOT_PREFIX": str(home / "mamba"),
        "ROBOCORP_HOME": str(home),
        "RCC_HOLOTREE_MODE": "private",
        **(environment_overrides or {}),
    }
    started = time.perf_counter()
    process = subprocess.run([str(rcc), *args], cwd=cwd, env=environment, capture_output=True, text=True, check=False)
    print(f"RCC {args[0]} phase: {time.perf_counter() - started:.3f}s (exit {process.returncode})", flush=True)
    for line in process.stderr.splitlines():
        print(line, flush=True)
    if process.returncode:
        raise RuntimeError(f"RCC {' '.join(args)} failed with exit {process.returncode}: {process.stderr.strip()[-2048:]}")
    if receipt and receipt.is_file():
        return _json_result(receipt.read_text())
    if receipt:
        raise RuntimeError(f"RCC command did not write the required receipt: {receipt}")
    if "--json" in args:
        return _json_result(process.stdout)
    return {}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require_clean_source(repository: Path, *, input_paths: set[Path] | None = None) -> None:
    """Reject candidate input edits while allowing Windows checkout CRLF conversion.

    When ``input_paths`` is provided, validate only files that can affect the
    controller artifact. Windows may mark unrelated text files modified after
    checkout, and those files do not change the bytes packaged in this build.
    """
    changed = subprocess.run(
        ["git", "-C", str(repository), "diff", "--name-only", "--no-renames", "-z", "HEAD", "--"],
        capture_output=True,
        check=True,
    ).stdout.split(b"\0")
    untracked = subprocess.run(
        ["git", "-C", str(repository), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    changed_paths = [Path(value.decode("utf-8", errors="surrogateescape")) for value in changed if value]
    if input_paths is not None:
        resolved_inputs = {
            (path if path.is_absolute() else repository / path).resolve()
            for path in input_paths
        }
        def is_input(path: Path) -> bool:
            absolute = (path if path.is_absolute() else repository / path).resolve()
            return any(absolute == root or absolute.is_relative_to(root) for root in resolved_inputs)

        changed_paths = [path for path in changed_paths if is_input(path)]
        untracked = "\n".join(path for path in untracked.splitlines() if is_input(Path(path)))
    if untracked:
        paths = ", ".join(untracked.splitlines()[:20])
        raise RuntimeError(f"controller candidate checkout has untracked files: {paths}")
    if not changed_paths:
        return
    archived = subprocess.run(
        ["git", "-C", str(repository), "archive", "--format=tar", "HEAD"],
        capture_output=True,
        check=True,
    ).stdout
    mismatches = []
    with tarfile.open(fileobj=io.BytesIO(archived), mode="r:") as source:
        for relative in changed_paths:
            try:
                member = source.getmember(relative.as_posix())
            except KeyError:
                mismatches.append(relative.as_posix())
                continue
            expected_stream = source.extractfile(member)
            actual_path = repository / relative
            if expected_stream is None or not actual_path.is_file():
                mismatches.append(relative.as_posix())
                continue
            expected = expected_stream.read()
            actual = actual_path.read_bytes()
            if actual != expected and (b"\0" in expected or actual.replace(b"\r\n", b"\n") != expected):
                mismatches.append(relative.as_posix())
    if mismatches:
        paths = ", ".join(mismatches[:20])
        suffix = " …" if len(mismatches) > 20 else ""
        raise RuntimeError(f"controller candidate source differs from commit after line-ending normalization: {paths}{suffix}")


def prepare_fresh_robot(robot: Path, root: Path, platform: str) -> Path:
    """Copy controller inputs, discard prior freezes, solve and regenerate the native freeze."""
    del platform  # Freeze selection is applied after RCC emits the current platform's output.
    root.mkdir(parents=True, exist_ok=True)
    candidate = root / "candidate-controller"
    shutil.copytree(robot.parent, candidate, ignore=shutil.ignore_patterns("output", "__pycache__", "*.pyc"))
    robot_path = candidate / robot.name
    text = robot_path.read_text(encoding="utf-8")
    text = re.sub(
        r"(?m)^environmentConfigs:\n(?:  - .*freeze\.yaml\n)*  - conda\.yaml\n",
        "environmentConfigs:\n  - conda.yaml\n",
        text,
        count=1,
    )
    text = text.replace("shell: python -m josh_room\n", "shell: python -m josh_room --help\n", 1)
    robot_path.write_text(text, encoding="utf-8")
    return robot_path


def _controller_input_digest(robot: Path) -> str:
    digest = hashlib.sha256()
    text = robot.read_text(encoding="utf-8")
    referenced = {line.strip()[2:] for line in text.splitlines() if line.startswith("  - ")}
    generated_freezes = {"environment_linux_amd64_freeze.yaml", "environment_windows_amd64_freeze.yaml"}
    for path in sorted(robot.parent.rglob("*")):
        relative_path = path.relative_to(robot.parent)
        included = (
            path.name not in generated_freezes
            or path.name in referenced
        )
        if path.is_file() and included and "output" not in relative_path.parts and "__pycache__" not in relative_path.parts:
            relative = relative_path.as_posix().encode("utf-8")
            digest.update(len(relative).to_bytes(4, "big"))
            digest.update(relative)
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def destination_stage(destination: Path) -> Path:
    """Reserve a temporary artifact path on the destination filesystem."""
    fd, name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".stage", dir=destination.parent)
    os.close(fd)
    stage = Path(name)
    stage.unlink()
    return stage


def validate_receipt(receipt: dict, *, expected_platform: str, expected_rcc: str) -> None:
    required = {"artifact_digest", "specification_digest", "legacy_blueprint_key", "archive", "rcc_version", "rcc_sha256", "input_digest", "freeze", "source", "platform", "verified_acquire", "verified_no_build", "verified_exec", "verified_crypto"}
    if not required <= receipt.keys():
        raise ValueError("controller artifact receipt is missing provenance fields")
    if receipt["rcc_version"] != expected_rcc:
        raise ValueError("controller artifact receipt RCC version does not match")
    if receipt["platform"] != expected_platform:
        raise ValueError("controller artifact receipt platform does not match")
    if not _is_sha256_digest(receipt["artifact_digest"]):
        raise ValueError("controller artifact receipt artifact digest is invalid")
    if not _is_sha256_digest(receipt["specification_digest"]):
        raise ValueError("controller artifact receipt specification digest is invalid")
    if not _is_git_sha(receipt["source"]):
        raise ValueError("controller artifact receipt source commit is invalid")
    if not isinstance(receipt["rcc_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["rcc_sha256"]):
        raise ValueError("controller artifact receipt RCC checksum is invalid")
    if not _is_sha256_digest(receipt["input_digest"]):
        raise ValueError("controller artifact receipt input digest is invalid")
    freeze = receipt.get("freeze")
    if not isinstance(freeze, dict) or not isinstance(freeze.get("asset"), str):
        raise TypeError("controller artifact receipt freeze provenance is missing")
    if not isinstance(freeze.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", freeze["sha256"]):
        raise ValueError("controller artifact receipt freeze SHA256 is invalid")
    if type(freeze.get("size")) is not int or freeze["size"] < 1:
        raise ValueError("controller artifact receipt freeze size is invalid")
    if not isinstance(receipt["archive"].get("sha256"), str) or len(receipt["archive"]["sha256"]) != SHA256_LENGTH:
        raise ValueError("controller artifact receipt archive SHA256 is invalid")
    if not isinstance(receipt["archive"].get("size"), int) or receipt["archive"]["size"] < 1:
        raise ValueError("controller artifact receipt archive size is invalid")
    if not all(receipt[name] is True for name in ("verified_acquire", "verified_no_build", "verified_exec", "verified_crypto")):
        raise ValueError("controller artifact receipt is not fully verified")


def build(*, manifest_path: Path, rcc: Path, platform: str, rcc_checksum: str | None, output_dir: Path, repository: Path) -> dict:
    manifest = load_manifest(manifest_path)
    expected_rcc = manifest["rcc"]["version"]
    pin = resolve_rcc_pin(manifest, platform, rcc_checksum)
    version = subprocess.run([str(rcc), "version"], capture_output=True, text=True, check=False)
    if version.returncode != 0 or not _reports_expected_rcc_version(f"{version.stdout}\n{version.stderr}", expected_rcc):
        raise RuntimeError(f"managed RCC version verification failed: expected {expected_rcc}")
    if _sha256(rcc) != pin["sha256"]:
        raise ValueError(f"managed RCC checksum does not match the canonical {expected_rcc} pin")
    output_dir.mkdir(parents=True, exist_ok=True)
    asset_names = manifest["controller"].get("artifact_assets", {})
    asset = asset_names.get(platform, manifest["controller"].get("artifact_asset"))
    if not asset:
        raise ValueError(f"controller artifact naming is not configured for {platform}")
    archive = output_dir / asset
    receipt_path = output_dir / f"{archive.stem}.json"
    if archive.exists() or receipt_path.exists():
        raise FileExistsError("refusing to overwrite an existing controller artifact or receipt")
    source_robot = (repository / manifest["controller"]["robot"]).resolve()
    crypto_smoke = (repository / "scripts" / "controller_crypto_smoke.py").resolve()
    if not crypto_smoke.is_file():
        raise FileNotFoundError("controller crypto smoke script is missing")
    source = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    require_clean_source(
        repository,
        input_paths={
            source_robot.parent,
            manifest_path,
            Path(__file__),
            Path(__file__).with_name("controller_crypto_smoke.py"),
        },
    )
    stage = destination_stage(archive)
    try:
        with tempfile.TemporaryDirectory(prefix="josh-room-controller-build-") as temporary:
            builder_home = Path(temporary) / "builder"
            consumer_home = Path(temporary) / "consumer"
            builder_home.mkdir(parents=True)
            consumer_home.mkdir(parents=True)
            robot = prepare_fresh_robot(source_robot, Path(temporary), platform)
            _run(rcc, ["run", "--robot", str(robot)], home=builder_home, cwd=robot.parent)
            freeze_name = "environment_linux_amd64_freeze.yaml" if platform == "linux-x64" else "environment_windows_amd64_freeze.yaml"
            fresh_freeze = robot.parent / "output" / freeze_name
            if not fresh_freeze.is_file():
                raise RuntimeError(f"fresh RCC solve did not generate {freeze_name}")
            freeze_bytes = fresh_freeze.read_bytes()
            declared = _read_yaml(robot.parent / "conda.yaml")
            validate_freeze(declared, _read_yaml(fresh_freeze))
            (robot.parent / freeze_name).write_bytes(freeze_bytes)
            robot_text = robot.read_text(encoding="utf-8")
            robot.write_text(robot_text.replace("environmentConfigs:\n  - conda.yaml\n", f"environmentConfigs:\n  - {freeze_name}\n  - conda.yaml\n", 1), encoding="utf-8")
            freeze_copy = output_dir / freeze_name
            if freeze_copy.exists():
                raise FileExistsError(f"refusing to overwrite generated freeze {freeze_copy}")
            freeze_copy.write_bytes(freeze_bytes)
            input_digest = _controller_input_digest(robot)
            publish = _run(rcc, ["env", "publish", "--robot", str(robot), "--provider", "local", "--json"], home=builder_home, cwd=robot.parent)
            artifact = publish.get("artifactDigest") or publish.get("artifact_digest")
            if not isinstance(artifact, str) or not artifact.startswith("sha256:"):
                raise ValueError("RCC publish did not return artifactDigest")
            exported = _run(rcc, ["env", "export", "--artifact", artifact, "--provider", "local", "--output", str(stage)], home=builder_home, cwd=robot.parent)
            del exported
            if not stage.is_file():
                raise RuntimeError("RCC export did not create the controller archive")
            acquire = _run(rcc, ["env", "acquire", "--archive", str(stage), "--permissive-local", "--json"], home=consumer_home, cwd=robot.parent)
            if acquire.get("artifactDigest", acquire.get("artifact_digest")) != artifact or acquire.get("verification", {}).get("valid") is not True:
                raise ValueError("fresh RCC acquire did not verify the controller artifact")
            _run(rcc, ["--no-build", "ht", "vars", "--robot", str(robot), "--json"], home=consumer_home, cwd=robot.parent)
            controller_environment = {
                "PYTHONPATH": str(robot.parent),
                "JOSH_ROOM_CONTROLLER_ROOT": str(robot.parent),
                "JOSH_ROOM_EXTENSION_MODE": "1",
                "JOSH_ROOM_VERIFY_RESTIC_READER": str(int("python restic-reader/build.py" in declared.get("rccPostInstall", []))),
            }
            exec_receipt = Path(temporary) / "exec-receipt.json"
            execution = _run(
                rcc,
                ["--no-build", "env", "exec", "--artifact", artifact, "--permissive-local", "--inherit-streams", "--receipt-file", str(exec_receipt), "--", "python", "-m", "josh_room", "dimensions", "list", "--json"],
                home=consumer_home,
                cwd=robot.parent,
                receipt=exec_receipt,
                environment_overrides=controller_environment,
            )
            if _execution_exit_code(execution, "controller dimensions list") != 0:
                raise RuntimeError("controller dimensions list failed in the acquired artifact")
            crypto_receipt = Path(temporary) / "crypto-exec-receipt.json"
            crypto_execution = _run(
                rcc,
                controller_crypto_command(
                    artifact=artifact,
                    receipt=str(crypto_receipt),
                    script=str(crypto_smoke),
                ),
                home=consumer_home,
                cwd=robot.parent,
                receipt=crypto_receipt,
                environment_overrides=controller_environment,
            )
            if _execution_exit_code(crypto_execution, "controller crypto") != 0:
                raise RuntimeError("controller age encrypt/decrypt smoke failed in the acquired artifact")
            specification = publish.get("specificationDigest") or publish.get("specification_digest")
            blueprint = publish.get("legacyBlueprintKey") or publish.get("legacy_blueprint_key")
            if not _is_sha256_digest(specification) or not isinstance(blueprint, str) or not blueprint:
                raise ValueError("RCC publish did not return specificationDigest and legacyBlueprintKey")
            receipt = {
                "format_version": 1,
                "artifact_digest": artifact,
                "specification_digest": specification,
                "legacy_blueprint_key": blueprint,
                "archive": {"sha256": _sha256(stage), "size": stage.stat().st_size},
                "rcc_version": expected_rcc,
                "rcc_sha256": pin["sha256"],
                "input_digest": input_digest,
                "freeze": {
                    "asset": freeze_name,
                    "sha256": hashlib.sha256(freeze_bytes).hexdigest(),
                    "size": len(freeze_bytes),
                },
                "source": source,
                "platform": platform,
                "verified_acquire": True,
                "verified_no_build": True,
                "verified_exec": True,
                "verified_crypto": True,
            }
            validate_receipt(receipt, expected_platform=platform, expected_rcc=expected_rcc)
            stage.replace(archive)
    finally:
        stage.unlink(missing_ok=True)
    temporary_receipt = receipt_path.with_name(f".{receipt_path.name}.{os.getpid()}")
    temporary_receipt.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    temporary_receipt.chmod(0o600)
    temporary_receipt.replace(receipt_path)
    return receipt


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=Path("vscode-extension/runtime/controller-artifact-manifest.json"))
    parser.add_argument("--rcc", type=Path, required=True)
    parser.add_argument("--platform", choices=("linux-x64", "win32-x64"), default="linux-x64")
    parser.add_argument("--rcc-sha256")
    parser.add_argument("--output-dir", type=Path, default=Path("dist/controller-artifact"))
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    build(manifest_path=args.manifest, rcc=args.rcc, platform=args.platform, rcc_checksum=args.rcc_sha256, output_dir=args.output_dir, repository=args.repository)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

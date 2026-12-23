#!/usr/bin/env python3
"""Prepare a complete, receipt-bound controller and JAT runtime consumer update."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# ``python scripts/promote_rcc_candidate.py`` sets sys.path[0] to this
# directory.  Add the repository root so the same imports work in Actions,
# local CLI use, and module-based tests.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.jat_runtime_candidate import (
    JAT_RELEASE_LINE,
)
from scripts.jat_runtime_candidate import (
    fetch_latest_candidate as fetch_latest_jat_candidate,
)
from scripts.jat_runtime_candidate import (
    validate_candidate as validate_jat_candidate,
)
from scripts.qualify_shared_runtime import controller_pin, validate_receipt
from scripts.rcc_maintenance import (
    LOCKS,
    _atomic_write_json,
    fetch_release,
    verify_release,
)

RUNTIME_MANIFESTS = (
    Path("vscode-extension/runtime/manifest.json"),
    Path("templates/room/vscode-extension/runtime/manifest.json"),
)
PACKAGE_MANIFESTS = (
    Path("vscode-extension/package.json"),
    Path("templates/room/vscode-extension/package.json"),
)
TEMPLATE_MANIFEST = Path("templates/room/devcontainer-template.json")
BOOTSTRAP_FILES = (
    Path(".devcontainer/bootstrap.sh"),
    Path("templates/room/.devcontainer/bootstrap.sh"),
)
RELEASE_CANDIDATE_LOCKS = (
    Path("release-lock.json"),
    Path("templates/room/vscode-extension/runtime/release-lock.json"),
)
VERSION_LINE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError(f"expected JSON object in {path}")
    return value


def _jat_release_version(tag: str) -> tuple[int, int, int]:
    match = JAT_RELEASE_LINE.fullmatch(tag)
    if not match:
        raise ValueError("pinned JAT runtime release has an unsupported tag")
    return tuple(map(int, match.groups()))


def _jat_tag_from_manifest(jat: dict[str, Any]) -> str:
    tag = jat.get("release_tag")
    if isinstance(tag, str) and JAT_RELEASE_LINE.fullmatch(tag):
        return tag
    artifacts = jat.get("environment_artifacts")
    if isinstance(artifacts, dict):
        linux = artifacts.get("linux-x64")
        archive = linux.get("archive") if isinstance(linux, dict) else None
        url = archive.get("url") if isinstance(archive, dict) else None
        if isinstance(url, str):
            match = re.search(r"/releases/download/([^/]+)/[^/]+$", url)
            if match and JAT_RELEASE_LINE.fullmatch(match.group(1)):
                return match.group(1)
    raise ValueError("pinned JAT runtime has no valid immutable release tag")


def _validate_jat_candidate(root: Path, candidate: dict, jat_candidate: dict) -> dict[str, Any]:
    expected_rcc = {
        "version": candidate.get("version"),
        "source_sha": candidate.get("source_sha"),
        "platforms": candidate.get("platforms"),
    }
    verified = validate_jat_candidate(jat_candidate, expected_rcc=expected_rcc)
    current_values = []
    for relative in RUNTIME_MANIFESTS:
        current = _read_json(root / relative).get("jat")
        current_values.append(current if isinstance(current, dict) else {})
    current_sources = {value.get("git_sha") for value in current_values}
    if len(current_sources) != 1 or not next(iter(current_sources)):
        raise ValueError("current JAT source pins differ across the consumer manifests")
    previous_source_sha = next(iter(current_sources))
    lock_sources = [
        _read_json(root / relative).get("jat", {}).get("git_sha")
        for relative in LOCKS
        if (root / relative).is_file()
    ]
    if any(value is not None and value != previous_source_sha for value in lock_sources):
        raise ValueError("current JAT source pins differ across consumer manifests and release locks")
    for relative, current in zip(RUNTIME_MANIFESTS, current_values, strict=True):
        current_tag = _jat_tag_from_manifest(current)
        if _jat_release_version(verified["release_tag"]) < _jat_release_version(current_tag):
            raise ValueError("JAT runtime candidate would downgrade the immutable release pin")
        if verified["release_tag"] == current_tag:
            if previous_source_sha != verified["source_sha"]:
                raise ValueError("a published JAT release tag cannot change its pinned producer source")
            current_artifacts = current.get("environment_artifacts")
            if isinstance(current_artifacts, dict):
                current_artifacts = {
                    platform: {
                        key: value
                        for key, value in artifact.items()
                        if key not in {"rcc_version", "rcc_source_sha"}
                    }
                    for platform, artifact in current_artifacts.items()
                }
            if current_artifacts != verified.get("environment_artifacts") or _read_json(root / relative)["rcc"]["version"] != verified["rcc_version"] or current.get("source_archive") != verified.get("source_archive"):
                raise ValueError("JAT runtime candidate conflicts with an immutable release tag already pinned by this repository")
    verified["source_handoff"] = {
        "from": previous_source_sha,
        "to": verified["source_sha"],
        "release_tag": verified["release_tag"],
        "requires_consumer_review": previous_source_sha != verified["source_sha"],
        "state": "awaiting_consumer_pr_review" if previous_source_sha != verified["source_sha"] else "same_pinned_source",
    }
    return verified


def _next_extension_version(root: Path) -> str:
    versions = {_read_json(root / relative).get("version") for relative in PACKAGE_MANIFESTS}
    if len(versions) != 1:
        raise ValueError("extension package versions differ across consumer manifests")
    current = next(iter(versions))
    runtime_versions = {_read_json(root / relative).get("extension_version") for relative in RUNTIME_MANIFESTS}
    candidate_versions = {
        version
        for relative in RELEASE_CANDIDATE_LOCKS
        if (root / relative).is_file()
        if (version := _read_json(root / relative).get("candidate_version")) is not None
    }
    if runtime_versions != {current} or (candidate_versions and candidate_versions != {current}):
        raise ValueError("extension package, runtime, and candidate lock versions are not synchronized")
    match = VERSION_LINE.fullmatch(str(current))
    if not match:
        raise ValueError("extension package version is not a stable semantic version")
    major, minor, patch = map(int, match.groups())
    return f"{major}.{minor}.{patch + 1}"


def _version_update(
    root: Path,
    version: str,
    base_changes: list[tuple[Path, bytes]],
) -> list[tuple[Path, bytes]]:
    planned = {path: data for path, data in base_changes}

    def read(path: Path) -> dict[str, Any]:
        data = planned.get(path)
        return json.loads(data) if data is not None else _read_json(path)

    changed: list[tuple[Path, bytes]] = []
    current_versions = {_read_json(root / relative).get("version") for relative in PACKAGE_MANIFESTS}
    if len(current_versions) != 1:
        raise ValueError("extension package versions differ across consumer manifests")
    current_version = next(iter(current_versions))
    for relative in PACKAGE_MANIFESTS:
        path = root / relative
        value = read(path)
        value["version"] = version
        changed.append((path, (json.dumps(value, indent=2) + "\n").encode()))
    template_path = root / TEMPLATE_MANIFEST
    template = read(template_path)
    template_version = template.get("version")
    match = VERSION_LINE.fullmatch(str(template_version))
    if not match:
        raise ValueError("Dev Container template version is not a stable semantic version")
    major, minor, patch = map(int, match.groups())
    next_template_version = f"{major}.{minor}.{patch + 1}"
    template["version"] = next_template_version
    changed.append((template_path, (json.dumps(template, indent=2) + "\n").encode()))
    for relative in RUNTIME_MANIFESTS:
        path = root / relative
        value = read(path)
        value["extension_version"] = version
        changed.append((path, (json.dumps(value, indent=2) + "\n").encode()))
    for relative in RELEASE_CANDIDATE_LOCKS:
        path = root / relative
        value = read(path)
        value["candidate_version"] = version
        value.setdefault("template", {})["version"] = next_template_version
        changed.append((path, (json.dumps(value, indent=2) + "\n").encode()))
    current_extension_id = f"joshyorko.josh-room-{current_version}"
    next_extension_id = f"joshyorko.josh-room-{version}"
    for relative in BOOTSTRAP_FILES:
        path = root / relative
        text = path.read_text(encoding="utf-8")
        if current_extension_id not in text:
            raise ValueError(f"template bootstrap does not pin the current extension version: {relative}")
        changed.append((path, text.replace(current_extension_id, next_extension_id).encode()))
    return [(path, data) for path, data in changed if not path.is_file() or path.read_bytes() != data]


def _build_update(
    root: Path,
    candidate: dict,
    jat_candidate: dict[str, Any],
) -> list[tuple[Path, bytes]]:
    changed: list[tuple[Path, bytes]] = []
    platform_pins = candidate["platforms"]
    runtime_values = []
    for relative in RUNTIME_MANIFESTS:
        value = _read_json(root / relative)
        jat = value.setdefault("jat", {})
        jat["git_sha"] = jat_candidate["source_sha"]
        jat["release_tag"] = jat_candidate["release_tag"]
        jat["source_archive"] = json.loads(json.dumps(jat_candidate["source_archive"]))
        jat["producer_workflow_run"] = jat_candidate.get("workflow_run")
        jat.pop("rcc", None)
        jat.pop("environment_artifact", None)
        jat["environment_artifacts"] = json.loads(json.dumps(jat_candidate["environment_artifacts"]))
        for artifact in jat["environment_artifacts"].values():
            artifact["rcc_version"] = jat_candidate["rcc_version"]
            artifact["rcc_source_sha"] = candidate["source_sha"]
        value["rcc"] = {key: candidate[key] for key in ("version", "source_sha", "platforms")}
        value["controller"] = controller_pin((root / relative).parent)
        runtime_values.append((root / relative, value))
    controller = runtime_values[0][1]["controller"]
    if any(manifest["controller"] != controller for _, manifest in runtime_values):
        raise ValueError("template controller source does not match the extension")

    for relative in LOCKS:
        lock_path = root / relative
        if lock_path.is_file():
            value = _read_json(lock_path)
        elif relative == LOCKS[1] and (root / LOCKS[0]).is_file():
            # The repository historically had only the root lock. Bootstrap
            # the template copy from it on first promotion so the two
            # consumer manifests become coherent in one atomic promotion.
            value = _read_json(root / LOCKS[0])
        else:
            raise FileNotFoundError(f"required consumer release lock is missing: {lock_path}")
        linux_pin = platform_pins["linux-x64"]
        value["rcc"] = {
            **value.get("rcc", {}),
            "repository": "https://github.com/joshyorko/rcc",
            "version": candidate["version"],
            "source_sha": candidate["source_sha"],
            "managed_asset": linux_pin["asset"],
            "managed_asset_sha256": linux_pin["sha256"],
            "platforms": platform_pins,
        }
        jat_lock = value.setdefault("jat", {})
        jat_lock["git_sha"] = jat_candidate["source_sha"]
        jat_lock["version"] = f"git-{jat_candidate['source_sha'][:8]}"
        jat_lock["release_tag"] = jat_candidate["release_tag"]
        jat_lock["producer_workflow_run"] = jat_candidate.get("workflow_run")
        jat_lock.pop("rcc", None)
        jat_lock.pop("environment_artifact", None)
        jat_lock["source_archive"] = jat_candidate["source_archive"]
        jat_lock_artifacts = {}
        for platform, lock_platform in (("linux-x64", "linux_amd64"), ("win32-x64", "windows_amd64")):
            artifact = json.loads(json.dumps(jat_candidate["environment_artifacts"][platform]))
            artifact["rcc_version"] = jat_candidate["rcc_version"]
            artifact["rcc_source_sha"] = candidate["source_sha"]
            archive = artifact["archive"]
            jat_lock_artifacts[lock_platform] = {
                "rcc_artifact_digest": artifact["digest"],
                "verified_shared_runtime": artifact["verified_shared_runtime"],
                "rcc_specification_digest": artifact["specification_digest"],
                "archive_sha256": archive["sha256"],
                "archive_size": archive["size"],
                "rcc_version": jat_candidate["rcc_version"],
                "rcc_source_sha": candidate["source_sha"],
            }
        jat_lock["environment_artifacts"] = jat_lock_artifacts
        value["controller"] = controller
        changed.append((root / relative, (json.dumps(value, indent=2) + "\n").encode()))

    for path, value in runtime_values:
        changed.append((path, (json.dumps(value, indent=2) + "\n").encode()))

    deduped: dict[Path, bytes] = {}
    for path, data in changed:
        deduped[path] = data
    return [(path, data) for path, data in deduped.items() if not path.is_file() or path.read_bytes() != data]


def promote_candidate(
    root: Path,
    candidate: dict,
    artifacts_root: Path,
    source_sha: str,
    *,
    jat_candidate: dict[str, Any],
    verify_latest: bool = False,
    prepare: bool = True,
) -> dict:
    if not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise ValueError("candidate source must be a full lowercase Git SHA")
    verified_jat = _validate_jat_candidate(root, candidate, jat_candidate)
    if verify_latest:
        latest = verify_release(fetch_release())
        if latest["version"] != candidate.get("version") or latest["source_sha"] != candidate.get("source_sha") or latest["platforms"] != candidate.get("platforms"):
            raise ValueError("RCC release candidate was superseded before promotion")
        latest_jat = fetch_latest_jat_candidate({
            "version": candidate["version"],
            "source_sha": candidate["source_sha"],
            "platforms": candidate["platforms"],
        })
        if any(latest_jat.get(key) != verified_jat.get(key) for key in (
            "release_tag", "source_sha", "rcc_version", "rcc_source_sha", "rcc_platforms", "environment_artifacts", "workflow_run", "source_archive"
        )):
            raise ValueError("JAT runtime candidate was superseded before promotion")
    receipts = {}
    for platform in ("linux-x64", "win32-x64"):
        receipt = _read_json(artifacts_root / f"rcc-shared-candidate-{platform}" / "native.json")
        validate_receipt(receipt, root, platform, source_sha, candidate, verified_jat)
        receipts[platform] = receipt
    changes = _build_update(root, candidate, verified_jat)
    if not changes:
        return {"status": "PASS", "no_change": True, "changed_files": [], "candidate": candidate["version"]}
    release_version = _next_extension_version(root)
    merged_changes = {path: data for path, data in changes}
    merged_changes.update(_version_update(root, release_version, changes))
    changes = [(path, data) for path, data in merged_changes.items()]
    if prepare:
        for path, data in changes:
            if path.suffix == ".json":
                value = json.loads(data)
                _atomic_write_json(path, value)
            else:
                temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                temporary.write_bytes(data)
                os.replace(temporary, path)
    return {
        "status": "PASS",
        "no_change": not changes,
        "changed_files": [str(path.relative_to(root)) for path, _data in changes],
        "candidate": candidate["version"],
        "rcc_source_sha": candidate["source_sha"],
        "source_sha": source_sha,
        "jat_release_tag": verified_jat["release_tag"],
        "jat_source_sha": verified_jat["source_sha"],
        "jat_source_archive": verified_jat["source_archive"],
        "jat_source_handoff": verified_jat["source_handoff"],
        "release_version": release_version,
        "jat_rcc_version": verified_jat["rcc_version"],
        "jat_platforms": {
            platform: {
                "digest": artifact["digest"],
                "specification_digest": artifact["specification_digest"],
                "archive_sha256": artifact["archive"]["sha256"],
                "archive_size": artifact["archive"]["size"],
            }
            for platform, artifact in verified_jat["environment_artifacts"].items()
        },
        "platforms": receipts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--jat-candidate", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--plan-only", action="store_true", help="validate and report intended changes without writing consumer files")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    candidate_report = _read_json(args.candidate)
    candidate = candidate_report.get("candidate") or candidate_report
    report: dict[str, Any] = {"status": "BLOCKED"}
    try:
        report.update(promote_candidate(
            root, candidate, args.artifacts.resolve(), args.source_sha,
            jat_candidate=_read_json(args.jat_candidate),
            verify_latest=True, prepare=not args.plan_only,
        ))
    except Exception as error:  # noqa: BLE001 - always leave durable failure evidence.
        report["status"] = "FAIL"
        report["error"] = f"{type(error).__name__}: {error}"
    if args.report:
        report_path = args.report if args.report.is_absolute() else root / args.report
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

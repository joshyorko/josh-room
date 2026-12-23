#!/usr/bin/env python3
"""Validate exact-source CI and coherent controller/JAT pins before release staging."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.jat_runtime_candidate import _shared_tools
from scripts.qualify_shared_runtime import controller_pin
from scripts.rcc_maintenance import RATTLER_TAGS

CI_REQUIRED_CHECKS = frozenset(
    {
        "test",
        "windows-private-runtime",
        "managed-runtime-consumer (ubuntu-latest)",
        "managed-runtime-consumer (windows-latest)",
        "release-candidate",
    }
)
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
GITHUB_ACTIONS_APP_ID = 15368
REPOSITORY = "joshyorko/josh-room"
PLATFORMS = {
    "linux-x64": "linux_amd64",
    "win32-x64": "windows_amd64",
}
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SOURCE_SHA = re.compile(r"^[0-9a-f]{40}$")


def _full_name(value: Any) -> str | None:
    if isinstance(value, dict):
        name = value.get("full_name")
        return name if isinstance(name, str) else None
    return value if isinstance(value, str) else None


def validate_green_checks(
    workflow_run: dict[str, Any],
    workflow_jobs: list[dict[str, Any]],
    check_runs: list[dict[str, Any]],
    *,
    source_sha: str,
    workflow_id: int,
    repository: str = REPOSITORY,
    expected_branch: str = "main",
) -> dict[str, Any]:
    """Validate jobs only through their exact trusted GitHub Actions run."""
    if not SOURCE_SHA.fullmatch(source_sha):
        raise ValueError("release source must be a full lowercase Git SHA")
    if type(workflow_id) is not int or workflow_id < 1:
        raise ValueError("trusted CI workflow ID must be positive")
    workflow_run = _object(workflow_run, "trusted CI workflow run")
    run_id = workflow_run.get("id")
    if type(run_id) is not int or run_id < 1:
        raise ValueError("trusted CI workflow run has no exact run ID")
    if workflow_run.get("workflow_id") != workflow_id or workflow_run.get("path") != CI_WORKFLOW_PATH:
        raise ValueError("CI run does not come from the trusted ci.yml workflow")
    if _full_name(workflow_run.get("repository")) != repository:
        raise ValueError("CI run belongs to an unexpected repository")
    if _full_name(workflow_run.get("head_repository")) != repository:
        raise ValueError("CI run source is not from the trusted repository")
    if workflow_run.get("head_sha") != source_sha or workflow_run.get("head_branch") != expected_branch:
        raise ValueError("trusted CI run does not match the exact source SHA and branch")
    if workflow_run.get("event") not in {"push", "workflow_dispatch"}:
        raise ValueError("trusted CI run was not started by a supported first-party event")
    if workflow_run.get("status") != "completed" or workflow_run.get("conclusion") != "success":
        raise ValueError("trusted CI workflow run is not fully green")

    if not isinstance(workflow_jobs, list):
        raise TypeError("trusted workflow jobs must be a list")
    if not isinstance(check_runs, list):
        raise TypeError("GitHub check runs must be a list")
    jobs_by_name: dict[str, dict[str, Any]] = {}
    for job in workflow_jobs:
        if not isinstance(job, dict):
            raise TypeError("trusted workflow job entries must be objects")
        name = job.get("name")
        if name in CI_REQUIRED_CHECKS:
            if name in jobs_by_name:
                raise ValueError(f"trusted CI run has duplicate required job: {name}")
            jobs_by_name[name] = job
    missing = CI_REQUIRED_CHECKS - jobs_by_name.keys()
    if missing:
        raise ValueError(f"exact-source CI is missing required checks: {', '.join(sorted(missing))}")

    check_runs_by_id: dict[int, dict[str, Any]] = {}
    for check in check_runs:
        if not isinstance(check, dict):
            raise TypeError("GitHub check run entries must be objects")
        check_id = check.get("id")
        if type(check_id) is int:
            check_runs_by_id[check_id] = check

    failed = []
    report = {}
    for name in sorted(CI_REQUIRED_CHECKS):
        job = jobs_by_name[name]
        job_id = job.get("id")
        check = check_runs_by_id.get(job_id) if type(job_id) is int else None
        if (
            job.get("run_id") != run_id
            or job.get("head_sha") != source_sha
            or job.get("status") != "completed"
            or job.get("conclusion") != "success"
            or check is None
            or check.get("name") != name
            or check.get("head_sha") != source_sha
            or check.get("status") != "completed"
            or check.get("conclusion") != "success"
            or not isinstance(check.get("app"), dict)
            or check["app"].get("id") != GITHUB_ACTIONS_APP_ID
            or check["app"].get("slug") != "github-actions"
            or check.get("details_url") != job.get("html_url")
        ):
            failed.append(name)
        check_run_id = job_id if type(job_id) is int else None
        report[name] = {
            "id": check_run_id,
            "status": job.get("status"),
            "conclusion": job.get("conclusion"),
            "head_sha": job.get("head_sha"),
            "app_id": check.get("app", {}).get("id") if check else None,
            "run_id": job.get("run_id"),
        }
    if failed:
        raise ValueError(f"trusted exact-source CI jobs are missing or not green: {', '.join(failed)}")
    return {
        "source_sha": source_sha,
        "workflow": {
            "id": workflow_id,
            "path": CI_WORKFLOW_PATH,
            "run_id": run_id,
            "run_attempt": workflow_run.get("run_attempt"),
            "event": workflow_run.get("event"),
            "branch": expected_branch,
            "repository": repository,
            "head_sha": source_sha,
        },
        "checks": report,
    }


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be a JSON object")
    return value


def _sha(value: Any, label: str, *, prefixed: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a SHA256 digest")
    if prefixed:
        if not value.startswith("sha256:") or not SHA256.fullmatch(value.removeprefix("sha256:")):
            raise ValueError(f"{label} must be a SHA256 digest")
    elif not SHA256.fullmatch(value):
        raise ValueError(f"{label} must be a SHA256 digest")
    return value


def _check_archive(actual: dict[str, Any], expected: dict[str, Any], label: str) -> None:
    archive = _object(actual.get("archive"), f"{label} archive")
    expected = _object(expected, f"{label} release lock")
    if archive.get("sha256") != expected.get("archive_sha256"):
        raise ValueError(f"{label} archive digest differs from the release lock")
    if archive.get("size") != expected.get("archive_size"):
        raise ValueError(f"{label} archive size differs from the release lock")


def validate_runtime_compatibility(runtime: dict[str, Any], release_lock: dict[str, Any]) -> dict[str, Any]:
    runtime = _object(runtime, "runtime manifest")
    release_lock = _object(release_lock, "release lock")
    controller_rcc = _object(runtime.get("rcc"), "controller RCC pin")
    jat = _object(runtime.get("jat"), "JAT runtime pin")
    controller_version = controller_rcc.get("version")
    controller_platforms = _object(controller_rcc.get("platforms"), "shared RCC platforms")
    if set(controller_platforms) != set(PLATFORMS) or "rcc" in jat or "environment_artifact" in jat:
        raise ValueError("one shared RCC and one JAT artifact per platform are required")
    for platform, expected_asset in (("linux-x64", "rcc-linux64"), ("win32-x64", "rcc-windows64.exe")):
        pin = _object(controller_platforms.get(platform), f"controller RCC {platform}")
        _sha(pin.get("sha256"), f"controller RCC {platform} checksum")
        if (pin.get("asset") != expected_asset
                or pin.get("url") != f"https://github.com/joshyorko/rcc/releases/download/{controller_version}/{expected_asset}"
                or type(pin.get("size")) is not int or pin["size"] < 1):
            raise ValueError(f"controller RCC {platform} asset is unexpected")
    lock_rcc = _object(release_lock.get("rcc"), "release-lock RCC pin")
    if lock_rcc.get("version") != controller_version or lock_rcc.get("platforms") != controller_platforms:
        raise ValueError("release-lock controller RCC pins differ from the runtime manifest")
    rcc_source_sha = lock_rcc.get("source_sha")
    if not isinstance(rcc_source_sha, str) or not SOURCE_SHA.fullmatch(rcc_source_sha):
        raise ValueError("release-lock RCC pin has no exact source commit")
    lock_jat = _object(release_lock.get("jat"), "release-lock JAT pin")
    if (controller_version != "v18.20.2" or controller_rcc.get("source_sha") != rcc_source_sha
            or RATTLER_TAGS[controller_version] != rcc_source_sha
            or "rcc" in lock_jat or "environment_artifact" in lock_jat):
        raise ValueError("shared environment RCC source differs from the approved release")
    controller = _object(runtime.get("controller"), "installed controller source")
    if controller.keys() != {"source_sha256", "probe_sha256"} or controller != release_lock.get("controller"):
        raise ValueError("controller source differs from the release lock")
    controller_source = _sha(controller["source_sha256"], "controller source checksum")
    _sha(controller["probe_sha256"], "runtime verifier checksum")

    jat_artifacts = _object(jat.get("environment_artifacts"), "JAT platform artifacts")
    lock_jat_artifacts = _object(lock_jat.get("environment_artifacts"), "release-lock JAT platform artifacts")
    if set(jat_artifacts) != set(PLATFORMS) or set(lock_jat_artifacts) != set(PLATFORMS.values()):
        raise ValueError("JAT artifacts are missing a supported platform")
    for platform, lock_platform in PLATFORMS.items():
        artifact = _object(jat_artifacts[platform], f"JAT artifact {platform}")
        locked = _object(lock_jat_artifacts[lock_platform], f"release-lock JAT {platform}")
        _sha(artifact.get("digest"), f"JAT {platform} artifact digest", prefixed=True)
        _sha(artifact.get("specification_digest"), f"JAT {platform} specification digest", prefixed=True)
        archive = _object(artifact.get("archive"), f"JAT {platform} archive")
        expected_asset = f"jat-runtime-{lock_platform.replace('_', '-')}.rcca"
        expected_url = f"https://github.com/joshyorko/josh-all-the-things/releases/download/{jat.get('release_tag')}/{expected_asset}"
        if archive.get("asset") != expected_asset or archive.get("url") != expected_url:
            raise ValueError(f"JAT {platform} archive is outside the pinned producer release")
        if _shared_tools(artifact.get("verified_shared_runtime"), platform) != locked.get("verified_shared_runtime"):
            raise ValueError(f"JAT {platform} native tool receipt differs from release lock")
        if artifact.get("rcc_version") != controller_version or artifact.get("rcc_source_sha") != rcc_source_sha:
            raise ValueError(f"JAT {platform} artifact receipt is not bound to the paired RCC runtime")
        _check_archive(artifact, locked, f"JAT {platform}")
        if (
            artifact.get("digest") != locked.get("rcc_artifact_digest")
            or artifact.get("specification_digest") != locked.get("rcc_specification_digest")
        ):
            raise ValueError(f"JAT {platform} digests differ from the release lock")
        if locked.get("rcc_version") != controller_version or locked.get("rcc_source_sha") != rcc_source_sha:
            raise ValueError(f"release-lock JAT {platform} RCC source differs from its receipt")
    if jat.get("release_tag") != lock_jat.get("release_tag"):
        raise ValueError("JAT runtime release tag differs from the release lock")
    if lock_jat.get("producer_workflow_run") != jat.get("producer_workflow_run"):
        raise ValueError("JAT workflow provenance differs from the release lock")
    if lock_jat.get("git_sha") != jat.get("git_sha"):
        raise ValueError("JAT source SHA differs from the release lock")
    jat_source_sha = jat.get("git_sha")
    if not isinstance(jat_source_sha, str) or not SOURCE_SHA.fullmatch(jat_source_sha):
        raise ValueError("JAT runtime pin has no exact producer source commit")
    source_archive = _object(jat.get("source_archive"), "JAT source archive receipt")
    expected_source_archive = (
        f"https://api.github.com/repos/joshyorko/josh-all-the-things/tarball/{jat_source_sha}"
    )
    if (
        source_archive.get("asset") != f"josh-all-the-things-{jat_source_sha}.tar.gz"
        or source_archive.get("url") != expected_source_archive
    ):
        raise ValueError("JAT source archive is not bound to the pinned producer commit")
    _sha(source_archive.get("sha256"), "JAT source archive checksum")
    _sha(source_archive.get("tree_sha256"), "JAT extracted source checksum")
    if source_archive != lock_jat.get("source_archive"):
        raise ValueError("JAT source archive differs from the release lock")
    if type(source_archive.get("size")) is not int or source_archive["size"] < 1:
        raise ValueError("JAT source archive has no valid size")

    return {
        "rcc_version": controller_version,
        "rcc_source_sha": rcc_source_sha,
        "controller_source_sha256": controller_source,
        "jat_source_sha": jat_source_sha,
        "platforms": sorted(PLATFORMS),
    }


def validate_release_assets(
    runtime: dict[str, Any],
    release_lock: dict[str, Any],
    *,
    jat_release: dict[str, Any],
    jat_tag_sha: str,
) -> dict[str, Any]:
    """Bind public artifact metadata to the exact digests in the release lock."""
    validate_runtime_compatibility(runtime, release_lock)
    tag = release_lock["jat"]["release_tag"]
    if jat_release.get("draft") is not False or jat_release.get("prerelease") is not True:
        raise ValueError("JAT artifact release is not a published prerelease")
    if jat_release.get("tag_name") != tag or jat_tag_sha != release_lock["jat"]["git_sha"]:
        raise ValueError("JAT release tag target differs from its locked source commit")
    assets = _asset_index(jat_release, "JAT")
    for platform in PLATFORMS:
        archive = runtime["jat"]["environment_artifacts"][platform]["archive"]
        asset = assets.get(archive["asset"])
        if asset is None:
            raise ValueError(f"JAT release is missing {platform} archive asset")
        if (asset.get("browser_download_url") != archive["url"]
                or asset.get("digest") != f"sha256:{archive['sha256']}" or asset.get("size") != archive["size"]):
            raise ValueError(f"JAT release {platform} archive differs from the release lock")
    return {"jat_release": tag}


def _asset_index(release: dict[str, Any], label: str) -> dict[str, dict[str, Any]]:
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise TypeError(f"{label} release assets must be a list")
    indexed: dict[str, dict[str, Any]] = {}
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
            raise TypeError(f"{label} release contains malformed asset metadata")
        if asset["name"] in indexed:
            raise ValueError(f"{label} release has a duplicate asset name")
        indexed[asset["name"]] = asset
    return indexed


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _check_run_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        check_runs = value.get("check_runs")
        if isinstance(check_runs, list):
            return check_runs
    if isinstance(value, list):
        runs = []
        for page in value:
            if isinstance(page, dict) and isinstance(page.get("check_runs"), list):
                runs.extend(page["check_runs"])
            elif isinstance(page, list):
                runs.extend(page)
        return runs
    raise TypeError("GitHub check-run JSON has an unsupported shape")


def _workflow_job_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict) and isinstance(value.get("jobs"), list):
        return value["jobs"]
    if isinstance(value, list):
        jobs: list[dict[str, Any]] = []
        for page in value:
            if isinstance(page, dict) and isinstance(page.get("jobs"), list):
                jobs.extend(page["jobs"])
            elif isinstance(page, list):
                jobs.extend(page)
        return jobs
    raise TypeError("GitHub workflow-job JSON has an unsupported shape")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--workflow-id", required=True, type=int)
    parser.add_argument("--workflow-run", type=Path, required=True)
    parser.add_argument("--workflow-jobs", type=Path, required=True)
    parser.add_argument("--check-runs", type=Path, required=True)
    parser.add_argument("--expected-branch", default="main")
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--release-lock", type=Path, required=True)
    parser.add_argument("--jat-release", type=Path)
    parser.add_argument("--jat-tag-sha")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    report: dict[str, Any] = {"status": "BLOCKED", "source_sha": args.source_sha}
    try:
        check_report = validate_green_checks(
            _object(_load(args.workflow_run), "trusted CI workflow run"),
            _workflow_job_list(_load(args.workflow_jobs)),
            _check_run_list(_load(args.check_runs)),
            source_sha=args.source_sha,
            workflow_id=args.workflow_id,
            expected_branch=args.expected_branch,
        )
        runtime = _load(args.runtime)
        lock = _load(args.release_lock)
        runtime_report = validate_runtime_compatibility(runtime, lock)
        report.update(check_report)
        report.update(runtime_report)
        if controller_pin(args.runtime.parent) != runtime["controller"]:
            raise ValueError("installed controller source changed since qualification")
        release_args = (args.jat_release, args.jat_tag_sha)
        if any(release_args) and not all(release_args):
            raise ValueError("JAT release metadata and exact tag commit must be checked together")
        if all(release_args):
            report.update(validate_release_assets(
                runtime,
                lock,
                jat_release=_load(args.jat_release),
                jat_tag_sha=args.jat_tag_sha,
            ))
        report["status"] = "PASS"
    except Exception as error:  # noqa: BLE001 - preserve a reviewable blocked report.
        report["error"] = f"{type(error).__name__}: {error}"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

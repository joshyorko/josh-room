from __future__ import annotations

import pytest
from shared_runtime_fixtures import consumers as _coherent_release_fixture

from scripts.verify_release_readiness import (
    CI_REQUIRED_CHECKS,
    CI_WORKFLOW_PATH,
    GITHUB_ACTIONS_APP_ID,
    validate_green_checks,
    validate_release_assets,
    validate_runtime_compatibility,
)

SOURCE_SHA = "a" * 40


def _trusted_ci():
    workflow_id = 341135066
    run_id = 12345
    run = {
        "id": run_id,
        "workflow_id": workflow_id,
        "path": CI_WORKFLOW_PATH,
        "repository": {"full_name": "joshyorko/josh-room"},
        "head_repository": {"full_name": "joshyorko/josh-room"},
        "head_sha": SOURCE_SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
    }
    jobs = []
    checks = []
    for index, name in enumerate(sorted(CI_REQUIRED_CHECKS), start=1):
        job_id = 1000 + index
        details_url = f"https://github.com/joshyorko/josh-room/actions/runs/{run_id}/job/{job_id}"
        jobs.append({
            "id": job_id,
            "name": name,
            "run_id": run_id,
            "head_sha": SOURCE_SHA,
            "status": "completed",
            "conclusion": "success",
            "html_url": details_url,
        })
        checks.append({
            "id": job_id,
            "name": name,
            "head_sha": SOURCE_SHA,
            "status": "completed",
            "conclusion": "success",
            "app": {"id": GITHUB_ACTIONS_APP_ID, "slug": "github-actions"},
            "details_url": details_url,
        })
    return workflow_id, run, jobs, checks


def test_release_readiness_requires_the_complete_ci_matrix_on_exact_source_sha():
    workflow_id, run, jobs, checks = _trusted_ci()
    report = validate_green_checks(run, jobs, checks, source_sha=SOURCE_SHA, workflow_id=workflow_id)

    assert report["source_sha"] == SOURCE_SHA
    assert report["workflow"]["path"] == CI_WORKFLOW_PATH
    assert report["workflow"]["run_id"] == 12345
    assert set(report["checks"]) == set(CI_REQUIRED_CHECKS)


@pytest.mark.parametrize("change", ["missing", "failed", "in_progress", "stale_sha"])
def test_release_readiness_rejects_incomplete_failed_or_stale_ci(change):
    workflow_id, run, jobs, checks = _trusted_ci()
    if change == "missing":
        jobs = jobs[:-1]
    elif change == "failed":
        jobs[0]["conclusion"] = "failure"
    elif change == "in_progress":
        jobs[0]["status"] = "in_progress"
    else:
        run["head_sha"] = "b" * 40
        checks[0]["head_sha"] = "b" * 40

    with pytest.raises(ValueError):
        validate_green_checks(run, jobs, checks, source_sha=SOURCE_SHA, workflow_id=workflow_id)


def test_same_name_checks_from_an_untrusted_workflow_or_app_cannot_satisfy_ci():
    workflow_id, run, jobs, checks = _trusted_ci()
    run["workflow_id"] = workflow_id + 1
    with pytest.raises(ValueError, match="trusted ci.yml"):
        validate_green_checks(run, jobs, checks, source_sha=SOURCE_SHA, workflow_id=workflow_id)

    workflow_id, run, jobs, checks = _trusted_ci()
    checks[0]["app"] = {"id": 99999, "slug": "untrusted-check-app"}
    with pytest.raises(ValueError, match="not green"):
        validate_green_checks(run, jobs, checks, source_sha=SOURCE_SHA, workflow_id=workflow_id)


def test_ci_job_names_from_another_run_cannot_be_reused():
    workflow_id, run, jobs, checks = _trusted_ci()
    jobs[0]["run_id"] = run["id"] + 1
    with pytest.raises(ValueError, match="not green"):
        validate_green_checks(run, jobs, checks, source_sha=SOURCE_SHA, workflow_id=workflow_id)


def test_release_readiness_rejects_controller_jat_rcc_split():
    runtime, lock = _coherent_release_fixture()
    runtime["jat"]["rcc"] = {"version": "v18.19.999"}

    with pytest.raises(ValueError, match="one shared RCC"):
        validate_runtime_compatibility(runtime, lock)


def test_release_readiness_accepts_coherent_current_runtime_receipts():
    runtime, lock = _coherent_release_fixture()

    report = validate_runtime_compatibility(runtime, lock)

    assert report["rcc_version"] == runtime["rcc"]["version"]
    assert report["platforms"] == ["linux-x64", "win32-x64"]


def test_shared_publication_is_bound_to_the_locked_producer_commit():
    runtime, lock = _coherent_release_fixture()

    def release(tag, artifacts):
        return {
            "tag_name": tag,
            "draft": False,
            "prerelease": True,
            "assets": [
                {
                    "name": artifact["archive"]["asset"],
                    "digest": "sha256:" + artifact["archive"]["sha256"],
                    "size": artifact["archive"]["size"],
                    "browser_download_url": artifact["archive"]["url"],
                }
                for artifact in artifacts.values()
            ],
        }

    tag = lock["jat"]["release_tag"]
    source = lock["jat"]["git_sha"]
    jat = release(tag, runtime["jat"]["environment_artifacts"])
    report = validate_release_assets(runtime, lock, jat_release=jat, jat_tag_sha=source)
    assert report == {"jat_release": tag}
    with pytest.raises(ValueError, match="tag target"):
        validate_release_assets(runtime, lock, jat_release=jat, jat_tag_sha="d" * 40)
    jat["assets"][1]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="archive differs"):
        validate_release_assets(runtime, lock, jat_release=jat, jat_tag_sha=source)


@pytest.mark.parametrize("damage", ["rcc", "age", "reader", "writer", "archive", "source", "controller",
                                     "extra", "legacy", "second-artifact", "platform", "imports", "stale"])
def test_shared_receipts_cannot_be_substituted(damage):
    runtime, lock = _coherent_release_fixture()
    artifact = runtime["jat"]["environment_artifacts"]["linux-x64"]
    if damage == "rcc":
        runtime["rcc"]["platforms"]["linux-x64"]["sha256"] = "0" * 64
    elif damage in {"age", "reader", "imports"}:
        artifact["verified_shared_runtime"][damage + "_sha256"] = "0" * 64
    elif damage == "writer":
        artifact["verified_shared_runtime"]["verified_writer"] = "restic-backup"
    elif damage == "archive":
        artifact["archive"]["url"] = "https://example.invalid/wrong.rcca"
    elif damage == "source":
        runtime["jat"]["source_archive"]["tree_sha256"] = "0" * 64
    elif damage == "controller":
        runtime["controller"]["source_sha256"] = "1" * 64
    elif damage == "extra":
        runtime["controller"]["environment_artifacts"] = {}
    elif damage == "legacy":
        runtime["jat"]["environment_artifact"] = artifact
    elif damage == "second-artifact":
        runtime["jat"]["environment_artifacts"]["other"] = artifact
    elif damage == "platform":
        del runtime["jat"]["environment_artifacts"]["win32-x64"]
    elif damage == "stale":
        artifact["rcc_version"] = "v18.20.0"
    with pytest.raises(ValueError):
        validate_runtime_compatibility(runtime, lock)


def test_jat_source_archive_must_be_bound_to_its_locked_source_commit():
    runtime, lock = _coherent_release_fixture()
    runtime["jat"]["source_archive"]["url"] = "https://api.github.com/repos/joshyorko/josh-all-the-things/tarball/" + "d" * 40

    with pytest.raises(ValueError, match="JAT source archive is not bound"):
        validate_runtime_compatibility(runtime, lock)

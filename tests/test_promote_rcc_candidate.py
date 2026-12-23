from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from shared_runtime_fixtures import JAT_SHA, candidates

import scripts.promote_rcc_candidate as promoter
from scripts.promote_rcc_candidate import (
    BOOTSTRAP_FILES,
    LOCKS,
    PACKAGE_MANIFESTS,
    RELEASE_CANDIDATE_LOCKS,
    RUNTIME_MANIFESTS,
    TEMPLATE_MANIFEST,
    promote_candidate,
)
from scripts.qualify_shared_runtime import controller_digest
from scripts.verify_release_readiness import validate_runtime_compatibility


def _jat_candidate(candidate):
    rcc, jat = candidates()
    assert rcc == candidate
    return jat


def test_promotion_cli_imports_when_run_by_workflow():
    result = subprocess.run(
        [sys.executable, str(Path(promoter.__file__).with_name("promote_rcc_candidate.py")), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Prepare a complete, receipt-bound controller and JAT runtime consumer update" in result.stdout


def _write_fixture(root: Path, artifacts: Path, *, source: str = "a" * 40):
    for relative in BOOTSTRAP_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("code --install-extension joshyorko.josh-room-0.1.32\n", encoding="utf-8")
    for relative in PACKAGE_MANIFESTS:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": "josh-room", "version": "0.1.32"}, indent=2) + "\n", encoding="utf-8")
    for relative in (*RUNTIME_MANIFESTS, *LOCKS):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative in RUNTIME_MANIFESTS:
            controller = path.parent / "controller/josh_room"
            controller.mkdir(parents=True)
            (controller / "__main__.py").write_bytes(b"pass")
            (path.parent / "verify_prefix.py").write_bytes(b"probe")
            old_jat = {
                "git_sha": "c" * 40,
                "release_tag": "v0.1.11-jat-runtime",
                "source_archive": {"asset": "jat-source.tar.gz", "url": "https://example.test/jat-source.tar.gz", "sha256": "7" * 64, "size": 100},
                "rcc": {"version": "v18.19.5", "platforms": {}},
                "environment_artifact": {"digest": "sha256:" + "e" * 64, "specification_digest": "sha256:" + "f" * 64, "archive": {"asset": "old-jat.rcca", "url": "https://example.test/old-jat.rcca", "sha256": "6" * 64, "size": 50}},
                "environment_artifacts": {},
            }
            path.write_text(json.dumps({"schema_version": 1, "extension_version": "0.1.32", "rcc": {"version": "v18.19.5"}, "controller": {}, "jat": old_jat}, indent=2) + "\n")
        else:
            old_jat = {
                "repository": "https://github.com/joshyorko/josh-all-the-things",
                "version": "git-cccccccc",
                "git_sha": "c" * 40,
                "release_tag": "v0.1.11-jat-runtime",
                "source_archive": {"asset": "jat-source.tar.gz", "url": "https://example.test/jat-source.tar.gz", "sha256": "7" * 64, "size": 100},
                "environment_artifact": {"release_tag": "v0.1.11-jat-runtime", "archive_url": "https://example.test/old-jat.rcca", "archive_sha256": "6" * 64, "archive_size": 50, "rcc_artifact_digest": "sha256:" + "e" * 64, "rcc_specification_digest": "sha256:" + "f" * 64, "rcc_version": "v18.19.5", "platform": "linux_amd64"},
                "environment_artifacts": {},
                "rcc": {"version": "v18.19.5", "platforms": {}},
            }
            path.write_text(json.dumps({"format_version": 1, "candidate_version": "0.1.32", "josh_room": {"version": "0.1.32", "git_sha": "a" * 40}, "template": {"oci": "ghcr.io/example/room", "version": "0.1.2"}, "rcc": {"version": "v18.19.5"}, "controller": {"platforms": {}}, "jat": old_jat}, indent=2) + "\n")

    template_path = root / TEMPLATE_MANIFEST
    template_path.parent.mkdir(parents=True, exist_ok=True)
    template_path.write_text(json.dumps({"id": "room", "version": "0.1.2"}, indent=2) + "\n")

    smoke = root / "scripts/controller_crypto_smoke.py"
    smoke.parent.mkdir()
    smoke.write_bytes(b"smoke")
    candidate, jat = candidates()
    for platform, pin in jat["environment_artifacts"].items():
        directory = artifacts / f"rcc-shared-candidate-{platform}"
        directory.mkdir(parents=True)
        receipt = {
            "source": source, "platform": platform, "rcc_version": candidate["version"],
            "rcc_sha256": candidate["platforms"][platform]["sha256"],
            "controller_sha256": controller_digest(root / "vscode-extension/runtime"),
            "probe_sha256": hashlib.sha256(b"probe").hexdigest(),
            "smoke_sha256": hashlib.sha256(b"smoke").hexdigest(),
            "jat_source": JAT_SHA, "artifact_digest": pin["digest"],
            "archive_sha256": pin["archive"]["sha256"],
            "specification_digest": pin["specification_digest"],
            "verified_shared_runtime": pin["verified_shared_runtime"],
        }
        for step in ("acquire", "prefix", "controller", "reuse"):
            receipt[step] = {"exit": 0, "verified": True, "artifact": pin["digest"]}
        (directory / "native.json").write_text(json.dumps(receipt))
    return candidate


def _inputs(root: Path) -> set[Path]:
    return {path for path in root.rglob("*") if path.is_file()}


def test_promotion_updates_both_consumers_from_verified_platform_receipts(tmp_path: Path):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    jat = _jat_candidate(candidate)
    report = promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=jat)
    assert report["status"] == "PASS"
    assert report["no_change"] is False
    assert report["release_version"] == "0.1.33"
    assert not (root / "vscode-extension/runtime/controller/conda.yaml").exists()
    for relative, lock in zip(RUNTIME_MANIFESTS, LOCKS, strict=True):
        manifest = json.loads((root / relative).read_bytes())
        validate_runtime_compatibility(manifest, json.loads((root / lock).read_bytes()))
        assert manifest["rcc"] == candidate
        assert manifest["jat"]["source_archive"] == jat["source_archive"]
        assert manifest["controller"]["source_sha256"] == controller_digest((root / relative).parent)
    for relative in BOOTSTRAP_FILES:
        assert "joshyorko.josh-room-0.1.33" in (root / relative).read_text()
    assert (root / LOCKS[0]).read_bytes() == (root / LOCKS[1]).read_bytes()
    assert (root / RUNTIME_MANIFESTS[0]).read_bytes() == (root / RUNTIME_MANIFESTS[1]).read_bytes()
    assert promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=jat)["no_change"]


@pytest.mark.parametrize("platform", ["linux-x64", "win32-x64"])
@pytest.mark.parametrize("damage", [
    "source", "platform", "rcc_version", "rcc_sha256", "controller_sha256", "probe_sha256", "smoke_sha256",
    "archive_sha256", "jat_source", "artifact_digest", "specification_digest", "verified_shared_runtime",
    "acquire", "prefix", "controller", "reuse", "exit", "bool-exit", "crossed", "unverified",
])
def test_mismatched_execution_cannot_promote_either_consumer(tmp_path, platform, damage):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    before = {path: path.read_bytes() for path in _inputs(root)}
    path = artifacts / f"rcc-shared-candidate-{platform}/native.json"
    receipt = json.loads(path.read_bytes())
    if damage == "exit":
        receipt["controller"]["exit"] = 2
    elif damage == "bool-exit":
        receipt["controller"]["exit"] = False
    elif damage == "crossed":
        receipt["prefix"]["artifact"] = "sha256:" + "f" * 64
    elif damage == "unverified":
        receipt["reuse"]["verified"] = False
    else:
        del receipt[damage]
    path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError):
        promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=_jat_candidate(candidate))
    assert {path: path.read_bytes() for path in _inputs(root)} == before


def test_first_promotion_bootstraps_missing_template_lock_from_root_lock(tmp_path: Path):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    template_lock = root / LOCKS[1]
    template_lock.unlink()

    jat_candidate = _jat_candidate(candidate)
    report = promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=jat_candidate)

    assert report["status"] == "PASS"
    assert str(LOCKS[1]) in report["changed_files"]
    assert json.loads(template_lock.read_text()) == json.loads((root / LOCKS[0]).read_text())


def test_missing_or_stale_platform_receipt_leaves_every_consumer_file_unchanged(tmp_path: Path):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    before = {path: path.read_bytes() for path in _inputs(root) if path.exists()}

    with pytest.raises(ValueError, match="stale or mismatched"):
        promote_candidate(root, candidate, artifacts, "9" * 40, jat_candidate=_jat_candidate(candidate))

    assert {path: path.read_bytes() for path in before} == before


def test_reviewable_consumer_pr_hands_off_to_a_verified_new_jat_source(tmp_path: Path):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)

    report = promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=_jat_candidate(candidate))

    assert report["status"] == "PASS"
    assert report["jat_source_handoff"] == {
        "from": "c" * 40,
        "to": JAT_SHA,
        "release_tag": "v0.1.12-jat-runtime",
        "requires_consumer_review": True,
        "state": "awaiting_consumer_pr_review",
    }
    manifest = json.loads((root / RUNTIME_MANIFESTS[0]).read_text())
    assert manifest["jat"]["git_sha"] == JAT_SHA
    assert manifest["jat"]["source_archive"]["tree_sha256"] == _jat_candidate(candidate)["source_archive"]["tree_sha256"]


def test_superseded_jat_release_blocks_promotion_before_any_write(tmp_path: Path, monkeypatch):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    jat_candidate = _jat_candidate(candidate)
    before = {path: path.read_bytes() for path in _inputs(root) if path.exists()}
    monkeypatch.setattr(promoter, "fetch_release", lambda: {"tag_name": "v18.19.6"})
    monkeypatch.setattr(promoter, "verify_release", lambda _release: candidate)
    latest_jat = _jat_candidate(candidate)
    latest_jat["release_tag"] = "v0.1.13-jat-runtime"
    monkeypatch.setattr(promoter, "fetch_latest_jat_candidate", lambda _rcc: latest_jat)

    with pytest.raises(ValueError, match="JAT runtime candidate was superseded before promotion"):
        promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=jat_candidate, verify_latest=True)

    assert {path: path.read_bytes() for path in before} == before
    (artifacts / "rcc-shared-candidate-win32-x64" / "native.json").unlink()
    with pytest.raises(FileNotFoundError):
        promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=_jat_candidate(candidate))
    assert {path: path.read_bytes() for path in before} == before


def test_superseded_rcc_candidate_blocks_promotion_before_any_write(tmp_path: Path, monkeypatch):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    before = {path: path.read_bytes() for path in _inputs(root) if path.exists()}
    monkeypatch.setattr(promoter, "fetch_release", lambda: {"tag_name": "v18.19.7"})
    monkeypatch.setattr(promoter, "verify_release", lambda _release: {**candidate, "version": "v18.19.7"})

    with pytest.raises(ValueError, match="superseded before promotion"):
        promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=_jat_candidate(candidate), verify_latest=True)

    assert {path: path.read_bytes() for path in before} == before


def test_plan_only_reports_exact_changes_without_writing_consumer_files(tmp_path: Path):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    before = {path: path.read_bytes() for path in _inputs(root) if path.exists()}

    report = promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=_jat_candidate(candidate), prepare=False)

    assert report["status"] == "PASS"
    assert report["no_change"] is False
    assert report["changed_files"]
    assert {path: path.read_bytes() for path in before} == before


def test_no_change_detection_repairs_template_drift(tmp_path: Path):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    jat_candidate = _jat_candidate(candidate)
    first = promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=jat_candidate)
    assert first["status"] == "PASS"
    template_lock = root / LOCKS[1]
    template_lock.write_text('{"format_version": 1, "rcc": {}, "controller": {}}\n', encoding="utf-8")

    repair = promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=jat_candidate)

    assert repair["no_change"] is False
    assert str(LOCKS[1]) in repair["changed_files"]
    assert json.loads(template_lock.read_text())["controller"]["source_sha256"] == controller_digest(root / "vscode-extension/runtime")


def test_promotion_repairs_stale_template_lock_versions(tmp_path: Path):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    lock = json.loads((root / RELEASE_CANDIDATE_LOCKS[1]).read_text())
    lock["template"]["version"] = "0.1.1"
    (root / RELEASE_CANDIDATE_LOCKS[1]).write_text(json.dumps(lock), encoding="utf-8")

    report = promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=_jat_candidate(candidate))

    assert report["status"] == "PASS"
    assert json.loads((root / TEMPLATE_MANIFEST).read_text())["version"] == "0.1.3"
    for relative in RELEASE_CANDIDATE_LOCKS:
        assert json.loads((root / relative).read_text())["template"]["version"] == "0.1.3"


@pytest.mark.parametrize("rcc_field,stale", [("rcc_version", "v18.19.5"), ("rcc_source_sha", "0" * 40)])
def test_stale_jat_rcc_combination_cannot_overwrite_current_consumers(tmp_path, rcc_field, stale):
    root, artifacts = tmp_path / "repo", tmp_path / "artifacts"
    candidate = _write_fixture(root, artifacts)
    jat_candidate = _jat_candidate(candidate)
    jat_candidate[rcc_field] = stale
    before = {path: path.read_bytes() for path in _inputs(root) if path.exists()}
    with pytest.raises(ValueError):
        promote_candidate(root, candidate, artifacts, "a" * 40, jat_candidate=jat_candidate)
    assert {path: path.read_bytes() for path in before} == before

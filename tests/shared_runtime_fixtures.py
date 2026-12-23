"""Synthetic shared release fixtures, with independently constructed native receipts."""

import gzip
import hashlib
import io
import json
import tarfile

from scripts.jat_runtime_candidate import verify_release

JAT_SHA = "a" * 40
RCC_SHA = "ba834191c7e408fc37700f675c841e03222cec35"
RCC_VERSION = "v18.20.2"


def sources(extra=()):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in ("robot.yaml", "conda.yaml", "src/jat/cli.py", "runtime/rcc.json", *extra):
            item = tarfile.TarInfo("producer/" + name)
            item.size = len(name)
            archive.addfile(item, io.BytesIO(name.encode()))
    return gzip.compress(buffer.getvalue(), mtime=0)


def release_fixture():
    tag = "v0.1.12-jat-runtime"
    assets = {}
    payloads = {}
    receipts = {}
    platforms = {
        "linux-x64": ("linux_amd64", "jat-runtime-linux-amd64.rcca", "jat-runtime-linux-amd64.json", "rcc-linux64"),
        "win32-x64": ("windows_amd64", "jat-runtime-windows-amd64.rcca", "jat-runtime-windows-amd64.json", "rcc-windows64.exe"),
    }
    rcc_platforms = {
        "linux-x64": {"asset": "rcc-linux64", "url": f"https://github.com/joshyorko/rcc/releases/download/{RCC_VERSION}/rcc-linux64", "sha256": "1" * 64, "size": 100},
        "win32-x64": {"asset": "rcc-windows64.exe", "url": f"https://github.com/joshyorko/rcc/releases/download/{RCC_VERSION}/rcc-windows64.exe", "sha256": "2" * 64, "size": 200},
    }
    for platform, (receipt_platform, archive_name, receipt_name, rcc_asset) in platforms.items():
        archive_body = f"synthetic immutable {platform} JAT archive".encode()
        receipt = {
            "format_version": 3,
            "hauler_version": "v2.2.0-dev.5",
            "verified_shared_runtime": {
                "protocol": 1, "age": "1.3.1", "restic": "0.19.1",
                "python": "3.13.11", "boto3": "1.43.82", "zstandard": "0.25.0",
                "age_sha256": "1" * 64, "age_keygen_sha256": "2" * 64,
                "reader_sha256": "3" * 64, "restic_sha256": "4" * 64,
                "verified_writer": "restic-backup" if platform == "win32-x64" else "room-append-v1",
                "imports_sha256": None if platform == "win32-x64" else "5" * 64,
            },
            "operation": "build",
            "success": True,
            "jat_git_sha": JAT_SHA,
            "rcc_version": RCC_VERSION,
            "rcc_source": {
                "repository": "https://github.com/joshyorko/rcc",
                "tag": RCC_VERSION,
                "commit": RCC_SHA,
                "asset": rcc_asset,
                "sha256": rcc_platforms[platform]["sha256"],
            },
            "platform": receipt_platform,
            "artifact_digest": "sha256:" + ("3" if platform == "linux-x64" else "4") * 64,
            "specification_digest": "sha256:" + ("5" if platform == "linux-x64" else "6") * 64,
            "archive": {"filename": archive_name, "sha256": hashlib.sha256(archive_body).hexdigest(), "size": len(archive_body)},
            "verified_acquire": {"fresh_home": True, "no_build": True},
            "verified_no_build": {"fresh_home": True, "no_build": True},
            "verified_exec": {"fresh_home": True},
            "verified_warm_reuse": {"fresh_home": True, "no_build": True, "provider_unavailable": True},
            "verified_hauler": {"fresh_home": True, "resolved_under_conda_prefix": True, "exit_code": 0},
        }
        receipt_body = json.dumps(receipt).encode()
        payloads[receipt_name] = receipt_body
        receipts[receipt_name] = receipt
        assets[archive_name] = {"name": archive_name, "digest": "sha256:" + hashlib.sha256(archive_body).hexdigest(), "size": len(archive_body)}
        assets[receipt_name] = {"name": receipt_name, "digest": "sha256:" + hashlib.sha256(receipt_body).hexdigest(), "size": len(receipt_body)}
    provenance = {
        "format_version": 1,
        "release_tag": tag,
        "jat_git_sha": JAT_SHA,
        "rcc_version": RCC_VERSION,
        "workflow_run": {"id": 12345, "url": "https://github.com/joshyorko/josh-all-the-things/actions/runs/12345"},
        "platforms": {
            "linux_amd64": {
                "receipt": "jat-runtime-linux-amd64.json",
                "archive": {"asset": "jat-runtime-linux-amd64.rcca", "sha256": assets["jat-runtime-linux-amd64.rcca"]["digest"].removeprefix("sha256:"), "size": assets["jat-runtime-linux-amd64.rcca"]["size"]},
                "artifact_digest": receipts["jat-runtime-linux-amd64.json"]["artifact_digest"],
                "specification_digest": receipts["jat-runtime-linux-amd64.json"]["specification_digest"],
            },
            "windows_amd64": {
                "receipt": "jat-runtime-windows-amd64.json",
                "archive": {"asset": "jat-runtime-windows-amd64.rcca", "sha256": assets["jat-runtime-windows-amd64.rcca"]["digest"].removeprefix("sha256:"), "size": assets["jat-runtime-windows-amd64.rcca"]["size"]},
                "artifact_digest": receipts["jat-runtime-windows-amd64.json"]["artifact_digest"],
                "specification_digest": receipts["jat-runtime-windows-amd64.json"]["specification_digest"],
            },
        },
    }
    provenance["hauler_version"] = "v2.2.0-dev.5"
    for name, item in provenance["platforms"].items():
        receipt = receipts[item["receipt"]]
        item.update(rcc_source=receipt["rcc_source"], verified_shared_runtime=receipt["verified_shared_runtime"],
                    freeze=f"environment_{name}_freeze.yaml")
    provenance_body = json.dumps(provenance).encode()
    payloads["jat-runtime-provenance.json"] = provenance_body
    assets["jat-runtime-provenance.json"] = {"name": "jat-runtime-provenance.json", "digest": "sha256:" + hashlib.sha256(provenance_body).hexdigest(), "size": len(provenance_body)}
    release = {"tag_name": tag, "draft": False, "prerelease": True, "target_commitish": JAT_SHA, "assets": list(assets.values())}
    expected_rcc = {"version": RCC_VERSION, "source_sha": RCC_SHA, "platforms": rcc_platforms}
    source_archive_payload = sources()
    return release, expected_rcc, payloads, source_archive_payload


def candidates():
    release, rcc, data, source = release_fixture()
    jat = verify_release(release, release_commit_sha=JAT_SHA, expected_rcc=rcc,
                         asset_payloads=data, source_archive_payload=source)
    return rcc, dict(jat, status="QUALIFIED")


def consumers():
    rcc, candidate = candidates()
    controller = {"source_sha256": "d" * 64, "probe_sha256": "e" * 64}
    common = {"git_sha": JAT_SHA, "release_tag": candidate["release_tag"],
                  "source_archive": candidate["source_archive"], "producer_workflow_run": candidate["workflow_run"]}
    platforms = candidate["environment_artifacts"]
    locks = {}
    for lane, name in (("linux-x64", "linux_amd64"), ("win32-x64", "windows_amd64")):
        artifact = platforms[lane]
        artifact.update(rcc_version=RCC_VERSION, rcc_source_sha=RCC_SHA)
        locks[name] = {"rcc_artifact_digest": artifact["digest"],
                           "rcc_specification_digest": artifact["specification_digest"],
                           "archive_sha256": artifact["archive"]["sha256"], "archive_size": artifact["archive"]["size"],
                           "rcc_version": RCC_VERSION, "rcc_source_sha": RCC_SHA,
                           "verified_shared_runtime": artifact["verified_shared_runtime"]}
    runtime = {"rcc": rcc, "controller": controller, "jat": dict(common, environment_artifacts=platforms)}
    lock = {"rcc": rcc, "controller": controller, "jat": dict(common, environment_artifacts=locks)}
    return runtime, json.loads(json.dumps(lock))

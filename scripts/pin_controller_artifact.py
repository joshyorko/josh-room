#!/usr/bin/env python3
"""Atomically pin a verified controller artifact into both runtime manifests."""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path

SHA256_DIGEST_LENGTH = len("sha256:") + 64

def _is_sha256_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == SHA256_DIGEST_LENGTH
        and value.startswith("sha256:")
        and all(char in "0123456789abcdef" for char in value[7:])
    )

def controller_artifact_pin(receipt_value: dict, artifact: Path, release_tag: str, source_sha: str, platform: str) -> dict:
    archive = receipt_value.get("archive", {})
    observed = hashlib.sha256(artifact.read_bytes()).hexdigest()
    if observed != archive.get("sha256") or artifact.stat().st_size != archive.get("size"):
        raise ValueError("controller artifact archive SHA256 or size does not match receipt")
    artifact_digest = receipt_value.get("artifact_digest")
    if not _is_sha256_digest(artifact_digest):
        raise ValueError("controller artifact receipt artifact digest is invalid")
    rcc_version = receipt_value.get("rcc_version")
    if not isinstance(rcc_version, str) or not re.fullmatch(r"v18\.(?:19\.\d+|20\.0)", rcc_version):
        raise ValueError("controller artifact receipt must use an allowlisted RCC release")
    if receipt_value.get("platform") != platform:
        raise ValueError("controller artifact receipt platform does not match the requested pin")
    asset = artifact.name
    specification_digest = receipt_value.get("specification_digest")
    if not _is_sha256_digest(specification_digest):
        raise ValueError("controller artifact receipt specification digest is invalid")
    if not isinstance(source_sha, str) or len(source_sha) != 40 or any(char not in "0123456789abcdef" for char in source_sha):
        raise ValueError("expected controller source commit must be a full lowercase Git SHA")
    if receipt_value.get("source") != source_sha:
        raise ValueError("controller artifact receipt source commit does not match the requested source commit")
    if not isinstance(release_tag, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", release_tag):
        raise ValueError("controller artifact release tag is invalid")
    expected_assets = {
        "linux-x64": "josh-room-controller-linux-amd64.rcca",
        "win32-x64": "josh-room-controller-windows-amd64.rcca",
    }
    if platform not in expected_assets or artifact.name != expected_assets[platform]:
        raise ValueError("controller artifact filename does not match the requested platform")
    update = {
        "digest": artifact_digest,
        "specification_digest": specification_digest,
        "platform": platform,
        "archive": {
            "asset": asset,
            "url": f"https://github.com/joshyorko/josh-room/releases/download/{release_tag}/{asset}",
            "sha256": archive["sha256"],
            "size": archive["size"],
        },
    }
    return update


def pin_manifest(root: Path, template: Path, artifact: Path, receipt: Path, release_tag: str, source_sha: str, platform: str = "linux-x64") -> None:
    receipt_value = json.loads(receipt.read_text())
    update = controller_artifact_pin(receipt_value, artifact, release_tag, source_sha, platform)
    values = [json.loads(path.read_text()) for path in (root, template)]
    for value in values:
        controller = value.setdefault("controller", {})
        controller.setdefault("environment_artifacts", {})[platform] = update
        if platform == "linux-x64":
            controller["environment_artifact"] = update
    for path, value in zip((root, template), values, strict=True):
        temporary = path.with_name(f".{path.name}.{os.getpid()}")
        temporary.write_text(json.dumps(value, indent=2) + "\n")
        temporary.replace(path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--platform", choices=("linux-x64", "win32-x64"), default="linux-x64")
    args = parser.parse_args(argv)
    pin_manifest(args.root, args.template, args.artifact, args.receipt, args.release_tag, args.source_sha, args.platform)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

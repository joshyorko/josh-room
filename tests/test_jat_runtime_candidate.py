from __future__ import annotations

import hashlib
import json

import pytest
from shared_runtime_fixtures import JAT_SHA, RCC_VERSION
from shared_runtime_fixtures import release_fixture as _fixture

import scripts.jat_runtime_candidate as jat_candidate
from scripts.jat_runtime_candidate import select_latest_release, verify_release


@pytest.mark.parametrize(
    ("url", "authenticated"),
    [
        ("https://api.github.com/repos/example/project/tarball/" + JAT_SHA, True),
        ("https://github.com/example/project/releases/download/v1/archive.rcca", False),
    ],
)
def test_download_sends_github_token_only_to_github_api(monkeypatch, url, authenticated):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b"synthetic archive"

    requests = []

    def open_request(request, *, timeout):
        requests.append((request, timeout))
        return Response()

    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    monkeypatch.setattr(jat_candidate.urllib.request, "urlopen", open_request)

    assert jat_candidate._download(url) == b"synthetic archive"
    request, timeout = requests[0]
    assert timeout == 60
    assert request.get_header("Authorization") == ("Bearer synthetic-token" if authenticated else None)


def test_download_does_not_forward_github_token_through_api_redirect(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b"synthetic archive"

    requests = []

    def open_request(request, *, timeout):
        requests.append(request)
        return Response()

    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    monkeypatch.setattr(jat_candidate.urllib.request, "urlopen", open_request)

    assert jat_candidate._download("https://api.github.com/repos/example/project/tarball/" + JAT_SHA)
    api_request = requests[0]
    assert api_request.get_header("Authorization") == "Bearer synthetic-token"

    redirected = jat_candidate.urllib.request.HTTPRedirectHandler().redirect_request(
        api_request,
        None,
        302,
        "Found",
        {},
        "https://codeload.github.com/example/project/legacy.tar.gz/" + JAT_SHA,
    )
    assert redirected is not None
    assert redirected.get_header("Authorization") is None


def test_select_latest_jat_release_does_not_fall_back_to_an_older_compatible_build():
    old = {"tag_name": "v0.1.11-jat-runtime", "draft": False, "prerelease": True}
    newest = {"tag_name": "v0.1.12-jat-runtime", "draft": False, "prerelease": True}
    ignored = {"tag_name": "v0.1.13-jat-runtime", "draft": True, "prerelease": True}

    assert select_latest_release([old, newest, ignored]) is newest


def test_jat_release_requires_matching_rcc_and_two_verified_platform_receipts():
    release, expected_rcc, payloads, source_archive = _fixture()

    candidate = verify_release(release, release_commit_sha=JAT_SHA, expected_rcc=expected_rcc, asset_payloads=payloads, source_archive_payload=source_archive)

    assert candidate["release_tag"] == "v0.1.12-jat-runtime"
    assert candidate["source_sha"] == JAT_SHA
    assert candidate["rcc_version"] == RCC_VERSION
    assert candidate["source_archive"]["sha256"] == hashlib.sha256(source_archive).hexdigest()
    assert candidate["source_archive"]["size"] == len(source_archive)
    assert candidate["environment_artifacts"]["linux-x64"]["digest"].startswith("sha256:")
    assert candidate["environment_artifacts"]["win32-x64"]["archive"]["sha256"] == release["assets"][2]["digest"].removeprefix("sha256:")


@pytest.mark.parametrize(
    ("field", "value", "assets", "message"),
    [
        ("rcc_version", "v18.19.5", ["linux-amd64"], "RCC version differs"),
        ("hauler_version", "v2.2.0-dev.5", ["windows-amd64"], "Hauler version does not match"),
        ("hauler_version", "v2.2.0-dev.5", ["linux-amd64", "windows-amd64", "provenance"], "Hauler version does not match"),
    ],
)
def test_jat_receipt_with_incompatible_runtime_is_rejected(field, value, assets, message):
    release, expected_rcc, payloads, source_archive = _fixture()
    for name in assets:
        filename = f"jat-runtime-{name}.json"
        receipt = json.loads(payloads[filename])
        receipt[field] = value
        payload = json.dumps(receipt).encode()
        payloads[filename] = payload
        asset = next(asset for asset in release["assets"] if asset["name"] == filename)
        asset["digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()
        asset["size"] = len(payload)

    with pytest.raises(ValueError, match=message):
        verify_release(release, release_commit_sha=JAT_SHA, expected_rcc=expected_rcc, asset_payloads=payloads, source_archive_payload=source_archive)


def test_jat_release_archive_digest_must_match_github_release_asset_metadata():
    release, expected_rcc, payloads, source_archive = _fixture()
    release["assets"][0]["digest"] = "sha256:" + "0" * 64

    with pytest.raises(ValueError, match="archive asset metadata differs"):
        verify_release(release, release_commit_sha=JAT_SHA, expected_rcc=expected_rcc, asset_payloads=payloads, source_archive_payload=source_archive)


def test_jat_candidate_source_must_match_the_release_tag_target():
    release, expected_rcc, payloads, source_archive = _fixture()

    with pytest.raises(ValueError, match="does not resolve to the recorded JAT source"):
        verify_release(release, release_commit_sha="c" * 40, expected_rcc=expected_rcc, asset_payloads=payloads, source_archive_payload=source_archive)

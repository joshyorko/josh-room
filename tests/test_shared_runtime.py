"""The VSIX carries code. Both clients execute the same qualified JAT prefix."""

import json
import os
import sys
from pathlib import Path

import pytest
from shared_runtime_fixtures import sources

from scripts.jat_runtime_candidate import source_archive_digest, source_digest
from scripts.qualify_shared_runtime import controller_digest, controller_pin
from scripts.verify_release_readiness import validate_runtime_compatibility

ROOT = Path(__file__).resolve().parents[1]


def test_one_environment_per_platform_and_no_controller_builder():
    runtime = ROOT / "vscode-extension/runtime"
    manifest = json.loads((runtime / "manifest.json").read_bytes())
    lock = json.loads((ROOT / "release-lock.json").read_bytes())
    validate_runtime_compatibility(manifest, lock)
    for name in ("scripts/build_controller_artifact.py", "scripts/pin_controller_artifact.py",
                 ".github/workflows/controller-artifact.yml"):
        assert not (ROOT / name).exists()
    for directory in (runtime, ROOT / "templates/room/vscode-extension/runtime"):
        assert controller_pin(directory) == manifest["controller"]
        assert not list((directory / "controller").rglob("*.yaml"))
        assert not list(directory.rglob("*.rcca"))
        assert not (directory / "controller-artifact-manifest.json").exists()
        assert json.loads((directory / "manifest.json").read_bytes()) == manifest


def test_controller_receipt_includes_every_packaged_resource(tmp_path):
    root = tmp_path / "controller/josh_room"
    root.mkdir(parents=True)
    entry = root / "__main__.py"
    entry.write_bytes(b"pass")
    before = controller_digest(tmp_path)
    assert before == source_digest({"josh_room/__main__.py": b"pass"})
    resource = root / "resource.json"
    resource.write_bytes(b"{}")
    assert controller_digest(tmp_path) != before
    resource.unlink()
    try:
        resource.symlink_to(entry)
    except OSError:
        pytest.skip("creating symlinks requires privileges")
    with pytest.raises(ValueError, match="link"):
        controller_digest(tmp_path)


def test_source_digest_binds_all_lazy_imports_and_recipe_but_not_unrelated_docs():
    expected = source_archive_digest(sources())
    assert expected == source_archive_digest(sources(["docs/intro.md"]))
    for path in ("src/jat/more.py", "scripts/launch.py", "runtime/pins.json", "environment_linux_amd64_freeze.yaml"):
        assert expected != source_archive_digest(sources([path]))


@pytest.mark.parametrize("path", ["src/jat/cli.py", "../src/evil", "scripts/__pycache__/a.pyc", "src/a.pyc"])
def test_unsafe_archives_fail_before_execution(path):
    with pytest.raises(ValueError):
        source_archive_digest(sources([path]))


def test_packaged_controller_python_file_sets_are_byte_identical_and_importable(tmp_path):
    root = Path(__file__).parents[1]
    canonical = {path.name: path.read_bytes() for path in (root / "src/josh_room").glob("*.py")}
    for packaged_root in (
        root / "vscode-extension/runtime/controller/josh_room",
        root / "templates/room/vscode-extension/runtime/controller/josh_room",
    ):
        packaged = {path.name: path.read_bytes() for path in packaged_root.glob("*.py")}
        assert set(packaged) == set(canonical)
        assert packaged == canonical
        result = __import__("subprocess").run(
            [sys.executable, "-c", "import josh_room.encryption_domain, josh_room.cli, josh_room.jat; print(josh_room.encryption_domain.__file__)"],
            env={**os.environ, "PYTHONPATH": str(packaged_root.parent), "JOSH_ROOM_EXTENSION_MODE": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert str(packaged_root) in result.stdout

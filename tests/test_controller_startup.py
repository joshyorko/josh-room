"""Imports can reuse only source-matched, checked code in the managed artifact."""

import hashlib
import importlib.util
import json
import os
import py_compile
import sys
import zipfile
from importlib.machinery import PathFinder, SourceFileLoader
from pathlib import Path

import pytest

from josh_room import controller_startup as startup


@pytest.fixture
def bundle(tmp_path):
    if sys.platform != "linux":
        pytest.skip("Only Linux artifacts include prepared imports")
    prefix = tmp_path / "runtime"
    root = tmp_path / "controller"
    prefix.mkdir()
    root.mkdir()
    name = "synthetic_startup"
    source = root / f"{name}.py"
    source.write_text("result = 10\n")
    archive = prefix / "josh-room-startup.zip"
    receipt = prefix / "josh-room-startup.json"

    def build(mode=py_compile.PycInvalidationMode.CHECKED_HASH):
        code = tmp_path / "synthetic.pyc"
        py_compile.compile(str(source), cfile=str(code), doraise=True, invalidation_mode=mode)
        entry = zipfile.ZipInfo(f"{name}/controller/{source.name}")
        entry.comment = hashlib.sha256(source.read_bytes()).digest()
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr(entry, code.read_bytes())
        receipt.write_text(json.dumps({
            "schema": 1, "python": sys.implementation.cache_tag,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        }))
        return startup._prepared_imports(prefix, root, receipt)

    return build, name, source, archive, receipt


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_non_linux_controllers_never_consult_the_archive(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setenv("JOSH_ROOM_CONTROLLER_ROOT", str(Path(startup.__file__).resolve().parents[1]))
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_MODE", "1")
    monkeypatch.setenv("JOSH_ROOM_CONTROLLER_ARTIFACT", "sha256:" + "1" * 64)
    monkeypatch.setattr(startup, "_prepared_imports", lambda *_: pytest.fail("unexpected archive read"))
    startup.use_managed_bytecode()


def test_managed_module_uses_native_loader_and_rechecks_source(bundle, monkeypatch):
    build, name, source, _, _ = bundle
    finder = build()
    attr = source.stat()
    spec = finder.find_spec(name, [str(source.parent)])
    assert spec.origin == str(source)
    assert spec.loader.get_source(name) == source.read_text()
    with monkeypatch.context() as m:
        m.setattr(spec.loader, "source_to_code", lambda *a, **k: pytest.fail("unexpected recompile"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.result == 10
    source.write_text("result = 42\n")
    os.utime(source, ns=(attr.st_atime_ns, attr.st_mtime_ns))
    new = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(new)
    assert new.result == 42
    assert finder.find_spec(name, [str(source.parent)], target=new) is None
    assert finder.find_spec("unrelated", [str(source.parent)]) is None


@pytest.mark.parametrize("mode", [py_compile.PycInvalidationMode.UNCHECKED_HASH, py_compile.PycInvalidationMode.TIMESTAMP])
def test_never_load_unchecked_or_timestamp_bytecode(bundle, mode):
    build, name, source, _, _ = bundle
    spec = build(mode).find_spec(name, [str(source.parent)])
    with pytest.raises(FileNotFoundError):
        spec.loader.get_data(spec.cached)


def test_same_name_outside_selected_package_uses_ordinary_source(bundle, tmp_path):
    build, name, source, _, _ = bundle
    finder = build()
    (tmp_path / source.name).write_text("result = 12\n")
    spec = finder.find_spec(name, [str(tmp_path)])
    assert type(spec.loader) is SourceFileLoader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.result == 12


@pytest.mark.parametrize("damage", ["missing", "wrong-digest", "archive", "truncated", "wrong-python", "symlink"])
def test_invalid_archive_or_receipt_disables_compiled_imports(bundle, damage):
    build, _, source, archive, receipt = bundle
    assert build()
    if damage == "missing":
        receipt.unlink()
    elif damage == "wrong-digest":
        receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), "sha256": "0" * 64}))
    elif damage == "archive":
        archive.write_bytes(b"damaged")
    elif damage == "truncated":
        receipt.write_bytes(b"{")
    elif damage == "wrong-python":
        receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), "python": "unsupported"}))
    else:
        other = archive.rename(archive.with_suffix(".other"))
        archive.symlink_to(other)
    assert startup._prepared_imports(archive.parent, source.parent, receipt) is None


def test_only_scope_to_managed_controller_and_place_after_custom_resolvers(bundle, monkeypatch):
    build, _, _, archive, _ = bundle
    build()
    monkeypatch.setattr(sys, "prefix", str(archive.parent))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    before = list(sys.meta_path)
    monkeypatch.setattr(sys, "meta_path", list(before))
    monkeypatch.setenv("JOSH_ROOM_EXTENSION_MODE", "1")
    monkeypatch.setenv("JOSH_ROOM_CONTROLLER_ARTIFACT", "sha256:" + "1" * 64)
    monkeypatch.setenv("JOSH_ROOM_CONTROLLER_ROOT", str(archive.parent))
    startup.use_managed_bytecode()
    assert sys.meta_path == before
    monkeypatch.setenv("JOSH_ROOM_CONTROLLER_ROOT", str(Path(startup.__file__).resolve().parents[1]))
    for key, value in (
        ("JOSH_ROOM_CONTROLLER_ROOT", ""),
        ("JOSH_ROOM_EXTENSION_MODE", "0"),
        ("JOSH_ROOM_CONTROLLER_ARTIFACT", "sha256:" + "z" * 64),
    ):
        with monkeypatch.context() as m:
            m.setenv(key, value)
            startup.use_managed_bytecode()
            assert sys.meta_path == before
    startup.use_managed_bytecode()
    index = before.index(PathFinder)
    assert sys.meta_path[:index] == before[:index]
    assert sys.meta_path[index + 1:] == before[index:]

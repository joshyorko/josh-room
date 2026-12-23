"""Use source-checked bytecode from the verified RCC environment for one command."""

import os
import sys


def use_managed_bytecode() -> None:
    artifact = os.environ.get("JOSH_ROOM_CONTROLLER_ARTIFACT", "")
    root = os.environ.get("JOSH_ROOM_CONTROLLER_ROOT")
    if (
        sys.platform != "linux" or sys.implementation.name != "cpython"
        or sys.flags.optimize or not sys.dont_write_bytecode
        or os.environ.get("JOSH_ROOM_EXTENSION_MODE") != "1"
        or not artifact.startswith("sha256:") or len(artifact) != 71
        or any(c not in "0123456789abcdef" for c in artifact[7:])
        or not root or not os.path.isabs(root)
        or os.path.realpath(root) != os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    ):
        return
    # RCC authenticates the environment before execution. Never look in a
    # workspace, a user cache or the VSIX for executable cache entries.
    from pathlib import Path

    prefix = Path(sys.prefix)
    receipt = prefix / "josh-room-startup.json"
    finder = _prepared_imports(prefix, Path(__file__).resolve().parent, receipt)
    if finder is not None:
        from importlib.machinery import PathFinder

        sys.meta_path.insert(sys.meta_path.index(PathFinder), finder)


def _prepared_imports(prefix, controller, receipt):
    if not receipt.is_file() or receipt.is_symlink():
        return None

    import hashlib
    import io
    import json
    import zipfile
    from importlib import machinery, util

    archive = prefix / "josh-room-startup.zip"
    try:
        if receipt.stat().st_size > 4096 or archive.is_symlink():
            return None
        expected = json.loads(receipt.read_bytes())
        if expected["schema"] != 1 or expected["python"] != sys.implementation.cache_tag:
            return None
        if not archive.is_file() or not 0 < archive.stat().st_size <= 24 * 1024**2:
            return None
        data = archive.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected["sha256"]:
            return None
        prepared = zipfile.ZipFile(io.BytesIO(data))
    except (OSError, KeyError, TypeError, ValueError, zipfile.BadZipFile):
        return None
    names = {entry.partition("/")[0] for entry in prepared.namelist()}
    roots = ((str(controller) + "/", "controller"), (str(prefix) + "/", "runtime"))

    class CheckedSource(machinery.SourceFileLoader):
        def __init__(self, name, path, entry):
            super().__init__(name, path)
            self._cache = util.cache_from_source(path)
            self._entry = entry

        def get_data(self, path):
            if path != self._cache:
                return super().get_data(path)
            # CPython still checks the magic and PEP 552 hash against the live
            # source. Refuse a stale source or any timestamp-based cache entry.
            source = super().get_data(self.path)
            if hashlib.sha256(source).digest() != self._entry.comment:
                raise FileNotFoundError
            try:
                code = prepared.read(self._entry)
            except (ValueError, zipfile.BadZipFile):
                raise FileNotFoundError from None
            if code[:8] != util.MAGIC_NUMBER + b"\x03\x00\x00\x00":
                raise FileNotFoundError
            return code

    class PreparedImports:
        def find_spec(self, fullname, path=None, target=None):
            if target is not None or fullname not in names:
                return None
            spec = machinery.PathFinder.find_spec(fullname, path)
            if spec is None or type(spec.loader) is not machinery.SourceFileLoader:
                return spec
            for root, label in roots:
                if spec.origin.startswith(root):
                    name = f"{fullname}/{label}/{spec.origin[len(root):]}"
                    try:
                        entry = prepared.getinfo(name)
                    except KeyError:
                        return spec
                    if entry.compress_type == zipfile.ZIP_STORED and entry.file_size <= 4 * 1024**2:
                        spec.loader = CheckedSource(fullname, spec.origin, entry)
                    break
            return spec

    return PreparedImports()

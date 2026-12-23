"""Verify the tools executed from the shared prefix, before running either product."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path


def main(pins):
    prefix = Path(os.environ["CONDA_PREFIX"]).resolve(strict=True)
    if prefix != Path(sys.prefix).resolve(strict=True) or not Path(sys.executable).resolve().is_relative_to(prefix):
        raise ValueError("interpreter is outside the acquired prefix")
    if (platform.python_version(), version("boto3"), version("zstandard")) != (
        pins["python"], pins["boto3"], pins["zstandard"],
    ):
        raise ValueError("shared package versions differ from the verified release")

    def check(path, digest):
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(prefix):
            raise ValueError("shared dependency is outside the acquired prefix")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("shared dependency does not match the verified release")

    binary = prefix / ("Scripts" if os.name == "nt" else "bin")
    for name, key in (("age", "age"), ("age-keygen", "age_keygen"),
                      ("restic", "restic"), ("josh-room-restic", "reader")):
        check(binary / (name + (".exe" if os.name == "nt" else "")), pins[key + "_sha256"])
    for name, key in (("jat-restic.json", "restic"), ("josh-room-restic-reader.json", "reader")):
        path = prefix / name
        if path.is_symlink() or json.loads(path.read_bytes())["binary_sha256"] != pins[key + "_sha256"]:
            raise ValueError("shared Restic tool receipt does not match its executable")
    if sys.platform == "linux":
        check(prefix / "josh-room-startup.zip", pins["imports_sha256"])
        receipt = prefix / "josh-room-startup.json"
        if receipt.is_symlink() or json.loads(receipt.read_bytes()) != {
            "schema": 1, "python": sys.implementation.cache_tag, "sha256": pins["imports_sha256"],
        }:
            raise ValueError("invalid shared import receipt")
    executable = Path(shutil.which("hauler") or "").resolve(strict=True)
    if not executable.is_file() or not executable.is_relative_to(prefix):
        raise ValueError("Hauler is outside the acquired prefix")
    subprocess.run([str(executable), "version"], check=True, timeout=30)


if __name__ == "__main__":
    main(json.loads(sys.argv[1]))

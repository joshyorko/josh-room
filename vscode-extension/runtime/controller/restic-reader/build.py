"""Build the checksum-pinned Restic read command into the RCC prefix."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from josh_room.tls import system_ssl_context

RESTIC = "0.19.1"
GO = "1.25.10"
SOURCE_SHA256 = "bb9b1a19040744d26d8a79be029d4e6b189c45ccc9d8831d7fe367d3c33df725"
GO_ARCHIVES = {
    "linux": ("linux-amd64.tar.gz", 59_844_667, "42d4f7a32316aa66591eca7e89867256057a4264451aca10570a715b3637ba70"),
    "win32": ("windows-amd64.zip", 67_533_694, "ca37af2dadd8544464f1a9ca7c3886499d1cdfcb263855d0a1d71f194b2bd222"),
}


def download(url, target, expected, limit):
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, context=system_ssl_context(), timeout=60) as reply, target.open("xb") as output:
        if not reply.geturl().startswith("https://"):
            raise ValueError("Restic reader build requires HTTPS")
        while chunk := reply.read(1024 * 1024):
            limit -= len(chunk)
            if limit < 0:
                raise ValueError("Restic reader build input exceeded its size limit")
            digest.update(chunk)
            output.write(chunk)
    if digest.hexdigest() != expected:
        raise ValueError("Restic reader build input differs from its pin")


def unpack(archive, into):
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            if any(not (into / item.filename).resolve().is_relative_to(into) for item in bundle.infolist()):
                raise ValueError("unsafe Go toolchain archive")
            bundle.extractall(into)
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            bundle.extractall(into, filter="data")


def main():
    if sys.platform not in GO_ARCHIVES or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise ValueError("unsupported Restic reader build platform")
    windows = sys.platform == "win32"
    suffix, size, go_hash = GO_ARCHIVES[sys.platform]
    asset = f"go{GO}.{suffix}"
    hook = Path(__file__).resolve().parent
    patch = hook / "cmd_room_read.go"
    with tempfile.TemporaryDirectory(prefix="jr-restic-") as work:
        root = Path(work).resolve()
        archives = [
            (f"https://go.dev/dl/{asset}", asset, go_hash, size),
            (f"https://codeload.github.com/restic/restic/tar.gz/refs/tags/v{RESTIC}",
             "restic.tar.gz", SOURCE_SHA256, 32 * 1024 * 1024),
        ]
        for url, name, digest, bound in archives:
            download(url, root / name, digest, bound)
            unpack(root / name, root)
        source = root / f"restic-{RESTIC}"
        command = source / "cmd/restic"
        registration = command / "main.go"
        # The exact tarball is pinned, and the single expected integration seam
        # must still be present before any built output can be admitted.
        old = b"newDumpCommand(globalOptions),"
        content = registration.read_bytes()
        if content.count(old) != 1:
            raise ValueError("unexpected Restic CLI registration")
        registration.write_bytes(content.replace(old, old + b"\n\t\tnewRoomReadCommand(globalOptions),"))
        shutil.copyfile(patch, command / patch.name)
        extension = ".exe" if windows else ""
        go = root / "go/bin" / f"go{extension}"
        output = root / f"josh-room-restic{extension}"
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GO", "CGO"))}
        env.update(GOTOOLCHAIN="local", GOENV="off", GOPROXY="https://proxy.golang.org",
                   GOSUMDB="sum.golang.org", GOMODCACHE=str(root / "modules"),
                   GOCACHE=str(root / "cache"), GOTELEMETRY="off", GOMAXPROCS="2",
                   CGO_ENABLED="0", GOWORK="off")
        subprocess.run([str(go), "build", "-mod=readonly", "-trimpath", "-buildvcs=false", "-p", "2",
                        "-ldflags", f"-s -w -buildid= -X main.version={RESTIC}",
                        "-o", str(output), "./cmd/restic"], env=env, cwd=source,
                       check=True, timeout=300)
        subprocess.run([str(output), "room-read", "--help"], check=True, timeout=10, stdout=subprocess.DEVNULL)
        prefix = Path(sys.prefix)
        binary = prefix / ("Scripts" if windows else "bin") / output.name
        binary.parent.mkdir(exist_ok=True)
        with binary.open("xb") as target, output.open("rb") as original:
            shutil.copyfileobj(original, target)
        binary.chmod(0o755)
        metadata = {
            "schema": 1, "restic": RESTIC, "upstream_sha256": SOURCE_SHA256,
            "go": GO, "toolchain_sha256": go_hash,
            "patch_sha256": hashlib.sha256(patch.read_bytes()).hexdigest(),
            "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        }
        manifest = prefix / "josh-room-restic-reader.json"
        manifest.write_text(json.dumps(metadata, sort_keys=True) + "\n", encoding="utf-8")
        notices = prefix / "josh-room-restic-notices"
        notices.mkdir()
        shutil.copyfile(source / "LICENSE", notices / "restic-LICENSE")
        shutil.copyfile(root / "go/LICENSE", notices / "go-LICENSE")
        for notice in (root / "modules").rglob("*"):
            if notice.is_file() and notice.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
                target = notices / notice.relative_to(root / "modules")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(notice, target)


if __name__ == "__main__":
    main()

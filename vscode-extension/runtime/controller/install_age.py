"""Install the official, pinned age tools into an RCC build's Python prefix."""

import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "1.3.1"
RELEASE = f"https://github.com/FiloSottile/age/releases/download/v{VERSION}"
PINS = {
    "linux": (
        "linux-amd64.tar.gz", 10_263_766,
        "bdc69c09cbdd6cf8b1f333d372a1f58247b3a33146406333e30c0f26e8f51377",
    ),
    "win32": (
        "windows-amd64.zip", 10_741_348,
        "c56e8ce22f7e80cb85ad946cc82d198767b056366201d3e1a2b93d865be38154",
    ),
}
MAX_MEMBER_BYTES = 32 * 1024 * 1024


def download(destination: Path, pin: tuple[str, int, str], context) -> None:
    asset, size, expected = pin
    with urllib.request.urlopen(f"{RELEASE}/age-v{VERSION}-{asset}", context=context, timeout=30) as response:
        if not response.geturl().startswith("https://"):
            raise ValueError("age release download requires HTTPS")
        data = response.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("age release archive does not match its pin")
    destination.write_bytes(data)


def extract(archive: Path, stage: Path, *, windows: bool) -> list[Path]:
    suffix = ".exe" if windows else ""
    names = {f"age{suffix}", f"age-keygen{suffix}", "LICENSE"}
    found = set()
    bundle = zipfile.ZipFile(archive) if windows else tarfile.open(archive, "r:gz")
    with bundle:
        for item in bundle.infolist() if windows else bundle:
            member = item.filename if windows else item.name
            name = member.removeprefix("age/")
            if member != f"age/{name}" or name not in names:
                continue
            if windows:
                mode = stat.S_IFMT(item.external_attr >> 16)
                valid = not item.is_dir() and mode in (0, stat.S_IFREG)
                size = item.file_size
            else:
                valid, size = item.isfile(), item.size
            if not valid or name in found or not 0 < size <= MAX_MEMBER_BYTES:
                raise ValueError("unsafe pinned age archive member")
            handle = bundle.open(item) if windows else bundle.extractfile(item)
            with handle, (stage / name).open("xb") as output:
                shutil.copyfileobj(handle, output)
            if (stage / name).stat().st_size != size:
                raise ValueError("incomplete pinned age archive member")
            found.add(name)
    if found != names:
        raise ValueError("pinned age archive lacks a required member")
    return [stage / f"{name}{suffix}" for name in ("age", "age-keygen")]


def main() -> None:
    if sys.argv[1:] != [VERSION] or sys.platform not in PINS or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise SystemExit("unsupported age version or RCC build platform")
    from josh_room.tls import system_ssl_context

    windows = sys.platform == "win32"
    prefix = Path(sys.prefix)
    target = prefix / ("Scripts" if windows else "bin")
    target.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="josh-room-age-") as temporary:
        stage = Path(temporary)
        archive = stage / "age-release"
        download(archive, PINS[sys.platform], system_ssl_context())
        tools = extract(archive, stage, windows=windows)
        for tool in tools:
            tool.chmod(0o755)
            version = subprocess.check_output([str(tool), "--version"], text=True, timeout=10).strip()
            if version != f"v{VERSION}":
                raise ValueError("extracted age tool has an unexpected version")
        for tool in tools:
            destination = target / tool.name
            if destination.exists() or destination.is_symlink():
                raise ValueError("staged Python prefix already contains an age executable")
            with tool.open("rb") as source, destination.open("xb") as output:
                shutil.copyfileobj(source, output)
            if not windows:
                os.chmod(destination, 0o755)
        with (prefix / "josh-room-age-LICENSE").open("xb") as license_file:
            license_file.write((stage / "LICENSE").read_bytes())


if __name__ == "__main__":
    main()

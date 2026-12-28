"""Check linked checkouts without running Git in the source repository."""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .composition_git_integrity import object_format
from .composition_lifecycle import CompositionAdmissionError
from .workspace_onboarding import _directory


def _dirty():
    raise CompositionAdmissionError(
        "composition-worktree-dirty",
        "A linked Git worktree has uncommitted work. Run git worktree list, "
        "check git status in each checkout, and commit or stash changes including untracked files before saving.",
    )


def _check_entry(store: Path, entry: Path, proof: Path, git: str) -> None:
    from .composition_updates import _read_regular

    with ExitStack() as handles:
        admin = _directory(entry)
        handles.callback(os.close, admin)
        names = set(os.listdir(admin))
        if names - {"HEAD", "ORIG_HEAD", "FETCH_HEAD", "COMMIT_EDITMSG", "index", "logs", "refs",
                    "commondir", "gitdir"}:
            raise ValueError
        if "refs" in names:
            refs = _directory(entry / "refs")
            handles.callback(os.close, refs)
            if os.listdir(refs):
                raise ValueError
        if _read_regular(admin, "commondir").rstrip(b"\n") != b"../..":
            raise ValueError
        head = _read_regular(admin, "HEAD").decode().removesuffix("\n")
        pointer = Path(_read_regular(admin, "gitdir").decode().removesuffix("\n"))
        checkout = pointer.parent
        if (pointer.name != ".git" or not pointer.is_absolute() or ".." in pointer.parts
                or checkout == store.parent or not (
                    checkout.parent == store.parent.parent
                    or checkout.is_relative_to(Path.home() / ".t3/worktrees"))):
            raise ValueError

        def run(*args, worktree=None):
            tree = "." if worktree is None else f"/proc/self/fd/{worktree}"
            with tempfile.TemporaryFile(dir=proof) as output:
                proc = subprocess.run(
                    [git, "--git-dir=.", f"--work-tree={tree}", "-c", "core.hooksPath=/dev/null", *args],
                    cwd=proof, env={"PATH": os.defpath, "HOME": str(proof), "GIT_CONFIG_NOSYSTEM": "1",
                                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0",
                                    "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "",
                                    "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
                    pass_fds=() if worktree is None else (worktree,), stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT, timeout=30, check=False,
                )
                if proc.returncode:
                    raise ValueError
                output.seek(0)
                return output.read(3)

        if head.startswith("ref: refs/heads/"):
            run("check-ref-format", head.removeprefix("ref: "))
        elif not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
            raise ValueError
        (proof / "HEAD").write_text(head + "\n")
        if not head.startswith("ref: ") and run(
            "for-each-ref", "--contains=HEAD", "--count=1", "--format=1", "refs/heads/"
        ) != b"1\n":
            raise ValueError
        index = os.open("index", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=admin)
        with os.fdopen(index, "rb") as source, (proof / "index").open("xb") as target:
            if not stat.S_ISREG(os.fstat(index).st_mode):
                raise ValueError
            shutil.copyfileobj(source, target)
        if run("diff", "--cached", "--name-only", "--no-ext-diff", "--ita-visible-in-index", "HEAD", "--"):
            _dirty()
        (proof / "index").unlink()
        try:
            live = _directory(checkout)
        except FileNotFoundError:
            return
        handles.callback(os.close, live)
        if _read_regular(live, ".git").removesuffix(b"\n") != b"gitdir: " + os.fsencode(entry):
            raise ValueError
        run("read-tree", "HEAD")
        if run("status", "--porcelain", "--untracked-files=normal", worktree=live):
            _dirty()
        (proof / "index").unlink()


def verify_worktrees(store: Path) -> None:
    """Prove branch-backed worktree indexes and any surviving checkouts are clean."""
    try:
        store = store.absolute()
        git = shutil.which("git")
        if not git:
            raise ValueError
        with tempfile.TemporaryDirectory(prefix="josh-room-worktrees-") as directory:
            proof = Path(directory)
            for name in ("objects", "refs", "packed-refs"):
                if (store / name).exists():
                    (proof / name).symlink_to(store / name)
            if object_format(store) == "sha256":
                (proof / "config").write_text("[core]\nrepositoryformatversion = 1\n[extensions]\nobjectformat = sha256\n")
            if (store / "info/exclude").exists():
                from .composition_updates import _read_regular

                info = _directory(store / "info")
                try:
                    (proof / "info").mkdir()
                    (proof / "info/exclude").write_bytes(_read_regular(info, "exclude", 1024 * 1024))
                finally:
                    os.close(info)
            entries = store / "worktrees"
            fd = _directory(entries)
            try:
                for name in sorted(os.listdir(fd)):
                    _check_entry(store, entries / name, proof, git)
            finally:
                os.close(fd)
    except CompositionAdmissionError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise CompositionAdmissionError(
            "composition-worktree-unverified",
            "A linked Git worktree could not be checked. Run git worktree list, "
            "finish pending Git operations and verify each checkout has a branch before saving.",
        ) from None

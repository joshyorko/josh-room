import os
import subprocess

import pytest

from josh_room.composition import validate_child_git
from josh_room.composition_git_integrity import verify_staged_git
from josh_room.composition_lifecycle import _child_view, capture_plan
from josh_room.config import DimensionConfig


def repository(tmp_path):
    root = tmp_path / "child"
    subprocess.run(["git", "init", "-q", root], check=True)
    (root / "file").write_text("committed")
    subprocess.run(["git", "-C", root, "add", "file"], check=True)
    subprocess.run(["git", "-C", root, "-c", "user.name=Fixture", "-c",
                    "user.email=test@example.invalid", "commit", "-qm", "initial"], check=True)
    return root


def inventory(root):
    return {p.relative_to(root).as_posix() for p in root.rglob("*")}


def test_catalog_preserves_git_history_with_inactive_worktree_config(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    root = repository(source)
    subprocess.run(["git", "-C", root, "config", "extensions.worktreeConfig", "true"], check=True)
    head = subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"])
    dimension = DimensionConfig(
        "synthetic", "Synthetic", "minio", "https://storage.example.invalid",
        "synthetic-bucket", "synthetic-profile", connection_id="synthetic",
        encryption_domain_id="00000000-0000-4000-8000-000000000001",
    )
    stage = tmp_path / "staged"
    preview = capture_plan(source, dimension, "1" * 32, "parent",
                           [{"path": "child", "outcome": "child"}], root_files_only=True)
    assert preview["request"]["child_evidence"]["child"]["capture_mode"] == "full-repository"
    _child_view(source, "child", stage, preview["request"])
    verify_staged_git(stage, inventory(stage), "full-repository", tmp_path)
    assert subprocess.check_output(["git", "-C", stage, "rev-parse", "HEAD"]) == head
    assert subprocess.check_output(["git", "-C", stage, "show", "HEAD:file"]) == b"committed"
    assert (stage / ".git/config").read_bytes() == (root / ".git/config").read_bytes()


@pytest.mark.parametrize("index_kind", ["sparse", "unconfigured-gitlink", "split"])
def test_catalog_preserves_portable_git_index(tmp_path, index_kind):
    source = tmp_path / "source"
    source.mkdir()
    root = repository(source)

    def git(*args, worktree=root):
        return subprocess.check_output(["git", "-C", worktree, *args])

    if index_kind == "sparse":
        for name in ["keep", "omit"]:
            (root / name).mkdir()
            (root / name / "file").write_text(name)
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "nested files")
        git("sparse-checkout", "set", "--cone", "--sparse-index", "keep")
        assert b"040000 " in git("ls-files", "--stage", "--sparse")
    elif index_kind == "unconfigured-gitlink":
        oid = "1" * 40
        git("update-index", "--add", "--cacheinfo", f"160000,{oid},embedded")
        (root / "embedded").mkdir()
        (root / "embedded" / "payload.txt").write_text("nested working file")
        assert b"160000 " in git("ls-files", "--stage")
    else:
        git("update-index", "--split-index")
        assert list((root / ".git").glob("sharedindex.*"))
    expected = git("ls-files", "--stage", "--sparse")
    source_index = (root / ".git/index").read_bytes()
    dimension = DimensionConfig(
        "synthetic", "Synthetic", "minio", "https://storage.example.invalid",
        "synthetic-bucket", "synthetic-profile", connection_id="synthetic",
        encryption_domain_id="00000000-0000-4000-8000-000000000001",
    )
    preview = capture_plan(source, dimension, "1" * 32, "parent",
                           [{"path": "child", "outcome": "child"}], root_files_only=True)
    staged = tmp_path / "staged"
    _child_view(source, "child", staged, preview["request"])
    verify_staged_git(staged, inventory(staged), "full-repository", tmp_path)
    assert (staged / ".git/index").read_bytes() == source_index
    assert git("ls-files", "--stage", "--sparse", worktree=staged) == expected
    assert (root / ".git/index").read_bytes() == source_index
    if index_kind == "sparse":
        assert not (staged / "omit").exists()
        assert git("show", "HEAD:omit/file", worktree=staged) == b"omit"
    elif index_kind == "unconfigured-gitlink":
        assert (staged / "embedded/payload.txt").read_text() == "nested working file"


@pytest.mark.parametrize("ref", ["HEAD", ":file"])
def test_private_verification_refuses_missing_commit_or_staged_blob(tmp_path, ref):
    root = repository(tmp_path)
    (root / "file").write_text("staged")
    subprocess.run(["git", "-C", root, "add", "file"], check=True)
    oid = subprocess.check_output(["git", "-C", root, "rev-parse", ref], text=True).strip()
    verify_staged_git(root, inventory(root), "full-repository", tmp_path)
    (root / ".git/objects" / oid[:2] / oid[2:]).unlink()
    with pytest.raises(ValueError, match="integrity"):
        verify_staged_git(root, inventory(root), "full-repository", tmp_path)


@pytest.mark.parametrize("partial", ["promisor", "config", "shallow"])
def test_incomplete_git_forms_refused_during_admission(tmp_path, partial):
    root = repository(tmp_path)
    if partial == "config":
        subprocess.run(["git", "-C", root, "config", "extensions.partialclone", "origin"], check=True)
    else:
        (root / ".git" / ("shallow" if partial == "shallow" else "objects/pack/objects.promisor")).touch()
    with pytest.raises(ValueError, match="partial|shallow"):
        validate_child_git(root, inventory(root), "full-repository")


def test_verifier_ignores_inherited_git_storage_and_local_fsck_config(tmp_path, monkeypatch):
    root = repository(tmp_path)
    subprocess.run(["git", "-C", root, "config", "fsck.skipList", "/absent"], check=True)
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", os.fspath(tmp_path / "absent"))
    verify_staged_git(root, inventory(root), "full-repository", tmp_path)


def test_verifies_packed_objects_refs_and_reflog_roots(tmp_path):
    root = repository(tmp_path)
    subprocess.run(["git", "-C", root, "gc", "-q"], check=True)
    verify_staged_git(root, inventory(root), "full-repository", tmp_path)
    blob = subprocess.check_output(["git", "-C", root, "hash-object", "-w", "--stdin"],
                                   input=b"reflog only").decode().strip()
    subprocess.run(["git", "-C", root, "update-ref", "--create-reflog", "refs/test/proof", blob], check=True)
    subprocess.run(["git", "-C", root, "update-ref", "refs/test/proof", "HEAD"], check=True)
    (root / ".git/objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(ValueError, match="integrity"):
        verify_staged_git(root, inventory(root), "full-repository", tmp_path)


@pytest.mark.parametrize("state", [
    "clean", "ignored", "stale", "stale-staged", "staged", "unstaged", "untracked", "assume-unchanged",
    "locked", "bad-link", "detached", "orphan", "changed-after-review",
])
def test_catalog_linked_worktrees(tmp_path, monkeypatch, state):
    from josh_room.composition_lifecycle import CompositionAdmissionError

    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "source"
    root = repository(source)
    linked = tmp_path / ".t3/worktrees/example/topic"

    def git(*args, cwd=linked):
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                        *args], cwd=cwd, check=True)

    git("worktree", "add", "-qb", "topic", linked, cwd=root)
    admin = root / ".git/worktrees/topic"
    if state == "clean":
        git("config", "extensions.worktreeConfig", "true", cwd=root)
    if state == "assume-unchanged":
        git("update-index", "--assume-unchanged", "file")
    if state in {"staged", "unstaged", "stale-staged", "assume-unchanged"}:
        (linked / "file").write_text("unfinished")
    if state in {"staged", "stale-staged"}:
        git("add", "file")
    if state.startswith("stale"):
        linked.rename(tmp_path / "moved")
    if state == "ignored":
        (root / ".git/info/exclude").write_text("local.cache\n")
        (linked / "local.cache").write_text("generated")
    if state == "untracked":
        (linked / "new").write_text("unfinished")
    if state == "locked":
        git("worktree", "lock", linked, cwd=root)
    if state == "bad-link":
        (linked / ".git").write_text("gitdir: elsewhere\n")
    if state in {"detached", "orphan"}:
        git("switch", "--detach")
        if state == "orphan":
            git("commit", "--allow-empty", "-m", "only here")

    dimension = DimensionConfig(
        "synthetic", "Synthetic", "minio", "https://storage.example.invalid",
        "synthetic-bucket", "synthetic-profile", connection_id="synthetic",
        encryption_domain_id="00000000-0000-4000-8000-000000000001",
    )

    def review():
        return capture_plan(source, dimension, "1" * 32, "parent",
                            [{"path": "child", "outcome": "child"}], root_files_only=True)

    before = (admin / "index").read_bytes()
    if state in {"clean", "ignored", "stale", "detached"}:
        stage = tmp_path / "stage"
        _child_view(source, "child", stage, review()["request"])
        assert not (stage / ".git/worktrees").exists()
        git("fsck", "--full", cwd=stage)
    else:
        if state == "changed-after-review":
            request = review()["request"]
            (linked / "file").write_text("unfinished")
        with pytest.raises(CompositionAdmissionError) as failure:
            if state == "changed-after-review":
                _child_view(source, "child", tmp_path / "stage", request)
            else:
                review()
        code = "unverified" if state in {"locked", "bad-link", "orphan"} else "dirty"
        assert failure.value.result["error_code"] == f"composition-worktree-{code}"
        assert str(tmp_path) not in str(failure.value)
    assert (admin / "index").read_bytes() == before

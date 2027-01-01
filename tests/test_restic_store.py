import hashlib
import importlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest


def api():
    spec = importlib.util.find_spec("josh_room.restic_store")
    assert spec is not None, "the ResticStore adapter module has not been implemented"
    return importlib.import_module("josh_room.restic_store")


def test_exact_reader_verifies_prefix_binary_before_dispatch(monkeypatch, tmp_path):
    import hashlib

    module = api()
    monkeypatch.setattr(module.sys, "prefix", str(tmp_path))
    directory = tmp_path / ("Scripts" if os.name == "nt" else "bin")
    directory.mkdir()
    executable = directory / ("josh-room-restic.exe" if os.name == "nt" else "josh-room-restic")
    executable.write_bytes(b"synthetic compiled reader")
    (tmp_path / "josh-room-restic-reader.json").write_text(json.dumps({
        "schema": 1, "restic": module.RESTIC_VERSION,
        "binary_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
    }))
    calls = []

    def process(args, **_kwargs):
        calls.append(args)
        return FakeProcess(b"read")

    password = tmp_path / "password"
    password.write_text("synthetic")
    password.chmod(0o600)
    expected = module.RepositoryInfo("a" * 64, 2)
    with module.ResticStore(repository=tmp_path, cache_dir=tmp_path / "cache",
                            password_file=password, process_factory=process) as store:
        assert store.bind_exact_reader(expected) == expected
        assert store.read_snapshot_file("b" * 64, "c" * 64, "/any/eligible.txt", max_bytes=5) == b"read"
        with pytest.raises(module.ResticStoreError):
            store._capture(["ls"])
        executable.write_bytes(b"modified")
        with pytest.raises(module.ResticStoreError):
            store.bind_exact_reader(expected)
    assert calls == [[str(executable), "--no-lock", "room-read", expected.repository_id,
                      "b" * 64, "c" * 64, "/any/eligible.txt", "5"]]


def test_repository_config_rejects_bool_format_and_invalid_repository_id():
    module = api()
    repository_id = "a" * 64

    with pytest.raises(module.ResticStoreError):
        module.parse_repository_config(json.dumps({"id": repository_id, "version": True}))
    with pytest.raises(module.ResticStoreError):
        module.parse_repository_config(json.dumps({"id": "not-a-repository-id", "version": 2}))


def test_backup_stream_rejects_bool_counters_unknown_type_and_oversized_line():
    module = api()
    events = [
        json.dumps({"message_type": "summary", "snapshot_id": None, "errors": 0,
                    "files_new": True, "files_changed": 0, "files_unmodified": 0,
                    "data_added": 0, "data_added_packed": 0, "total_bytes_processed": 0})
    ]
    with pytest.raises(module.ResticStoreError):
        module.parse_backup_events(events)
    with pytest.raises(module.ResticStoreError):
        module.parse_backup_events(['{"message_type":"future_event"}'])
    with pytest.raises(module.ResticStoreError):
        module.parse_backup_events(["not-json"])
    with pytest.raises(module.ResticStoreError):
        module.parse_backup_events(["x" * 33], max_event_bytes=32)


def test_backup_stream_requires_one_zero_error_terminal_summary():
    module = api()
    snapshot_id = "c" * 64
    failed_summary = summary(snapshot_id, errors=1).decode()
    with pytest.raises(module.ResticStoreError) as failure:
        module.parse_backup_events(
            [json.dumps({"message_type": "error", "message": "/private/workspace/file"}), failed_summary]
        )
    assert failure.value.code == module.ResticStoreErrorCode.BACKUP_ERRORS
    assert failure.value.orphan_snapshot_id == snapshot_id
    with pytest.raises(module.ResticStoreError):
        module.parse_backup_events([json.dumps({"message_type": "status"})])
    with pytest.raises(module.ResticStoreError):
        module.parse_backup_events([summary(snapshot_id), json.dumps({"message_type": "status"})])


def test_snapshot_and_entry_parsers_return_only_bounded_metadata():
    module = api()
    snapshot_id = "a" * 64
    tree_id = "b" * 64
    source_paths = ["/synthetic/room"]
    snapshot = module.parse_snapshot(
        json.dumps(
            [{"id": snapshot_id, "tree": tree_id, "paths": source_paths,
              "time": "2026-10-02T00:00:00Z"}]
        ),
        snapshot_id,
    )
    entries = list(
        module.parse_snapshot_entries(
            [
                json.dumps(
                    {
                        "struct_type": "snapshot",
                        "message_type": "snapshot",
                        "id": snapshot_id,
                        "tree": tree_id,
                        "paths": source_paths,
                    }
                ),
                json.dumps(
                    {
                        "struct_type": "node",
                        "message_type": "node",
                        "path": "/file.sock",
                        "name": "file.sock",
                        "type": "socket",
                        "mode": 49663,
                        "size": 0,
                    }
                ),
            ],
            snapshot,
        )
    )

    assert snapshot.tree_id == tree_id
    assert entries[0].entry_type == "socket"
    assert entries[0].path == "file.sock"
    assert entries[0].mode == 49663


def test_restic_ls_virtual_paths_are_normalized_and_escape_paths_rejected():
    module = api()
    snapshot = module.SnapshotInfo(
        snapshot_id="a" * 64,
        tree_id="b" * 64,
        parent_snapshot_id=None,
        time="2026-10-02T00:00:00Z",
        paths=("/synthetic/room",),
    )
    header = {
        "struct_type": "snapshot",
        "message_type": "snapshot",
        "id": snapshot.snapshot_id,
        "tree": snapshot.tree_id,
        "paths": list(snapshot.paths),
    }
    valid_node = {
        "struct_type": "node",
        "message_type": "node",
        "path": "/nested/file.txt",
        "name": "file.txt",
        "type": "file",
        "size": 1,
    }

    result = list(
        module.parse_snapshot_entries(
            [json.dumps(header), json.dumps(valid_node)], snapshot
        )
    )
    assert result[0].path == "nested/file.txt"

    for dangerous_path in ("/../../escape", "//absolute", "/nested/../escape", "/nested//file"):
        bad_node = {**valid_node, "path": dangerous_path}
        with pytest.raises(module.ResticStoreError):
            list(module.parse_snapshot_entries([json.dumps(header), json.dumps(bad_node)], snapshot))


def test_restic_ls_requires_matching_message_types_snapshot_id_tree_and_paths():
    module = api()
    snapshot = module.SnapshotInfo(
        snapshot_id="a" * 64,
        tree_id="b" * 64,
        parent_snapshot_id=None,
        time="2026-10-02T00:00:00Z",
        paths=("/synthetic/room",),
    )
    header = {
        "struct_type": "snapshot",
        "message_type": "snapshot",
        "id": snapshot.snapshot_id,
        "tree": snapshot.tree_id,
        "paths": list(snapshot.paths),
    }
    node = {"struct_type": "node", "message_type": "node", "path": "/file", "type": "file"}
    cases = [
        [{**header, "message_type": "node"}, node],
        [{**header, "id": "c" * 64}, node],
        [{**header, "tree": "c" * 64}, node],
        [{**header, "paths": ["/different/root"]}, node],
        [header, {**node, "message_type": "snapshot"}],
    ]
    for records in cases:
        with pytest.raises(module.ResticStoreError):
            list(module.parse_snapshot_entries([json.dumps(record) for record in records], snapshot))


def test_restic_ls_rejects_duplicate_normalized_paths():
    module = api()
    snapshot = module.SnapshotInfo(
        snapshot_id="a" * 64,
        tree_id="b" * 64,
        parent_snapshot_id=None,
        time="2026-10-02T00:00:00Z",
        paths=("/synthetic/room",),
    )
    header = {
        "struct_type": "snapshot",
        "message_type": "snapshot",
        "id": snapshot.snapshot_id,
        "tree": snapshot.tree_id,
        "paths": list(snapshot.paths),
    }
    node = {"struct_type": "node", "message_type": "node", "path": "/file", "type": "file"}

    with pytest.raises(module.ResticStoreError):
        list(module.parse_snapshot_entries([json.dumps(header), json.dumps(node), json.dumps(node)], snapshot))


def test_snapshot_parser_rejects_short_ids_and_invalid_timestamps():
    module = api()
    with pytest.raises(module.ResticStoreError):
        module.parse_snapshot(
            json.dumps([{"id": "abcd1234", "tree": "b" * 64, "time": "2026-10-02T00:00:00Z"}]),
            "abcd1234",
        )
    with pytest.raises(module.ResticStoreError):
        module.parse_snapshot(
            json.dumps([{"id": "a" * 64, "tree": "b" * 64, "time": "not-a-time"}]),
            "a" * 64,
        )


def test_snapshot_entry_stream_enforces_entry_count_bound():
    module = api()
    snapshot = module.SnapshotInfo(
        snapshot_id="a" * 64,
        tree_id="b" * 64,
        parent_snapshot_id=None,
        time="2026-10-02T00:00:00Z",
        paths=("/synthetic/room",),
    )
    entries = [
        json.dumps(
            {"struct_type": "snapshot", "message_type": "snapshot", "id": snapshot.snapshot_id,
             "tree": snapshot.tree_id, "paths": list(snapshot.paths)}
        ),
        json.dumps({"struct_type": "node", "message_type": "node", "path": "/one", "type": "file"}),
        json.dumps({"struct_type": "node", "message_type": "node", "path": "/two", "type": "file"}),
    ]

    with pytest.raises(module.ResticStoreError):
        list(module.parse_snapshot_entries(entries, snapshot, max_entries=1))


class FakeProcess:
    def __init__(self, stdout: bytes = b"", returncode: int = 0, wait_error=None):
        self.stdout = io.BytesIO(stdout)
        self.returncode = returncode
        self.wait_error = wait_error
        self.terminated = False
        self.waited = False
        self.args = None
        self.kwargs = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.waited = True
        if self.wait_error is not None:
            raise self.wait_error
        return self.returncode

    def communicate(self, timeout=None):
        self.waited = True
        return self.stdout.read(), b""


class FakeProcesses:
    def __init__(self, processes):
        self.processes = list(processes)
        self.calls = []

    def __call__(self, args, **kwargs):
        process = self.processes.pop(0)
        process.args = list(args)
        process.kwargs = kwargs
        self.calls.append(process)
        return process


def make_store(tmp_path, processes, terminate=None, command_timeout=300):
    module = api()
    password = tmp_path / "restic-password"
    password.write_text("synthetic-restic-secret\n")
    password.chmod(0o600)
    factory = FakeProcesses(processes)
    store = module.ResticStore(
        repository=str(tmp_path / "repository"),
        cache_dir=tmp_path / "cache",
        password_file=password,
        executable="/managed/restic",
        provider_env={
            "AWS_ACCESS_KEY_ID": "synthetic-access-key",
            "AWS_SECRET_ACCESS_KEY": "synthetic-secret-key",
        },
        process_factory=factory,
        terminate_process=terminate,
        command_timeout=command_timeout,
    )
    return store, factory


def config(repository_id="a" * 64, version=2):
    return json.dumps({"id": repository_id, "version": version}).encode()


def restic_version():
    return b"restic 0.19.1 compiled with go1.26.5 on linux/amd64\n"


def test_save_reader_requires_complete_bounded_response(tmp_path, monkeypatch):
    module = api()
    monkeypatch.setattr(module.ResticStore, "_verified_reader", staticmethod(lambda **_: tmp_path / "reader"))
    message = config()
    frame = len(message).to_bytes(4, "big") + message
    end = bytes(4)
    for reply in (b"", frame[:-1], frame, frame + frame + end, end, (2**31).to_bytes(4, "big")):
        process = FakeProcess()
        read, write = os.pipe()
        process.stdin = io.BytesIO()
        process.stdout = os.fdopen(read, "rb")
        with os.fdopen(write, "wb") as output:
            output.write(reply)
        store, factory = make_store(tmp_path, [FakeProcess(restic_version()), process])
        with store, pytest.raises(module.ResticStoreError):
            store.open_for_save("a" * 64)
        assert len(factory.calls) == 2
        assert process.stdin.closed and process.stdout.closed and process.waited


def test_save_reader_rejects_wrong_bound_repository_and_stalled_reply(tmp_path, monkeypatch):
    module = api()
    monkeypatch.setattr(module.ResticStore, "_verified_reader", staticmethod(lambda **_: tmp_path / "reader"))
    for stall in (False, True):
        process = FakeProcess()
        read, write = os.pipe()
        process.stdin = io.BytesIO()
        process.stdout = os.fdopen(read, "rb")
        store, _ = make_store(tmp_path, [FakeProcess(restic_version()), process], command_timeout=0.05)
        with os.fdopen(write, "wb") as output, store, pytest.raises(module.ResticStoreError) as error:
            if not stall:
                data = config(repository_id="b" * 64)
                output.write(len(data).to_bytes(4, "big") + data + bytes(4))
                output.flush()
            store.open_for_save("a" * 64)
        expected = module.ResticStoreErrorCode.TIMED_OUT if stall else module.ResticStoreErrorCode.REPOSITORY_ID
        assert error.value.code == expected


def test_save_reader_waits_for_split_pipe_frames(monkeypatch):
    module = api()
    process = FakeProcess()
    read, write = os.pipe()
    with os.fdopen(read, "rb") as process.stdout, io.BytesIO() as process.stdin, os.fdopen(write, "wb") as output:
        reader = module._SaveSession(process, 2)
        if hasattr(module.select, "poll"):
            monkeypatch.setattr(module.time, "sleep", lambda _: pytest.fail("fixed sleep on a pollable pipe"))
        output.write(b"\0\0")
        output.flush()

        def complete_response():
            output.write(b"\0\x03row" + bytes(4))
            output.flush()

        writer = threading.Timer(0.02, complete_response)
        writer.start()
        try:
            assert reader.one("config", 16) == b"row"
        finally:
            writer.join()


def test_save_reader_cannot_reuse_an_interrupted_listing():
    module = api()
    process = FakeProcess()
    read, write = os.pipe()
    with os.fdopen(read, "rb") as process.stdout, io.BytesIO() as process.stdin, os.fdopen(write, "wb") as output:
        reader = module._SaveSession(process, 1)
        output.write((3).to_bytes(4, "big") + b"row" + bytes(4))
        output.flush()
        listing = reader.frames("list", 16)
        assert next(listing) == b"row"
        listing.close()
        with pytest.raises(module.ResticStoreError):
            reader.one("config", 16)
        assert process.stdin.getvalue() == b"list\n"


@pytest.mark.parametrize("kind", ["tree", "data"])
def test_save_reader_rejects_wrong_blob_without_retry(tmp_path, monkeypatch, kind):
    module = api()
    monkeypatch.setattr(module.ResticStore, "_verified_reader", staticmethod(lambda **_: tmp_path / "reader"))
    process = FakeProcess()
    read, write = os.pipe()
    process.stdin = io.BytesIO()
    process.stdout = os.fdopen(read, "rb")
    store, factory = make_store(tmp_path, [FakeProcess(restic_version()), process])

    def reply(data):
        output.write(len(data).to_bytes(4, "big") + data + bytes(4))
        output.flush()

    with os.fdopen(write, "wb") as output, store:
        reply(config())
        store.open_for_save("a" * 64)
        reply(b'{"nodes":[]}' if kind == "tree" else b"wrong contents")
        with pytest.raises(module.ResticStoreError) as error:
            if kind == "tree":
                store.tree_nodes("b" * 64)
            else:
                store.verify_file_blobs(["b" * 64])
        assert error.value.code == module.ResticStoreErrorCode.INVALID_OUTPUT
        assert process.stdin.getvalue() == f"config\n{kind} {'b' * 64}\n".encode()
        assert len(factory.calls) == 2


def test_stalled_save_reader_shutdown_preserves_original_error(tmp_path):
    process = FakeProcess(returncode=None, wait_error=subprocess.TimeoutExpired("inspect", 5))
    stdin = process.stdin = io.BytesIO()
    terminated = []

    def terminate(proc):
        assert proc.stdin is None
        terminated.append(proc)

    store, _ = make_store(tmp_path, [], terminate=terminate)
    with pytest.raises(ValueError, match="incomplete response"), store:
        store._save_session = SimpleNamespace(process=process)
        raise ValueError("incomplete response")
    assert terminated == [process] and stdin.closed and process.stdout.closed


def test_legacy_reader_uses_original_save_commands_but_bad_candidate_fails_closed(tmp_path, monkeypatch):
    module = api()
    monkeypatch.setattr(module.sys, "prefix", str(tmp_path))
    receipt = tmp_path / "josh-room-restic-reader.json"
    metadata = {"schema": 1, "restic": module.RESTIC_VERSION, "binary_sha256": "0" * 64}
    receipt.write_text(json.dumps(metadata))
    store, factory = make_store(tmp_path, [FakeProcess(restic_version()), FakeProcess(config())])
    with store:
        assert store.open_for_save("a" * 64).repository_id == "a" * 64
    assert [call.args[1:] for call in factory.calls] == [["version"], ["cat", "config"]]
    receipt.write_text(json.dumps(dict(metadata, inspect_protocol=1, inspect_sha256="1" * 64)))
    with store, pytest.raises(module.ResticStoreError) as error:
        store.open_for_save("a" * 64)
    assert error.value.code == module.ResticStoreErrorCode.VERSION_MISMATCH
    assert len(factory.calls) == 2


def summary(snapshot_id=None, **extra):
    value = {
        "message_type": "summary",
        "snapshot_id": snapshot_id,
        "errors": 0,
        "files_new": 0,
        "files_changed": 0,
        "files_unmodified": 1,
        "data_added": 0,
        "data_added_packed": 0,
        "total_bytes_processed": 12,
    }
    value.update(extra)
    return json.dumps(value).encode() + b"\n"


@pytest.mark.parametrize("exit_code", [0, 3, 130])
def test_scoped_capture_binds_backup_once_and_requires_process_success(tmp_path, monkeypatch, exit_code):
    module = api()
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.ResticStore, "_verified_reader", staticmethod(lambda **_: tmp_path / "reader"))
    root = tmp_path / "child"
    root.mkdir()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    exclude = private / ("excludes-" + "d" * 32)
    exclude.write_text("local.log\n")
    parent = "b" * 64
    tag = "composition:jat-" + "c" * 32
    binding = module.ChildCapture(root.resolve(), private.resolve(), parent, tag)
    process = FakeProcess(returncode=exit_code)
    store, factory = make_store(tmp_path, [FakeProcess(restic_version()), process])
    read, write = os.pipe()
    process.stdout = os.fdopen(read, "rb")
    process.stdin = io.BytesIO()

    def respond(data):
        output.write(len(data).to_bytes(4, "big") + data + bytes(4))
        output.flush()

    with store:
        with os.fdopen(write, "wb") as output:
            respond(config())
            store.open_for_save("a" * 64, capture=binding)
            assert process.args[1:] == ["room-append", "a" * 64, parent, tag, str(private.resolve())]
            assert process.kwargs["cwd"] == root.resolve()
            options = {"workspace": root, "parent": parent, "tags": (tag,), "excludes": exclude, "skip_if_unchanged": False}
            for override in (
                {"parent": None}, {"parent": "d" * 64}, {"tags": ("other",)},
                {"skip_if_unchanged": True}, {"workspace": private}, {"excludes": None},
            ):
                with pytest.raises(module.ResticStoreError):
                    store.backup(**(options | override))
            assert process.stdin.getvalue() == b"config\n"
            respond(summary("e" * 64, data_added=4))
            result = store.backup(**options)
            assert result.effective_parent_id == parent and store.data_added_bytes == 4
            with pytest.raises(module.ResticStoreError):
                store.backup(**options)
            assert process.stdin.getvalue() == f"config\nbackup {exclude.name}\n".encode()
        if exit_code:
            with pytest.raises(module.ResticStoreError) as failure:
                store.finish_child_capture()
            assert failure.value.exit_code == exit_code
            assert failure.value.orphan_snapshot_id == "e" * 64
        else:
            store.finish_child_capture()
        assert process.waited and process.stdout.closed and len(factory.calls) == 2


def test_append_protocol_requires_a_verified_receipt_or_uses_ordinary_backup(tmp_path, monkeypatch):
    module = api()
    monkeypatch.setattr(module.sys, "prefix", str(tmp_path))
    binary = tmp_path / ("Scripts/josh-room-restic.exe" if os.name == "nt" else "bin/josh-room-restic")
    binary.parent.mkdir()
    binary.write_bytes(b"synthetic")
    receipt = tmp_path / "josh-room-restic-reader.json"
    metadata = {"schema": 1, "restic": module.RESTIC_VERSION, "binary_sha256": hashlib.sha256(b"synthetic").hexdigest(),
                    "inspect_protocol": 1, "inspect_sha256": "b" * 64}
    receipt.write_text(json.dumps(metadata))
    assert module.ResticStore._verified_reader(for_save=True, for_append=True) is None
    assert module.ResticStore._verified_reader(for_save=True) == binary
    receipt.write_text(json.dumps(dict(metadata, append_protocol=1, append_sha256="invalid")))
    with pytest.raises(module.ResticStoreError) as failure:
        module.ResticStore._verified_reader(for_save=True, for_append=True)
    assert failure.value.code == module.ResticStoreErrorCode.VERSION_MISMATCH


def initialized_store(tmp_path, backup_processes, terminate=None, command_timeout=300):
    store, factory = make_store(
        tmp_path,
        [
            FakeProcess(restic_version()),
            FakeProcess(config()),
            *backup_processes,
        ],
        terminate=terminate,
        command_timeout=command_timeout,
    )
    store.__enter__()
    info = store.initialize()
    assert info.repository_id == "a" * 64
    store.__exit__(None, None, None)
    return store, factory


def test_initialize_reads_existing_repository_and_rejects_format_or_id_mismatch(tmp_path):
    module = api()
    store, factory = make_store(
        tmp_path,
        [FakeProcess(restic_version()), FakeProcess(config(version=1))],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.initialize()
    assert failure.value.code == module.ResticStoreErrorCode.REPOSITORY_FORMAT
    assert [call.args[1:] for call in factory.calls] == [["version"], ["cat", "config"]]

    bad_id_dir = tmp_path / "bad-id"
    bad_id_dir.mkdir()
    bad_store, _ = make_store(
        bad_id_dir,
        [FakeProcess(restic_version()), FakeProcess(config(repository_id="../private/path"))],
    )
    with bad_store, pytest.raises(module.ResticStoreError):
        bad_store.initialize()


def test_initialize_creates_only_format_two_when_repository_is_missing(tmp_path):
    store, factory = make_store(
        tmp_path,
        [
            FakeProcess(restic_version()),
            FakeProcess(b"", returncode=10),
            FakeProcess(b"", returncode=0),
            FakeProcess(config()),
        ],
    )
    with store:
        info = store.initialize()

    assert info.repository_format == 2
    assert [call.args[1:] for call in factory.calls] == [
        ["version"],
        ["cat", "config"],
        ["init", "--repository-version", "2"],
        ["cat", "config"],
    ]


def test_initialize_rejects_unpinned_binary_before_repository_access(tmp_path):
    module = api()
    store, factory = make_store(
        tmp_path,
        [FakeProcess(b"restic 0.19.0\n")],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.initialize()

    assert failure.value.code == module.ResticStoreErrorCode.VERSION_MISMATCH
    assert [call.args[1:] for call in factory.calls] == [["version"]]


def test_initialize_accepts_a_concurrent_format_two_creator(tmp_path):
    store, factory = make_store(
        tmp_path,
        [
            FakeProcess(restic_version()),
            FakeProcess(b"", returncode=10),
            FakeProcess(b"repository already initialized", returncode=1),
            FakeProcess(config()),
        ],
    )
    with store:
        info = store.initialize()

    assert info.repository_format == 2
    assert [call.args[1:] for call in factory.calls][-2:] == [
        ["init", "--repository-version", "2"],
        ["cat", "config"],
    ]


def test_initialize_rejects_unknown_init_exit_even_if_config_can_be_read(tmp_path):
    module = api()
    store, factory = make_store(
        tmp_path,
        [
            FakeProcess(restic_version()),
            FakeProcess(b"", returncode=10),
            FakeProcess(b"", returncode=99),
            FakeProcess(config()),
        ],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.initialize()

    assert failure.value.code == module.ResticStoreErrorCode.UNKNOWN_EXIT
    assert [call.args[1:] for call in factory.calls] == [
        ["version"],
        ["cat", "config"],
        ["init", "--repository-version", "2"],
    ]


def test_open_existing_missing_repository_fails_without_init(tmp_path):
    module = api()
    store, factory = make_store(
        tmp_path,
        [FakeProcess(restic_version()), FakeProcess(b"", returncode=10)],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.open_existing()

    assert failure.value.code == module.ResticStoreErrorCode.REPOSITORY_MISSING
    assert [call.args[1:] for call in factory.calls] == [["version"], ["cat", "config"]]


@pytest.mark.parametrize(
    ("config_payload", "expected_code"),
    [
        (config(version=1), "repository-format-mismatch"),
        (config(repository_id="bad-id"), "repository-id-invalid"),
    ],
)
def test_open_existing_rejects_format_and_repository_id(tmp_path, config_payload, expected_code):
    module = api()
    store, _ = make_store(
        tmp_path,
        [FakeProcess(restic_version()), FakeProcess(config_payload)],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.open_existing()
    assert failure.value.code.value == expected_code


def test_ca_bundle_is_explicit_child_tls_environment_and_never_argv(tmp_path, monkeypatch):
    module = api()
    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o600)
    ca_bundle = tmp_path / "ca.pem"
    ca_bundle.write_text("synthetic public CA bundle\n")
    factory = FakeProcesses([FakeProcess(restic_version()), FakeProcess(config()), FakeProcess()])
    store = module.ResticStore(
        repository=tmp_path / "repository",
        cache_dir=tmp_path / "cache",
        password_file=password,
        ca_bundle=ca_bundle,
        executable="/managed/restic",
        process_factory=factory,
    )
    monkeypatch.setenv("RESTIC_TLS_SKIP_VERIFY", "true")
    monkeypatch.setenv("RESTIC_PASSWORD", "unrelated-secret")
    with store:
        store.open_existing()
        assert store.repository_info.repository_format == 2
        store.check()

    check_call = factory.calls[-1]
    assert check_call.kwargs["env"]["RESTIC_CACERT"] == str(ca_bundle)
    assert "RESTIC_TLS_SKIP_VERIFY" not in check_call.kwargs["env"]
    assert "RESTIC_PASSWORD" not in check_call.kwargs["env"]
    assert str(ca_bundle) not in " ".join(check_call.args)
    assert "unrelated-secret" not in " ".join(check_call.args)


def test_ca_bundle_must_be_regular_non_symlink_and_bounded(tmp_path, monkeypatch):
    module = api()
    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o600)
    target = tmp_path / "ca-target.pem"
    target.write_text("synthetic CA\n")
    link = tmp_path / "ca-link.pem"
    link.symlink_to(target)
    large = tmp_path / "large-ca.pem"
    large.write_bytes(b"synthetic CA bundle")
    monkeypatch.setattr(module, "MAX_CA_BUNDLE_BYTES", 4)

    for path in (link, tmp_path, large):
        store = module.ResticStore(
            repository=tmp_path / "repository",
            cache_dir=tmp_path / "cache",
            password_file=password,
            ca_bundle=path,
        )
        with pytest.raises(module.ResticStoreError) as failure:
            store.__enter__()
        assert failure.value.code == module.ResticStoreErrorCode.INVALID_CONFIGURATION


@pytest.mark.parametrize("unsafe", ["mode", "symlink", "owner", "size"])
def test_password_file_uses_canonical_posix_private_path_validation(
    tmp_path, monkeypatch, unsafe
):
    module = api()
    from josh_room import private_paths

    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o600)
    if unsafe == "mode":
        password.chmod(0o644)
    elif unsafe == "symlink":
        target = tmp_path / "password-target"
        target.write_text("synthetic-password\n")
        target.chmod(0o600)
        password.unlink()
        password.symlink_to(target)
    elif unsafe == "owner":
        actual_uid = os.getuid()
        monkeypatch.setattr(private_paths.os, "getuid", lambda: actual_uid + 1)
    else:
        monkeypatch.setattr(module, "MAX_PASSWORD_FILE_BYTES", 3)

    store = module.ResticStore(
        repository=tmp_path / "repository",
        cache_dir=tmp_path / "cache",
        password_file=password,
    )
    with pytest.raises(module.ResticStoreError) as failure:
        store.__enter__()
    assert failure.value.code == module.ResticStoreErrorCode.INVALID_CONFIGURATION
    assert str(tmp_path) not in str(failure.value)


def test_existing_cache_must_pass_canonical_posix_private_path_validation(tmp_path):
    module = api()
    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o600)
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o755)
    cache.chmod(0o755)
    store = module.ResticStore(
        repository=tmp_path / "repository",
        cache_dir=cache,
        password_file=password,
    )

    with pytest.raises(module.ResticStoreError) as failure:
        store.__enter__()
    assert failure.value.code == module.ResticStoreErrorCode.INVALID_CONFIGURATION


def test_windows_private_paths_delegate_to_protected_dacl_verification(tmp_path, monkeypatch):
    module = api()
    from josh_room import private_paths

    sid = "S-1-5-21-1000"

    class FakeWindowsAPI:
        def __init__(self):
            self.applied = []
            self.verified = []

        def current_user_sid(self):
            return sid

        def apply_private_acl(self, path, owner_sid, *, directory):
            self.applied.append((Path(path), owner_sid, directory))

        def read_security(self, path):
            target = Path(path)
            self.verified.append(target)
            return sid, True, private_paths._expected_aces(sid, directory=target.is_dir())

    fake_api = FakeWindowsAPI()
    monkeypatch.setattr(private_paths, "_is_windows", lambda: True)
    monkeypatch.setattr(private_paths, "_windows_api", lambda: fake_api)
    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o644)  # Windows ACL, not POSIX mode bits, is authoritative here.
    cache = tmp_path / "cache"
    store = module.ResticStore(
        repository=tmp_path / "repository",
        cache_dir=cache,
        password_file=password,
    )

    with store:
        pass

    assert fake_api.applied == [(cache, sid, True)]
    assert password in fake_api.verified
    assert cache in fake_api.verified


def test_windows_private_paths_reject_unprotected_or_wrong_owner_dacl(tmp_path, monkeypatch):
    module = api()
    from josh_room import private_paths

    sid = "S-1-5-21-1000"
    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o600)

    class UnsafeWindowsAPI:
        def current_user_sid(self):
            return sid

        def read_security(self, _path):
            return "S-1-5-21-other", False, ()

    monkeypatch.setattr(private_paths, "_is_windows", lambda: True)
    monkeypatch.setattr(private_paths, "_windows_api", UnsafeWindowsAPI)
    store = module.ResticStore(
        repository=tmp_path / "repository",
        cache_dir=tmp_path / "cache",
        password_file=password,
    )

    with pytest.raises(module.ResticStoreError) as failure:
        store.__enter__()
    assert failure.value.code == module.ResticStoreErrorCode.INVALID_CONFIGURATION


def test_capture_byte_totals_include_component_and_workspace_backups(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store, _factory = initialized_store(tmp_path, [
        FakeProcess(summary("b" * 64, data_added=101)),
        FakeProcess(summary("c" * 64, data_added=202)),
        FakeProcess(summary(None)),
    ])
    with store:
        store.backup(workspace)
        store.backup(workspace)
        store.backup(workspace)

    assert store.data_added_bytes == 303


def test_backup_uses_parent_relative_dot_and_returns_noop_without_snapshot(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    status = json.dumps(
        {"message_type": "status", "files_done": 1, "total_files": 1,
         "bytes_done": 12, "total_bytes": 12}
    ).encode() + b"\n"
    store, factory = initialized_store(
        tmp_path,
        [FakeProcess(status + summary(None))],
    )
    progress_events = []
    excludes = tmp_path / "capture.exclude"
    excludes.write_text(".venv/\n")
    with store:
        result = store.backup(
            workspace,
            parent="b" * 64,
            excludes=excludes,
            on_progress=progress_events.append,
        )

    call = factory.calls[-1]
    assert call.args[1:] == [
        "backup",
        "--json",
        "--skip-if-unchanged",
        "--no-scan",
        "--parent",
        "b" * 64,
        "--exclude-file",
        str(excludes),
        "--",
        ".",
    ]
    assert call.kwargs["cwd"] == workspace
    assert result.snapshot_id is None
    assert result.data_added_packed == 0
    assert progress_events[0].files_done == 1
    assert progress_events[0].total_files == 1
    assert result.force_scan is False
    assert result.effective_parent_id == "b" * 64


def test_composition_backup_attaches_an_exact_tag_for_crash_reconciliation(tmp_path):
    workspace = tmp_path / 'source'
    workspace.mkdir()
    store, factory = initialized_store(tmp_path, [FakeProcess(summary('b' * 64))])
    with store:
        store.backup(workspace, tags=('composition:jat-synthetic-slot',))
    assert factory.calls[-1].args[1:] == [
        'backup', '--json', '--skip-if-unchanged', '--no-scan',
        '--tag', 'composition:jat-synthetic-slot', '--force', '--', '.',
    ]


@pytest.mark.parametrize(("kind", "size", "tree"), [
    ("dir", 0, "b" * 64),
    ("symlink", 0, "b" * 64),
    ("file", 9, "b" * 64),
    ("file", 1, "c" * 64),
])
def test_pinned_file_refuses_invalid_listing_before_dump(tmp_path, kind, size, tree):
    snapshot = "a" * 64
    events = [
        {"message_type": "snapshot", "id": snapshot, "tree": tree,
         "paths": ["."], "time": "2026-10-02T00:00:00Z"},
        {"message_type": "node", "name": "entry", "path": "/entry", "type": kind, "size": size},
    ]
    listing = ("\n".join(json.dumps(event) for event in events) + "\n").encode()
    store, factory = initialized_store(tmp_path, [FakeProcess(listing)])
    with store, pytest.raises(api().ResticStoreError):
        store.read_snapshot_file(snapshot, "b" * 64, "/entry", max_bytes=8)
    assert factory.calls[-1].args[1:4] == ["--no-lock", "ls", "--json"]


@pytest.mark.integration
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_child_session_requires_new_file_pack_after_tree_read(tmp_path, damage):
    module = api()
    tool = module.ResticStore._verified_reader(for_save=True, for_append=True)
    if not tool or module.sys.platform != "linux":
        pytest.skip("requires the managed Linux child capture command")
    repo = tmp_path / "repo"
    password = tmp_path / "password"
    password.write_text(os.urandom(32).hex())
    password.chmod(0o600)
    root = tmp_path / "source"
    root.mkdir()
    (root / "initial").write_bytes(b"baseline")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    excludes = private / ("excludes-" + "1" * 32)
    excludes.write_text("ignored\n")

    def open_store():
        return module.ResticStore(repository=repo, password_file=password, cache_dir=tmp_path / "cache",
                                  executable=str(tool))

    with open_store() as store:
        repository = store.initialize()
        parent = store.backup(root).snapshot_id
    old_indices = set((repo / "index").iterdir())
    (root / "new").write_bytes(os.urandom(4096))
    tag = "composition:jat-" + "2" * 32
    capture = module.ChildCapture(root.resolve(), private.resolve(), parent, tag)
    with open_store() as store:
        store.open_for_save(repository.repository_id, capture=capture)
        store.snapshot(parent)
        saved = store.backup(root, parent=parent, excludes=excludes, tags=(tag,), skip_if_unchanged=False)
        tree = store.snapshot(saved.snapshot_id).tree_id
        blobs = store.tree_nodes(tree)["new"]["content"]
        # Keep the verified tree and index intact. Only the file data pack is lost.
        packs = []
        for index in set((repo / "index").iterdir()) - old_indices:
            raw = subprocess.check_output([
                str(tool), "--no-cache", "--repo", str(repo), "--password-file", str(password),
                "cat", "index", index.name,
            ], timeout=30)
            for pack in json.loads(raw)["packs"]:
                if any(row["type"] == "data" and row["id"] in blobs for row in pack["blobs"]):
                    packs.append(pack["id"])
        pack_id, = packs
        pack = repo / "data" / pack_id[:2] / pack_id
        original = pack.rename(tmp_path / "withheld")
        if damage == "corrupt":
            content = bytearray(original.read_bytes())
            content[len(content) // 2] ^= 1
            pack.write_bytes(content)
        with pytest.raises(module.ResticStoreError):
            store.verify_file_blobs(blobs)


@pytest.mark.integration
@pytest.mark.skipif(os.name == "nt", reason="Windows already forces every content scan")
def test_real_first_snapshot_ignores_other_room_automatic_parent(tmp_path):
    executable = os.environ.get("JOSH_ROOM_TEST_RESTIC") or shutil.which("restic")
    if not executable:
        pytest.skip("requires pinned Restic 0.19.1")
    version = subprocess.run([executable, "version"], check=True, capture_output=True).stdout.split()
    if len(version) < 2 or version[1] != b"0.19.1":
        pytest.skip("requires repository-pinned Restic 0.19.1")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    content = b"synthetic unchanged workspace\n"
    (workspace / "file.txt").write_bytes(content)
    password = tmp_path / "password"
    descriptor = os.open(password, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(os.urandom(32).hex())
    store = api().ResticStore(repository=tmp_path / "repository", cache_dir=tmp_path / "cache",
                              password_file=password, executable=executable)
    with store:
        store.initialize()
        first = store.backup(workspace)
        second = store.backup(workspace)
        assert first.snapshot_id and second.snapshot_id and first.snapshot_id != second.snapshot_id
        assert first.force_scan and second.force_scan
        assert store.snapshot(second.snapshot_id).parent_snapshot_id is None
        unchanged = store.backup(workspace, parent=second.snapshot_id)
        assert unchanged.snapshot_id is None and not unchanged.force_scan
        assert unchanged.effective_parent_id == second.snapshot_id
        destination = tmp_path / "restored"
        store.restore(second.snapshot_id, destination)
        assert (destination / "file.txt").read_bytes() == content


@pytest.mark.parametrize('tags', [('untrusted,tag',), ('../path',), ('line\nbreak',), ('-option',), ('valid',) * 5])
def test_invalid_capture_tags_never_start_backup(tmp_path, tags):
    workspace = tmp_path / 'source'
    workspace.mkdir()
    store, factory = initialized_store(tmp_path, [])
    with store, pytest.raises(api().ResticStoreError):
        store.backup(workspace, tags=tags)
    assert not any('backup' in call.args for call in factory.calls)


def test_no_scan_progress_can_omit_estimated_totals_without_losing_summary_accounting(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    status = json.dumps(
        {"message_type": "status", "files_done": 1, "bytes_done": 12}
    ).encode() + b"\n"
    store, _factory = initialized_store(
        tmp_path, [FakeProcess(status + summary("d" * 64, total_bytes_processed=12))],
    )
    progress = []
    with store:
        result = store.backup(workspace, on_progress=progress.append)
    assert progress[0].files_done == 1
    assert progress[0].bytes_done == 12
    assert progress[0].total_files is None
    assert progress[0].total_bytes is None
    assert result.total_bytes_processed == 12


def test_windows_backup_forces_content_reads_when_metadata_quickcheck_is_unsafe(
    tmp_path, monkeypatch
):
    module = api()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store, factory = initialized_store(tmp_path, [FakeProcess(summary("d" * 64))])
    monkeypatch.setattr(module.sys, "platform", "win32")

    with store:
        result = store.backup(workspace, parent="b" * 64)

    command = factory.calls[-1].args[1:]
    assert "--no-scan" in command
    assert "--skip-if-unchanged" in command
    assert "--force" in command
    assert "--parent" not in command
    assert result.force_scan is True
    assert result.effective_parent_id is None


def test_backup_exit_three_is_incomplete_with_only_bounded_orphan_id(tmp_path):
    module = api()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orphan_id = "c" * 64
    store, _ = initialized_store(
        tmp_path,
        [FakeProcess(summary(orphan_id), returncode=3)],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.backup(workspace)

    assert failure.value.code == module.ResticStoreErrorCode.INCOMPLETE_BACKUP
    assert failure.value.orphan_snapshot_id == orphan_id

    no_summary_dir = tmp_path / "no-summary"
    no_summary_dir.mkdir()
    no_summary_workspace = no_summary_dir / "workspace"
    no_summary_workspace.mkdir()
    no_summary_store, _ = initialized_store(
        no_summary_dir,
        [FakeProcess(b"", returncode=3)],
    )
    with no_summary_store, pytest.raises(module.ResticStoreError) as no_summary_failure:
        no_summary_store.backup(no_summary_workspace)
    assert no_summary_failure.value.code == module.ResticStoreErrorCode.INCOMPLETE_BACKUP
    assert no_summary_failure.value.orphan_snapshot_id is None


@pytest.mark.parametrize(
    ("exit_code", "expected_code"),
    [
        (130, "cancelled"),
        (99, "unknown-exit"),
    ],
)
def test_backup_classifies_cancelled_and_unknown_exit_with_bounded_orphan(
    tmp_path, exit_code, expected_code
):
    module = api()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orphan_id = "e" * 64
    store, _ = initialized_store(
        tmp_path,
        [FakeProcess(summary(orphan_id), returncode=exit_code)],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.backup(workspace)

    assert failure.value.code.value == expected_code
    assert failure.value.orphan_snapshot_id == orphan_id


def test_backup_hides_diagnostics_secrets_and_paths_and_terminates_unknown_output(tmp_path):
    module = api()
    workspace = tmp_path / "private-workspace"
    workspace.mkdir()
    process = FakeProcess(
        json.dumps(
            {
                "message_type": "future_event",
                "message": "synthetic-secret /private/customer/workspace",
            }
        ).encode()
        + b"\n",
        returncode=None,
    )
    terminated = []
    store, _ = initialized_store(
            tmp_path,
            [process],
            terminate=lambda child: (
                terminated.append(child),
                setattr(child, "terminated", True),
                setattr(child, "returncode", -15),
            ),
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.backup(workspace)

    assert failure.value.code == module.ResticStoreErrorCode.INVALID_OUTPUT
    assert "synthetic-secret" not in str(failure.value)
    assert "/private/customer/workspace" not in str(failure.value)
    assert terminated == [process]
    assert process.terminated


def test_provider_environment_is_allowlisted_and_password_never_enters_argv(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("AWS_PROFILE", "private-profile")
    monkeypatch.setenv("JOSH_ROOM_SECRET", "do-not-pass")
    store, factory = initialized_store(tmp_path, [FakeProcess(summary("d" * 64))])
    with store:
        store.backup(workspace)

    child = factory.calls[-1]
    assert child.kwargs["env"]["AWS_ACCESS_KEY_ID"] == "synthetic-access-key"
    assert "AWS_PROFILE" not in child.kwargs["env"]
    assert "JOSH_ROOM_SECRET" not in child.kwargs["env"]
    assert "synthetic-restic-secret" not in " ".join(child.args)


@pytest.mark.parametrize(
    "repository",
    [
        "s3:http://storage.example.test/bucket/repository",
        "s3:http://localhost.attacker.test/bucket/repository",
        # Reject non-canonical IP spellings instead of interpreting them as
        # loopback through a resolver-specific normalization rule.
        "s3:http://127.1/bucket/repository",
        "s3:http://2130706433/bucket/repository",
        "s3:http://0x7f000001/bucket/repository",
        "s3:http://%31%32%37.0.0.1/bucket/repository",
        "s3:http://[::ffff:127.0.0.1]/bucket/repository",
        "s3:https://synthetic-user:synthetic-secret@storage.example.test/bucket/repository",
        "s3:https://storage.example.test/bucket/repository?password=synthetic-secret",
        "s3:https://storage.example.test:invalid/bucket/repository",
    ],
)
def test_s3_repository_locator_rejects_embedded_credentials_and_unverified_urls(
    tmp_path, repository
):
    module = api()
    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o600)

    with pytest.raises(module.ResticStoreError) as failure:
        module.ResticStore(
            repository=repository,
            cache_dir=tmp_path / "cache",
            password_file=password,
        )

    assert failure.value.code == module.ResticStoreErrorCode.INVALID_CONFIGURATION
    assert "synthetic-secret" not in str(failure.value)


@pytest.mark.parametrize("authority", ["127.0.0.1:9000", "127.9.8.7:9000", "localhost:9000", "[::1]:9000"])
def test_s3_repository_accepts_http_only_for_canonical_loopback(authority, tmp_path):
    module = api()
    password = tmp_path / "password"
    password.write_text("synthetic-password\n")
    password.chmod(0o600)
    repository = f"s3:http://{authority}/bucket/repository"

    store = module.ResticStore(
        repository=repository,
        cache_dir=tmp_path / "cache",
        password_file=password,
    )

    assert store._repository == repository


def test_backup_cancellation_uses_shared_owned_process_terminator(tmp_path):
    module = api()
    from josh_room.adapter_contract import CancellationToken

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    status = json.dumps({"message_type": "status", "files_done": 1}).encode() + b"\n"
    process = FakeProcess(status + summary("f" * 64), returncode=None)
    token = CancellationToken()
    terminated = []
    store, _ = initialized_store(
        tmp_path,
        [process],
        terminate=lambda child: (
            terminated.append(child),
            setattr(child, "returncode", -15),
        ),
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.backup(workspace, on_progress=lambda _progress: token.cancel(), cancellation=token)

    assert failure.value.code == module.ResticStoreErrorCode.CANCELLED
    assert terminated == [process]
    assert process.stdout.closed


def test_timeout_uses_shared_owned_process_terminator(tmp_path):
    module = api()
    timeout_process = FakeProcess(
        returncode=None,
        wait_error=subprocess.TimeoutExpired("restic", timeout=0.01),
    )
    terminated = []
    store, _ = initialized_store(
        tmp_path,
        [timeout_process],
        terminate=lambda child: (
            terminated.append(child),
            setattr(child, "returncode", -15),
        ),
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.check()

    assert failure.value.code == module.ResticStoreErrorCode.TIMED_OUT
    assert terminated == [timeout_process]
    assert timeout_process.stdout.closed


def test_silent_pipe_timeout_uses_shared_terminator(tmp_path):
    module = api()
    read_fd, write_fd = os.pipe()
    process = FakeProcess(returncode=None)
    process.stdout.close()
    process.stdout = os.fdopen(read_fd, "rb", buffering=0)
    terminated = []

    def terminate(child):
        terminated.append(child)
        os.close(write_fd)
        child.returncode = -15

    store, _ = initialized_store(
        tmp_path,
        [process],
        terminate=terminate,
        command_timeout=0.02,
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.check()

    assert failure.value.code == module.ResticStoreErrorCode.TIMED_OUT
    assert terminated == [process]
    assert process.stdout.closed


def restore_status(done, total):
    return json.dumps(
        {"message_type": "status", "percent_done": done / total, "total_files": 2,
         "files_restored": 1, "total_bytes": total, "bytes_restored": done}
    ).encode() + b"\n"


def restore_summary(total=7):
    return json.dumps(
        {"message_type": "summary", "total_files": 2, "files_restored": 2,
         "total_bytes": total, "bytes_restored": total}
    ).encode() + b"\n"


def test_restore_streams_json_progress_and_returns_summary(tmp_path):
    module = api()
    snapshot_id = "1" * 64
    process = FakeProcess(restore_status(3, 7) + restore_status(6, 7) + restore_summary())
    store, factory = initialized_store(tmp_path, [process])
    seen = []
    with store:
        summary = store.restore(snapshot_id, tmp_path / "stage", on_progress=seen.append)

    assert factory.calls[-1].args[1:4] == ["restore", "--json", snapshot_id]
    assert [item.bytes_restored for item in seen] == [3, 6]
    assert summary == module.RestoreProgress(
        files_restored=2, total_files=2, bytes_restored=7, total_bytes=7
    )


@pytest.mark.parametrize(
    "stdout",
    [
        b"",
        restore_status(3, 7),
        restore_summary() + restore_status(3, 7),
        json.dumps({"message_type": "error", "item": "/x"}).encode() + b"\n" + restore_summary(),
        json.dumps({"message_type": "unexpected"}).encode() + b"\n",
    ],
)
def test_restore_rejects_incomplete_or_erroneous_json(tmp_path, stdout):
    module = api()
    store, _ = initialized_store(tmp_path, [FakeProcess(stdout)])
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.restore("1" * 64, tmp_path / "stage")
    assert failure.value.code == module.ResticStoreErrorCode.INVALID_OUTPUT


def test_restore_surfaces_restic_exit_failure(tmp_path):
    module = api()
    store, _ = initialized_store(tmp_path, [FakeProcess(b"", returncode=1)])
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.restore("1" * 64, tmp_path / "stage")
    assert failure.value.code == module.ResticStoreErrorCode.COMMAND_FAILED


def test_long_restore_with_steady_progress_outlives_idle_timeout(tmp_path):
    """The timeout bounds silence, not total transfer time."""
    import threading
    import time

    module = api()
    read_fd, write_fd = os.pipe()
    process = FakeProcess(returncode=0)
    process.stdout.close()
    process.stdout = os.fdopen(read_fd, "rb", buffering=0)

    def writer():
        with os.fdopen(write_fd, "wb", buffering=0) as stream:
            for done in range(1, 13):
                stream.write(restore_status(done, 12))
                time.sleep(0.02)
            stream.write(restore_summary(12))

    store, _ = initialized_store(tmp_path, [process], command_timeout=0.1)
    thread = threading.Thread(target=writer)
    started = time.monotonic()
    thread.start()
    try:
        with store:
            summary = store.restore("1" * 64, tmp_path / "stage")
    finally:
        thread.join()
    assert time.monotonic() - started > 0.2
    assert summary.bytes_restored == 12
    assert isinstance(summary, module.RestoreProgress)


def test_silent_restore_times_out_and_terminates(tmp_path):
    module = api()
    read_fd, write_fd = os.pipe()
    process = FakeProcess(returncode=None)
    process.stdout.close()
    process.stdout = os.fdopen(read_fd, "rb", buffering=0)
    terminated = []

    def terminate(child):
        terminated.append(child)
        os.close(write_fd)
        child.returncode = -15

    store, _ = initialized_store(tmp_path, [process], terminate=terminate, command_timeout=0.02)
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.restore("1" * 64, tmp_path / "stage")
    assert failure.value.code == module.ResticStoreErrorCode.TIMED_OUT
    assert terminated == [process]


def test_closing_entries_early_terminates_the_owned_process(tmp_path):
    snapshot_id = "a" * 64
    snapshot_metadata = json.dumps(
        [{"id": snapshot_id, "tree": "b" * 64, "paths": ["/synthetic/room"],
          "time": "2026-10-02T00:00:00Z"}]
    ).encode()
    header = json.dumps(
        {"struct_type": "snapshot", "message_type": "snapshot", "id": snapshot_id,
         "tree": "b" * 64, "paths": ["/synthetic/room"]}
    ).encode() + b"\n"
    first_entry = json.dumps(
        {"struct_type": "node", "message_type": "node", "path": "/one", "type": "file", "size": 1}
    ).encode() + b"\n"
    second_entry = json.dumps(
        {"struct_type": "node", "message_type": "node", "path": "/two", "type": "file", "size": 2}
    ).encode() + b"\n"
    process = FakeProcess(header + first_entry + second_entry, returncode=None)
    terminated = []
    store, _ = initialized_store(
        tmp_path,
        [FakeProcess(snapshot_metadata), process],
        terminate=lambda child: (
            terminated.append(child),
            setattr(child, "returncode", -15),
        ),
    )
    with store:
        stream = store.entries(snapshot_id)
        assert next(stream).path == "one"
        stream.close()

    assert terminated == [process]
    assert process.stdout.closed


def test_snapshot_entries_restore_and_check_use_only_non_destructive_commands(tmp_path):
    snapshot_id = "1" * 64
    snapshot_json = json.dumps(
        [{"id": snapshot_id, "tree": "2" * 64, "paths": ["/synthetic/room"],
          "time": "2026-10-02T00:00:00Z"}]
    ).encode()
    entries_json = (
        json.dumps(
            {"struct_type": "snapshot", "message_type": "snapshot", "id": snapshot_id,
             "tree": "2" * 64, "paths": ["/synthetic/room"]}
        ).encode()
        + b"\n"
        + json.dumps(
            {"struct_type": "node", "message_type": "node", "path": "/workspace.txt",
             "type": "file", "size": 7}
        ).encode()
        + b"\n"
    )
    store, factory = make_store(
        tmp_path,
        [
            FakeProcess(restic_version()),
            FakeProcess(config()),
            FakeProcess(snapshot_json),
            FakeProcess(entries_json),
            FakeProcess(restore_summary()),
            FakeProcess(),
            FakeProcess(),
        ],
    )
    destination = tmp_path / "restore-stage"
    with store:
        store.initialize()
        assert store.snapshot(snapshot_id).snapshot_id == snapshot_id
        assert next(iter(store.entries(snapshot_id))).path == "workspace.txt"
        store.restore(snapshot_id, destination)
        assert store.check().read_data is False
        assert store.check(read_data=True).read_data is True

    commands = [call.args[1:] for call in factory.calls]
    assert commands[-5] == ["snapshots", "--json", snapshot_id]
    assert commands[-4] == ["ls", "--json", snapshot_id]
    assert commands[-3] == ["restore", "--json", snapshot_id, "--target", str(destination)]
    assert commands[-2] == ["check"]
    assert commands[-1] == ["check", "--read-data"]
    assert all("prune" not in command and "forget" not in command for command in commands)


@pytest.mark.parametrize("node", [
    {"name": "link", "type": "symlink", "linktarget": "file.txt"},
    {"name": "link", "type": "symlink"},
    {"name": "link", "type": "file", "linktarget": "file.txt"},
    {"name": "other", "type": "symlink", "linktarget": "file.txt"},
    {"name": "link", "type": "symlink", "linktarget": "\ud800"},
])
@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("cached_missing_target", [False, True])
def test_symlink_target_comes_from_snapshot_tree(tmp_path, node, duplicate, cached_missing_target):
    module = api()
    from josh_room.parent_inventory import read_inventory, write_inventory

    snapshot_id, tree_id = "1" * 64, "2" * 64
    snapshot = json.dumps([{"id": snapshot_id, "tree": tree_id,
                            "paths": ["/synthetic/room"], "time": "2026-10-02T00:00:00Z"}]).encode()
    listing = b"\n".join(json.dumps(event).encode() for event in [
        {"struct_type": "snapshot", "message_type": "snapshot", "id": snapshot_id,
         "tree": tree_id, "paths": ["/synthetic/room"]},
        {"struct_type": "node", "message_type": "node", "path": "/link", "type": "symlink"},
    ]) + b"\n"
    store, factory = make_store(tmp_path, [FakeProcess(restic_version()), FakeProcess(config()),
                                         FakeProcess(snapshot), FakeProcess(listing),
                                         FakeProcess(json.dumps({"nodes": [node] * (2 if duplicate else 1)}).encode())])
    with store:
        store.initialize()
        if cached_missing_target:
            write_inventory(store._cache_dir, store._repository, "a" * 64, snapshot_id, tree_id,
                            [module.SnapshotEntry("link", "symlink", None, None, None)])
        if not duplicate and node == {"name": "link", "type": "symlink", "linktarget": "file.txt"}:
            rows = list(store.entries(snapshot_id, expected_tree_id=tree_id))
            assert rows == [module.SnapshotEntry("link", "symlink", None, None, "file.txt")]
            assert read_inventory(store._cache_dir, store._repository, "a" * 64, snapshot_id, tree_id) == rows
        else:
            with pytest.raises(module.ResticStoreError) as caught:
                list(store.entries(snapshot_id, expected_tree_id=tree_id))
            assert caught.value.code == module.ResticStoreErrorCode.INVALID_OUTPUT
    assert factory.calls[-1].args[1:] == ["cat", "blob", tree_id]


def test_authenticated_parent_inventory_hit_skips_snapshot_and_ls_subprocesses(tmp_path):
    module = api()
    from josh_room.parent_inventory import write_inventory

    snapshot_id, tree_id = "1" * 64, "2" * 64
    rows = [module.SnapshotEntry("file.txt", "file", 7, 0o600, None)]
    store, factory = initialized_store(tmp_path, [])
    write_inventory(store._cache_dir, store._repository, "a" * 64, snapshot_id, tree_id, rows)
    with store:
        before = len(factory.calls)
        assert list(store.entries(snapshot_id, expected_tree_id=tree_id)) == rows
        assert len(factory.calls) == before


def test_fresh_entries_preserve_restic_stat_metadata_on_inventory_cache_hit(tmp_path):
    module = api()
    from josh_room.parent_inventory import write_inventory

    snapshot_id, tree_id = "1" * 64, "2" * 64
    paths = ["/synthetic/room"]
    snapshot = {"id": snapshot_id, "tree": tree_id, "paths": paths, "time": "2026-10-02T00:00:00Z"}
    listing = "\n".join(map(json.dumps, [
        {**snapshot, "struct_type": "snapshot", "message_type": "snapshot"},
        {"struct_type": "node", "message_type": "node", "path": "/file.txt", "type": "file",
         "size": 7, "mode": 0o600, "inode": 12, "mtime": "1970-01-01T00:00:01.123456789Z",
         "ctime": "1970-01-01T00:00:02.987654321Z"},
    ])).encode()
    store, factory = initialized_store(tmp_path, [
        FakeProcess(json.dumps([snapshot]).encode()), FakeProcess(listing),
    ])
    write_inventory(store._cache_dir, store._repository, "a" * 64, snapshot_id, tree_id,
                    [module.SnapshotEntry("file.txt", "file", 7, 0o600, None)])
    with store:
        [cached] = store.entries(snapshot_id, expected_tree_id=tree_id)
        assert cached.inode is None
        [fresh] = store.entries(snapshot_id, expected_tree_id=tree_id, use_cached_inventory=False)
        assert (fresh.inode, fresh.mtime_ns, fresh.ctime_ns) == (12, 1_123_456_789, 2_987_654_321)
        assert factory.calls[-1].args[1:] == ["ls", "--json", snapshot_id]
        [still_cached] = store.entries(snapshot_id, expected_tree_id=tree_id)
        assert still_cached.inode is None


def test_snapshot_metadata_cache_is_cleared_at_context_boundary(tmp_path):
    snapshot_id = "1" * 64
    snapshot_json = json.dumps(
        [{"id": snapshot_id, "tree": "2" * 64, "paths": ["/synthetic/room"],
          "time": "2026-10-02T00:00:00Z"}]
    ).encode()
    store, factory = make_store(
        tmp_path,
        [
            FakeProcess(restic_version()),
            FakeProcess(config()),
            FakeProcess(snapshot_json),
            FakeProcess(restic_version()),
            FakeProcess(config()),
            FakeProcess(snapshot_json),
        ],
    )
    with store:
        store.initialize()
        store.snapshot(snapshot_id)
        store.snapshot(snapshot_id)
    with store:
        store.initialize()
        store.snapshot(snapshot_id)

    assert [call.args[1:] for call in factory.calls].count(
        ["snapshots", "--json", snapshot_id]
    ) == 2


def restic_snapshot(snapshot_id, tree_id, *, parent=None):
    return {
        "id": snapshot_id,
        "tree": tree_id,
        "parent": parent,
        "time": "2026-10-02T00:00:00Z",
        "paths": ["/synthetic/room"],
        "hostname": "synthetic-host",
        "username": "synthetic-user",
    }


def test_snapshots_inventory_is_typed_bounded_and_rejects_duplicates(tmp_path):
    module = api()
    first_id, second_id = "a" * 64, "b" * 64
    inventory = json.dumps(
        [
            restic_snapshot(first_id, "c" * 64),
            restic_snapshot(second_id, "d" * 64, parent=first_id),
        ]
    ).encode()
    store, factory = initialized_store(tmp_path, [FakeProcess(inventory)])
    with store:
        result = store.snapshots()

    assert all(isinstance(item, module.SnapshotInventoryItem) for item in result)
    assert all(not hasattr(item, "paths") for item in result)
    assert tuple(item.snapshot_id for item in result) == (first_id, second_id)
    assert result[1].parent_snapshot_id == first_id
    assert "/synthetic/room" not in repr(result)
    assert "synthetic-host" not in repr(result)
    assert "synthetic-user" not in repr(result)
    assert not hasattr(result[0], "hostname")
    assert not hasattr(result[0], "username")
    assert [call.args[1:] for call in factory.calls][-1] == ["snapshots", "--json"]

    for bad_inventory in (
        b"not-json",
        json.dumps([restic_snapshot(first_id, "c" * 64), restic_snapshot(first_id, "d" * 64)]).encode(),
        json.dumps([restic_snapshot("short-id", "c" * 64)]).encode(),
    ):
        parser = getattr(module, "parse_snapshot_inventory", None)
        assert callable(parser), "snapshot inventory parser is missing"
        with pytest.raises(module.ResticStoreError):
            parser(bad_inventory)


def test_snapshot_inventory_parser_rejects_oversized_lists():
    module = api()
    records = [restic_snapshot("a" * 64, "b" * 64), restic_snapshot("c" * 64, "d" * 64)]
    parser = getattr(module, "parse_snapshot_inventory", None)
    assert callable(parser), "snapshot inventory parser is missing"
    with pytest.raises(module.ResticStoreError):
        parser(json.dumps(records), max_snapshots=1)


@pytest.mark.parametrize("fraction", ["1/2", "2/2", "100/1000"])
def test_check_accepts_valid_positive_subset_fraction(tmp_path, fraction):
    store, factory = initialized_store(tmp_path, [FakeProcess()])
    with store:
        result = store.check(read_data_subset=fraction)

    assert result.read_data is False
    assert result.read_data_subset == fraction
    assert factory.calls[-1].args[1:] == ["check", "--read-data-subset", fraction]


@pytest.mark.parametrize("fraction", ["0/1", "1/0", "2/1", "1.5%", "latest", "1/2/3", True])
def test_check_rejects_invalid_subset_and_conflicting_full_read(tmp_path, fraction):
    module = api()
    store, _ = initialized_store(tmp_path, [])
    with store, pytest.raises(module.ResticStoreError):
        store.check(read_data_subset=fraction)
    with store, pytest.raises(module.ResticStoreError):
        store.check(read_data=True, read_data_subset="1/2")


def test_forget_requires_plan_and_confirmation_and_prune_defaults_to_dry_run(tmp_path):
    module = api()
    snapshot_id = "a" * 64
    inventory = json.dumps([restic_snapshot(snapshot_id, "b" * 64)]).encode()
    store, factory = initialized_store(
        tmp_path,
        [
            FakeProcess(inventory),  # plan inventory
            FakeProcess(),  # forget dry-run
            FakeProcess(inventory),  # current inventory revalidation
            FakeProcess(),  # confirmed forget
            FakeProcess(),  # prune dry-run
        ],
    )
    with store:
        plan = store.plan_forget([snapshot_id])
        with pytest.raises(module.ResticStoreError) as failure:
            store.forget([snapshot_id], plan=plan)
        assert failure.value.code == module.ResticStoreErrorCode.CONFIRMATION_REQUIRED
        forgotten = store.forget([snapshot_id], plan=plan, confirmed=True)
        prune = store.prune()

    commands = [call.args[1:] for call in factory.calls]
    assert commands[-4] == ["forget", "--dry-run", snapshot_id]
    assert commands[-2] == ["forget", snapshot_id]
    assert commands[-1] == ["prune", "--dry-run"]
    assert forgotten.snapshot_ids == (snapshot_id,)
    assert prune.dry_run is True
    assert not hasattr(store, "unlock")


def test_forget_rejects_unbound_ambiguous_or_stale_plan_before_mutation(tmp_path):
    module = api()
    snapshot_id = "a" * 64
    inventory = json.dumps([restic_snapshot(snapshot_id, "b" * 64)]).encode()
    store, factory = initialized_store(tmp_path, [FakeProcess(inventory), FakeProcess()])
    with store:
        with pytest.raises(module.ResticStoreError):
            store.plan_forget(["a" * 8])
        plan = store.plan_forget([snapshot_id])
        with pytest.raises(module.ResticStoreError):
            store.forget(
                [snapshot_id],
                plan=replace(plan, repository_id="c" * 64),
                confirmed=True,
            )

    assert [call.args[1:] for call in factory.calls][-1] == ["forget", "--dry-run", snapshot_id]


def test_prune_requires_explicit_confirmation_for_destructive_call(tmp_path):
    module = api()
    store, factory = initialized_store(tmp_path, [FakeProcess()])
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.prune(dry_run=False)
    assert failure.value.code == module.ResticStoreErrorCode.CONFIRMATION_REQUIRED
    assert [call.args[1:] for call in factory.calls] == [["version"], ["cat", "config"]]


def test_maintenance_lock_error_is_sanitized_and_not_retried(tmp_path):
    module = api()
    private_path = "/private/workspace/lockfile"
    store, factory = initialized_store(
        tmp_path,
        [FakeProcess(private_path.encode(), returncode=11)],
    )
    with store, pytest.raises(module.ResticStoreError) as failure:
        store.snapshots()

    assert failure.value.code == module.ResticStoreErrorCode.COMMAND_FAILED
    assert failure.value.exit_code == 11
    assert private_path not in str(failure.value)
    assert len(factory.calls) == 3  # version, config, one inventory attempt


def test_maintenance_commands_use_bound_repository_not_inherited_restic_authority(
    tmp_path, monkeypatch
):
    snapshot_id = "a" * 64
    inventory = json.dumps([restic_snapshot(snapshot_id, "b" * 64)]).encode()
    store, factory = initialized_store(
        tmp_path,
        [FakeProcess(inventory), FakeProcess()],
    )
    monkeypatch.setenv("RESTIC_REPOSITORY", "s3:https://unrelated.example/bucket/repo")
    monkeypatch.setenv("RESTIC_PASSWORD", "synthetic-unrelated-secret")
    monkeypatch.setenv("AWS_PROFILE", "synthetic-profile")

    with store:
        store.plan_forget([snapshot_id])

    inventory_call = factory.calls[-2]
    dry_run_call = factory.calls[-1]
    for call in (inventory_call, dry_run_call):
        assert call.kwargs["env"]["RESTIC_REPOSITORY"] == str(tmp_path / "repository")
        assert "RESTIC_PASSWORD" not in call.kwargs["env"]
        assert "AWS_PROFILE" not in call.kwargs["env"]
        assert "synthetic-unrelated-secret" not in " ".join(call.args)


@pytest.mark.parametrize('summary_value', [None, {}, {'data_added': True, 'data_added_packed': 3}, {'data_added': 8, 'data_added_packed': None}])
def test_persisted_snapshot_accounting_refuses_missing_or_invalid_counts(tmp_path, summary_value):
    module = api()
    record = {'tree': 'b' * 64, 'paths': ['/synthetic/room'], 'time': '2026-11-22T00:00:00Z', 'summary': summary_value}
    store, _factory = make_store(tmp_path, [FakeProcess(restic_version()), FakeProcess(config()), FakeProcess(json.dumps(record).encode())])
    with store:
        store.open_existing()
        with pytest.raises(module.ResticStoreError) as failure:
            store.snapshot_backup_summary('a' * 64)
        assert failure.value.code == module.ResticStoreErrorCode.INVALID_OUTPUT


def test_persisted_snapshot_accounting_uses_exact_nonzero_counts_and_read_only_cat(tmp_path):
    record = {'tree': 'b' * 64, 'paths': ['/synthetic/room'], 'time': '2026-11-22T00:00:00Z',
              'summary': {'data_added': 8192, 'data_added_packed': 7168}}
    store, factory = make_store(tmp_path, [FakeProcess(restic_version()), FakeProcess(config()), FakeProcess(json.dumps(record).encode())])
    with store:
        store.open_existing()
        summary_value = store.snapshot_backup_summary('a' * 64)
    assert (summary_value.data_added, summary_value.data_added_packed) == (8192, 7168)
    assert factory.calls[-1].args[-3:] == ['cat', 'snapshot', 'a' * 64]

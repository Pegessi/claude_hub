"""SQLite's durable contract, independent of individual metadata consumers."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from claude_hub.services import local_storage as storage


@pytest.mark.parametrize(
    "payload",
    [
        None,
        True,
        42,
        1.25,
        "多语言\ntext",
        [],
        [{"id": "same", "value": 1}, {"id": "same", "value": 2}, "tail"],
        {},
        {
            "plain": None,
            "list": [0, False, {"id": "a", "nested": [1, {"你好": "世界"}]}],
            "mapping": {"a": [1, 2], "b": {"value": True}},
        },
    ],
)
def test_round_trip_preserves_document_shapes(tmp_path: Path, payload: Any) -> None:
    path = tmp_path / "metadata.json"
    storage.write_document(path, payload)
    assert storage.document_exists(path)
    assert storage.read_document(path) == payload
    assert not path.exists(), "SQLite writes must not maintain a JSON mirror"


def test_legacy_import_is_once_and_delete_tombstone_cannot_revive_source(
    tmp_path: Path,
) -> None:
    path = tmp_path / "metadata.json"
    path.write_text(json.dumps({"original": [1, 2]}))
    assert storage.read_document(path) == {"original": [1, 2]}
    path.write_text(json.dumps({"stale": "external edit"}))
    assert storage.read_document(path) == {"original": [1, 2]}
    storage.delete_document(path)
    path.write_text(json.dumps({"stale": "restored backup"}))
    assert not storage.document_exists(path)
    with pytest.raises(FileNotFoundError):
        storage.read_document(path)
    storage.write_document(path, {"new": "explicit creation"})
    assert storage.read_document(path) == {"new": "explicit creation"}


def test_migration_interruption_rolls_back_and_can_retry(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "metadata.json"
    payload = {"rows": [{"id": "one", "value": "recover me"}]}
    source = json.dumps(payload)
    path.write_text(source)
    original = storage._write

    def interrupt(db, name, value):
        original(db, name, value)
        raise OSError("interrupted before import commit")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_write", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            storage.read_document(path)
    assert not storage.has_stored_document(path)
    with storage.connection(path) as db:
        assert db.execute("SELECT count(*) FROM document_rows").fetchone()[0] == 0
    assert path.read_text() == source
    assert storage.read_document(path) == payload


def test_failed_write_does_not_publish_partial_rows(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "metadata.json"
    previous = {"rows": [{"id": "first", "value": 1}]}
    storage.write_document(path, previous)
    original = storage._write

    def interrupt(db, name, value):
        original(db, name, value)
        raise OSError("interrupted write")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_write", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            storage.write_document(path, {"rows": [{"id": "second", "value": 2}]})
    assert storage.read_document(path) == previous


def test_identical_write_adds_no_wal_frames(tmp_path: Path) -> None:
    path = tmp_path / "metadata.json"
    payload = {"rows": [{"id": str(index), "body": "unchanged" * 100} for index in range(100)]}
    storage.write_document(path, payload)
    # Keep a connection alive so closing each writer cannot erase the WAL.
    with storage.connection(path) as observer:
        before_version = observer.execute("PRAGMA data_version").fetchone()[0]
        database, _ = storage.storage_location(path)
        wal = Path(str(database) + "-wal")
        before_size = wal.stat().st_size if wal.exists() else 0
        for _ in range(3):
            storage.write_document(path, payload)
        assert observer.execute("PRAGMA data_version").fetchone()[0] == before_version
        assert (wal.stat().st_size if wal.exists() else 0) == before_size


def test_concurrent_readers_never_observe_torn_document(tmp_path: Path) -> None:
    path = tmp_path / "metadata.json"
    storage.write_document(path, {"generation": 0, "rows": [{"generation": 0}] * 8})

    def writer(identity: int) -> None:
        for generation in range(1, 15):
            stamp = identity * 100 + generation
            storage.write_document(path, {"generation": stamp, "rows": [{"generation": stamp}] * 8})

    def reader() -> None:
        for _ in range(30):
            payload = storage.read_document(path)
            assert all(row["generation"] == payload["generation"] for row in payload["rows"])

    with ThreadPoolExecutor(max_workers=4) as workers:
        futures = [workers.submit(writer, identity) for identity in (1, 2)]
        futures.extend(workers.submit(reader) for _ in range(2))
        for future in futures:
            future.result(timeout=30)


def test_corrupt_database_fails_closed_instead_of_reimporting_legacy(
    tmp_path: Path,
) -> None:
    path = tmp_path / "metadata.json"
    path.write_text('{"stale": "must not revive"}')
    database, _ = storage.storage_location(path)
    database.write_bytes(b"not a SQLite database")
    with pytest.raises(OSError):
        storage.read_document(path)
    assert database.read_bytes() == b"not a SQLite database"
    assert path.read_text() == '{"stale": "must not revive"}'


def test_custom_state_root_uses_runtime_database(tmp_path, monkeypatch):
    home = tmp_path / "runtime"
    state = tmp_path / "custom-state"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state))
    expected = home / "storage.sqlite3"
    for path in (
        home / "tabs.json",
        state / "index.json",
        state / "ws" / "state.json",
        state / "ws" / "agent_streams" / "session.jsonl",
    ):
        assert storage.storage_location(path)[0] == expected


def test_stream_wal_reader_does_not_reserve_writer(tmp_path, monkeypatch):
    import importlib

    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    from claude_hub.services.agent_stream.store import AgentStreamStore

    root = tmp_path / "workspaces"
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", root)
    store = AgentStreamStore("ws", "session")
    # First read imports only once; subsequent snapshots must coexist with writes.
    store._read_rows(limit=0)
    document = tmp_path / "tabs.json"
    with store._read_database():
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(storage.write_document, document, {"value": 1}).result(timeout=2)
    assert storage.read_document(document) == {"value": 1}


def test_verified_archive_preserves_legacy_and_reopens_sqlite(tmp_path):
    import gzip

    from claude_hub.services.storage_maintenance import archive_sources

    path = tmp_path / "sessions.json"
    raw = b'{"session":{"value":"original"}}'
    path.write_bytes(raw)
    assert storage.read_document(path) == json.loads(raw)
    archive_sources([path])
    assert not path.exists()
    assert gzip.decompress(path.with_name(path.name + ".gz").read_bytes()) == raw
    assert storage.read_document(path) == json.loads(raw)
    assert archive_sources([]) == 0


def test_archive_refuses_conflicting_backup_without_deleting_source(tmp_path):
    import gzip

    from claude_hub.services.storage_maintenance import archive_sources

    path = tmp_path / "sessions.json"
    path.write_text('{"value":1}')
    storage.read_document(path)
    path.with_name(path.name + ".gz").write_bytes(gzip.compress(b'{"value":2}'))
    with pytest.raises(ValueError, match="archive does not match"):
        archive_sources([path])
    assert path.read_text() == '{"value":1}'


def test_external_workspace_roots_and_aliases_keep_independent_namespaces(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from claude_hub.models import AgentStreamEvent
    from claude_hub.services.agent_stream.store import AgentStreamStore

    home = tmp_path / "runtime"
    root_a = tmp_path / "state-a"
    root_b = tmp_path / "state-b"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    stores = {}
    keys = {}
    for label, root in (("A", root_a), ("B", root_b)):
        root.mkdir()
        monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(root))
        (root / "index.json").write_text(json.dumps({"label": label}))
        assert storage.read_document(root / "index.json") == {"label": label}
        storage.write_document(root / "ws" / "state.json", {"label": label})
        store = AgentStreamStore("ws", "same-session")
        store._path = root / "ws" / "agent_streams" / "same-session.jsonl"
        store._dir = store._path.parent
        store._replace_rows(
            [
                AgentStreamEvent(
                    stream_sequence=0,
                    session_id="same-session",
                    tab_id="tab",
                    agent_type="codex",
                    type="text_delta",
                    payload={"text": label},
                    created_at=datetime.now(timezone.utc),
                )
            ]
        )
        stores[label] = store
        database, keys[label] = storage.storage_location(root / "index.json")
        assert database == home / "storage.sqlite3"
    assert keys["A"] != keys["B"]
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(root_a))
    assert storage.read_document(root_a / "index.json") == {"label": "A"}
    assert stores["A"]._read_rows()[0].payload["text"] == "A"
    alias = tmp_path / "state-alias"
    alias.symlink_to(root_a, target_is_directory=True)
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(alias))
    assert storage.storage_location(alias / "index.json")[1] == keys["A"]
    assert storage.storage_location(root_a / "index.json")[1] == keys["A"]
    assert storage.read_document(alias / "index.json") == {"label": "A"}
    storage.retire_namespace(alias / "ws")
    assert stores["A"]._read_rows() == []
    assert not storage.document_exists(alias / "ws" / "state.json")
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(root_b))
    assert storage.read_document(root_b / "index.json") == {"label": "B"}
    assert storage.read_document(root_b / "ws" / "state.json") == {"label": "B"}
    assert stores["B"]._read_rows()[0].payload["text"] == "B"


def test_offline_archive_honors_external_workspace_root(tmp_path, monkeypatch):
    from claude_hub.services import storage_maintenance

    home = tmp_path / "runtime"
    selected = tmp_path / "selected-state"
    other = tmp_path / "other-state"
    selected.mkdir()
    other.mkdir()
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(selected))
    for path in (selected / "index.json", other / "index.json"):
        path.write_text('{"workspaces":[]}')
    storage.read_document(selected / "index.json")
    monkeypatch.setattr("sys.argv", ["storage_maintenance", "--root", str(home)])
    storage_maintenance.main()
    assert not (selected / "index.json").exists()
    assert (selected / "index.json.gz").is_file()
    assert (other / "index.json").read_text() == '{"workspaces":[]}'


def test_storage_maintenance_cli_does_not_eagerly_initialize_default_runtime(tmp_path):
    import os
    import subprocess
    import sys

    fake_home = tmp_path / "fake-home"
    default_runtime = fake_home / ".claude_hub"
    default_runtime.mkdir(parents=True)
    (default_runtime / "tabs.json").write_text(
        '{"version":2,"tabs":[],"pending_stream_cleanup":[]}'
    )
    repo_slug = Path(__file__).resolve().parents[2].name
    worktree_runtime = default_runtime / "worktrees" / repo_slug
    worktree_runtime.mkdir(parents=True, exist_ok=True)
    (worktree_runtime / "tabs.json").write_text(
        '{"version":2,"tabs":[],"pending_stream_cleanup":[]}'
    )
    target_copy = tmp_path / "copy-runtime"
    (target_copy / "workspaces").mkdir(parents=True)
    (target_copy / "sessions.json").write_text('{"s1":{"value":1}}')
    env = dict(os.environ, HOME=str(fake_home))
    env.pop("CLAUDE_HUB_HOME", None)
    env.pop("CLAUDE_HUB_STATE_ROOT", None)
    # Importing storage_maintenance must not import heavy runtime managers or agent_stream.
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, claude_hub.services.storage_maintenance; "
                "assert 'claude_hub.services.ttyd_manager' not in sys.modules; "
                "assert 'claude_hub.services.workspace_manager' not in sys.modules; "
                "assert 'claude_hub.services.agent_stream' not in sys.modules"
            ),
        ],
        env=env,
        cwd=Path(__file__).parents[1],
        check=True,
        timeout=30,
    )
    assert list(fake_home.rglob("storage.sqlite3")) == []
    # Import sessions.json in target_copy first in an isolated subprocess
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; from pathlib import Path; from claude_hub.services.local_storage import read_document; read_document(Path(os.environ['CLAUDE_HUB_HOME'])/'sessions.json')",
        ],
        env={
            **env,
            "CLAUDE_HUB_HOME": str(target_copy),
            "CLAUDE_HUB_STATE_ROOT": str(target_copy / "workspaces"),
        },
        cwd=Path(__file__).parents[1],
        check=True,
        timeout=30,
    )
    assert not (default_runtime / "storage.sqlite3").exists()
    assert list(fake_home.rglob("storage.sqlite3")) == []
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "claude_hub.services.storage_maintenance",
            "--root",
            str(target_copy),
        ],
        env=env,
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert not (default_runtime / "storage.sqlite3").exists()
    assert list(fake_home.rglob("storage.sqlite3")) == []
    assert (default_runtime / "tabs.json").exists()
    assert (worktree_runtime / "tabs.json").exists()
    assert not (target_copy / "sessions.json").exists()
    assert (target_copy / "sessions.json.gz").is_file()


def test_legacy_sources_includes_orphan_workspace_and_cursor_backups(tmp_path, monkeypatch):
    from claude_hub.services.storage_maintenance import archive_sources, legacy_sources

    home = tmp_path / "runtime"
    ws_dir = home / "workspaces" / "ws-1"
    stream_dir = ws_dir / "agent_streams"
    stream_dir.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(home / "workspaces"))
    # Simulate missing primary recovered from .bak into SQLite (primary absent on disk, .bak present)
    state_primary = ws_dir / "state.json"
    state_bak = ws_dir / "state.json.bak"
    state_bak.write_text('{"tasks":[]}')
    storage.write_document(state_primary, {"tasks": []})
    cursor_primary = stream_dir / "s1.cursor.json"
    cursor_bak = stream_dir / "s1.cursor.json.bak"
    cursor_bak.write_text('{"offset":10}')
    storage.write_document(cursor_primary, {"offset": 10})

    found = legacy_sources(home)
    assert state_bak in found
    assert cursor_bak in found
    archive_sources(found)
    assert not state_bak.exists() and (ws_dir / "state.json.bak.gz").is_file()
    assert not cursor_bak.exists() and (stream_dir / "s1.cursor.json.bak.gz").is_file()


def test_corrupt_compressed_blob_raises_oserror(tmp_path: Path) -> None:
    path = tmp_path / "metadata.json"
    storage.write_document(path, {"rows": [{"id": "1", "value": "ok"}]})
    _, name = storage.storage_location(path)
    with storage._CACHE_LOCK:
        storage._DOC_JSON_CACHE.clear()
        storage._RAW_BY_DIGEST.clear()
    with storage.connection(path) as db, db:
        db.execute("UPDATE document_rows SET body=? WHERE name=?", (b"not-zlib", name))
    with pytest.raises(OSError, match="Corrupt SQLite row"):
        storage.read_document(path)
    with storage.connection(path) as db, db:
        db.execute("UPDATE documents SET layout=? WHERE name=?", (b"not-zlib", name))
    with pytest.raises(OSError, match="Corrupt compressed SQLite payload"):
        storage.document_exists(path)


def test_read_document_tolerates_concurrent_raw_cache_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "metadata.json"
    payload = {"rows": [{"id": str(i), "value": f"item-{i}"} for i in range(6)]}
    storage.write_document(path, payload)
    with storage._CACHE_LOCK:
        storage._DOC_JSON_CACHE.clear()
    calls = 0
    original_get = storage._get_cached_raw

    def evicting_get(digest: bytes) -> str | None:
        nonlocal calls
        calls += 1
        result = original_get(digest)
        if calls == 3:
            with storage._CACHE_LOCK:
                storage._RAW_BY_DIGEST.clear()
        return result

    monkeypatch.setattr(storage, "_get_cached_raw", evicting_get)
    assert storage.read_document(path) == payload


def test_load_durable_json_treats_tombstoned_document_as_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.workspace_manager import WorkspaceManager

    home = tmp_path / "runtime"
    state = home / "workspaces"
    state.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state))
    ws_state = state / "ws-retired" / "state.json"
    ws_state.parent.mkdir(parents=True)
    storage.write_document(ws_state, {"id": "ws-retired", "tasks": []})
    storage.delete_document(ws_state)
    # Even if a stale JSON or backup reappears on disk, tombstoned SQLite state returns empty.
    ws_state.write_text('{"id":"ws-retired","tasks":[{"id":"stale"}]}')
    ws_state.with_name("state.json.bak").write_text('{"id":"ws-retired","tasks":[{"id":"stale"}]}')
    manager = WorkspaceManager()
    loaded = manager._load_durable_json(ws_state, label="workspace ws-retired")
    assert loaded.data is None
    assert loaded.source == "empty"


def test_services_lazy_exports_preserve_singleton_attributes_after_submodule_import(
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import sys

    env = dict(
        os.environ,
        CLAUDE_HUB_HOME=str(tmp_path / "home"),
        CLAUDE_HUB_STATE_ROOT=str(tmp_path / "home" / "workspaces"),
    )
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import importlib, sys; "
                "import claude_hub.services as services; "
                "assert 'claude_hub.services.ttyd_manager' not in sys.modules; "
                "assert 'claude_hub.services.workspace_manager' not in sys.modules; "
                "importlib.import_module('claude_hub.services.ttyd_manager'); "
                "importlib.import_module('claude_hub.services.workspace_manager'); "
                "from claude_hub.services import TTYDManager, WorkspaceManager, ttyd_manager, workspace_manager; "
                "assert isinstance(ttyd_manager, TTYDManager), type(ttyd_manager); "
                "assert isinstance(workspace_manager, WorkspaceManager), type(workspace_manager); "
                "assert services.ttyd_manager is ttyd_manager; "
                "assert services.workspace_manager is workspace_manager"
            ),
        ],
        env=env,
        cwd=Path(__file__).parents[1],
        check=True,
        timeout=30,
    )


def test_pre_import_and_delta_sync_legacy_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
    from claude_hub.services import storage_maintenance
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.backend_instance_lock import BackendInstanceLock

    home = tmp_path / "runtime"
    ws1_dir = home / "workspaces" / "ws-1"
    stream_dir = ws1_dir / "agent_streams"
    stream_dir.mkdir(parents=True)
    import importlib

    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    ws2_dir = home / "workspaces" / "ws-2"
    ws2_dir.mkdir(parents=True)

    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(home / "workspaces"))
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", home / "workspaces")

    tabs_file = home / "tabs.json"
    tabs_file.write_text('{"version":2,"tabs":[{"id":"t1"}],"pending_stream_cleanup":[]}')
    state_file = ws1_dir / "state.json"
    state_file.write_text('{"id":"ws-1","tasks":[{"id":"task-1","title":"initial"}]}')
    orphan_bak = ws2_dir / "state.json.bak"
    orphan_bak.write_text('{"id":"ws-2","tasks":[{"id":"task-2","title":"from-bak"}]}')

    ev0 = AgentStreamEvent(
        stream_sequence=0,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TURN_STARTED,
        turn_id="turn-1",
        payload={"summary": "hello"},
        created_at=datetime.now(timezone.utc),
    )
    ev1 = AgentStreamEvent(
        stream_sequence=1,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TURN_COMPLETED,
        turn_id="turn-1",
        payload={"final_text": "world"},
        created_at=datetime.now(timezone.utc),
    )
    stream_file = stream_dir / "s1.jsonl"
    ev1_bytes = ev1.model_dump_json().encode("utf-8")
    # Write ev0 complete + ev1 half-written (no trailing newline)
    stream_file.write_bytes(ev0.model_dump_json().encode("utf-8") + b"\n" + ev1_bytes[:30])

    # Hold BackendInstanceLock to prove --pre-import coexists with a running legacy backend.
    with BackendInstanceLock(home / "backend.lock"):
        monkeypatch.setattr(
            "sys.argv", ["storage_maintenance", "--root", str(home), "--pre-import"]
        )
        storage_maintenance.main()

        # Legacy files remain intact on disk.
        assert tabs_file.exists()
        assert state_file.exists()
        assert orphan_bak.exists()
        assert stream_file.exists()

        # SQLite has imported tabs, ws-1 state, orphan ws-2 state.json.bak, and only complete ev0.
        assert storage.read_document(tabs_file)["tabs"] == [{"id": "t1"}]
        assert storage.read_document(state_file)["tasks"][0]["title"] == "initial"
        assert storage.read_document(ws2_dir / "state.json")["tasks"][0]["title"] == "from-bak"
        store = AgentStreamStore("ws-1", "s1")
        assert [e.stream_sequence for e in store._read_rows()] == [0]

        # Complete ev1, append ev2, and update ws-1 state.json on disk.
        ev2 = ev1.model_copy(
            update={"stream_sequence": 2, "payload": {"final_text": "delta-appended"}}
        )
        stream_file.write_bytes(
            ev0.model_dump_json().encode("utf-8")
            + b"\n"
            + ev1_bytes
            + b"\n"
            + ev2.model_dump_json().encode("utf-8")
            + b"\n"
        )
        state_file.write_text('{"id":"ws-1","tasks":[{"id":"task-1","title":"updated"}]}')

        sources = storage_maintenance.legacy_sources(home, workspace_root=home / "workspaces")
        delta_summary = storage_maintenance.sync_legacy_sources(sources)
        assert delta_summary["stream_rows_written"] == 2
        assert storage.read_document(state_file)["tasks"][0]["title"] == "updated"
        assert [e.stream_sequence for e in store._read_rows()] == [0, 1, 2]

        # Re-running sync when nothing changed writes 0 stream rows.
        noop_summary = storage_maintenance.sync_legacy_sources(sources)
        assert noop_summary["stream_rows_written"] == 0


def _row_digests(path: Path) -> dict[str, bytes]:
    database, name = storage.storage_location(path)
    import sqlite3

    with sqlite3.connect(database) as db:
        return dict(db.execute("SELECT key,digest FROM document_rows WHERE name=?", (name,)))


def test_slice_updates_one_row_and_leaves_the_rest_untouched(tmp_path: Path) -> None:
    path = tmp_path / "inbox.json"
    payload: dict[str, Any] = {
        "version": 2,
        "messages": [{"id": f"m{index}", "body": "x" * 50} for index in range(50)],
        "conversations": {"tab": "conversation"},
        "epochs": {"tab": 1},
    }
    storage.write_document(path, payload)
    before = _row_digests(path)

    storage.write_document_slice(
        path,
        items={"messages": {"m7": {"id": "m7", "body": "changed"}}},
    )

    updated: dict[str, Any] = storage.read_document(path)
    messages: list[Any] = updated["messages"]
    assert messages[7] == {"id": "m7", "body": "changed"}
    assert messages[:7] == payload["messages"][:7]
    assert messages[8:] == payload["messages"][8:]
    after = _row_digests(path)
    changed = {key for key in before if before[key] != after[key]}
    assert len(changed) == 1, changed
    assert json.loads(next(iter(changed))) == ["messages", "m7"]


def test_slice_replaces_fields_removes_stale_rows_and_appends(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    storage.write_document(
        path,
        {
            "version": 1,
            "messages": [{"id": "a"}],
            "questions": [{"ref": "q1"}, {"ref": "q2"}],
            "epochs": {"tab": 1},
        },
    )

    storage.write_document_slice(
        path,
        replace={"version": 2, "questions": [{"ref": "q2"}], "epochs": {"tab": 2}},
        append={"messages": [{"id": "b"}, {"id": "c"}]},
    )

    assert storage.read_document(path) == {
        "version": 2,
        "messages": [{"id": "a"}, {"id": "b"}, {"id": "c"}],
        "questions": [{"ref": "q2"}],
        "epochs": {"tab": 2},
    }
    assert storage.document_collection_size(path, "messages") == 3
    assert storage.document_collection_size(path, "questions") == 1
    assert storage.document_collection_size(path, "missing") is None


def test_slice_rejects_unknown_shapes_without_touching_the_document(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    storage.write_document(path, {"messages": [{"id": "a"}]})
    with pytest.raises(storage.DocumentNotSliceable):
        storage.write_document_slice(path, items={"messages": {"missing": {"id": "missing"}}})
    with pytest.raises(storage.DocumentNotSliceable):
        storage.write_document_slice(path, append={"missing": [{"id": "b"}]})
    assert storage.read_document(path) == {"messages": [{"id": "a"}]}


def test_slice_requires_an_existing_object_document(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    with pytest.raises(storage.DocumentNotSliceable):
        storage.write_document_slice(path, items={"messages": {"a": {"id": "a"}}})
    storage.write_document(path, ["root", "list"])
    with pytest.raises(storage.DocumentNotSliceable):
        storage.write_document_slice(path, items={"messages": {"a": {"id": "a"}}})


def test_slice_addresses_a_repeated_identity_through_its_first_occurrence(
    tmp_path: Path,
) -> None:
    path = tmp_path / "doc.json"
    storage.write_document(path, {"items": [{"id": "same", "v": 1}, {"id": "same", "v": 2}]})
    # A full write keys the first occurrence by identity and later ones by
    # position, so a slice resolves the identity the same way.
    storage.write_document_slice(path, items={"items": {"same": {"id": "same", "v": 3}}})
    assert storage.read_document(path)["items"] == [{"id": "same", "v": 3}, {"id": "same", "v": 2}]


def test_slice_rolls_back_when_the_payload_cannot_serialize(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    storage.write_document(path, {"messages": [{"id": "a"}]})
    with pytest.raises(TypeError):
        storage.write_document_slice(path, items={"messages": {"a": object()}})
    assert storage.read_document(path) == {"messages": [{"id": "a"}]}


def test_slice_serializes_only_the_records_it_touches(tmp_path: Path) -> None:
    """The cost of one row update must not follow the document size."""
    path = tmp_path / "doc.json"
    storage.write_document(
        path, {"messages": [{"id": f"m{index}", "body": "x" * 200} for index in range(400)]}
    )
    calls = 0
    original = storage._json_bytes

    def counting(value: Any) -> bytes:
        nonlocal calls
        calls += 1
        return original(value)

    storage._json_bytes = counting  # type: ignore[assignment]
    try:
        storage.write_document_slice(path, items={"messages": {"m3": {"id": "m3", "body": "new"}}})
        incremental = calls
        calls = 0
        storage.write_document(path, storage.read_document(path))
        full = calls
    finally:
        storage._json_bytes = original  # type: ignore[assignment]
    assert incremental < 10, incremental
    assert full > 400, full


def test_slice_rejects_a_replaced_field_that_is_also_merged(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    storage.write_document(path, {"messages": [{"id": "a"}]})
    with pytest.raises(storage.DocumentNotSliceable):
        storage.write_document_slice(
            path,
            replace={"messages": []},
            append={"messages": [{"id": "b"}]},
        )
    assert storage.read_document(path) == {"messages": [{"id": "a"}]}


def test_slice_updates_and_appends_the_same_field_together(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    storage.write_document(path, {"messages": [{"id": "a"}, {"id": "b"}]})
    storage.write_document_slice(
        path,
        items={"messages": {"a": {"id": "a", "state": "waiting"}}},
        append={"messages": [{"id": "c"}]},
        expected_lengths={"messages": 2},
    )
    assert storage.read_document(path) == {
        "messages": [{"id": "a", "state": "waiting"}, {"id": "b"}, {"id": "c"}]
    }
    assert storage.document_collection_size(path, "messages") == 3


def test_slice_rejects_an_append_onto_a_moved_tail(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    storage.write_document(path, {"items": [{"id": "a"}]})
    with pytest.raises(storage.DocumentNotSliceable):
        storage.write_document_slice(
            path,
            append={"items": [{"id": "b"}]},
            expected_lengths={"items": 0},
        )
    assert storage.read_document(path) == {"items": [{"id": "a"}]}

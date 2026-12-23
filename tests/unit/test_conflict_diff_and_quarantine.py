"""Unit tests for SQLite v1->v2 migration, quarantine, diff, resolve and delete CLI."""

import io
import json
import sqlite3
import uuid
from pathlib import Path

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as mem_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import (
    DATA_DIR_ENV,
    SCHEMA_VERSION,
    BindingMode,
    LocalMemoryStore,
    OutboxState,
    SharedEventRecord,
)
from mcpmemory.client.sync_service import (
    compute_draft_diff,
    compute_version_diff,
    prepare_share,
    publish_approved_share,
    resolve_conflict_draft,
)
from mcpmemory.domain.errors import ConflictError
from mcpmemory.domain.operations import MemoryPayload, MemoryType


def _setup_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    work_dir = tmp_path / "ws"
    work_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    save_credentials(
        StoredCredentials(
            server_url="https://memoria.local",
            token="mem_pat_dummy_unit_token_1234567890",
            username="partner",
        ),
        config_dir=cfg_dir,
    )
    return data_dir, work_dir


def test_sqlite_schema_migrates_cleanly_from_v1_to_v2(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_v1.sqlite3"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE directory_bindings (
                workspace_root TEXT PRIMARY KEY,
                mode TEXT NOT NULL CHECK (mode IN ('local', 'remote')),
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                project_slug TEXT NOT NULL,
                project_name TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE private_notes (
                note_id TEXT PRIMARY KEY,
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
                memory_type TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                components_json TEXT NOT NULL,
                task TEXT,
                branch TEXT,
                commit_sha TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE outbox_operations (
                operation_id TEXT PRIMARY KEY,
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
                kind TEXT NOT NULL,
                memory_id TEXT NOT NULL,
                source_note_id TEXT,
                payload_json TEXT NOT NULL,
                approval_digest TEXT NOT NULL,
                state TEXT NOT NULL CHECK (
                    state IN ('approved', 'published_pending_sync', 'synced')
                ),
                event_rev INTEGER,
                receipt_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE shared_events (
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                rev INTEGER NOT NULL CHECK (rev >= 1),
                operation_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                actor_username TEXT NOT NULL,
                memory_id TEXT NOT NULL,
                item_version INTEGER NOT NULL CHECK (item_version >= 1),
                base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
                memory_type TEXT NOT NULL,
                title TEXT,
                body TEXT,
                components_json TEXT NOT NULL,
                task TEXT,
                branch TEXT,
                commit_sha TEXT,
                purged_at TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (server_key, account_username, project_id, generation, rev)
            );
            CREATE TABLE shared_memories (
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                memory_id TEXT NOT NULL,
                current_version INTEGER NOT NULL CHECK (current_version >= 1),
                event_rev INTEGER NOT NULL CHECK (event_rev >= 1),
                author_id TEXT NOT NULL,
                author_username TEXT NOT NULL,
                memory_type TEXT NOT NULL,
                title TEXT,
                body TEXT,
                components_json TEXT NOT NULL,
                task TEXT,
                branch TEXT,
                commit_sha TEXT,
                state TEXT NOT NULL CHECK (state IN ('active', 'deleted')),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (server_key, account_username, project_id, generation, memory_id)
            );
            CREATE TABLE sync_cursors (
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                applied_rev INTEGER NOT NULL DEFAULT 0 CHECK (applied_rev >= 0),
                last_known_head INTEGER NOT NULL DEFAULT 0 CHECK (last_known_head >= 0),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (server_key, account_username, project_id)
            );
            CREATE TABLE session_reviews (
                session_id TEXT NOT NULL,
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                reviewed_rev INTEGER NOT NULL CHECK (reviewed_rev >= 0),
                confirmed_at TEXT NOT NULL,
                PRIMARY KEY (session_id, server_key, account_username, project_id, generation)
            );
            PRAGMA user_version = 1;
            """
        )
        pid = str(uuid.uuid4())
        nid = str(uuid.uuid4())
        op_id = str(uuid.uuid4())
        mem_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO private_notes VALUES ("
            "?, ?, ?, ?, 1, 0, 'note', 'Old', 'Body', '[]', NULL, NULL, NULL, "
            "'2026-01-01', '2026-01-01')",
            (nid, "local://", "local", pid),
        )
        conn.execute(
            "INSERT INTO outbox_operations VALUES ("
            "?, ?, ?, ?, 1, 0, 'create', ?, ?, '{}', 'abc', 'synced', 1, '{}', "
            "'2026-01-01', '2026-01-01')",
            (op_id, "local://", "local", pid, mem_id, nid),
        )
        conn.commit()
    finally:
        conn.close()

    with LocalMemoryStore(db_file) as store:
        ver = store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert int(ver) == SCHEMA_VERSION
        cols = {
            row["name"]
            for row in store._conn.execute("PRAGMA table_info(outbox_operations)").fetchall()
        }
        assert {"expected_version", "conflict_code", "conflict_message"} <= cols
        preserved = store._conn.execute("SELECT title FROM private_notes").fetchone()
        assert preserved["title"] == "Old"


def test_quarantine_diff_resolve_detach_and_delete_cli_guards(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir, work_dir = _setup_env(monkeypatch, tmp_path)
    project_id = uuid.uuid4()
    mem_id = uuid.uuid4()
    actor_id = uuid.uuid4()

    with LocalMemoryStore(data_dir / "memory.sqlite3") as store:
        binding = store.save_binding(
            workspace_root=work_dir,
            mode=BindingMode.REMOTE,
            server_key="https://memoria.local",
            account_username="partner",
            project_id=project_id,
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        store.apply_event_page(
            binding,
            [
                SharedEventRecord(
                    rev=1,
                    generation=1,
                    operation_id=uuid.uuid4(),
                    kind="create",
                    actor_id=actor_id,
                    actor_username="gabriel",
                    memory_id=mem_id,
                    item_version=1,
                    base_rev=0,
                    memory_type="decision",
                    title="Contrato arestas",
                    body="Versão 1 do contrato.",
                    components=("arestas",),
                    task="LEDS-17",
                    branch=None,
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-23T12:00:00+00:00",
                    exclusive_key="decision:arestas",
                )
            ],
        )

        # Save draft targeting v1
        draft = store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.DECISION,
                title="Contrato arestas",
                body="Minha revisão baseada na v1.",
                components=("arestas",),
                exclusive_key="decision:arestas",
            ),
            target_memory_id=mem_id,
            expected_version=1,
        )
        preview = prepare_share(store, note_id=draft.note_id, directory=work_dir)

        def conflict_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                409,
                json={
                    "error": {
                        "code": "version_conflict",
                        "message": "Expected version 1 does not match current version 2.",
                    }
                },
            )

        with (
            MemoryApiClient(
                "https://memoria.local",
                "tok",
                transport=httpx.MockTransport(conflict_handler),
            ) as api,
            pytest.raises(ConflictError) as exc,
        ):
            publish_approved_share(
                store,
                api,
                note_id=draft.note_id,
                confirmed_digest=preview.approval_digest,
                directory=work_dir,
            )
        assert exc.value.code == "version_conflict"
        # Outbox quarantined, local draft preserved intact
        quarantined = store.list_outbox(binding, states=[OutboxState.QUARANTINED])
        assert len(quarantined) == 1
        assert quarantined[0].conflict_code == "version_conflict"
        assert store.get_private_note(binding, draft.note_id).payload.body == (
            "Minha revisão baseada na v1."
        )

        # Re-submitting exact same quarantined digest is blocked until resolved
        with (
            MemoryApiClient(
                "https://memoria.local",
                "tok",
                transport=httpx.MockTransport(conflict_handler),
            ) as api,
            pytest.raises(ConflictError) as q_exc,
        ):
            publish_approved_share(
                store,
                api,
                note_id=draft.note_id,
                confirmed_digest=preview.approval_digest,
                directory=work_dir,
            )
        assert q_exc.value.code == "operation_quarantined"

        # Apply remote v2 and inspect diff
        store.apply_event_page(
            binding,
            [
                SharedEventRecord(
                    rev=2,
                    generation=1,
                    operation_id=uuid.uuid4(),
                    kind="update",
                    actor_id=actor_id,
                    actor_username="gabriel",
                    memory_id=mem_id,
                    item_version=2,
                    base_rev=1,
                    memory_type="decision",
                    title="Contrato arestas",
                    body="Versão 2 publicada por Gabriel.",
                    components=("arestas",),
                    task="LEDS-17",
                    branch=None,
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-23T12:05:00+00:00",
                    exclusive_key="decision:arestas",
                )
            ],
        )

        draft_diff = compute_draft_diff(store, note_id=draft.note_id, directory=work_dir)
        assert draft_diff.conflict_status == "version_conflict"
        assert "Versão 2 publicada por Gabriel." in draft_diff.unified_diff
        assert "Minha revisão baseada na v1." in draft_diff.unified_diff

        ver_diff = compute_version_diff(store, memory_id=mem_id, directory=work_dir)
        assert ver_diff.mode == "version"
        assert "Versão 1 do contrato." in ver_diff.unified_diff
        assert "Versão 2 publicada por Gabriel." in ver_diff.unified_diff

        # Resolve rebasing onto v2 with provenance ref
        resolved = resolve_conflict_draft(
            store,
            note_id=draft.note_id,
            directory=work_dir,
            body="Proposta consolidada sobre v2.",
        )
        assert resolved.base_rev == 2
        assert resolved.expected_version == 2
        assert f"memory:{mem_id}@v2" in resolved.payload.source_refs

        # Resolve with detach_as_new clears target & exclusive_key
        detached = resolve_conflict_draft(
            store,
            note_id=draft.note_id,
            directory=work_dir,
            detach_as_new=True,
        )
        assert detached.target_memory_id is None
        assert detached.expected_version is None
        assert detached.payload.exclusive_key is None

    # CLI diff, resolve, private delete and delete preview/confirmation guard
    assert mem_main(["diff", str(mem_id), "--dir", str(work_dir)]) == 0
    assert "Comparando v1 -> v2" in capsys.readouterr().out
    assert mem_main(["diff", "--note", str(draft.note_id), "--dir", str(work_dir), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "draft"

    assert mem_main(["delete", str(mem_id), "--preview", "--dir", str(work_dir)]) == 0
    assert "Prévia de remoção" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert mem_main(["delete", str(mem_id), "--dir", str(work_dir)]) == 1
    assert "confirmação humana" in capsys.readouterr().err

    assert mem_main(["private", "delete", str(draft.note_id), "--dir", str(work_dir)]) == 0
    assert "Rascunho privado removido" in capsys.readouterr().out

    # Regression: `mem save --target-memory` without --exclusive-key preserves existing key
    assert (
        mem_main(
            [
                "save",
                "--dir",
                str(work_dir),
                "--target-memory",
                str(mem_id),
                "--title",
                "Contrato arestas",
                "--body",
                "Revisão preservando chave exclusiva.",
                "--json",
            ]
        )
        == 0
    )
    saved_rev = json.loads(capsys.readouterr().out)
    assert saved_rev["expected_version"] == 2
    assert saved_rev["payload"]["exclusive_key"] == "decision:arestas"

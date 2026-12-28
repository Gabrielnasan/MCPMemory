"""Unit tests for F08 SQLite FTS5 text search, v3->v4 migration and cursor immutability."""

import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as cli_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.search import search_local_memories, search_memories_unified
from mcpmemory.client.store import (
    _SCHEMA_V3_SQL,
    DATA_DIR_ENV,
    SCHEMA_VERSION,
    BindingMode,
    LocalMemoryStore,
    SharedEventRecord,
)
from mcpmemory.client.sync_service import init_local_project
from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.domain.operations import MemoryPayload, MemoryType
from mcpmemory.retrieval.text_search import (
    SearchFilters,
    build_fts5_match_query,
    build_snippet,
    is_identifier_query,
)


def test_fts5_query_helpers_and_snippet() -> None:
    assert is_identifier_query("validateEdge") is True
    assert is_identifier_query("module.fn:v1") is True
    assert is_identifier_query("arestas e pilastras") is False
    assert build_fts5_match_query("validateEdge pilastras") == '"validateEdge" AND "pilastras"'
    assert build_fts5_match_query("   !!!   ") is None
    long_body = ("abc " * 80) + "validateEdge " + ("xyz " * 80)
    snippet = build_snippet(long_body, "validateEdge")
    assert "validateEdge" in snippet
    assert snippet.startswith("…")


def test_sqlite_v3_to_v4_migration_backfills_fts5(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v3.sqlite3"
    pid = str(uuid4())
    nid = str(uuid4())
    mid = str(uuid4())
    conn = sqlite3.connect(str(db_path))
    for stmt in _SCHEMA_V3_SQL.split(";"):
        if stmt.strip():
            conn.execute(stmt.strip())
    conn.execute(
        """
        INSERT INTO directory_bindings (
            workspace_root, mode, server_key, account_username,
            project_id, project_slug, project_name, generation, created_at, updated_at
        ) VALUES (?, 'local', 'local://', 'local', ?, 'solo', 'Solo', 1, '2026-01-01', '2026-01-01')
        """,
        (str(tmp_path.resolve()), pid),
    )
    conn.execute(
        """
        INSERT INTO private_notes (
            note_id, server_key, account_username, project_id, generation, base_rev,
            memory_type, title, body, components_json, task, created_at, updated_at
        ) VALUES (?, 'local://', 'local', ?, 1, 0, 'note', 'Legado privado',
                  'Usa validateEdgeLegacy aqui', '["arestas"]', 'LEDS-9',
                  '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
        """,
        (nid, pid),
    )
    conn.execute(
        """
        INSERT INTO shared_memories (
            server_key, account_username, project_id, generation, memory_id,
            current_version, event_rev, author_id, author_username, memory_type,
            title, body, components_json, task, state, updated_at
        ) VALUES ('local://', 'local', ?, 1, ?, 1, 1, ?, 'gabriel', 'component',
                  'Legado compartilhado', 'Detalhe antigoEdge', '["pilastras"]', 'LEDS-10',
                  'active', '2026-01-01T00:00:00Z')
        """,
        (pid, mid, str(uuid4())),
    )
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()

    with LocalMemoryStore(db_path) as store:
        ver = store._conn.execute("PRAGMA user_version").fetchone()
        assert int(ver[0]) == SCHEMA_VERSION
        _, hits_priv = search_local_memories(
            store, query="validateEdgeLegacy", directory=tmp_path, include_private=True
        )
        assert [h.title for h in hits_priv] == ["Legado privado"]
        _, hits_shared = search_local_memories(store, query="antigoEdge", directory=tmp_path)
        assert [h.title for h in hits_shared] == ["Legado compartilhado"]


def test_fts5_symbol_ranking_edit_delete_invalidation_and_cursor_safety(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    db_path = tmp_path / "local.sqlite3"
    m1 = uuid4()
    m2 = uuid4()
    actor = uuid4()

    with LocalMemoryStore(db_path) as store:
        binding = store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="gabriel",
            project_id=uuid4(),
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        store.get_or_init_cursor(binding)
        ev1 = SharedEventRecord(
            rev=1,
            generation=1,
            operation_id=uuid4(),
            kind="create",
            actor_id=actor,
            actor_username="gabriel",
            memory_id=m1,
            item_version=1,
            base_rev=0,
            memory_type="component",
            title="Arestas iniciais",
            body="Implementa validateEdge para validar arestas.",
            components=("arestas",),
            task="LEDS-40",
            branch=None,
            commit=None,
            purged_at=None,
            created_at="2026-12-20T10:00:00Z",
        )
        ev2 = SharedEventRecord(
            rev=2,
            generation=1,
            operation_id=uuid4(),
            kind="create",
            actor_id=actor,
            actor_username="parceiro",
            memory_id=m2,
            item_version=1,
            base_rev=1,
            memory_type="component",
            title="Pilastras",
            body="Menção indireta a validateEdgeExtended.",
            components=("pilastras",),
            task="LEDS-41",
            branch=None,
            commit=None,
            purged_at=None,
            created_at="2026-12-21T10:00:00Z",
        )
        store.apply_event_page(binding, [ev1, ev2])
        note = store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.NOTE,
                title="Rascunho secreto",
                body="segredo_privado_unico",
                components=("privado",),
            ),
        )

        # Private note excluded unless include_private=True
        _, no_priv = search_local_memories(store, query="segredo_privado_unico", directory=repo)
        assert no_priv == []
        _, with_priv = search_local_memories(
            store, query="segredo_privado_unico", directory=repo, include_private=True
        )
        assert [h.visibility for h in with_priv] == ["private"]

        # Exact symbol ranked ahead of longer prefix/substring
        applied, hits = search_local_memories(store, query="validateEdge", directory=repo)
        assert applied == 2
        assert hits[0].memory_id == m1
        assert hits[0].match_reason == "exact_symbol"

        # Timestamp filter
        _, after_filter = search_local_memories(
            store, query="Pilastras", directory=repo, since="2026-12-21T00:00:00Z"
        )
        assert [h.memory_id for h in after_filter] == [m2]
        _, before_filter = search_local_memories(
            store, query="Pilastras", directory=repo, until="2026-12-20T23:59:59Z"
        )
        assert before_filter == []

        # Edit removes old term from FTS5 immediately
        ev3 = SharedEventRecord(
            rev=3,
            generation=1,
            operation_id=uuid4(),
            kind="update",
            actor_id=actor,
            actor_username="gabriel",
            memory_id=m1,
            item_version=2,
            base_rev=2,
            memory_type="component",
            title="Arestas revisadas",
            body="Agora usa verifyBorder.",
            components=("arestas",),
            task="LEDS-40",
            branch=None,
            commit=None,
            purged_at=None,
            created_at="2026-12-22T10:00:00Z",
        )
        store.apply_event_page(binding, [ev3])
        _, old_term = search_local_memories(store, query="validateEdge", directory=repo)
        assert [h.memory_id for h in old_term] == [m2]
        assert old_term[0].match_reason == "text_match"
        _, new_term = search_local_memories(store, query="verifyBorder", directory=repo)
        assert [h.memory_id for h in new_term] == [m1]

        # Delete removes item from FTS5 completely
        ev4 = SharedEventRecord(
            rev=4,
            generation=1,
            operation_id=uuid4(),
            kind="delete",
            actor_id=actor,
            actor_username="gabriel",
            memory_id=m1,
            item_version=3,
            base_rev=3,
            memory_type="component",
            title=None,
            body=None,
            components=(),
            task=None,
            branch=None,
            commit=None,
            purged_at="2026-12-23T10:00:00Z",
            created_at="2026-12-23T10:00:00Z",
        )
        store.apply_event_page(binding, [ev4])
        _, deleted_hits = search_local_memories(store, query="verifyBorder", directory=repo)
        assert deleted_hits == []

        # Deleting private note removes it from private_notes_fts
        store.delete_private_note(binding, note.note_id)
        _, priv_after = search_local_memories(
            store, query="segredo_privado_unico", directory=repo, include_private=True
        )
        assert priv_after == []

        # Cursors never altered by searches
        assert store.get_or_init_cursor(binding).applied_rev == 4
        assert store.get_session_reviewed_rev(binding, "s1") is None


def test_unified_search_offline_fallback_and_cli_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "data"))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / "cfg"))

    with LocalMemoryStore() as store:
        init_local_project(store, directory=repo, slug="solo")
        binding = store.resolve_binding(repo)
        store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.DECISION,
                title="Decisão local",
                body="Usar FTS5 sem IA.",
                components=("busca",),
                task="TASK-1",
            ),
        )

    assert cli_main(["search", "FTS5", "--include-private", "--dir", str(repo), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["source"] == "local_mirror"
    assert len(out["hits"]) == 1
    assert out["hits"][0]["visibility"] == "private"

    # Empty query rejected
    with LocalMemoryStore() as store, pytest.raises(ValidationDomainError):
        search_memories_unified(store, None, filters=SearchFilters(query="  "), directory=repo)

    # Remote network error falls back cleanly to local mirror
    save_credentials(
        StoredCredentials("https://mem.test", "mem_pat_testtoken_123456", "gabriel"),
        config_dir=tmp_path / "cfg",
    )

    def fail_transport(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    with LocalMemoryStore() as store:
        b = store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="gabriel",
            project_id=uuid4(),
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        store.get_or_init_cursor(b)
        with MemoryApiClient(
            "https://mem.test",
            "mem_pat_testtoken_123456",
            transport=httpx.MockTransport(fail_transport),
        ) as api:
            res = search_memories_unified(
                store, api, filters=SearchFilters(query="FTS5"), directory=repo
            )
            assert res.source == "local_mirror"

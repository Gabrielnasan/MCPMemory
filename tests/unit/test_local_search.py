"""Unit tests for deterministic local text and exact-identifier search."""

import uuid
from pathlib import Path

import pytest

from mcpmemory.client.search import search_local_memories
from mcpmemory.client.store import LocalMemoryStore, SharedEventRecord
from mcpmemory.client.sync_service import init_local_project
from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.domain.operations import MemoryPayload, MemoryType


def test_search_priority_filters_snippets_and_validation(tmp_path: Path) -> None:
    db_path = tmp_path / "search.sqlite3"
    work_dir = tmp_path / "ws"
    work_dir.mkdir()

    with LocalMemoryStore(db_path) as store:
        binding = init_local_project(store, directory=work_dir, slug="search-proj")
        actor_id = uuid.uuid4()
        m1 = uuid.uuid4()
        m2 = uuid.uuid4()
        m3 = uuid.uuid4()
        long_body = (
            "Contexto inicial " * 12
            + "trecho relevante com encaixe de pilastras "
            + "final detalhado " * 15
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
                    memory_id=m1,
                    item_version=1,
                    base_rev=0,
                    memory_type="component",
                    title="Validador de arestas",
                    body="Função validateEdge valida encaixes.",
                    components=("arestas",),
                    task="LEDS-17",
                    branch="main",
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-23T12:00:00+00:00",
                ),
                SharedEventRecord(
                    rev=2,
                    generation=1,
                    operation_id=uuid.uuid4(),
                    kind="create",
                    actor_id=actor_id,
                    actor_username="parceiro",
                    memory_id=m2,
                    item_version=1,
                    base_rev=1,
                    memory_type="note",
                    title="Notas gerais",
                    body=long_body,
                    components=("pilastras",),
                    task="LEDS-18",
                    branch="main",
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-23T12:01:00+00:00",
                ),
                SharedEventRecord(
                    rev=3,
                    generation=1,
                    operation_id=uuid.uuid4(),
                    kind="delete",
                    actor_id=actor_id,
                    actor_username="gabriel",
                    memory_id=m3,
                    item_version=1,
                    base_rev=2,
                    memory_type="note",
                    title=None,
                    body=None,
                    components=(),
                    task=None,
                    branch=None,
                    commit=None,
                    purged_at="2026-12-23T12:02:00+00:00",
                    created_at="2026-12-23T12:02:00+00:00",
                ),
            ],
        )
        store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.NOTE,
                title="Rascunho pilastras",
                body="Observação privada sobre pilastras.",
                components=("pilastras",),
                task="LEDS-18",
            ),
        )

        # Validation errors
        with pytest.raises(ValidationDomainError):
            search_local_memories(store, query="   ", directory=work_dir)
        with pytest.raises(ValidationDomainError):
            search_local_memories(store, query="arestas", directory=work_dir, limit=0)

        # Exact UUID and task matches
        rev, id_hits = search_local_memories(store, query=str(m1), directory=work_dir)
        assert rev == 3
        assert len(id_hits) == 1
        assert id_hits[0].match_reason == "exact_id"

        _, task_hits = search_local_memories(store, query="LEDS-17", directory=work_dir)
        assert len(task_hits) == 1
        assert task_hits[0].match_reason == "exact_id"

        # Exact symbol match
        _, sym_hits = search_local_memories(store, query="validateEdge", directory=work_dir)
        assert len(sym_hits) == 1
        assert sym_hits[0].match_reason == "exact_symbol"

        # Multi-word text match with truncated snippet + ellipsis
        _, txt_hits = search_local_memories(store, query="encaixe de pilastras", directory=work_dir)
        assert len(txt_hits) == 1
        assert txt_hits[0].match_reason == "text_match"
        assert "…" in txt_hits[0].snippet

        # Missing term in long body returns prefix snippet cleanly
        _, all_notes = search_local_memories(
            store,
            query="pilastras",
            directory=work_dir,
            include_private=True,
            component="pilastras",
            task="LEDS-18",
            author="parceiro",
            memory_type="note",
        )
        assert len(all_notes) == 1
        assert all_notes[0].visibility == "shared"
        assert all_notes[0].memory_id == m2

        # Filter misses cleanly exclude both shared and private hits
        _, empty_shared = search_local_memories(
            store,
            query="pilastras",
            directory=work_dir,
            include_private=True,
            component="outro",
        )
        assert empty_shared == []
        _, empty_type = search_local_memories(
            store,
            query="pilastras",
            directory=work_dir,
            include_private=True,
            memory_type="fix",
        )
        assert empty_type == []
        _, empty_author = search_local_memories(
            store,
            query="pilastras",
            directory=work_dir,
            include_private=True,
            author="desconhecido",
        )
        assert empty_author == []
        _, empty_task = search_local_memories(
            store,
            query="pilastras",
            directory=work_dir,
            include_private=True,
            task="LEDS-999",
        )
        assert empty_task == []

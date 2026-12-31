"""Unit tests for F13 local embeddings, idle unload, RRF fusion, SQLite v6 and CLI."""

import json
import math
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as cli_main
from mcpmemory.client.search import hybrid_search_memories_unified, index_local_embeddings
from mcpmemory.client.store import (
    DATA_DIR_ENV,
    SCHEMA_VERSION,
    BindingMode,
    LocalMemoryStore,
    SharedEventRecord,
)
from mcpmemory.client.sync_service import init_local_project
from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.domain.operations import MemoryPayload, MemoryType
from mcpmemory.retrieval.embeddings import (
    DEFAULT_MODEL_NAME,
    DEFAULT_MODEL_REVISION,
    EmbeddingModelSpec,
    HashingLocalEmbeddingBackend,
    IdleManagedEmbedder,
    cosine_similarity,
    create_local_embedder,
    l2_normalize,
)
from mcpmemory.retrieval.evaluation import default_leds_eval_dataset, evaluate_search_methods
from mcpmemory.retrieval.hybrid import reciprocal_rank_fusion
from mcpmemory.retrieval.text_search import SearchFilters, SearchHit


def _make_hit(
    memory_id: object,
    *,
    title: str,
    tier: int = 1,
    reason: str = "text_match",
    score: float = 10.0,
    rev: int = 1,
    visibility: str = "shared",
) -> SearchHit:
    from uuid import UUID

    mid = memory_id if isinstance(memory_id, UUID) else uuid4()
    return SearchHit(
        visibility=visibility,
        source="local_mirror" if visibility == "shared" else "local_private",
        memory_id=mid,
        title=title,
        snippet=title,
        memory_type="note",
        author_username="gabriel",
        components=(),
        task=None,
        branch=None,
        commit=None,
        current_version=1,
        event_rev=rev,
        applied_rev=rev,
        match_reason=reason,
        tier=tier,
        rank_score=score,
    )


def test_embedding_spec_and_vector_validation() -> None:
    with pytest.raises(ValidationDomainError):
        EmbeddingModelSpec(model_name="", model_revision="v1", dimensions=8)
    with pytest.raises(ValidationDomainError):
        EmbeddingModelSpec(model_name="m", model_revision="", dimensions=8)
    with pytest.raises(ValidationDomainError):
        EmbeddingModelSpec(model_name="m", model_revision="v1", dimensions=0)
    with pytest.raises(ValidationDomainError):
        EmbeddingModelSpec(model_name="m", model_revision="v1", dimensions=8, normalized=False)
    with pytest.raises(ValidationDomainError):
        l2_normalize([])
    with pytest.raises(ValidationDomainError):
        l2_normalize([0.0, 0.0, 0.0])
    with pytest.raises(ValidationDomainError):
        l2_normalize([float("nan"), 1.0])
    with pytest.raises(ValidationDomainError):
        cosine_similarity([1.0, 0.0], [1.0])

    normed = l2_normalize([3.0, 4.0])
    assert math.isclose(math.sqrt(sum(v * v for v in normed)), 1.0, abs_tol=1e-9)
    assert math.isclose(cosine_similarity(normed, normed), 1.0, abs_tol=1e-9)


def test_idle_managed_embedder_lazy_load_and_auto_unload() -> None:
    now = 0.0

    def clock() -> float:
        return now

    embedder = IdleManagedEmbedder(
        HashingLocalEmbeddingBackend(dimensions=64),
        idle_timeout_seconds=10.0,
        clock=clock,
        start_timer=False,
    )
    assert embedder.is_loaded is False
    assert embedder.status().load_count == 0
    assert embedder.maybe_unload_if_idle() is False

    v1 = embedder.embed_texts(["Pilastras verticais de sustentacao"])[0]
    assert embedder.is_loaded is True
    assert embedder.status().load_count == 1
    assert len(v1) == 64

    now = 5.0
    assert embedder.maybe_unload_if_idle() is False
    assert embedder.is_loaded is True

    now = 10.0
    assert embedder.maybe_unload_if_idle() is True
    assert embedder.is_loaded is False
    assert embedder.status().unload_count == 1

    # Reloads cleanly on next call
    v2 = embedder.embed_texts(["Pilastras verticais de sustentacao"])[0]
    assert embedder.status().load_count == 2
    assert v1 == v2

    # Real background daemon timer triggers idle unload automatically
    timed = create_local_embedder(dimensions=32, idle_timeout_seconds=0.05, start_timer=True)
    timed.embed_texts(["auto unload probe"])
    assert timed.is_loaded is True
    deadline = time.monotonic() + 2.0
    while timed.is_loaded and time.monotonic() < deadline:
        time.sleep(0.02)
    assert timed.is_loaded is False


def test_optional_external_models_never_call_paid_api() -> None:
    with pytest.raises(ValidationDomainError) as exc1:
        create_local_embedder(model_name="fastembed:BAAI/bge-small-en")
    assert exc1.value.code == "embedding_model_unavailable"

    with pytest.raises(ValidationDomainError) as exc2:
        create_local_embedder(model_name="st:all-MiniLM-L6-v2")
    assert exc2.value.code == "embedding_model_unavailable"


def test_rrf_fusion_preserves_exact_symbol_priority_and_handles_empty_vectors() -> None:
    id_sym = uuid4()
    id_both = uuid4()
    id_sem = uuid4()

    sym_hit = _make_hit(id_sym, title="validateEdge", tier=2, reason="exact_symbol", rev=1)
    both_t = _make_hit(id_both, title="Arestas", tier=1, reason="text_match", rev=2)
    both_v = _make_hit(id_both, title="Arestas", tier=1, reason="semantic_match", score=0.9, rev=2)
    sem_v = _make_hit(id_sem, title="Bordas", tier=1, reason="semantic_match", score=0.8, rev=3)

    # Empty vector list -> immediate textual fallback (T14)
    fallback = reciprocal_rank_fusion([sym_hit, both_t], [], limit=5)
    assert [h.memory_id for h in fallback] == [id_sym, id_both]
    assert fallback[0].match_reason == "exact_symbol"

    fused = reciprocal_rank_fusion([both_t, sym_hit], [both_v, sem_v], limit=5)
    assert [h.memory_id for h in fused] == [id_sym, id_both, id_sem]
    assert fused[0].match_reason == "exact_symbol"
    assert fused[1].match_reason == "hybrid_rrf"
    assert fused[2].match_reason == "semantic_match"


def test_sqlite_v5_to_v6_migration_invalidation_and_private_vector_isolation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "local.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE directory_bindings (
            workspace_root TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            server_key TEXT NOT NULL,
            account_username TEXT NOT NULL,
            project_id TEXT NOT NULL,
            project_slug TEXT NOT NULL,
            project_name TEXT NOT NULL,
            generation INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    conn.close()

    repo = tmp_path / "repo"
    repo.mkdir()
    with LocalMemoryStore(db_path) as store:
        ver = int(store._conn.execute("PRAGMA user_version").fetchone()[0])
        assert ver == SCHEMA_VERSION == 6

    with LocalMemoryStore(tmp_path / "fresh.sqlite3") as store:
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
        mid = uuid4()
        store.apply_event_page(
            binding,
            [
                SharedEventRecord(
                    rev=1,
                    generation=1,
                    operation_id=uuid4(),
                    kind="create",
                    actor_id=uuid4(),
                    actor_username="gabriel",
                    memory_id=mid,
                    item_version=1,
                    base_rev=0,
                    memory_type="component",
                    title="Pilastras",
                    body="Colunas verticais de sustentacao",
                    components=("pilastras",),
                    task="T-1",
                    branch=None,
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-31T10:00:00Z",
                )
            ],
        )
        priv = store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.NOTE,
                title="Rascunho confidencial",
                body="segredo exclusivo local",
            ),
        )
        embedder = create_local_embedder(dimensions=64, start_timer=False)
        summary = index_local_embeddings(store, embedder, directory=repo, include_private=True)
        assert summary == {"shared_indexed": 1, "private_indexed": 1}

        # Ensure private vector/text NEVER leaves device during remote hybrid search
        sent_bodies: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent_bodies.append(request.content.decode("utf-8"))
            if request.url.path.endswith("/search/hybrid"):
                return httpx.Response(
                    200,
                    json={
                        "query": "colunas",
                        "source": "server_postgres",
                        "project_id": str(binding.project_id),
                        "generation": 1,
                        "applied_rev": 1,
                        "server_head": 1,
                        "hybrid_used": False,
                        "fallback_reason": "vector_index_empty",
                        "hits": [],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "query": "colunas",
                    "source": "server_postgres",
                    "project_id": str(binding.project_id),
                    "generation": 1,
                    "applied_rev": 1,
                    "server_head": 1,
                    "hits": [],
                },
            )

        with MemoryApiClient(
            "https://mem.test",
            "mem_pat_testtoken_123456",
            transport=httpx.MockTransport(handler),
        ) as client:
            report = hybrid_search_memories_unified(
                store,
                client,
                filters=SearchFilters(query="colunas", include_private=True),
                embedder=embedder,
                directory=repo,
            )
        assert report.hybrid_used is True
        assert any(h.memory_id == mid for h in report.result.hits)
        assert all("segredo exclusivo local" not in body for body in sent_bodies)
        assert store.get_or_init_cursor(binding).applied_rev == 1

        # Editing private note invalidates its cached embedding immediately
        store.update_private_note(binding, priv.note_id, body="texto alterado localmente")
        assert store.count_embeddings(binding)["private"] == 0

        # Updating shared memory invalidates its cached embedding immediately
        store.apply_event_page(
            binding,
            [
                SharedEventRecord(
                    rev=2,
                    generation=1,
                    operation_id=uuid4(),
                    kind="update",
                    actor_id=uuid4(),
                    actor_username="gabriel",
                    memory_id=mid,
                    item_version=2,
                    base_rev=1,
                    memory_type="component",
                    title="Pilastras v2",
                    body="Texto atualizado",
                    components=("pilastras",),
                    task="T-1",
                    branch=None,
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-31T10:01:00Z",
                )
            ],
        )
        assert store.count_embeddings(binding)["shared"] == 0

        # Deleting private note removes its embedding if re-indexed
        index_local_embeddings(store, embedder, directory=repo, include_private=True)
        store.delete_private_note(binding, priv.note_id)
        assert store.count_embeddings(binding)["private"] == 0

        # Revocation wipes shared embeddings while keeping anything else isolated
        store.invalidate_revoked_mirror(binding)
        assert store.count_embeddings(binding)["shared"] == 0
        embedder.unload()


def test_cli_embeddings_and_eval_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docs, cases = default_leds_eval_dataset()
    report = evaluate_search_methods(docs, cases)
    assert report.cases_evaluated == len(cases)
    assert report.hybrid.hit_at_5 >= report.textual.hit_at_5
    assert report.unloaded_after_idle is True
    assert report.model_name == DEFAULT_MODEL_NAME
    assert report.model_revision == DEFAULT_MODEL_REVISION

    repo = tmp_path / "solo"
    repo.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "data"))
    with LocalMemoryStore() as store:
        binding = init_local_project(store, directory=repo, name="Solo")
        store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.COMPONENT,
                title="Pilastras",
                body="Colunas de sustentacao acopladas as arestas",
                components=("pilastras",),
            ),
        )

    assert cli_main(["embeddings", "index", "--dir", str(repo), "--json"]) == 0
    idx_out = json.loads(capsys.readouterr().out)
    assert idx_out["private_indexed"] == 1
    assert idx_out["is_loaded_after"] is False

    assert cli_main(["embeddings", "status", "--dir", str(repo), "--json"]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["counts"]["private"] == 1
    assert st_out["is_loaded"] is False

    assert (
        cli_main(
            ["search", "colunas", "--include-private", "--hybrid", "--dir", str(repo), "--json"]
        )
        == 0
    )
    srch = json.loads(capsys.readouterr().out)
    assert srch["hybrid_used"] is True
    assert len(srch["hits"]) == 1

    assert cli_main(["embeddings", "eval", "--json"]) == 0
    ev_out = json.loads(capsys.readouterr().out)
    assert ev_out["unloaded_after_idle"] is True
    assert ev_out["cases_evaluated"] == len(cases)


def test_optional_pgvector_overlay_files_exist() -> None:
    overlay = Path("compose.pgvector.yaml").read_text(encoding="utf-8")
    sql = Path("docker/postgres/enable-pgvector.sql").read_text(encoding="utf-8")
    assert "pgvector/pgvector:pg17" in overlay
    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql

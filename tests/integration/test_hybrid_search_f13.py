"""PostgreSQL 17 integration tests for F13 optional hybrid search, RLS and invalidation."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from uuid import UUID, uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from mcpmemory.config import ServerSettings
from mcpmemory.retrieval.embeddings import create_local_embedder
from mcpmemory.server.admin_cli import main as admin_main
from mcpmemory.server.app import create_app
from mcpmemory.server.backup_restore import verify_purged_derivatives
from mcpmemory.server.worker import index_project_embeddings, process_pending_jobs
from tests.integration.conftest import DisposableDatabase, build_alembic_config

pytestmark = pytest.mark.postgres


def _bootstrap(
    owner_url: str,
    *,
    username: str,
    workspace: str,
    role: str,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, str]:
    assert (
        admin_main(
            [
                "--database-url",
                owner_url,
                "bootstrap-user",
                "--username",
                username,
                "--display-name",
                username.title(),
                "--workspace",
                workspace,
                "--workspace-role",
                role,
                "--json",
            ]
        )
        == 0
    )
    return dict(json.loads(capsys.readouterr().out))


def test_t14_hybrid_search_fallback_worker_rls_and_invalidation(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        owner = _bootstrap(
            db.owner_url, username="gabriel", workspace="ws", role="owner", capsys=capsys
        )
        outsider = _bootstrap(
            db.owner_url, username="externo", workspace="ws-other", role="owner", capsys=capsys
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        owner_engine = create_engine(db.owner_url)
        embedder = create_local_embedder(dimensions=64, start_timer=False)
        try:
            with TestClient(app) as http:
                g_headers = {"Authorization": f"Bearer {owner['token']}"}
                o_headers = {"Authorization": f"Bearer {outsider['token']}"}
                p1 = UUID(
                    http.post(
                        "/v1/projects", headers=g_headers, json={"slug": "leds", "name": "LEDS"}
                    ).json()["id"]
                )
                p2 = UUID(
                    http.post(
                        "/v1/projects", headers=o_headers, json={"slug": "outro", "name": "Outro"}
                    ).json()["id"]
                )

                m_edges = uuid4()
                m_pillars = uuid4()
                assert (
                    http.post(
                        f"/v1/projects/{p1}/operations",
                        headers=g_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": 0,
                            "kind": "create",
                            "memory_id": str(m_edges),
                            "payload": {
                                "type": "component",
                                "title": "Arestas",
                                "body": "validateEdge nas bordas do mapa",
                            },
                        },
                    ).status_code
                    == 201
                )
                assert (
                    http.post(
                        f"/v1/projects/{p1}/operations",
                        headers=g_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": 1,
                            "kind": "create",
                            "memory_id": str(m_pillars),
                            "payload": {
                                "type": "component",
                                "title": "Pilastras",
                                "body": "Colunas verticais de sustentacao",
                            },
                        },
                    ).status_code
                    == 201
                )
                assert (
                    http.post(
                        f"/v1/projects/{p2}/operations",
                        headers=o_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": 0,
                            "kind": "create",
                            "memory_id": str(uuid4()),
                            "payload": {
                                "type": "note",
                                "title": "Outro projeto",
                                "body": "Colunas privadas de outra equipe",
                            },
                        },
                    ).status_code
                    == 201
                )

                # T14: With empty vector index, hybrid search falls back immediately to textual
                q_vec = list(embedder.embed_texts(["validateEdge"])[0])
                fb = http.post(
                    f"/v1/projects/{p1}/search/hybrid",
                    headers=g_headers,
                    json={
                        "query": "validateEdge",
                        "query_vector": q_vec,
                        "model_name": embedder.spec.model_name,
                        "model_revision": embedder.spec.model_revision,
                        "dimensions": embedder.spec.dimensions,
                    },
                )
                assert fb.status_code == 200
                fb_json = fb.json()
                assert fb_json["hybrid_used"] is False
                assert fb_json["fallback_reason"] == "vector_index_empty"
                assert [UUID(h["memory_id"]) for h in fb_json["hits"]] == [m_edges]

                # Without vector payload, instant textual fallback
                no_vec = http.post(
                    f"/v1/projects/{p1}/search/hybrid",
                    headers=g_headers,
                    json={"query": "Arestas"},
                ).json()
                assert no_vec["hybrid_used"] is False
                assert no_vec["fallback_reason"] == "vector_disabled"
                assert [UUID(h["memory_id"]) for h in no_vec["hits"]] == [m_edges]

                # Index out-of-transaction via worker helper & job queue
                with owner_engine.begin() as conn:
                    assert index_project_embeddings(conn, project_id=p1, embedder=embedder) == 2
                    assert index_project_embeddings(conn, project_id=p2, embedder=embedder) == 1

                # Hybrid search finds Pilastras via semantic variance & isolates p1 from p2
                q_col = list(embedder.embed_texts(["sustentacao vertical"])[0])
                hyb = http.post(
                    f"/v1/projects/{p1}/search/hybrid",
                    headers=g_headers,
                    json={
                        "query": "sustentacao vertical",
                        "query_vector": q_col,
                        "model_name": embedder.spec.model_name,
                        "model_revision": embedder.spec.model_revision,
                        "dimensions": embedder.spec.dimensions,
                    },
                ).json()
                assert hyb["hybrid_used"] is True
                assert UUID(hyb["hits"][0]["memory_id"]) == m_pillars
                assert all(h["title"] != "Outro projeto" for h in hyb["hits"])

                # RLS rejects outsider reading p1 hybrid search
                assert (
                    http.post(
                        f"/v1/projects/{p1}/search/hybrid",
                        headers=o_headers,
                        json={"query": "Arestas"},
                    ).status_code
                    == 404
                )

                # Update invalidates old embeddings; stale index_embedding job is discarded
                assert (
                    http.post(
                        f"/v1/projects/{p1}/operations",
                        headers=g_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": 2,
                            "kind": "update",
                            "memory_id": str(m_pillars),
                            "expected_version": 1,
                            "payload": {
                                "type": "component",
                                "title": "Pilastras v2",
                                "body": "Nova descricao sem termo antigo",
                            },
                        },
                    ).status_code
                    == 201
                )
                with owner_engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            INSERT INTO jobs (
                                id, project_id, generation, memory_id, item_version, kind
                            )
                            VALUES (:id, :pid, 1, :mid, 1, 'index_embedding')
                            ON CONFLICT DO NOTHING
                            """
                        ),
                        {"id": uuid4(), "pid": p1, "mid": m_pillars},
                    )
                    conn.execute(
                        text(
                            """
                            INSERT INTO jobs (
                                id, project_id, generation, memory_id, item_version, kind
                            )
                            VALUES (:id, :pid, 1, :mid, 2, 'index_embedding')
                            ON CONFLICT DO NOTHING
                            """
                        ),
                        {"id": uuid4(), "pid": p1, "mid": m_pillars},
                    )
                    summary = process_pending_jobs(conn, embedder=embedder)
                    assert summary.discarded_stale >= 1
                    assert summary.embeddings_indexed == 1
                    assert verify_purged_derivatives(conn)["stale_embeddings"] == 0

                # Clear project purges ALL embeddings for generation 1
                assert (
                    http.post(
                        f"/v1/projects/{p1}/clear",
                        headers=g_headers,
                        json={"confirm_name": "leds", "confirm_project_id": str(p1)},
                    ).status_code
                    == 200
                )
                with owner_engine.connect() as conn:
                    left = conn.execute(
                        text("SELECT COUNT(*) FROM memory_embeddings WHERE project_id = :pid"),
                        {"pid": p1},
                    ).scalar_one()
                    assert left == 0
                    assert verify_purged_derivatives(conn)["stale_embeddings"] == 0
        finally:
            embedder.unload()
            owner_engine.dispose()

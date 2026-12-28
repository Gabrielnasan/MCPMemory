"""PostgreSQL 17 integration tests for F08 text search (T14 & T15, RLS, synced FTS5)."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.search import search_local_memories
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import connect_remote_project, pull_until_caught_up
from mcpmemory.config import ServerSettings
from mcpmemory.server.admin_cli import main as admin_main
from mcpmemory.server.app import create_app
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


def _make_factory(test_client: TestClient) -> Callable[[str, str, str | None], MemoryApiClient]:
    def factory(url: str, token: str, ca: str | None) -> MemoryApiClient:
        def forward(request: httpx.Request) -> httpx.Response:
            headers = {"Authorization": request.headers["Authorization"]}
            if "Content-Type" in request.headers:
                headers["Content-Type"] = request.headers["Content-Type"]
            resp = test_client.request(
                request.method,
                request.url.raw_path.decode("ascii"),
                headers=headers,
                content=request.content,
            )
            return httpx.Response(
                status_code=resp.status_code,
                headers=dict(resp.headers),
                content=resp.content,
            )

        return MemoryApiClient(url, token, ca_cert=ca, transport=httpx.MockTransport(forward))

    return factory


def test_t14_t15_postgres_tsvector_and_synced_sqlite_fts5(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    repo1.mkdir()
    repo2.mkdir()
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="ws", role="owner", capsys=capsys
        )
        outsider = _bootstrap(
            db.owner_url, username="outsider", workspace="other-ws", role="owner", capsys=capsys
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))

        with TestClient(app) as http:
            factory = _make_factory(http)
            g_headers = {"Authorization": f"Bearer {gabriel['token']}"}
            o_headers = {"Authorization": f"Bearer {outsider['token']}"}
            g_creds = StoredCredentials("https://testserver", gabriel["token"], "gabriel")
            save_credentials(g_creds, config_dir=cfg_dir)

            # Create two distinct projects
            p1 = UUID(
                http.post("/v1/projects", headers=g_headers, json={"slug": "proj-a"}).json()["id"]
            )
            p2 = UUID(
                http.post("/v1/projects", headers=g_headers, json={"slug": "proj-b"}).json()["id"]
            )

            # T14: Similar names, distinct IDs, zero AI/vectors, exact symbol #1
            m_arestas = uuid4()
            m_pilastras = uuid4()
            m_proj2 = uuid4()
            assert (
                http.post(
                    f"/v1/projects/{p1}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 0,
                        "kind": "create",
                        "memory_id": str(m_arestas),
                        "payload": {
                            "type": "component",
                            "title": "Sistema de arestas",
                            "body": (
                                "Contém função validateEdge e termo compartilhado encaixeUnico."
                            ),
                            "components": ["arestas"],
                            "task": "LEDS-10",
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
                        "memory_id": str(m_pilastras),
                        "payload": {
                            "type": "component",
                            "title": "Sistema de pilastras",
                            "body": "Referencia arestas e validateEdgeExtended.",
                            "components": ["pilastras"],
                            "task": "LEDS-11",
                        },
                    },
                ).status_code
                == 201
            )
            assert (
                http.post(
                    f"/v1/projects/{p2}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 0,
                        "kind": "create",
                        "memory_id": str(m_proj2),
                        "payload": {
                            "type": "note",
                            "title": "Encaixe no projeto B",
                            "body": "Mesmo termo encaixeUnico no segundo projeto.",
                            "components": ["outro"],
                        },
                    },
                ).status_code
                == 201
            )

            # T14: Outsider cannot search p1 (RLS + membership)
            assert (
                http.get(
                    f"/v1/projects/{p1}/search",
                    headers=o_headers,
                    params={"q": "validateEdge"},
                ).status_code
                == 404
            )

            # T14: Both distinct memories remain searchable; exact symbol first
            sym_res = http.get(
                f"/v1/projects/{p1}/search",
                headers=g_headers,
                params={"q": "validateEdge"},
            ).json()
            assert sym_res["source"] == "server_postgres"
            assert sym_res["hits"][0]["memory_id"] == str(m_arestas)
            assert sym_res["hits"][0]["match_reason"] == "exact_symbol"

            # Connect and sync both local SQLite mirrors
            with (
                LocalMemoryStore() as store,
                factory(g_creds.server_url, g_creds.token, None) as api,
            ):
                connect_remote_project(store, api, g_creds, identifier=str(p1), directory=repo1)
                connect_remote_project(store, api, g_creds, identifier=str(p2), directory=repo2)
                pull_until_caught_up(store, api, directory=repo1)
                pull_until_caught_up(store, api, directory=repo2)

            # T15: Both projects return encaixeUnico initially
            assert (
                len(
                    http.get(
                        f"/v1/projects/{p1}/search",
                        headers=g_headers,
                        params={"q": "encaixeUnico"},
                    ).json()["hits"]
                )
                == 1
            )
            assert (
                len(
                    http.get(
                        f"/v1/projects/{p2}/search",
                        headers=g_headers,
                        params={"q": "encaixeUnico"},
                    ).json()["hits"]
                )
                == 1
            )

            # T15 step 1: Edit item in p1 -> old term disappears, new term appears
            assert (
                http.post(
                    f"/v1/projects/{p1}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 2,
                        "kind": "update",
                        "memory_id": str(m_arestas),
                        "expected_version": 1,
                        "payload": {
                            "type": "component",
                            "title": "Sistema de arestas v2",
                            "body": "Substituído por novoTermoUnico.",
                            "components": ["arestas"],
                            "task": "LEDS-10",
                        },
                    },
                ).status_code
                == 201
            )
            assert (
                http.get(
                    f"/v1/projects/{p1}/search",
                    headers=g_headers,
                    params={"q": "encaixeUnico"},
                ).json()["hits"]
                == []
            )
            assert (
                len(
                    http.get(
                        f"/v1/projects/{p1}/search",
                        headers=g_headers,
                        params={"q": "novoTermoUnico"},
                    ).json()["hits"]
                )
                == 1
            )

            # T15 step 2: Delete item in p1 -> disappears from PG + synced SQLite FTS5; p2 intact
            assert (
                http.post(
                    f"/v1/projects/{p1}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 3,
                        "kind": "delete",
                        "memory_id": str(m_arestas),
                        "expected_version": 2,
                    },
                ).status_code
                == 201
            )
            assert (
                http.get(
                    f"/v1/projects/{p1}/search",
                    headers=g_headers,
                    params={"q": "novoTermoUnico"},
                ).json()["hits"]
                == []
            )
            assert (
                len(
                    http.get(
                        f"/v1/projects/{p2}/search",
                        headers=g_headers,
                        params={"q": "encaixeUnico"},
                    ).json()["hits"]
                )
                == 1
            )

            with (
                LocalMemoryStore() as store,
                factory(g_creds.server_url, g_creds.token, None) as api,
            ):
                pull_until_caught_up(store, api, directory=repo1)
                _, p1_old = search_local_memories(store, query="encaixeUnico", directory=repo1)
                _, p1_new = search_local_memories(store, query="novoTermoUnico", directory=repo1)
                _, p2_ok = search_local_memories(store, query="encaixeUnico", directory=repo2)
                assert p1_old == []
                assert p1_new == []
                assert [h.memory_id for h in p2_ok] == [m_proj2]

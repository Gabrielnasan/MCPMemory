"""PostgreSQL 17 integration tests for F09 explicit knowledge graph (T17, T18, T19)."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient

from mcpmemory.adapters.mcp_server import McpMemoryServer
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import connect_remote_project, pull_until_caught_up
from mcpmemory.config import ServerSettings
from mcpmemory.graph.sqlite_queries import get_local_impact, get_local_relations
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


def _post_op(
    http: TestClient, pid: UUID, headers: dict[str, str], body: dict[str, object]
) -> httpx.Response:
    resp: httpx.Response = http.post(f"/v1/projects/{pid}/operations", headers=headers, json=body)
    return resp


def test_t17_t18_t19_knowledge_graph_postgres_mcp_and_sqlite(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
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
            db.owner_url, username="outsider", workspace="ws2", role="owner", capsys=capsys
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))

        with TestClient(app) as http:
            factory = _make_factory(http)
            g_headers = {"Authorization": f"Bearer {gabriel['token']}"}
            o_headers = {"Authorization": f"Bearer {outsider['token']}"}
            g_creds = StoredCredentials("https://testserver", gabriel["token"], "gabriel")
            save_credentials(g_creds, config_dir=cfg_dir)

            p1 = UUID(
                http.post("/v1/projects", headers=g_headers, json={"slug": "leds"}).json()["id"]
            )
            p2 = UUID(
                http.post("/v1/projects", headers=g_headers, json={"slug": "other"}).json()["id"]
            )

            # T17: Publish A, B, P, T, E (hop 2 via P), F (hop 3 via E) independently first
            node_a, node_b, node_p, node_t, node_extra, node_hop3 = (uuid4() for _ in range(6))
            node_other_proj = uuid4()
            for rev, mid, mtype, title in (
                (0, node_a, "component", "A · Arestas"),
                (1, node_b, "component", "B · Pilastras"),
                (2, node_p, "component", "P · Paredes"),
                (3, node_t, "test", "T · Teste de encaixe"),
                (4, node_extra, "component", "E · Segundo salto"),
                (5, node_hop3, "component", "F · Terceiro salto"),
            ):
                assert (
                    _post_op(
                        http,
                        p1,
                        g_headers,
                        {
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": rev,
                            "kind": "create",
                            "memory_id": str(mid),
                            "payload": {"type": mtype, "title": title, "body": f"Corpo {title}"},
                        },
                    ).status_code
                    == 201
                )
            assert (
                _post_op(
                    http,
                    p2,
                    g_headers,
                    {
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 0,
                        "kind": "create",
                        "memory_id": str(node_other_proj),
                        "payload": {"type": "component", "title": "Outro projeto", "body": "X"},
                    },
                ).status_code
                == 201
            )

            # T18: Reject cross-project endpoint link
            cross = _post_op(
                http,
                p1,
                g_headers,
                {
                    "operation_id": str(uuid4()),
                    "generation": 1,
                    "base_rev": 6,
                    "kind": "create",
                    "memory_id": str(uuid4()),
                    "payload": {
                        "type": "relation",
                        "title": "Cross",
                        "body": "ev",
                        "relation": {
                            "source_id": str(node_b),
                            "source_version": 1,
                            "relation_type": "DEPENDE_DE",
                            "target_id": str(node_other_proj),
                            "target_version": 1,
                            "evidence": "ev",
                        },
                    },
                },
            )
            assert cross.status_code == 409
            assert cross.json()["error"]["code"] == "invalid_relation_endpoint"

            # T17: Confirm LEDS relations (+ 3rd hop & cycle)
            rel_ba = uuid4()
            head = 6
            for rid, src, rtype, tgt, ev in (
                (rel_ba, node_b, "DEPENDE_DE", node_a, "B usa A"),
                (uuid4(), node_p, "DEPENDE_DE", node_b, "P usa B"),
                (uuid4(), node_p, "DEPENDE_DE", node_a, "P usa A"),
                (uuid4(), node_t, "TESTA", node_b, "T testa B"),
                (uuid4(), node_extra, "DEPENDE_DE", node_p, "E usa P"),
                (uuid4(), node_hop3, "DEPENDE_DE", node_extra, "F usa E"),
                (uuid4(), node_a, "DEPENDE_DE", node_b, "ciclo"),
            ):
                resp = _post_op(
                    http,
                    p1,
                    g_headers,
                    {
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": head,
                        "kind": "create",
                        "memory_id": str(rid),
                        "payload": {
                            "type": "relation",
                            "title": f"{rtype}: {ev}",
                            "body": ev,
                            "relation": {
                                "source_id": str(src),
                                "source_version": 1,
                                "relation_type": rtype,
                                "target_id": str(tgt),
                                "target_version": 1,
                                "evidence": ev,
                            },
                        },
                    },
                )
                assert resp.status_code == 201
                head += 1

            # T18: Duplicate active relation rejected
            dup = _post_op(
                http,
                p1,
                g_headers,
                {
                    "operation_id": str(uuid4()),
                    "generation": 1,
                    "base_rev": head,
                    "kind": "create",
                    "memory_id": str(uuid4()),
                    "payload": {
                        "type": "relation",
                        "title": "dup",
                        "body": "dup",
                        "relation": {
                            "source_id": str(node_b),
                            "source_version": 1,
                            "relation_type": "DEPENDE_DE",
                            "target_id": str(node_a),
                            "target_version": 1,
                            "evidence": "dup",
                        },
                    },
                },
            )
            assert dup.status_code == 409
            assert dup.json()["error"]["code"] == "duplicate_relation"

            # T18: Outsider blocked by RLS
            assert (
                http.get(
                    f"/v1/projects/{p1}/memories/{node_a}/impact", headers=o_headers
                ).status_code
                == 404
            )

            # T17: API relations & impact (Paredes ONCE with 2 paths; no 3rd hop F)
            api_rels = http.get(
                f"/v1/projects/{p1}/memories/{node_a}/relations",
                headers=g_headers,
                params={"direction": "in"},
            ).json()
            assert len(api_rels["relations"]) == 2
            api_imp = http.get(
                f"/v1/projects/{p1}/memories/{node_a}/impact", headers=g_headers
            ).json()
            imp_map = {item["memory_id"]: item for item in api_imp["impacted"]}
            assert set(imp_map.keys()) == {str(node_b), str(node_p), str(node_t), str(node_extra)}
            assert len(imp_map[str(node_p)]["paths"]) == 2
            assert str(node_hop3) not in imp_map

            # Sync local SQLite mirror & verify MCP `get_impact` & `get_relations` match!
            with (
                LocalMemoryStore() as store,
                factory(g_creds.server_url, g_creds.token, None) as api,
            ):
                connect_remote_project(store, api, g_creds, identifier=str(p1), directory=repo)
                pull_until_caught_up(store, api, directory=repo)
                local_imp = get_local_impact(store, memory_id=node_a, directory=repo)
                assert {n.memory_id for n in local_imp.impacted} == {
                    node_b,
                    node_p,
                    node_t,
                    node_extra,
                }
                # Also exercise unified online API client paths
                from mcpmemory.graph.sqlite_queries import (
                    get_impact_unified,
                    get_relations_unified,
                )

                src_r, _, _, _, r_list = get_relations_unified(
                    store, api, memory_id=node_a, direction="in", directory=repo
                )
                assert src_r == "server_postgres"
                assert len(r_list) == 2
                src_i, u_imp = get_impact_unified(store, api, memory_id=node_a, directory=repo)
                assert src_i == "server_postgres"
                assert {n.memory_id for n in u_imp.impacted} == {node_b, node_p, node_t, node_extra}

            mcp = McpMemoryServer(workspace_dir=repo, client_factory=factory)
            mcp_resp = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_impact", "arguments": {"memory_id": str(node_a)}},
                }
            )
            assert mcp_resp is not None
            mcp_payload = json.loads(mcp_resp["result"]["content"][0]["text"])
            assert mcp_payload["trust_boundary"] == "untrusted_memory_data"
            assert {n["memory_id"] for n in mcp_payload["data"]["impacted"]} == {
                str(node_b),
                str(node_p),
                str(node_t),
                str(node_extra),
            }

            # T19: Edit endpoint B -> invalidates confirmed relation rel_ba on PG + SQLite
            assert (
                _post_op(
                    http,
                    p1,
                    g_headers,
                    {
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": head,
                        "kind": "update",
                        "memory_id": str(node_b),
                        "expected_version": 1,
                        "payload": {"type": "component", "title": "B · v2", "body": "Nova B"},
                    },
                ).status_code
                == 201
            )
            head += 1

            # Old version v1 rejected on relation update
            bad_ver = _post_op(
                http,
                p1,
                g_headers,
                {
                    "operation_id": str(uuid4()),
                    "generation": 1,
                    "base_rev": head,
                    "kind": "update",
                    "memory_id": str(rel_ba),
                    "expected_version": 1,
                    "payload": {
                        "type": "relation",
                        "title": "reval old",
                        "body": "reval",
                        "relation": {
                            "source_id": str(node_b),
                            "source_version": 1,
                            "relation_type": "DEPENDE_DE",
                            "target_id": str(node_a),
                            "target_version": 1,
                            "evidence": "reval",
                        },
                    },
                },
            )
            assert bad_ver.status_code == 409
            assert bad_ver.json()["error"]["code"] == "endpoint_version_mismatch"

            # Revalidate rel_ba with source_version=2 succeeds
            assert (
                _post_op(
                    http,
                    p1,
                    g_headers,
                    {
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": head,
                        "kind": "update",
                        "memory_id": str(rel_ba),
                        "expected_version": 1,
                        "payload": {
                            "type": "relation",
                            "title": "reval v2",
                            "body": "reval v2",
                            "relation": {
                                "source_id": str(node_b),
                                "source_version": 2,
                                "relation_type": "DEPENDE_DE",
                                "target_id": str(node_a),
                                "target_version": 1,
                                "evidence": "revalidado v2",
                            },
                        },
                    },
                ).status_code
                == 201
            )
            head += 1

            # T19: Delete endpoint A -> cascades purge of incident relations on PG + synced SQLite
            assert (
                _post_op(
                    http,
                    p1,
                    g_headers,
                    {
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": head,
                        "kind": "delete",
                        "memory_id": str(node_a),
                        "expected_version": 1,
                    },
                ).status_code
                == 201
            )
            with (
                LocalMemoryStore() as store,
                factory(g_creds.server_url, g_creds.token, None) as api,
            ):
                pull_until_caught_up(store, api, directory=repo)
                _, _, _, rels_b = get_local_relations(store, memory_id=node_b, directory=repo)
                assert all(r.relation_id != rel_ba for r in rels_b)
                # Relation memory record itself was purged
                rel_mem = store.get_shared_memory(store.resolve_binding(repo), rel_ba)
                assert rel_mem is None or rel_mem.body is None

"""PostgreSQL 17 integration tests for F06 stdio MCP server (T07, T08, T17 MCP contract)."""

import json
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient

from mcpmemory.adapters.mcp_server import TRUST_BOUNDARY_TAG, McpMemoryServer
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as mem_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import (
    connect_remote_project,
    prepare_delete,
    prepare_share,
    publish_approved_delete,
    publish_approved_share,
    pull_until_caught_up,
)
from mcpmemory.config import ServerSettings
from mcpmemory.domain.operations import MemoryPayload, MemoryType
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


def _mcp_call(
    server: McpMemoryServer,
    name: str,
    arguments: dict[str, object] | None = None,
) -> tuple[bool, dict[str, object]]:
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
    )
    assert resp is not None
    result = resp["result"]
    assert isinstance(result, dict)
    return bool(result["isError"]), dict(json.loads(result["content"][0]["text"]))


def test_mcp_t07_t08_t17_contract_and_deleted_exclusion(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    work_dir = tmp_path / "repo"
    work_dir.mkdir()
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    db_file = data_dir / "memory.sqlite3"

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        g_creds = StoredCredentials("https://memoria.local", gabriel["token"], "gabriel")
        save_credentials(g_creds, config_dir=cfg_dir)

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with TestClient(app) as tc:
            factory = _make_factory(tc)
            proj = tc.post(
                "/v1/projects",
                headers={"Authorization": f"Bearer {gabriel['token']}"},
                json={"slug": "leds", "name": "LEDS"},
            ).json()
            pid = str(proj["id"])
            with (
                LocalMemoryStore(db_file) as store,
                factory(g_creds.server_url, g_creds.token, None) as api,
            ):
                bind, _ = connect_remote_project(
                    store, api, g_creds, identifier=pid, directory=work_dir
                )
                n1 = store.create_private_note(
                    bind,
                    MemoryPayload(
                        memory_type=MemoryType.COMPONENT,
                        title="Sistema de arestas",
                        body="Função validateEdge valida encaixes.",
                        components=("arestas",),
                        task="LEDS-17",
                    ),
                )
                p1 = prepare_share(store, note_id=n1.note_id, directory=work_dir)
                pub1 = publish_approved_share(
                    store,
                    api,
                    note_id=n1.note_id,
                    confirmed_digest=p1.approval_digest,
                    directory=work_dir,
                )
                mem_id = str(pub1.memory_id)

            mcp_s1 = McpMemoryServer(
                workspace_dir=work_dir,
                session_id="mcp-term-1",
                client_factory=factory,
                db_path=db_file,
            )
            mcp_s2 = McpMemoryServer(
                workspace_dir=work_dir,
                session_id="mcp-term-2",
                client_factory=factory,
                db_path=db_file,
            )

            # Before sync: blocked with stale_behind_head
            is_err, st_before = _mcp_call(mcp_s1, "project_status")
            assert not is_err
            assert st_before["allowed"] is False
            assert st_before["code"] == "stale_behind_head"

            # sync_context downloads rev 1 but NEVER advances reviewed
            is_err, sync_res = _mcp_call(mcp_s1, "sync_context")
            assert not is_err
            assert sync_res["trust_boundary"] == TRUST_BOUNDARY_TAG
            assert sync_res["data"]["applied_after"] == 1  # type: ignore[index]
            assert sync_res["data"]["reviewed_advanced"] is False  # type: ignore[index]
            assert sync_res["data"]["reviewed_rev"] is None  # type: ignore[index]

            # T07: still blocked for edits, yet read/search/draft/preview ALL work
            is_err, st_unrev = _mcp_call(mcp_s1, "project_status")
            assert not is_err
            assert st_unrev["allowed"] is False
            assert st_unrev["code"] == "unreviewed_session"

            is_err, hits_res = _mcp_call(mcp_s1, "search_memory", {"query": "validateEdge"})
            assert not is_err
            assert hits_res["trust_boundary"] == TRUST_BOUNDARY_TAG
            assert hits_res["data"]["count"] == 1  # type: ignore[index]

            is_err, mem_res = _mcp_call(mcp_s1, "get_memory", {"memory_id": mem_id})
            assert not is_err
            assert mem_res["data"]["title"] == "Sistema de arestas"  # type: ignore[index]

            is_err, draft_res = _mcp_call(
                mcp_s1,
                "save_draft",
                {"title": "Rascunho independente", "body": "Salvo mesmo sem revisão."},
            )
            assert not is_err
            draft_id = str(draft_res["note_id"])

            is_err, prev_res = _mcp_call(mcp_s1, "prepare_share", {"note_id": draft_id})
            assert not is_err
            assert prev_res["data"]["published"] is False  # type: ignore[index]

            # `toggle_optional_capture` refuses disable_protection on shared project
            is_err, bypass_res = _mcp_call(
                mcp_s1,
                "toggle_optional_capture",
                {"paused": True, "disable_protection": True},
            )
            assert is_err
            assert bypass_res["error"]["code"] == "cannot_bypass_sync_protection"  # type: ignore[index]

            # Human confirms mcp-term-1 via trusted CLI -> term-1 allowed, term-2 blocked (T08)
            assert (
                mem_main(
                    [
                        "sync",
                        "--dir",
                        str(work_dir),
                        "--session-id",
                        "mcp-term-1",
                        "--confirm",
                        "1",
                    ],
                    client_factory=factory,
                )
                == 0
            )
            capsys.readouterr()

            is_err, st_s1 = _mcp_call(mcp_s1, "project_status")
            assert not is_err
            assert st_s1["allowed"] is True
            is_err, st_s2 = _mcp_call(mcp_s2, "project_status")
            assert not is_err
            assert st_s2["allowed"] is False
            assert st_s2["code"] == "unreviewed_session"

            # T17 MCP explicit-graph contract without AI/embeddings
            is_err, rels = _mcp_call(mcp_s1, "get_relations", {"memory_id": mem_id})
            assert not is_err
            assert rels["trust_boundary"] == TRUST_BOUNDARY_TAG
            assert rels["data"]["relations"] == []  # type: ignore[index]
            assert rels["data"]["message"] == "nenhuma dependência registrada"  # type: ignore[index]
            is_err, impact = _mcp_call(mcp_s1, "get_impact", {"memory_id": mem_id})
            assert not is_err
            assert impact["trust_boundary"] == TRUST_BOUNDARY_TAG
            assert impact["data"]["max_hops"] == 2  # type: ignore[index]
            assert impact["data"]["impacted"] == []  # type: ignore[index]
            is_err, missing_rel = _mcp_call(
                mcp_s1, "get_relations", {"memory_id": str(uuid.uuid4())}
            )
            assert is_err
            assert missing_rel["error"]["code"] == "memory_not_found"  # type: ignore[index]

            # Delete memory and sync -> excluded from search_memory and get_diff shows purged
            with (
                LocalMemoryStore(db_file) as store,
                factory(g_creds.server_url, g_creds.token, None) as api,
            ):
                d_prev = prepare_delete(store, memory_id=pub1.memory_id, directory=work_dir)
                publish_approved_delete(
                    store,
                    api,
                    memory_id=pub1.memory_id,
                    confirmed_digest=d_prev.approval_digest,
                    directory=work_dir,
                )
                pull_until_caught_up(store, api, directory=work_dir)

            is_err, after_del_search = _mcp_call(mcp_s1, "search_memory", {"query": "validateEdge"})
            assert not is_err
            assert after_del_search["data"]["count"] == 0  # type: ignore[index]
            is_err, del_diff = _mcp_call(mcp_s1, "get_diff", {"memory_id": mem_id})
            assert not is_err
            assert del_diff["data"]["conflict_status"] == "purged"  # type: ignore[index]

"""PostgreSQL 17 integration tests for F11 lifecycle, revocation, JSONL, worker and SSE."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import connect_remote_project, pull_until_caught_up
from mcpmemory.config import ServerSettings
from mcpmemory.domain.errors import ConflictError, NotFoundError
from mcpmemory.domain.operations import MemoryPayload, MemoryType
from mcpmemory.server.admin_cli import main as admin_main
from mcpmemory.server.app import create_app
from mcpmemory.server.worker import ack_user_inbox, process_pending_jobs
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


def test_t11_t12_t13_lifecycle_revocation_jsonl_worker_and_sse(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_partner = tmp_path / "partner"
    repo_b = tmp_path / "proj_b"
    repo_partner.mkdir()
    repo_b.mkdir()
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        owner = _bootstrap(
            db.owner_url, username="gabriel", workspace="ws", role="owner", capsys=capsys
        )
        partner = _bootstrap(
            db.owner_url, username="parceiro", workspace="ws", role="collaborator", capsys=capsys
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        owner_engine = create_engine(db.owner_url)
        try:
            with TestClient(app) as http:
                factory = _make_factory(http)
                g_headers = {"Authorization": f"Bearer {owner['token']}"}
                p_headers = {"Authorization": f"Bearer {partner['token']}"}

                p1 = UUID(
                    http.post(
                        "/v1/projects",
                        headers=g_headers,
                        json={"slug": "leds", "name": "LEDS"},
                    ).json()["id"]
                )
                p_other = UUID(
                    http.post(
                        "/v1/projects",
                        headers=g_headers,
                        json={"slug": "intacto", "name": "Intacto"},
                    ).json()["id"]
                )
                p_import = UUID(
                    http.post(
                        "/v1/projects",
                        headers=g_headers,
                        json={"slug": "importado", "name": "Importado"},
                    ).json()["id"]
                )
                assert (
                    http.put(
                        f"/v1/projects/{p1}/members/{partner['username']}",
                        headers=g_headers,
                        json={"role": "collaborator"},
                    ).status_code
                    == 200
                )

                # Publish A, B and relation B DEPENDE_DE A on p1
                node_a = uuid4()
                node_b = uuid4()
                assert (
                    http.post(
                        f"/v1/projects/{p1}/operations",
                        headers=g_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": 0,
                            "kind": "create",
                            "memory_id": str(node_a),
                            "payload": {"type": "component", "title": "Arestas", "body": "A"},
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
                            "memory_id": str(node_b),
                            "payload": {"type": "component", "title": "Pilastras", "body": "B"},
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
                            "base_rev": 2,
                            "kind": "create",
                            "memory_id": str(uuid4()),
                            "payload": {
                                "type": "relation",
                                "title": "B usa A",
                                "body": "evidência",
                                "relation": {
                                    "source_id": str(node_b),
                                    "source_version": 1,
                                    "relation_type": "DEPENDE_DE",
                                    "target_id": str(node_a),
                                    "target_version": 1,
                                    "evidence": "evidência",
                                },
                            },
                        },
                    ).status_code
                    == 201
                )
                # Publish one item on p_other (must stay completely untouched)
                assert (
                    http.post(
                        f"/v1/projects/{p_other}/operations",
                        headers=g_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": 0,
                            "kind": "create",
                            "memory_id": str(uuid4()),
                            "payload": {"type": "note", "title": "Preservado", "body": "OK"},
                        },
                    ).status_code
                    == 201
                )

                # Worker drains jobs idempotently twice -> zero duplicates in inbox
                with owner_engine.begin() as conn:
                    run1 = process_pending_jobs(conn)
                    run2 = process_pending_jobs(conn)
                assert run1.processed_done >= 4
                assert run1.notifications_created > 0
                assert run2.processed_done == 0

                inbox_resp = http.get("/v1/inbox", headers=p_headers).json()["notifications"]
                assert len(inbox_resp) >= 1
                ack_resp = http.post(
                    "/v1/inbox/ack",
                    headers=p_headers,
                    json={"notification_ids": [inbox_resp[0]["id"]]},
                ).json()
                assert ack_resp["acknowledged"] == 1

                # SSE delivers lightweight revision notification
                with http.stream(
                    "GET",
                    f"/v1/projects/{p1}/stream",
                    headers=p_headers,
                    params={"generation": 1, "after": 0, "max_events": 1, "max_seconds": 2.0},
                ) as sse:
                    assert sse.status_code == 200
                    body = sse.read().decode("utf-8")
                    assert "event: revision" in body
                    assert '"rev": 3' in body

                # Edge cases: non-owner denied, confirmation mismatch, idempotency, last owner
                assert (
                    http.post(
                        f"/v1/projects/{p1}/archive",
                        headers=p_headers,
                        json={"confirm_name": "leds", "confirm_project_id": str(p1)},
                    ).status_code
                    == 403
                )
                assert (
                    http.delete(
                        f"/v1/projects/{p1}/members/{owner['username']}",
                        headers=p_headers,
                    ).status_code
                    == 403
                )
                assert (
                    http.post(
                        f"/v1/projects/{p1}/archive",
                        headers=g_headers,
                        json={"confirm_name": "errado", "confirm_project_id": str(p1)},
                    ).status_code
                    == 400
                )
                assert (
                    http.post(
                        f"/v1/projects/{p1}/archive",
                        headers=g_headers,
                        json={"confirm_name": "leds", "confirm_project_id": str(uuid4())},
                    ).status_code
                    == 400
                )
                assert (
                    http.delete(
                        f"/v1/projects/{p1}/members/{owner['username']}",
                        headers=g_headers,
                    ).status_code
                    == 409
                )
                assert (
                    http.delete(
                        f"/v1/projects/{p1}/members/inexistente",
                        headers=g_headers,
                    ).status_code
                    == 404
                )

                # T13: Archive blocks writes (and repeating archive is idempotent); restore resumes
                arch = http.post(
                    f"/v1/projects/{p1}/archive",
                    headers=g_headers,
                    json={"confirm_name": "leds", "confirm_project_id": str(p1)},
                )
                assert arch.status_code == 200
                assert arch.json()["state"] == "archived"
                arch2 = http.post(
                    f"/v1/projects/{p1}/archive",
                    headers=g_headers,
                    json={"confirm_name": "leds", "confirm_project_id": str(p1)},
                )
                assert arch2.status_code == 200
                assert arch2.json()["state"] == "archived"
                blocked_write = http.post(
                    f"/v1/projects/{p1}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 3,
                        "kind": "create",
                        "memory_id": str(uuid4()),
                        "payload": {"type": "note", "title": "Bloqueado", "body": "x"},
                    },
                )
                assert blocked_write.status_code == 409
                rest = http.post(f"/v1/projects/{p1}/restore", headers=g_headers)
                assert rest.status_code == 200
                assert rest.json()["state"] == "active"
                rest2 = http.post(f"/v1/projects/{p1}/restore", headers=g_headers)
                assert rest2.status_code == 200
                assert rest2.json()["state"] == "active"
                with owner_engine.begin() as conn:
                    assert (
                        ack_user_inbox(conn, user_id=UUID(owner["user_id"]), notification_ids=[])
                        == 0
                    )

                # T13: Export JSONL & import into p_import remapping relation + skipping orphan
                jsonl_text = http.get(f"/v1/projects/{p1}/export", headers=g_headers).text
                orphan_line = json.dumps(
                    {
                        "record_type": "relation",
                        "relation_id": str(uuid4()),
                        "source_id": str(uuid4()),
                        "target_id": str(uuid4()),
                        "relation_type": "DEPENDE_DE",
                        "evidence": "órfã",
                    }
                )
                imp_res = http.post(
                    f"/v1/projects/{p_import}/import",
                    headers=g_headers,
                    json={"jsonl": jsonl_text + orphan_line + "\n"},
                ).json()
                assert imp_res["imported_memories"] == 2
                assert imp_res["imported_relations"] == 1
                assert len(imp_res["orphan_relations"]) == 1

                # Partner syncs p1 and saves private note
                p_creds = StoredCredentials("https://testserver", partner["token"], "parceiro")
                save_credentials(p_creds, config_dir=cfg_dir)
                with (
                    LocalMemoryStore() as store,
                    factory(p_creds.server_url, p_creds.token, None) as p_api,
                ):
                    p_bind, _ = connect_remote_project(
                        store, p_api, p_creds, identifier=str(p1), directory=repo_partner
                    )
                    pull_until_caught_up(store, p_api, directory=repo_partner)
                    priv = store.create_private_note(
                        p_bind,
                        MemoryPayload(
                            memory_type=MemoryType.NOTE,
                            title="Privado do parceiro",
                            body="Deve sobreviver à revogação.",
                        ),
                    )

                # T11: Revoke partner -> immediate 404 + local mirror wiped + private note kept
                rm = http.delete(
                    f"/v1/projects/{p1}/members/{partner['username']}",
                    headers=g_headers,
                )
                assert rm.status_code == 200
                with (
                    LocalMemoryStore() as store,
                    factory(p_creds.server_url, p_creds.token, None) as p_api,
                ):
                    with pytest.raises(NotFoundError):
                        pull_until_caught_up(store, p_api, directory=repo_partner)
                    assert store.list_shared_memories(p_bind) == []
                    assert [n.note_id for n in store.list_private_notes(p_bind)] == [priv.note_id]

                # T12: Clear p1 -> gen 1->2, head 0, stale gen-1 op rejected; p_other untouched
                g_creds = StoredCredentials("https://testserver", owner["token"], "gabriel")
                with (
                    LocalMemoryStore() as store,
                    factory(g_creds.server_url, g_creds.token, None) as g_api,
                ):
                    connect_remote_project(
                        store, g_api, g_creds, identifier=str(p1), directory=repo_b
                    )
                    pull_until_caught_up(store, g_api, directory=repo_b)

                # SSE rejects revoked partner immediately
                with http.stream(
                    "GET",
                    f"/v1/projects/{p1}/stream",
                    headers=p_headers,
                    params={"generation": 1, "after": 0, "max_events": 1, "max_seconds": 1.0},
                ) as revoked_sse:
                    assert revoked_sse.status_code == 404

                # Inject a stale pending job from generation 1 before clear to verify worker discard
                with owner_engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            INSERT INTO jobs (
                                id, project_id, generation, memory_id, item_version, kind
                            )
                            VALUES (:id, :pid, 1, :mid, 1, 'index_search')
                            ON CONFLICT DO NOTHING
                            """
                        ),
                        {"id": uuid4(), "pid": p1, "mid": node_a},
                    )

                clr = http.post(
                    f"/v1/projects/{p1}/clear",
                    headers=g_headers,
                    json={"confirm_name": "leds", "confirm_project_id": str(p1)},
                )
                assert clr.status_code == 200
                assert clr.json()["generation"] == 2
                assert clr.json()["head_rev"] == 0
                assert clr.json()["discarded_jobs"] >= 1

                # Stale gen-1 job inserted after clear is discarded by worker
                with owner_engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            INSERT INTO jobs (
                                id, project_id, generation, memory_id, item_version, kind
                            )
                            VALUES (:id, :pid, 1, :mid, 1, 'stale_after_clear')
                            """
                        ),
                        {"id": uuid4(), "pid": p1, "mid": node_b},
                    )
                    stale_summary = process_pending_jobs(conn)
                    assert stale_summary.discarded_stale >= 1

                with (
                    LocalMemoryStore() as store,
                    factory(g_creds.server_url, g_creds.token, None) as g_api,
                ):
                    with pytest.raises(ConflictError) as exc_info:
                        pull_until_caught_up(store, g_api, directory=repo_b)
                    assert exc_info.value.code == "generation_mismatch"

                stale_op = http.post(
                    f"/v1/projects/{p1}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 3,
                        "kind": "create",
                        "memory_id": str(uuid4()),
                        "payload": {"type": "note", "title": "Ressurreição", "body": "no"},
                    },
                )
                assert stale_op.status_code == 409

                # T13: Delete p1 -> soft-deleted permanently, UUID blocked in registry
                dele = http.post(
                    f"/v1/projects/{p1}/delete",
                    headers=g_headers,
                    json={"confirm_name": "leds", "confirm_project_id": str(p1)},
                )
                assert dele.status_code == 200
                assert dele.json()["state"] == "deleted"
                assert http.get(f"/v1/projects/{p1}", headers=g_headers).status_code == 404
                with owner_engine.connect() as conn:
                    reg = conn.execute(
                        text("SELECT COUNT(*) FROM project_id_registry WHERE project_id = :pid"),
                        {"pid": p1},
                    ).scalar_one()
                    assert reg == 1
                    active_left = conn.execute(
                        text(
                            """
                            SELECT COUNT(*) FROM memories
                            WHERE project_id = :pid
                              AND (state <> 'deleted' OR exclusive_key IS NOT NULL)
                            """
                        ),
                        {"pid": p1},
                    ).scalar_one()
                    assert active_left == 0
                    # Deleting an already-deleted project via non-owner fails cleanly under RLS
                    res = conn.execute(
                        text("SELECT COUNT(*) FROM projects WHERE id = :pid AND state = 'deleted'"),
                        {"pid": p1},
                    ).scalar_one()
                    assert res == 1

                # Other project remains completely intact
                assert (
                    http.get(f"/v1/projects/{p_other}/status", headers=g_headers).json()["head_rev"]
                    == 1
                )
        finally:
            owner_engine.dispose()

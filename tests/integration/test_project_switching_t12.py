"""PostgreSQL 17 integration tests for F10 project switching and two-terminal isolation (T12)."""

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
from mcpmemory.client.project_switch import switch_project
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import (
    connect_remote_project,
    prepare_share,
    publish_approved_share,
    pull_until_caught_up,
)
from mcpmemory.config import ServerSettings
from mcpmemory.domain.errors import ConflictError
from mcpmemory.domain.operations import MemoryPayload, MemoryType, OperationKind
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


def test_t12_switch_project_isolates_outbox_and_two_terminals(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    term_1 = tmp_path / "term1"
    term_2 = tmp_path / "term2"
    term_1.mkdir()
    term_2.mkdir()
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="ws", role="owner", capsys=capsys
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))

        with TestClient(app) as http:
            factory = _make_factory(http)
            g_headers = {"Authorization": f"Bearer {gabriel['token']}"}
            creds = StoredCredentials("https://testserver", gabriel["token"], "gabriel")
            save_credentials(creds, config_dir=cfg_dir)

            proj_a = UUID(
                http.post("/v1/projects", headers=g_headers, json={"slug": "proj-a"}).json()["id"]
            )
            proj_b = UUID(
                http.post("/v1/projects", headers=g_headers, json={"slug": "proj-b"}).json()["id"]
            )

            with (
                LocalMemoryStore() as store,
                factory(creds.server_url, creds.token, None) as api,
            ):
                # Terminal 1 connects to A; Terminal 2 connects to B simultaneously
                bind_a, _ = connect_remote_project(
                    store, api, creds, identifier=str(proj_a), directory=term_1
                )
                bind_b, _ = connect_remote_project(
                    store, api, creds, identifier=str(proj_b), directory=term_2
                )

                # Pending draft + approved outbox op on A
                note_a = store.create_private_note(
                    bind_a,
                    MemoryPayload(
                        memory_type=MemoryType.NOTE,
                        title="Somente Projeto A",
                        body="Nunca deve vazar para B.",
                    ),
                )
                store.get_or_create_approved_outbox(
                    bind_a,
                    source_note_id=note_a.note_id,
                    base_rev=0,
                    kind=OperationKind.CREATE,
                    memory_id=uuid4(),
                    expected_version=None,
                    payload=note_a.payload,
                    approval_digest="pending-a",
                )
                store.set_session_reviewed_rev(bind_a, "sess-term1", 0)

                # Publish item on Terminal 2 (Project B) — zero interference with Terminal 1 (A)
                note_b = store.create_private_note(
                    bind_b,
                    MemoryPayload(
                        memory_type=MemoryType.NOTE,
                        title="Somente Projeto B",
                        body="Fica isolado em B.",
                    ),
                )
                prev_b = prepare_share(store, note_id=note_b.note_id, directory=term_2)
                publish_approved_share(
                    store,
                    api,
                    note_id=note_b.note_id,
                    confirmed_digest=prev_b.approval_digest,
                    directory=term_2,
                )
                pull_until_caught_up(store, api, directory=term_2)

                # Switching Terminal 1 from A -> B fails while session is dirty
                with pytest.raises(ConflictError) as exc_info:
                    switch_project(
                        store,
                        api,
                        creds,
                        identifier=str(proj_b),
                        directory=term_1,
                        session_id="sess-term1",
                    )
                assert exc_info.value.code == "session_not_clean"

                # Switching Terminal 1 with a new clean session succeeds, preserving A's queue
                res = switch_project(
                    store,
                    api,
                    creds,
                    identifier=str(proj_b),
                    directory=term_1,
                    session_id="sess-term1",
                    new_session_id="sess-term1-b",
                )
                assert res.binding.project_id == proj_b
                assert res.preserved_previous_outbox_count == 1

            # Verify server Project B ONLY contains Project B's memory
            events_b = http.get(
                f"/v1/projects/{proj_b}/events",
                headers=g_headers,
                params={"generation": 1, "after": 0},
            ).json()["events"]
            assert [ev["payload"]["title"] for ev in events_b] == ["Somente Projeto B"]

            # Verify server Project A remains completely empty (rev 0)
            status_a = http.get(f"/v1/projects/{proj_a}/status", headers=g_headers).json()
            assert status_a["head_rev"] == 0

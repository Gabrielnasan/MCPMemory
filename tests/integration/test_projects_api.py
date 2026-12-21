"""Integration tests for token auth, /v1/projects API, admin CLI and CLI E2E flow."""

import io
import json
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as mem_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV
from mcpmemory.config import ServerSettings
from mcpmemory.server.admin_cli import main as admin_main
from mcpmemory.server.app import create_app
from tests.integration.conftest import DisposableDatabase, build_alembic_config

pytestmark = pytest.mark.postgres


def _bootstrap_user(
    owner_url: str,
    *,
    username: str,
    display_name: str,
    workspace: str | None = None,
    workspace_role: str = "owner",
    capsys: pytest.CaptureFixture[str],
) -> dict[str, str]:
    argv = [
        "--database-url",
        owner_url,
        "bootstrap-user",
        "--username",
        username,
        "--display-name",
        display_name,
        "--workspace-role",
        workspace_role,
        "--json",
    ]
    if workspace is not None:
        argv.extend(["--workspace", workspace])
    assert admin_main(argv) == 0
    return dict(json.loads(capsys.readouterr().out))


def test_identity_projects_members_and_token_lifecycle(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")

        alice = _bootstrap_user(
            db.owner_url,
            username="alice",
            display_name="Alice",
            workspace="team-a",
            workspace_role="owner",
            capsys=capsys,
        )
        carol = _bootstrap_user(
            db.owner_url,
            username="carol",
            display_name="Carol",
            workspace="team-a",
            workspace_role="reader",
            capsys=capsys,
        )
        bob = _bootstrap_user(
            db.owner_url,
            username="bob",
            display_name="Bob",
            workspace="team-b",
            workspace_role="owner",
            capsys=capsys,
        )

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with caplog.at_level(logging.INFO), TestClient(app) as client:
            # Missing / invalid auth header -> 401
            assert client.get("/v1/me").status_code == 401
            assert client.get("/v1/me", headers={"Authorization": "Basic abc"}).status_code == 401
            assert (
                client.get(
                    "/v1/me",
                    headers={"Authorization": "Bearer mem_pat_invalid_token_1234567890123456"},
                ).status_code
                == 401
            )

            alice_headers = {"Authorization": f"Bearer {alice['token']}"}
            carol_headers = {"Authorization": f"Bearer {carol['token']}"}
            bob_headers = {"Authorization": f"Bearer {bob['token']}"}

            # /v1/me returns authenticated identity and visible workspaces
            me_resp = client.get("/v1/me", headers=alice_headers)
            assert me_resp.status_code == 200
            me_body = me_resp.json()
            assert me_body["username"] == "alice"
            assert [w["slug"] for w in me_body["workspaces"]] == ["team-a"]

            # Reader cannot create project
            reader_create = client.post(
                "/v1/projects",
                headers=carol_headers,
                json={"slug": "blocked-proj"},
            )
            assert reader_create.status_code == 403

            # Owner creates project (server assigns UUID, generation=1, head_rev=0)
            create_resp = client.post(
                "/v1/projects",
                headers=alice_headers,
                json={"slug": "leds", "name": "LEDS"},
            )
            assert create_resp.status_code == 201
            project = create_resp.json()
            project_id = project["id"]
            assert project["slug"] == "leds"
            assert project["generation"] == 1
            assert project["head_rev"] == 0
            assert project["role"] == "owner"

            # Duplicate active slug in same workspace -> 409
            dup_resp = client.post(
                "/v1/projects",
                headers=alice_headers,
                json={"slug": "leds"},
            )
            assert dup_resp.status_code == 409
            assert dup_resp.json()["error"]["code"] == "project_exists"

            # Bob (other workspace) cannot list or fetch Alice's project
            assert client.get("/v1/projects", headers=bob_headers).json() == []
            assert client.get(f"/v1/projects/{project_id}", headers=bob_headers).status_code == 404

            # Alice adds Carol as collaborator, cannot demote herself (last owner)
            demote_self = client.put(
                f"/v1/projects/{project_id}/members/alice",
                headers=alice_headers,
                json={"role": "collaborator"},
            )
            assert demote_self.status_code == 409
            assert demote_self.json()["error"]["code"] == "last_owner"

            add_carol = client.put(
                f"/v1/projects/{project_id}/members/carol",
                headers=alice_headers,
                json={"role": "collaborator"},
            )
            assert add_carol.status_code == 200
            assert add_carol.json()["role"] == "collaborator"

            # Carol now sees the project and members list
            assert len(client.get("/v1/projects", headers=carol_headers).json()) == 1
            members_resp = client.get(
                f"/v1/projects/{project_id}/members",
                headers=carol_headers,
            )
            assert members_resp.status_code == 200
            assert [m["username"] for m in members_resp.json()] == ["alice", "carol"]

            # Carol (collaborator) cannot manage project members
            carol_promote = client.put(
                f"/v1/projects/{project_id}/members/carol",
                headers=carol_headers,
                json={"role": "owner"},
            )
            assert carol_promote.status_code == 403

            # Alice cannot add user from another workspace
            cross_ws = client.put(
                f"/v1/projects/{project_id}/members/bob",
                headers=alice_headers,
                json={"role": "reader"},
            )
            assert cross_ws.status_code == 404

            # Revoked token immediately fails with 401
            assert (
                admin_main(
                    [
                        "--database-url",
                        db.owner_url,
                        "revoke-token",
                        "--prefix",
                        carol["token_prefix"],
                    ]
                )
                == 0
            )
            assert client.get("/v1/me", headers=carol_headers).status_code == 401

            # Disabled user immediately fails with 401
            owner_engine = create_engine(db.owner_url)
            try:
                with owner_engine.begin() as conn:
                    conn.execute(
                        text("UPDATE users SET status = 'disabled' WHERE username = 'bob'")
                    )
            finally:
                owner_engine.dispose()
            assert client.get("/v1/me", headers=bob_headers).status_code == 401

            # Plaintext tokens must never appear in logs
            for secret in (alice["token"], carol["token"], bob["token"]):
                assert all(secret not in record.getMessage() for record in caplog.records)


def test_cli_end_to_end_login_and_projects_against_postgresql(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_dir = tmp_path / "memcfg"
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config_dir))

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        user = _bootstrap_user(
            db.owner_url,
            username="gabriel",
            display_name="Gabriel",
            workspace="leds-ws",
            workspace_role="owner",
            capsys=capsys,
        )

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with TestClient(app) as test_client:

            def factory(url: str, raw_token: str, ca_cert: str | None) -> MemoryApiClient:
                def forward(request: httpx.Request) -> httpx.Response:
                    fwd_headers = {"Authorization": request.headers["Authorization"]}
                    if "Content-Type" in request.headers:
                        fwd_headers["Content-Type"] = request.headers["Content-Type"]
                    resp = test_client.request(
                        request.method,
                        request.url.raw_path.decode("ascii"),
                        headers=fwd_headers,
                        content=request.content,
                    )
                    return httpx.Response(
                        status_code=resp.status_code,
                        headers=dict(resp.headers),
                        content=resp.content,
                    )

                return MemoryApiClient(
                    url,
                    raw_token,
                    ca_cert=ca_cert,
                    transport=httpx.MockTransport(forward),
                )

            monkeypatch.setattr("sys.stdin", io.StringIO(f"{user['token']}\n"))
            assert (
                mem_main(
                    ["login", "--server", "https://memoria.local", "--token-stdin"],
                    client_factory=factory,
                )
                == 0
            )
            assert (
                mem_main(
                    ["projects", "create", "leds", "--name", "LEDS Game"],
                    client_factory=factory,
                )
                == 0
            )
            # Exercise admin CLI issue-token (text and JSON), error paths and revoke failure
            capsys.readouterr()
            assert (
                admin_main(
                    [
                        "--database-url",
                        db.owner_url,
                        "issue-token",
                        "--username",
                        "gabriel",
                        "--label",
                        "ci-second",
                        "--expires-days",
                        "30",
                        "--json",
                    ]
                )
                == 0
            )
            second_token = json.loads(capsys.readouterr().out)
            assert second_token["username"] == "gabriel"

            assert (
                admin_main(
                    [
                        "--database-url",
                        db.owner_url,
                        "issue-token",
                        "--username",
                        "missing_user",
                        "--label",
                        "fail",
                    ]
                )
                == 2
            )
            assert (
                admin_main(
                    [
                        "--database-url",
                        db.owner_url,
                        "revoke-token",
                        "--prefix",
                        "mem_pat_notfound",
                    ]
                )
                == 1
            )
            capsys.readouterr()

            # Explicit workspace selection and multiple-workspace conflict
            second_ws_user = _bootstrap_user(
                db.owner_url,
                username="gabriel",
                display_name="Gabriel",
                workspace="other-ws",
                workspace_role="owner",
                capsys=capsys,
            )
            multi_headers = {"Authorization": f"Bearer {second_ws_user['token']}"}
            assert (
                test_client.post(
                    "/v1/projects",
                    headers=multi_headers,
                    json={"slug": "ambiguous"},
                ).status_code
                == 409
            )
            created_explicit = test_client.post(
                "/v1/projects",
                headers=multi_headers,
                json={"slug": "explicit-proj", "workspace_id": second_ws_user["workspace_id"]},
            )
            assert created_explicit.status_code == 201
            filtered_list = test_client.get(
                f"/v1/projects?workspace_id={second_ws_user['workspace_id']}",
                headers=multi_headers,
            )
            assert filtered_list.status_code == 200
            assert [p["slug"] for p in filtered_list.json()] == ["explicit-proj"]

            # Exercise CLI plain-text projects list output
            assert mem_main(["projects", "list"], client_factory=factory) == 0
            text_out = capsys.readouterr().out
            assert "leds (" in text_out
            assert "explicit-proj (" in text_out

            # Missing project returns 404
            assert (
                test_client.get(
                    "/v1/projects/018f0000-0000-7000-8000-00000000ffff",
                    headers=multi_headers,
                ).status_code
                == 404
            )

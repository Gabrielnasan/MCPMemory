"""PostgreSQL 17 integration tests for F07 (Claude & Codex hooks, skills, off invariant)."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient

from mcpmemory.adapters.hooks import handle_hook_event
from mcpmemory.adapters.installer import install_agent_integrations, uninstall_agent_integrations
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.guard import configure_optional_capture
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import connect_remote_project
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


def test_f07_end_to_end_claude_and_codex_with_postgres(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "leds-repo"
    workspace.mkdir()
    cfg_dir = tmp_path / "partner-cfg"
    data_dir = tmp_path / "partner-data"
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        partner = _bootstrap(
            db.owner_url,
            username="parceiro",
            workspace="leds-ws",
            role="collaborator",
            capsys=capsys,
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))

        with TestClient(app) as http:
            factory = _make_factory(http)
            gabriel_headers = {"Authorization": f"Bearer {gabriel['token']}"}
            proj_resp = http.post(
                "/v1/projects",
                headers=gabriel_headers,
                json={"slug": "leds-f07", "name": "LEDS F07"},
            )
            assert proj_resp.status_code == 201
            project_id = UUID(proj_resp.json()["id"])

            member_resp = http.put(
                f"/v1/projects/{project_id}/members/{partner['username']}",
                headers=gabriel_headers,
                json={"role": "collaborator"},
            )
            assert member_resp.status_code == 200

            # Partner installs both Claude Code & Codex integrations cleanly
            installed = install_agent_integrations(
                workspace_dir=workspace,
                agents="all",
                scope="project",
                home_dir=tmp_path / "home",
            )
            assert installed.support_level == "strict_hooks"
            assert (workspace / ".claude" / "skills" / "mem" / "SKILL.md").exists()
            assert (workspace / ".agents" / "skills" / "mem" / "SKILL.md").exists()

            # Connect partner workspace to project
            partner_creds = StoredCredentials(
                server_url="https://testserver",
                token=partner["token"],
                username=partner["username"],
            )
            save_credentials(partner_creds, config_dir=cfg_dir)
            with (
                LocalMemoryStore() as store,
                factory(partner_creds.server_url, partner_creds.token, None) as partner_api,
            ):
                connect_remote_project(
                    store,
                    partner_api,
                    partner_creds,
                    identifier=str(project_id),
                    directory=workspace,
                )

            # Gabriel publishes rev 1
            op_resp = http.post(
                f"/v1/projects/{project_id}/operations",
                headers=gabriel_headers,
                json={
                    "operation_id": str(uuid4()),
                    "generation": 1,
                    "base_rev": 0,
                    "kind": "create",
                    "memory_id": str(uuid4()),
                    "payload": {
                        "type": "note",
                        "title": "Sistema de arestas",
                        "body": "Contrato inicial das arestas.",
                        "components": ["arestas"],
                    },
                },
            )
            assert op_resp.status_code == 201

            # Partner enables `mem off` — MUST NOT bypass mandatory protection!
            with LocalMemoryStore() as store:
                configure_optional_capture(
                    store, pause=True, directory=workspace, session_id="claude-s1"
                )
                configure_optional_capture(
                    store, pause=True, directory=workspace, session_id="codex-s1"
                )

            # Both Claude Code & Codex block writes when behind head even after `mem off`
            for agent, sess, tool in (
                ("claude", "claude-s1", "Edit"),
                ("codex", "codex-s1", "apply_patch"),
            ):
                blocked = handle_hook_event(
                    "pre-tool-use",
                    agent=agent,
                    payload={"tool_name": tool, "tool_input": {}, "cwd": str(workspace)},
                    session_id=sess,
                    client_factory=factory,
                )
                assert blocked.exit_code == 2
                assert "stale_behind_head" in blocked.response["reason"]

            # SessionStart auto-pulls rev 1 without confirming `reviewed`
            start = handle_hook_event(
                "session-start",
                agent="claude",
                payload={"cwd": str(workspace), "session_id": "claude-s1"},
                client_factory=factory,
            )
            assert start.exit_code == 0
            assert "Sistema de arestas" in start.response["hookSpecificOutput"]["additionalContext"]

            # Claude session confirms rev 1 via UserPromptSubmit; Codex stays blocked (T08!)
            handle_hook_event(
                "user-prompt-submit",
                agent="claude",
                payload={
                    "cwd": str(workspace),
                    "session_id": "claude-s1",
                    "prompt": "confirmo revisão 1",
                },
                client_factory=factory,
            )
            claude_ok = handle_hook_event(
                "pre-tool-use",
                agent="claude",
                payload={"tool_name": "Edit", "tool_input": {}, "cwd": str(workspace)},
                session_id="claude-s1",
                client_factory=factory,
            )
            codex_still_blocked = handle_hook_event(
                "pre-tool-use",
                agent="codex",
                payload={"tool_name": "apply_patch", "tool_input": {}, "cwd": str(workspace)},
                session_id="codex-s1",
                client_factory=factory,
            )
            assert claude_ok.exit_code == 0
            assert codex_still_blocked.exit_code == 2
            assert "unreviewed_session" in codex_still_blocked.response["reason"]

            # Token leak blocked in prompt
            leak = handle_hook_event(
                "user-prompt-submit",
                agent="codex",
                payload={
                    "cwd": str(workspace),
                    "session_id": "codex-s1",
                    "prompt": f"login {partner['token']}",
                },
                client_factory=factory,
            )
            assert leak.exit_code == 2

            # Re-enable capture and verify Stop creates private draft only
            with LocalMemoryStore() as store:
                configure_optional_capture(
                    store, pause=False, directory=workspace, session_id="claude-s1"
                )
            stop_out = handle_hook_event(
                "stop",
                agent="claude",
                payload={
                    "cwd": str(workspace),
                    "session_id": "claude-s1",
                    "last_assistant_message": "Concluí ajustes locais.",
                },
            )
            assert stop_out.exit_code == 0
            assert (
                "rascunho privado" in stop_out.response["hookSpecificOutput"]["additionalContext"]
            )

            # Uninstall leaves workspace clean
            uninstall_agent_integrations(
                workspace_dir=workspace,
                agents="all",
                scope="project",
                home_dir=tmp_path / "home",
            )
            assert not (workspace / ".mcp.json").exists()
            assert not (workspace / ".codex" / "hooks.json").exists()

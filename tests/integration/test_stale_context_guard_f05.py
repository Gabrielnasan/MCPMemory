"""PostgreSQL 17 integration tests for F05 (T06, T08, T09, T16 and `mem off` invariant)."""

import json
import subprocess
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as mem_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import (
    connect_remote_project,
    prepare_share,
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


def _git_init(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"],  # noqa: S607
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)  # noqa: S607
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)  # noqa: S607
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)  # noqa: S607
    subprocess.run(
        ["git", "commit", "-m", "init"],  # noqa: S607
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_factory(
    test_client: TestClient,
    *,
    online_flag: list[bool] | None = None,
) -> Callable[[str, str, str | None], MemoryApiClient]:
    def factory(url: str, token: str, ca: str | None) -> MemoryApiClient:
        def forward(request: httpx.Request) -> httpx.Response:
            if online_flag is not None and not online_flag[0]:
                raise httpx.ConnectError("simulated network outage")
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


def test_f05_t08_two_sessions_t06_stale_head_t16_commits_and_off_invariant(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    repo = tmp_path / "repo"
    real_commit = _git_init(repo)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))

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
            with factory(g_creds.server_url, g_creds.token, None) as api:
                proj = tc.post(
                    "/v1/projects",
                    headers={"Authorization": f"Bearer {gabriel['token']}"},
                    json={"slug": "leds", "name": "LEDS"},
                ).json()
                pid = str(proj["id"])
                with LocalMemoryStore(data_dir / "memory.sqlite3") as store:
                    bind, _ = connect_remote_project(
                        store, api, g_creds, identifier=pid, directory=repo
                    )
                    # Publish rev 1 citing real local commit and rev 2 citing missing commit
                    n1 = store.create_private_note(
                        bind,
                        MemoryPayload(
                            memory_type=MemoryType.NOTE,
                            title="Commit integrado",
                            body="Referencia commit real.",
                            commit=real_commit,
                        ),
                    )
                    p1 = prepare_share(store, note_id=n1.note_id, directory=repo)
                    publish_approved_share(
                        store,
                        api,
                        note_id=n1.note_id,
                        confirmed_digest=p1.approval_digest,
                        directory=repo,
                    )
                    n2 = store.create_private_note(
                        bind,
                        MemoryPayload(
                            memory_type=MemoryType.NOTE,
                            title="Commit ausente",
                            body="Referencia commit indisponível.",
                            commit="deadbeef12345678",
                        ),
                    )
                    p2 = prepare_share(store, note_id=n2.note_id, directory=repo)
                    publish_approved_share(
                        store,
                        api,
                        note_id=n2.note_id,
                        confirmed_digest=p2.approval_digest,
                        directory=repo,
                    )

            # T08: terminal 1 syncs and confirms rev 2 -> ALLOWED (exit 0)
            assert (
                mem_main(
                    ["sync", "--dir", str(repo), "--session-id", "term-1", "--confirm", "2"],
                    client_factory=factory,
                )
                == 0
            )
            capsys.readouterr()
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "term-1", "--json"],
                    client_factory=factory,
                )
                == 0
            )
            chk1 = json.loads(capsys.readouterr().out)
            assert chk1["allowed"] is True
            # T16: missing commit warned explicitly, real commit NOT in warnings
            assert [w["commit_sha"] for w in chk1["commit_warnings"]] == ["deadbeef12345678"]
            assert chk1["commit_warnings"][0]["status"] == "missing"

            # T08: terminal 2 on SAME SQLite still BLOCKED (unreviewed_session)
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "term-2", "--json"],
                    client_factory=factory,
                )
                == 1
            )
            chk2 = json.loads(capsys.readouterr().out)
            assert chk2["code"] == "unreviewed_session"
            assert any("Commit ausente" in line for line in chk2["pending_updates"])

            # `mem off` on term-2 MUST NOT bypass unreviewed_session check
            assert mem_main(["off", "--dir", str(repo), "--session-id", "term-2"]) == 0
            capsys.readouterr()
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "term-2"],
                    client_factory=factory,
                )
                == 1
            )
            assert "BLOQUEADO (unreviewed_session)" in capsys.readouterr().out

            # Confirming term-2 unlocks term-2
            assert (
                mem_main(
                    ["sync", "--dir", str(repo), "--session-id", "term-2", "--confirm", "2"],
                    client_factory=factory,
                )
                == 0
            )
            capsys.readouterr()
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "term-2"],
                    client_factory=factory,
                )
                == 0
            )
            capsys.readouterr()

            # T06: rev 3 arrives on server -> term-1 (reviewed=2) immediately blocked
            tc.post(
                f"/v1/projects/{pid}/operations",
                headers={"Authorization": f"Bearer {gabriel['token']}"},
                json={
                    "operation_id": str(uuid.uuid4()),
                    "generation": 1,
                    "base_rev": 2,
                    "kind": "create",
                    "memory_id": str(uuid.uuid4()),
                    "expected_version": None,
                    "payload": {
                        "type": "note",
                        "title": "Revisão 3",
                        "body": "Avança head para 3.",
                        "components": [],
                    },
                },
            )
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "term-1", "--json"],
                    client_factory=factory,
                )
                == 1
            )
            assert json.loads(capsys.readouterr().out)["code"] == "stale_behind_head"


def test_f05_t09_offline_strict_block_exception_and_reconnect_reconciliation(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    online = [True]

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        g_creds = StoredCredentials("https://memoria.local", gabriel["token"], "gabriel")
        save_credentials(g_creds, config_dir=cfg_dir)

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with TestClient(app) as tc:
            factory = _make_factory(tc, online_flag=online)
            proj = tc.post(
                "/v1/projects",
                headers={"Authorization": f"Bearer {gabriel['token']}"},
                json={"slug": "leds", "name": "LEDS"},
            ).json()
            pid = str(proj["id"])
            with (
                LocalMemoryStore(data_dir / "memory.sqlite3") as store,
                factory(g_creds.server_url, g_creds.token, None) as api,
            ):
                connect_remote_project(store, api, g_creds, identifier=pid, directory=repo)
                pull_until_caught_up(store, api, directory=repo)

            assert (
                mem_main(
                    ["sync", "--dir", str(repo), "--session-id", "s1", "--confirm", "0"],
                    client_factory=factory,
                )
                == 0
            )
            capsys.readouterr()

            # Simulate network outage
            online[0] = False
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "s1", "--json"],
                    client_factory=factory,
                )
                == 1
            )
            assert json.loads(capsys.readouterr().out)["code"] == "server_unreachable"

            # Saving private draft works offline
            assert (
                mem_main(
                    [
                        "save",
                        "--dir",
                        str(repo),
                        "--title",
                        "Rascunho offline",
                        "--body",
                        "Salvo sem rede.",
                    ]
                )
                == 0
            )
            capsys.readouterr()

            # Explicit per-session offline exception allows work without pushing private drafts
            assert (
                mem_main(
                    [
                        "offline",
                        "enable",
                        "--dir",
                        str(repo),
                        "--session-id",
                        "s1",
                        "--reason",
                        "sem rede no laboratório",
                    ]
                )
                == 0
            )
            capsys.readouterr()
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "s1", "--json"],
                    client_factory=factory,
                )
                == 0
            )
            assert json.loads(capsys.readouterr().out)["code"] == "ok_offline_exception"

            # Reconnect: session MUST reconcile before strict write resumes
            online[0] = True
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "s1", "--json"],
                    client_factory=factory,
                )
                == 1
            )
            assert json.loads(capsys.readouterr().out)["code"] == "offline_reconciliation_required"

            # Sync + confirm reconciles and preserves local offline draft
            assert (
                mem_main(
                    ["sync", "--dir", str(repo), "--session-id", "s1", "--confirm", "0"],
                    client_factory=factory,
                )
                == 0
            )
            capsys.readouterr()
            assert (
                mem_main(
                    ["check", "--dir", str(repo), "--session-id", "s1", "--json"],
                    client_factory=factory,
                )
                == 0
            )
            assert json.loads(capsys.readouterr().out)["code"] == "ok"

            with LocalMemoryStore(data_dir / "memory.sqlite3") as store:
                binding = store.resolve_binding(repo)
                notes = store.list_private_notes(binding)
                assert [n.payload.title for n in notes] == ["Rascunho offline"]

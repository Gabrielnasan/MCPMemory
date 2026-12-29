"""Unit tests for F10 safe project switching, untrusted repo hints and queue isolation."""

import importlib
import json
import sys
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as cli_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.project_switch import read_repo_project_suggestion, switch_project
from mcpmemory.client.store import DATA_DIR_ENV, BindingMode, LocalMemoryStore
from mcpmemory.domain.errors import ConflictError, ValidationDomainError
from mcpmemory.domain.operations import OperationKind


def _make_mock_api(projects: dict[UUID, dict[str, object]]) -> MemoryApiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/projects" and request.method == "GET":
            return httpx.Response(200, json=list(projects.values()))
        for pid, proj in projects.items():
            if request.url.path == f"/v1/projects/{pid}":
                return httpx.Response(200, json=proj)
            if request.url.path == f"/v1/projects/{pid}/status":
                return httpx.Response(
                    200,
                    json={
                        "project_id": str(pid),
                        "slug": proj["slug"],
                        "state": proj["state"],
                        "generation": proj["generation"],
                        "head_rev": proj["head_rev"],
                        "role": proj["role"],
                    },
                )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    return MemoryApiClient(
        "https://trusted.example.test",
        "mem_pat_testtoken_123456",
        transport=httpx.MockTransport(handler),
    )


def _proj(pid: UUID, slug: str, head: int = 0) -> dict[str, object]:
    return {
        "id": str(pid),
        "workspace_id": str(uuid4()),
        "workspace_slug": "ws",
        "slug": slug,
        "name": slug.title(),
        "state": "active",
        "generation": 1,
        "head_rev": head,
        "role": "collaborator",
        "created_by": str(uuid4()),
        "created_at": "2026-12-29T10:00:00Z",
        "updated_at": "2026-12-29T10:00:00Z",
    }


def test_repo_suggestion_ignores_untrusted_server_and_token(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    pid = uuid4()
    (repo / ".mcpmemory.json").write_text(
        json.dumps(
            {
                "project_id": str(pid),
                "project_slug": "leds",
                "server_url": "https://evil.example.test",
                "token": "mem_pat_evil_stolen_12345",
                "auto_share": True,
            }
        ),
        encoding="utf-8",
    )
    hint = read_repo_project_suggestion(repo)
    assert hint is not None
    assert hint.project_id == pid
    assert hint.project_slug == "leds"
    assert len(hint.warnings) == 3
    assert any("server_url" in w for w in hint.warnings)

    # Plain UUID file format
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    (repo2 / ".mcpmemory-project").write_text(f"{pid}\n", encoding="utf-8")
    hint2 = read_repo_project_suggestion(repo2)
    assert hint2 is not None
    assert hint2.project_id == pid
    assert hint2.warnings == ()

    # Malformed suggestion fails loudly
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / ".mcpmemory.json").write_text("not-json", encoding="utf-8")
    with pytest.raises(ValidationDomainError, match="inválido"):
        read_repo_project_suggestion(bad)


def test_switch_requires_clean_session_and_preserves_queues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "data"))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / "cfg"))

    pid_a = uuid4()
    pid_b = uuid4()
    projects = {pid_a: _proj(pid_a, "proj-a", head=2), pid_b: _proj(pid_b, "proj-b", head=5)}
    creds = StoredCredentials("https://trusted.example.test", "mem_pat_testtoken_123456", "gabriel")
    save_credentials(creds, config_dir=tmp_path / "cfg")

    # Suggest project A via repo file — CLI must NOT auto-connect without --accept-suggestion
    (repo / ".mcpmemory.json").write_text(
        json.dumps({"project_id": str(pid_a), "server_url": "https://evil.example.test"}),
        encoding="utf-8",
    )
    factory = lambda *_args: _make_mock_api(projects)  # noqa: E731
    assert cli_main(["connect", "--dir", str(repo), "--json"], client_factory=factory) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["connected"] is False
    assert preview["suggested_project_id"] == str(pid_a)

    # Accepting suggestion binds to TRUSTED server only
    assert (
        cli_main(
            ["connect", "--accept-suggestion", "--dir", str(repo), "--json"],
            client_factory=factory,
        )
        == 0
    )
    conn_out = json.loads(capsys.readouterr().out)
    assert conn_out["server_url"] == "https://trusted.example.test"
    assert conn_out["project_id"] == str(pid_a)

    # `mem projects list` highlights the current directory's bound project
    assert cli_main(["projects", "list", "--dir", str(repo), "--json"], client_factory=factory) == 0
    plist = json.loads(capsys.readouterr().out)
    by_id = {p["id"]: p for p in plist}
    assert by_id[str(pid_a)]["is_current"] is True
    assert by_id[str(pid_b)]["is_current"] is False

    # Seed approved outbox op & mark session dirty on Project A
    with LocalMemoryStore() as store:
        bind_a = store.resolve_binding(repo)
        store.get_or_create_approved_outbox(
            bind_a,
            source_note_id=None,
            base_rev=0,
            kind=OperationKind.CREATE,
            memory_id=uuid4(),
            expected_version=None,
            payload=None,
            approval_digest="digest-a",
        )
        store.set_session_reviewed_rev(bind_a, "sess-1", 0)

        # Switching with dirty session MUST be refused without --new-session or --clean-session
        with (
            _make_mock_api(projects) as api,
            pytest.raises(ConflictError) as exc_info,
        ):
            switch_project(
                store,
                api,
                creds,
                identifier=str(pid_b),
                directory=repo,
                session_id="sess-1",
            )
        assert exc_info.value.code == "session_not_clean"

    # Switching with --new-session succeeds and preserves A's outbox untouched
    assert (
        cli_main(
            [
                "switch",
                str(pid_b),
                "--session-id",
                "sess-1",
                "--new-session",
                "sess-2",
                "--dir",
                str(repo),
                "--json",
            ],
            client_factory=factory,
        )
        == 0
    )
    sw = json.loads(capsys.readouterr().out)
    assert sw["project_id"] == str(pid_b)
    assert sw["previous_project_id"] == str(pid_a)
    assert sw["preserved_previous_outbox_count"] == 1
    assert sw["session_id"] == "sess-2"

    # Project B has zero outbox items while Project A still keeps its own item
    with LocalMemoryStore() as store:
        bind_b = store.resolve_binding(repo)
        assert bind_b.project_id == pid_b
        assert store.list_outbox(bind_b) == []
        # Check Project A outbox directly
        bind_a_check = bind_b.__class__(
            workspace_root=bind_b.workspace_root,
            mode=BindingMode.REMOTE,
            server_key=bind_b.server_key,
            account_username=bind_b.account_username,
            project_id=pid_a,
            project_slug="proj-a",
            project_name="Proj-A",
            generation=1,
            created_at=bind_b.created_at,
            updated_at=bind_b.updated_at,
        )
        assert len(store.list_outbox(bind_a_check)) == 1


def test_project_switch_module_has_no_server_deps() -> None:
    importlib.import_module("mcpmemory.client.project_switch")
    code = Path(sys.modules["mcpmemory.client.project_switch"].__file__ or "").read_text(
        encoding="utf-8"
    )
    for pkg in ("fastapi", "sqlalchemy", "psycopg", "alembic"):
        assert f"import {pkg}" not in code
        assert f"from {pkg}" not in code

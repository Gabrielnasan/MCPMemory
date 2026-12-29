"""Unit tests for F11 mirror revocation invalidation, JSONL helpers and SSE polling fallback."""

import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.store import BindingMode, LocalMemoryStore, SharedEventRecord
from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.domain.operations import MemoryPayload, MemoryType, OperationKind
from mcpmemory.server.repositories.portability import format_jsonl, parse_jsonl


def test_invalidate_revoked_mirror_wipes_shared_keeps_private_notes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with LocalMemoryStore(tmp_path / "local.sqlite3") as store:
        binding = store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="parceiro",
            project_id=uuid4(),
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        store.get_or_init_cursor(binding)
        store.apply_event_page(
            binding,
            [
                SharedEventRecord(
                    rev=1,
                    generation=1,
                    operation_id=uuid4(),
                    kind="create",
                    actor_id=uuid4(),
                    actor_username="gabriel",
                    memory_id=uuid4(),
                    item_version=1,
                    base_rev=0,
                    memory_type="note",
                    title="Item compartilhado",
                    body="Visível antes da revogação",
                    components=("arestas",),
                    task=None,
                    branch=None,
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-29T10:00:00Z",
                )
            ],
        )
        store.set_session_reviewed_rev(binding, "s1", 1)
        note = store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.NOTE,
                title="Nota privada",
                body="Sobrevive à revogação",
            ),
        )
        store.get_or_create_approved_outbox(
            binding,
            source_note_id=note.note_id,
            base_rev=1,
            kind=OperationKind.CREATE,
            memory_id=uuid4(),
            expected_version=None,
            payload=note.payload,
            approval_digest="d1",
        )

        store.invalidate_revoked_mirror(binding)

        assert store.list_shared_memories(binding) == []
        assert store.list_shared_events(binding) == []
        assert store.get_or_init_cursor(binding).applied_rev == 0
        assert store.get_session_reviewed_rev(binding, "s1") is None
        outbox = store.list_outbox(binding)
        assert len(outbox) == 1
        assert outbox[0].state.value == "quarantined"
        # Private note MUST survive revocation!
        kept = store.list_private_notes(binding)
        assert [n.note_id for n in kept] == [note.note_id]


def test_jsonl_format_and_parse_validation() -> None:
    raw = format_jsonl([{"record_type": "header", "schema_version": 1}, {"record_type": "memory"}])
    parsed = parse_jsonl(raw + "\n\n")
    assert len(parsed) == 2
    with pytest.raises(ValidationDomainError):
        parse_jsonl("{bad-json")
    with pytest.raises(ValidationDomainError):
        parse_jsonl('["not-an-object"]')


def test_sse_falls_back_cleanly_to_polling_on_stream_error() -> None:
    pid = uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stream"):
            raise httpx.ConnectError("sse blocked")
        if request.url.path.endswith("/status"):
            return httpx.Response(
                200,
                json={
                    "project_id": str(pid),
                    "slug": "leds",
                    "state": "active",
                    "generation": 1,
                    "head_rev": 3,
                    "role": "collaborator",
                },
            )
        return httpx.Response(404)

    with MemoryApiClient(
        "https://mem.test",
        "mem_pat_testtoken_123456",
        transport=httpx.MockTransport(handler),
    ) as client:
        mode, events = client.poll_or_stream_updates(pid, generation=1, after=1)
        assert mode == "polling_fallback"
        assert events == [
            {
                "event": "revision",
                "data": {"project_id": str(pid), "generation": 1, "rev": 3},
            }
        ]

    # Generation mismatch emitted as revoked during polling fallback
    def gen_mismatch_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stream"):
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(
            200,
            json={
                "project_id": str(pid),
                "slug": "leds",
                "state": "active",
                "generation": 2,
                "head_rev": 0,
                "role": "collaborator",
            },
        )

    with MemoryApiClient(
        "https://mem.test",
        "mem_pat_testtoken_123456",
        transport=httpx.MockTransport(gen_mismatch_handler),
    ) as client:
        mode, events = client.poll_or_stream_updates(pid, generation=1, after=0)
        assert mode == "polling_fallback"
        assert events[0]["event"] == "revoked"
        assert events[0]["data"]["reason"] == "generation_mismatch"
        assert json.loads(json.dumps(events))


def test_api_client_and_cli_lifecycle_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcpmemory.client.cli import main as cli_main
    from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
    from mcpmemory.client.store import DATA_DIR_ENV

    pid = uuid4()
    nid = uuid4()
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    save_credentials(
        StoredCredentials("https://mem.test", "mem_pat_testtoken_123456", "gabriel"),
        config_dir=cfg_dir,
    )

    project_row = {
        "id": str(pid),
        "workspace_id": str(uuid4()),
        "workspace_slug": "ws",
        "slug": "leds",
        "name": "LEDS",
        "state": "active",
        "generation": 1,
        "head_rev": 2,
        "role": "owner",
        "created_by": str(uuid4()),
        "created_at": "2026-12-29T10:00:00Z",
        "updated_at": "2026-12-29T10:00:00Z",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/projects":
            return httpx.Response(200, json=[project_row])
        if request.method == "DELETE" and path == f"/v1/projects/{pid}/members/alice":
            return httpx.Response(
                200,
                json={"project_id": str(pid), "removed_user_id": str(uuid4()), "username": "alice"},
            )
        if request.method == "POST" and path.endswith(
            ("/archive", "/restore", "/clear", "/delete")
        ):
            action = path.rsplit("/", 1)[-1]
            state = {
                "archive": "archived",
                "restore": "active",
                "clear": "active",
                "delete": "deleted",
            }[action]
            return httpx.Response(
                200,
                json={
                    "project_id": str(pid),
                    "slug": "leds",
                    "action": action,
                    "state": state,
                    "generation": 2 if action == "clear" else 1,
                    "head_rev": 0 if action == "clear" else 2,
                    "discarded_jobs": 0,
                    "purged_versions": 0,
                },
            )
        if request.method == "GET" and path == f"/v1/projects/{pid}/export":
            return httpx.Response(200, text='{"record_type":"header","schema_version":1}\n')
        if request.method == "POST" and path == f"/v1/projects/{pid}/import":
            return httpx.Response(
                200,
                json={
                    "imported_memories": 1,
                    "imported_relations": 0,
                    "orphan_relations": [],
                    "id_map": {},
                },
            )
        if request.method == "GET" and path == "/v1/inbox":
            return httpx.Response(200, json={"notifications": [{"id": str(nid), "rev": 2}]})
        if request.method == "POST" and path == "/v1/inbox/ack":
            return httpx.Response(200, json={"acknowledged": 1})
        if request.method == "GET" and path == f"/v1/projects/{pid}/stream":
            body = f'event: revision\ndata: {{"project_id":"{pid}","generation":1,"rev":2}}\n\n'
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        return httpx.Response(404)

    def factory(url: str, token: str, ca: str | None) -> MemoryApiClient:
        return MemoryApiClient(url, token, ca_cert=ca, transport=httpx.MockTransport(handler))

    with factory("https://mem.test", "mem_pat_testtoken_123456", None) as client:
        assert client.list_inbox(project_id=pid) == [{"id": str(nid), "rev": 2}]
        assert client.ack_inbox([nid]) == 1
        mode, evs = client.poll_or_stream_updates(pid, generation=1, after=0)
        assert mode == "sse"
        assert evs[0]["event"] == "revision"

    with LocalMemoryStore() as store:
        store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="gabriel",
            project_id=pid,
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )

    export_file = tmp_path / "export.jsonl"
    assert (
        cli_main(
            ["project", "remove-member", "leds", "alice"],
            client_factory=factory,
        )
        == 0
    )
    assert (
        cli_main(
            [
                "project",
                "archive",
                "leds",
                "--confirm-name",
                "leds",
                "--confirm-id",
                str(pid),
            ],
            client_factory=factory,
        )
        == 0
    )
    assert cli_main(["project", "restore", "leds"], client_factory=factory) == 0
    assert (
        cli_main(
            [
                "project",
                "clear",
                "leds",
                "--confirm-name",
                "leds",
                "--confirm-id",
                str(pid),
            ],
            client_factory=factory,
        )
        == 0
    )
    assert (
        cli_main(
            ["project", "export", "leds", "--output", str(export_file)],
            client_factory=factory,
        )
        == 0
    )
    assert export_file.exists()
    assert (
        cli_main(
            ["project", "import", "leds", "--input", str(export_file)],
            client_factory=factory,
        )
        == 0
    )
    assert (
        cli_main(
            [
                "project",
                "delete",
                "leds",
                "--confirm-name",
                "leds",
                "--confirm-id",
                str(pid),
            ],
            client_factory=factory,
        )
        == 0
    )
    assert (
        cli_main(
            ["watch", "--dir", str(repo), "--max-events", "1", "--max-seconds", "1"],
            client_factory=factory,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Membro removido" in out
    assert "Projeto restaurado" in out
    assert "Watch (sse)" in out

    # JSON output branches and watch invalidation on revoked SSE event
    assert (
        cli_main(
            [
                "project",
                "archive",
                "leds",
                "--confirm-name",
                "leds",
                "--confirm-id",
                str(pid),
                "--json",
            ],
            client_factory=factory,
        )
        == 0
    )
    assert cli_main(["project", "restore", "leds", "--json"], client_factory=factory) == 0
    assert (
        cli_main(
            ["project", "remove-member", "leds", "alice", "--json"],
            client_factory=factory,
        )
        == 0
    )
    assert (
        cli_main(
            ["project", "import", "leds", "--input", str(export_file), "--json"],
            client_factory=factory,
        )
        == 0
    )
    assert cli_main(["project", "export", "leds"], client_factory=factory) == 0

    def revoked_factory(url: str, token: str, ca: str | None) -> MemoryApiClient:
        def rev_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/stream"):
                body = f'event: revoked\ndata: {{"project_id":"{pid}","reason":"removed"}}\n\n'
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
            return httpx.Response(404)

        return MemoryApiClient(url, token, ca_cert=ca, transport=httpx.MockTransport(rev_handler))

    assert (
        cli_main(
            ["watch", "--dir", str(repo), "--max-events", "1", "--max-seconds", "1", "--json"],
            client_factory=revoked_factory,
        )
        == 0
    )
    assert '"event": "revoked"' in capsys.readouterr().out

    def empty_poll_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stream"):
            raise httpx.ConnectError("down")
        return httpx.Response(
            200,
            json={
                "project_id": str(pid),
                "slug": "leds",
                "state": "active",
                "generation": 1,
                "head_rev": 2,
                "role": "owner",
            },
        )

    with MemoryApiClient(
        "https://mem.test",
        "mem_pat_testtoken_123456",
        transport=httpx.MockTransport(empty_poll_handler),
    ) as client:
        mode, evs = client.poll_or_stream_updates(pid, generation=1, after=2)
        assert mode == "polling_fallback"
        assert evs == []

"""Unit tests for solo SQLite mode, share approval guards and T05 fault injection."""

import io
import json
import uuid
from pathlib import Path

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as mem_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore, OutboxState, SharedEventRecord
from mcpmemory.client.sync_service import (
    prepare_share,
    publish_approved_share,
    pull_until_caught_up,
)
from mcpmemory.domain.errors import ConflictError, ValidationDomainError


def _make_event_dict(
    *,
    rev: int,
    op_id: uuid.UUID,
    mem_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_username: str = "gabriel",
    title: str = "Arestas",
    body: str = "Implementei o sistema de arestas.",
    generation: int = 1,
    base_rev: int = 0,
) -> dict[str, object]:
    return {
        "rev": rev,
        "generation": generation,
        "operation_id": str(op_id),
        "kind": "create",
        "actor_id": str(actor_id),
        "actor_username": actor_username,
        "memory_id": str(mem_id),
        "item_version": 1,
        "base_rev": base_rev,
        "purged_at": None,
        "created_at": "2026-12-23T12:00:00+00:00",
        "payload": {
            "type": "handoff",
            "title": title,
            "body": body,
            "components": ["arestas"],
            "task": "LEDS-17",
            "branch": "feat/arestas",
            "commit": None,
        },
    }


def _configure_remote_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[Path, Path]:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    work_dir = tmp_path / "workspace"
    work_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    save_credentials(
        StoredCredentials(
            server_url="https://memoria.local",
            token="mem_pat_dummy_token_for_unit_test_123456",
            username="partner",
        ),
        config_dir=cfg_dir,
    )
    return data_dir, work_dir


def test_solo_local_mode_works_offline_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / "cfg"))
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "data"))
    work_dir = tmp_path / "my-solo-project"
    work_dir.mkdir()

    assert mem_main(["init", "--dir", str(work_dir), "--json"]) == 0
    init_data = json.loads(capsys.readouterr().out)
    assert init_data["mode"] == "local"
    assert init_data["project_slug"] == "my-solo-project"

    assert (
        mem_main(
            [
                "save",
                "--dir",
                str(work_dir),
                "--title",
                "Nota local",
                "--body",
                "Primeiro rascunho offline.",
                "--component",
                "core",
                "--json",
            ]
        )
        == 0
    )
    note = json.loads(capsys.readouterr().out)
    note_id = note["note_id"]

    assert (
        mem_main(
            [
                "handoff",
                "--dir",
                str(work_dir),
                "--title",
                "Handoff local",
                "--body",
                "Próximo passo offline.",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert mem_main(["private", "list", "--dir", str(work_dir), "--json"]) == 0
    notes = json.loads(capsys.readouterr().out)
    assert len(notes) == 2

    assert (
        mem_main(
            [
                "private",
                "edit",
                note_id,
                "--dir",
                str(work_dir),
                "--body",
                "Texto editado offline.",
                "--json",
            ]
        )
        == 0
    )
    edited = json.loads(capsys.readouterr().out)
    assert edited["payload"]["body"] == "Texto editado offline."

    assert mem_main(["status", "--dir", str(work_dir), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["mode"] == "local"
    assert status["private_notes_count"] == 2
    assert status["edit_ready"] is True

    assert mem_main(["history", "--dir", str(work_dir)]) == 0
    assert "Nenhum evento compartilhado" in capsys.readouterr().out

    assert mem_main(["help"]) == 0
    assert "usage: mem" in capsys.readouterr().out

    # Sharing on a local-only project fails cleanly without any network call
    assert mem_main(["share", note_id, "--dir", str(work_dir), "--preview"]) == 1
    assert "modo local individual" in capsys.readouterr().err


def test_t05_gap_duplicate_and_crash_between_pages(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir, work_dir = _configure_remote_env(monkeypatch, tmp_path)
    project_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    op1, mem1 = uuid.uuid4(), uuid.uuid4()
    op2, mem2 = uuid.uuid4(), uuid.uuid4()
    ev1 = _make_event_dict(rev=1, op_id=op1, mem_id=mem1, actor_id=actor_id, title="Item 1")
    ev2 = _make_event_dict(rev=2, op_id=op2, mem_id=mem2, actor_id=actor_id, title="Item 2")
    db_file = data_dir / "memory.sqlite3"

    # Connect project via store directly
    with LocalMemoryStore(db_file) as store:
        from mcpmemory.client.store import BindingMode

        binding = store.save_binding(
            workspace_root=work_dir,
            mode=BindingMode.REMOTE,
            server_key="https://memoria.local",
            account_username="partner",
            project_id=project_id,
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )

        # 1) Out-of-order gap: receive rev=2 before rev=1 -> rejected, applied remains 0
        def gap_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "project_id": str(project_id),
                        "slug": "leds",
                        "state": "active",
                        "generation": 1,
                        "head_rev": 2,
                        "role": "collaborator",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "project_id": str(project_id),
                    "generation": 1,
                    "after": 0,
                    "until": 2,
                    "next_after": 2,
                    "has_more": False,
                    "events": [ev2],
                },
            )

        with MemoryApiClient(
            "https://memoria.local",
            "tok",
            transport=httpx.MockTransport(gap_handler),
        ) as gap_client:
            with pytest.raises(ConflictError) as exc_info:
                pull_until_caught_up(store, gap_client, directory=work_dir, page_limit=1)
            assert exc_info.value.code == "event_gap_detected"
        assert store.get_or_init_cursor(binding).applied_rev == 0
        assert store.list_shared_events(binding) == []

        # 2) Crash between page 1 (rev=1) and page 2 (rev=2)
        call_count = 0

        def crash_after_page1(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            if request.url.path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "project_id": str(project_id),
                        "slug": "leds",
                        "state": "active",
                        "generation": 1,
                        "head_rev": 2,
                        "role": "collaborator",
                    },
                )
            call_count += 1
            if call_count == 1:
                return httpx.Response(
                    200,
                    json={
                        "project_id": str(project_id),
                        "generation": 1,
                        "after": 0,
                        "until": 2,
                        "next_after": 1,
                        "has_more": True,
                        "events": [ev1],
                    },
                )
            raise httpx.ReadTimeout("simulated drop between pages")

        with (
            MemoryApiClient(
                "https://memoria.local",
                "tok",
                transport=httpx.MockTransport(crash_after_page1),
            ) as crash_client,
            pytest.raises(Exception, match="Falha ao conectar"),
        ):
            pull_until_caught_up(store, crash_client, directory=work_dir, page_limit=1)
        assert store.get_or_init_cursor(binding).applied_rev == 1

    # 3) Reopen fresh SQLite store, replay identical rev=1 (ignored) and fetch rev=2
    with LocalMemoryStore(db_file) as reopened:
        binding = reopened.resolve_binding(work_dir)
        ev1_record = SharedEventRecord(
            rev=1,
            generation=1,
            operation_id=op1,
            kind="create",
            actor_id=actor_id,
            actor_username="gabriel",
            memory_id=mem1,
            item_version=1,
            base_rev=0,
            memory_type="handoff",
            title="Item 1",
            body="Implementei o sistema de arestas.",
            components=("arestas",),
            task="LEDS-17",
            branch="feat/arestas",
            commit=None,
            purged_at=None,
            created_at="2026-12-23T12:00:00+00:00",
        )
        applied, added = reopened.apply_event_page(binding, [ev1_record])
        assert applied == 1
        assert added == []

        # Divergent duplicate at rev=1 must fail and roll back
        divergent = SharedEventRecord(
            rev=1,
            generation=1,
            operation_id=uuid.uuid4(),
            kind="create",
            actor_id=actor_id,
            actor_username="gabriel",
            memory_id=mem1,
            item_version=1,
            base_rev=0,
            memory_type="handoff",
            title="DIVERGENTE",
            body="Texto adulterado.",
            components=("arestas",),
            task="LEDS-17",
            branch="feat/arestas",
            commit=None,
            purged_at=None,
            created_at="2026-12-23T12:00:00+00:00",
        )
        with pytest.raises(ConflictError) as div_exc:
            reopened.apply_event_page(binding, [divergent])
        assert div_exc.value.code == "divergent_duplicate_event"
        assert reopened.get_or_init_cursor(binding).applied_rev == 1

        def resume_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "project_id": str(project_id),
                        "slug": "leds",
                        "state": "active",
                        "generation": 1,
                        "head_rev": 2,
                        "role": "collaborator",
                    },
                )
            assert request.url.params["after"] == "1"
            return httpx.Response(
                200,
                json={
                    "project_id": str(project_id),
                    "generation": 1,
                    "after": 1,
                    "until": 2,
                    "next_after": 2,
                    "has_more": False,
                    "events": [ev2],
                },
            )

        with MemoryApiClient(
            "https://memoria.local",
            "tok",
            transport=httpx.MockTransport(resume_handler),
        ) as resume_client:
            result = pull_until_caught_up(reopened, resume_client, directory=work_dir, page_limit=1)
        assert result.applied_before == 1
        assert result.applied_after == 2
        assert len(reopened.list_shared_memories(binding)) == 2


def test_share_approval_digest_invalidation_secret_block_and_timeout_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir, work_dir = _configure_remote_env(monkeypatch, tmp_path)
    project_id = uuid.uuid4()
    db_file = data_dir / "memory.sqlite3"

    with LocalMemoryStore(db_file) as store:
        from mcpmemory.client.store import BindingMode
        from mcpmemory.domain.operations import MemoryPayload, MemoryType

        binding = store.save_binding(
            workspace_root=work_dir,
            mode=BindingMode.REMOTE,
            server_key="https://memoria.local",
            account_username="partner",
            project_id=project_id,
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        note = store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.HANDOFF,
                title="Pilastras",
                body="Texto inicial sem segredos.",
                components=("pilastras",),
            ),
        )
        first_preview = prepare_share(store, note_id=note.note_id, directory=work_dir)
        store.update_private_note(
            binding,
            note.note_id,
            body="Texto alterado com mem_pat_fake1234567890abcd",
        )
        second_preview = prepare_share(store, note_id=note.note_id, directory=work_dir)
        assert first_preview.approval_digest != second_preview.approval_digest
        assert any(item.rule_id == "mcpmemory_pat" for item in second_preview.secret_findings)

        # Non-TTY without --confirm fails safely before any network call
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        assert mem_main(["share", str(note.note_id), "--dir", str(work_dir)]) == 1
        assert "confirmação humana" in capsys.readouterr().err

        # Old digest rejected and secret blocked unless overridden
        dummy_client = MemoryApiClient(
            "https://memoria.local",
            "tok",
            transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
        )
        try:
            with pytest.raises(ValidationDomainError) as bad_digest:
                publish_approved_share(
                    store,
                    dummy_client,
                    note_id=note.note_id,
                    confirmed_digest=first_preview.approval_digest,
                    directory=work_dir,
                )
            assert bad_digest.value.code == "invalid_approval_digest"

            with pytest.raises(ValidationDomainError) as secret_err:
                publish_approved_share(
                    store,
                    dummy_client,
                    note_id=note.note_id,
                    confirmed_digest=second_preview.approval_digest,
                    directory=work_dir,
                )
            assert secret_err.value.code == "secret_detected"
        finally:
            dummy_client.close()

        # Timeout retry reuses exact same operation_id and memory_id
        clean_note = store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.HANDOFF,
                title="Retry test",
                body="Sem segredos.",
                components=("retry",),
            ),
        )
        clean_preview = prepare_share(store, note_id=clean_note.note_id, directory=work_dir)
        seen_ops: list[tuple[str, str]] = []

        def flaky_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            seen_ops.append((payload["operation_id"], payload["memory_id"]))
            if len(seen_ops) == 1:
                raise httpx.ReadTimeout("network timeout after send")
            return httpx.Response(
                201,
                json={
                    "operation_id": payload["operation_id"],
                    "generation": 1,
                    "event_rev": 1,
                    "item_version": 1,
                    "head_at_commit": 1,
                    "previous_head": 0,
                    "behind_at_submit": False,
                    "sync_required": False,
                },
            )

        with MemoryApiClient(
            "https://memoria.local",
            "tok",
            transport=httpx.MockTransport(flaky_handler),
        ) as flaky_client:
            with pytest.raises(Exception, match="Falha ao conectar"):
                publish_approved_share(
                    store,
                    flaky_client,
                    note_id=clean_note.note_id,
                    confirmed_digest=clean_preview.approval_digest,
                    directory=work_dir,
                )
            outbox_after_timeout = store.list_outbox(binding, states=[OutboxState.APPROVED])
            assert len(outbox_after_timeout) == 1

            result = publish_approved_share(
                store,
                flaky_client,
                note_id=clean_note.note_id,
                confirmed_digest=clean_preview.approval_digest,
                directory=work_dir,
            )
        assert len(seen_ops) == 2
        assert seen_ops[0] == seen_ops[1]
        assert result.event_rev == 1
        assert result.applied_rev == 0
        assert store.get_or_init_cursor(binding).applied_rev == 0


def test_cli_remote_workflow_connect_share_pull_sync_history_and_members(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _data_dir, work_dir = _configure_remote_env(monkeypatch, tmp_path)
    project_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    events_store: list[dict[str, object]] = []
    members_store: list[dict[str, object]] = [
        {
            "project_id": str(project_id),
            "user_id": str(actor_id),
            "username": "gabriel",
            "display_name": "Gabriel",
            "role": "owner",
            "created_at": "2026-12-23T12:00:00+00:00",
        }
    ]
    project_dict: dict[str, object] = {
        "id": str(project_id),
        "workspace_id": str(uuid.uuid4()),
        "workspace_slug": "leds-ws",
        "slug": "leds",
        "name": "Projeto LEDS",
        "state": "active",
        "generation": 1,
        "head_rev": 0,
        "role": "owner",
        "created_by": str(actor_id),
        "created_at": "2026-12-23T12:00:00+00:00",
        "updated_at": "2026-12-23T12:00:00+00:00",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/projects":
            return httpx.Response(200, json=[project_dict])
        if request.method == "GET" and path == f"/v1/projects/{project_id}":
            return httpx.Response(200, json=project_dict)
        if request.method == "GET" and path == f"/v1/projects/{project_id}/members":
            return httpx.Response(200, json=members_store)
        if request.method == "PUT" and path.startswith(f"/v1/projects/{project_id}/members/"):
            username = path.rsplit("/", 1)[-1]
            body = json.loads(request.content.decode("utf-8"))
            member = {
                "project_id": str(project_id),
                "user_id": str(uuid.uuid4()),
                "username": username,
                "display_name": username.title(),
                "role": body["role"],
                "created_at": "2026-12-23T12:00:00+00:00",
            }
            members_store.append(member)
            return httpx.Response(200, json=member)
        if request.method == "GET" and path == f"/v1/projects/{project_id}/status":
            return httpx.Response(
                200,
                json={
                    "project_id": str(project_id),
                    "slug": "leds",
                    "state": "active",
                    "generation": 1,
                    "head_rev": len(events_store),
                    "role": "owner",
                },
            )
        if request.method == "POST" and path == f"/v1/projects/{project_id}/operations":
            body = json.loads(request.content.decode("utf-8"))
            new_rev = len(events_store) + 1
            events_store.append(
                {
                    "rev": new_rev,
                    "generation": 1,
                    "operation_id": body["operation_id"],
                    "kind": body["kind"],
                    "actor_id": str(actor_id),
                    "actor_username": "partner",
                    "memory_id": body["memory_id"],
                    "item_version": 1,
                    "base_rev": body["base_rev"],
                    "purged_at": None,
                    "created_at": "2026-12-23T12:00:00+00:00",
                    "payload": body["payload"],
                }
            )
            return httpx.Response(
                201,
                json={
                    "operation_id": body["operation_id"],
                    "generation": 1,
                    "event_rev": new_rev,
                    "item_version": 1,
                    "head_at_commit": new_rev,
                    "previous_head": new_rev - 1,
                    "behind_at_submit": body["base_rev"] < new_rev - 1,
                    "sync_required": body["base_rev"] < new_rev - 1,
                },
            )
        if request.method == "GET" and path == f"/v1/projects/{project_id}/events":
            after = int(request.url.params["after"])
            until = int(request.url.params.get("until", str(len(events_store))))
            sliced = [ev for ev in events_store if after < int(ev["rev"]) <= until]  # type: ignore[call-overload]
            return httpx.Response(
                200,
                json={
                    "project_id": str(project_id),
                    "generation": 1,
                    "after": after,
                    "until": until,
                    "next_after": int(sliced[-1]["rev"]) if sliced else after,  # type: ignore[call-overload]
                    "has_more": False,
                    "events": sliced,
                },
            )
        return httpx.Response(404)

    def factory(server_url: str, token: str, ca_cert: str | None) -> MemoryApiClient:
        return MemoryApiClient(
            server_url,
            token,
            ca_cert=ca_cert,
            transport=httpx.MockTransport(handler),
        )

    assert (
        mem_main(
            ["projects", "add-member", "leds", "partner", "--role", "collaborator"],
            client_factory=factory,
        )
        == 0
    )
    assert "Membro atualizado" in capsys.readouterr().out
    assert mem_main(["projects", "members", "leds"], client_factory=factory) == 0
    assert "partner" in capsys.readouterr().out
    assert mem_main(["projects", "members", "leds", "--json"], client_factory=factory) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2

    # Connect by slug (both text and json)
    assert mem_main(["connect", "leds", "--dir", str(work_dir)], client_factory=factory) == 0
    assert "vinculado a leds" in capsys.readouterr().out
    assert (
        mem_main(["connect", "leds", "--dir", str(work_dir), "--json"], client_factory=factory) == 0
    )
    assert json.loads(capsys.readouterr().out)["project_slug"] == "leds"

    # Save, show and share preview/confirm
    assert (
        mem_main(
            [
                "save",
                "--dir",
                str(work_dir),
                "--title",
                "Pilastras",
                "--body",
                "Encaixe implementado.",
                "--component",
                "pilastras",
                "--task",
                "LEDS-18",
                "--json",
            ]
        )
        == 0
    )
    note_id = json.loads(capsys.readouterr().out)["note_id"]

    assert mem_main(["private", "show", note_id, "--dir", str(work_dir)]) == 0
    assert "Pilastras" in capsys.readouterr().out
    assert mem_main(["private", "show", note_id, "--dir", str(work_dir), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["note_id"] == note_id

    assert (
        mem_main(["share", note_id, "--dir", str(work_dir), "--preview"], client_factory=factory)
        == 0
    )
    preview_text = capsys.readouterr().out
    assert "Prévia de compartilhamento" in preview_text

    assert (
        mem_main(
            ["share", note_id, "--dir", str(work_dir), "--preview", "--json"],
            client_factory=factory,
        )
        == 0
    )
    digest = json.loads(capsys.readouterr().out)["approval_digest"]

    assert (
        mem_main(
            ["share", note_id, "--dir", str(work_dir), "--confirm", digest],
            client_factory=factory,
        )
        == 0
    )
    assert "publicado na revisão 1" in capsys.readouterr().out

    # Status BEFORE pull shows published_pending_sync
    assert mem_main(["status", "--dir", str(work_dir)], client_factory=factory) == 0
    assert "publicado, aguardando atualização" in capsys.readouterr().out

    # Pull (both text and json)
    assert mem_main(["pull", "--dir", str(work_dir)], client_factory=factory) == 0
    assert "applied=1" in capsys.readouterr().out
    assert (
        mem_main(
            ["pull", "--dir", str(work_dir), "--single-cycle", "--json"], client_factory=factory
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["applied_after"] == 1

    # Sync with confirmation (text and json)
    assert mem_main(["sync", "--dir", str(work_dir), "--confirm", "1"], client_factory=factory) == 0
    assert "Edição liberada" in capsys.readouterr().out
    assert (
        mem_main(
            ["sync", "--dir", str(work_dir), "--confirm", "1", "--json"], client_factory=factory
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["edit_ready"] is True

    # History (text and json)
    assert mem_main(["history", "--dir", str(work_dir)]) == 0
    assert "Pilastras" in capsys.readouterr().out
    assert mem_main(["history", "--dir", str(work_dir), "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1

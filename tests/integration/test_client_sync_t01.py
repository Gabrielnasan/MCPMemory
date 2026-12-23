"""End-to-end PostgreSQL + two independent SQLite tests for F03 (T01, T06, T10, T14)."""

import json
import logging
import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import StoredCredentials
from mcpmemory.client.store import LocalMemoryStore, OutboxState
from mcpmemory.client.sync_service import (
    build_review_summary,
    confirm_review,
    connect_remote_project,
    get_status_snapshot,
    prepare_share,
    publish_approved_share,
    pull_cycle,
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


def _make_api_client(
    test_client: TestClient,
    creds: StoredCredentials,
) -> MemoryApiClient:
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
        creds.server_url,
        creds.token,
        transport=httpx.MockTransport(forward),
    )


def _seed_project_to_rev_40(
    test_client: TestClient,
    gabriel_creds: StoredCredentials,
    partner_username: str,
) -> str:
    g_headers = {"Authorization": f"Bearer {gabriel_creds.token}"}
    proj = test_client.post(
        "/v1/projects",
        headers=g_headers,
        json={"slug": "leds", "name": "LEDS"},
    )
    assert proj.status_code == 201
    project_id = str(proj.json()["id"])

    member_resp = test_client.put(
        f"/v1/projects/{project_id}/members/{partner_username}",
        headers=g_headers,
        json={"role": "collaborator"},
    )
    assert member_resp.status_code == 200

    for rev in range(1, 41):
        resp = test_client.post(
            f"/v1/projects/{project_id}/operations",
            headers=g_headers,
            json={
                "operation_id": str(uuid.uuid4()),
                "generation": 1,
                "base_rev": rev - 1,
                "kind": "create",
                "memory_id": str(uuid.uuid4()),
                "expected_version": None,
                "payload": {
                    "type": "note",
                    "title": f"Base {rev}",
                    "body": f"Estado inicial {rev}.",
                    "components": ["base"],
                    "task": None,
                    "branch": None,
                    "commit": None,
                },
            },
        )
        assert resp.status_code == 201
        assert resp.json()["event_rev"] == rev
    return project_id


@pytest.mark.parametrize("order", ["gabriel_first", "partner_first", "concurrent_barrier"])
def test_t01_full_e2e_two_sqlite_clients_and_postgres(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    order: str,
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        partner = _bootstrap(
            db.owner_url,
            username="partner",
            workspace="leds-ws",
            role="collaborator",
            capsys=capsys,
        )
        g_creds = StoredCredentials(
            server_url="https://memoria.local",
            token=gabriel["token"],
            username="gabriel",
        )
        p_creds = StoredCredentials(
            server_url="https://memoria.local",
            token=partner["token"],
            username="partner",
        )

        g_work = tmp_path / "gabriel_ws"
        p_work = tmp_path / "partner_ws"
        g_work.mkdir()
        p_work.mkdir()

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with (
            TestClient(app) as tc,
            LocalMemoryStore(tmp_path / "gabriel.sqlite3") as g_store,
            LocalMemoryStore(tmp_path / "partner.sqlite3") as p_store,
            _make_api_client(tc, g_creds) as g_api,
            _make_api_client(tc, p_creds) as p_api,
        ):
            project_id = _seed_project_to_rev_40(tc, g_creds, "partner")

            # Step 1: Both connect and sync to rev 40
            g_bind, _ = connect_remote_project(
                g_store, g_api, g_creds, identifier=project_id, directory=g_work
            )
            p_bind, _ = connect_remote_project(
                p_store, p_api, p_creds, identifier=project_id, directory=p_work
            )
            assert pull_until_caught_up(g_store, g_api, directory=g_work).applied_after == 40
            assert pull_until_caught_up(p_store, p_api, directory=p_work).applied_after == 40
            assert confirm_review(
                g_store, g_api, confirmed_rev=40, directory=g_work, session_id="g-s1"
            ).edit_ready
            assert confirm_review(
                p_store, p_api, confirmed_rev=40, directory=p_work, session_id="p-s1"
            ).edit_ready

            # Drafts A and B created locally on base_rev=40
            note_a = g_store.create_private_note(
                g_bind,
                MemoryPayload(
                    memory_type=MemoryType.HANDOFF,
                    title="Sistema de arestas",
                    body="Implementei o sistema de arestas.",
                    components=("arestas",),
                    task="LEDS-17",
                ),
            )
            note_b = p_store.create_private_note(
                p_bind,
                MemoryPayload(
                    memory_type=MemoryType.HANDOFF,
                    title="Sistema de pilastras",
                    body="Implementei o sistema de pilastras.",
                    components=("pilastras",),
                    task="LEDS-18",
                ),
            )
            prev_a = prepare_share(g_store, note_id=note_a.note_id, directory=g_work)
            prev_b = prepare_share(p_store, note_id=note_b.note_id, directory=p_work)

            # Steps 2-4: Publish A and B WITHOUT downloading
            if order == "gabriel_first":
                res_a = publish_approved_share(
                    g_store,
                    g_api,
                    note_id=note_a.note_id,
                    confirmed_digest=prev_a.approval_digest,
                    directory=g_work,
                )
                res_b = publish_approved_share(
                    p_store,
                    p_api,
                    note_id=note_b.note_id,
                    confirmed_digest=prev_b.approval_digest,
                    directory=p_work,
                )
                assert res_a.event_rev == 41
                assert res_b.event_rev == 42
                assert res_b.behind_at_submit is True
                assert res_b.sync_required is True
            elif order == "partner_first":
                res_b = publish_approved_share(
                    p_store,
                    p_api,
                    note_id=note_b.note_id,
                    confirmed_digest=prev_b.approval_digest,
                    directory=p_work,
                )
                res_a = publish_approved_share(
                    g_store,
                    g_api,
                    note_id=note_a.note_id,
                    confirmed_digest=prev_a.approval_digest,
                    directory=g_work,
                )
                assert res_b.event_rev == 41
                assert res_a.event_rev == 42
                assert res_a.behind_at_submit is True
                assert res_a.sync_required is True
            else:
                barrier = threading.Barrier(2)
                results: dict[str, tuple[int, bool]] = {}
                errors: list[BaseException] = []

                def worker(
                    label: str,
                    creds: StoredCredentials,
                    op_body: dict[str, object],
                ) -> None:
                    try:
                        with TestClient(app) as w_tc, _make_api_client(w_tc, creds) as w_api:
                            barrier.wait(timeout=5)
                            receipt = w_api.submit_operation(uuid.UUID(project_id), op_body)
                        results[label] = (
                            int(receipt["event_rev"]),
                            bool(receipt["behind_at_submit"]),
                        )
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                op_a = g_store.get_or_create_approved_outbox(
                    g_bind,
                    source_note_id=note_a.note_id,
                    base_rev=40,
                    payload=prev_a.payload,
                    approval_digest=prev_a.approval_digest,
                )
                op_b = p_store.get_or_create_approved_outbox(
                    p_bind,
                    source_note_id=note_b.note_id,
                    base_rev=40,
                    payload=prev_b.payload,
                    approval_digest=prev_b.approval_digest,
                )
                assert op_a.payload is not None
                assert op_b.payload is not None
                body_a = {
                    "operation_id": str(op_a.operation_id),
                    "generation": 1,
                    "base_rev": 40,
                    "kind": "create",
                    "memory_id": str(op_a.memory_id),
                    "expected_version": None,
                    "payload": op_a.payload.to_canonical_dict(),
                }
                body_b = {
                    "operation_id": str(op_b.operation_id),
                    "generation": 1,
                    "base_rev": 40,
                    "kind": "create",
                    "memory_id": str(op_b.memory_id),
                    "expected_version": None,
                    "payload": op_b.payload.to_canonical_dict(),
                }
                t1 = threading.Thread(target=worker, args=("a", g_creds, body_a))
                t2 = threading.Thread(target=worker, args=("b", p_creds, body_b))
                t1.start()
                t2.start()
                t1.join(timeout=10)
                t2.join(timeout=10)
                assert not errors
                assert {results["a"][0], results["b"][0]} == {41, 42}
                assert sorted([results["a"][1], results["b"][1]]) == [False, True]
                g_store.record_publication_receipt(
                    g_bind,
                    operation_id=op_a.operation_id,
                    receipt={
                        "operation_id": str(op_a.operation_id),
                        "event_rev": results["a"][0],
                        "head_at_commit": 42,
                    },
                )
                p_store.record_publication_receipt(
                    p_bind,
                    operation_id=op_b.operation_id,
                    receipt={
                        "operation_id": str(op_b.operation_id),
                        "event_rev": results["b"][0],
                        "head_at_commit": 42,
                    },
                )

            # Invariant before download: receipt NEVER advances applied_rev!
            assert g_store.get_or_init_cursor(g_bind).applied_rev == 40
            assert p_store.get_or_init_cursor(p_bind).applied_rev == 40
            p_status = get_status_snapshot(p_store, p_api, directory=p_work, session_id="p-s1")
            assert p_status.status_label == "publicado, aguardando atualização"
            assert p_status.applied_rev == 40
            assert p_status.server_head == 42

            # Step 5: Both download (40, 42] with limit=1 pagination
            g_pull = pull_until_caught_up(g_store, g_api, directory=g_work, page_limit=1)
            p_pull = pull_until_caught_up(p_store, p_api, directory=p_work, page_limit=1)
            assert g_pull.applied_after == 42
            assert p_pull.applied_after == 42
            assert g_pull.pages_fetched == 2
            assert p_pull.pages_fetched == 2

            # Outbox reconciled to synced by (operation_id, memory_id)
            assert p_store.list_outbox(p_bind, states=[OutboxState.PUBLISHED_PENDING_SYNC]) == []
            assert len(p_store.list_outbox(p_bind, states=[OutboxState.SYNCED])) == 1
            assert len(g_store.list_outbox(g_bind, states=[OutboxState.SYNCED])) == 1

            # Both A and B exist exactly once in BOTH SQLite databases
            g_titles = sorted(
                m.title or "" for m in g_store.list_shared_memories(g_bind) if m.event_rev > 40
            )
            p_titles = sorted(
                m.title or "" for m in p_store.list_shared_memories(p_bind) if m.event_rev > 40
            )
            assert g_titles == ["Sistema de arestas", "Sistema de pilastras"]
            assert p_titles == ["Sistema de arestas", "Sistema de pilastras"]

            # Step 6: Review summary detects concurrent additive work
            p_summary = build_review_summary(p_store, directory=p_work, session_id="p-s1")
            assert p_summary.concurrent_detected is True
            assert "gabriel" in p_summary.message
            assert "Sistema de arestas" in p_summary.message
            assert "Sistema de pilastras" in p_summary.message

            confirm_p1 = confirm_review(
                p_store, p_api, confirmed_rev=42, directory=p_work, session_id="p-s1"
            )
            assert confirm_p1.edit_ready is True

            # Second session on same SQLite still needs its own confirmation
            p_s2_status = get_status_snapshot(
                p_store, p_api, directory=p_work, session_id="terminal-2"
            )
            assert p_s2_status.reviewed_rev == 0 or p_s2_status.reviewed_rev is None
            assert p_s2_status.edit_ready is False


def test_t06_new_rev_43_arrives_during_download_bounded_to_42(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        partner = _bootstrap(
            db.owner_url,
            username="partner",
            workspace="leds-ws",
            role="collaborator",
            capsys=capsys,
        )
        g_creds = StoredCredentials("https://memoria.local", gabriel["token"], "gabriel")
        p_creds = StoredCredentials("https://memoria.local", partner["token"], "partner")
        g_work = tmp_path / "g"
        p_work = tmp_path / "p"
        g_work.mkdir()
        p_work.mkdir()

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with (
            TestClient(app) as tc,
            LocalMemoryStore(tmp_path / "g.sqlite3") as g_store,
            LocalMemoryStore(tmp_path / "p.sqlite3") as p_store,
            _make_api_client(tc, g_creds) as g_api,
            _make_api_client(tc, p_creds) as p_api,
        ):
            project_id = _seed_project_to_rev_40(tc, g_creds, "partner")
            g_bind, _ = connect_remote_project(
                g_store, g_api, g_creds, identifier=project_id, directory=g_work
            )
            connect_remote_project(p_store, p_api, p_creds, identifier=project_id, directory=p_work)
            assert pull_until_caught_up(g_store, g_api, directory=g_work).applied_after == 40
            assert pull_until_caught_up(p_store, p_api, directory=p_work).applied_after == 40

            for idx in (41, 42):
                n = g_store.create_private_note(
                    g_bind,
                    MemoryPayload(
                        memory_type=MemoryType.NOTE,
                        title=f"Mudança {idx}",
                        body=f"Corpo {idx}.",
                    ),
                )
                prev = prepare_share(g_store, note_id=n.note_id, directory=g_work)
                publish_approved_share(
                    g_store,
                    g_api,
                    note_id=n.note_id,
                    confirmed_digest=prev.approval_digest,
                    directory=g_work,
                )

            def publish_rev_43() -> None:
                n43 = g_store.create_private_note(
                    g_bind,
                    MemoryPayload(
                        memory_type=MemoryType.NOTE,
                        title="Mudança 43",
                        body="Chegou durante o download.",
                    ),
                )
                prev43 = prepare_share(g_store, note_id=n43.note_id, directory=g_work)
                publish_approved_share(
                    g_store,
                    g_api,
                    note_id=n43.note_id,
                    confirmed_digest=prev43.approval_digest,
                    directory=g_work,
                )

            # First cycle bounded to 42; rev 43 arrives before end-of-cycle recheck
            cycle1 = pull_cycle(p_store, p_api, directory=p_work, on_before_recheck=publish_rev_43)
            assert cycle1.applied_after == 42
            assert cycle1.server_head_after == 43
            assert cycle1.more_available is True

            # Confirming 42 MUST NOT release editing because server head is 43
            confirm_42 = confirm_review(
                p_store, p_api, confirmed_rev=42, directory=p_work, session_id="p-s1"
            )
            assert confirm_42.reviewed_rev == 42
            assert confirm_42.server_head == 43
            assert confirm_42.edit_ready is False

            # Second cycle fetches 43; confirming 43 releases editing
            cycle2 = pull_until_caught_up(p_store, p_api, directory=p_work)
            assert cycle2.applied_after == 43
            assert cycle2.more_available is False
            confirm_43 = confirm_review(
                p_store, p_api, confirmed_rev=43, directory=p_work, session_id="p-s1"
            )
            assert confirm_43.edit_ready is True


def test_t10_selective_share_and_post_share_private_edit_isolation(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        partner = _bootstrap(
            db.owner_url,
            username="partner",
            workspace="leds-ws",
            role="collaborator",
            capsys=capsys,
        )
        g_creds = StoredCredentials("https://memoria.local", gabriel["token"], "gabriel")
        p_creds = StoredCredentials("https://memoria.local", partner["token"], "partner")
        g_work = tmp_path / "g"
        p_work = tmp_path / "p"
        g_work.mkdir()
        p_work.mkdir()

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with (
            caplog.at_level(logging.INFO),
            TestClient(app) as tc,
            LocalMemoryStore(tmp_path / "g.sqlite3") as g_store,
            LocalMemoryStore(tmp_path / "p.sqlite3") as p_store,
            _make_api_client(tc, g_creds) as g_api,
            _make_api_client(tc, p_creds) as p_api,
        ):
            proj = tc.post(
                "/v1/projects",
                headers={"Authorization": f"Bearer {gabriel['token']}"},
                json={"slug": "leds", "name": "LEDS"},
            ).json()
            pid = str(proj["id"])
            tc.put(
                f"/v1/projects/{pid}/members/partner",
                headers={"Authorization": f"Bearer {gabriel['token']}"},
                json={"role": "collaborator"},
            )

            g_bind, _ = connect_remote_project(
                g_store, g_api, g_creds, identifier=pid, directory=g_work
            )
            p_bind, _ = connect_remote_project(
                p_store, p_api, p_creds, identifier=pid, directory=p_work
            )

            secret_phrase_1 = "ANOTACAO_SECRETA_NAO_COMPARTILHAR_1"
            secret_phrase_3 = "ANOTACAO_SECRETA_NAO_COMPARTILHAR_3"
            post_share_edit = "EDICAO_PRIVADA_APOS_COMPARTILHAR"

            g_store.create_private_note(
                g_bind,
                MemoryPayload(memory_type=MemoryType.NOTE, title="Privada 1", body=secret_phrase_1),
            )
            approved_note = g_store.create_private_note(
                g_bind,
                MemoryPayload(
                    memory_type=MemoryType.HANDOFF,
                    title="Aprovada 2",
                    body="Cópia exata aprovada para a equipe.",
                ),
            )
            g_store.create_private_note(
                g_bind,
                MemoryPayload(memory_type=MemoryType.NOTE, title="Privada 3", body=secret_phrase_3),
            )

            preview = prepare_share(g_store, note_id=approved_note.note_id, directory=g_work)
            publish_approved_share(
                g_store,
                g_api,
                note_id=approved_note.note_id,
                confirmed_digest=preview.approval_digest,
                directory=g_work,
            )

            # Edit the local private copy AFTER sharing
            g_store.update_private_note(g_bind, approved_note.note_id, body=post_share_edit)

            pull_until_caught_up(p_store, p_api, directory=p_work)
            partner_memories = p_store.list_shared_memories(p_bind)
            assert len(partner_memories) == 1
            assert partner_memories[0].title == "Aprovada 2"
            assert partner_memories[0].body == "Cópia exata aprovada para a equipe."

            # Verify directly in PostgreSQL that nothing private ever left the device
            owner_engine = create_engine(db.owner_url)
            try:
                with owner_engine.connect() as conn:
                    rows = conn.execute(text("SELECT title, body FROM memory_versions")).fetchall()
            finally:
                owner_engine.dispose()
            assert rows == [("Aprovada 2", "Cópia exata aprovada para a equipe.")]

            # Verify private content never appears in logs
            for forbidden in (secret_phrase_1, secret_phrase_3, post_share_edit):
                assert all(forbidden not in rec.getMessage() for rec in caplog.records)

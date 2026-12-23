"""PostgreSQL 17 integration tests for F04 (T04 conflicts, T03 update/delete, T15 partial)."""

import json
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
from mcpmemory.client.store import LocalMemoryStore
from mcpmemory.client.sync_service import (
    compute_draft_diff,
    compute_version_diff,
    connect_remote_project,
    get_status_snapshot,
    prepare_delete,
    prepare_share,
    publish_approved_delete,
    publish_approved_share,
    pull_until_caught_up,
    resolve_conflict_draft,
)
from mcpmemory.config import ServerSettings
from mcpmemory.domain.errors import ConflictError
from mcpmemory.domain.operations import MemoryPayload, MemoryState, MemoryType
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


def _make_api(test_client: TestClient, creds: StoredCredentials) -> MemoryApiClient:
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

    return MemoryApiClient(creds.server_url, creds.token, transport=httpx.MockTransport(forward))


def test_t04_version_conflict_barrier_diff_resolve_and_t03_update_replay(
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
            _make_api(tc, g_creds) as g_api,
            _make_api(tc, p_creds) as p_api,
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

            # Partner creates memory M (v1, rev 1); both sync to rev 1
            n1 = p_store.create_private_note(
                p_bind,
                MemoryPayload(
                    memory_type=MemoryType.DECISION,
                    title="Contrato pilastras",
                    body="Encaixe inicial v1.",
                    components=("pilastras",),
                ),
            )
            prev1 = prepare_share(p_store, note_id=n1.note_id, directory=p_work)
            pub1 = publish_approved_share(
                p_store,
                p_api,
                note_id=n1.note_id,
                confirmed_digest=prev1.approval_digest,
                directory=p_work,
            )
            mem_id = pub1.memory_id
            assert pull_until_caught_up(g_store, g_api, directory=g_work).applied_after == 1
            assert pull_until_caught_up(p_store, p_api, directory=p_work).applied_after == 1

            # Both Gabriel (owner) and Partner (author) race to update M v1 -> v2
            g_draft = g_store.create_private_note(
                g_bind,
                MemoryPayload(
                    memory_type=MemoryType.DECISION,
                    title="Contrato pilastras",
                    body="Revisão proposta por Gabriel.",
                    components=("pilastras",),
                ),
                target_memory_id=mem_id,
                expected_version=1,
            )
            p_draft = p_store.create_private_note(
                p_bind,
                MemoryPayload(
                    memory_type=MemoryType.DECISION,
                    title="Contrato pilastras",
                    body="Revisão proposta por Partner.",
                    components=("pilastras",),
                ),
                target_memory_id=mem_id,
                expected_version=1,
            )
            g_prev = prepare_share(g_store, note_id=g_draft.note_id, directory=g_work)
            p_prev = prepare_share(p_store, note_id=p_draft.note_id, directory=p_work)
            g_outbox = g_store.get_or_create_approved_outbox(
                g_bind,
                source_note_id=g_draft.note_id,
                base_rev=1,
                payload=g_prev.payload,
                approval_digest=g_prev.approval_digest,
                kind=g_prev.kind,
                memory_id=mem_id,
                expected_version=1,
            )
            p_outbox = p_store.get_or_create_approved_outbox(
                p_bind,
                source_note_id=p_draft.note_id,
                base_rev=1,
                payload=p_prev.payload,
                approval_digest=p_prev.approval_digest,
                kind=p_prev.kind,
                memory_id=mem_id,
                expected_version=1,
            )

            barrier = threading.Barrier(2)
            outcomes: dict[str, tuple[str, object]] = {}

            def race(
                label: str,
                creds: StoredCredentials,
                op_id: uuid.UUID,
                payload: MemoryPayload,
            ) -> None:
                body = {
                    "operation_id": str(op_id),
                    "generation": 1,
                    "base_rev": 1,
                    "kind": "update",
                    "memory_id": str(mem_id),
                    "expected_version": 1,
                    "payload": payload.to_canonical_dict(),
                }
                with TestClient(app) as w_tc, _make_api(w_tc, creds) as w_api:
                    barrier.wait(timeout=5)
                    try:
                        receipt = w_api.submit_operation(uuid.UUID(pid), body)
                        outcomes[label] = ("ok", receipt)
                    except ConflictError as exc:
                        outcomes[label] = ("conflict", exc)

            t1 = threading.Thread(
                target=race, args=("gabriel", g_creds, g_outbox.operation_id, g_prev.payload)
            )
            t2 = threading.Thread(
                target=race, args=("partner", p_creds, p_outbox.operation_id, p_prev.payload)
            )
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

            winners = [k for k, (s, _) in outcomes.items() if s == "ok"]
            losers = [k for k, (s, _) in outcomes.items() if s == "conflict"]
            assert len(winners) == 1
            assert len(losers) == 1

            loser_label = losers[0]
            winner_label = winners[0]
            loser_exc = outcomes[loser_label][1]
            assert isinstance(loser_exc, ConflictError)
            assert loser_exc.code == "version_conflict"

            loser_store = p_store if loser_label == "partner" else g_store
            loser_bind = p_bind if loser_label == "partner" else g_bind
            loser_work = p_work if loser_label == "partner" else g_work
            loser_api = p_api if loser_label == "partner" else g_api
            loser_draft = p_draft if loser_label == "partner" else g_draft
            loser_outbox = p_outbox if loser_label == "partner" else g_outbox
            winner_store = g_store if winner_label == "gabriel" else p_store
            winner_bind = g_bind if winner_label == "gabriel" else p_bind
            winner_outbox = g_outbox if winner_label == "gabriel" else p_outbox
            winner_receipt = outcomes[winner_label][1]
            assert isinstance(winner_receipt, dict)

            winner_store.record_publication_receipt(
                winner_bind,
                operation_id=winner_outbox.operation_id,
                receipt=winner_receipt,
            )
            loser_store.mark_outbox_quarantined(
                loser_bind,
                operation_id=loser_outbox.operation_id,
                conflict_code=loser_exc.code,
                conflict_message=loser_exc.message,
            )
            assert (
                get_status_snapshot(loser_store, loser_api, directory=loser_work).quarantined_count
                == 1
            )

            # Loser syncs -> diffs -> resolves onto v2 -> publishes v3 with NEW operation_id
            assert (
                pull_until_caught_up(loser_store, loser_api, directory=loser_work).applied_after
                == 2
            )
            diff = compute_draft_diff(
                loser_store, note_id=loser_draft.note_id, directory=loser_work
            )
            assert diff.conflict_status == "version_conflict"

            resolved = resolve_conflict_draft(
                loser_store,
                note_id=loser_draft.note_id,
                directory=loser_work,
                body="Revisão consolidada após ler v2.",
            )
            assert resolved.base_rev == 2
            assert resolved.expected_version == 2
            assert f"memory:{mem_id}@v2" in resolved.payload.source_refs

            new_prev = prepare_share(loser_store, note_id=loser_draft.note_id, directory=loser_work)
            res_v3 = publish_approved_share(
                loser_store,
                loser_api,
                note_id=loser_draft.note_id,
                confirmed_digest=new_prev.approval_digest,
                directory=loser_work,
            )
            assert res_v3.event_rev == 3
            assert res_v3.item_version == 3
            assert res_v3.operation_id != loser_outbox.operation_id

            # T03 variation: replaying winner's v2 UPDATE AFTER v3 exists returns 200 receipt
            winner_creds = g_creds if winner_label == "gabriel" else p_creds
            winner_prev = g_prev if winner_label == "gabriel" else p_prev
            replay_body = {
                "operation_id": str(winner_outbox.operation_id),
                "generation": 1,
                "base_rev": 1,
                "kind": "update",
                "memory_id": str(mem_id),
                "expected_version": 1,
                "payload": winner_prev.payload.to_canonical_dict(),
            }
            replay_resp = tc.post(
                f"/v1/projects/{pid}/operations",
                headers={"Authorization": f"Bearer {winner_creds.token}"},
                json=replay_body,
            )
            assert replay_resp.status_code == 200
            assert replay_resp.json()["item_version"] == 2

            # Tampered replay returns 409 idempotency_mismatch
            tampered_payload = dict(winner_prev.payload.to_canonical_dict())
            tampered_payload["body"] = "ADULTERADO"
            tampered_body = {**replay_body, "payload": tampered_payload}
            mismatch_resp = tc.post(
                f"/v1/projects/{pid}/operations",
                headers={"Authorization": f"Bearer {winner_creds.token}"},
                json=tampered_body,
            )
            assert mismatch_resp.status_code == 409
            assert mismatch_resp.json()["error"]["code"] == "idempotency_mismatch"

            # GET /memories/{id} returns v3 projection
            detail = g_api.get_memory(uuid.UUID(pid), mem_id)
            assert detail["current_version"] == 3
            assert detail["body"] == "Revisão consolidada após ler v2."
            assert f"memory:{mem_id}@v2" in detail["source_refs"]


def test_t04_exclusive_key_conflict_stale_base_and_ownership(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        alice = _bootstrap(
            db.owner_url, username="alice", workspace="leds-ws", role="collaborator", capsys=capsys
        )
        bob = _bootstrap(
            db.owner_url, username="bob", workspace="leds-ws", role="collaborator", capsys=capsys
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with TestClient(app) as tc:
            g_h = {"Authorization": f"Bearer {gabriel['token']}"}
            a_h = {"Authorization": f"Bearer {alice['token']}"}
            b_h = {"Authorization": f"Bearer {bob['token']}"}
            pid = str(tc.post("/v1/projects", headers=g_h, json={"slug": "leds"}).json()["id"])
            tc.put(f"/v1/projects/{pid}/members/alice", headers=g_h, json={"role": "collaborator"})
            tc.put(f"/v1/projects/{pid}/members/bob", headers=g_h, json={"role": "collaborator"})

            # Race on same exclusive_key: exactly one wins, one gets 409 key_conflict
            barrier = threading.Barrier(2)
            statuses: list[tuple[int, str | None]] = []
            lock = threading.Lock()

            def race_key(headers: dict[str, str], title: str) -> None:
                body = {
                    "operation_id": str(uuid.uuid4()),
                    "generation": 1,
                    "base_rev": 0,
                    "kind": "create",
                    "memory_id": str(uuid.uuid4()),
                    "expected_version": None,
                    "payload": {
                        "type": "decision",
                        "title": title,
                        "body": f"Decisão por {title}.",
                        "components": ["arestas"],
                        "exclusive_key": "decision:arestas-contract",
                    },
                }
                with TestClient(app) as w_tc:
                    barrier.wait(timeout=5)
                    r = w_tc.post(f"/v1/projects/{pid}/operations", headers=headers, json=body)
                err_code = r.json()["error"]["code"] if r.status_code >= 400 else None
                with lock:
                    statuses.append((r.status_code, err_code))

            t1 = threading.Thread(target=race_key, args=(a_h, "Alice"))
            t2 = threading.Thread(target=race_key, args=(b_h, "Bob"))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            assert sorted(statuses) == [(201, None), (409, "key_conflict")]

            # Two distinct reports WITHOUT exclusive_key on same component both succeed
            for author_h, label in ((a_h, "Relato Alice"), (b_h, "Relato Bob")):
                r = tc.post(
                    f"/v1/projects/{pid}/operations",
                    headers=author_h,
                    json={
                        "operation_id": str(uuid.uuid4()),
                        "generation": 1,
                        "base_rev": 1,
                        "kind": "create",
                        "memory_id": str(uuid.uuid4()),
                        "expected_version": None,
                        "payload": {
                            "type": "note",
                            "title": label,
                            "body": f"Texto independente de {label}.",
                            "components": ["arestas"],
                        },
                    },
                )
                assert r.status_code == 201

            # Alice creates memory M at rev 4; Bob tries to edit Alice's memory -> 403
            mem_a = str(uuid.uuid4())
            r_a = tc.post(
                f"/v1/projects/{pid}/operations",
                headers=a_h,
                json={
                    "operation_id": str(uuid.uuid4()),
                    "generation": 1,
                    "base_rev": 3,
                    "kind": "create",
                    "memory_id": mem_a,
                    "expected_version": None,
                    "payload": {
                        "type": "note",
                        "title": "Nota Alice",
                        "body": "Somente Alice ou owner.",
                        "components": [],
                    },
                },
            )
            assert r_a.status_code == 201
            assert r_a.json()["event_rev"] == 4

            bob_edit = tc.post(
                f"/v1/projects/{pid}/operations",
                headers=b_h,
                json={
                    "operation_id": str(uuid.uuid4()),
                    "generation": 1,
                    "base_rev": 4,
                    "kind": "update",
                    "memory_id": mem_a,
                    "expected_version": 1,
                    "payload": {
                        "type": "note",
                        "title": "Sequestrada",
                        "body": "Não permitido.",
                        "components": [],
                    },
                },
            )
            assert bob_edit.status_code == 403
            assert bob_edit.json()["error"]["code"] == "forbidden_not_author"

            # Advance head to 5 with unrelated item; Alice updates with base_rev=4 -> stale_base
            tc.post(
                f"/v1/projects/{pid}/operations",
                headers=b_h,
                json={
                    "operation_id": str(uuid.uuid4()),
                    "generation": 1,
                    "base_rev": 4,
                    "kind": "create",
                    "memory_id": str(uuid.uuid4()),
                    "expected_version": None,
                    "payload": {
                        "type": "note",
                        "title": "Outra nota",
                        "body": "Avança head para 5.",
                        "components": [],
                    },
                },
            )
            stale = tc.post(
                f"/v1/projects/{pid}/operations",
                headers=a_h,
                json={
                    "operation_id": str(uuid.uuid4()),
                    "generation": 1,
                    "base_rev": 4,
                    "kind": "update",
                    "memory_id": mem_a,
                    "expected_version": 1,
                    "payload": {
                        "type": "note",
                        "title": "Nota Alice",
                        "body": "Base atrasada.",
                        "components": [],
                    },
                },
            )
            assert stale.status_code == 409
            assert stale.json()["error"]["code"] == "stale_base"


def test_t15_partial_edit_and_delete_purge_isolated_across_projects(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        gabriel = _bootstrap(
            db.owner_url, username="gabriel", workspace="leds-ws", role="owner", capsys=capsys
        )
        g_creds = StoredCredentials("https://memoria.local", gabriel["token"], "gabriel")
        p1_work = tmp_path / "proj1"
        p2_work = tmp_path / "proj2"
        p1_work.mkdir()
        p2_work.mkdir()

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with (
            TestClient(app) as tc,
            LocalMemoryStore(tmp_path / "g.sqlite3") as store,
            _make_api(tc, g_creds) as api,
        ):
            g_h = {"Authorization": f"Bearer {gabriel['token']}"}
            p1_id = str(tc.post("/v1/projects", headers=g_h, json={"slug": "proj-1"}).json()["id"])
            p2_id = str(tc.post("/v1/projects", headers=g_h, json={"slug": "proj-2"}).json()["id"])

            b1, _ = connect_remote_project(store, api, g_creds, identifier=p1_id, directory=p1_work)
            b2, _ = connect_remote_project(store, api, g_creds, identifier=p2_id, directory=p2_work)

            term = "termo_exclusivo_t15"
            n1 = store.create_private_note(
                b1,
                MemoryPayload(
                    memory_type=MemoryType.NOTE,
                    title=f"Item P1 {term}",
                    body=f"Texto original v1 {term}.",
                ),
            )
            n2 = store.create_private_note(
                b2,
                MemoryPayload(
                    memory_type=MemoryType.NOTE,
                    title=f"Item P2 {term}",
                    body=f"Texto intacto P2 {term}.",
                ),
            )
            pr1 = prepare_share(store, note_id=n1.note_id, directory=p1_work)
            pr2 = prepare_share(store, note_id=n2.note_id, directory=p2_work)
            pub1 = publish_approved_share(
                store,
                api,
                note_id=n1.note_id,
                confirmed_digest=pr1.approval_digest,
                directory=p1_work,
            )
            publish_approved_share(
                store,
                api,
                note_id=n2.note_id,
                confirmed_digest=pr2.approval_digest,
                directory=p2_work,
            )
            pull_until_caught_up(store, api, directory=p1_work)
            pull_until_caught_up(store, api, directory=p2_work)

            # Edit in project 1 -> old v1 text replaced in projection
            upd_note = store.create_private_note(
                b1,
                MemoryPayload(
                    memory_type=MemoryType.NOTE,
                    title="Item P1 atualizado",
                    body="Texto novo v2 sem termo antigo.",
                ),
                target_memory_id=pub1.memory_id,
                expected_version=1,
            )
            upd_prev = prepare_share(store, note_id=upd_note.note_id, directory=p1_work)
            publish_approved_share(
                store,
                api,
                note_id=upd_note.note_id,
                confirmed_digest=upd_prev.approval_digest,
                directory=p1_work,
            )
            pull_until_caught_up(store, api, directory=p1_work)
            mem_v2 = store.get_shared_memory(b1, pub1.memory_id)
            assert mem_v2 is not None
            assert mem_v2.body == "Texto novo v2 sem termo antigo."
            assert term not in (mem_v2.title or "")

            # Delete in project 1 -> tombstone purges ALL earlier versions in PG and SQLite
            del_prev = prepare_delete(store, memory_id=pub1.memory_id, directory=p1_work)
            del_res = publish_approved_delete(
                store,
                api,
                memory_id=pub1.memory_id,
                confirmed_digest=del_prev.approval_digest,
                directory=p1_work,
            )
            assert del_res.event_rev == 3
            assert del_res.item_version == 3
            pull_until_caught_up(store, api, directory=p1_work)

            # Verify PostgreSQL purged ALL versions of pub1.memory_id
            owner_engine = create_engine(db.owner_url)
            try:
                with owner_engine.connect() as conn:
                    rows = conn.execute(
                        text(
                            "SELECT version, title, body, purged_at FROM memory_versions "
                            "WHERE project_id = :pid AND memory_id = :mid ORDER BY version"
                        ),
                        {"pid": p1_id, "mid": str(pub1.memory_id)},
                    ).fetchall()
            finally:
                owner_engine.dispose()
            assert len(rows) == 3
            for _ver, title, body, purged_at in rows:
                assert title is None
                assert body is None
                assert purged_at is not None

            # Verify GET /events serves all 3 positions as content-less tombstones
            page = api.list_project_events(uuid.UUID(p1_id), generation=1, after=0)
            assert [ev["rev"] for ev in page["events"]] == [1, 2, 3]
            for ev in page["events"]:
                assert ev["purged_at"] is not None
                assert ev["payload"]["title"] is None
                assert ev["payload"]["body"] is None

            # Verify synced SQLite purged shared_memories AND all earlier shared_events
            p1_mem = store.get_shared_memory(b1, pub1.memory_id)
            assert p1_mem is not None
            assert p1_mem.state is MemoryState.DELETED
            assert p1_mem.title is None
            assert p1_mem.body is None
            for ev in store.list_memory_events(b1, pub1.memory_id):
                assert ev.purged_at is not None
                assert ev.title is None
                assert ev.body is None

            purged_diff = compute_version_diff(store, memory_id=pub1.memory_id, directory=p1_work)
            assert purged_diff.conflict_status == "purged"

            # Reusing deleted memory_id in CREATE fails with 409 item_deleted
            reuse_resp = tc.post(
                f"/v1/projects/{p1_id}/operations",
                headers=g_h,
                json={
                    "operation_id": str(uuid.uuid4()),
                    "generation": 1,
                    "base_rev": 3,
                    "kind": "create",
                    "memory_id": str(pub1.memory_id),
                    "expected_version": None,
                    "payload": {
                        "type": "note",
                        "title": "Ressurreição",
                        "body": "Não permitido.",
                        "components": [],
                    },
                },
            )
            assert reuse_resp.status_code == 409
            assert reuse_resp.json()["error"]["code"] == "item_deleted"

            # T03 variation: replaying DELETE returns 200 with original tombstone receipt
            del_replay = tc.post(
                f"/v1/projects/{p1_id}/operations",
                headers=g_h,
                json={
                    "operation_id": str(del_res.operation_id),
                    "generation": 1,
                    "base_rev": 2,
                    "kind": "delete",
                    "memory_id": str(pub1.memory_id),
                    "expected_version": 2,
                    "payload": None,
                },
            )
            assert del_replay.status_code == 200
            assert del_replay.json()["event_rev"] == 3

            # Project 2 remains completely intact
            p2_mems = store.list_shared_memories(b2)
            assert len(p2_mems) == 1
            assert p2_mems[0].state is MemoryState.ACTIVE
            assert term in (p2_mems[0].body or "")

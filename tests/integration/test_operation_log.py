"""Integration and concurrency tests for F02 (T01 server, T02, T03, pagination and RLS)."""

import json
import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from mcpmemory.config import ServerSettings
from mcpmemory.domain.operations import (
    MemoryPayload,
    MemoryType,
    OperationKind,
    SubmitOperationCommand,
)
from mcpmemory.server.admin_cli import main as admin_main
from mcpmemory.server.app import create_app
from mcpmemory.server.db import user_transaction
from mcpmemory.server.repositories import operations as operations_repo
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


def _operation_json(
    *,
    operation_id: uuid.UUID,
    memory_id: uuid.UUID,
    base_rev: int,
    title: str,
    body: str,
    components: list[str],
    generation: int = 1,
    task: str | None = "LEDS-18",
) -> dict[str, object]:
    return {
        "operation_id": str(operation_id),
        "generation": generation,
        "base_rev": base_rev,
        "kind": "create",
        "memory_id": str(memory_id),
        "expected_version": None,
        "payload": {
            "type": "handoff",
            "title": title,
            "body": body,
            "components": components,
            "task": task,
            "branch": "feature/test",
            "commit": None,
        },
    }


def _setup_project_at_rev_40(
    client: TestClient,
    owner_headers: dict[str, str],
    partner_username: str,
    reader_username: str,
) -> str:
    create_resp = client.post(
        "/v1/projects",
        headers=owner_headers,
        json={"slug": "leds", "name": "LEDS"},
    )
    assert create_resp.status_code == 201
    project_id = str(create_resp.json()["id"])

    assert (
        client.put(
            f"/v1/projects/{project_id}/members/{partner_username}",
            headers=owner_headers,
            json={"role": "collaborator"},
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/v1/projects/{project_id}/members/{reader_username}",
            headers=owner_headers,
            json={"role": "reader"},
        ).status_code
        == 200
    )

    for rev in range(1, 41):
        resp = client.post(
            f"/v1/projects/{project_id}/operations",
            headers=owner_headers,
            json=_operation_json(
                operation_id=uuid.uuid4(),
                memory_id=uuid.uuid4(),
                base_rev=rev - 1,
                title=f"Base item {rev}",
                body=f"Baseline state {rev}.",
                components=["base"],
            ),
        )
        assert resp.status_code == 201
        assert resp.json()["event_rev"] == rev
    return project_id


@pytest.mark.parametrize("order", ["a_then_b", "b_then_a", "concurrent_barrier"])
def test_t01_server_and_t02_additive_operations_over_rev_40(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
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
        reader = _bootstrap(
            db.owner_url, username="reader", workspace="leds-ws", role="reader", capsys=capsys
        )

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with TestClient(app) as client:
            g_headers = {"Authorization": f"Bearer {gabriel['token']}"}
            p_headers = {"Authorization": f"Bearer {partner['token']}"}
            r_headers = {"Authorization": f"Bearer {reader['token']}"}
            project_id = _setup_project_at_rev_40(client, g_headers, "partner", "reader")

            op_a_id = uuid.uuid4()
            mem_a_id = uuid.uuid4()
            op_b_id = uuid.uuid4()
            mem_b_id = uuid.uuid4()

            cmd_a = SubmitOperationCommand(
                operation_id=op_a_id,
                generation=1,
                base_rev=40,
                kind=OperationKind.CREATE,
                memory_id=mem_a_id,
                payload=MemoryPayload(
                    memory_type=MemoryType.HANDOFF,
                    title="Sistema de arestas",
                    body="Implementei o sistema de arestas.",
                    components=("arestas",),
                    task="LEDS-17",
                ),
            )
            cmd_b = SubmitOperationCommand(
                operation_id=op_b_id,
                generation=1,
                base_rev=40,
                kind=OperationKind.CREATE,
                memory_id=mem_b_id,
                payload=MemoryPayload(
                    memory_type=MemoryType.HANDOFF,
                    title="Sistema de pilastras",
                    body="Implementei o sistema de pilastras.",
                    components=("pilastras",),
                    task="LEDS-18",
                ),
            )

            if order in {"a_then_b", "b_then_a"}:
                body_a = _operation_json(
                    operation_id=op_a_id,
                    memory_id=mem_a_id,
                    base_rev=40,
                    title="Sistema de arestas",
                    body="Implementei o sistema de arestas.",
                    components=["arestas"],
                    task="LEDS-17",
                )
                body_b = _operation_json(
                    operation_id=op_b_id,
                    memory_id=mem_b_id,
                    base_rev=40,
                    title="Sistema de pilastras",
                    body="Implementei o sistema de pilastras.",
                    components=["pilastras"],
                    task="LEDS-18",
                )
                first_h, first_body = (
                    (g_headers, body_a) if order == "a_then_b" else (p_headers, body_b)
                )
                second_h, second_body = (
                    (p_headers, body_b) if order == "a_then_b" else (g_headers, body_a)
                )
                r1 = client.post(
                    f"/v1/projects/{project_id}/operations",
                    headers=first_h,
                    json=first_body,
                )
                r2 = client.post(
                    f"/v1/projects/{project_id}/operations",
                    headers=second_h,
                    json=second_body,
                )
                assert r1.status_code == 201
                assert r2.status_code == 201
                assert r1.json()["event_rev"] == 41
                assert r1.json()["behind_at_submit"] is False
                assert r2.json()["event_rev"] == 42
                assert r2.json()["behind_at_submit"] is True
                assert r2.json()["sync_required"] is True
            else:
                # Two independent PostgreSQL connections synchronized at a barrier.
                engine_g = create_engine(db.app_url, pool_size=1, max_overflow=0)
                engine_p = create_engine(db.app_url, pool_size=1, max_overflow=0)
                barrier = threading.Barrier(2)
                results: dict[str, tuple[int, bool]] = {}
                errors: list[BaseException] = []

                def worker(
                    label: str,
                    eng: object,
                    uid: str,
                    cmd: SubmitOperationCommand,
                ) -> None:
                    try:
                        barrier.wait(timeout=5)
                        with user_transaction(eng, uuid.UUID(uid)) as conn:  # type: ignore[arg-type]
                            receipt = operations_repo.submit_operation(
                                conn,
                                actor_user_id=uuid.UUID(uid),
                                project_id=uuid.UUID(project_id),
                                command=cmd,
                            )
                        results[label] = (receipt.event_rev, receipt.behind_at_submit)
                    except BaseException as exc:  # pragma: no cover - surfaced below
                        errors.append(exc)

                t_g = threading.Thread(
                    target=worker, args=("a", engine_g, gabriel["user_id"], cmd_a)
                )
                t_p = threading.Thread(
                    target=worker, args=("b", engine_p, partner["user_id"], cmd_b)
                )
                t_g.start()
                t_p.start()
                t_g.join(timeout=10)
                t_p.join(timeout=10)
                engine_g.dispose()
                engine_p.dispose()

                assert not errors
                assert {results["a"][0], results["b"][0]} == {41, 42}
                behind_flags = sorted([results["a"][1], results["b"][1]])
                assert behind_flags == [False, True]

            # Status is 42; paginated events (40, 42] include BOTH authors with limit=1
            status_resp = client.get(f"/v1/projects/{project_id}/status", headers=p_headers)
            assert status_resp.status_code == 200
            assert status_resp.json()["head_rev"] == 42

            page1 = client.get(
                f"/v1/projects/{project_id}/events?generation=1&after=40&until=42&limit=1",
                headers=p_headers,
            )
            assert page1.status_code == 200
            p1 = page1.json()
            assert p1["has_more"] is True
            assert p1["next_after"] == 41
            assert len(p1["events"]) == 1

            page2 = client.get(
                f"/v1/projects/{project_id}/events?generation=1&after=41&until=42&limit=1",
                headers=p_headers,
            )
            assert page2.status_code == 200
            p2 = page2.json()
            assert p2["has_more"] is False
            assert p2["next_after"] == 42
            assert len(p2["events"]) == 1

            combined = p1["events"] + p2["events"]
            assert [ev["rev"] for ev in combined] == [41, 42]
            by_mem = {ev["memory_id"]: ev for ev in combined}
            assert set(by_mem.keys()) == {str(mem_a_id), str(mem_b_id)}
            assert by_mem[str(mem_a_id)]["actor_username"] == "gabriel"
            assert by_mem[str(mem_b_id)]["actor_username"] == "partner"

            # Reader may read status/events but cannot write
            assert (
                client.get(f"/v1/projects/{project_id}/status", headers=r_headers).status_code
                == 200
            )
            assert (
                client.post(
                    f"/v1/projects/{project_id}/operations",
                    headers=r_headers,
                    json=_operation_json(
                        operation_id=uuid.uuid4(),
                        memory_id=uuid.uuid4(),
                        base_rev=42,
                        title="Nope",
                        body="Reader cannot publish.",
                        components=[],
                    ),
                ).status_code
                == 403
            )


def test_t03_idempotency_conflicts_and_rls_on_operation_log(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")

        alice = _bootstrap(
            db.owner_url, username="alice", workspace="ws-a", role="owner", capsys=capsys
        )
        bob = _bootstrap(
            db.owner_url, username="bob", workspace="ws-b", role="owner", capsys=capsys
        )

        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with TestClient(app) as client:
            a_h = {"Authorization": f"Bearer {alice['token']}"}
            b_h = {"Authorization": f"Bearer {bob['token']}"}
            proj = client.post("/v1/projects", headers=a_h, json={"slug": "alpha"}).json()
            pid = proj["id"]

            op_id = uuid.uuid4()
            mem_id = uuid.uuid4()
            body = _operation_json(
                operation_id=op_id,
                memory_id=mem_id,
                base_rev=0,
                title="First",
                body="Original body.",
                components=["core"],
            )
            first = client.post(f"/v1/projects/{pid}/operations", headers=a_h, json=body)
            assert first.status_code == 201
            assert first.json()["event_rev"] == 1

            # Advance head to 2 with another operation
            second = client.post(
                f"/v1/projects/{pid}/operations",
                headers=a_h,
                json=_operation_json(
                    operation_id=uuid.uuid4(),
                    memory_id=uuid.uuid4(),
                    base_rev=1,
                    title="Second",
                    body="Later body.",
                    components=["core"],
                ),
            )
            assert second.status_code == 201
            assert second.json()["event_rev"] == 2

            # T03: Replay original op AFTER head advanced -> returns 200 with original receipt
            replay = client.post(f"/v1/projects/{pid}/operations", headers=a_h, json=body)
            assert replay.status_code == 200
            assert replay.json() == first.json()

            # T03: Same operation_id with modified payload -> 409 idempotency_mismatch
            tampered = dict(body)
            tampered["payload"] = {
                "type": "handoff",
                "title": "First",
                "body": "TAMPERED body.",
                "components": ["core"],
                "task": "LEDS-18",
                "branch": "feature/test",
                "commit": None,
            }
            mismatch = client.post(f"/v1/projects/{pid}/operations", headers=a_h, json=tampered)
            assert mismatch.status_code == 409
            assert mismatch.json()["error"]["code"] == "idempotency_mismatch"

            # Reused memory_id with new operation_id -> 409 item_exists
            reuse_item = client.post(
                f"/v1/projects/{pid}/operations",
                headers=a_h,
                json=_operation_json(
                    operation_id=uuid.uuid4(),
                    memory_id=mem_id,
                    base_rev=2,
                    title="Dup",
                    body="Duplicate ID.",
                    components=["core"],
                ),
            )
            assert reuse_item.status_code == 409
            assert reuse_item.json()["error"]["code"] == "item_exists"

            # Future base_rev > head -> 409 invalid_base_rev
            future = client.post(
                f"/v1/projects/{pid}/operations",
                headers=a_h,
                json=_operation_json(
                    operation_id=uuid.uuid4(),
                    memory_id=uuid.uuid4(),
                    base_rev=99,
                    title="Future",
                    body="Future base.",
                    components=[],
                ),
            )
            assert future.status_code == 409
            assert future.json()["error"]["code"] == "invalid_base_rev"

            # Wrong generation -> 409 generation_mismatch
            wrong_gen = client.post(
                f"/v1/projects/{pid}/operations",
                headers=a_h,
                json=_operation_json(
                    operation_id=uuid.uuid4(),
                    memory_id=uuid.uuid4(),
                    base_rev=2,
                    generation=2,
                    title="Wrong gen",
                    body="Old generation.",
                    components=[],
                ),
            )
            assert wrong_gen.status_code == 409
            assert wrong_gen.json()["error"]["code"] == "generation_mismatch"

            # Invalid event range -> 400 / 409
            assert (
                client.get(
                    f"/v1/projects/{pid}/events?generation=1&after=2&until=1",
                    headers=a_h,
                ).status_code
                == 400
            )
            assert (
                client.get(
                    f"/v1/projects/{pid}/events?generation=1&after=0&until=10",
                    headers=a_h,
                ).status_code
                == 409
            )

            # Bob cannot read Alice's status/events nor submit operations
            assert client.get(f"/v1/projects/{pid}/status", headers=b_h).status_code == 404
            assert (
                client.get(
                    f"/v1/projects/{pid}/events?generation=1&after=0", headers=b_h
                ).status_code
                == 404
            )
            assert (
                client.post(f"/v1/projects/{pid}/operations", headers=b_h, json=body).status_code
                == 404
            )

            # Direct DB check via mem_app confirms RLS on all 5 new tables
            app_engine = create_engine(db.app_url)
            try:
                with app_engine.begin() as conn:
                    conn.execute(
                        text("SELECT set_config('app.user_id', :uid, true)"),
                        {"uid": bob["user_id"]},
                    )
                    for table in ("memories", "memory_versions", "events", "receipts", "jobs"):
                        assert conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one() == 0  # noqa: S608
            finally:
                app_engine.dispose()

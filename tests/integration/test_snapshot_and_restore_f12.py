"""PostgreSQL 17 integration tests for F12 snapshots (T05) and isolated backup restore."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import Connection, create_engine, text

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.search import search_memories_unified
from mcpmemory.client.store import DATA_DIR_ENV, LocalMemoryStore
from mcpmemory.client.sync_service import bootstrap_from_snapshot, connect_remote_project
from mcpmemory.config import ServerSettings
from mcpmemory.domain.operations import MemoryPayload, MemoryType
from mcpmemory.graph.sqlite_queries import get_local_relations
from mcpmemory.retrieval.text_search import SearchFilters
from mcpmemory.server.admin_cli import main as admin_main
from mcpmemory.server.app import create_app
from tests.integration.conftest import DisposableDatabase, build_alembic_config

pytestmark = pytest.mark.postgres

_CLONE_TABLE_ORDER: tuple[str, ...] = (
    "users",
    "personal_access_tokens",
    "workspaces",
    "workspace_memberships",
    "projects",
    "project_memberships",
    "memories",
    "memory_versions",
    "events",
    "receipts",
    "jobs",
    "relations",
    "project_lifecycle_log",
    "inbox_notifications",
)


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


def _clone_table(src: Connection, dst: Connection, table_name: str) -> None:
    cols_rows = src.execute(
        text(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = :tname
            ORDER BY ordinal_position ASC
            """
        ),
        {"tname": table_name},
    ).fetchall()
    cols = [str(r[0]) for r in cols_rows]
    # Skip generated/computed tsvector column if non-writable; search_tsv is writable here.
    col_list = ", ".join(cols)
    param_list = ", ".join(f":{c}" for c in cols)
    rows = src.execute(text(f"SELECT {col_list} FROM {table_name}")).mappings().all()  # noqa: S608
    if not rows:
        return
    insert_sql = text(f"INSERT INTO {table_name} ({col_list}) VALUES ({param_list})")  # noqa: S608
    for row in rows:
        payload = {}
        for c in cols:
            val = row[c]
            if isinstance(val, (list, dict)):
                payload[c] = json.dumps(val, ensure_ascii=False)
            else:
                payload[c] = val
        dst.execute(insert_sql, payload)


def test_t05_snapshot_bootstrap_concurrent_event_and_rls(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))

    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        owner = _bootstrap(
            db.owner_url, username="gabriel", workspace="ws", role="owner", capsys=capsys
        )
        outsider = _bootstrap(
            db.owner_url, username="externo", workspace="other-ws", role="owner", capsys=capsys
        )
        app = create_app(settings=ServerSettings(database_url=db.app_url, environment="test"))
        with TestClient(app) as http:
            g_headers = {"Authorization": f"Bearer {owner['token']}"}
            o_headers = {"Authorization": f"Bearer {outsider['token']}"}
            pid = UUID(
                http.post(
                    "/v1/projects",
                    headers=g_headers,
                    json={"slug": "leds", "name": "LEDS"},
                ).json()["id"]
            )
            node_a = uuid4()
            node_b = uuid4()
            node_c = uuid4()
            assert (
                http.post(
                    f"/v1/projects/{pid}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 0,
                        "kind": "create",
                        "memory_id": str(node_a),
                        "payload": {
                            "type": "component",
                            "title": "Arestas",
                            "body": "validateEdge pronto",
                        },
                    },
                ).status_code
                == 201
            )
            assert (
                http.post(
                    f"/v1/projects/{pid}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 1,
                        "kind": "create",
                        "memory_id": str(node_b),
                        "payload": {
                            "type": "component",
                            "title": "Pilastras",
                            "body": "Conectado em arestas",
                        },
                    },
                ).status_code
                == 201
            )
            assert (
                http.post(
                    f"/v1/projects/{pid}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 2,
                        "kind": "create",
                        "memory_id": str(node_c),
                        "payload": {"type": "note", "title": "Temp", "body": "Será removida"},
                    },
                ).status_code
                == 201
            )
            assert (
                http.post(
                    f"/v1/projects/{pid}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 3,
                        "kind": "delete",
                        "memory_id": str(node_c),
                        "expected_version": 1,
                    },
                ).status_code
                == 201
            )
            assert (
                http.post(
                    f"/v1/projects/{pid}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 4,
                        "kind": "create",
                        "memory_id": str(uuid4()),
                        "payload": {
                            "type": "relation",
                            "title": "B DEPENDE_DE A",
                            "body": "evidência",
                            "relation": {
                                "source_id": str(node_b),
                                "source_version": 1,
                                "relation_type": "DEPENDE_DE",
                                "target_id": str(node_a),
                                "target_version": 1,
                                "evidence": "evidência",
                            },
                        },
                    },
                ).status_code
                == 201
            )

            # RLS denies outsiders; server exposes NO upload endpoint for snapshots
            assert http.get(f"/v1/projects/{pid}/snapshot", headers=o_headers).status_code == 404
            assert http.post(f"/v1/projects/{pid}/snapshot", headers=g_headers).status_code == 405
            assert http.put(f"/v1/projects/{pid}/snapshot", headers=g_headers).status_code == 405

            # Wrapper publishes rev 6 right after snapshot at rev 5 is fetched
            node_d = uuid4()
            published_concurrent = False

            def concurrent_factory(url: str, token: str, ca: str | None) -> MemoryApiClient:
                def forward(request: httpx.Request) -> httpx.Response:
                    nonlocal published_concurrent
                    headers = {"Authorization": request.headers["Authorization"]}
                    if "Content-Type" in request.headers:
                        headers["Content-Type"] = request.headers["Content-Type"]
                    resp = http.request(
                        request.method,
                        request.url.raw_path.decode("ascii"),
                        headers=headers,
                        content=request.content,
                    )
                    if request.url.path.endswith("/snapshot") and not published_concurrent:
                        published_concurrent = True
                        assert (
                            http.post(
                                f"/v1/projects/{pid}/operations",
                                headers=g_headers,
                                json={
                                    "operation_id": str(uuid4()),
                                    "generation": 1,
                                    "base_rev": 5,
                                    "kind": "create",
                                    "memory_id": str(node_d),
                                    "payload": {
                                        "type": "note",
                                        "title": "Concorrente S+1",
                                        "body": "Chegou após fotografia S=5",
                                    },
                                },
                            ).status_code
                            == 201
                        )
                    return httpx.Response(
                        status_code=resp.status_code,
                        headers=dict(resp.headers),
                        content=resp.content,
                    )

                return MemoryApiClient(
                    url, token, ca_cert=ca, transport=httpx.MockTransport(forward)
                )

            creds = StoredCredentials("https://testserver", owner["token"], "gabriel")
            save_credentials(creds, config_dir=cfg_dir)
            with (
                LocalMemoryStore() as store,
                concurrent_factory(creds.server_url, creds.token, None) as api,
            ):
                binding, _ = connect_remote_project(
                    store, api, creds, identifier=str(pid), directory=repo
                )
                priv = store.create_private_note(
                    binding,
                    MemoryPayload(
                        memory_type=MemoryType.NOTE,
                        title="Nota privada local",
                        body="Sobrevive à fotografia",
                    ),
                )
                store.set_session_reviewed_rev(binding, "s1", 0)

                pull = bootstrap_from_snapshot(store, api, directory=repo)
                assert pull.applied_before == 5
                assert pull.applied_after == 6
                assert pull.events_applied == 1
                assert store.get_session_reviewed_rev(binding, "s1") is None
                assert [n.note_id for n in store.list_private_notes(binding)] == [priv.note_id]

                # FTS5 and offline graph work immediately after snapshot + follow-up pull
                search_res = search_memories_unified(
                    store, None, filters=SearchFilters(query="validateEdge"), directory=repo
                )
                assert [h.memory_id for h in search_res.hits] == [node_a]
                _proj_id, _gen, _rev, rels = get_local_relations(
                    store, memory_id=node_b, directory=repo
                )
                assert len(rels) == 1
                assert rels[0].target_id == node_a


def test_isolated_backup_restore_reapplies_deletions_without_resurrection(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger_path = tmp_path / "lifecycle-ledger.json"

    with disposable_database_factory() as db_live, disposable_database_factory() as db_restored:
        command.upgrade(build_alembic_config(db_live.owner_url, db_live.app_role), "head")
        command.upgrade(build_alembic_config(db_restored.owner_url, db_restored.app_role), "head")

        owner = _bootstrap(
            db_live.owner_url, username="gabriel", workspace="ws", role="owner", capsys=capsys
        )
        g_headers = {"Authorization": f"Bearer {owner['token']}"}
        app = create_app(settings=ServerSettings(database_url=db_live.app_url, environment="test"))
        with TestClient(app) as http:
            p_keep = UUID(
                http.post(
                    "/v1/projects", headers=g_headers, json={"slug": "keep", "name": "Keep"}
                ).json()["id"]
            )
            p_clear = UUID(
                http.post(
                    "/v1/projects", headers=g_headers, json={"slug": "clearme", "name": "ClearMe"}
                ).json()["id"]
            )
            p_drop = UUID(
                http.post(
                    "/v1/projects", headers=g_headers, json={"slug": "dropme", "name": "DropMe"}
                ).json()["id"]
            )

            m_keep = uuid4()
            m_del = uuid4()
            # p_keep: m_keep (survives), m_del (deleted individually), relation m_del -> m_keep
            for rev, mid, title in ((0, m_keep, "Sobrevivente"), (1, m_del, "Segredo")):
                assert (
                    http.post(
                        f"/v1/projects/{p_keep}/operations",
                        headers=g_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": rev,
                            "kind": "create",
                            "memory_id": str(mid),
                            "payload": {
                                "type": "component",
                                "title": title,
                                "body": f"corpo-{rev}",
                            },
                        },
                    ).status_code
                    == 201
                )
            assert (
                http.post(
                    f"/v1/projects/{p_keep}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 2,
                        "kind": "create",
                        "memory_id": str(uuid4()),
                        "payload": {
                            "type": "relation",
                            "title": "Link para remover",
                            "body": "evidência sensível",
                            "relation": {
                                "source_id": str(m_del),
                                "source_version": 1,
                                "relation_type": "DEPENDE_DE",
                                "target_id": str(m_keep),
                                "target_version": 1,
                                "evidence": "evidência sensível",
                            },
                        },
                    },
                ).status_code
                == 201
            )
            for pid, label in ((p_clear, "Limpar"), (p_drop, "Excluir")):
                assert (
                    http.post(
                        f"/v1/projects/{pid}/operations",
                        headers=g_headers,
                        json={
                            "operation_id": str(uuid4()),
                            "generation": 1,
                            "base_rev": 0,
                            "kind": "create",
                            "memory_id": str(uuid4()),
                            "payload": {"type": "note", "title": label, "body": "dado pré-backup"},
                        },
                    ).status_code
                    == 201
                )

            # Simulate pre-deletion backup dump by cloning live DB into isolated db_restored
            src_engine = create_engine(db_live.owner_url)
            dst_engine = create_engine(db_restored.owner_url)
            try:
                with src_engine.connect() as src, dst_engine.begin() as dst:
                    for table in _CLONE_TABLE_ORDER:
                        _clone_table(src, dst, table)
            finally:
                src_engine.dispose()
                dst_engine.dispose()

            # Now perform deletions AFTER the backup on db_live
            assert (
                http.post(
                    f"/v1/projects/{p_keep}/operations",
                    headers=g_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": 3,
                        "kind": "delete",
                        "memory_id": str(m_del),
                        "expected_version": 1,
                    },
                ).status_code
                == 201
            )
            assert (
                http.post(
                    f"/v1/projects/{p_clear}/clear",
                    headers=g_headers,
                    json={"confirm_name": "clearme", "confirm_project_id": str(p_clear)},
                ).status_code
                == 200
            )
            assert (
                http.post(
                    f"/v1/projects/{p_drop}/delete",
                    headers=g_headers,
                    json={"confirm_name": "dropme", "confirm_project_id": str(p_drop)},
                ).status_code
                == 200
            )

        # Export lifecycle ledger from live DB
        assert (
            admin_main(
                [
                    "--database-url",
                    db_live.owner_url,
                    "export-tombstones",
                    "--output",
                    str(ledger_path),
                ]
            )
            == 0
        )
        # Reapply idempotently TWICE onto isolated restored DB
        for _ in range(2):
            assert (
                admin_main(
                    [
                        "--database-url",
                        db_restored.owner_url,
                        "reapply-lifecycle",
                        "--ledger",
                        str(ledger_path),
                    ]
                )
                == 0
            )
        capsys.readouterr()
        assert admin_main(["--database-url", db_restored.owner_url, "verify-purged", "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["clean"] is True
        assert all(v == 0 for v in report["violations"].values())

        # Verify restored DB state: zero resurrection, active data completely intact
        restored_engine = create_engine(db_restored.owner_url)
        try:
            with restored_engine.connect() as conn:
                drop_state = conn.execute(
                    text("SELECT state FROM projects WHERE id = :pid"), {"pid": p_drop}
                ).scalar_one()
                assert drop_state == "deleted"

                clear_row = conn.execute(
                    text("SELECT generation, head_rev FROM projects WHERE id = :pid"),
                    {"pid": p_clear},
                ).fetchone()
                assert clear_row is not None
                assert int(clear_row[0]) == 2
                assert int(clear_row[1]) == 0

                del_mem_state = conn.execute(
                    text("SELECT state FROM memories WHERE project_id = :pid AND id = :mid"),
                    {"pid": p_keep, "mid": m_del},
                ).scalar_one()
                assert del_mem_state == "deleted"

                keep_title = conn.execute(
                    text(
                        """
                        SELECT mv.title FROM memory_versions AS mv
                        WHERE mv.project_id = :pid AND mv.memory_id = :mid AND mv.version = 1
                        """
                    ),
                    {"pid": p_keep, "mid": m_keep},
                ).scalar_one()
                assert keep_title == "Sobrevivente"
        finally:
            restored_engine.dispose()

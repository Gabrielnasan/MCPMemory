"""Unit tests for F09 explicit SQL knowledge graph, traversal bounds and SQLite v4->v5."""

import importlib
import json
import sqlite3
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from mcpmemory.client.cli import main as cli_main
from mcpmemory.client.store import (
    _SCHEMA_V3_SQL,
    DATA_DIR_ENV,
    SCHEMA_VERSION,
    BindingMode,
    LocalMemoryStore,
    SharedEventRecord,
)
from mcpmemory.domain.errors import NotFoundError, ValidationDomainError
from mcpmemory.domain.operations import MemoryPayload, MemoryType
from mcpmemory.graph.models import RelationPayload, RelationRecord, RelationState, RelationType
from mcpmemory.graph.sqlite_queries import get_local_impact, get_local_relations
from mcpmemory.graph.traversal import traverse_impact


def _ev_mem(
    rev: int,
    mid: UUID,
    title: str,
    *,
    mtype: str = "component",
    kind: str = "create",
    version: int = 1,
    actor: UUID,
) -> SharedEventRecord:
    return SharedEventRecord(
        rev=rev,
        generation=1,
        operation_id=uuid4(),
        kind=kind,
        actor_id=actor,
        actor_username="gabriel",
        memory_id=mid,
        item_version=version,
        base_rev=rev - 1,
        memory_type=mtype,
        title=None if kind == "delete" else title,
        body=None if kind == "delete" else f"Corpo {title}",
        components=("leds",),
        task=None,
        branch=None,
        commit=None,
        purged_at="2026-12-28T12:00:00Z" if kind == "delete" else None,
        created_at="2026-12-28T12:00:00Z",
    )


def _ev_rel(
    rev: int,
    rid: UUID,
    src: UUID,
    rtype: RelationType,
    tgt: UUID,
    evidence: str,
    *,
    src_ver: int = 1,
    tgt_ver: int = 1,
    actor: UUID,
) -> SharedEventRecord:
    rel = RelationPayload(
        source_id=src,
        source_version=src_ver,
        relation_type=rtype,
        target_id=tgt,
        target_version=tgt_ver,
        evidence=evidence,
    )
    return SharedEventRecord(
        rev=rev,
        generation=1,
        operation_id=uuid4(),
        kind="create",
        actor_id=actor,
        actor_username="gabriel",
        memory_id=rid,
        item_version=1,
        base_rev=rev - 1,
        memory_type="relation",
        title=f"{src} {rtype.value} {tgt}"[:120],
        body=evidence,
        components=(),
        task=None,
        branch=None,
        commit=None,
        purged_at=None,
        created_at="2026-12-28T12:00:00Z",
        relation=rel,
    )


def test_relation_payload_validation_and_fingerprint_stability() -> None:
    a = uuid4()
    b = uuid4()
    with pytest.raises(ValidationDomainError, match="ela mesma"):
        RelationPayload(
            source_id=a,
            source_version=1,
            relation_type=RelationType.DEPENDE_DE,
            target_id=a,
            target_version=1,
            evidence="self",
        ).normalized()
    with pytest.raises(ValidationDomainError, match=">= 1"):
        RelationPayload(
            source_id=a,
            source_version=0,
            relation_type=RelationType.DEPENDE_DE,
            target_id=b,
            target_version=1,
            evidence="bad ver",
        ).normalized()
    with pytest.raises(ValidationDomainError, match="evidence"):
        RelationPayload(
            source_id=a,
            source_version=1,
            relation_type=RelationType.DEPENDE_DE,
            target_id=b,
            target_version=1,
            evidence="   ",
        ).normalized()

    # Non-relation payload must NOT emit `relation` key in canonical dict
    note = MemoryPayload(memory_type=MemoryType.NOTE, title="T", body="B")
    assert "relation" not in note.to_canonical_dict()

    with pytest.raises(ValidationDomainError):
        MemoryPayload(memory_type=MemoryType.RELATION, title="T", body="B").normalized()
    with pytest.raises(ValidationDomainError):
        MemoryPayload(
            memory_type=MemoryType.NOTE,
            title="T",
            body="B",
            relation=RelationPayload(
                source_id=a,
                source_version=1,
                relation_type=RelationType.DEPENDE_DE,
                target_id=b,
                target_version=1,
                evidence="ev",
            ),
        ).normalized()


def test_leds_graph_two_paths_stop_at_test_and_invalidation_purge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "data"))
    actor = uuid4()
    node_a = uuid4()  # Arestas
    node_b = uuid4()  # Pilastras
    node_p = uuid4()  # Paredes
    node_t = uuid4()  # Teste de encaixe
    node_extra = uuid4()  # hop 2 via P (P <- E)
    node_hop3 = uuid4()  # hop 3 via E (must NOT appear: A <- P <- E <- F)
    node_contrad = uuid4()  # CONTRADIZ (must NOT propagate impact)

    with LocalMemoryStore() as store:
        binding = store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="gabriel",
            project_id=uuid4(),
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        store.get_or_init_cursor(binding)
        store.apply_event_page(
            binding,
            [
                _ev_mem(1, node_a, "A · Arestas", actor=actor),
                _ev_mem(2, node_b, "B · Pilastras", actor=actor),
                _ev_mem(3, node_p, "P · Paredes", actor=actor),
                _ev_mem(4, node_t, "T · Teste de encaixe", mtype="test", actor=actor),
                _ev_mem(5, node_extra, "E · Segundo salto via P", actor=actor),
                _ev_mem(6, node_hop3, "F · Terceiro salto", actor=actor),
                _ev_mem(7, node_contrad, "C · Contradiz A", actor=actor),
                _ev_rel(
                    8, uuid4(), node_b, RelationType.DEPENDE_DE, node_a, "B usa A", actor=actor
                ),
                _ev_rel(
                    9, uuid4(), node_p, RelationType.DEPENDE_DE, node_b, "P usa B", actor=actor
                ),
                _ev_rel(
                    10, uuid4(), node_p, RelationType.DEPENDE_DE, node_a, "P usa A", actor=actor
                ),
                _ev_rel(11, uuid4(), node_t, RelationType.TESTA, node_b, "T testa B", actor=actor),
                _ev_rel(
                    12, uuid4(), node_extra, RelationType.DEPENDE_DE, node_p, "E usa P", actor=actor
                ),
                _ev_rel(
                    13,
                    uuid4(),
                    node_hop3,
                    RelationType.DEPENDE_DE,
                    node_extra,
                    "F usa E",
                    actor=actor,
                ),
                _ev_rel(
                    14,
                    uuid4(),
                    node_contrad,
                    RelationType.CONTRADIZ,
                    node_a,
                    "contradiz",
                    actor=actor,
                ),
                # Cycle edge back from A -> B (must NOT loop)
                _ev_rel(15, uuid4(), node_a, RelationType.DEPENDE_DE, node_b, "ciclo", actor=actor),
            ],
        )

        impact = get_local_impact(store, memory_id=node_a, directory=repo)
        assert impact.applied_rev == 15
        by_id = {n.memory_id: n for n in impact.impacted}
        assert set(by_id.keys()) == {node_b, node_p, node_t, node_extra}
        # Paredes appears ONCE with 2 distinct paths!
        assert len(by_id[node_p].paths) == 2
        assert node_hop3 not in by_id
        assert node_contrad not in by_id

        # CLI `mem link` saves strictly local draft
        assert (
            cli_main(
                [
                    "link",
                    str(node_b),
                    "IMPLEMENTA",
                    str(node_a),
                    "--evidence",
                    "Implementa contrato",
                    "--dir",
                    str(repo),
                    "--json",
                ]
            )
            == 0
        )
        link_out = json.loads(capsys.readouterr().out)
        assert link_out["visibility"] == "private"
        assert link_out["payload"]["type"] == "relation"

        # CLI `mem graph` & `mem impact`
        assert (
            cli_main(["graph", str(node_a), "--direction", "in", "--dir", str(repo), "--json"]) == 0
        )
        graph_out = json.loads(capsys.readouterr().out)
        assert len(graph_out["relations"]) >= 3

        assert cli_main(["impact", str(node_a), "--dir", str(repo), "--json"]) == 0
        impact_out = json.loads(capsys.readouterr().out)
        assert {n["memory_id"] for n in impact_out["impacted"]} == {
            str(node_b),
            str(node_p),
            str(node_t),
            str(node_extra),
        }

        # Updating B marks incident relations as needs_revalidation -> dropped from active queries
        store.apply_event_page(
            binding,
            [_ev_mem(16, node_b, "B · Pilastras v2", kind="update", version=2, actor=actor)],
        )
        impact_after_edit = get_local_impact(store, memory_id=node_a, directory=repo)
        assert {n.memory_id for n in impact_after_edit.impacted} == {node_p, node_extra}

        # Deleting A purges incident relations completely
        store.apply_event_page(
            binding, [_ev_mem(17, node_a, "", kind="delete", version=2, actor=actor)]
        )
        with pytest.raises(NotFoundError):
            get_local_relations(store, memory_id=node_a, directory=repo)
        # Cursors never changed by graph/impact queries (only by apply_event_page)
        assert store.get_or_init_cursor(binding).applied_rev == 17


def test_traversal_truncation_at_30_neighbors() -> None:
    root = uuid4()
    pid = uuid4()
    many = [
        RelationRecord(
            relation_id=uuid4(),
            current_version=1,
            source_id=uuid4(),
            source_version=1,
            relation_type=RelationType.DEPENDE_DE,
            target_id=root,
            target_version=1,
            evidence=f"ev-{i}",
            author_username="gabriel",
            event_rev=i + 1,
            state=RelationState.ACTIVE,
            source_title=f"Node {i:02d}",
            source_type="component",
        )
        for i in range(35)
    ]

    result = traverse_impact(
        project_id=pid,
        generation=1,
        root_memory_id=root,
        applied_rev=35,
        load_incoming_edges=lambda tid, lim: many[:lim] if tid == root else [],
    )
    assert result.truncated is True
    assert len(result.impacted) == 30
    assert "truncado" in result.message


def test_sqlite_v3_migrates_cleanly_to_v5_and_no_server_deps(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(db_path))
    for stmt in _SCHEMA_V3_SQL.split(";"):
        if stmt.strip():
            conn.execute(stmt.strip())
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()

    with LocalMemoryStore(db_path) as store:
        ver = int(store._conn.execute("PRAGMA user_version").fetchone()[0])
        assert ver == SCHEMA_VERSION == 5
        tables = {
            str(r[0])
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "shared_relations" in tables

    for mod in (
        "mcpmemory.graph.models",
        "mcpmemory.graph.traversal",
        "mcpmemory.graph.sqlite_queries",
    ):
        importlib.import_module(mod)
        code = Path(sys.modules[mod].__file__ or "").read_text(encoding="utf-8")
        for pkg in ("fastapi", "sqlalchemy", "psycopg", "alembic"):
            assert f"import {pkg}" not in code
            assert f"from {pkg}" not in code

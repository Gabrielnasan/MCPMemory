"""Unit tests for F12 consistent snapshots, atomic install, CLI flags and restore script."""

from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as cli_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import (
    DATA_DIR_ENV,
    BindingMode,
    LocalMemoryStore,
    SharedEventRecord,
)
from mcpmemory.client.sync_service import bootstrap_from_snapshot, init_local_project
from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.domain.operations import MemoryPayload, MemoryType, OperationKind
from mcpmemory.domain.snapshot import compute_snapshot_digest


def _build_snapshot(
    project_id: UUID,
    *,
    generation: int = 1,
    snapshot_rev: int = 3,
    memories: list[dict[str, Any]] | None = None,
    relations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    mem_list = memories if memories is not None else []
    rel_list = relations if relations is not None else []
    return {
        "project_id": str(project_id),
        "generation": generation,
        "snapshot_rev": snapshot_rev,
        "project_state": "active",
        "memories": mem_list,
        "relations": rel_list,
        "snapshot_digest": compute_snapshot_digest(
            project_id=project_id,
            generation=generation,
            snapshot_rev=snapshot_rev,
            memories=mem_list,
            relations=rel_list,
        ),
    }


def test_compute_snapshot_digest_is_deterministic_and_sensitive() -> None:
    pid = uuid4()
    mem_a = {"memory_id": str(uuid4()), "title": "Arestas", "body": "v1"}
    mem_a_reordered = {"body": "v1", "title": "Arestas", "memory_id": mem_a["memory_id"]}
    d1 = compute_snapshot_digest(
        project_id=pid, generation=1, snapshot_rev=2, memories=[mem_a], relations=[]
    )
    d2 = compute_snapshot_digest(
        project_id=str(pid),
        generation=1,
        snapshot_rev=2,
        memories=[mem_a_reordered],
        relations=[],
    )
    d3 = compute_snapshot_digest(
        project_id=pid, generation=1, snapshot_rev=3, memories=[mem_a], relations=[]
    )
    assert d1 == d2
    assert len(d1) == 64
    assert d1 != d3


def test_install_consistent_snapshot_rejects_bad_payload_without_mutation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    pid = uuid4()
    author_id = uuid4()
    old_mem_id = uuid4()

    with LocalMemoryStore(tmp_path / "local.sqlite3") as store:
        binding = store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="gabriel",
            project_id=pid,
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
                    actor_id=author_id,
                    actor_username="gabriel",
                    memory_id=old_mem_id,
                    item_version=1,
                    base_rev=0,
                    memory_type="component",
                    title="Original",
                    body="Deve permanecer intacto",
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

        # Wrong project_id
        other_snap = _build_snapshot(uuid4(), snapshot_rev=5)
        with pytest.raises(ValidationDomainError) as exc1:
            store.install_consistent_snapshot(binding, other_snap)
        assert exc1.value.code == "invalid_snapshot"

        # Invalid structure
        with pytest.raises(ValidationDomainError) as exc2:
            store.install_consistent_snapshot(
                binding,
                {
                    "project_id": str(pid),
                    "generation": True,
                    "snapshot_rev": 2,
                    "memories": [],
                    "relations": [],
                    "snapshot_digest": "0" * 64,
                },
            )
        assert exc2.value.code == "invalid_snapshot"

        # Tampered digest
        tampered = _build_snapshot(pid, snapshot_rev=5)
        tampered["snapshot_digest"] = "f" * 64
        with pytest.raises(ValidationDomainError) as exc3:
            store.install_consistent_snapshot(binding, tampered)
        assert exc3.value.code == "invalid_snapshot"

        # Pre-existing state must remain completely untouched
        assert [m.memory_id for m in store.list_shared_memories(binding)] == [old_mem_id]
        assert store.get_or_init_cursor(binding).applied_rev == 1
        assert store.get_session_reviewed_rev(binding, "s1") == 1


def test_install_consistent_snapshot_replaces_shared_and_preserves_private_and_outbox(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    pid = uuid4()
    author_id = uuid4()
    old_mem_id = uuid4()
    node_a = uuid4()
    node_b = uuid4()
    tomb_c = uuid4()
    rel_id = uuid4()

    with LocalMemoryStore(tmp_path / "local.sqlite3") as store:
        binding = store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="gabriel",
            project_id=pid,
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        store.apply_event_page(
            binding,
            [
                SharedEventRecord(
                    rev=1,
                    generation=1,
                    operation_id=uuid4(),
                    kind="create",
                    actor_id=author_id,
                    actor_username="gabriel",
                    memory_id=old_mem_id,
                    item_version=1,
                    base_rev=0,
                    memory_type="note",
                    title="Obsoleto",
                    body="Substituído pela fotografia",
                    components=(),
                    task=None,
                    branch=None,
                    commit=None,
                    purged_at=None,
                    created_at="2026-12-29T09:00:00Z",
                )
            ],
        )
        store.set_session_reviewed_rev(binding, "s1", 1)
        note = store.create_private_note(
            binding,
            MemoryPayload(
                memory_type=MemoryType.NOTE,
                title="Rascunho privado",
                body="Nunca apagar no snapshot",
            ),
        )
        outbox = store.get_or_create_approved_outbox(
            binding,
            source_note_id=note.note_id,
            base_rev=1,
            kind=OperationKind.CREATE,
            memory_id=uuid4(),
            expected_version=None,
            payload=note.payload,
            approval_digest="digest-keep",
        )

        snapshot = _build_snapshot(
            pid,
            generation=2,
            snapshot_rev=4,
            memories=[
                {
                    "memory_id": str(node_a),
                    "current_version": 1,
                    "event_rev": 1,
                    "author_id": str(author_id),
                    "author_username": "gabriel",
                    "memory_type": "component",
                    "title": "Arestas",
                    "body": "validateEdge implementado",
                    "components": ["arestas"],
                    "task": "t1",
                    "branch": "main",
                    "commit_sha": None,
                    "exclusive_key": None,
                    "source_refs": [],
                    "state": "active",
                    "updated_at": "2026-12-29T10:00:00Z",
                },
                {
                    "memory_id": str(node_b),
                    "current_version": 1,
                    "event_rev": 2,
                    "author_id": str(author_id),
                    "author_username": "parceiro",
                    "memory_type": "component",
                    "title": "Pilastras",
                    "body": "Base das pilastras",
                    "components": ["pilastras"],
                    "task": "t2",
                    "branch": "main",
                    "commit_sha": None,
                    "exclusive_key": None,
                    "source_refs": [],
                    "state": "active",
                    "updated_at": "2026-12-29T10:01:00Z",
                },
                {
                    "memory_id": str(tomb_c),
                    "current_version": 2,
                    "event_rev": 3,
                    "author_id": str(author_id),
                    "author_username": "gabriel",
                    "memory_type": "note",
                    "title": None,
                    "body": None,
                    "components": [],
                    "task": None,
                    "branch": None,
                    "commit_sha": None,
                    "exclusive_key": None,
                    "source_refs": [],
                    "state": "deleted",
                    "updated_at": "2026-12-29T10:02:00Z",
                },
            ],
            relations=[
                {
                    "relation_id": str(rel_id),
                    "current_version": 1,
                    "source_id": str(node_b),
                    "source_version": 1,
                    "relation_type": "DEPENDE_DE",
                    "target_id": str(node_a),
                    "target_version": 1,
                    "evidence": "Pilastras usam arestas",
                    "author_username": "parceiro",
                    "event_rev": 4,
                    "state": "active",
                    "purged_at": None,
                    "updated_at": "2026-12-29T10:03:00Z",
                }
            ],
        )

        installed_rev = store.install_consistent_snapshot(binding, snapshot)
        assert installed_rev == 4

        rebound = store.resolve_binding(repo)
        assert rebound.generation == 2
        cursor = store.get_or_init_cursor(rebound)
        assert cursor.generation == 2
        assert cursor.applied_rev == 4
        assert cursor.last_known_head == 4
        assert store.get_session_reviewed_rev(rebound, "s1") is None
        assert store.list_shared_events(rebound) == []

        shared_ids = {m.memory_id for m in store.list_shared_memories(rebound)}
        assert old_mem_id not in shared_ids
        assert {node_a, node_b, tomb_c} == shared_ids

        # Private note and outbox strictly preserved under original binding
        assert [n.note_id for n in store.list_private_notes(binding)] == [note.note_id]
        assert [o.operation_id for o in store.list_outbox(binding)] == [outbox.operation_id]


def test_cli_from_snapshot_and_local_mode_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    local_repo = tmp_path / "local"
    remote_repo = tmp_path / "remote"
    local_repo.mkdir()
    remote_repo.mkdir()
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    save_credentials(
        StoredCredentials("https://mem.test", "mem_pat_testtoken_123456", "gabriel"),
        config_dir=cfg_dir,
    )

    pid = uuid4()
    snap = _build_snapshot(pid, generation=1, snapshot_rev=2)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/snapshot"):
            return httpx.Response(200, json=snap)
        if path.endswith("/status"):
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
        return httpx.Response(404)

    def factory(url: str, token: str, ca: str | None) -> MemoryApiClient:
        return MemoryApiClient(url, token, ca_cert=ca, transport=httpx.MockTransport(handler))

    with LocalMemoryStore() as store:
        init_local_project(store, directory=local_repo, name="Solo")
        with (
            factory("https://mem.test", "mem_pat_testtoken_123456", None) as client,
            pytest.raises(ValidationDomainError) as exc_info,
        ):
            bootstrap_from_snapshot(store, client, directory=local_repo)
        assert exc_info.value.code == "local_mode_only"

        store.save_binding(
            workspace_root=remote_repo,
            mode=BindingMode.REMOTE,
            server_key="https://mem.test",
            account_username="gabriel",
            project_id=pid,
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )

    assert (
        cli_main(["pull", "--from-snapshot", "--dir", str(remote_repo)], client_factory=factory)
        == 0
    )
    assert (
        cli_main(["sync", "--from-snapshot", "--dir", str(remote_repo)], client_factory=factory)
        == 0
    )
    out = capsys.readouterr().out
    assert "applied=2" in out
    assert "Sincronização: 2 -> 2" in out


def test_restore_script_contains_safety_and_ledger_guards() -> None:
    script = Path("docker/backup/restore.sh").read_text(encoding="utf-8")
    assert "MEM_CONFIRM_ISOLATED_RESTORE" in script
    assert "sha256sum -c" in script
    assert "pg_restore --list" in script
    assert "reapply-lifecycle" in script
    assert "verify-purged" in script

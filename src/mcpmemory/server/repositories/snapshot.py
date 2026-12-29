"""Read-only consistent project snapshot export with canonical SHA-256 integrity digest (F12)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.domain.errors import NotFoundError
from mcpmemory.domain.snapshot import compute_snapshot_digest

__all__ = ["ProjectSnapshot", "compute_snapshot_digest", "export_consistent_snapshot"]


@dataclass(frozen=True)
class ProjectSnapshot:
    """Consistent read-only snapshot of a project's current generation at `snapshot_rev`."""

    project_id: UUID
    generation: int
    snapshot_rev: int
    project_state: str
    memories: list[dict[str, Any]]
    relations: list[dict[str, Any]]
    snapshot_digest: str


def export_consistent_snapshot(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
) -> ProjectSnapshot:
    """Export a consistent snapshot in one RLS-scoped transaction.

    The server is the sole authority: no endpoint accepts a client-uploaded snapshot.
    """
    proj_row = connection.execute(
        text(
            """
            SELECT p.id, p.state, p.generation, p.head_rev
            FROM projects AS p
            JOIN project_memberships AS pm ON pm.project_id = p.id
            WHERE p.id = :project_id
              AND pm.user_id = :user_id
              AND p.state <> 'deleted'
            """
        ),
        {"project_id": project_id, "user_id": user_id},
    ).fetchone()
    if proj_row is None:
        raise NotFoundError("project_not_found", "Project not found.")

    generation = int(proj_row[2])
    snapshot_rev = int(proj_row[3])
    project_state = str(proj_row[1])

    mem_rows = connection.execute(
        text(
            """
            SELECT m.id, m.current_version, mv.event_rev, mv.author_id, u.username,
                   m.memory_type, mv.title, mv.body, mv.components, mv.task,
                   mv.branch, mv.commit_sha, mv.exclusive_key, mv.source_refs,
                   m.state, mv.purged_at, m.updated_at
            FROM memories AS m
            JOIN memory_versions AS mv
              ON mv.project_id = m.project_id
             AND mv.generation = m.generation
             AND mv.memory_id = m.id
             AND mv.version = m.current_version
            JOIN users AS u ON u.id = mv.author_id
            WHERE m.project_id = :project_id
              AND m.generation = :generation
            ORDER BY m.created_rev ASC, m.id ASC
            """
        ),
        {"project_id": project_id, "generation": generation},
    ).fetchall()

    memories: list[dict[str, Any]] = []
    for row in mem_rows:
        is_deleted = str(row[14]) == "deleted" or row[15] is not None
        components = list(row[8]) if isinstance(row[8], list) else []
        source_refs = list(row[13]) if isinstance(row[13], list) else []
        memories.append(
            {
                "memory_id": str(row[0]),
                "current_version": int(row[1]),
                "event_rev": int(row[2]),
                "author_id": str(row[3]),
                "author_username": str(row[4]),
                "memory_type": str(row[5]),
                "title": None if is_deleted else (str(row[6]) if row[6] is not None else None),
                "body": None if is_deleted else (str(row[7]) if row[7] is not None else None),
                "components": [] if is_deleted else [str(c) for c in components],
                "task": None if is_deleted else (str(row[9]) if row[9] is not None else None),
                "branch": None if is_deleted else (str(row[10]) if row[10] is not None else None),
                "commit_sha": (
                    None if is_deleted else (str(row[11]) if row[11] is not None else None)
                ),
                "exclusive_key": (
                    None if is_deleted else (str(row[12]) if row[12] is not None else None)
                ),
                "source_refs": [] if is_deleted else [str(r) for r in source_refs],
                "state": "deleted" if is_deleted else "active",
                "updated_at": row[16].isoformat()
                if hasattr(row[16], "isoformat")
                else str(row[16]),
            }
        )

    rel_rows = connection.execute(
        text(
            """
            SELECT relation_id, current_version, source_id, source_version,
                   relation_type, target_id, target_version, evidence,
                   author_username, event_rev, state, purged_at, updated_at
            FROM relations
            WHERE project_id = :project_id
              AND generation = :generation
            ORDER BY event_rev ASC, relation_id ASC
            """
        ),
        {"project_id": project_id, "generation": generation},
    ).fetchall()

    relations: list[dict[str, Any]] = []
    for row in rel_rows:
        is_deleted = str(row[10]) == "deleted" or row[11] is not None
        relations.append(
            {
                "relation_id": str(row[0]),
                "current_version": int(row[1]),
                "source_id": str(row[2]),
                "source_version": int(row[3]),
                "relation_type": str(row[4]),
                "target_id": str(row[5]),
                "target_version": int(row[6]),
                "evidence": None if is_deleted else (str(row[7]) if row[7] is not None else None),
                "author_username": str(row[8]),
                "event_rev": int(row[9]),
                "state": "deleted" if is_deleted else str(row[10]),
                "purged_at": row[11].isoformat() if hasattr(row[11], "isoformat") else row[11],
                "updated_at": row[12].isoformat()
                if hasattr(row[12], "isoformat")
                else str(row[12]),
            }
        )

    digest = compute_snapshot_digest(
        project_id=project_id,
        generation=generation,
        snapshot_rev=snapshot_rev,
        memories=memories,
        relations=relations,
    )
    return ProjectSnapshot(
        project_id=project_id,
        generation=generation,
        snapshot_rev=snapshot_rev,
        project_state=project_state,
        memories=memories,
        relations=relations,
        snapshot_digest=digest,
    )

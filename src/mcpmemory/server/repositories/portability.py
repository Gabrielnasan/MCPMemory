"""JSONL export and import with relation endpoint remapping and orphan reporting (F11)."""

import json
import uuid
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.domain.operations import (
    MemoryPayload,
    MemoryType,
    OperationKind,
    SubmitOperationCommand,
)
from mcpmemory.graph.models import RelationPayload, RelationType
from mcpmemory.server.repositories.operations import get_project_status, submit_operation

EXPORT_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class JsonlImportReport:
    """Summary of imported memories, remapped relations and skipped orphan relations."""

    imported_memories: int
    imported_relations: int
    orphan_relations: tuple[dict[str, object], ...]
    id_map: dict[str, str]


def _parse_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    return []


def export_project_jsonl(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
) -> list[dict[str, Any]]:
    """Export active memories and confirmed relations of the current generation as JSONL dicts."""
    status = get_project_status(connection, user_id=user_id, project_id=project_id)
    records: list[dict[str, Any]] = [
        {
            "record_type": "header",
            "schema_version": EXPORT_SCHEMA_VERSION,
            "project_id": str(project_id),
            "slug": status.slug,
            "generation": status.generation,
            "head_rev": status.head_rev,
        }
    ]

    mem_rows = connection.execute(
        text(
            """
            SELECT
                m.id, m.current_version, m.memory_type, e.actor_username,
                mv.title, mv.body, mv.components, mv.task, mv.branch, mv.commit_sha,
                mv.exclusive_key, mv.source_refs, m.updated_rev
            FROM memories AS m
            JOIN memory_versions AS mv
              ON mv.project_id = m.project_id
             AND mv.generation = m.generation
             AND mv.memory_id = m.id
             AND mv.version = m.current_version
            JOIN events AS e
              ON e.project_id = m.project_id
             AND e.generation = m.generation
             AND e.rev = m.updated_rev
            WHERE m.project_id = :project_id
              AND m.generation = :generation
              AND m.state = 'active'
              AND m.memory_type <> 'relation'
              AND mv.purged_at IS NULL
            ORDER BY m.created_rev ASC, m.id ASC
            """
        ),
        {"project_id": project_id, "generation": status.generation},
    ).fetchall()
    for row in mem_rows:
        records.append(
            {
                "record_type": "memory",
                "visibility": "shared",
                "memory_id": str(row[0]),
                "version": int(row[1]),
                "type": str(row[2]),
                "author_username": str(row[3]),
                "title": str(row[4]),
                "body": str(row[5]),
                "components": _parse_str_list(row[6]),
                "task": str(row[7]) if row[7] is not None else None,
                "branch": str(row[8]) if row[8] is not None else None,
                "commit": str(row[9]) if row[9] is not None else None,
                "exclusive_key": str(row[10]) if row[10] is not None else None,
                "source_refs": _parse_str_list(row[11]),
                "event_rev": int(row[12]),
            }
        )

    rel_rows = connection.execute(
        text(
            """
            SELECT
                r.relation_id, r.source_id, r.source_version, r.relation_type,
                r.target_id, r.target_version, r.evidence, r.author_username, r.event_rev
            FROM relations AS r
            WHERE r.project_id = :project_id
              AND r.generation = :generation
              AND r.state = 'active'
            ORDER BY r.event_rev ASC, r.relation_id ASC
            """
        ),
        {"project_id": project_id, "generation": status.generation},
    ).fetchall()
    for row in rel_rows:
        records.append(
            {
                "record_type": "relation",
                "visibility": "shared",
                "relation_id": str(row[0]),
                "source_id": str(row[1]),
                "source_version": int(row[2]),
                "relation_type": str(row[3]),
                "target_id": str(row[4]),
                "target_version": int(row[5]),
                "evidence": str(row[6]),
                "author_username": str(row[7]),
                "event_rev": int(row[8]),
            }
        )
    return records


def format_jsonl(records: list[dict[str, Any]]) -> str:
    """Serialize export dicts into newline-delimited JSON text."""
    return "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records) + "\n"


def parse_jsonl(raw_text: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON export text into validated dict entries."""
    records: list[dict[str, Any]] = []
    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValidationDomainError(
                "invalid_jsonl",
                f"Invalid JSON at line {line_no}: {exc}",
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationDomainError(
                "invalid_jsonl",
                f"Expected JSON object at line {line_no}.",
            )
        records.append(parsed)
    return records


def import_project_jsonl(
    connection: Connection,
    *,
    actor_user_id: UUID,
    actor_username: str,
    project_id: UUID,
    records: list[dict[str, Any]],
) -> JsonlImportReport:
    """Import memories first, then remap relation endpoints; report orphans without failing."""
    status = get_project_status(connection, user_id=actor_user_id, project_id=project_id)
    generation = status.generation
    head_rev = status.head_rev
    id_map: dict[str, str] = {}
    new_version_map: dict[UUID, int] = {}
    memory_items: list[dict[str, Any]] = []
    relation_items: list[dict[str, Any]] = []

    for rec in records:
        kind = str(rec.get("record_type", ""))
        if kind == "header":
            schema_ver = rec.get("schema_version")
            if schema_ver != EXPORT_SCHEMA_VERSION:
                raise ValidationDomainError(
                    "unsupported_export_schema",
                    f"Unsupported JSONL schema_version: {schema_ver}.",
                )
        elif kind == "memory":
            memory_items.append(rec)
        elif kind == "relation":
            relation_items.append(rec)

    imported_memories = 0
    for item in memory_items:
        old_id = str(item.get("memory_id", ""))
        new_id = uuid.uuid4()
        payload = MemoryPayload(
            memory_type=MemoryType(str(item.get("type", "note"))),
            title=str(item["title"]),
            body=str(item["body"]),
            components=tuple(_parse_str_list(item.get("components", []))),
            task=str(item["task"]) if item.get("task") is not None else None,
            branch=str(item["branch"]) if item.get("branch") is not None else None,
            commit=str(item["commit"]) if item.get("commit") is not None else None,
            exclusive_key=(
                str(item["exclusive_key"]) if item.get("exclusive_key") is not None else None
            ),
            source_refs=tuple(_parse_str_list(item.get("source_refs", []))),
        )
        receipt = submit_operation(
            connection,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
            project_id=project_id,
            command=SubmitOperationCommand(
                operation_id=uuid.uuid4(),
                generation=generation,
                base_rev=head_rev,
                kind=OperationKind.CREATE,
                memory_id=new_id,
                payload=payload,
            ),
        )
        head_rev = receipt.head_at_commit
        if old_id:
            id_map[old_id] = str(new_id)
        new_version_map[new_id] = receipt.item_version
        imported_memories += 1

    imported_relations = 0
    orphans: list[dict[str, object]] = []
    for rel in relation_items:
        old_src = str(rel.get("source_id", ""))
        old_tgt = str(rel.get("target_id", ""))
        new_src_str = id_map.get(old_src)
        new_tgt_str = id_map.get(old_tgt)
        if new_src_str is None or new_tgt_str is None:
            orphans.append(
                {
                    "relation_id": str(rel.get("relation_id", "")),
                    "source_id": old_src,
                    "target_id": old_tgt,
                    "relation_type": str(rel.get("relation_type", "")),
                    "reason": "missing_endpoint_in_import",
                }
            )
            continue
        new_src = UUID(new_src_str)
        new_tgt = UUID(new_tgt_str)
        rel_type = RelationType(str(rel["relation_type"]))
        evidence = str(rel["evidence"])
        rel_payload = RelationPayload(
            source_id=new_src,
            source_version=new_version_map[new_src],
            relation_type=rel_type,
            target_id=new_tgt,
            target_version=new_version_map[new_tgt],
            evidence=evidence,
        )
        receipt = submit_operation(
            connection,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
            project_id=project_id,
            command=SubmitOperationCommand(
                operation_id=uuid.uuid4(),
                generation=generation,
                base_rev=head_rev,
                kind=OperationKind.CREATE,
                memory_id=uuid.uuid4(),
                payload=MemoryPayload(
                    memory_type=MemoryType.RELATION,
                    title=f"{rel_type.value}: {evidence}"[:120],
                    body=evidence,
                    relation=rel_payload,
                ),
            ),
        )
        head_rev = receipt.head_at_commit
        imported_relations += 1

    return JsonlImportReport(
        imported_memories=imported_memories,
        imported_relations=imported_relations,
        orphan_relations=tuple(orphans),
        id_map=id_map,
    )

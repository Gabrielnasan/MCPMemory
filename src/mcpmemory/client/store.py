"""Local SQLite store isolating private notes, outbox, shared events and session reviews."""

import json
import os
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from mcpmemory.client.credentials import resolve_config_dir
from mcpmemory.domain.errors import ConflictError, NotFoundError, ValidationDomainError
from mcpmemory.domain.operations import (
    MemoryPayload,
    MemoryState,
    MemoryType,
    OperationKind,
    normalize_exclusive_key,
)
from mcpmemory.graph.models import RelationPayload

DATA_DIR_ENV = "MEM_DATA_DIR"
SESSION_ID_ENV = "MEM_SESSION_ID"
LOCAL_SERVER_KEY = "local://"
LOCAL_ACCOUNT_USERNAME = "local"
DEFAULT_SESSION_ID = "tty-default"
SCHEMA_VERSION = 6

_SCHEMA_V3_SQL = """
CREATE TABLE IF NOT EXISTS directory_bindings (
    workspace_root TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('local', 'remote')),
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_slug TEXT NOT NULL,
    project_name TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS private_notes (
    note_id TEXT PRIMARY KEY,
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
    memory_type TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    components_json TEXT NOT NULL,
    task TEXT,
    branch TEXT,
    commit_sha TEXT,
    exclusive_key TEXT,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    target_memory_id TEXT,
    expected_version INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox_operations (
    operation_id TEXT PRIMARY KEY,
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
    kind TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    expected_version INTEGER,
    source_note_id TEXT,
    payload_json TEXT,
    approval_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('approved', 'published_pending_sync', 'synced', 'quarantined')
    ),
    event_rev INTEGER,
    receipt_json TEXT,
    conflict_code TEXT,
    conflict_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_scope_source
    ON outbox_operations (
        server_key, account_username, project_id, generation, source_note_id, approval_digest
    );

CREATE TABLE IF NOT EXISTS shared_events (
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    rev INTEGER NOT NULL CHECK (rev >= 1),
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor_username TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    item_version INTEGER NOT NULL CHECK (item_version >= 1),
    base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
    memory_type TEXT NOT NULL,
    title TEXT,
    body TEXT,
    components_json TEXT NOT NULL,
    task TEXT,
    branch TEXT,
    commit_sha TEXT,
    exclusive_key TEXT,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    purged_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (server_key, account_username, project_id, generation, rev)
);

CREATE TABLE IF NOT EXISTS shared_memories (
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    memory_id TEXT NOT NULL,
    current_version INTEGER NOT NULL CHECK (current_version >= 1),
    event_rev INTEGER NOT NULL CHECK (event_rev >= 1),
    author_id TEXT NOT NULL,
    author_username TEXT NOT NULL,
    memory_type TEXT NOT NULL,
    title TEXT,
    body TEXT,
    components_json TEXT NOT NULL,
    task TEXT,
    branch TEXT,
    commit_sha TEXT,
    exclusive_key TEXT,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK (state IN ('active', 'deleted')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (server_key, account_username, project_id, generation, memory_id)
);

CREATE TABLE IF NOT EXISTS sync_cursors (
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    applied_rev INTEGER NOT NULL DEFAULT 0 CHECK (applied_rev >= 0),
    last_known_head INTEGER NOT NULL DEFAULT 0 CHECK (last_known_head >= 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (server_key, account_username, project_id)
);

CREATE TABLE IF NOT EXISTS session_reviews (
    session_id TEXT NOT NULL,
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    reviewed_rev INTEGER NOT NULL CHECK (reviewed_rev >= 0),
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (session_id, server_key, account_username, project_id, generation)
);

CREATE TABLE IF NOT EXISTS client_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_state (
    session_id TEXT NOT NULL,
    server_key TEXT NOT NULL,
    account_username TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    device_id TEXT NOT NULL,
    workspace_root TEXT NOT NULL,
    offline_override_enabled INTEGER NOT NULL DEFAULT 0 CHECK (offline_override_enabled IN (0, 1)),
    offline_base_rev INTEGER,
    offline_reason TEXT,
    offline_needs_reconciliation INTEGER NOT NULL DEFAULT 0
        CHECK (offline_needs_reconciliation IN (0, 1)),
    optional_capture_paused INTEGER NOT NULL DEFAULT 0 CHECK (optional_capture_paused IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, server_key, account_username, project_id, generation)
);
"""

_MIGRATE_V5_TO_V6_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_embeddings (
        scope_kind TEXT NOT NULL CHECK (scope_kind IN ('shared', 'private')),
        server_key TEXT NOT NULL,
        account_username TEXT NOT NULL,
        project_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        item_id TEXT NOT NULL,
        item_version INTEGER NOT NULL CHECK (item_version >= 1),
        content_hash TEXT NOT NULL,
        model_name TEXT NOT NULL,
        model_revision TEXT NOT NULL,
        dimensions INTEGER NOT NULL CHECK (dimensions >= 1 AND dimensions <= 4096),
        normalized INTEGER NOT NULL DEFAULT 1 CHECK (normalized = 1),
        vector_json TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (
            scope_kind, server_key, account_username, project_id, generation,
            item_id, model_name, model_revision
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_embeddings_lookup
        ON memory_embeddings (
            scope_kind, server_key, account_username, project_id, generation,
            model_name, model_revision, dimensions
        )
    """,
)

_MIGRATE_V4_TO_V5_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS shared_relations (
        server_key TEXT NOT NULL,
        account_username TEXT NOT NULL,
        project_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        relation_id TEXT NOT NULL,
        current_version INTEGER NOT NULL CHECK (current_version >= 1),
        source_id TEXT NOT NULL,
        source_version INTEGER NOT NULL CHECK (source_version >= 1),
        relation_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        target_version INTEGER NOT NULL CHECK (target_version >= 1),
        evidence TEXT,
        author_username TEXT NOT NULL,
        event_rev INTEGER NOT NULL CHECK (event_rev >= 1),
        state TEXT NOT NULL CHECK (state IN ('active', 'needs_revalidation', 'deleted')),
        purged_at TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (server_key, account_username, project_id, generation, relation_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_shared_relations_source
        ON shared_relations (
            server_key, account_username, project_id, generation, source_id, relation_type
        )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_shared_relations_target
        ON shared_relations (
            server_key, account_username, project_id, generation, target_id, relation_type
        )
    """,
)

_MIGRATE_V3_TO_V4_STATEMENTS: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS shared_memories_fts USING fts5(
        server_key UNINDEXED,
        account_username UNINDEXED,
        project_id UNINDEXED,
        generation UNINDEXED,
        memory_id UNINDEXED,
        title,
        components_text,
        task,
        body,
        tokenize = "unicode61 tokenchars '_.:/-'"
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS private_notes_fts USING fts5(
        server_key UNINDEXED,
        account_username UNINDEXED,
        project_id UNINDEXED,
        generation UNINDEXED,
        note_id UNINDEXED,
        title,
        components_text,
        task,
        body,
        tokenize = "unicode61 tokenchars '_.:/-'"
    )
    """,
)

_MIGRATE_V2_TO_V3_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS client_metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS session_state (
        session_id TEXT NOT NULL,
        server_key TEXT NOT NULL,
        account_username TEXT NOT NULL,
        project_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        device_id TEXT NOT NULL,
        workspace_root TEXT NOT NULL,
        offline_override_enabled INTEGER NOT NULL DEFAULT 0
            CHECK (offline_override_enabled IN (0, 1)),
        offline_base_rev INTEGER,
        offline_reason TEXT,
        offline_needs_reconciliation INTEGER NOT NULL DEFAULT 0
            CHECK (offline_needs_reconciliation IN (0, 1)),
        optional_capture_paused INTEGER NOT NULL DEFAULT 0
            CHECK (optional_capture_paused IN (0, 1)),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (session_id, server_key, account_username, project_id, generation)
    )
    """,
)

_MIGRATE_V1_TO_V2_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE private_notes ADD COLUMN exclusive_key TEXT",
    "ALTER TABLE private_notes ADD COLUMN source_refs_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE private_notes ADD COLUMN target_memory_id TEXT",
    "ALTER TABLE private_notes ADD COLUMN expected_version INTEGER",
    "ALTER TABLE shared_events ADD COLUMN exclusive_key TEXT",
    "ALTER TABLE shared_events ADD COLUMN source_refs_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE shared_memories ADD COLUMN exclusive_key TEXT",
    "ALTER TABLE shared_memories ADD COLUMN source_refs_json TEXT NOT NULL DEFAULT '[]'",
    """
    CREATE TABLE outbox_operations_v2 (
        operation_id TEXT PRIMARY KEY,
        server_key TEXT NOT NULL,
        account_username TEXT NOT NULL,
        project_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
        kind TEXT NOT NULL,
        memory_id TEXT NOT NULL,
        expected_version INTEGER,
        source_note_id TEXT,
        payload_json TEXT,
        approval_digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK (
            state IN ('approved', 'published_pending_sync', 'synced', 'quarantined')
        ),
        event_rev INTEGER,
        receipt_json TEXT,
        conflict_code TEXT,
        conflict_message TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    INSERT INTO outbox_operations_v2 (
        operation_id, server_key, account_username, project_id, generation,
        base_rev, kind, memory_id, expected_version, source_note_id, payload_json,
        approval_digest, state, event_rev, receipt_json, conflict_code,
        conflict_message, created_at, updated_at
    )
    SELECT
        operation_id, server_key, account_username, project_id, generation,
        base_rev, kind, memory_id, NULL, source_note_id, payload_json,
        approval_digest, state, event_rev, receipt_json, NULL,
        NULL, created_at, updated_at
    FROM outbox_operations
    """,
    "DROP TABLE outbox_operations",
    "ALTER TABLE outbox_operations_v2 RENAME TO outbox_operations",
    """
    CREATE INDEX IF NOT EXISTS idx_outbox_scope_source
        ON outbox_operations (
            server_key, account_username, project_id, generation, source_note_id, approval_digest
        )
    """,
)


class BindingMode(StrEnum):
    """Operating mode of a local workspace binding."""

    LOCAL = "local"
    REMOTE = "remote"


class OutboxState(StrEnum):
    """Lifecycle state of an approved client operation in the local outbox."""

    APPROVED = "approved"
    PUBLISHED_PENDING_SYNC = "published_pending_sync"
    SYNCED = "synced"
    QUARANTINED = "quarantined"


@dataclass(frozen=True)
class DirectoryBinding:
    """Trusted local association between a workspace directory and a project."""

    workspace_root: str
    mode: BindingMode
    server_key: str
    account_username: str
    project_id: UUID
    project_slug: str
    project_name: str
    generation: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SyncCursorRecord:
    """Local contiguous sync cursor scoped by server, account and project."""

    server_key: str
    account_username: str
    project_id: UUID
    generation: int
    applied_rev: int
    last_known_head: int
    updated_at: str


@dataclass(frozen=True)
class SessionStateRecord:
    """Per-session device binding, offline exception state and optional capture flag."""

    session_id: str
    server_key: str
    account_username: str
    project_id: UUID
    generation: int
    device_id: str
    workspace_root: str
    offline_override_enabled: bool
    offline_base_rev: int | None
    offline_reason: str | None
    offline_needs_reconciliation: bool
    optional_capture_paused: bool
    updated_at: str


@dataclass(frozen=True)
class PrivateNoteRecord:
    """Strictly local draft or private note stored in SQLite."""

    note_id: UUID
    server_key: str
    account_username: str
    project_id: UUID
    generation: int
    base_rev: int
    payload: MemoryPayload
    created_at: str
    updated_at: str
    target_memory_id: UUID | None = None
    expected_version: int | None = None


@dataclass(frozen=True)
class OutboxRecord:
    """Immutable approved snapshot queued for publication, receipt reconciliation or quarantine."""

    operation_id: UUID
    server_key: str
    account_username: str
    project_id: UUID
    generation: int
    base_rev: int
    kind: OperationKind
    memory_id: UUID
    source_note_id: UUID | None
    payload: MemoryPayload | None
    approval_digest: str
    state: OutboxState
    event_rev: int | None
    receipt: dict[str, Any] | None
    created_at: str
    updated_at: str
    expected_version: int | None = None
    conflict_code: str | None = None
    conflict_message: str | None = None


@dataclass(frozen=True)
class SharedEventRecord:
    """Ordered project event persisted in the local SQLite mirror."""

    rev: int
    generation: int
    operation_id: UUID
    kind: str
    actor_id: UUID
    actor_username: str
    memory_id: UUID
    item_version: int
    base_rev: int
    memory_type: str
    title: str | None
    body: str | None
    components: tuple[str, ...]
    task: str | None
    branch: str | None
    commit: str | None
    purged_at: str | None
    created_at: str
    exclusive_key: str | None = None
    source_refs: tuple[str, ...] = ()
    relation: RelationPayload | None = None


@dataclass(frozen=True)
class SharedMemoryRecord:
    """Materialized shared memory projection maintained in local SQLite."""

    memory_id: UUID
    current_version: int
    event_rev: int
    author_id: UUID
    author_username: str
    memory_type: str
    title: str | None
    body: str | None
    components: tuple[str, ...]
    task: str | None
    branch: str | None
    commit: str | None
    state: MemoryState
    updated_at: str
    exclusive_key: str | None = None
    source_refs: tuple[str, ...] = ()
    relation: RelationPayload | None = None


_UNSET: Any = object()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def resolve_data_dir(config_dir: Path | None = None) -> Path:
    """Return the user-scoped directory holding local SQLite data."""
    explicit = os.environ.get(DATA_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return (config_dir or resolve_config_dir()) / "data"


def sqlite_db_path(config_dir: Path | None = None) -> Path:
    """Return the path to the local SQLite memory database."""
    return resolve_data_dir(config_dir) / "memory.sqlite3"


def resolve_session_id(explicit_session_id: str | None = None) -> str:
    """Resolve the current AI session identifier used to scope `reviewed` markers."""
    if explicit_session_id is not None and explicit_session_id.strip():
        return explicit_session_id.strip()
    env_value = os.environ.get(SESSION_ID_ENV, "").strip()
    if env_value:
        return env_value
    return DEFAULT_SESSION_ID


def normalize_workspace_dir(directory: Path | None = None) -> Path:
    """Resolve a workspace directory to a normalized absolute path string."""
    return (directory or Path.cwd()).expanduser().resolve()


def _parse_json_str_list(raw_json: str | None) -> tuple[str, ...]:
    if not raw_json:
        return ()
    parsed = json.loads(raw_json)
    if isinstance(parsed, list):
        return tuple(str(item) for item in parsed)
    return ()


def _row_optional_str(row: sqlite3.Row, column: str) -> str | None:
    try:
        value = row[column]
    except IndexError:
        return None
    return str(value) if value is not None else None


def _parse_relation_json(raw_json: str | None) -> RelationPayload | None:
    if not raw_json:
        return None
    parsed = json.loads(raw_json)
    if isinstance(parsed, dict):
        return RelationPayload.from_dict(parsed)
    return None


def _payload_from_columns(
    *,
    memory_type: str,
    title: str,
    body: str,
    components_json: str,
    task: str | None,
    branch: str | None,
    commit_sha: str | None,
    exclusive_key: str | None,
    source_refs_json: str | None,
    relation_json: str | None = None,
) -> MemoryPayload:
    return MemoryPayload(
        memory_type=MemoryType(memory_type),
        title=title,
        body=body,
        components=_parse_json_str_list(components_json),
        task=task,
        branch=branch,
        commit=commit_sha,
        exclusive_key=exclusive_key,
        source_refs=_parse_json_str_list(source_refs_json),
        relation=_parse_relation_json(relation_json),
    )


def _payload_from_json(payload_json: str | None) -> MemoryPayload | None:
    if payload_json is None:
        return None
    raw = json.loads(payload_json)
    raw_components = raw.get("components", [])
    components = (
        tuple(str(item) for item in raw_components) if isinstance(raw_components, list) else ()
    )
    raw_refs = raw.get("source_refs", [])
    source_refs = tuple(str(item) for item in raw_refs) if isinstance(raw_refs, list) else ()
    raw_rel = raw.get("relation")
    relation = RelationPayload.from_dict(raw_rel) if isinstance(raw_rel, dict) else None
    return MemoryPayload(
        memory_type=MemoryType(str(raw["type"])),
        title=str(raw["title"]),
        body=str(raw["body"]),
        components=components,
        task=str(raw["task"]) if raw.get("task") is not None else None,
        branch=str(raw["branch"]) if raw.get("branch") is not None else None,
        commit=str(raw["commit"]) if raw.get("commit") is not None else None,
        exclusive_key=str(raw["exclusive_key"]) if raw.get("exclusive_key") is not None else None,
        source_refs=source_refs,
        relation=relation,
    )


def _binding_from_row(row: sqlite3.Row) -> DirectoryBinding:
    return DirectoryBinding(
        workspace_root=str(row["workspace_root"]),
        mode=BindingMode(str(row["mode"])),
        server_key=str(row["server_key"]),
        account_username=str(row["account_username"]),
        project_id=UUID(str(row["project_id"])),
        project_slug=str(row["project_slug"]),
        project_name=str(row["project_name"]),
        generation=int(row["generation"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _private_note_from_row(row: sqlite3.Row) -> PrivateNoteRecord:
    return PrivateNoteRecord(
        note_id=UUID(str(row["note_id"])),
        server_key=str(row["server_key"]),
        account_username=str(row["account_username"]),
        project_id=UUID(str(row["project_id"])),
        generation=int(row["generation"]),
        base_rev=int(row["base_rev"]),
        payload=_payload_from_columns(
            memory_type=str(row["memory_type"]),
            title=str(row["title"]),
            body=str(row["body"]),
            components_json=str(row["components_json"]),
            task=str(row["task"]) if row["task"] is not None else None,
            branch=str(row["branch"]) if row["branch"] is not None else None,
            commit_sha=str(row["commit_sha"]) if row["commit_sha"] is not None else None,
            exclusive_key=str(row["exclusive_key"]) if row["exclusive_key"] is not None else None,
            source_refs_json=str(row["source_refs_json"])
            if row["source_refs_json"] is not None
            else None,
            relation_json=_row_optional_str(row, "relation_json"),
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        target_memory_id=UUID(str(row["target_memory_id"]))
        if row["target_memory_id"] is not None
        else None,
        expected_version=int(row["expected_version"])
        if row["expected_version"] is not None
        else None,
    )


def _outbox_from_row(row: sqlite3.Row) -> OutboxRecord:
    raw_receipt = row["receipt_json"]
    receipt = json.loads(str(raw_receipt)) if raw_receipt is not None else None
    raw_payload = row["payload_json"]
    return OutboxRecord(
        operation_id=UUID(str(row["operation_id"])),
        server_key=str(row["server_key"]),
        account_username=str(row["account_username"]),
        project_id=UUID(str(row["project_id"])),
        generation=int(row["generation"]),
        base_rev=int(row["base_rev"]),
        kind=OperationKind(str(row["kind"])),
        memory_id=UUID(str(row["memory_id"])),
        source_note_id=UUID(str(row["source_note_id"]))
        if row["source_note_id"] is not None
        else None,
        payload=_payload_from_json(str(raw_payload)) if raw_payload is not None else None,
        approval_digest=str(row["approval_digest"]),
        state=OutboxState(str(row["state"])),
        event_rev=int(row["event_rev"]) if row["event_rev"] is not None else None,
        receipt=receipt if isinstance(receipt, dict) else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        expected_version=int(row["expected_version"])
        if row["expected_version"] is not None
        else None,
        conflict_code=str(row["conflict_code"]) if row["conflict_code"] is not None else None,
        conflict_message=str(row["conflict_message"])
        if row["conflict_message"] is not None
        else None,
    )


def _shared_event_from_row(row: sqlite3.Row) -> SharedEventRecord:
    return SharedEventRecord(
        rev=int(row["rev"]),
        generation=int(row["generation"]),
        operation_id=UUID(str(row["operation_id"])),
        kind=str(row["kind"]),
        actor_id=UUID(str(row["actor_id"])),
        actor_username=str(row["actor_username"]),
        memory_id=UUID(str(row["memory_id"])),
        item_version=int(row["item_version"]),
        base_rev=int(row["base_rev"]),
        memory_type=str(row["memory_type"]),
        title=str(row["title"]) if row["title"] is not None else None,
        body=str(row["body"]) if row["body"] is not None else None,
        components=_parse_json_str_list(str(row["components_json"])),
        task=str(row["task"]) if row["task"] is not None else None,
        branch=str(row["branch"]) if row["branch"] is not None else None,
        commit=str(row["commit_sha"]) if row["commit_sha"] is not None else None,
        purged_at=str(row["purged_at"]) if row["purged_at"] is not None else None,
        created_at=str(row["created_at"]),
        exclusive_key=str(row["exclusive_key"]) if row["exclusive_key"] is not None else None,
        source_refs=_parse_json_str_list(
            str(row["source_refs_json"]) if row["source_refs_json"] is not None else None
        ),
        relation=_parse_relation_json(_row_optional_str(row, "relation_json")),
    )


def _shared_memory_from_row(row: sqlite3.Row) -> SharedMemoryRecord:
    return SharedMemoryRecord(
        memory_id=UUID(str(row["memory_id"])),
        current_version=int(row["current_version"]),
        event_rev=int(row["event_rev"]),
        author_id=UUID(str(row["author_id"])),
        author_username=str(row["author_username"]),
        memory_type=str(row["memory_type"]),
        title=str(row["title"]) if row["title"] is not None else None,
        body=str(row["body"]) if row["body"] is not None else None,
        components=_parse_json_str_list(str(row["components_json"])),
        task=str(row["task"]) if row["task"] is not None else None,
        branch=str(row["branch"]) if row["branch"] is not None else None,
        commit=str(row["commit_sha"]) if row["commit_sha"] is not None else None,
        state=MemoryState(str(row["state"])),
        updated_at=str(row["updated_at"]),
        exclusive_key=str(row["exclusive_key"]) if row["exclusive_key"] is not None else None,
        source_refs=_parse_json_str_list(
            str(row["source_refs_json"]) if row["source_refs_json"] is not None else None
        ),
        relation=_parse_relation_json(_row_optional_str(row, "relation_json")),
    )


def _events_match(existing: SharedEventRecord, incoming: SharedEventRecord) -> bool:
    if (
        existing.rev != incoming.rev
        or existing.generation != incoming.generation
        or existing.operation_id != incoming.operation_id
        or existing.kind != incoming.kind
        or existing.actor_id != incoming.actor_id
        or existing.memory_id != incoming.memory_id
        or existing.item_version != incoming.item_version
        or existing.base_rev != incoming.base_rev
        or existing.memory_type != incoming.memory_type
    ):
        return False
    # If both are purged tombstones (including retroactive purges), content is intentionally null.
    if existing.purged_at is not None and incoming.purged_at is not None:
        return True
    return (
        existing.purged_at == incoming.purged_at
        and existing.title == incoming.title
        and existing.body == incoming.body
        and existing.components == incoming.components
        and existing.exclusive_key == incoming.exclusive_key
        and existing.source_refs == incoming.source_refs
    )


class LocalMemoryStore:
    """Thread-safe-by-transaction local SQLite database for the `mem` client."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or sqlite_db_path()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            timeout=5.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._ensure_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "LocalMemoryStore":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _ensure_schema(self) -> None:
        row = self._conn.execute("PRAGMA user_version").fetchone()
        current_version = int(row[0]) if row is not None else 0
        if current_version == SCHEMA_VERSION:
            return
        if current_version > SCHEMA_VERSION:
            raise ConflictError(
                "unsupported_local_schema",
                f"Versão de banco SQLite local não suportada: {current_version}.",
            )
        with self._transaction() as conn:
            if current_version == 0:
                for statement in _SCHEMA_V3_SQL.split(";"):
                    sql = statement.strip()
                    if sql:
                        conn.execute(sql)
                for statement in _MIGRATE_V3_TO_V4_STATEMENTS:
                    conn.execute(statement.strip())
                self._apply_v5_migration(conn)
                for statement in _MIGRATE_V5_TO_V6_STATEMENTS:
                    conn.execute(statement.strip())
            else:
                if current_version == 1:
                    for statement in _MIGRATE_V1_TO_V2_STATEMENTS:
                        conn.execute(statement.strip())
                if current_version <= 2:
                    for statement in _MIGRATE_V2_TO_V3_STATEMENTS:
                        conn.execute(statement.strip())
                if current_version <= 3:
                    for statement in _MIGRATE_V3_TO_V4_STATEMENTS:
                        conn.execute(statement.strip())
                    self._backfill_fts_indexes(conn)
                if current_version <= 4:
                    self._apply_v5_migration(conn)
                if current_version <= 5:
                    for statement in _MIGRATE_V5_TO_V6_STATEMENTS:
                        conn.execute(statement.strip())
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _apply_v5_migration(conn: sqlite3.Connection) -> None:
        existing_tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        for table in ("private_notes", "shared_events", "shared_memories"):
            if table in existing_tables:
                cols = {
                    str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if "relation_json" not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN relation_json TEXT")
        for statement in _MIGRATE_V4_TO_V5_STATEMENTS:
            conn.execute(statement.strip())

    @staticmethod
    def _delete_shared_fts(
        conn: sqlite3.Connection,
        binding: DirectoryBinding,
        memory_id: str,
    ) -> None:
        conn.execute(
            """
            DELETE FROM shared_memories_fts
            WHERE server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ? AND memory_id = ?
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                str(binding.generation),
                memory_id,
            ),
        )

    @staticmethod
    def _upsert_shared_fts(
        conn: sqlite3.Connection,
        binding: DirectoryBinding,
        *,
        memory_id: str,
        title: str | None,
        body: str | None,
        components: Sequence[str],
        task: str | None,
        is_deleted: bool,
    ) -> None:
        LocalMemoryStore._delete_shared_fts(conn, binding, memory_id)
        if is_deleted or title is None or body is None:
            return
        conn.execute(
            """
            INSERT INTO shared_memories_fts (
                server_key, account_username, project_id, generation,
                memory_id, title, components_text, task, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                str(binding.generation),
                memory_id,
                title,
                " ".join(components),
                task or "",
                body,
            ),
        )

    @staticmethod
    def _delete_private_fts(
        conn: sqlite3.Connection,
        binding: DirectoryBinding,
        note_id: str,
    ) -> None:
        conn.execute(
            """
            DELETE FROM private_notes_fts
            WHERE server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ? AND note_id = ?
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                str(binding.generation),
                note_id,
            ),
        )

    @staticmethod
    def _upsert_private_fts(
        conn: sqlite3.Connection,
        binding: DirectoryBinding,
        *,
        note_id: str,
        payload: MemoryPayload,
    ) -> None:
        LocalMemoryStore._delete_private_fts(conn, binding, note_id)
        conn.execute(
            """
            INSERT INTO private_notes_fts (
                server_key, account_username, project_id, generation,
                note_id, title, components_text, task, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                str(binding.generation),
                note_id,
                payload.title,
                " ".join(payload.components),
                payload.task or "",
                payload.body,
            ),
        )

    @staticmethod
    def _backfill_fts_indexes(conn: sqlite3.Connection) -> None:
        existing_tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        conn.execute("DELETE FROM shared_memories_fts")
        if "shared_memories" in existing_tables:
            shared_rows = conn.execute(
                """
                SELECT server_key, account_username, project_id, generation, memory_id,
                       title, components_json, task, body
                FROM shared_memories
                WHERE state = 'active' AND title IS NOT NULL AND body IS NOT NULL
                """
            ).fetchall()
            for row in shared_rows:
                comps = _parse_json_str_list(str(row["components_json"]))
                conn.execute(
                    """
                    INSERT INTO shared_memories_fts (
                        server_key, account_username, project_id, generation,
                        memory_id, title, components_text, task, body
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(row["server_key"]),
                        str(row["account_username"]),
                        str(row["project_id"]),
                        str(row["generation"]),
                        str(row["memory_id"]),
                        str(row["title"]),
                        " ".join(comps),
                        str(row["task"]) if row["task"] is not None else "",
                        str(row["body"]),
                    ),
                )
        conn.execute("DELETE FROM private_notes_fts")
        if "private_notes" in existing_tables:
            note_rows = conn.execute(
                """
                SELECT server_key, account_username, project_id, generation, note_id,
                       title, components_json, task, body
                FROM private_notes
                """
            ).fetchall()
            for row in note_rows:
                comps = _parse_json_str_list(str(row["components_json"]))
                conn.execute(
                    """
                    INSERT INTO private_notes_fts (
                        server_key, account_username, project_id, generation,
                        note_id, title, components_text, task, body
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(row["server_key"]),
                        str(row["account_username"]),
                        str(row["project_id"]),
                        str(row["generation"]),
                        str(row["note_id"]),
                        str(row["title"]),
                        " ".join(comps),
                        str(row["task"]) if row["task"] is not None else "",
                        str(row["body"]),
                    ),
                )

    @staticmethod
    def _sync_shared_relation_event(
        conn: sqlite3.Connection,
        binding: DirectoryBinding,
        *,
        ev: SharedEventRecord,
        is_deleted: bool,
        purged_marker: str | None,
    ) -> None:
        if ev.memory_type == MemoryType.RELATION.value:
            if is_deleted:
                conn.execute(
                    """
                    UPDATE shared_relations
                    SET state = 'deleted',
                        evidence = NULL,
                        current_version = ?,
                        event_rev = ?,
                        purged_at = COALESCE(purged_at, ?),
                        updated_at = ?
                    WHERE server_key = ? AND account_username = ?
                        AND project_id = ? AND generation = ? AND relation_id = ?
                    """,
                    (
                        ev.item_version,
                        ev.rev,
                        purged_marker or ev.created_at,
                        ev.created_at,
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        str(ev.memory_id),
                    ),
                )
            elif ev.relation is not None:
                rel = ev.relation.normalized()
                conn.execute(
                    """
                    INSERT INTO shared_relations (
                        server_key, account_username, project_id, generation, relation_id,
                        current_version, source_id, source_version, relation_type,
                        target_id, target_version, evidence, author_username, event_rev,
                        state, purged_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?)
                    ON CONFLICT(
                        server_key, account_username, project_id, generation, relation_id
                    ) DO UPDATE SET
                        current_version = excluded.current_version,
                        source_id = excluded.source_id,
                        source_version = excluded.source_version,
                        relation_type = excluded.relation_type,
                        target_id = excluded.target_id,
                        target_version = excluded.target_version,
                        evidence = excluded.evidence,
                        author_username = excluded.author_username,
                        event_rev = excluded.event_rev,
                        state = 'active',
                        purged_at = NULL,
                        updated_at = excluded.updated_at
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        str(ev.memory_id),
                        ev.item_version,
                        str(rel.source_id),
                        rel.source_version,
                        rel.relation_type.value,
                        str(rel.target_id),
                        rel.target_version,
                        rel.evidence,
                        ev.actor_username,
                        ev.rev,
                        ev.created_at,
                    ),
                )
            return

        # Non-relation memory changed or deleted: invalidate or purge incident relations (T19).
        if ev.kind == OperationKind.UPDATE.value:
            conn.execute(
                """
                UPDATE shared_relations
                SET state = 'needs_revalidation', updated_at = ?
                WHERE server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                    AND state = 'active'
                    AND (source_id = ? OR target_id = ?)
                """,
                (
                    ev.created_at,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    str(ev.memory_id),
                    str(ev.memory_id),
                ),
            )
        elif is_deleted:
            marker = purged_marker or ev.created_at
            inc_rows = conn.execute(
                """
                SELECT relation_id FROM shared_relations
                WHERE server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                    AND state <> 'deleted'
                    AND (source_id = ? OR target_id = ?)
                """,
                (
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    str(ev.memory_id),
                    str(ev.memory_id),
                ),
            ).fetchall()
            conn.execute(
                """
                UPDATE shared_relations
                SET state = 'deleted',
                    evidence = NULL,
                    purged_at = COALESCE(purged_at, ?),
                    updated_at = ?
                WHERE server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                    AND state <> 'deleted'
                    AND (source_id = ? OR target_id = ?)
                """,
                (
                    marker,
                    ev.created_at,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    str(ev.memory_id),
                    str(ev.memory_id),
                ),
            )
            for inc in inc_rows:
                rel_mid = str(inc["relation_id"])
                conn.execute(
                    """
                    UPDATE shared_memories
                    SET state = 'deleted',
                        title = NULL,
                        body = NULL,
                        components_json = '[]',
                        task = NULL,
                        branch = NULL,
                        commit_sha = NULL,
                        exclusive_key = NULL,
                        source_refs_json = '[]',
                        relation_json = NULL,
                        updated_at = ?
                    WHERE server_key = ? AND account_username = ?
                        AND project_id = ? AND generation = ? AND memory_id = ?
                    """,
                    (
                        ev.created_at,
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        rel_mid,
                    ),
                )
                conn.execute(
                    """
                    UPDATE shared_events
                    SET title = NULL,
                        body = NULL,
                        components_json = '[]',
                        task = NULL,
                        branch = NULL,
                        commit_sha = NULL,
                        exclusive_key = NULL,
                        source_refs_json = '[]',
                        relation_json = NULL,
                        purged_at = COALESCE(purged_at, ?)
                    WHERE server_key = ? AND account_username = ?
                        AND project_id = ? AND generation = ? AND memory_id = ?
                    """,
                    (
                        marker,
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        rel_mid,
                    ),
                )
                LocalMemoryStore._delete_shared_fts(conn, binding, rel_mid)

    def search_shared_memory_ids_fts(
        self,
        binding: DirectoryBinding,
        match_expr: str,
    ) -> dict[UUID, float]:
        """Query SQLite FTS5 for active shared memory IDs and BM25 rank scores."""
        rows = self._conn.execute(
            """
            SELECT memory_id, bm25(shared_memories_fts, 0, 0, 0, 0, 0, 10.0, 5.0, 4.0, 1.0) AS rank
            FROM shared_memories_fts
            WHERE shared_memories_fts MATCH ?
              AND server_key = ? AND account_username = ?
              AND project_id = ? AND generation = ?
            """,
            (
                match_expr,
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                str(binding.generation),
            ),
        ).fetchall()
        return {UUID(str(row["memory_id"])): -float(row["rank"]) for row in rows}

    def search_private_note_ids_fts(
        self,
        binding: DirectoryBinding,
        match_expr: str,
    ) -> dict[UUID, float]:
        """Query SQLite FTS5 for local private note IDs and BM25 rank scores."""
        rows = self._conn.execute(
            """
            SELECT note_id, bm25(private_notes_fts, 0, 0, 0, 0, 0, 10.0, 5.0, 4.0, 1.0) AS rank
            FROM private_notes_fts
            WHERE private_notes_fts MATCH ?
              AND server_key = ? AND account_username = ?
              AND project_id = ? AND generation = ?
            """,
            (
                match_expr,
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                str(binding.generation),
            ),
        ).fetchall()
        return {UUID(str(row["note_id"])): -float(row["rank"]) for row in rows}

    def save_binding(
        self,
        *,
        workspace_root: Path,
        mode: BindingMode,
        server_key: str,
        account_username: str,
        project_id: UUID,
        project_slug: str,
        project_name: str,
        generation: int,
    ) -> DirectoryBinding:
        """Create or update the trusted directory binding for a workspace path."""
        root_str = str(normalize_workspace_dir(workspace_root))
        now = _utc_now_iso()
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT created_at FROM directory_bindings WHERE workspace_root = ?",
                (root_str,),
            ).fetchone()
            created_at = str(existing["created_at"]) if existing is not None else now
            conn.execute(
                """
                INSERT INTO directory_bindings (
                    workspace_root, mode, server_key, account_username,
                    project_id, project_slug, project_name, generation,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_root) DO UPDATE SET
                    mode = excluded.mode,
                    server_key = excluded.server_key,
                    account_username = excluded.account_username,
                    project_id = excluded.project_id,
                    project_slug = excluded.project_slug,
                    project_name = excluded.project_name,
                    generation = excluded.generation,
                    updated_at = excluded.updated_at
                """,
                (
                    root_str,
                    mode.value,
                    server_key,
                    account_username,
                    str(project_id),
                    project_slug,
                    project_name,
                    generation,
                    created_at,
                    now,
                ),
            )
            cursor_row = conn.execute(
                """
                SELECT generation FROM sync_cursors
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (server_key, account_username, str(project_id)),
            ).fetchone()
            if cursor_row is None:
                conn.execute(
                    """
                    INSERT INTO sync_cursors (
                        server_key, account_username, project_id, generation,
                        applied_rev, last_known_head, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 0, ?)
                    """,
                    (server_key, account_username, str(project_id), generation, now),
                )
            elif int(cursor_row["generation"]) != generation:
                raise ConflictError(
                    "generation_mismatch",
                    "A geração do projeto no servidor mudou em relação ao cursor local.",
                )
        return DirectoryBinding(
            workspace_root=root_str,
            mode=mode,
            server_key=server_key,
            account_username=account_username,
            project_id=project_id,
            project_slug=project_slug,
            project_name=project_name,
            generation=generation,
            created_at=created_at,
            updated_at=now,
        )

    def resolve_binding(self, directory: Path | None = None) -> DirectoryBinding:
        """Find the nearest trusted directory binding walking up from `directory`."""
        target = normalize_workspace_dir(directory)
        candidates = [str(target), *(str(parent) for parent in target.parents)]
        for candidate in candidates:
            row = self._conn.execute(
                "SELECT * FROM directory_bindings WHERE workspace_root = ?",
                (candidate,),
            ).fetchone()
            if row is not None:
                return _binding_from_row(row)
        raise NotFoundError(
            "project_not_connected",
            "Este diretório não está vinculado a nenhum projeto. "
            "Use `mem init` (modo local) ou `mem connect <projeto>` (servidor remoto).",
        )

    def find_bindings_for_project(
        self,
        *,
        server_key: str,
        account_username: str,
        project_id: UUID,
    ) -> list[DirectoryBinding]:
        """List local directory bindings matching the given account and project."""
        rows = self._conn.execute(
            """
            SELECT * FROM directory_bindings
            WHERE server_key = ? AND account_username = ? AND project_id = ?
            ORDER BY workspace_root ASC
            """,
            (server_key, account_username, str(project_id)),
        ).fetchall()
        return [_binding_from_row(row) for row in rows]

    def get_or_init_cursor(self, binding: DirectoryBinding) -> SyncCursorRecord:
        """Return the sync cursor for the binding's exact scope, initializing at 0 if absent."""
        row = self._conn.execute(
            """
            SELECT * FROM sync_cursors
            WHERE server_key = ? AND account_username = ? AND project_id = ?
            """,
            (binding.server_key, binding.account_username, str(binding.project_id)),
        ).fetchone()
        if row is None:
            now = _utc_now_iso()
            with self._transaction() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sync_cursors (
                        server_key, account_username, project_id, generation,
                        applied_rev, last_known_head, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 0, ?)
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        now,
                    ),
                )
            row = self._conn.execute(
                """
                SELECT * FROM sync_cursors
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (binding.server_key, binding.account_username, str(binding.project_id)),
            ).fetchone()
        if row is None:
            raise ConflictError(
                "cursor_not_found",
                "Falha ao inicializar cursor de sincronização local.",
            )
        return SyncCursorRecord(
            server_key=str(row["server_key"]),
            account_username=str(row["account_username"]),
            project_id=UUID(str(row["project_id"])),
            generation=int(row["generation"]),
            applied_rev=int(row["applied_rev"]),
            last_known_head=int(row["last_known_head"]),
            updated_at=str(row["updated_at"]),
        )

    def update_last_known_head(self, binding: DirectoryBinding, head_rev: int) -> None:
        """Record the latest server head revision without advancing `applied_rev`."""
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE sync_cursors
                SET last_known_head = MAX(last_known_head, ?), updated_at = ?
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (
                    head_rev,
                    now,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                ),
            )

    def create_private_note(
        self,
        binding: DirectoryBinding,
        payload: MemoryPayload,
        *,
        target_memory_id: UUID | None = None,
        expected_version: int | None = None,
    ) -> PrivateNoteRecord:
        """Save a strictly local draft or revision proposal anchored at current `applied_rev`."""
        normalized = payload.normalized()
        if target_memory_id is not None and (expected_version is None or expected_version < 1):
            raise ValidationDomainError(
                "invalid_expected_version",
                "expected_version >= 1 é obrigatório ao criar rascunho de revisão.",
            )
        cursor = self.get_or_init_cursor(binding)
        note_id = uuid4()
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO private_notes (
                    note_id, server_key, account_username, project_id, generation,
                    base_rev, memory_type, title, body, components_json,
                    task, branch, commit_sha, exclusive_key, source_refs_json,
                    relation_json, target_memory_id, expected_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(note_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    cursor.applied_rev,
                    normalized.memory_type.value,
                    normalized.title,
                    normalized.body,
                    json.dumps(list(normalized.components), ensure_ascii=False),
                    normalized.task,
                    normalized.branch,
                    normalized.commit,
                    normalized.exclusive_key,
                    json.dumps(list(normalized.source_refs), ensure_ascii=False),
                    (
                        json.dumps(normalized.relation.to_canonical_dict(), ensure_ascii=False)
                        if normalized.relation is not None
                        else None
                    ),
                    str(target_memory_id) if target_memory_id is not None else None,
                    expected_version,
                    now,
                    now,
                ),
            )
            self._upsert_private_fts(
                conn,
                binding,
                note_id=str(note_id),
                payload=normalized,
            )
        return PrivateNoteRecord(
            note_id=note_id,
            server_key=binding.server_key,
            account_username=binding.account_username,
            project_id=binding.project_id,
            generation=binding.generation,
            base_rev=cursor.applied_rev,
            payload=normalized,
            created_at=now,
            updated_at=now,
            target_memory_id=target_memory_id,
            expected_version=expected_version,
        )

    def list_private_notes(self, binding: DirectoryBinding) -> list[PrivateNoteRecord]:
        """List local private notes scoped to the given binding."""
        rows = self._conn.execute(
            """
            SELECT * FROM private_notes
            WHERE server_key = ? AND account_username = ? AND project_id = ? AND generation = ?
            ORDER BY updated_at DESC, note_id ASC
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
            ),
        ).fetchall()
        return [_private_note_from_row(row) for row in rows]

    def get_private_note(self, binding: DirectoryBinding, note_id: UUID) -> PrivateNoteRecord:
        """Fetch a single local private note within the binding's scope."""
        row = self._conn.execute(
            """
            SELECT * FROM private_notes
            WHERE note_id = ? AND server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ?
            """,
            (
                str(note_id),
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
            ),
        ).fetchone()
        if row is None:
            raise NotFoundError(
                "private_note_not_found",
                f"Nota privada não encontrada neste projeto: {note_id}.",
            )
        return _private_note_from_row(row)

    def update_private_note(
        self,
        binding: DirectoryBinding,
        note_id: UUID,
        *,
        title: str | None = None,
        body: str | None = None,
        components: Sequence[str] | None = None,
        task: str | None = None,
        exclusive_key: Any = _UNSET,
        source_refs: Sequence[str] | None = None,
        base_rev: int | None = None,
        target_memory_id: Any = _UNSET,
        expected_version: Any = _UNSET,
        clear_target: bool = False,
    ) -> PrivateNoteRecord:
        """Edit a local private note without modifying any previously approved outbox snapshot."""
        current = self.get_private_note(binding, note_id)
        resolved_exclusive_key = (
            current.payload.exclusive_key
            if exclusive_key is _UNSET
            else normalize_exclusive_key(exclusive_key)
        )
        updated_payload = MemoryPayload(
            memory_type=current.payload.memory_type,
            title=title if title is not None else current.payload.title,
            body=body if body is not None else current.payload.body,
            components=tuple(components) if components is not None else current.payload.components,
            task=task if task is not None else current.payload.task,
            branch=current.payload.branch,
            commit=current.payload.commit,
            exclusive_key=resolved_exclusive_key,
            source_refs=(
                tuple(source_refs) if source_refs is not None else current.payload.source_refs
            ),
        ).normalized()

        resolved_base_rev = base_rev if base_rev is not None else current.base_rev
        if clear_target:
            resolved_target: UUID | None = None
            resolved_expected: int | None = None
        else:
            resolved_target = (
                current.target_memory_id if target_memory_id is _UNSET else target_memory_id
            )
            resolved_expected = (
                current.expected_version if expected_version is _UNSET else expected_version
            )

        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE private_notes
                SET base_rev = ?, title = ?, body = ?, components_json = ?, task = ?,
                    exclusive_key = ?, source_refs_json = ?,
                    target_memory_id = ?, expected_version = ?, updated_at = ?
                WHERE note_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    resolved_base_rev,
                    updated_payload.title,
                    updated_payload.body,
                    json.dumps(list(updated_payload.components), ensure_ascii=False),
                    updated_payload.task,
                    updated_payload.exclusive_key,
                    json.dumps(list(updated_payload.source_refs), ensure_ascii=False),
                    str(resolved_target) if resolved_target is not None else None,
                    resolved_expected,
                    now,
                    str(note_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
            self._upsert_private_fts(
                conn,
                binding,
                note_id=str(note_id),
                payload=updated_payload,
            )
            self._delete_embedding_row(conn, binding, scope_kind="private", item_id=str(note_id))
        return PrivateNoteRecord(
            note_id=current.note_id,
            server_key=current.server_key,
            account_username=current.account_username,
            project_id=current.project_id,
            generation=current.generation,
            base_rev=resolved_base_rev,
            payload=updated_payload,
            created_at=current.created_at,
            updated_at=now,
            target_memory_id=resolved_target,
            expected_version=resolved_expected,
        )

    def delete_private_note(self, binding: DirectoryBinding, note_id: UUID) -> None:
        """Delete a strictly local private draft without affecting shared memories."""
        self.get_private_note(binding, note_id)
        with self._transaction() as conn:
            conn.execute(
                """
                DELETE FROM private_notes
                WHERE note_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    str(note_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
            self._delete_private_fts(conn, binding, str(note_id))
            self._delete_embedding_row(conn, binding, scope_kind="private", item_id=str(note_id))

    def get_or_create_approved_outbox(
        self,
        binding: DirectoryBinding,
        *,
        source_note_id: UUID | None,
        base_rev: int,
        payload: MemoryPayload | None,
        approval_digest: str,
        kind: OperationKind = OperationKind.CREATE,
        memory_id: UUID | None = None,
        expected_version: int | None = None,
    ) -> OutboxRecord:
        """Persist an immutable approved snapshot copy, reusing pending retry entries."""
        normalized: MemoryPayload | None = None
        payload_json: str | None = None
        if payload is not None:
            normalized = payload.normalized()
            payload_json = json.dumps(
                normalized.to_canonical_dict(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        now = _utc_now_iso()
        with self._transaction() as conn:
            if source_note_id is not None:
                existing = conn.execute(
                    """
                    SELECT * FROM outbox_operations
                    WHERE server_key = ? AND account_username = ? AND project_id = ?
                        AND generation = ? AND source_note_id = ? AND approval_digest = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        str(source_note_id),
                        approval_digest,
                    ),
                ).fetchone()
            else:
                existing = conn.execute(
                    """
                    SELECT * FROM outbox_operations
                    WHERE server_key = ? AND account_username = ? AND project_id = ?
                        AND generation = ? AND kind = ? AND memory_id = ? AND approval_digest = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        kind.value,
                        str(memory_id) if memory_id is not None else "",
                        approval_digest,
                    ),
                ).fetchone()

            if existing is not None:
                record = _outbox_from_row(existing)
                if record.state is OutboxState.APPROVED:
                    return record
                if record.state in {OutboxState.PUBLISHED_PENDING_SYNC, OutboxState.SYNCED}:
                    raise ConflictError(
                        "already_shared",
                        "Esta operação exata já foi publicada no projeto.",
                    )
                # Quarantined entry: fall through to create a new operation_id only when
                # resolved (different digest); same digest must stay blocked until resolved.
                raise ConflictError(
                    "operation_quarantined",
                    f"Esta operação está em quarentena ({record.conflict_code}). "
                    "Sincronize e resolva o conflito com `mem diff` / `mem resolve`.",
                )

            operation_id = uuid4()
            target_memory_id = memory_id if memory_id is not None else uuid4()
            conn.execute(
                """
                INSERT INTO outbox_operations (
                    operation_id, server_key, account_username, project_id, generation,
                    base_rev, kind, memory_id, expected_version, source_note_id,
                    payload_json, approval_digest, state, event_rev, receipt_json,
                    conflict_code, conflict_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?)
                """,
                (
                    str(operation_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    base_rev,
                    kind.value,
                    str(target_memory_id),
                    expected_version,
                    str(source_note_id) if source_note_id is not None else None,
                    payload_json,
                    approval_digest,
                    OutboxState.APPROVED.value,
                    now,
                    now,
                ),
            )
        return OutboxRecord(
            operation_id=operation_id,
            server_key=binding.server_key,
            account_username=binding.account_username,
            project_id=binding.project_id,
            generation=binding.generation,
            base_rev=base_rev,
            kind=kind,
            memory_id=target_memory_id,
            source_note_id=source_note_id,
            payload=normalized,
            approval_digest=approval_digest,
            state=OutboxState.APPROVED,
            event_rev=None,
            receipt=None,
            created_at=now,
            updated_at=now,
            expected_version=expected_version,
        )

    def record_publication_receipt(
        self,
        binding: DirectoryBinding,
        *,
        operation_id: UUID,
        receipt: dict[str, Any],
    ) -> OutboxRecord:
        """Store server receipt and update `last_known_head` WITHOUT advancing `applied_rev`."""
        event_rev = int(receipt["event_rev"])
        head_at_commit = int(receipt["head_at_commit"])
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE outbox_operations
                SET state = ?, event_rev = ?, receipt_json = ?, updated_at = ?
                WHERE operation_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    OutboxState.PUBLISHED_PENDING_SYNC.value,
                    event_rev,
                    json.dumps(receipt, sort_keys=True, ensure_ascii=False),
                    now,
                    str(operation_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
            conn.execute(
                """
                UPDATE sync_cursors
                SET last_known_head = MAX(last_known_head, ?), updated_at = ?
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (
                    head_at_commit,
                    now,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                ),
            )
            row = conn.execute(
                "SELECT * FROM outbox_operations WHERE operation_id = ?",
                (str(operation_id),),
            ).fetchone()
        if row is None:
            raise NotFoundError("outbox_entry_not_found", "Operação não encontrada na fila local.")
        return _outbox_from_row(row)

    def mark_outbox_quarantined(
        self,
        binding: DirectoryBinding,
        *,
        operation_id: UUID,
        conflict_code: str,
        conflict_message: str,
    ) -> OutboxRecord:
        """Quarantine a rejected operation while keeping local private drafts untouched."""
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE outbox_operations
                SET state = ?, conflict_code = ?, conflict_message = ?, updated_at = ?
                WHERE operation_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    OutboxState.QUARANTINED.value,
                    conflict_code,
                    conflict_message,
                    now,
                    str(operation_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
            row = conn.execute(
                "SELECT * FROM outbox_operations WHERE operation_id = ?",
                (str(operation_id),),
            ).fetchone()
        if row is None:
            raise NotFoundError("outbox_entry_not_found", "Operação não encontrada na fila local.")
        return _outbox_from_row(row)

    def list_outbox(
        self,
        binding: DirectoryBinding,
        *,
        states: Sequence[OutboxState] | None = None,
    ) -> list[OutboxRecord]:
        """List local outbox entries for the binding, optionally filtered by state."""
        rows = self._conn.execute(
            """
            SELECT * FROM outbox_operations
            WHERE server_key = ? AND account_username = ? AND project_id = ? AND generation = ?
            ORDER BY created_at ASC, operation_id ASC
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
            ),
        ).fetchall()
        records = [_outbox_from_row(row) for row in rows]
        if states is None:
            return records
        allowed = set(states)
        return [item for item in records if item.state in allowed]

    def apply_event_page(
        self,
        binding: DirectoryBinding,
        events: Sequence[SharedEventRecord],
    ) -> tuple[int, list[SharedEventRecord]]:
        """Atomically apply a contiguous event page, updating cursor and purging tombstones."""
        now = _utc_now_iso()
        newly_applied: list[SharedEventRecord] = []
        with self._transaction() as conn:
            cursor_row = conn.execute(
                """
                SELECT generation, applied_rev FROM sync_cursors
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (binding.server_key, binding.account_username, str(binding.project_id)),
            ).fetchone()
            if cursor_row is None:
                raise NotFoundError(
                    "cursor_not_found",
                    "Cursor de sincronização local não inicializado para o projeto.",
                )
            if int(cursor_row["generation"]) != binding.generation:
                raise ConflictError(
                    "generation_mismatch",
                    "A geração do cursor local diverge do vínculo do projeto.",
                )
            working_applied = int(cursor_row["applied_rev"])

            for ev in events:
                if ev.generation != binding.generation:
                    raise ConflictError(
                        "generation_mismatch",
                        f"Evento da geração {ev.generation} incompatível com "
                        f"a geração local {binding.generation}.",
                    )
                if ev.rev <= working_applied:
                    existing_row = conn.execute(
                        """
                        SELECT * FROM shared_events
                        WHERE server_key = ? AND account_username = ? AND project_id = ?
                            AND generation = ? AND rev = ?
                        """,
                        (
                            binding.server_key,
                            binding.account_username,
                            str(binding.project_id),
                            binding.generation,
                            ev.rev,
                        ),
                    ).fetchone()
                    if existing_row is None:
                        raise ConflictError(
                            "event_gap_detected",
                            f"Histórico local inconsistente na revisão {ev.rev}.",
                        )
                    existing_ev = _shared_event_from_row(existing_row)
                    if not _events_match(existing_ev, ev):
                        raise ConflictError(
                            "divergent_duplicate_event",
                            f"Evento duplicado divergente recebido na revisão {ev.rev}.",
                        )
                    continue

                if ev.rev != working_applied + 1:
                    raise ConflictError(
                        "event_gap_detected",
                        f"Lacuna detectada na sincronização: esperado revisão "
                        f"{working_applied + 1}, recebido {ev.rev}.",
                    )

                is_deleted = ev.kind == OperationKind.DELETE.value or ev.purged_at is not None
                purged_marker = (ev.purged_at or ev.created_at) if is_deleted else None
                components_json = (
                    "[]" if is_deleted else json.dumps(list(ev.components), ensure_ascii=False)
                )
                source_refs_json = (
                    "[]" if is_deleted else json.dumps(list(ev.source_refs), ensure_ascii=False)
                )

                conn.execute(
                    """
                    INSERT INTO shared_events (
                        server_key, account_username, project_id, generation, rev,
                        operation_id, kind, actor_id, actor_username, memory_id,
                        item_version, base_rev, memory_type, title, body,
                        components_json, task, branch, commit_sha,
                        exclusive_key, source_refs_json, relation_json, purged_at, created_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        ev.rev,
                        str(ev.operation_id),
                        ev.kind,
                        str(ev.actor_id),
                        ev.actor_username,
                        str(ev.memory_id),
                        ev.item_version,
                        ev.base_rev,
                        ev.memory_type,
                        None if is_deleted else ev.title,
                        None if is_deleted else ev.body,
                        components_json,
                        None if is_deleted else ev.task,
                        None if is_deleted else ev.branch,
                        None if is_deleted else ev.commit,
                        None if is_deleted else ev.exclusive_key,
                        source_refs_json,
                        (
                            json.dumps(ev.relation.to_canonical_dict(), ensure_ascii=False)
                            if (not is_deleted and ev.relation is not None)
                            else None
                        ),
                        purged_marker,
                        ev.created_at,
                    ),
                )

                if is_deleted:
                    # Retroactively purge content from ALL earlier local event rows for this item.
                    conn.execute(
                        """
                        UPDATE shared_events
                        SET title = NULL,
                            body = NULL,
                            components_json = '[]',
                            task = NULL,
                            branch = NULL,
                            commit_sha = NULL,
                            exclusive_key = NULL,
                            source_refs_json = '[]',
                            relation_json = NULL,
                            purged_at = COALESCE(purged_at, ?)
                        WHERE server_key = ? AND account_username = ?
                            AND project_id = ? AND generation = ? AND memory_id = ?
                        """,
                        (
                            purged_marker,
                            binding.server_key,
                            binding.account_username,
                            str(binding.project_id),
                            binding.generation,
                            str(ev.memory_id),
                        ),
                    )

                state = MemoryState.DELETED if is_deleted else MemoryState.ACTIVE
                relation_json_val = (
                    json.dumps(ev.relation.to_canonical_dict(), ensure_ascii=False)
                    if (not is_deleted and ev.relation is not None)
                    else None
                )
                conn.execute(
                    """
                    INSERT INTO shared_memories (
                        server_key, account_username, project_id, generation, memory_id,
                        current_version, event_rev, author_id, author_username,
                        memory_type, title, body, components_json, task, branch,
                        commit_sha, exclusive_key, source_refs_json, relation_json,
                        state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(
                        server_key, account_username, project_id, generation, memory_id
                    ) DO UPDATE SET
                        current_version = excluded.current_version,
                        event_rev = excluded.event_rev,
                        author_id = excluded.author_id,
                        author_username = excluded.author_username,
                        memory_type = excluded.memory_type,
                        title = excluded.title,
                        body = excluded.body,
                        components_json = excluded.components_json,
                        task = excluded.task,
                        branch = excluded.branch,
                        commit_sha = excluded.commit_sha,
                        exclusive_key = excluded.exclusive_key,
                        source_refs_json = excluded.source_refs_json,
                        relation_json = excluded.relation_json,
                        state = excluded.state,
                        updated_at = excluded.updated_at
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                        str(ev.memory_id),
                        ev.item_version,
                        ev.rev,
                        str(ev.actor_id),
                        ev.actor_username,
                        ev.memory_type,
                        None if is_deleted else ev.title,
                        None if is_deleted else ev.body,
                        components_json,
                        None if is_deleted else ev.task,
                        None if is_deleted else ev.branch,
                        None if is_deleted else ev.commit,
                        None if is_deleted else ev.exclusive_key,
                        source_refs_json,
                        relation_json_val,
                        state.value,
                        ev.created_at,
                    ),
                )
                self._upsert_shared_fts(
                    conn,
                    binding,
                    memory_id=str(ev.memory_id),
                    title=ev.title,
                    body=ev.body,
                    components=ev.components,
                    task=ev.task,
                    is_deleted=is_deleted,
                )
                self._sync_shared_relation_event(
                    conn,
                    binding,
                    ev=ev,
                    is_deleted=is_deleted,
                    purged_marker=purged_marker,
                )
                if ev.kind in {"update", "delete"} or is_deleted:
                    self._delete_embedding_row(
                        conn,
                        binding,
                        scope_kind="shared",
                        item_id=str(ev.memory_id),
                    )

                conn.execute(
                    """
                    UPDATE outbox_operations
                    SET state = ?, event_rev = ?, updated_at = ?
                    WHERE operation_id = ? AND memory_id = ?
                        AND server_key = ? AND account_username = ?
                        AND project_id = ? AND generation = ?
                    """,
                    (
                        OutboxState.SYNCED.value,
                        ev.rev,
                        now,
                        str(ev.operation_id),
                        str(ev.memory_id),
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        binding.generation,
                    ),
                )
                working_applied = ev.rev
                newly_applied.append(ev)

            conn.execute(
                """
                UPDATE sync_cursors
                SET applied_rev = ?, last_known_head = MAX(last_known_head, ?), updated_at = ?
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (
                    working_applied,
                    working_applied,
                    now,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                ),
            )
        return working_applied, newly_applied

    def list_shared_events(
        self,
        binding: DirectoryBinding,
        *,
        after_rev: int = 0,
        limit: int | None = None,
    ) -> list[SharedEventRecord]:
        """Return ordered shared events persisted locally after `after_rev`."""
        if limit is not None and limit < 1:
            raise ValidationDomainError("invalid_limit", "O limite deve ser maior ou igual a 1.")
        if limit is None:
            rows = self._conn.execute(
                """
                SELECT * FROM shared_events
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                    AND generation = ? AND rev > ?
                ORDER BY rev ASC
                """,
                (
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    after_rev,
                ),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM shared_events
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                    AND generation = ? AND rev > ?
                ORDER BY rev ASC
                LIMIT ?
                """,
                (
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    after_rev,
                    limit,
                ),
            ).fetchall()
        return [_shared_event_from_row(row) for row in rows]

    def list_memory_events(
        self,
        binding: DirectoryBinding,
        memory_id: UUID,
    ) -> list[SharedEventRecord]:
        """List all locally persisted events for a single memory ordered by version/revision."""
        rows = self._conn.execute(
            """
            SELECT * FROM shared_events
            WHERE server_key = ? AND account_username = ? AND project_id = ?
                AND generation = ? AND memory_id = ?
            ORDER BY item_version ASC, rev ASC
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
                str(memory_id),
            ),
        ).fetchall()
        return [_shared_event_from_row(row) for row in rows]

    def list_shared_memories(self, binding: DirectoryBinding) -> list[SharedMemoryRecord]:
        """List materialized shared memory projections ordered by revision and ID."""
        rows = self._conn.execute(
            """
            SELECT * FROM shared_memories
            WHERE server_key = ? AND account_username = ? AND project_id = ? AND generation = ?
            ORDER BY event_rev ASC, memory_id ASC
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
            ),
        ).fetchall()
        return [_shared_memory_from_row(row) for row in rows]

    def get_shared_memory(
        self,
        binding: DirectoryBinding,
        memory_id: UUID,
    ) -> SharedMemoryRecord | None:
        """Fetch a single shared memory projection from local SQLite, if present."""
        row = self._conn.execute(
            """
            SELECT * FROM shared_memories
            WHERE server_key = ? AND account_username = ? AND project_id = ?
                AND generation = ? AND memory_id = ?
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
                str(memory_id),
            ),
        ).fetchone()
        return _shared_memory_from_row(row) if row is not None else None

    def find_active_memory_by_exclusive_key(
        self,
        binding: DirectoryBinding,
        exclusive_key: str,
    ) -> SharedMemoryRecord | None:
        """Locate the active shared memory occupying `exclusive_key`, if any."""
        normalized = normalize_exclusive_key(exclusive_key)
        if normalized is None:
            return None
        row = self._conn.execute(
            """
            SELECT * FROM shared_memories
            WHERE server_key = ? AND account_username = ? AND project_id = ?
                AND generation = ? AND state = 'active' AND exclusive_key = ?
            LIMIT 1
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
                normalized,
            ),
        ).fetchone()
        return _shared_memory_from_row(row) if row is not None else None

    def invalidate_revoked_mirror(self, binding: DirectoryBinding) -> None:
        """Clear shared mirror, relations and sessions after revocation; keep private notes."""
        now = _utc_now_iso()
        scope = (
            binding.server_key,
            binding.account_username,
            str(binding.project_id),
        )
        with self._transaction() as conn:
            conn.execute(
                """
                DELETE FROM shared_memories
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM shared_events
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM shared_memories_fts
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM shared_relations
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM memory_embeddings
                WHERE scope_kind = 'shared' AND server_key = ? AND account_username = ?
                    AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM session_reviews
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM session_state
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                UPDATE outbox_operations
                SET state = ?, conflict_code = ?, conflict_message = ?, updated_at = ?
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                    AND state IN ('approved', 'published_pending_sync')
                """,
                (
                    OutboxState.QUARANTINED.value,
                    "access_revoked_or_reset",
                    (
                        "Acesso revogado ou geração do projeto reiniciada; "
                        "operação não será reenviada."
                    ),
                    now,
                    *scope,
                ),
            )
            conn.execute(
                """
                UPDATE sync_cursors
                SET applied_rev = 0, last_known_head = 0, updated_at = ?
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (now, *scope),
            )

    def install_consistent_snapshot(
        self,
        binding: DirectoryBinding,
        snapshot: dict[str, Any],
    ) -> int:
        """Atomically replace only the shared mirror from a verified server snapshot.

        Validates project identity, revision, generation and SHA-256 digest before mutating
        anything. Never touches `private_notes`, `private_notes_fts` or `outbox_operations`.
        Clears `session_reviews` and `session_state` so every session requires fresh review.
        """
        from mcpmemory.domain.snapshot import compute_snapshot_digest

        raw_project_id = snapshot.get("project_id")
        if str(raw_project_id) != str(binding.project_id):
            raise ValidationDomainError(
                "invalid_snapshot",
                "Fotografia pertence a outro projeto.",
            )
        generation = snapshot.get("generation")
        snapshot_rev = snapshot.get("snapshot_rev")
        memories = snapshot.get("memories")
        relations = snapshot.get("relations")
        provided_digest = snapshot.get("snapshot_digest")
        if (
            not isinstance(generation, int)
            or isinstance(generation, bool)
            or generation < 1
            or not isinstance(snapshot_rev, int)
            or isinstance(snapshot_rev, bool)
            or snapshot_rev < 0
            or not isinstance(memories, list)
            or not isinstance(relations, list)
            or not isinstance(provided_digest, str)
        ):
            raise ValidationDomainError(
                "invalid_snapshot",
                "Estrutura de fotografia consistente inválida.",
            )

        expected_digest = compute_snapshot_digest(
            project_id=binding.project_id,
            generation=generation,
            snapshot_rev=snapshot_rev,
            memories=memories,
            relations=relations,
        )
        if expected_digest != provided_digest:
            raise ValidationDomainError(
                "invalid_snapshot",
                "Digest SHA-256 da fotografia não confere; espelho local preservado.",
            )

        now = _utc_now_iso()
        scope = (
            binding.server_key,
            binding.account_username,
            str(binding.project_id),
        )
        with self._transaction() as conn:
            conn.execute(
                """
                DELETE FROM shared_memories
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM shared_memories_fts
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM shared_relations
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM shared_events
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM session_reviews
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )
            conn.execute(
                """
                DELETE FROM session_state
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                scope,
            )

            for item in memories:
                state = str(item["state"])
                components = list(item.get("components") or [])
                source_refs = list(item.get("source_refs") or [])
                conn.execute(
                    """
                    INSERT INTO shared_memories (
                        server_key, account_username, project_id, generation, memory_id,
                        current_version, event_rev, author_id, author_username, memory_type,
                        title, body, components_json, task, branch, commit_sha,
                        exclusive_key, source_refs_json, state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        generation,
                        str(item["memory_id"]),
                        int(item["current_version"]),
                        int(item["event_rev"]),
                        str(item["author_id"]),
                        str(item["author_username"]),
                        str(item["memory_type"]),
                        item.get("title"),
                        item.get("body"),
                        json.dumps(components, ensure_ascii=False),
                        item.get("task"),
                        item.get("branch"),
                        item.get("commit_sha"),
                        item.get("exclusive_key"),
                        json.dumps(source_refs, ensure_ascii=False),
                        state,
                        str(item.get("updated_at") or now),
                    ),
                )
                if state == "active":
                    conn.execute(
                        """
                        INSERT INTO shared_memories_fts (
                            server_key, account_username, project_id, generation,
                            memory_id, title, components_text, task, body
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            binding.server_key,
                            binding.account_username,
                            str(binding.project_id),
                            generation,
                            str(item["memory_id"]),
                            str(item.get("title") or ""),
                            " ".join(str(c) for c in components),
                            str(item.get("task") or ""),
                            str(item.get("body") or ""),
                        ),
                    )

            for rel in relations:
                conn.execute(
                    """
                    INSERT INTO shared_relations (
                        server_key, account_username, project_id, generation, relation_id,
                        current_version, source_id, source_version, relation_type,
                        target_id, target_version, evidence, author_username, event_rev,
                        state, purged_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        binding.server_key,
                        binding.account_username,
                        str(binding.project_id),
                        generation,
                        str(rel["relation_id"]),
                        int(rel["current_version"]),
                        str(rel["source_id"]),
                        int(rel["source_version"]),
                        str(rel["relation_type"]),
                        str(rel["target_id"]),
                        int(rel["target_version"]),
                        rel.get("evidence"),
                        str(rel["author_username"]),
                        int(rel["event_rev"]),
                        str(rel["state"]),
                        rel.get("purged_at"),
                        str(rel.get("updated_at") or now),
                    ),
                )

            conn.execute(
                """
                INSERT INTO sync_cursors (
                    server_key, account_username, project_id, generation,
                    applied_rev, last_known_head, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server_key, account_username, project_id) DO UPDATE SET
                    generation = excluded.generation,
                    applied_rev = excluded.applied_rev,
                    last_known_head = excluded.last_known_head,
                    updated_at = excluded.updated_at
                """,
                (
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    generation,
                    snapshot_rev,
                    snapshot_rev,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE directory_bindings
                SET generation = ?, updated_at = ?
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                """,
                (generation, now, *scope),
            )
        return snapshot_rev

    def get_session_reviewed_rev(
        self,
        binding: DirectoryBinding,
        session_id: str,
    ) -> int | None:
        """Return the last revision confirmed by a human in the given AI session."""
        row = self._conn.execute(
            """
            SELECT reviewed_rev FROM session_reviews
            WHERE session_id = ? AND server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ?
            """,
            (
                session_id,
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
            ),
        ).fetchone()
        return int(row["reviewed_rev"]) if row is not None else None

    def set_session_reviewed_rev(
        self,
        binding: DirectoryBinding,
        session_id: str,
        reviewed_rev: int,
    ) -> None:
        """Record human confirmation of `reviewed_rev` strictly for `session_id`."""
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO session_reviews (
                    session_id, server_key, account_username, project_id,
                    generation, reviewed_rev, confirmed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(
                    session_id, server_key, account_username, project_id, generation
                ) DO UPDATE SET
                    reviewed_rev = excluded.reviewed_rev,
                    confirmed_at = excluded.confirmed_at
                """,
                (
                    session_id,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    reviewed_rev,
                    now,
                ),
            )

    def get_or_create_device_id(self) -> str:
        """Return a stable UUID identifying this local client installation/database."""
        row = self._conn.execute(
            "SELECT value FROM client_metadata WHERE key = 'device_id'",
        ).fetchone()
        if row is not None:
            return str(row["value"])
        new_id = str(uuid4())
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO client_metadata (key, value) VALUES ('device_id', ?)",
                (new_id,),
            )
        check = self._conn.execute(
            "SELECT value FROM client_metadata WHERE key = 'device_id'",
        ).fetchone()
        return str(check["value"]) if check is not None else new_id

    @staticmethod
    def _session_state_from_row(row: sqlite3.Row) -> SessionStateRecord:
        return SessionStateRecord(
            session_id=str(row["session_id"]),
            server_key=str(row["server_key"]),
            account_username=str(row["account_username"]),
            project_id=UUID(str(row["project_id"])),
            generation=int(row["generation"]),
            device_id=str(row["device_id"]),
            workspace_root=str(row["workspace_root"]),
            offline_override_enabled=bool(row["offline_override_enabled"]),
            offline_base_rev=int(row["offline_base_rev"])
            if row["offline_base_rev"] is not None
            else None,
            offline_reason=str(row["offline_reason"])
            if row["offline_reason"] is not None
            else None,
            offline_needs_reconciliation=bool(row["offline_needs_reconciliation"]),
            optional_capture_paused=bool(row["optional_capture_paused"]),
            updated_at=str(row["updated_at"]),
        )

    def get_session_state(
        self,
        binding: DirectoryBinding,
        session_id: str,
    ) -> SessionStateRecord:
        """Return (initializing if absent) per-session state scoped by account and project."""
        row = self._conn.execute(
            """
            SELECT * FROM session_state
            WHERE session_id = ? AND server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ?
            """,
            (
                session_id,
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
            ),
        ).fetchone()
        if row is not None:
            return self._session_state_from_row(row)

        device_id = self.get_or_create_device_id()
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO session_state (
                    session_id, server_key, account_username, project_id, generation,
                    device_id, workspace_root, offline_override_enabled, offline_base_rev,
                    offline_reason, offline_needs_reconciliation, optional_capture_paused,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, 0, 0, ?)
                """,
                (
                    session_id,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    device_id,
                    binding.workspace_root,
                    now,
                ),
            )
        row = self._conn.execute(
            """
            SELECT * FROM session_state
            WHERE session_id = ? AND server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ?
            """,
            (
                session_id,
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
            ),
        ).fetchone()
        if row is None:
            raise ConflictError(
                "session_state_error",
                "Falha ao inicializar estado local da sessão.",
            )
        return self._session_state_from_row(row)

    def set_offline_exception(
        self,
        binding: DirectoryBinding,
        session_id: str,
        *,
        enabled: bool,
        base_rev: int | None = None,
        reason: str | None = None,
        needs_reconciliation: bool | None = None,
    ) -> SessionStateRecord:
        """Enable or disable explicit per-session offline work."""
        current = self.get_session_state(binding, session_id)
        resolved_base = base_rev if base_rev is not None else current.offline_base_rev
        resolved_reason = reason if reason is not None else current.offline_reason
        if needs_reconciliation is not None:
            resolved_reconcile = needs_reconciliation
        elif enabled:
            resolved_reconcile = True
        else:
            resolved_reconcile = current.offline_needs_reconciliation

        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE session_state
                SET offline_override_enabled = ?,
                    offline_base_rev = ?,
                    offline_reason = ?,
                    offline_needs_reconciliation = ?,
                    updated_at = ?
                WHERE session_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    1 if enabled else 0,
                    resolved_base,
                    resolved_reason,
                    1 if resolved_reconcile else 0,
                    now,
                    session_id,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
        return self.get_session_state(binding, session_id)

    def clear_offline_reconciliation(
        self,
        binding: DirectoryBinding,
        session_id: str,
    ) -> SessionStateRecord:
        """Clear offline exception and reconciliation gate after aligned sync + review."""
        self.get_session_state(binding, session_id)
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE session_state
                SET offline_override_enabled = 0,
                    offline_base_rev = NULL,
                    offline_reason = NULL,
                    offline_needs_reconciliation = 0,
                    updated_at = ?
                WHERE session_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    now,
                    session_id,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
        return self.get_session_state(binding, session_id)

    def set_optional_capture_paused(
        self,
        binding: DirectoryBinding,
        session_id: str,
        *,
        paused: bool,
    ) -> SessionStateRecord:
        """Toggle optional local capture/summaries without affecting mandatory sync guards."""
        self.get_session_state(binding, session_id)
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE session_state
                SET optional_capture_paused = ?, updated_at = ?
                WHERE session_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    1 if paused else 0,
                    now,
                    session_id,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
        return self.get_session_state(binding, session_id)

    @staticmethod
    def _delete_embedding_row(
        conn: sqlite3.Connection,
        binding: DirectoryBinding,
        *,
        scope_kind: str,
        item_id: str,
    ) -> None:
        conn.execute(
            """
            DELETE FROM memory_embeddings
            WHERE scope_kind = ? AND server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ? AND item_id = ?
            """,
            (
                scope_kind,
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
                item_id,
            ),
        )

    def upsert_embedding(
        self,
        binding: DirectoryBinding,
        *,
        scope_kind: str,
        item_id: UUID,
        item_version: int,
        content_hash: str,
        model_name: str,
        model_revision: str,
        dimensions: int,
        vector: Sequence[float],
    ) -> None:
        """Persist a local normalized embedding scoped to project, generation, item and model."""
        if scope_kind not in {"shared", "private"}:
            raise ValidationDomainError(
                "invalid_embedding_scope",
                "scope_kind deve ser 'shared' ou 'private'.",
            )
        if len(vector) != dimensions:
            raise ValidationDomainError(
                "invalid_vector",
                f"Dimensão do vetor ({len(vector)}) difere de {dimensions}.",
            )
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO memory_embeddings (
                    scope_kind, server_key, account_username, project_id, generation,
                    item_id, item_version, content_hash, model_name, model_revision,
                    dimensions, normalized, vector_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT (
                    scope_kind, server_key, account_username, project_id, generation,
                    item_id, model_name, model_revision
                ) DO UPDATE SET
                    item_version = excluded.item_version,
                    content_hash = excluded.content_hash,
                    dimensions = excluded.dimensions,
                    vector_json = excluded.vector_json,
                    updated_at = excluded.updated_at
                """,
                (
                    scope_kind,
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    str(item_id),
                    item_version,
                    content_hash,
                    model_name,
                    model_revision,
                    dimensions,
                    json.dumps([float(v) for v in vector]),
                    now,
                ),
            )

    def list_embeddings(
        self,
        binding: DirectoryBinding,
        *,
        scope_kind: str,
        model_name: str,
        model_revision: str,
        dimensions: int,
    ) -> dict[UUID, tuple[int, str, tuple[float, ...]]]:
        """Return `{item_id: (item_version, content_hash, vector)}` for matching model spec."""
        rows = self._conn.execute(
            """
            SELECT item_id, item_version, content_hash, vector_json
            FROM memory_embeddings
            WHERE scope_kind = ? AND server_key = ? AND account_username = ?
                AND project_id = ? AND generation = ?
                AND model_name = ? AND model_revision = ? AND dimensions = ?
            """,
            (
                scope_kind,
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
                model_name,
                model_revision,
                dimensions,
            ),
        ).fetchall()
        result: dict[UUID, tuple[int, str, tuple[float, ...]]] = {}
        for row in rows:
            raw_vec = json.loads(str(row["vector_json"]))
            vec = tuple(float(v) for v in raw_vec)
            result[UUID(str(row["item_id"]))] = (
                int(row["item_version"]),
                str(row["content_hash"]),
                vec,
            )
        return result

    def delete_embeddings_for_item(
        self,
        binding: DirectoryBinding,
        *,
        scope_kind: str,
        item_id: UUID,
    ) -> None:
        """Delete cached embeddings for a single shared or private item."""
        with self._transaction() as conn:
            self._delete_embedding_row(conn, binding, scope_kind=scope_kind, item_id=str(item_id))

    def count_embeddings(
        self,
        binding: DirectoryBinding,
        *,
        model_name: str | None = None,
        model_revision: str | None = None,
    ) -> dict[str, int]:
        """Count locally stored shared and private embeddings for the bound project."""
        if model_name is not None and model_revision is not None:
            rows = self._conn.execute(
                """
                SELECT scope_kind, COUNT(*) AS cnt
                FROM memory_embeddings
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                    AND generation = ? AND model_name = ? AND model_revision = ?
                GROUP BY scope_kind
                """,
                (
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    model_name,
                    model_revision,
                ),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT scope_kind, COUNT(*) AS cnt
                FROM memory_embeddings
                WHERE server_key = ? AND account_username = ? AND project_id = ?
                    AND generation = ?
                GROUP BY scope_kind
                """,
                (
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            ).fetchall()
        counts = {"shared": 0, "private": 0}
        for row in rows:
            counts[str(row["scope_kind"])] = int(row["cnt"])
        return counts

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
from mcpmemory.domain.operations import MemoryPayload, MemoryState, MemoryType, OperationKind

DATA_DIR_ENV = "MEM_DATA_DIR"
SESSION_ID_ENV = "MEM_SESSION_ID"
LOCAL_SERVER_KEY = "local://"
LOCAL_ACCOUNT_USERNAME = "local"
DEFAULT_SESSION_ID = "tty-default"
SCHEMA_VERSION = 1

_SCHEMA_SQL = """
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
    source_note_id TEXT,
    payload_json TEXT NOT NULL,
    approval_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('approved', 'published_pending_sync', 'synced')),
    event_rev INTEGER,
    receipt_json TEXT,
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
"""


class BindingMode(StrEnum):
    """Operating mode of a local workspace binding."""

    LOCAL = "local"
    REMOTE = "remote"


class OutboxState(StrEnum):
    """Lifecycle state of an approved client operation in the local outbox."""

    APPROVED = "approved"
    PUBLISHED_PENDING_SYNC = "published_pending_sync"
    SYNCED = "synced"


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


@dataclass(frozen=True)
class OutboxRecord:
    """Immutable approved snapshot queued for publication and receipt reconciliation."""

    operation_id: UUID
    server_key: str
    account_username: str
    project_id: UUID
    generation: int
    base_rev: int
    kind: OperationKind
    memory_id: UUID
    source_note_id: UUID | None
    payload: MemoryPayload
    approval_digest: str
    state: OutboxState
    event_rev: int | None
    receipt: dict[str, Any] | None
    created_at: str
    updated_at: str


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


def _payload_from_columns(
    *,
    memory_type: str,
    title: str,
    body: str,
    components_json: str,
    task: str | None,
    branch: str | None,
    commit_sha: str | None,
) -> MemoryPayload:
    raw_components = json.loads(components_json)
    components = (
        tuple(str(item) for item in raw_components) if isinstance(raw_components, list) else ()
    )
    return MemoryPayload(
        memory_type=MemoryType(memory_type),
        title=title,
        body=body,
        components=components,
        task=task,
        branch=branch,
        commit=commit_sha,
    )


def _payload_from_json(payload_json: str) -> MemoryPayload:
    raw = json.loads(payload_json)
    raw_components = raw.get("components", [])
    components = (
        tuple(str(item) for item in raw_components) if isinstance(raw_components, list) else ()
    )
    return MemoryPayload(
        memory_type=MemoryType(str(raw["type"])),
        title=str(raw["title"]),
        body=str(raw["body"]),
        components=components,
        task=str(raw["task"]) if raw.get("task") is not None else None,
        branch=str(raw["branch"]) if raw.get("branch") is not None else None,
        commit=str(raw["commit"]) if raw.get("commit") is not None else None,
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
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _outbox_from_row(row: sqlite3.Row) -> OutboxRecord:
    raw_receipt = row["receipt_json"]
    receipt = json.loads(str(raw_receipt)) if raw_receipt is not None else None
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
        payload=_payload_from_json(str(row["payload_json"])),
        approval_digest=str(row["approval_digest"]),
        state=OutboxState(str(row["state"])),
        event_rev=int(row["event_rev"]) if row["event_rev"] is not None else None,
        receipt=receipt if isinstance(receipt, dict) else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _shared_event_from_row(row: sqlite3.Row) -> SharedEventRecord:
    raw_components = json.loads(str(row["components_json"]))
    components = (
        tuple(str(item) for item in raw_components) if isinstance(raw_components, list) else ()
    )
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
        components=components,
        task=str(row["task"]) if row["task"] is not None else None,
        branch=str(row["branch"]) if row["branch"] is not None else None,
        commit=str(row["commit_sha"]) if row["commit_sha"] is not None else None,
        purged_at=str(row["purged_at"]) if row["purged_at"] is not None else None,
        created_at=str(row["created_at"]),
    )


def _shared_memory_from_row(row: sqlite3.Row) -> SharedMemoryRecord:
    raw_components = json.loads(str(row["components_json"]))
    components = (
        tuple(str(item) for item in raw_components) if isinstance(raw_components, list) else ()
    )
    return SharedMemoryRecord(
        memory_id=UUID(str(row["memory_id"])),
        current_version=int(row["current_version"]),
        event_rev=int(row["event_rev"]),
        author_id=UUID(str(row["author_id"])),
        author_username=str(row["author_username"]),
        memory_type=str(row["memory_type"]),
        title=str(row["title"]) if row["title"] is not None else None,
        body=str(row["body"]) if row["body"] is not None else None,
        components=components,
        task=str(row["task"]) if row["task"] is not None else None,
        branch=str(row["branch"]) if row["branch"] is not None else None,
        commit=str(row["commit_sha"]) if row["commit_sha"] is not None else None,
        state=MemoryState(str(row["state"])),
        updated_at=str(row["updated_at"]),
    )


def _events_match(existing: SharedEventRecord, incoming: SharedEventRecord) -> bool:
    return (
        existing.rev == incoming.rev
        and existing.generation == incoming.generation
        and existing.operation_id == incoming.operation_id
        and existing.kind == incoming.kind
        and existing.actor_id == incoming.actor_id
        and existing.memory_id == incoming.memory_id
        and existing.item_version == incoming.item_version
        and existing.base_rev == incoming.base_rev
        and existing.memory_type == incoming.memory_type
        and existing.title == incoming.title
        and existing.body == incoming.body
        and existing.components == incoming.components
        and existing.purged_at == incoming.purged_at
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
            for statement in _SCHEMA_SQL.split(";"):
                sql = statement.strip()
                if sql:
                    conn.execute(sql)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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
    ) -> PrivateNoteRecord:
        """Save a strictly local draft or private note anchored at current `applied_rev`."""
        normalized = payload.normalized()
        cursor = self.get_or_init_cursor(binding)
        note_id = uuid4()
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO private_notes (
                    note_id, server_key, account_username, project_id, generation,
                    base_rev, memory_type, title, body, components_json,
                    task, branch, commit_sha, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    now,
                    now,
                ),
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
    ) -> PrivateNoteRecord:
        """Edit a local private note without modifying any previously approved outbox snapshot."""
        current = self.get_private_note(binding, note_id)
        updated_payload = MemoryPayload(
            memory_type=current.payload.memory_type,
            title=title if title is not None else current.payload.title,
            body=body if body is not None else current.payload.body,
            components=tuple(components) if components is not None else current.payload.components,
            task=task if task is not None else current.payload.task,
            branch=current.payload.branch,
            commit=current.payload.commit,
        ).normalized()
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE private_notes
                SET title = ?, body = ?, components_json = ?, task = ?, updated_at = ?
                WHERE note_id = ? AND server_key = ? AND account_username = ?
                    AND project_id = ? AND generation = ?
                """,
                (
                    updated_payload.title,
                    updated_payload.body,
                    json.dumps(list(updated_payload.components), ensure_ascii=False),
                    updated_payload.task,
                    now,
                    str(note_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                ),
            )
        return PrivateNoteRecord(
            note_id=current.note_id,
            server_key=current.server_key,
            account_username=current.account_username,
            project_id=current.project_id,
            generation=current.generation,
            base_rev=current.base_rev,
            payload=updated_payload,
            created_at=current.created_at,
            updated_at=now,
        )

    def get_or_create_approved_outbox(
        self,
        binding: DirectoryBinding,
        *,
        source_note_id: UUID,
        base_rev: int,
        payload: MemoryPayload,
        approval_digest: str,
    ) -> OutboxRecord:
        """Persist an immutable approved snapshot copy, reusing pending retry entries."""
        normalized = payload.normalized()
        payload_json = json.dumps(
            normalized.to_canonical_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        now = _utc_now_iso()
        with self._transaction() as conn:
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
            if existing is not None:
                record = _outbox_from_row(existing)
                if record.state is OutboxState.APPROVED:
                    return record
                raise ConflictError(
                    "already_shared",
                    "Esta versão exata da nota já foi publicada no projeto.",
                )

            operation_id = uuid4()
            memory_id = uuid4()
            conn.execute(
                """
                INSERT INTO outbox_operations (
                    operation_id, server_key, account_username, project_id, generation,
                    base_rev, kind, memory_id, source_note_id, payload_json,
                    approval_digest, state, event_rev, receipt_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (
                    str(operation_id),
                    binding.server_key,
                    binding.account_username,
                    str(binding.project_id),
                    binding.generation,
                    base_rev,
                    OperationKind.CREATE.value,
                    str(memory_id),
                    str(source_note_id),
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
            kind=OperationKind.CREATE,
            memory_id=memory_id,
            source_note_id=source_note_id,
            payload=normalized,
            approval_digest=approval_digest,
            state=OutboxState.APPROVED,
            event_rev=None,
            receipt=None,
            created_at=now,
            updated_at=now,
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
        """Atomically apply a contiguous event page, updating cursor and reconciling outbox."""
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

                components_json = json.dumps(list(ev.components), ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO shared_events (
                        server_key, account_username, project_id, generation, rev,
                        operation_id, kind, actor_id, actor_username, memory_id,
                        item_version, base_rev, memory_type, title, body,
                        components_json, task, branch, commit_sha, purged_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        ev.title,
                        ev.body,
                        components_json,
                        ev.task,
                        ev.branch,
                        ev.commit,
                        ev.purged_at,
                        ev.created_at,
                    ),
                )

                state = MemoryState.DELETED if ev.purged_at is not None else MemoryState.ACTIVE
                conn.execute(
                    """
                    INSERT INTO shared_memories (
                        server_key, account_username, project_id, generation, memory_id,
                        current_version, event_rev, author_id, author_username,
                        memory_type, title, body, components_json, task, branch,
                        commit_sha, state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        ev.title,
                        ev.body,
                        components_json,
                        ev.task,
                        ev.branch,
                        ev.commit,
                        state.value,
                        ev.created_at,
                    ),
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

"""Integration tests proving PostgreSQL Row-Level Security and role boundaries."""

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from tests.integration.conftest import DisposableDatabase, build_alembic_config

pytestmark = pytest.mark.postgres


def _seed_two_isolated_tenants(
    owner_url: str,
) -> dict[str, uuid.UUID]:
    ids = {
        "alice": uuid.uuid4(),
        "bob": uuid.uuid4(),
        "reader": uuid.uuid4(),
        "collab": uuid.uuid4(),
        "ws_a": uuid.uuid4(),
        "ws_b": uuid.uuid4(),
        "proj_a": uuid.uuid4(),
        "proj_b": uuid.uuid4(),
    }
    engine = create_engine(owner_url)
    try:
        with engine.begin() as conn:
            for key, username in (
                ("alice", "alice"),
                ("bob", "bob"),
                ("reader", "carol_reader"),
                ("collab", "dave_collab"),
            ):
                conn.execute(
                    text(
                        """
                        INSERT INTO users (id, username, display_name, status)
                        VALUES (:id, :username, :display_name, 'active')
                        """
                    ),
                    {"id": ids[key], "username": username, "display_name": username.title()},
                )
            conn.execute(
                text(
                    """
                    INSERT INTO workspaces (id, slug, name, created_by)
                    VALUES (:id, :slug, :name, :created_by)
                    """
                ),
                [
                    {
                        "id": ids["ws_a"],
                        "slug": "ws-alpha",
                        "name": "Alpha",
                        "created_by": ids["alice"],
                    },
                    {
                        "id": ids["ws_b"],
                        "slug": "ws-beta",
                        "name": "Beta",
                        "created_by": ids["bob"],
                    },
                ],
            )
            conn.execute(
                text(
                    """
                    INSERT INTO workspace_memberships (workspace_id, user_id, role)
                    VALUES (:workspace_id, :user_id, :role)
                    """
                ),
                [
                    {"workspace_id": ids["ws_a"], "user_id": ids["alice"], "role": "owner"},
                    {"workspace_id": ids["ws_a"], "user_id": ids["reader"], "role": "reader"},
                    {"workspace_id": ids["ws_a"], "user_id": ids["collab"], "role": "collaborator"},
                    {"workspace_id": ids["ws_b"], "user_id": ids["bob"], "role": "owner"},
                ],
            )
            conn.execute(
                text(
                    """
                    INSERT INTO projects (id, workspace_id, slug, name, created_by)
                    VALUES (:id, :workspace_id, :slug, :name, :created_by)
                    """
                ),
                [
                    {
                        "id": ids["proj_a"],
                        "workspace_id": ids["ws_a"],
                        "slug": "proj-a",
                        "name": "Project A",
                        "created_by": ids["alice"],
                    },
                    {
                        "id": ids["proj_b"],
                        "workspace_id": ids["ws_b"],
                        "slug": "proj-b",
                        "name": "Project B",
                        "created_by": ids["bob"],
                    },
                ],
            )
            conn.execute(
                text(
                    """
                    INSERT INTO project_memberships (project_id, user_id, role)
                    VALUES (:project_id, :user_id, :role)
                    """
                ),
                [
                    {"project_id": ids["proj_a"], "user_id": ids["alice"], "role": "owner"},
                    {"project_id": ids["proj_a"], "user_id": ids["reader"], "role": "reader"},
                    {
                        "project_id": ids["proj_a"],
                        "user_id": ids["collab"],
                        "role": "collaborator",
                    },
                    {"project_id": ids["proj_b"], "user_id": ids["bob"], "role": "owner"},
                ],
            )
    finally:
        engine.dispose()
    return ids


def test_app_role_without_user_context_sees_zero_rows_and_cannot_insert(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        ids = _seed_two_isolated_tenants(db.owner_url)

        app_engine = create_engine(db.app_url)
        try:
            with app_engine.connect() as conn:
                for table in (
                    "users",
                    "personal_access_tokens",
                    "workspaces",
                    "workspace_memberships",
                    "project_id_registry",
                    "projects",
                    "project_memberships",
                ):
                    count = conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()  # noqa: S608
                    assert count == 0, f"Expected 0 rows in {table} without app.user_id"

            with pytest.raises(ProgrammingError), app_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO projects (id, workspace_id, slug, name, created_by)
                        VALUES (:id, :workspace_id, 'evil', 'Evil', :created_by)
                        """
                    ),
                    {
                        "id": uuid.uuid4(),
                        "workspace_id": ids["ws_a"],
                        "created_by": ids["alice"],
                    },
                )
        finally:
            app_engine.dispose()


def test_rls_isolates_tenants_and_pool_never_leaks_user_context(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        ids = _seed_two_isolated_tenants(db.owner_url)

        pooled_app = create_engine(db.app_url, pool_size=1, max_overflow=0)
        try:
            with pooled_app.begin() as conn:
                conn.execute(
                    text("SELECT set_config('app.user_id', :uid, true)"),
                    {"uid": str(ids["alice"])},
                )
                alice_projects = conn.execute(text("SELECT id FROM projects")).scalars().all()
                assert alice_projects == [ids["proj_a"]]

                alice_visible_users = (
                    conn.execute(text("SELECT username FROM users ORDER BY username"))
                    .scalars()
                    .all()
                )
                assert alice_visible_users == ["alice", "carol_reader", "dave_collab"]

            # Same physical connection reused without setting app.user_id must see zero rows.
            with pooled_app.connect() as conn:
                assert conn.execute(text("SELECT COUNT(*) FROM projects")).scalar_one() == 0

            # Rolled back transaction must also leave no stale user context.
            with pooled_app.connect() as conn:
                tx = conn.begin()
                conn.execute(
                    text("SELECT set_config('app.user_id', :uid, true)"),
                    {"uid": str(ids["bob"])},
                )
                assert conn.execute(text("SELECT id FROM projects")).scalars().all() == [
                    ids["proj_b"]
                ]
                tx.rollback()

            with pooled_app.connect() as conn:
                assert conn.execute(text("SELECT COUNT(*) FROM projects")).scalar_one() == 0
        finally:
            pooled_app.dispose()


def test_reader_and_collaborator_role_constraints_enforced_in_database(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        ids = _seed_two_isolated_tenants(db.owner_url)

        app_engine = create_engine(db.app_url)
        try:
            # Reader cannot create a project.
            with app_engine.begin() as conn:
                conn.execute(
                    text("SELECT set_config('app.user_id', :uid, true)"),
                    {"uid": str(ids["reader"])},
                )
                with pytest.raises(ProgrammingError):
                    conn.execute(
                        text(
                            """
                            INSERT INTO projects (id, workspace_id, slug, name, created_by)
                            VALUES (:id, :ws, 'reader-proj', 'Reader Project', :uid)
                            """
                        ),
                        {"id": uuid.uuid4(), "ws": ids["ws_a"], "uid": ids["reader"]},
                    )

            # Collaborator cannot alter project administrative metadata (state/generation/name).
            with app_engine.begin() as conn:
                conn.execute(
                    text("SELECT set_config('app.user_id', :uid, true)"),
                    {"uid": str(ids["collab"])},
                )
                with pytest.raises(ProgrammingError, match="Only project owners"):
                    conn.execute(
                        text("UPDATE projects SET state = 'archived' WHERE id = :pid"),
                        {"pid": ids["proj_a"]},
                    )

            # Collaborator can still advance revision counter on active project (needed in F02).
            with app_engine.begin() as conn:
                conn.execute(
                    text("SELECT set_config('app.user_id', :uid, true)"),
                    {"uid": str(ids["collab"])},
                )
                updated = conn.execute(
                    text(
                        """
                        UPDATE projects
                        SET head_rev = head_rev + 1, updated_at = now()
                        WHERE id = :pid
                        RETURNING head_rev
                        """
                    ),
                    {"pid": ids["proj_a"]},
                ).scalar_one()
                assert updated == 1
        finally:
            app_engine.dispose()


def test_deleted_project_uuid_cannot_be_reused_and_registry_is_protected(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        command.upgrade(build_alembic_config(db.owner_url, db.app_role), "head")
        ids = _seed_two_isolated_tenants(db.owner_url)

        owner_engine = create_engine(db.owner_url)
        app_engine = create_engine(db.app_url)
        try:
            with app_engine.begin() as conn:
                conn.execute(
                    text("SELECT set_config('app.user_id', :uid, true)"),
                    {"uid": str(ids["alice"])},
                )
                with pytest.raises(ProgrammingError):
                    conn.execute(
                        text("DELETE FROM project_id_registry WHERE project_id = :pid"),
                        {"pid": ids["proj_a"]},
                    )

            with owner_engine.begin() as conn:
                conn.execute(text("DELETE FROM projects WHERE id = :pid"), {"pid": ids["proj_a"]})

            with pytest.raises(IntegrityError), owner_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO projects (id, workspace_id, slug, name, created_by)
                        VALUES (:id, :ws, 'reused', 'Reused', :uid)
                        """
                    ),
                    {"id": ids["proj_a"], "ws": ids["ws_a"], "uid": ids["alice"]},
                )
        finally:
            app_engine.dispose()
            owner_engine.dispose()

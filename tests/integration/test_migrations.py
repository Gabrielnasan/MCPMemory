"""Integration tests for Alembic baseline migration and least-privilege roles."""

from collections.abc import Callable
from contextlib import AbstractContextManager

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

from tests.integration.conftest import DisposableDatabase, build_alembic_config

pytestmark = pytest.mark.postgres


def test_upgrade_downgrade_upgrade_cycle(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        cfg = build_alembic_config(db.owner_url, db.app_role)
        command.upgrade(cfg, "head")

        owner_engine = create_engine(db.owner_url)
        try:
            with owner_engine.connect() as conn:
                version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            assert version == "0004_versioning_and_tombstones"

            command.downgrade(cfg, "base")
            with owner_engine.connect() as conn:
                version_after_downgrade = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
            assert version_after_downgrade is None

            command.upgrade(cfg, "head")
            with owner_engine.connect() as conn:
                version_after_reupgrade = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
            assert version_after_reupgrade == "0004_versioning_and_tombstones"
        finally:
            owner_engine.dispose()


def test_app_role_cannot_create_tables_in_public_schema(
    migrated_database: DisposableDatabase,
) -> None:
    app_engine = create_engine(migrated_database.app_url)
    try:
        with pytest.raises(ProgrammingError), app_engine.begin() as conn:
            conn.execute(text("CREATE TABLE unauthorized_probe (id integer)"))
    finally:
        app_engine.dispose()


def test_app_role_receives_default_dml_and_sequence_privileges(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        cfg = build_alembic_config(db.owner_url, db.app_role)
        command.upgrade(cfg, "head")

        owner_engine = create_engine(db.owner_url)
        app_engine = create_engine(db.app_url)
        try:
            with owner_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        CREATE TABLE probe_items (
                            id SERIAL PRIMARY KEY,
                            label TEXT NOT NULL
                        )
                        """
                    )
                )

            with app_engine.begin() as conn:
                inserted_id = conn.execute(
                    text("INSERT INTO probe_items (label) VALUES (:label) RETURNING id"),
                    {"label": "first"},
                ).scalar_one()
                assert inserted_id == 1

                conn.execute(
                    text("UPDATE probe_items SET label = :label WHERE id = :id"),
                    {"label": "updated", "id": inserted_id},
                )
                label = conn.execute(
                    text("SELECT label FROM probe_items WHERE id = :id"),
                    {"id": inserted_id},
                ).scalar_one()
                assert label == "updated"

                conn.execute(
                    text("DELETE FROM probe_items WHERE id = :id"),
                    {"id": inserted_id},
                )
                remaining = conn.execute(text("SELECT COUNT(*) FROM probe_items")).scalar_one()
                assert remaining == 0
        finally:
            app_engine.dispose()
            owner_engine.dispose()


def test_migration_rejects_superuser_runtime_role(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        cfg = build_alembic_config(db.owner_url, app_role="postgres")
        with pytest.raises(RuntimeError, match="NOSUPERUSER and NOBYPASSRLS"):
            command.upgrade(cfg, "head")


def test_migration_rejects_nonexistent_runtime_role(
    disposable_database_factory: Callable[[], AbstractContextManager[DisposableDatabase]],
) -> None:
    with disposable_database_factory() as db:
        cfg = build_alembic_config(db.owner_url, app_role="nonexistent_mem_role")
        with pytest.raises(RuntimeError, match="does not exist"):
            command.upgrade(cfg, "head")

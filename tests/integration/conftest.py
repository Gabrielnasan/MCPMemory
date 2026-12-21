"""Disposable PostgreSQL fixtures for integration tests."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
import os
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine.url import make_url

from tests.conftest import PROJECT_ROOT

TEST_OWNER_ROLE = "mem_test_owner"
TEST_APP_ROLE = "mem_test_app"
TEST_OWNER_PASSWORD = "test-owner-password"
TEST_APP_PASSWORD = "test-app-password"
DISPOSABLE_DB_PREFIX = "mem_test_"


@dataclass(frozen=True)
class DisposableDatabase:
    """Connection parameters for a temporary test database."""

    name: str
    owner_url: str
    app_url: str
    owner_role: str
    app_role: str


def build_alembic_config(database_url: str, app_role: str = TEST_APP_ROLE) -> Config:
    """Build an Alembic Config object without mutating process environment variables."""
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.attributes["database_url"] = database_url
    cfg.attributes["app_role"] = app_role
    return cfg


def _ensure_role(admin_url: str, role_name: str, password: str, attributes: str) -> None:
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            quoted_role = conn.dialect.identifier_preparer.quote(role_name)
            exists = conn.execute(
                text("SELECT 1 FROM pg_roles WHERE rolname = :role_name"),
                {"role_name": role_name},
            ).scalar()
            if exists is None:
                conn.execute(
                    text(f"CREATE ROLE {quoted_role} {attributes} PASSWORD '{password}'")
                )
            else:
                conn.execute(
                    text(f"ALTER ROLE {quoted_role} {attributes} PASSWORD '{password}'")
                )
    finally:
        engine.dispose()


@contextmanager
def _create_disposable_database(admin_url: str) -> Iterator[DisposableDatabase]:
    db_name = f"{DISPOSABLE_DB_PREFIX}{uuid.uuid4().hex[:8]}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            quoted_db = conn.dialect.identifier_preparer.quote(db_name)
            quoted_owner = conn.dialect.identifier_preparer.quote(TEST_OWNER_ROLE)
            conn.execute(text(f"CREATE DATABASE {quoted_db} OWNER {quoted_owner}"))

        base_url = make_url(admin_url)
        owner_url = base_url.set(
            username=TEST_OWNER_ROLE,
            password=TEST_OWNER_PASSWORD,
            database=db_name,
        ).render_as_string(hide_password=False)
        app_url = base_url.set(
            username=TEST_APP_ROLE,
            password=TEST_APP_PASSWORD,
            database=db_name,
        ).render_as_string(hide_password=False)

        yield DisposableDatabase(
            name=db_name,
            owner_url=owner_url,
            app_url=app_url,
            owner_role=TEST_OWNER_ROLE,
            app_role=TEST_APP_ROLE,
        )
    finally:
        if not db_name.startswith(DISPOSABLE_DB_PREFIX):
            admin_engine.dispose()
            msg = f"Refusing to drop database outside test prefix: {db_name!r}"
            raise RuntimeError(msg)
        try:
            with admin_engine.connect() as conn:
                quoted_db = conn.dialect.identifier_preparer.quote(db_name)
                conn.execute(text(f"DROP DATABASE IF EXISTS {quoted_db} WITH (FORCE)"))
        finally:
            admin_engine.dispose()


@pytest.fixture(scope="session")
def admin_database_url() -> str:
    """Return the admin PostgreSQL URL for creating disposable test databases."""
    url = os.environ.get("MEM_TEST_ADMIN_DATABASE_URL", "").strip()
    if not url:
        if os.environ.get("MEM_REQUIRE_POSTGRES") == "1":
            pytest.fail(
                "MEM_REQUIRE_POSTGRES=1, mas MEM_TEST_ADMIN_DATABASE_URL não está configurada."
            )
        pytest.skip(
            "PostgreSQL descartável não configurado "
            "(defina MEM_TEST_ADMIN_DATABASE_URL para executar testes de integração)."
        )
    return url


@pytest.fixture(scope="session")
def postgres_roles(admin_database_url: str) -> tuple[str, str]:
    """Ensure least-privilege test owner and runtime roles exist in PostgreSQL."""
    _ensure_role(
        admin_database_url,
        TEST_OWNER_ROLE,
        TEST_OWNER_PASSWORD,
        "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE",
    )
    _ensure_role(
        admin_database_url,
        TEST_APP_ROLE,
        TEST_APP_PASSWORD,
        "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE",
    )
    return TEST_OWNER_ROLE, TEST_APP_ROLE


@pytest.fixture
def disposable_database_factory(
    admin_database_url: str,
    postgres_roles: tuple[str, str],
) -> Callable[[], AbstractContextManager[DisposableDatabase]]:
    """Provide a factory that creates and destroys a fresh disposable database."""
    _ = postgres_roles

    def _factory() -> AbstractContextManager[DisposableDatabase]:
        return _create_disposable_database(admin_database_url)

    return _factory


@pytest.fixture(scope="session")
def migrated_database(
    admin_database_url: str,
    postgres_roles: tuple[str, str],
) -> Iterator[DisposableDatabase]:
    """Create one disposable database migrated to head for read-only/probe tests."""
    _ = postgres_roles
    with _create_disposable_database(admin_database_url) as db:
        cfg = build_alembic_config(db.owner_url, db.app_role)
        command.upgrade(cfg, "head")
        yield db

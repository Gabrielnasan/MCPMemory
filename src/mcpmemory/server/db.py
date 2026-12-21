"""Database engine and transaction helpers for the MCPMemory server."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import Connection, Engine, create_engine, text


def create_db_engine(
    url: str,
    *,
    pool_size: int = 5,
    max_overflow: int = 5,
) -> Engine:
    """Create a SQLAlchemy engine sized for resilient, low-memory operation."""
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
    )


@contextmanager
def user_transaction(engine: Engine, user_id: UUID) -> Iterator[Connection]:
    """Open a transaction scoped to the authenticated user via SET LOCAL semantics."""
    with engine.begin() as connection:
        connection.execute(
            text("SELECT set_config('app.user_id', :user_id, true)"),
            {"user_id": str(user_id)},
        )
        yield connection

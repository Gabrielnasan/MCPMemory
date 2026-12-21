"""Database engine helpers for the MCPMemory server."""

from sqlalchemy import Engine, create_engine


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

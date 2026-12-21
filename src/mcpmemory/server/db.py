"""Database engine helpers for the MCPMemory server."""

from sqlalchemy import Engine, create_engine


def create_db_engine(url: str) -> Engine:
    """Create a SQLAlchemy engine configured for resilient database connections."""
    return create_engine(url, pool_pre_ping=True)

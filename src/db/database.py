"""Database engine, session factory, and initialization.

Provides async SQLAlchemy setup with SQLite (via aiosqlite).
Call init_db() once at startup to create all tables.

Engine and session factory are lazily initialized to allow environment
variables to be set programmatically before the first database access
(important for tests).
"""

from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.logging_config import get_logger

logger = get_logger(__name__)

# Lazy-initialized globals
_engine = None
_session_factory: async_sessionmaker | None = None


def _get_engine():
    """Get or create the async SQLAlchemy engine (lazy init)."""
    global _engine, _session_factory
    if _engine is None:
        from src.config import settings

        database_url = settings.database_url
        _engine = create_async_engine(database_url, echo=False)
        _session_factory = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
    return _engine


def _get_session_factory() -> async_sessionmaker:
    """Get or create the async session factory (lazy init)."""
    _get_engine()
    return _session_factory


def reset_engine() -> None:
    """Drop the cached engine/session factory (tests).

    The engine is a module global built from `settings.database_url`, which
    points at the PRODUCTION `data/trades.db`. Anything that calls `init_db()`
    (e.g. the backtest engine) therefore opens the live database, and while
    `scalpmaster-watch` is writing it SQLite answers "database is locked".
    Clearing the globals lets a test point `settings.database_url` somewhere
    harmless before the first access.
    """
    global _engine, _session_factory
    _engine = None
    _session_factory = None


async def init_db() -> None:
    """Create all database tables if they don't already exist.

    Safe to call at startup — uses CREATE TABLE IF NOT EXISTS.
    Must be called after all models are imported.
    """
    from src.config import settings
    from src.db.models import Base as ModelsBase

    engine = _get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(ModelsBase.metadata.create_all)

    logger.info("database_initialized", url=settings.database_url)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Get an async database session (context manager).

    Usage:
        async for session in get_session():
            ...

    Yields:
        An AsyncSession bound to the database.
    """
    factory = _get_session_factory()
    async with factory() as session:
        yield session


async def close_db() -> None:
    """Dispose the database engine and release connections.

    Should be called during graceful application shutdown.
    """
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
    logger.info("database_closed")


# ---------------------------------------------------------------------------
# Convenience: direct access to the session factory for callers that need
# the factory object itself (e.g., to create sessions in a loop).
# ---------------------------------------------------------------------------


def get_async_session_factory() -> async_sessionmaker:
    """Return the lazy-initialized async session factory.

    Callers that need the factory object itself (rather than a yielded
    session) should use this function.

    Returns:
        The async_sessionmaker instance.
    """
    return _get_session_factory()
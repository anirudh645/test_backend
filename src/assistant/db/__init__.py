"""Async SQLite database engine and session management (WAL mode, FK enforced)."""

from __future__ import annotations

from pathlib import Path
from typing import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def async_sqlite_url(db_path: str | Path) -> str:
    resolved = Path(db_path).expanduser().resolve()
    return f"sqlite+aiosqlite:///{resolved.as_posix()}"


def sync_sqlite_url(db_path: str | Path) -> str:
    resolved = Path(db_path).expanduser().resolve()
    return f"sqlite:///{resolved.as_posix()}"


def create_db_engine(db_path: str | Path, *, echo: bool = False) -> AsyncEngine:
    """Create an async SQLite engine tuned for local durability and foreign keys."""
    resolved = Path(db_path).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(
        async_sqlite_url(resolved),
        echo=echo,
        future=True,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


class Database:
    """Lightweight owner of an async SQLite engine and session maker."""

    def __init__(self, db_path: str | Path, *, echo: bool = False) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.engine = create_db_engine(self.db_path, echo=echo)
        self.session_factory = create_session_factory(self.engine)

    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as sess:
            yield sess

    async def dispose(self) -> None:
        await self.engine.dispose()

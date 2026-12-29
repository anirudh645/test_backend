"""Programmatic Alembic migration helpers for upgrading, downgrading, and inspecting SQLite schema."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine

from . import sync_sqlite_url


def _alembic_config(db_path: str | Path) -> Config:
    server_root = Path(__file__).resolve().parents[3]
    ini_path = server_root / "alembic.ini"
    migrations_dir = Path(__file__).resolve().parent / "migrations"
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(migrations_dir))
    resolved = Path(db_path).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    cfg.set_main_option("sqlalchemy.url", sync_sqlite_url(resolved))
    return cfg


def upgrade_db(db_path: str | Path, revision: str = "head") -> None:
    """Apply migrations up to `revision` (defaults to latest 'head')."""
    command.upgrade(_alembic_config(db_path), revision)


def downgrade_db(db_path: str | Path, revision: str = "base") -> None:
    """Roll back migrations down to `revision` (e.g. 'base' or '-1')."""
    command.downgrade(_alembic_config(db_path), revision)


def current_revision(db_path: str | Path) -> str | None:
    """Return the currently applied Alembic revision ID, or None if uninitialized."""
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.exists():
        return None
    engine = create_engine(sync_sqlite_url(resolved))
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn)
            return context.get_current_revision()
    finally:
        engine.dispose()

"""
app/storage/__init__.py — Storage factory selecting SQLite WAL or PostgreSQL/TimescaleDB.
"""
from __future__ import annotations

from typing import Optional

from app import config
from app.storage.base import TelemetryStorage
from app.storage.sqlite_store import SqliteStorage

_storage_singleton: Optional[TelemetryStorage] = None


def get_storage() -> TelemetryStorage:
    global _storage_singleton
    if _storage_singleton is None:
        if config.DATABASE_URL.startswith(("postgresql://", "postgres://")):
            from app.storage.postgres_store import PostgresStorage
            _storage_singleton = PostgresStorage(config.DATABASE_URL)
        else:
            _storage_singleton = SqliteStorage()
    return _storage_singleton


def reset_storage_for_tests() -> None:
    global _storage_singleton
    _storage_singleton = None

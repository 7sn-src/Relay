"""SQLite persistence for per-server relay activation.

``active_users`` has one row per ``(user_id, guild_id)`` pair:

* ``user_id``      - Discord user ID (snowflake, stored as INTEGER)
* ``guild_id``     - Discord server ID (snowflake, stored as INTEGER)
* ``is_active``    - 1 while the member's messages are relayed, 0 after /deactivate
* ``activated_at`` - ISO-8601 UTC timestamp of the last /activate

Deactivation only flips ``is_active`` to 0 so the row stays around for
reference. Every "is this member active?" check requires ``is_active = 1``.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS active_users (
    user_id      INTEGER NOT NULL,
    guild_id     INTEGER NOT NULL,
    is_active    INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    activated_at TEXT,
    PRIMARY KEY (user_id, guild_id)
);
CREATE INDEX IF NOT EXISTS idx_active_users_guild_active
    ON active_users (guild_id, is_active);
"""


class DatabaseError(RuntimeError):
    """Raised when a database operation cannot be completed."""


@dataclass(frozen=True)
class Activation:
    """One row of the ``active_users`` table."""

    user_id: int
    guild_id: int
    is_active: bool
    activated_at: Optional[str]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Small async wrapper around a single SQLite connection.

    aiosqlite runs each statement on its own worker thread, so blocking disk
    I/O never stalls the bot's event loop. WAL mode plus a busy timeout lets
    concurrent readers/writers coexist (for example a second tool inspecting
    the file while the bot is running).
    """

    def __init__(self, path: Union[str, Path]):
        self.path = Path(path)
        self._conn: Optional[aiosqlite.Connection] = None

    @property
    def is_connected(self) -> bool:
        return self._conn is not None

    async def connect(self) -> None:
        """Open the database file, creating the folder/schema if needed."""
        if self._conn is not None:
            return
        conn: Optional[aiosqlite.Connection] = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.path)
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA synchronous=NORMAL")
            await conn.execute("PRAGMA busy_timeout=5000")
            await conn.executescript(SCHEMA)
            await conn.commit()
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                try:
                    await conn.close()
                except sqlite3.Error:
                    pass
            raise DatabaseError(f"Could not open database '{self.path}': {exc}") from exc
        self._conn = conn

    async def close(self) -> None:
        if self._conn is None:
            return
        conn, self._conn = self._conn, None
        try:
            await conn.close()
        except sqlite3.Error:
            pass

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise DatabaseError("Database is not connected.")
        return self._conn

    async def _rollback_quietly(self, conn: aiosqlite.Connection) -> None:
        try:
            await conn.rollback()
        except sqlite3.Error:
            pass

    async def activate(
        self,
        user_id: int,
        guild_id: int,
        *,
        activated_at: Optional[str] = None,
    ) -> Activation:
        """Activate (or refresh) the relay for ``user_id`` in ``guild_id``."""
        conn = self._require_conn()
        timestamp = activated_at or utc_now_iso()
        try:
            await conn.execute(
                """
                INSERT INTO active_users (user_id, guild_id, is_active, activated_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    is_active = 1,
                    activated_at = excluded.activated_at
                """,
                (user_id, guild_id, timestamp),
            )
            await conn.commit()
        except sqlite3.Error as exc:
            await self._rollback_quietly(conn)
            raise DatabaseError(f"Activation failed: {exc}") from exc
        return Activation(user_id=user_id, guild_id=guild_id, is_active=True, activated_at=timestamp)

    async def deactivate(self, user_id: int, guild_id: int) -> bool:
        """Deactivate ``user_id`` in ``guild_id``.

        Returns True if the member was active, False if they already were
        inactive or never activated. Only that one row is touched, so other
        members and other servers are unaffected.
        """
        conn = self._require_conn()
        try:
            cursor = await conn.execute(
                """
                UPDATE active_users
                SET is_active = 0
                WHERE user_id = ? AND guild_id = ? AND is_active = 1
                """,
                (user_id, guild_id),
            )
            changed = cursor.rowcount > 0
            await conn.commit()
            return changed
        except sqlite3.Error as exc:
            await self._rollback_quietly(conn)
            raise DatabaseError(f"Deactivation failed: {exc}") from exc

    async def is_active(self, user_id: int, guild_id: int) -> bool:
        """Return True only if this member is currently active in this guild."""
        conn = self._require_conn()
        try:
            async with conn.execute(
                """
                SELECT 1 FROM active_users
                WHERE user_id = ? AND guild_id = ? AND is_active = 1
                LIMIT 1
                """,
                (user_id, guild_id),
            ) as cursor:
                row = await cursor.fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise DatabaseError(f"Activation lookup failed: {exc}") from exc

    async def get_activation(self, user_id: int, guild_id: int) -> Optional[Activation]:
        """Return the stored row for ``(user_id, guild_id)``, active or not."""
        conn = self._require_conn()
        try:
            async with conn.execute(
                """
                SELECT user_id, guild_id, is_active, activated_at
                FROM active_users
                WHERE user_id = ? AND guild_id = ?
                """,
                (user_id, guild_id),
            ) as cursor:
                row = await cursor.fetchone()
        except sqlite3.Error as exc:
            raise DatabaseError(f"Activation lookup failed: {exc}") from exc
        if row is None:
            return None
        return Activation(
            user_id=row["user_id"],
            guild_id=row["guild_id"],
            is_active=bool(row["is_active"]),
            activated_at=row["activated_at"],
        )

    async def list_active_users(self, guild_id: int) -> list[int]:
        """Return user IDs currently active in ``guild_id``."""
        conn = self._require_conn()
        try:
            async with conn.execute(
                """
                SELECT user_id FROM active_users
                WHERE guild_id = ? AND is_active = 1
                ORDER BY activated_at, user_id
                """,
                (guild_id,),
            ) as cursor:
                rows = await cursor.fetchall()
        except sqlite3.Error as exc:
            raise DatabaseError(f"Activation listing failed: {exc}") from exc
        return [int(row["user_id"]) for row in rows]

    async def get_activations(self, guild_id: Optional[int] = None) -> list[Activation]:
        """Return every stored row, optionally filtered to one guild."""
        conn = self._require_conn()
        try:
            if guild_id is None:
                cursor = await conn.execute(
                    "SELECT user_id, guild_id, is_active, activated_at FROM active_users ORDER BY guild_id, user_id"
                )
            else:
                cursor = await conn.execute(
                    "SELECT user_id, guild_id, is_active, activated_at FROM active_users WHERE guild_id = ? ORDER BY user_id",
                    (guild_id,),
                )
            async with cursor:
                rows = await cursor.fetchall()
        except sqlite3.Error as exc:
            raise DatabaseError(f"Activation listing failed: {exc}") from exc
        return [
            Activation(
                user_id=row["user_id"],
                guild_id=row["guild_id"],
                is_active=bool(row["is_active"]),
                activated_at=row["activated_at"],
            )
            for row in rows
        ]

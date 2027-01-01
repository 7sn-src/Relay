"""Tests for the SQLite activation store, including persistence across restarts."""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Database, DatabaseError  # noqa: E402

USER_A = 111111111111111111
USER_B = 222222222222222222
GUILD_1 = 900000000000000001
GUILD_2 = 900000000000000002


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "nested" / "relay.db"
        self.db = Database(self.path)
        await self.db.connect()
        self.addCleanup(self._cleanup, self.db)

    async def _cleanup(self, db: Database) -> None:
        await db.close()

    async def test_schema_has_required_columns(self) -> None:
        self.assertTrue(self.path.is_file())
        conn = sqlite3.connect(self.path)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(active_users)")}
        finally:
            conn.close()
        self.assertEqual(columns, {"user_id", "guild_id", "is_active", "activated_at"})

    async def test_activate_stores_row(self) -> None:
        activation = await self.db.activate(USER_A, GUILD_1)
        self.assertTrue(activation.is_active)
        self.assertTrue(await self.db.is_active(USER_A, GUILD_1))

        row = await self.db.get_activation(USER_A, GUILD_1)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.user_id, USER_A)
        self.assertEqual(row.guild_id, GUILD_1)
        self.assertTrue(row.is_active)
        # activated_at is a parseable ISO-8601 timestamp with a timezone.
        parsed = datetime.fromisoformat(row.activated_at or "")
        self.assertIsNotNone(parsed.tzinfo)

    async def test_activation_is_independent_per_guild(self) -> None:
        await self.db.activate(USER_A, GUILD_1)
        self.assertTrue(await self.db.is_active(USER_A, GUILD_1))
        self.assertFalse(await self.db.is_active(USER_A, GUILD_2))
        self.assertFalse(await self.db.is_active(USER_B, GUILD_1))
        self.assertIsNone(await self.db.get_activation(USER_A, GUILD_2))

        await self.db.activate(USER_A, GUILD_2)
        self.assertTrue(await self.db.is_active(USER_A, GUILD_2))
        self.assertEqual(sorted(await self.db.list_active_users(GUILD_1)), [USER_A])
        self.assertEqual(sorted(await self.db.list_active_users(GUILD_2)), [USER_A])

    async def test_reactivation_refreshes_timestamp(self) -> None:
        first = await self.db.activate(USER_A, GUILD_1, activated_at="2026-01-01T00:00:00+00:00")
        second = await self.db.activate(USER_A, GUILD_1, activated_at="2026-02-02T00:00:00+00:00")
        self.assertEqual(first.activated_at, "2026-01-01T00:00:00+00:00")
        self.assertEqual(second.activated_at, "2026-02-02T00:00:00+00:00")
        rows = await self.db.get_activations(GUILD_1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].activated_at, "2026-02-02T00:00:00+00:00")

    async def test_deactivate_only_affects_one_member_in_one_guild(self) -> None:
        await self.db.activate(USER_A, GUILD_1)
        await self.db.activate(USER_B, GUILD_1)
        await self.db.activate(USER_A, GUILD_2)

        changed = await self.db.deactivate(USER_A, GUILD_1)
        self.assertTrue(changed)

        self.assertFalse(await self.db.is_active(USER_A, GUILD_1))
        self.assertTrue(await self.db.is_active(USER_B, GUILD_1))  # other member unaffected
        self.assertTrue(await self.db.is_active(USER_A, GUILD_2))  # other server unaffected
        self.assertEqual(await self.db.list_active_users(GUILD_1), [USER_B])

        row = await self.db.get_activation(USER_A, GUILD_1)
        assert row is not None
        self.assertFalse(row.is_active)  # row kept for history, marked inactive

    async def test_deactivate_is_idempotent(self) -> None:
        await self.db.activate(USER_A, GUILD_1)
        self.assertTrue(await self.db.deactivate(USER_A, GUILD_1))
        self.assertFalse(await self.db.deactivate(USER_A, GUILD_1))
        self.assertFalse(await self.db.deactivate(999, GUILD_1))

    async def test_activation_survives_reopen(self) -> None:
        await self.db.activate(USER_A, GUILD_1)
        await self.db.activate(USER_B, GUILD_2)
        await self.db.deactivate(USER_B, GUILD_2)
        await self.db.close()

        reopened = Database(self.path)  # simulates a bot restart
        await reopened.connect()
        try:
            self.assertTrue(await reopened.is_active(USER_A, GUILD_1))
            self.assertFalse(await reopened.is_active(USER_B, GUILD_2))
            self.assertEqual(await reopened.list_active_users(GUILD_1), [USER_A])
            self.assertEqual(await reopened.list_active_users(GUILD_2), [])
        finally:
            await reopened.close()

    async def test_operations_without_connection_raise_database_error(self) -> None:
        unconnected = Database(Path(self._tmp.name) / "other.db")
        with self.assertRaises(DatabaseError):
            await unconnected.is_active(USER_A, GUILD_1)
        with self.assertRaises(DatabaseError):
            await unconnected.activate(USER_A, GUILD_1)
        with self.assertRaises(DatabaseError):
            await unconnected.deactivate(USER_A, GUILD_1)

    async def test_connect_failure_raises_database_error(self) -> None:
        # A directory at the database path cannot be opened as a SQLite file.
        bad_path = Path(self._tmp.name) / "is_a_directory"
        bad_path.mkdir()
        broken = Database(bad_path)
        with self.assertRaises(DatabaseError):
            await broken.connect()
        self.assertFalse(broken.is_connected)

    async def test_closed_database_raises_database_error(self) -> None:
        await self.db.close()
        with self.assertRaises(DatabaseError):
            await self.db.is_active(USER_A, GUILD_1)
        # close() is safe to call twice
        await self.db.close()


if __name__ == "__main__":
    unittest.main()

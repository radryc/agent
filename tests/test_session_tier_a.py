"""Tier A coverage for app.agent.session (SQLite persistence)."""

import asyncio
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import session  # noqa: E402


class SessionStoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        url = f"sqlite+aiosqlite:///{self.db_path}"
        self._patch = patch.object(session.settings, "database_url", url)
        self._patch.start()
        await session.init_db()

    async def asyncTearDown(self):
        await session.close_db()
        self._patch.stop()
        self.tmp.cleanup()

    async def test_create_list_get_and_delete_session(self):
        created = await session.create_session("Chat", persona="otto")
        self.assertEqual(created["title"], "Chat")
        self.assertEqual(created["active_persona"], "otto")

        listed = await session.list_sessions()
        self.assertEqual([item["id"] for item in listed], [created["id"]])

        fetched = await session.get_session(created["id"])
        self.assertEqual(fetched["title"], "Chat")
        self.assertEqual(fetched["messages"], [])

        self.assertIsNone(await session.get_session("missing"))
        self.assertTrue(await session.delete_session(created["id"]))
        self.assertFalse(await session.delete_session(created["id"]))
        self.assertIsNone(await session.get_session(created["id"]))

    async def test_messages_metadata_and_ordering(self):
        created = await session.create_session()
        sid = created["id"]

        first = await session.add_message(sid, "user", "hello")
        second = await session.add_message(
            sid, "assistant", "hi", persona="otto", metadata={"k": "v", "n": 1}
        )
        await session.add_message(sid, "user", "third")

        detail = await session.get_session(sid)
        self.assertEqual(
            [m["content"] for m in detail["messages"]], ["hello", "hi", "third"]
        )
        self.assertEqual(first["metadata"], None)
        self.assertEqual(second["metadata"], {"k": "v", "n": 1})
        self.assertIsNotNone(second["created_at"])

        messages = await session.get_messages(sid)
        self.assertEqual(
            messages,
            [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
                {"role": "user", "content": "third"},
            ],
        )

    async def test_message_metadata_with_non_serializable_value(self):
        created = await session.create_session()
        sid = created["id"]
        await session.add_message(sid, "user", "x", metadata={"when": object()})
        detail = await session.get_session(sid)
        self.assertIn("when", detail["messages"][0]["metadata"])

    async def test_metadata_parse_variants(self):
        self.assertIsNone(session._parse_metadata(None))
        self.assertIsNone(session._parse_metadata(""))
        self.assertIsNone(session._parse_metadata("not json"))
        self.assertIsNone(session._parse_metadata("[1, 2]"))
        self.assertEqual(session._parse_metadata('{"a": 1}'), {"a": 1})

    async def test_title_and_persona_updates(self):
        created = await session.create_session()
        sid = created["id"]

        updated = await session.update_session_title(sid, "Renamed")
        self.assertEqual(updated["title"], "Renamed")
        self.assertIsNone(await session.update_session_title("missing", "x"))

        await session.set_active_persona(sid, "steve")
        fetched = await session.get_session(sid)
        self.assertEqual(fetched["active_persona"], "steve")
        # Missing sessions are ignored.
        await session.set_active_persona("missing", "steve")

    async def test_add_message_updates_session_timestamp(self):
        created = await session.create_session()
        sid = created["id"]
        before = created["updated_at"]
        await asyncio.sleep(0.01)
        await session.add_message(sid, "user", "bump")
        fetched = await session.get_session(sid)
        self.assertGreaterEqual(fetched["updated_at"], before)

    async def test_terminal_state_upsert_and_get(self):
        sid = str(uuid.uuid4())
        self.assertIsNone(await session.get_terminal_state(sid))

        created = await session.upsert_terminal_state(sid, "/repo", shell="/bin/zsh")
        self.assertEqual(created["cwd"], "/repo")
        self.assertEqual(created["shell"], "/bin/zsh")

        fetched = await session.get_terminal_state(sid)
        self.assertEqual(fetched["cwd"], "/repo")

        updated = await session.upsert_terminal_state(sid, "/repo/sub")
        self.assertEqual(updated["shell"], "/bin/bash")
        self.assertEqual((await session.get_terminal_state(sid))["cwd"], "/repo/sub")

    async def test_terminal_history(self):
        sid = str(uuid.uuid4())
        self.assertIsNone(await session.add_terminal_history(sid, "   "))
        first = await session.add_terminal_history(sid, "ls -la ")
        second = await session.add_terminal_history(sid, "pwd")
        self.assertEqual(first["command"], "ls -la")
        self.assertEqual(second["position"], 1)

        history = await session.list_terminal_history(sid)
        self.assertEqual([h["command"] for h in history], ["ls -la", "pwd"])

        limited = await session.list_terminal_history(sid, limit=1)
        self.assertEqual([h["command"] for h in limited], ["pwd"])
        clamped = await session.list_terminal_history(sid, limit=0)
        self.assertEqual(len(clamped), 1)

    async def test_delete_session_removes_children(self):
        created = await session.create_session()
        sid = created["id"]
        await session.add_message(sid, "user", "x")
        await session.upsert_terminal_state(sid, "/tmp")
        await session.add_terminal_history(sid, "ls")
        self.assertTrue(await session.delete_session(sid))
        self.assertIsNone(await session.get_terminal_state(sid))
        self.assertEqual(await session.list_terminal_history(sid), [])

    async def test_schema_migration_adds_columns(self):
        # Build a legacy sessions table without the persona column and run the
        # synchronous migration helper over it.
        async with session._engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE sessions")
            await conn.exec_driver_sql(
                "CREATE TABLE sessions (id VARCHAR PRIMARY KEY, title VARCHAR,"
                " created_at DATETIME, updated_at DATETIME)"
            )
            await conn.exec_driver_sql("DROP TABLE messages")
            await conn.exec_driver_sql(
                "CREATE TABLE messages (id VARCHAR PRIMARY KEY, session_id VARCHAR,"
                " role VARCHAR, content TEXT, position INTEGER, created_at DATETIME)"
            )
            await conn.run_sync(session._migrate_schema_sync)
            rows = (await conn.exec_driver_sql("PRAGMA table_info(sessions)")).fetchall()
            columns = {row[1] for row in rows}
            self.assertIn("active_persona", columns)
            msg_rows = (await conn.exec_driver_sql("PRAGMA table_info(messages)")).fetchall()
            msg_columns = {row[1] for row in msg_rows}
            self.assertIn("persona", msg_columns)
            self.assertIn("metadata_json", msg_columns)
            # Running it again is a no-op.
            await conn.run_sync(session._migrate_schema_sync)

    async def test_migration_swallows_errors(self):
        class Boom:
            def exec_driver_sql(self, *_args, **_kwargs):
                raise RuntimeError("boom")

        # No exception escapes the defensive migration helper.
        session._migrate_schema_sync(Boom())

    async def test_close_db_without_engine(self):
        await session.close_db()
        with patch.object(session, "_engine", None):
            await session.close_db()


if __name__ == "__main__":
    unittest.main()

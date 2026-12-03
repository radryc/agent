from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import text

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.nightwatch import store as store_mod  # noqa: E402
from app.nightwatch.store import NightwatchStore  # noqa: E402


class HelperTest(unittest.TestCase):
    def test_loads_and_parse_dt(self):
        self.assertEqual(store_mod._loads("not-json", {"d": 1}), {"d": 1})
        self.assertEqual(store_mod._loads(None, []), [])
        aware = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        self.assertEqual(store_mod._parse_dt(aware), datetime(2026, 1, 2, 3, 4))
        self.assertEqual(
            store_mod._parse_dt("2026-01-02T03:04:00Z"), datetime(2026, 1, 2, 3, 4)
        )
        self.assertIsNone(store_mod._parse_dt("not-a-date"))
        self.assertIsNone(store_mod._parse_dt(None))

    def test_session_before_init(self):
        with self.assertRaises(RuntimeError):
            NightwatchStore("sqlite+aiosqlite:///:memory:")._session()


class StoreEdgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = NightwatchStore(f"sqlite+aiosqlite:///{self.tmp.name}")
        await self.store.init()
        self.incident = await self.store.create_incident(
            partition="p",
            correlation_key="p/svc",
            title="HighErrorRate · p.svc",
            severity="critical",
        )

    async def asyncTearDown(self):
        await self.store.close()
        Path(self.tmp.name).unlink(missing_ok=True)

    async def test_incident_edges(self):
        self.assertIsNone(await self.store.update_incident("missing", summary="x"))
        self.assertIsNone(await self.store.close_incident("missing", "nope"))
        first = await self.store.close_incident(self.incident["id"], "fixed")
        self.assertEqual(first["status"], "resolved")
        second = await self.store.close_incident(self.incident["id"], "again")
        self.assertEqual(second["status"], "resolved")

    async def test_alert_requires_fingerprint(self):
        with self.assertRaises(ValueError):
            await self.store.upsert_alert(self.incident["id"], {})

    async def test_findings_links_and_improvements(self):
        finding = await self.store.add_finding(
            incident_id=self.incident["id"],
            candidate_partition="p",
            candidate_service="p.svc",
            signals=[{"name": "latency", "value": 1}],
        )
        self.assertEqual(finding["signals"], [{"name": "latency", "value": 1}])

        self.assertEqual(await self.store.link_related_incidents("missing", ["x"]), [])
        linked = await self.store.link_related_incidents(self.incident["id"], ["other"])
        self.assertEqual(linked, ["other"])

        improvement, created = await self.store.add_improvement(
            incident_id=self.incident["id"], title="Add SLO"
        )
        self.assertTrue(created)
        again, created = await self.store.add_improvement(
            incident_id=self.incident["id"], title="Add SLO"
        )
        self.assertFalse(created)
        self.assertEqual(again["id"], improvement["id"])

        self.assertIsNotNone(await self.store.get_improvement(improvement["id"]))
        self.assertIsNone(await self.store.get_improvement("missing"))
        self.assertIsNone(await self.store.mark_improvement_handoff("missing", "sess"))
        handed = await self.store.mark_improvement_handoff(improvement["id"], "sess")
        self.assertEqual(handed["status"], "handed_off")

    async def test_activity_and_brief_filters(self):
        await self.store.append_event(
            incident_id=self.incident["id"], type="test.event", summary="event"
        )
        await self.store.update_incident(self.incident["id"], handoff_status="handed_off")
        since = datetime.utcnow() - timedelta(minutes=5)

        activity = await self.store.activity(
            since=since, partition="p", allowed_partitions={"p"}
        )
        self.assertTrue(activity)

        brief = await self.store.brief(
            since=since, user_subject="u", allowed_partitions={"p"}
        )
        self.assertEqual(brief["counts"]["incidents"], 1)
        entry = brief["partitions"][0]
        self.assertEqual(entry["handed_off"], 1)
        self.assertEqual(entry["open"], 1)

    async def test_cleanup(self):
        old = datetime.utcnow() - timedelta(days=10)
        async with self.store._session() as db:
            await db.execute(
                text("UPDATE incidents SET updated_at = :ts"), {"ts": old}
            )
            await db.commit()
        self.assertEqual(await self.store.cleanup(retention_days=1), 1)
        self.assertIsNone(await self.store.get_incident(self.incident["id"]))


class MigrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_adds_columns_to_old_schema(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        conn = sqlite3.connect(tmp.name)
        conn.execute("CREATE TABLE incidents (id VARCHAR PRIMARY KEY)")
        conn.commit()
        conn.close()
        store = NightwatchStore(f"sqlite+aiosqlite:///{tmp.name}")
        try:
            await store.init()
            conn = sqlite3.connect(tmp.name)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(incidents)")}
            conn.close()
            self.assertIn("related_incident_ids_json", columns)
        finally:
            await store.close()
            Path(tmp.name).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()

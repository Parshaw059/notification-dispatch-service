import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from dispatch.db import connect, enqueue, history, migrate, publish, transaction

CLAIM = """UPDATE notifications SET status='processing', attempts=attempts+1,
           lease_until=unixepoch()+60, available_at=NULL, error_code=NULL WHERE id=?"""
RETRY = """UPDATE notifications SET status='retry', available_at=unixepoch()+30,
           lease_until=NULL, error_code='TIMEOUT' WHERE id=?"""


class StorageTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "test.sqlite3"
        self.db = self.enterContext(connect(self.path, "operator:test"))
        migrate(self.db)
        self.template = publish(self.db, "shipped", "email", 1, "Order {id} shipped")

    def queue(self, limit=5):
        return enqueue(self.db, self.template, "email", "demo@example.invalid",
                       {"id": "DEMO-7"}, limit)

    def test_second_migration_preserves_data(self):
        job = self.queue()
        self.assertEqual(migrate(self.db), [])
        self.assertEqual(len(history(self.db, job)), 1)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_migration_failure_rolls_back_and_drift_is_rejected(self):
        folder = self.path.parent
        first = folder / "001_first.sql"
        first.write_text("CREATE TABLE example(id INTEGER);")
        second = folder / "002_second.sql"
        second.write_text("INVALID SQL;")
        with connect(":memory:", "migrator") as db:
            with self.assertRaises(sqlite3.OperationalError):
                migrate(db, folder)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
            second.write_text("CREATE INDEX idx ON example(id);")
            self.assertEqual(len(migrate(db, folder)), 2)
            first.write_text("CREATE TABLE changed(id INTEGER);")
            with self.assertRaises(RuntimeError):
                migrate(db, folder)

    def test_three_channels_and_template_versioning(self):
        for channel in ("sms", "whatsapp"):
            template = publish(self.db, "shipped", channel, 1, "Shipped")
            job = enqueue(self.db, template, channel, "+10000000000", {})
            self.assertEqual(history(self.db, job)[0]["current"]["status"], "queued")
        job = self.queue()
        publish(self.db, "shipped", "email", 2, "New wording")
        old = self.db.execute("""SELECT t.version,t.created_by FROM notifications n
            JOIN templates t ON t.id=n.template_id WHERE n.id=?""", (job,)).fetchone()
        self.assertEqual(tuple(old), (1, "operator:test"))
        with self.assertRaises(sqlite3.IntegrityError):
            publish(self.db, "shipped", "email", 2, "Conflict")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE templates SET body='Changed'")

    def test_invalid_inputs_and_channel_mismatch(self):
        with self.assertRaises(sqlite3.IntegrityError):
            publish(self.db, "shipped", "push", 1, "Test")
        for channel, recipient, data in [
            ("sms", "+10000000000", {}), ("email", " ", {}), ("email", "a", []),
        ]:
            with self.subTest(channel=channel, recipient=recipient):
                with self.assertRaises(sqlite3.IntegrityError):
                    enqueue(self.db, self.template, channel, recipient, data)

    def test_missing_actor(self):
        with self.assertRaises(ValueError):
            with connect(self.path, " "):
                self.fail("blank actor accepted")

    def test_retry_and_success_record_before_and_after(self):
        job = self.queue()
        with connect(self.path, "worker:1") as worker:
            worker.execute(CLAIM, (job,))
            worker.execute(RETRY, (job,))
        with connect(self.path, "worker:2") as worker:
            worker.execute(CLAIM, (job,))
            worker.execute("UPDATE notifications SET status='sent',lease_until=NULL WHERE id=?",
                           (job,))
        events = history(self.db, job)
        self.assertEqual([e["actor"] for e in events],
                         ["operator:test", "worker:1", "worker:1", "worker:2", "worker:2"])
        self.assertEqual([e["current"]["status"] for e in events],
                         ["queued", "processing", "retry", "processing", "sent"])
        self.assertIsNone(events[0]["previous"])
        for before, after in zip(events, events[1:]):
            self.assertEqual(before["current"], after["previous"])
            self.assertIsNotNone(datetime.fromisoformat(after["time"]).tzinfo)
        self.assertEqual(events[-1]["current"]["attempts"], 2)
        self.assertEqual(events[3]["previous"]["error_code"], "TIMEOUT")
        self.assertNotIn("demo@example.invalid", str(events))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(CLAIM, (job,))

    def test_retry_budget_and_dead_letter(self):
        job = self.queue(limit=1)
        self.db.execute(CLAIM, (job,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(RETRY, (job,))
        self.db.execute("""UPDATE notifications SET status='dead_letter',
            lease_until=NULL,error_code='EXHAUSTED' WHERE id=?""", (job,))
        self.assertEqual(history(self.db, job)[-1]["current"]["status"], "dead_letter")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(CLAIM, (job,))

    def test_no_skipped_states_or_rewritten_history(self):
        job = self.queue()
        for sql in [
            "UPDATE notifications SET status='sent',available_at=NULL",
            "UPDATE notifications SET recipient='other@example.invalid'",
            "DELETE FROM notifications",
            "UPDATE notification_events SET actor='other'",
            "DELETE FROM notification_events",
        ]:
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql)
        self.assertEqual(len(history(self.db, job)), 1)

    def test_manual_audit_insert_denied(self):
        job = self.queue()
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute("""INSERT INTO notification_events(notification_id,actor,new_state)
                            VALUES (?, 'fake', '{}')""", (job,))
        self.assertEqual(len(history(self.db, job)), 1)

    def test_rollback_removes_transition_and_event_together(self):
        job = self.queue()
        with self.assertRaises(RuntimeError):
            with transaction(self.db):
                self.db.execute(CLAIM, (job,))
                raise RuntimeError("simulated failure")
        self.assertEqual(len(history(self.db, job)), 1)
        self.assertEqual(self.db.execute("SELECT status FROM notifications").fetchone()[0],
                         "queued")

    def test_due_queue_index(self):
        plan = self.db.execute("""EXPLAIN QUERY PLAN SELECT id FROM notifications
            WHERE channel=? AND status IN ('queued','retry') AND available_at<=unixepoch()
            ORDER BY available_at,id LIMIT 1""", ("email",))
        self.assertIn("queue_due", " ".join(row["detail"] for row in plan))

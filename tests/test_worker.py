from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock

from dispatch.db import connect, enqueue, history, migrate, notification_status, publish
from dispatch.worker import Message, TemporaryFailure, claim, finish, run_once


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "queue.sqlite3"
        self.api = self.enterContext(connect(self.path, "client:shop"))
        migrate(self.api)
        self.template = publish(self.api, "confirmed", "email", 1, "Order {id} confirmed.")
        self.worker = self.enterContext(connect(self.path, "worker:one"))
        self.now = 2200000000

    def clock(self):
        return self.now

    def queue(self, attempts=5):
        return enqueue(self.api, self.template, "email", "buyer@example.invalid",
                       {"id": "DEMO-42"}, max_attempts=attempts)

    def test_concurrent_workers_only_one_provider_call(self):
        key = self.queue()
        start = Barrier(2, timeout=10)
        provider = Mock()

        def compete(actor):
            with connect(self.path, actor) as db:
                start.wait()
                return run_once(db, provider, clock=self.clock)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, ("worker:a", "worker:b")))
        self.assertEqual(results.count(None), 1)
        self.assertIn({"job_id": key, "status": "sent"}, results)
        provider.assert_called_once()
        events = history(self.api, key)
        self.assertEqual([e["current"]["status"] for e in events], ["queued", "processing", "sent"])
        self.assertEqual(events[1]["actor"], events[2]["actor"])
        self.assertIn(events[1]["actor"], ("worker:a", "worker:b"))

    def test_provider_runs_outside_transaction_with_original_version(self):
        key = self.queue()
        publish(self.api, "confirmed", "email", 2, "Replacement body")

        def provider(message):
            self.assertFalse(self.worker.in_transaction)
            self.assertEqual(notification_status(self.api, key)["status"], "processing")
            self.assertEqual(message, Message(key, "email", "buyer@example.invalid",
                                               "Order DEMO-42 confirmed."))
            self.queue()  # Another writer can proceed during delivery.

        result = run_once(self.worker, provider, clock=self.clock)
        self.assertEqual(result, {"job_id": key, "status": "sent"})
        self.assertNotIn("DEMO-42", str(result))

    def test_abandoned_claim_recovered_at_expiry_and_fenced(self):
        key = self.queue()
        with connect(self.path, "worker:abandoned") as db:
            old = claim(db, 10, clock=self.clock)
        self.now += 9
        self.assertIsNone(claim(self.worker, clock=self.clock))
        self.now += 1
        new = claim(self.worker, clock=self.clock)
        self.assertEqual(new["attempts"], 2)
        self.assertEqual(finish(self.worker, old, clock=self.clock), "lease_lost")
        self.assertEqual(notification_status(self.api, key)["status"], "processing")
        self.assertEqual(finish(self.worker, new, clock=self.clock), "sent")
        events = history(self.api, key)
        self.assertEqual([e["current"]["status"] for e in events],
                         ["queued", "processing", "retry", "processing", "sent"])
        self.assertEqual(events[2]["current"]["error_code"], "LEASE_EXPIRED")
        self.assertEqual(events[2]["actor"], "worker:one")
        for before, after in zip(events, events[1:]):
            self.assertEqual(before["current"], after["previous"])

    def test_late_provider_result_cannot_finish_expired_claim(self):
        key = self.queue()

        def slow_provider(message):
            self.now += 60

        self.assertEqual(run_once(self.worker, slow_provider, clock=self.clock)["status"],
                         "lease_lost")
        self.assertEqual(notification_status(self.api, key)["status"], "processing")
        self.assertEqual(run_once(self.worker, clock=self.clock)["status"], "sent")

    def test_final_lease_expiry_stops_at_attempt_limit(self):
        key = self.queue(attempts=1)
        claim(self.worker, 5, clock=self.clock)
        self.now += 5
        self.assertIsNone(run_once(self.worker, clock=self.clock))
        state = notification_status(self.api, key)
        self.assertEqual((state["status"], state["attempts"], state["error_code"]),
                         ("dead_letter", 1, "LEASE_EXPIRED"))

    def test_retry_waits_while_new_jobs_run(self):
        key = self.queue()
        provider = Mock(side_effect=TemporaryFailure("private provider details"))
        result = run_once(self.worker, provider, clock=self.clock)
        self.assertEqual(result["status"], "retry")
        due = notification_status(self.api, key)["available_at"]
        self.assertGreater(due, self.now)
        self.assertNotIn("private provider details", str(history(self.api, key)))
        other = self.queue()
        self.assertEqual(run_once(self.worker, clock=self.clock)["job_id"], other)
        self.now = due - 1
        self.assertIsNone(run_once(self.worker, clock=self.clock))
        self.now = due
        self.assertEqual(run_once(self.worker, clock=self.clock)["job_id"], key)
        self.assertEqual(notification_status(self.api, key)["attempts"], 2)

    def test_invalid_template_data_never_reaches_provider(self):
        key = enqueue(self.api, self.template, "email", "buyer@example.invalid", {})
        provider = Mock()
        result = run_once(self.worker, provider, clock=self.clock)
        self.assertEqual(result, {"job_id": key, "status": "dead_letter"})
        provider.assert_not_called()
        self.assertEqual(notification_status(self.api, key)["error_code"], "INVALID_MESSAGE")

    def test_local_provider_handles_all_channels(self):
        for channel, recipient in (("email", "buyer@example.invalid"),
                                   ("sms", "+12025550123"), ("whatsapp", "+12025550124")):
            template = publish(self.api, "shipped", channel, 1, "Order shipped")
            key = enqueue(self.api, template, channel, recipient, {})
            self.assertEqual(run_once(self.worker, clock=self.clock),
                             {"job_id": key, "status": "sent"})
        self.assertIsNone(run_once(self.worker, clock=self.clock))

    def test_invalid_lease_does_not_consume_job(self):
        key = self.queue()
        with self.assertRaises(ValueError):
            claim(self.worker, 0, clock=self.clock)
        self.assertEqual(notification_status(self.api, key)["attempts"], 0)

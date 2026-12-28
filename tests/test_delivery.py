from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from functools import partial
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock

from dispatch.db import connect, enqueue, history, migrate, notification_status, publish
from dispatch.providers import Message, RejectedMessage, TemporaryFailure, deliver, simulate
from dispatch.worker import claim, run_once

RECIPIENTS = {"email": "demo@example.invalid", "sms": "+12025550123",
              "whatsapp": "+12025550124"}
ONE = dict.fromkeys(RECIPIENTS, 1)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "dispatch.sqlite3"
        self.api = self.enterContext(connect(self.path, "client:store"))
        migrate(self.api)
        self.db = self.enterContext(connect(self.path, "worker:one"))
        self.templates = {ch: publish(self.api, "confirmed", ch, 1, "Hi {name}, order {id}.")
                          for ch in RECIPIENTS}
        self.now = 2200000000

    def clock(self):
        return self.now

    def submit(self, channel="sms", attempts=5):
        return enqueue(self.api, self.templates[channel], channel, RECIPIENTS[channel],
                       {"name": "મીરા", "id": "DEMO-7"}, max_attempts=attempts)

    def test_worker_encodes_personalized_content_by_channel(self):
        transport = Mock(return_value=202)
        for channel, to in RECIPIENTS.items():
            job = self.submit(channel)
            result = run_once(self.db, partial(deliver, transport=transport), clock=self.clock)
            self.assertEqual(result, {"job_id": job, "status": "sent"})
            request = transport.call_args.args[0]
            self.assertEqual((request.channel, request.idempotency_key), (channel, job))
            text = "Hi મીરા, order DEMO-7."
            if channel == "email":
                mail = BytesParser(policy=policy.default).parsebytes(request.body)
                self.assertEqual(mail["To"], to)
                self.assertEqual(mail.get_content().strip(), text)
                self.assertIn(job, mail["Message-ID"])
            elif channel == "sms":
                self.assertEqual(json.loads(request.body), {"to": to, "body": text})
            else:
                self.assertEqual(json.loads(request.body), {
                    "messaging_product": "whatsapp", "to": to[1:],
                    "type": "text", "text": {"body": text}})
            self.assertNotIn(to, str(history(self.api, job)))
        self.assertEqual(transport.call_count, 3)

    def test_response_classification_for_each_channel(self):
        for channel, recipient in RECIPIENTS.items():
            msg = Message("example", channel, recipient, "Hello")
            for code in (200, 201, 202, 204):
                deliver(msg, Mock(return_value=code))
            for code in (408, 429, 500, 503):
                with self.assertRaises(TemporaryFailure):
                    deliver(msg, Mock(return_value=code))
            for code in (400, 403, 422):
                with self.assertRaises(RejectedMessage):
                    deliver(msg, Mock(return_value=code))
            for error in (TimeoutError, ConnectionError):
                with self.assertRaises(TemporaryFailure):
                    deliver(msg, Mock(side_effect=error))

    def test_timeout_backoff_caps_and_never_runs_early(self):
        job = self.submit(attempts=8)
        timeout = partial(simulate, outcome="timeout")
        for attempt, delay in enumerate((30, 60, 120, 240, 480, 900, 900), start=1):
            result = run_once(self.db, timeout, clock=self.clock)
            self.assertEqual(result["status"], "retry")
            row = notification_status(self.api, job)
            self.assertEqual(row["attempts"], attempt)
            self.assertEqual(row["available_at"], self.now + delay)
            self.now += delay - 1
            self.assertIsNone(run_once(self.db, clock=self.clock))
            self.now += 1
        self.assertEqual(run_once(self.db, clock=self.clock)["status"], "sent")
        self.assertEqual(notification_status(self.api, job)["attempts"], 8)

    def test_retry_reuses_same_job_identifier(self):
        job = self.submit()
        transport = Mock(side_effect=[503, 202])
        provider = partial(deliver, transport=transport)
        self.assertEqual(run_once(self.db, provider, clock=self.clock)["status"], "retry")
        self.now += 30
        self.assertEqual(run_once(self.db, provider, clock=self.clock)["status"], "sent")
        self.assertEqual([call.args[0].idempotency_key for call in transport.call_args_list],
                         [job, job])

    def test_permanent_failure_and_exhausted_retry_stop(self):
        for outcome, maximum, code in (("rejected", 5, "PROVIDER_REJECTED"),
                                       ("temporary", 1, "PROVIDER_TEMPORARY")):
            job = self.submit(attempts=maximum)
            result = run_once(self.db, partial(simulate, outcome=outcome), clock=self.clock)
            self.assertEqual(result["status"], "dead_letter")
            row = notification_status(self.api, job)
            self.assertEqual((row["attempts"], row["error_code"]), (1, code))
            self.assertIsNone(row["available_at"])
            self.now += 1200
            self.assertIsNone(run_once(self.db, clock=self.clock))

    def test_full_sms_channel_leaves_other_channels_available(self):
        self.submit()
        run_once(self.db, clock=self.clock, limits=ONE)
        waiting = self.submit()
        others = {self.submit("email"), self.submit("whatsapp")}
        delivered = {run_once(self.db, clock=self.clock, limits=ONE)["job_id"] for _ in range(2)}
        self.assertEqual(delivered, others)
        self.assertIsNone(run_once(self.db, clock=self.clock, limits=ONE))
        self.assertEqual(notification_status(self.api, waiting)["attempts"], 0)
        self.assertEqual(len(history(self.api, waiting)), 1)
        self.now += 59
        with connect(self.path, "worker:restart") as restarted:
            self.assertIsNone(run_once(restarted, clock=self.clock, limits=ONE))
            self.now += 1
            result = run_once(restarted, clock=self.clock, limits=ONE)
            self.assertEqual(result, {"job_id": waiting, "status": "sent"})

    def test_competing_workers_share_last_slot(self):
        jobs = {self.submit(), self.submit()}
        start = Barrier(2, timeout=10)

        def race(actor):
            with connect(self.path, actor) as db:
                start.wait()
                return run_once(db, clock=self.clock, limits=ONE)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(race, ("worker:a", "worker:b")))
        self.assertEqual(outcomes.count(None), 1)
        self.assertEqual(sorted(notification_status(self.api, j)["attempts"] for j in jobs), [0, 1])
        slots = self.api.execute("SELECT * FROM delivery_claims").fetchall()
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["actor"], history(self.api, slots[0]["job_id"])[1]["actor"])

    def test_rate_limited_retry_does_not_consume_attempt(self):
        job = self.submit()
        run_once(self.db, partial(simulate, outcome="temporary"), clock=self.clock, limits=ONE)
        self.now += 30
        self.assertIsNone(run_once(self.db, clock=self.clock, limits=ONE))
        row = notification_status(self.api, job)
        self.assertEqual((row["status"], row["attempts"]), ("retry", 1))
        self.now += 30
        self.assertEqual(run_once(self.db, clock=self.clock, limits=ONE)["status"], "sent")

    def test_rolling_window_releases_only_oldest_slot(self):
        limits = {**ONE, "sms": 2}
        for offset in (0, 20):
            self.now += offset
            self.submit()
            run_once(self.db, clock=self.clock, limits=limits)
        self.submit()
        self.submit()
        self.now += 40
        self.assertIsNotNone(run_once(self.db, clock=self.clock, limits=limits))
        self.assertIsNone(run_once(self.db, clock=self.clock, limits=limits))
        self.now += 20
        self.assertIsNotNone(run_once(self.db, clock=self.clock, limits=limits))

    def test_failed_reservation_rolls_back_claim_and_audit(self):
        job = self.submit()
        self.db.execute("""CREATE TEMP TRIGGER simulate_failure BEFORE INSERT ON delivery_claims
                           BEGIN SELECT RAISE(ABORT, 'storage failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            claim(self.db, clock=self.clock)
        self.assertEqual(notification_status(self.api, job)["attempts"], 0)
        self.assertEqual(len(history(self.api, job)), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_claims").fetchone()[0], 0)

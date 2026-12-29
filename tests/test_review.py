"""Failure review using the same storage, API and simulated worker as the demo."""
from datetime import datetime, timedelta
from functools import partial
import os
import secrets
from unittest.mock import patch
from uuid import uuid4

import httpx

from dispatch.api import create_app
from dispatch.db import connect, enqueue, notification_status
from dispatch.providers import simulate
from dispatch.worker import claim, run_once
from tests.test_api import ApiCase

DEAD = "/v1/dead-letters"
JOBS = "/v1/notifications"


class ReviewTests(ApiCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.template = await self.publish_example()
        self.db = self.enterContext(connect(self.path, "worker:review-test"))
        self.now = 2200000000

    async def submit(self):
        result = await self.client.post(JOBS, headers=self.auth, json={
            "template_id": self.template["id"], "channel": "email",
            "recipient": "private@example.invalid", "variables": {"order_id": "SECRET-42"}})
        self.assertEqual(result.status_code, 202)
        return result.json()["job_id"]

    def process(self, outcome):
        return run_once(self.db, partial(simulate, outcome=outcome), clock=lambda: self.now)

    async def review(self, path=DEAD, **params):
        response = await self.client.get(path, headers=self.auth, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        for private in ("private@example.invalid", "SECRET-42", "recipient", "variables"):
            self.assertNotIn(private, response.text)
        return response.json()

    async def test_permanent_failure_is_terminal(self):
        job = await self.submit()
        self.assertEqual(self.process("rejected")["status"], "dead_letter")
        self.now += 9999
        self.assertIsNone(self.process("accepted"))
        page = await self.review(channel="email", error_code="PROVIDER_REJECTED", reason="permanent")
        self.assertEqual(page["total"], 1)
        item = page["items"][0]
        self.assertEqual((item["job_id"], item["attempts"], item["status"]), (job, 1, "dead_letter"))
        self.assertIsNone(item["available_at"])
        self.assertEqual((await self.review(channel="sms"))["total"], 0)
        self.assertEqual((await self.review(reason="exhausted"))["total"], 0)

    async def test_exhaustion_and_complete_history(self):
        job = await self.submit()
        for delay in [30, 60, 120, 240]:
            self.assertEqual(self.process("timeout")["status"], "retry")
            self.assertEqual((await self.review())["total"], 0)
            self.now += delay
        self.assertEqual(self.process("temporary")["status"], "dead_letter")
        self.now += 1000
        self.assertIsNone(self.process("accepted"))
        failure = (await self.review(reason="exhausted"))["items"][0]
        self.assertEqual((failure["job_id"], failure["attempts"]), (job, 5))
        path = f"{JOBS}/{job}/history"
        events = (await self.review(path))["items"]
        expected = ["queued"] + ["processing", "retry"] * 4 + ["processing", "dead_letter"]
        self.assertEqual([e["current"]["status"] for e in events], expected)
        self.assertEqual(events[0]["actor"], "client:store")
        self.assertIsNone(events[0]["previous"])
        for event in events:
            self.assertEqual(datetime.fromisoformat(event["time"]).utcoffset(), timedelta(0))
        for old, new in zip(events, events[1:]):
            self.assertEqual(new["actor"], "worker:review-test")
            self.assertLess(old["sequence"], new["sequence"])
            self.assertEqual(old["current"], new["previous"])
        self.assertEqual(failure["failed_at"], events[-1]["time"])
        self.assertEqual(failure["final_sequence"], events[-1]["sequence"])
        self.assertEqual(failure["error_code"], "PROVIDER_TEMPORARY")

    async def test_lease_exhaustion(self):
        job = enqueue(self.db, self.template["id"], "email", "private@example.invalid",
                      {"order_id": "SECRET-42"}, max_attempts=1)
        claim(self.db, lease_seconds=2, clock=lambda: self.now)
        self.now += 2
        self.assertIsNone(self.process("accepted"))
        result = await self.review(reason="exhausted", error_code="LEASE_EXPIRED")
        self.assertEqual(result["items"][0]["job_id"], job)

    async def test_rejection_on_final_attempt_is_still_permanent(self):
        enqueue(self.db, self.template["id"], "email", "private@example.invalid",
                {"order_id": "SECRET-42"}, max_attempts=1)
        self.process("rejected")
        self.assertEqual((await self.review())["items"][0]["reason"], "permanent")

    async def test_retry_filter_clears_after_success(self):
        job = await self.submit()
        self.process("temporary")
        params = {"channel": "email", "error_code": "PROVIDER_TEMPORARY", "status": "retry"}
        response = await self.client.get(JOBS, headers=self.auth, params=params)
        self.assertEqual(response.json()["items"][0]["job_id"], job)
        self.now += 30
        self.process("accepted")
        response = await self.client.get(JOBS, headers=self.auth,
                                         params={"error_code": "PROVIDER_TEMPORARY"})
        self.assertEqual(response.json()["total"], 0)
        self.assertEqual((await self.review())["items"], [])
        events = (await self.review(f"{JOBS}/{job}/history"))["items"]
        self.assertEqual(events[2]["current"]["error_code"], "PROVIDER_TEMPORARY")
        self.assertIsNone(events[-1]["current"]["error_code"])

    async def test_pagination_is_ordered_without_side_effects(self):
        jobs = []
        for _ in range(3):
            jobs.append(await self.submit())
            self.process("rejected")
        await self.submit()
        page = await self.review(page_size=2)
        self.assertEqual([item["job_id"] for item in page["items"]], jobs[::-1][:2])
        self.assertTrue(page["has_next"])
        second = await self.review(page=2, page_size=2)
        self.assertEqual(second["items"][0]["job_id"], jobs[0])
        self.assertFalse(second["has_next"])
        self.assertEqual(second["total"], 3)
        path = f"{JOBS}/{jobs[0]}/history"
        part = await self.review(path, page=2, page_size=2)
        self.assertEqual(part["items"][0]["current"]["status"], "dead_letter")
        self.assertEqual(part["total"], 3)
        self.assertEqual((await self.review(path, page=4, page_size=1))["items"], [])
        self.assertEqual(notification_status(self.db, jobs[0])["attempts"], 1)

    async def test_review_auth_missing_and_invalid(self):
        for path in (DEAD, f"{JOBS}/{uuid4()}/history"):
            for headers in ({}, {"Authorization": "Bearer invalid"}):
                result = await self.client.get(path, headers=headers)
                self.error(result, 401, "unauthorized")
                self.assertEqual(result.headers["www-authenticate"], "Bearer")

    async def test_separate_reviewer_can_read_but_cannot_enqueue(self):
        job = await self.submit()
        key = secrets.token_hex(32)
        review = {"Authorization": "Bearer " + key}
        with patch.dict(os.environ, DISPATCH_REVIEW_TOKEN=key):
            app = create_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://review") as client:
            for path in (DEAD, f"{JOBS}/{job}/history"):
                self.error(await client.get(path, headers=self.auth), 403, "forbidden")
                self.assertEqual((await client.get(path, headers=review)).status_code, 200)
            self.error(await client.post(JOBS, headers=review, json={}), 401, "unauthorized")
            self.assertNotIn(key, str(app.openapi()))

    async def test_review_token_must_be_distinct_when_configured(self):
        for key in ("", "too-short", self.token):
            with patch.dict(os.environ, DISPATCH_REVIEW_TOKEN=key), self.assertRaises(RuntimeError):
                create_app()

    async def test_unknown_job_and_invalid_filters(self):
        result = await self.client.get(f"{JOBS}/{uuid4()}/history", headers=self.auth)
        self.error(result, 404, "not_found")
        for path in (f"{JOBS}/bad/history", f"{JOBS}/{uuid4()}/history?page=0",
                     DEAD + "?reason=retry", DEAD + "?page_size=101",
                     DEAD + "?channel=push", DEAD + "?error_code=bad", JOBS + "?error_code=*"):
            self.error(await self.client.get(path, headers=self.auth), 422, "validation_error")

    async def test_contract_documents_review_access(self):
        schema = self.app.openapi()
        for path in (DEAD, JOBS + "/{job_id}/history"):
            op = schema["paths"][path]["get"]
            self.assertEqual(op["security"], [{"ReviewToken": []}])
            self.assertTrue({"200", "401", "403", "422"}.issubset(op["responses"]))

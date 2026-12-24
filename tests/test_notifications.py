"""Submission, persistence, audit and polling against a temporary SQLite store."""
import json
from unittest.mock import patch
from uuid import UUID, uuid4

from dispatch.db import connect, history
from tests.test_api import ApiCase

URL = "/v1/notifications"
SAMPLE = {
    "template_id": 1, "channel": "email", "recipient": "demo+store@example.invalid",
    "variables": {"order_id": "ORDER-PRIVATE"},
}


class NotificationTests(ApiCase):
    async def submit(self, **changes):
        return await self.client.post(URL, headers=self.auth, json={**SAMPLE, **changes})

    def assert_empty_queue(self):
        with connect(self.path, "reviewer") as db:
            for table in ("notifications", "notification_events"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    async def test_submit_poll_and_audit_all_channels(self):
        for channel, recipient in (("email", SAMPLE["recipient"]), ("sms", "+12025550123"),
                                   ("whatsapp", "+12025550124")):
            template = await self.publish_example(channel=channel)
            accepted = await self.submit(channel=channel, recipient=recipient,
                                         template_id=template["id"])
            self.assertEqual(accepted.status_code, 202, accepted.text)
            job = accepted.json()
            key = job["job_id"]
            self.assertEqual(UUID(key).version, 4)
            self.assertEqual(accepted.headers["location"], f"{URL}/{key}/status")
            self.assertEqual((job["status"], job["attempts"]), ("queued", 0))
            self.assertEqual(job["channel"], channel)
            self.assertEqual(job["template_id"], template["id"])
            poll = await self.client.get(accepted.headers["location"], headers=self.auth)
            self.assertEqual(poll.status_code, 200)
            self.assertEqual(poll.json(), job)
            self.assertEqual(poll.headers["cache-control"], "no-store")
            with connect(self.path, "reviewer") as db:
                row = db.execute("SELECT * FROM notifications WHERE id=?", (key,)).fetchone()
                self.assertEqual(row["recipient"], recipient)
                self.assertEqual(json.loads(row["variables"]), SAMPLE["variables"])
                events = history(db, key)
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["actor"], "client:store")
                self.assertIsNone(events[0]["previous"])
                self.assertEqual(events[0]["current"]["status"], "queued")
                self.assertTrue(events[0]["time"])
            for content in (accepted.text, poll.text, str(events)):
                self.assertNotIn(recipient, content)
                self.assertNotIn("ORDER-PRIVATE", content)

    async def test_routes_require_authentication(self):
        await self.publish_example()
        for result in (await self.client.post(URL, json=SAMPLE),
                       await self.client.get(URL),
                       await self.client.get(f"{URL}/{uuid4()}/status")):
            self.error(result, 401, "unauthorized")
        self.assert_empty_queue()

    async def test_bad_recipients_are_rejected(self):
        for channel, values in (
            ("email", ["", "missing-at", "demo@example", "a..b@example.org", "a@-bad.org",
                       "demo@example.org\n", "a@b@c.org", "+12025550123"]),
            ("sms", ["+01234567890", "12025550123", "+12", "+1234567890123456"]),
            ("whatsapp", ["abc@example.org", "+1 2025550124", "++12025550124"]),
        ):
            template = await self.publish_example(channel=channel)
            for recipient in values:
                with self.subTest(channel=channel, recipient=recipient):
                    result = await self.submit(channel=channel, recipient=recipient,
                                               template_id=template["id"])
                    self.error(result, 422, "validation_error")
                    self.assertEqual(result.json()["error"]["issues"][0]["field"], "body.recipient")
        self.assert_empty_queue()

    async def test_wrong_channel_or_unknown_template(self):
        await self.publish_example()
        wrong = await self.submit(channel="sms", recipient="+12025550123")
        self.error(wrong, 422, "validation_error")
        self.assertEqual(wrong.json()["error"]["issues"][0]["field"], "body.channel")
        self.error(await self.submit(template_id=999), 404, "not_found")
        self.assert_empty_queue()

    async def test_reject_invalid_variables_or_client_controlled_state(self):
        await self.publish_example()
        for changes in ({"variables": {}}, {"variables": {"order_id": "42", "extra": "x"}},
                        {"template_id": True}, {"actor": "other"}, {"status": "sent"},
                        {"attempts": 4}, {"max_attempts": 100}):
            self.error(await self.submit(**changes), 422, "validation_error")
        self.assert_empty_queue()

    async def test_unknown_job_and_malformed_id(self):
        self.error(await self.client.get(f"{URL}/{uuid4()}/status", headers=self.auth),
                   404, "not_found")
        self.error(await self.client.get(f"{URL}/bad/status", headers=self.auth),
                   422, "validation_error")

    async def test_rollback_includes_initial_event(self):
        await self.publish_example()
        with patch("dispatch.api.notification_status", side_effect=RuntimeError("failed read")):
            self.error(await self.submit(), 500, "internal_error")
        self.assert_empty_queue()

    async def test_status_reflects_changes_and_pinned_template(self):
        await self.publish_example()
        job = (await self.submit()).json()
        await self.publish_example(version=2)
        with connect(self.path, "worker:test") as db:
            db.execute("""UPDATE notifications SET status='processing', attempts=1,
                       available_at=NULL, lease_until=unixepoch()+30 WHERE id=?""", (job["job_id"],))
        result = await self.client.get(f"{URL}/{job['job_id']}/status", headers=self.auth)
        state = result.json()
        self.assertEqual((state["status"], state["attempts"], state["template_id"]),
                         ("processing", 1, 1))
        for status, count in (("processing", 1), ("queued", 0)):
            page = await self.client.get(URL, headers=self.auth, params={"status": status})
            self.assertEqual(page.json()["total"], count)

    async def test_paginated_filtered_listing(self):
        await self.publish_example()
        sms = await self.publish_example(channel="sms")
        ids = {(await self.submit()).json()["job_id"] for _ in range(3)}
        self.assertEqual(len(ids), 3)
        await self.submit(template_id=sms["id"], channel="sms", recipient="+12025550123")
        seen = []
        for page, size, more in ((1, 2, True), (2, 1, False), (3, 0, False)):
            result = await self.client.get(URL, headers=self.auth, params={
                "page": page, "page_size": 2, "channel": "email", "status": "queued"})
            data = result.json()
            self.assertEqual((data["page"], data["page_size"], data["total"]), (page, 2, 3))
            self.assertEqual(len(data["items"]), size)
            self.assertEqual(data["has_next"], more)
            self.assertNotIn(SAMPLE["recipient"], result.text)
            self.assertNotIn("ORDER-PRIVATE", result.text)
            seen.extend(data["items"])
        self.assertEqual({job["job_id"] for job in seen}, ids)
        self.assertEqual(seen, sorted(seen, key=lambda job: (-job["created_at"], job["job_id"])))
        self.assertEqual((await self.client.get(URL, headers=self.auth)).json()["total"], 4)

    async def test_invalid_filters_and_page_bounds(self):
        for query in ("page=0", "page_size=101", "status=unknown", "channel=push"):
            self.error(await self.client.get(f"{URL}?{query}", headers=self.auth),
                       422, "validation_error")

    async def test_notification_contract(self):
        paths = self.app.openapi()["paths"]
        for path, method in ((URL, "post"), (URL, "get"), (URL + "/{job_id}/status", "get")):
            self.assertEqual(paths[path][method]["security"], [{"DispatchToken": []}])
        self.assertIn("Location", paths[URL]["post"]["responses"]["202"]["headers"])

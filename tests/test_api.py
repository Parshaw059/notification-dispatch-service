import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from dispatch.api import create_app
from dispatch.db import connect, migrate

TEMPLATE = {"name": "order_confirmed", "version": 1, "channel": "email",
            "body": "Order {order_id} confirmed."}


class ApiCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "app.sqlite3"
        self.token = secrets.token_hex(32)
        self.auth = {"Authorization": f"Bearer {self.token}"}
        self.enterContext(patch.dict(os.environ, DISPATCH_TOKEN=self.token,
                                     DISPATCH_ACTOR="client:store", DISPATCH_DB=str(self.path)))
        os.environ.pop("DISPATCH_REVIEW_TOKEN", None)
        with connect(self.path, "migrator") as db:
            migrate(db)
        self.app = create_app()
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
            base_url="http://test"
        ))

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        detail = response.json()["error"]
        self.assertEqual(detail["code"], code)
        self.assertTrue(detail["message"])
        self.assertIsInstance(detail["issues"], list)
        self.assertNotIn(self.token, response.text)

    async def publish_example(self, **changes):
        result = await self.client.post("/v1/templates", json={**TEMPLATE, **changes},
                                        headers=self.auth)
        self.assertEqual(result.status_code, 201, result.text)
        return result.json()


class ApiTests(ApiCase):
    async def test_health_and_docs(self):
        self.assertEqual((await self.client.get("/health")).json(), {"status": "ok"})
        self.assertEqual((await self.client.get("/docs")).status_code, 200)
        schema = (await self.client.get("/openapi.json")).json()
        self.assertEqual(schema, json.loads(
            (Path(__file__).parents[1] / "docs/openapi.json").read_text()))
        self.assertNotIn(self.token, json.dumps(schema))
        self.assertNotIn("security", schema["paths"]["/health"]["get"])
        for path, method in [("/v1/templates", "post"), ("/v1/templates/{template_id}", "get")]:
            operation = schema["paths"][path][method]
            self.assertEqual(operation["security"], [{"DispatchToken": []}])
            self.assertIn("401", operation["responses"])

    async def test_startup_requires_configuration(self):
        for field in ("DISPATCH_ACTOR", "DISPATCH_TOKEN"):
            with patch.dict(os.environ, {field: ""}), self.assertRaises(RuntimeError):
                create_app()

    async def test_authentication_required_for_reads_and_writes(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic bad"}):
            for result in (await self.client.get("/v1/templates/1", headers=headers),
                           await self.client.post("/v1/templates", headers=headers, json=TEMPLATE)):
                self.error(result, 401, "unauthorized")
                self.assertEqual(result.headers["www-authenticate"], "Bearer")
        with connect(self.path, "reviewer") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM templates").fetchone()[0], 0)

    async def test_create_and_read_preserve_authenticated_actor(self):
        for channel in ("email", "whatsapp", "sms"):
            result = await self.client.post("/v1/templates", json={**TEMPLATE, "channel": channel},
                                            headers={**self.auth, "X-Actor": "impostor"})
            self.assertEqual(result.status_code, 201, result.text)
            data = result.json()
            self.assertEqual(data["channel"], channel)
            self.assertEqual(data["created_by"], "client:store")
            fetched = await self.client.get(result.headers["location"], headers=self.auth)
            self.assertEqual(fetched.json(), data)
        with connect(self.path, "reviewer") as db:
            actors = db.execute("SELECT created_by FROM templates").fetchall()
            self.assertEqual([row[0] for row in actors], ["client:store"] * 3)

    async def test_reject_invalid_fields_and_spoofed_author(self):
        for change in ({"created_by": "fake"}, {"channel": "push"}, {"body": "  "},
                       {"version": 0}, {"version": True}, {"name": "Bad name"}):
            result = await self.client.post("/v1/templates", json={**TEMPLATE, **change},
                                            headers=self.auth)
            self.error(result, 422, "validation_error")
            self.assertEqual(result.json()["error"]["issues"][0]["field"], "body." + next(iter(change)))

    async def test_malformed_json_and_id(self):
        result = await self.client.post("/v1/templates", content='{"body":"private sample"',
                                        headers={**self.auth, "Content-Type": "application/json"})
        self.error(result, 422, "validation_error")
        self.assertNotIn("private sample", result.text)
        self.error(await self.client.get("/v1/templates/0", headers=self.auth), 422,
                   "validation_error")

    async def test_duplicate_version(self):
        first = await self.client.post("/v1/templates", json=TEMPLATE, headers=self.auth)
        duplicate = await self.client.post("/v1/templates", json={**TEMPLATE, "body": "other"},
                                           headers=self.auth)
        self.error(duplicate, 409, "template_exists")
        unchanged = await self.client.get(first.headers["location"], headers=self.auth)
        self.assertEqual(unchanged.json(), first.json())

    async def test_unknown_template_and_route(self):
        self.error(await self.client.get("/v1/templates/1", headers=self.auth), 404, "not_found")
        self.error(await self.client.get("/unknown"), 404, "not_found")
        result = await self.client.delete("/v1/templates/1", headers=self.auth)
        self.error(result, 405, "method_not_allowed")
        self.assertIn("GET", result.headers["allow"])

    async def test_storage_errors_are_sanitized(self):
        for problem, status, code in [(sqlite3.OperationalError, 503, "storage_unavailable"),
                                      (RuntimeError, 500, "internal_error")]:
            with patch("dispatch.api.publish", side_effect=problem("private detail")):
                result = await self.client.post("/v1/templates", json=TEMPLATE, headers=self.auth)
                self.error(result, status, code)
                self.assertNotIn("private detail", result.text)

    async def test_template_routes_require_authentication(self):
        lookup = "/v1/templates/lookup?name=order_confirmed&channel=email&version=1"
        for result in (await self.client.get("/v1/templates"),
                       await self.client.get(lookup),
                       await self.client.post("/v1/templates/1/render", json={"variables": {}})):
            self.error(result, 401, "unauthorized")

    async def test_lookup_distinguishes_name_channel_and_version(self):
        records = [await self.publish_example(),
                   await self.publish_example(version=2, body="Updated {order_id}"),
                   await self.publish_example(channel="sms"),
                   await self.publish_example(name="order_shipped")]
        for record in records:
            params = {key: record[key] for key in ("name", "channel", "version")}
            result = await self.client.get("/v1/templates/lookup", params=params, headers=self.auth)
            self.assertEqual(result.json(), record)
        missing = await self.client.get("/v1/templates/lookup", headers=self.auth,
                                        params={**params, "version": 2})
        self.error(missing, 404, "not_found")

    async def test_render_multichannel_without_queueing_or_editing(self):
        for channel in ("email", "sms", "whatsapp"):
            record = await self.publish_example(channel=channel,
                                                body="Hi {name}, order {order_id} confirmed.")
            path = "/v1/templates/" + str(record["id"])
            data = {"variables": {"name": "મીરા", "order_id": "ORD-12"}}
            result = await self.client.post(path + "/render", headers=self.auth, json=data)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json(), {"template_id": record["id"], "channel": channel,
                                             "version": 1, "text": "Hi મીરા, order ORD-12 confirmed."})
            self.assertEqual((await self.client.get(path, headers=self.auth)).json(), record)
        with connect(self.path, "reviewer") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM notifications").fetchone()[0], 0)

    async def test_literal_braces_repeated_fields_and_single_pass(self):
        await self.publish_example(body="{{store}} {id} {id} {item}")
        result = await self.client.post("/v1/templates/1/render", headers=self.auth,
                                        json={"variables": {"id": "{item}", "item": "kurta"}})
        self.assertEqual(result.json()["text"], "{store} {item} {item} kurta")

    async def test_static_template_and_unknown_id(self):
        await self.publish_example(body="Sale ends today!")
        for key in (1, 2):
            result = await self.client.post(f"/v1/templates/{key}/render", headers=self.auth,
                                            json={"variables": {}})
            if key == 1:
                self.assertEqual(result.json()["text"], "Sale ends today!")
            else:
                self.error(result, 404, "not_found")

    async def test_invalid_placeholders_are_rejected_before_storage(self):
        for body in ("Bad {", "order}", "{}", "{a.b}", "{a[0]}", "{price:02}", "{name!r}",
                     "{0}", "{bad name}", "".join("{a%d}" % x for x in range(65))):
            with self.subTest(body=body):
                result = await self.client.post("/v1/templates", headers=self.auth,
                                                json={**TEMPLATE, "body": body})
                self.error(result, 422, "validation_error")
                self.assertEqual(result.json()["error"]["issues"][0]["field"], "body.body")
        self.assertEqual((await self.publish_example())["id"], 1)

    async def test_render_rejects_missing_extra_and_invalid_values(self):
        await self.publish_example()
        for variables in ({}, {"order_id": "private", "extra": "private"},
                          {"order_id": 1}, {"order_id": ""}, {"order_id": "x" * 1025}):
            result = await self.client.post("/v1/templates/1/render", headers=self.auth,
                                            json={"variables": variables})
            self.error(result, 422, "validation_error")
            self.assertNotIn("private", result.text)

    async def test_expanded_output_limit(self):
        await self.publish_example(body="{item}" * 17)
        result = await self.client.post("/v1/templates/1/render", headers=self.auth,
                                        json={"variables": {"item": "x" * 1024}})
        self.error(result, 422, "validation_error")

    async def test_template_pages_are_stable_and_filtered(self):
        one = await self.publish_example()
        await self.publish_example(channel="sms")
        two = await self.publish_example(version=2)
        await self.publish_example(name="order_shipped")
        params = {"channel": "email", "name": "order_confirmed", "page_size": 1}
        for page, expected in [(1, [one]), (2, [two]), (3, [])]:
            result = await self.client.get("/v1/templates", params={**params, "page": page},
                                           headers=self.auth)
            self.assertEqual(result.json(), {"items": expected, "page": page, "page_size": 1,
                                             "total": 2, "has_next": page == 1})
            if page == 1:
                await self.publish_example(channel="whatsapp")
        listing = (await self.client.get("/v1/templates", headers=self.auth)).json()
        self.assertEqual([item["id"] for item in listing["items"]], [1, 2, 3, 4, 5])
        self.assertEqual(listing["page_size"], 20)

    async def test_invalid_pagination_and_lookup(self):
        for query in ("?page=0", "?page_size=101", "?page_size=0", "?channel=push",
                      "?name=Bad", "/lookup?name=foo&channel=sms",
                      "/lookup?name=foo&channel=sms&version=0"):
            result = await self.client.get("/v1/templates" + query, headers=self.auth)
            self.error(result, 422, "validation_error")

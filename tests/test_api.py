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


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "app.sqlite3"
        self.token = secrets.token_hex(32)
        self.auth = {"Authorization": f"Bearer {self.token}"}
        self.enterContext(patch.dict(os.environ, DISPATCH_TOKEN=self.token,
                                     DISPATCH_ACTOR="client:store", DISPATCH_DB=str(self.path)))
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

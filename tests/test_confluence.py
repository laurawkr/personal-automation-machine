"""Confluence transport tests. No remote access, real pages or credentials."""

import json
import unittest
from dataclasses import replace

import httpx

from pam_agent.confluence import MAX_STORAGE_BYTES, Confluence, ConfluenceError, Page

CLOUD = "11111111-2222-3333-4444-555555555555"
ROOT = f"https://api.atlassian.com/ex/confluence/{CLOUD}/wiki/"
TOKEN = "confluence-fixture-secret"
BODY = "<p>Private details</p>"
ORIGINAL = Page("23", "44", "Site notes", 7, BODY)
UPDATED = BODY + "<p>New item</p>"


class ConfluenceTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(
            httpx.Client(
                transport=httpx.MockTransport(self.handle),
                auth=("other", "other"),
                follow_redirects=True,
                cookies={"unrelated": "cookie"},
                trust_env=False,
            )
        )
        self.client = Confluence(self.http, CLOUD, TOKEN, "svc:agent")
        self.user = {"accountId": "svc:agent"}
        self.page = {
            "id": "23",
            "spaceId": "44",
            "parentId": "36",
            "title": "Site notes",
            "status": "current",
            "version": {"number": 7},
            "body": {"storage": {"representation": "storage", "value": BODY}},
        }
        self.result = {**self.page, "version": {"number": 8}}
        self.events = []
        self.failure = None

    def handle(self, req):
        self.assertEqual(req.headers["Authorization"], "Bearer " + TOKEN)
        self.assertNotIn("Cookie", req.headers)
        if str(req.url) == ROOT + "rest/api/user/current":
            self.assertEqual(req.method, "GET")
            self.events.append("identity")
            return httpx.Response(200, json=self.user)
        if req.method == "GET":
            self.assertEqual(str(req.url), ROOT + "api/v2/pages/23?body-format=storage")
            self.events.append("page")
            return httpx.Response(200, json=self.page)
        self.assertEqual((str(req.url), req.method), (ROOT + "api/v2/pages/23", "PUT"))
        self.events.append("write")
        self.assertEqual(
            json.loads(req.content),
            {
                "id": "23",
                "status": "current",
                "title": "Site notes",
                "version": {"number": 8},
                "body": {"representation": "storage", "value": UPDATED},
            },
        )
        if isinstance(self.failure, Exception):
            raise self.failure
        return self.failure or httpx.Response(200, json=self.result)

    def test_versioned_update_only_after_rechecking_identity_and_body(self):
        self.assertEqual(self.client.page("23"), ORIGINAL)
        self.assertNotIn(BODY, repr(ORIGINAL))
        rev = self.client.update(
            ORIGINAL, UPDATED, before_write=lambda: self.events.append("check")
        )
        self.assertEqual(rev, 8)
        self.assertEqual(self.events, ["page", "identity", "page", "check", "write"])

    def test_no_untrusted_paths(self):
        for value in ["../url", "0", "/123", "01", "2?test", 1, True]:
            with self.assertRaises(ConfluenceError):
                self.client.page(value)
            with self.assertRaises(ConfluenceError):
                self.client.page("23", value)
        with self.assertRaises(ConfluenceError):
            Confluence(self.http, CLOUD + "/../../", TOKEN, "svc")
        self.assertEqual(self.events, [])

    def test_refuse_invalid_page_types_and_payloads(self):
        original = self.page
        for changes in [
            {"id": "98"},
            {"spaceId": "79"},
            {"status": "draft"},
            {"status": "archived"},
            {"subtype": "live"},
            {"subType": "live"},
            {"hasDraft": True},
            {"body": None},
            {"version": {"number": True}},
            {"version": {"number": 0}},
            {"body": {"storage": {"value": "x" * (MAX_STORAGE_BYTES + 1)}}},
        ]:
            self.page = {**original, **changes}
            with self.assertRaises(ConfluenceError):
                self.client.page("23", "44")
        self.assertNotIn("write", self.events)

    def test_refuse_identity_change_or_stale_page_or_withdrawn_approval(self):
        for changes in [
            {"version": 6},
            {"space_id": "95"},
            {"title": "Prior"},
            {"storage": "<p>Old</p>"},
        ]:
            with self.assertRaises(ConfluenceError):
                self.client.update(replace(ORIGINAL, **changes), UPDATED)

        def stop():
            raise RuntimeError("withdrawn")

        with self.assertRaisesRegex(RuntimeError, "withdrawn"):
            self.client.update(ORIGINAL, UPDATED, before_write=stop)
        self.user["accountId"] = "svc:other"
        with self.assertRaises(ConfluenceError):
            self.client.update(ORIGINAL, UPDATED)
        self.assertNotIn("write", self.events)

    def test_refuse_empty_unchanged_or_oversized_body(self):
        for body in [" ", BODY, "a\0", "x" * (MAX_STORAGE_BYTES + 1)]:
            with self.assertRaises(ConfluenceError):
                self.client.update(ORIGINAL, body)
        self.assertEqual(self.events, [])

    def test_no_retry_redirect_or_private_error_details(self):
        for failure in [
            httpx.Response(409, text=TOKEN),
            httpx.Response(200, text=BODY),
            httpx.Response(307, headers={"Location": "https://example.org/"}),
            httpx.ReadTimeout(TOKEN),
            httpx.Response(200, json=self.page),
        ]:
            self.failure = failure
            self.events.clear()
            with self.assertRaises(ConfluenceError) as caught:
                self.client.update(ORIGINAL, UPDATED)
            self.assertEqual(self.events, ["identity", "page", "write"])
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertNotIn(BODY, str(caught.exception))

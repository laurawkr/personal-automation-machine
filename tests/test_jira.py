import json
import unittest

import httpx

from pam_agent.jira import JiraClient, JiraError

_CLOUD = "00000000-0000-4000-8000-000000000001"
_USER = {"accountId": "test:writer", "active": True}


def _issue(key="DEMO-1", user=_USER):
    return {
        "key": key,
        "fields": {
            "summary": "Draft an article",
            "description": None,
            "assignee": user,
            "status": {"name": "To Do"},
            "issuetype": {"name": "Task"},
            "labels": ["draft"],
        },
    }


def _page(start, total, *ids):
    comments = [
        {
            "id": str(i),
            "created": "2026-01-01T10:00:00.000+0000",
            "author": _USER,
            "updateAuthor": {"accountId": "other"},
            "body": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": "APPROVE"}],
                    }
                ],
            },
        }
        for i in ids
    ]
    return {"startAt": start, "total": total, "comments": comments}


class JiraTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.responses = []

        def send(request):
            self.requests.append(request)
            self.assertEqual(request.url.host, "api.atlassian.com")
            self.assertTrue(
                any(
                    request.url.path.startswith(f"/ex/jira/{_CLOUD}/rest/{api}/")
                    for api in ("api/3", "agile/1.0")
                )
            )
            self.assertEqual(request.headers["Authorization"], "Bearer synthetic-token")
            self.assertNotIn("X-Api-Key", request.headers)
            self.assertNotIn("private", request.url.params)
            reply = self.responses.pop(0)
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, httpx.Response):
                return reply
            return httpx.Response(200, json=reply)

        self.http = httpx.Client(
            transport=httpx.MockTransport(send),
            follow_redirects=True,
            headers={"X-Api-Key": "unrelated"},
            params={"private": "unrelated"},
        )
        self.addCleanup(self.http.close)
        self.jira = JiraClient(self.http, _CLOUD, "synthetic-token", "test:writer")

    def test_verify_exact_active_identity_and_project(self):
        self.responses.extend([_USER, [_USER], {"accountId": "other", "active": True}, []])
        self.jira.verify_identity()
        self.jira.verify_assignable("DEMO")
        self.assertEqual(self.requests[1].url.params["project"], "DEMO")
        with self.assertRaises(JiraError):
            self.jira.verify_identity()
        with self.assertRaises(JiraError):
            self.jira.verify_assignable("DEMO")

    def test_enhanced_search_paginates_and_rechecks_assignments(self):
        self.responses.extend(
            [
                {"issues": [_issue(), _issue("DEMO-2", None)], "nextPageToken": "cursor"},
                {"issues": [_issue(), _issue("DEMO-3")]},
                _issue("OTHER-1"),
            ]
        )
        items = self.jira.assigned("DEMO", "To Do")
        self.assertEqual([i.key for i in items], ["DEMO-1", "DEMO-3"])
        self.assertEqual(items[0].labels, ("draft",))
        self.assertTrue(self.requests[0].url.path.endswith("/search/jql"))
        self.assertEqual(json.loads(self.requests[1].content)["nextPageToken"], "cursor")
        with self.assertRaises(JiraError):
            self.jira.issue("DEMO-1")

    def test_approval_history_preserves_editor_and_marks_quotes(self):
        second = _page(1, 2, 2)
        second["comments"][0]["body"]["content"][0]["type"] = "blockquote"
        self.responses.extend([_page(0, 2, 1), second])
        first, quoted = self.jira.comments("DEMO-1")
        self.assertEqual((first.text, first.editor), ("APPROVE", "other"))
        self.assertNotEqual(quoted.text, "APPROVE")
        self.assertEqual(self.requests[1].url.params["startAt"], "1")

    def test_formatting_and_whitespace_only_normalize_standalone_stops(self):
        page = _page(0, 5, 1, 2, 3, 4, 5)
        plain, bold, code, approve, prose = page["comments"]
        plain["body"] = "  PAM STOP \n"
        for row, mark, message in [
            (bold, "strong", "PAM STOP"),
            (code, "code", " PAM STOP  "),
            (approve, "strong", "PAM RUN example"),
        ]:
            paragraph = row["body"]["content"][0]
            paragraph["content"][0].update(text=message, marks=[{"type": mark}])
        code["body"]["content"].append({"type": "paragraph"})
        prose["body"] = "Type PAM STOP to withdraw approval."
        self.responses.append(page)
        comments = self.jira.comments("DEMO-1")
        self.assertEqual([c.text for c in comments[:3]], ["PAM STOP"] * 3)
        self.assertEqual(comments[1].editor, "other")
        self.assertNotEqual(comments[3].text, "PAM RUN example")
        self.assertNotEqual(comments[4].text, "PAM STOP")

    def test_incomplete_or_shifting_comment_history_is_rejected(self):
        edited = _page(1, 2, 2)
        edited["comments"][0]["updated"] = "2026-01-01T11:00:00.000+0000"
        del edited["comments"][0]["updateAuthor"]
        for last in [_page(1, 2), _page(1, 2, 1), _page(1, 3, 2), _page(0, 2, 2), edited]:
            self.responses.extend([_page(0, 2, 1), last])
            with self.subTest(page=last), self.assertRaises(JiraError):
                self.jira.comments("DEMO-1")

    def test_task_and_comment_use_adf_and_account_ids(self):
        self.responses.extend(
            [
                httpx.Response(201, json={"key": "DEMO-2"}),
                httpx.Response(204),
                httpx.Response(201, json={"id": "53", "author": _USER}),
                httpx.Response(201, json={"id": "54", "author": {"accountId": "other"}}),
            ]
        )
        key = self.jira.create_task("DEMO", "DEMO-1", "101", "Draft", "Outline", "test:writer")
        self.jira.assign(key, "reviewer")
        self.assertEqual(self.jira.comment(key, "Draft\nReady for review"), "53")
        fields = json.loads(self.requests[0].content)["fields"]
        self.assertEqual(fields["parent"], {"key": "DEMO-1"})
        self.assertEqual(fields["description"]["type"], "doc")
        self.assertEqual(json.loads(self.requests[1].content), {"accountId": "reviewer"})
        self.assertEqual(len(json.loads(self.requests[2].content)["body"]["content"]), 2)
        with self.assertRaises(JiraError):
            self.jira.comment(key, "Wrong identity")

    def test_comment_ids_must_be_verified_on_creation_and_readback(self):
        for fields in ({}, {"id": "invalid"}, {"id": 123}):
            page = _page(0, 1, 1)
            row = page["comments"][0]
            del row["id"]
            row.update(fields)
            self.responses.extend([httpx.Response(201, json=row), page])
            with self.subTest(fields=fields):
                with self.assertRaises(JiraError):
                    self.jira.comment("DEMO-1", "Review")
                with self.assertRaises(JiraError):
                    self.jira.comments("DEMO-1")

    def test_sprint_discovery_create_start_and_task_membership(self):
        self.responses.extend(
            [
                {"isLast": True, "values": [{"id": 5, "name": "Project", "type": "scrum"}]},
                {"isLast": True, "values": []},
                httpx.Response(201, json={"id": 7, "originBoardId": 5, "state": "future"}),
                {"id": 7, "state": "active"},
                httpx.Response(201, json={"key": "DEMO-2"}),
            ]
        )
        self.assertEqual(self.jira.scrum_boards("DEMO")[0]["id"], 5)
        self.assertEqual(self.jira.active_sprints(5), [])
        self.assertEqual(self.jira.create_sprint(5, "Project sprint")["id"], 7)
        self.assertEqual(self.jira.start_sprint(7, 14)["state"], "active")
        from datetime import datetime

        payload = json.loads(self.requests[3].content)
        self.assertEqual(
            (
                datetime.fromisoformat(payload["endDate"])
                - datetime.fromisoformat(payload["startDate"])
            ).days,
            14,
        )
        self.assertEqual(self.requests[3].method, "POST")
        self.jira.sprint_field = "customfield_10020"
        self.jira.create_task(
            "DEMO", "DEMO-1", "101", "Task", "Details", "test:writer", sprint_id=7
        )
        self.assertEqual(json.loads(self.requests[4].content)["fields"]["customfield_10020"], 7)
        self.assertFalse(any(r.method == "DELETE" for r in self.requests))

    def test_invalid_routing_never_reaches_the_transport(self):
        with self.assertRaises(ValueError):
            JiraClient(self.http, "../site", "synthetic-token", "test:writer")
        with self.assertRaises(ValueError):
            self.jira.issue("DEMO-1/../../myself")
        with self.assertRaises(ValueError):
            self.jira.assigned("DEMO", 'To Do" OR project = "OTHER')
        with self.assertRaises(ValueError):
            self.jira.create_task("DEMO", "OTHER-1", "101", "Draft", "Outline", "test:writer")
        self.assertFalse(self.requests)

    def test_write_failures_are_sanitized_and_never_retried_or_redirected(self):
        self.responses.extend(
            [
                httpx.Response(307, headers={"location": "https://example.invalid/"}),
                httpx.Response(429, text="synthetic-token"),
                httpx.ReadTimeout("synthetic-token"),
            ]
        )
        for n in range(3):
            with self.assertRaises(JiraError) as error:
                self.jira.comment("DEMO-1", "Draft")
            self.assertNotIn("synthetic-token", str(error.exception))
            self.assertEqual(len(self.requests), n + 1)

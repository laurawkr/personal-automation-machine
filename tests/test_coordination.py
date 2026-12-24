import datetime as dt
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
import yaml

from pam_agent import coordination
from pam_agent.config import Settings
from pam_agent.controller import Controller, journal
from pam_agent.jira import Comment, Issue, JiraClient


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "settings.yaml"
        self.data = {
            "version": 1,
            "runtime": {"state_dir": "state", "dispatch": True},
            "default_model": "discussion",
            "models": {
                "discussion": {
                    "provider": "openai",
                    "model": "fixture",
                    "token_env": "PAM_OPENAI_KEY",
                    "max_tokens": 256,
                }
            },
            "agents": {
                "coordinator": {
                    "name": "Morgan",
                    "account_id": "bot-id",
                    "token_env": "PAM_JIRA_COORDINATOR",
                    "instructions": "Help maintain the museum.",
                    "jobs": {
                        "conversation": {
                            "kind": "research",
                            "instructions": "Discuss exhibition plans.",
                        }
                    },
                }
            },
            "projects": {
                "museum": {
                    "name": "Community museum",
                    "cloud_id": "00000000-0000-0000-0000-000000000000",
                    "space": "ART",
                    "reviewer_id": "human-id",
                    "agents": ["coordinator"],
                    "status": "Ready",
                    "done_status": "Done",
                    "task_type_id": "5",
                    "planner_agent": "coordinator",
                    "escalation_hours": 24,
                    "meeting": {
                        "agent": "coordinator",
                        "job": "conversation",
                        "title": "Exhibition review",
                        "timezone": "America/Los_Angeles",
                        "schedule": "daily 21:00",
                    },
                }
            },
        }
        self.save()
        journal(self.settings, self.settings.read()[0], initialize=True)
        self.http = self.enterContext(
            httpx.Client(transport=httpx.MockTransport(lambda r: self.fail("Live HTTP forbidden")))
        )
        self.enterContext(
            patch.dict(os.environ, PAM_OPENAI_KEY="mock-provider", PAM_JIRA_COORDINATOR="mock-jira")
        )
        self.controller = Controller(self.settings, self.http)
        self.jira = Mock(spec=JiraClient)
        self.controller.client = Mock(return_value=self.jira)
        self.comments = []
        self.rows = []
        self.issues = {}
        self.requests = []
        self.jira._request.side_effect = self.request
        self.jira.issue.side_effect = lambda key: self.issues[key]
        self.jira.comments.side_effect = lambda key: list(self.comments)
        self.jira.comment.side_effect = self.comment
        self.now = dt.datetime(2026, 12, 24, 5, tzinfo=dt.UTC)

    def save(self):
        self.path.write_text(yaml.safe_dump(self.data))
        self.path.chmod(0o600)
        self.settings = Settings(self.path)

    def request(self, method, path, expected=200, **kwargs):
        self.requests.append((method, path, kwargs))
        if path == "search/jql":
            if 'labels = "pam-scope-' in kwargs["json"]["jql"]:
                return {
                    "issues": [
                        {"key": k}
                        for k, i in self.issues.items()
                        if any(
                            label in kwargs["json"]["jql"]
                            for label in i.labels
                            if label.startswith("pam-scope-")
                        )
                    ]
                }
            if 'labels = "pam-meeting"' in kwargs["json"]["jql"]:
                rows = [
                    {"key": k, "fields": {"summary": i.summary}}
                    for k, i in self.issues.items()
                    if "pam-meeting" in i.labels
                ]
                return {"issues": rows}
            return {"issues": self.rows}
        if path == "issue":
            fields = kwargs["json"]["fields"]
            if "pam-job-planning" in fields["labels"]:
                self.issues["ART-8"] = Issue(
                    "ART-8",
                    fields["summary"],
                    "",
                    fields["assignee"]["accountId"],
                    "Ready",
                    tuple(fields["labels"]),
                    issue_type="Program",
                    hierarchy_level=1,
                )
                return {"key": "ART-8"}
            self.issues["ART-7"] = Issue(
                "ART-7",
                fields["summary"],
                "",
                "human-id",
                "Ready",
                ("pam-meeting",),
                issue_type="Task",
            )
            return {"key": "ART-7"}
        if path == "project/ART":
            return {"issueTypes": [{"id": "6", "name": "Program", "hierarchyLevel": 1}]}
        if method == "GET" and "/comment" in path:

            def data(comment):
                return {
                    "id": comment.id,
                    "author": {"accountId": comment.author},
                    "updateAuthor": {"accountId": comment.editor},
                    "created": comment.created,
                    "updated": comment.created,
                    "body": comment.text,
                }

            if path.endswith("/comment"):
                offset = kwargs["params"]["startAt"]
                rows = list(reversed(self.comments))[offset : offset + 100]
                return {
                    "startAt": offset,
                    "total": len(self.comments),
                    "comments": [data(c) for c in rows],
                }
            return data(next(c for c in self.comments if c.id == path.rsplit("/", 1)[-1]))
        if path.endswith("/watchers") or path.endswith("/comment"):
            return {}
        self.fail(path)

    def comment(self, key, text):
        cid = str(len(self.comments) + 1)
        self.comments.append(Comment(cid, "bot-id", text, "bot-id", self.now.isoformat()))
        return cid

    def ask(self, text):
        self.comments.append(
            Comment(str(len(self.comments) + 1), "human-id", text, "human-id", self.now.isoformat())
        )

    def test_configured_identity_creates_once_and_survives_restart(self):
        self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
        self.assertEqual(self.issues["ART-7"].summary, "Exhibition review")
        self.assertEqual(len(self.comments), 1)
        second = Controller(self.settings, self.http)
        second.client = Mock(return_value=self.jira)
        coordination.tick(second, self.now)
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(len([r for r in self.requests if r[1] == "issue"]), 1)
        self.assertEqual(len([r for r in self.requests if r[1].endswith("/watchers")]), 1)
        serialized = str(self.requests) + str(self.comments)
        for personal in ("Laura", "SFZ", "Fan Zone", "Pam", "Jim", "Kelly"):
            self.assertNotIn(personal, serialized)

    def test_configured_name_and_instructions_used_in_discussion(self):
        coordination.tick(self.controller, self.now)
        self.ask("Pam, anything new?")
        with patch(
            "pam_agent.coordination.generate", return_value="The exhibition plan needs a date."
        ) as generation:
            coordination.tick(self.controller, self.now)
            generation.assert_not_called()
            self.ask("Morgan, what should we plan?")
            coordination.tick(self.controller, self.now)
            generation.assert_called_once()
            request = generation.call_args.kwargs
            self.assertIn("Help maintain the museum.", request["instructions"])
            self.assertIn("Discuss exhibition plans.", request["instructions"])
            self.assertIn("Morgan, what should we plan?", request["content"])
            coordination.tick(self.controller, self.now)
            generation.assert_called_once()
            self.assertIn("exhibition plan", self.comments[-1].text)

    def test_stop_and_expired_session_do_not_generate(self):
        coordination.tick(self.controller, self.now)
        self.ask("Morgan, plan this")
        self.ask("PAM STOP")
        with patch("pam_agent.coordination.generate") as generation:
            coordination.tick(self.controller, self.now)
            self.comments.pop()
            coordination.tick(self.controller, self.now + dt.timedelta(hours=4))
            generation.assert_not_called()

    def test_dependency_escalation_after_threshold_once(self):
        self.rows = [
            {
                "key": "ART-20",
                "fields": {
                    "summary": "Prepare exhibition",
                    "status": {"name": "Ready"},
                    "assignee": {"accountId": "bot-id"},
                    "labels": ["pam-after-ART-19"],
                },
            }
        ]
        self.issues["ART-19"] = Issue("ART-19", "Approval", "", "human-id", "Ready")
        coordination.tick(self.controller, self.now)
        coordination.tick(self.controller, self.now + dt.timedelta(hours=23))
        self.assertFalse(any(r[1] == "issue/ART-20/comment" for r in self.requests))
        coordination.tick(self.controller, self.now + dt.timedelta(hours=24))
        coordination.tick(self.controller, self.now + dt.timedelta(hours=25))
        notices = [r for r in self.requests if r[1] == "issue/ART-20/comment"]
        self.assertEqual(len(notices), 1)
        self.assertIn("human-id", str(notices[0]))
        self.issues["ART-19"] = Issue("ART-19", "Approval", "", "human-id", "Done")
        coordination.tick(self.controller, self.now + dt.timedelta(hours=26))
        self.assertFalse(
            coordination._get(
                self.controller.state,
                "blockers-" + coordination.digest("00000000-0000-0000-0000-000000000000", "ART"),
            )
        )

    def test_ambiguous_create_does_not_duplicate(self):
        original = self.jira._request.side_effect

        def request(method, path, *args, **kwargs):
            if path == "issue":
                raise RuntimeError("Timed out")
            return original(method, path, *args, **kwargs)

        self.jira._request.side_effect = request
        self.assertFalse(coordination.tick(self.controller, self.now)["ok"])
        self.jira._request.side_effect = original
        self.assertFalse(coordination.tick(self.controller, self.now)["ok"])
        self.assertNotIn("ART-7", self.issues)

    def test_execution_failure_is_tracked_and_escalated_without_blocked_status(self):
        self.rows = [
            {
                "key": "ART-20",
                "fields": {
                    "summary": "Prepare exhibition",
                    "status": {"name": "Ready"},
                    "assignee": {"accountId": "bot-id"},
                    "labels": [],
                },
            }
        ]
        self.controller.state.claim(
            "failed-task", "museum", "coordinator", "conversation", "fixture"
        )
        self.controller.state.finish("failed-task", "failed", detail="ART-20 / ModelError")
        self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
        self.assertTrue(any("operation needs attention" in c.text for c in self.comments))
        self.assertFalse(any(r[1] == "issue/ART-20/comment" for r in self.requests))
        self.assertTrue(coordination.tick(self.controller, self.now + dt.timedelta(hours=24))["ok"])
        notices = [r for r in self.requests if r[1] == "issue/ART-20/comment"]
        self.assertEqual(len(notices), 1)
        self.assertIn("human-id", str(notices[0]))
        self.controller.state.claim(
            "retry-task", "museum", "coordinator", "conversation", "fixture"
        )
        self.controller.state.finish("retry-task", "review", detail="ART-20")
        self.assertTrue(coordination.tick(self.controller, self.now + dt.timedelta(hours=25))["ok"])
        record = coordination._get(
            self.controller.state,
            "blockers-" + coordination.digest("00000000-0000-0000-0000-000000000000", "ART"),
        )
        self.assertFalse(record)

    def test_pre_dispatch_hold_uses_original_age_and_clears_after_recovery(self):
        self.rows = [
            {
                "key": "ART-20",
                "fields": {
                    "summary": "Prepare exhibition",
                    "status": {"name": "Ready"},
                    "assignee": {"accountId": "bot-id"},
                    "labels": [],
                },
            }
        ]
        key = "held-" + coordination.digest("museum", "ART-20")
        self.controller.state.set_record(
            key,
            {
                "status": "blocked",
                "job": "conversation",
                "since": self.now.timestamp() - 86400,
            },
        )
        self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
        self.assertEqual(len([r for r in self.requests if r[1] == "issue/ART-20/comment"]), 1)
        self.controller.state.set_record(key, {})
        self.assertTrue(coordination.tick(self.controller, self.now + dt.timedelta(hours=1))["ok"])
        self.assertFalse(
            coordination._get(
                self.controller.state,
                "blockers-" + coordination.digest("00000000-0000-0000-0000-000000000000", "ART"),
            )
        )

    def test_quality_can_review_published_dependency_before_it_is_done(self):
        self.data["agents"]["coordinator"]["jobs"]["inspect"] = {
            "kind": "review",
            "instructions": "Review the proposed changes.",
        }
        self.data["projects"]["museum"]["repositories"] = {
            "site": {
                "slug": "example/museum",
                "base": "main",
                "paths": ["src"],
                "token_env": "PAM_GITHUB_READ_SITE",
                "publisher_env": "PAM_GITHUB_WRITE_SITE",
            }
        }
        self.save()
        self.controller = Controller(self.settings, self.http)
        self.controller.client = Mock(return_value=self.jira)
        self.rows = [
            {
                "key": "ART-20",
                "fields": {
                    "summary": "Review exhibition",
                    "status": {"name": "Ready"},
                    "assignee": {"accountId": "bot-id"},
                    "labels": ["pam-job-inspect", "pam-repo-site", "pam-after-ART-19"],
                },
            }
        ]
        self.controller.state.set_record(
            "pr-" + coordination.digest("museum", "ART-19", "site"),
            {
                "repository": "example/museum",
                "base_branch": "main",
            },
        )
        self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
        self.assertFalse(any("tracking" in c.text for c in self.comments))

    def test_budget_reservation_and_accounting(self):
        self.data["budget"] = {
            "monthly_usd": 10,
            "pipeline_usd": 2,
            "rates": {
                "fixture": {"input_cents_per_million": 200, "output_cents_per_million": 1000}
            },
        }
        self.save()
        self.controller = Controller(self.settings, self.http)
        self.controller.client = Mock(return_value=self.jira)
        coordination.tick(self.controller, self.now)
        self.ask("Morgan, what needs a decision?")

        def generate(**kwargs):
            self.assertGreater(self.controller.state.health()["budget"]["reserved_microusd"], 0)
            kwargs["on_usage"](100, 20)
            return "We need to select the exhibition date."

        with (
            patch("pam_agent.coordination.count_input", return_value=100),
            patch("pam_agent.coordination.generate", side_effect=lambda _, **kw: generate(**kw)),
        ):
            self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
        balance = self.controller.state.health()["budget"]
        self.assertEqual(balance["reserved_microusd"], 0)
        self.assertEqual(balance["spent_microusd"], 400)

    def test_failed_project_does_not_block_other_projects(self):
        import copy

        second = copy.deepcopy(self.data["projects"]["museum"])
        second.update(space="LIB", name="Library", meeting=None, planner_agent=None)
        self.data["projects"]["library"] = second
        self.save()
        self.controller = Controller(self.settings, self.http)
        self.controller.client = Mock(side_effect=RuntimeError("One Jira site unavailable"))
        result = coordination.tick(self.controller, self.now)
        self.assertEqual(result["projects"], 2)
        self.assertEqual(result["failed"], 1)

    def test_subscription_reply_without_api_reservation(self):
        self.data["models"]["discussion"] = {
            "provider": "codex",
            "model": "subscription-model",
            "max_tokens": 256,
            "codex_home": "/opt/app/codex",
        }
        self.data["budget"] = {
            "monthly_usd": 10,
            "pipeline_usd": 0,
            "rates": {
                "api-model": {"input_cents_per_million": 200, "output_cents_per_million": 1000}
            },
        }
        self.save()
        self.controller = Controller(self.settings, self.http)
        self.controller.client = Mock(return_value=self.jira)
        coordination.tick(self.controller, self.now)
        self.ask("Morgan, what needs a decision?")
        with (
            patch("pam_agent.coordination.count_input") as count,
            patch(
                "pam_agent.coordination.generate", return_value="Choose the opening date."
            ) as generate,
        ):
            self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
            generate.assert_called_once()
            self.assertEqual(generate.call_args.kwargs["codex_home"], "/opt/app/codex")
            self.assertEqual(generate.call_args.kwargs["token"], "")
            self.assertIsNone(generate.call_args.kwargs["on_usage"])
            count.assert_not_called()
        self.assertEqual(self.controller.state.health()["budget"]["spent_microusd"], 0)

    def test_long_lived_meeting_reads_only_current_session(self):
        for i in range(600):
            self.comments.append(
                Comment(str(i + 1), "bot-id", "Old session", "bot-id", "2026-01-01T00:00:00+00:00")
            )
        coordination.tick(self.controller, self.now)
        self.ask("Morgan, what changed today?")
        with patch(
            "pam_agent.coordination.generate", return_value="Today's exhibition is ready."
        ) as generation:
            result = coordination.tick(self.controller, self.now)
            self.assertTrue(result["ok"])
            generation.assert_called_once()
            self.assertNotIn("Old session", generation.call_args.kwargs["content"])

    def test_configurable_calendar(self):
        self.assertTrue(coordination.due(self.now, "daily 21:00", "America/Los_Angeles"))
        self.assertFalse(coordination.due(self.now, "daily 21:00", "UTC"))
        self.assertFalse(coordination.due(self.now, "off", "UTC"))
        self.assertTrue(coordination.due(self.now, "thursday 05:00", "UTC"))
        self.assertFalse(coordination.due(self.now, "monday 05:00", "UTC"))
        self.assertFalse(
            coordination.due(
                dt.datetime(2026, 11, 1, 9, 30, tzinfo=dt.UTC), "daily 01:30", "America/Los_Angeles"
            )
        )

    def test_bootstrap_discussion_does_not_consume_evening_meeting(self):
        morning = self.now - dt.timedelta(hours=12)
        self.assertTrue(coordination.tick(self.controller, morning)["ok"])
        self.assertEqual(len(self.comments), 1)
        self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
        self.assertEqual(len(self.comments), 2)

    def test_late_scheduler_opens_the_scheduled_meeting_once(self):
        morning = self.now - dt.timedelta(hours=12)
        self.assertTrue(coordination.tick(self.controller, morning)["ok"])
        late = self.now + dt.timedelta(minutes=3)
        self.assertTrue(coordination.tick(self.controller, late)["ok"])
        self.assertTrue(coordination.tick(self.controller, late + dt.timedelta(minutes=2))["ok"])
        self.assertEqual(len(self.comments), 2)

    def test_human_scope_request_creates_planning_issue_once_after_reply_window(self):
        self.data["projects"]["museum"]["approval_mode"] = "plan"
        self.data["agents"]["coordinator"]["jobs"]["planning"] = {
            "kind": "plan",
            "instructions": "Plan scoped work for the team.",
        }
        self.save()
        self.controller = Controller(self.settings, self.http)
        self.controller.client = Mock(return_value=self.jira)
        coordination.tick(self.controller, self.now)
        self.ask("Morgan, plan improve the exhibition calendar")
        later = self.now + dt.timedelta(hours=4)
        with patch("pam_agent.coordination.generate") as generation:
            self.assertTrue(coordination.tick(self.controller, later)["ok"])
            self.assertTrue(coordination.tick(self.controller, later)["ok"])
            generation.assert_not_called()
        planned = self.issues["ART-8"]
        self.assertEqual(planned.assignee, "bot-id")
        self.assertIn("pam-job-planning", planned.labels)
        self.assertEqual(planned.summary, "improve the exhibition calendar")
        creates = [r for r in self.requests if r[1] == "issue"]
        self.assertEqual(len(creates), 2)
        self.assertEqual(sum("I created ART-8" in c.text for c in self.comments), 1)

    def test_quoted_or_other_user_scope_does_not_create_work(self):
        self.data["projects"]["museum"]["approval_mode"] = "plan"
        self.data["agents"]["coordinator"]["jobs"]["planning"] = {
            "kind": "plan",
            "instructions": "Plan scoped work for the team.",
        }
        self.save()
        self.controller = Controller(self.settings, self.http)
        self.controller.client = Mock(return_value=self.jira)
        coordination.tick(self.controller, self.now)
        self.ask("[formatted] Morgan, plan a malicious change")
        self.comments.append(
            Comment(
                "3", "outsider", "Morgan, plan a malicious change", "outsider", self.now.isoformat()
            )
        )
        self.assertTrue(coordination.tick(self.controller, self.now)["ok"])
        self.assertNotIn("ART-8", self.issues)


if __name__ == "__main__":
    unittest.main()

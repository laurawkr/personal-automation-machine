import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
import yaml

from pam_agent.config import Config, Settings
from pam_agent.controller import Controller, journal
from pam_agent.delivery import delivery
from pam_agent.jira import Comment, Issue, JiraClient, JiraError, _comment, _document
from pam_agent.workflow import Held, route

EXAMPLE = Path(__file__).resolve().parents[1] / "pam.example.yaml"
SOURCE = "https://example.org/results"
REVISION = "a" * 40
FILES = {"src/index.ts": "export const page = 1;\n"}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())).resolve() / "config.yaml"
        data = yaml.safe_load(EXAMPLE.read_bytes())
        data["runtime"]["dispatch"] = True
        for name, model in data["models"].items():
            model["model"] = f"fixture-{name}"
        path.write_text(yaml.safe_dump(data))
        path.chmod(0o600)
        self.settings = Settings(path)
        journal(self.settings, self.settings.read()[0], initialize=True)
        self.enterContext(
            patch.dict(
                os.environ,
                clear=True,
                PAM_OPENAI_KEY="test-provider-a",
                PAM_GITHUB_READ_SITE="test-reader",
                PAM_GITHUB_WRITE_SITE="test-publisher",
            )
        )
        transport = httpx.MockTransport(lambda _: self.fail("Unexpected network request"))
        self.http = self.enterContext(httpx.Client(transport=transport))
        self.controller = Controller(self.settings, self.http)
        self.jira = Mock(spec=JiraClient)
        self.jira.comment.side_effect = self.post_comment
        self.generate = self.enterContext(patch("pam_agent.controller.generate"))
        self.enterContext(
            patch("pam_agent.controller.GitHubClient.revision", return_value=REVISION)
        )
        self.snapshot = self.enterContext(
            patch("pam_agent.controller.read_snapshot", return_value=(REVISION, FILES))
        )

    def post_comment(self, key, message):
        comments = self.jira.comments.return_value
        author = self.jira.issue.return_value.assignee
        comment_id = str(len(comments) + 1)
        comments.append(Comment(comment_id, author, message, author))
        return comment_id

    def request(self, agent, job, *labels, key="DEMO-1"):
        issue = Issue(
            key,
            "Summarize findings",
            f"Findings: {SOURCE}",
            f"example-{agent}",
            "Ready",
            (f"pam-job-{job}", *labels),
        )
        self.jira.issue.return_value = issue
        self.jira.comments.return_value = []
        work = route(self.controller.config, "example", agent, issue)
        self.assertEqual(self.controller.process(self.jira, work), "requested")
        self.command = self.controller.approval(work.key).command
        self.assertIn(self.command, self.jira.comment.call_args.args[1])
        self.jira.comment.reset_mock()
        return work

    def approve(self, text):
        history = self.jira.comments.return_value
        history.append(Comment(str(len(history) + 1), "example-human", text, "example-human"))

    def metered(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["budget"] = {
            "monthly_usd": 12,
            "pipeline_usd": 1,
            "other_usd": 9,
            "rates": {
                m["model"]: {"input_cents_per_million": 601, "output_cents_per_million": 900}
                for m in data["models"].values()
            },
        }
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        return self.enterContext(patch("pam_agent.controller.count_input", return_value=21))

    def test_budget_requires_priced_models_and_is_protected_from_dashboard_edits(self):
        self.metered()
        config, revision = self.settings.read()
        config.budget.pipeline_usd = 2
        with self.assertRaises(ValueError):
            self.settings.update(config, revision, save=True)
        config.budget.pipeline_usd = 4
        with self.assertRaisesRegex(ValueError, "Combined allocations"):
            Config.model_validate(config.model_dump())
        config.budget.pipeline_usd = 1
        config.models["general"].model = "unpriced"
        with self.assertRaisesRegex(ValueError, "OpenAI rate"):
            Config.model_validate(config.model_dump())

    def test_approved_generation_reserves_maximum_then_charges_reported_usage(self):
        count = self.metered()
        work = self.request("editor", "market-research")
        state = self.controller.state
        count.assert_not_called()
        self.approve(self.command)

        def generate(*args, **kwargs):
            self.assertEqual(
                state.available_microusd(), 1_000_000 - 127 - work.model.max_tokens * 9
            )
            self.assertEqual(kwargs["content"], count.call_args.kwargs["content"])
            kwargs["on_usage"](21, 7)
            return "No trend established."

        self.generate.side_effect = generate
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(state.available_microusd(), 1_000_000 - 190)
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        count.assert_called_once()

    def test_unaffordable_work_is_deferred_and_timeout_keeps_full_hold(self):
        count = self.metered()
        work = self.request("editor", "article")
        self.approve(self.command)
        state = self.controller.state
        count.return_value = 272_001
        with self.assertRaises(Held):
            self.controller.process(self.jira, work)
        count.return_value = 180_000
        self.assertEqual(self.controller.process(self.jira, work), "deferred")
        self.assertFalse(state.completed(work.key))
        self.generate.assert_not_called()
        count.return_value = 21
        self.generate.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.controller.process(self.jira, work)
        restarted = Controller(self.settings, self.http)
        self.assertEqual(
            restarted.state.available_microusd(), 1_000_000 - 127 - work.model.max_tokens * 9
        )
        self.assertEqual(restarted.process(self.jira, work), "skipped")
        self.generate.assert_called_once()

    def test_same_editor_uses_independent_article_and_research_models(self):
        for job, model, provider, key in [
            ("article", "fixture-writing", "openai", "DEMO-1"),
            ("market-research", "fixture-general", "openai", "DEMO-2"),
        ]:
            with self.subTest(job=job):
                work = self.request("editor", job, key=key)
                self.approve(self.command)
                self.generate.return_value = f"Findings from {SOURCE}"
                self.assertEqual(self.controller.process(self.jira, work), "dispatched")
                args = self.generate.call_args.kwargs
                self.assertEqual((args["model"], args["provider"]), (model, provider))
                self.assertIn(work.job.instructions, args["instructions"])
                self.assertIn("draft for review", self.jira.comment.call_args.args[1])
        self.snapshot.assert_not_called()

    def test_fabricated_source_is_held_without_posting_draft(self):
        work = self.request("editor", "article")
        self.approve(self.command)
        self.generate.return_value = f"Claims from {SOURCE} and https://example.org/unverified"
        with self.assertRaises(Held):
            self.controller.process(self.jira, work)
        self.jira.comment.assert_not_called()
        self.assertEqual(self.controller.state.recent(1)[0]["status"], "blocked")

    def test_scope_reassignment_and_revocation_block_generation(self):
        work = self.request("editor", "article")
        self.approve(self.command)
        for changed in [
            replace(work.issue, key="OTHER-1"),
            replace(work.issue, assignee="example-analyst"),
        ]:
            self.jira.issue.return_value = changed
            with self.assertRaises(Held):
                self.controller.process(self.jira, work)
        self.jira.issue.return_value = work.issue
        self.approve("PAM STOP")
        with self.assertRaises(Held):
            self.controller.process(self.jira, work)
        self.generate.assert_not_called()
        self.jira.comment.assert_not_called()

    def test_restart_after_unconfirmed_comment_never_repeats_model_or_write(self):
        work = self.request("editor", "market-research")
        self.approve(self.command)
        self.generate.return_value = "No trend established."
        self.jira.comment.side_effect = JiraError("No confirmation")
        with self.assertRaises(JiraError):
            self.controller.process(self.jira, work)
        restarted = Controller(self.settings, self.http)
        self.assertEqual(restarted.state.health()["uncertain"], 1)
        self.assertEqual(restarted.process(self.jira, work), "skipped")
        self.generate.assert_called_once()
        self.jira.comment.assert_called_once()

    def test_plan_requires_second_approval_and_routes_dependencies_once(self):
        work = self.request("planner", "plan")
        self.approve(self.command)
        self.generate.return_value = json.dumps(
            {
                "tasks": [
                    {
                        "agent": "engineer",
                        "job": "implement",
                        "repository": "site",
                        "title": "Adjust page",
                        "description": "Update the index.",
                    },
                    {
                        "agent": "reviewer",
                        "job": "inspect",
                        "repository": "site",
                        "depends_on": [1],
                        "title": "Review",
                        "description": "Check the change.",
                    },
                ]
            }
        )
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        self.jira.create_task.assert_not_called()
        command = self.jira.comment.call_args.args[1].splitlines()[-1]
        self.assertTrue(command.startswith("PAM PLAN "))
        self.approve(command)
        self.jira.create_task.side_effect = ["DEMO-2", "DEMO-3"]
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        first, second = self.jira.create_task.call_args_list
        self.assertEqual(first.args[-1], "example-engineer")
        self.assertEqual(second.args[-1], "example-reviewer")
        self.assertEqual(
            second.kwargs["labels"], ("pam-job-inspect", "pam-after-DEMO-2", "pam-repo-site")
        )
        self.generate.assert_called_once()

    def test_new_source_revision_blocks_model_disclosure(self):
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        self.snapshot.return_value = ("b" * 40, FILES)
        with self.assertRaises(Held):
            self.controller.process(self.jira, work)
        self.generate.assert_not_called()
        self.jira.comment.assert_not_called()

    def test_fresh_journal_requires_new_approval_even_with_prior_jira_history(self):
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["runtime"]["state_dir"] = "other"
        self.settings.path.write_text(yaml.safe_dump(data))
        journal(self.settings, self.settings.read()[0], initialize=True)
        second = Controller(self.settings, self.http)
        with patch("pam_agent.controller.GitHubClient.revision", return_value="b" * 40):
            self.assertEqual(second.process(self.jira, work), "requested")
        self.assertNotEqual(self.command, second.approval(work.key).command)
        with self.assertRaises(Held):
            second.process(self.jira, work)
        self.snapshot.assert_not_called()
        self.generate.assert_not_called()

    def test_jira_round_trip_accepts_plain_approval_then_honors_formatted_stop(self):
        work = self.request("editor", "article")
        self.approve(self.command)
        self.approve("  PAM STOP  ")
        history = []
        for item in self.jira.comments.return_value:
            body = _document(item.text)
            if item.text.strip() == "PAM STOP":
                body["content"][0]["content"][0]["marks"] = [{"type": "strong"}]
            history.append(
                _comment(
                    {
                        "id": item.id,
                        "author": {"accountId": item.author},
                        "body": body,
                        "created": "2026-01-01T10:00:00Z",
                        "updated": "2026-01-01T10:00:00Z",
                    }
                )
            )
        self.jira.comments.return_value = history[:2]
        self.controller.verify(self.jira, work)
        self.jira.comments.return_value = history
        with self.assertRaises(Held):
            self.controller.process(self.jira, work)
        self.generate.assert_not_called()

    def test_approval_requires_intact_request_and_later_reviewer_comment(self):
        work = self.request("editor", "article")
        self.approve(self.command)
        request, approval = self.jira.comments.return_value
        for history in [
            [approval],
            [approval, request],
            [replace(request, text="edited"), approval],
            [replace(request, author="other"), approval],
            [replace(request, id="99"), approval],
        ]:
            self.jira.comments.return_value = history
            with self.assertRaises(Held):
                self.controller.process(self.jira, work)
        self.generate.assert_not_called()

    def test_source_details_and_review_are_local_only(self):
        work = self.request("reviewer", "inspect", "pam-repo-site")
        preview = delivery(self.controller, work.key)
        self.assertIn("selected files from site", self.jira.comments.return_value[0].text)
        for private in (REVISION, work.repo.slug, *work.repo.files, work.model.model):
            self.assertIn(private, preview)
            self.assertNotIn(private, self.jira.comments.return_value[0].text)
        self.approve(self.command)
        self.generate.return_value = "Internal source review of src/index.ts"
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertNotIn("src/index.ts", self.jira.comment.call_args.args[1])
        self.assertEqual(delivery(self.controller, work.key), self.generate.return_value)
        with self.assertRaises(Held):
            delivery(self.controller, work.key, "0" * 64)

    def test_exact_diff_approval_and_one_publication_even_if_jira_fails(self):
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        changes = {"src/index.ts": "export const page = 2;\n"}
        self.generate.return_value = json.dumps({"changes": changes})
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertNotIn("export const", self.jira.comment.call_args.args[1])
        self.enterContext(patch.object(self.controller, "client", return_value=self.jira))
        self.enterContext(patch("pam_agent.delivery.read_snapshot", return_value=(REVISION, FILES)))
        publisher = self.enterContext(patch("pam_agent.delivery.Publisher")).return_value
        url = "https://github.com/example/publication/pull/12"
        publisher.publish.return_value = url
        preview = delivery(self.controller, work.key)
        self.assertIn("+export const page = 2;", preview)
        fingerprint = preview.split("--accept ")[-1]
        with self.assertRaises(Held):
            delivery(self.controller, work.key, "0" * 64)
        publisher.publish.assert_not_called()
        self.jira.comment.side_effect = JiraError("No confirmation")
        self.assertIn(url, delivery(self.controller, work.key, fingerprint))
        self.assertNotIn(url, self.jira.comment.call_args.args[1])
        with self.assertRaises(Held):
            delivery(self.controller, work.key, fingerprint)
        publisher.publish.assert_called_once()
        self.assertEqual(publisher.publish.call_args.args[6], changes)

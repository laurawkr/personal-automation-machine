import json
import os
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
import yaml

from pam_agent.config import Config, Settings
from pam_agent.confluence import Page
from pam_agent.controller import Controller, journal
from pam_agent.delivery import delivery
from pam_agent.jira import Comment, Issue, JiraClient, JiraError, _comment, _document
from pam_agent.workflow import Held, digest, prompts, route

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
        self.source_files = self.enterContext(
            patch("pam_agent.controller.source_files", return_value=list(FILES))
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
        self.assertEqual(
            json.loads(self.generate.call_args.kwargs["content"])["repository_files"],
            {"site": list(FILES)},
        )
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

    def test_execution_uses_source_files_selected_by_the_approved_plan(self):
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        self.controller.state.set_record(
            self.controller._grant_key(work), {"files": ["src/feature.ts"]}
        )
        self.snapshot.return_value = (REVISION, {"src/feature.ts": "export const enabled = false;"})
        self.generate.return_value = json.dumps(
            {"changes": {"src/feature.ts": "export const enabled = true;"}}
        )
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(self.snapshot.call_args.kwargs["files"], ("src/feature.ts",))
        self.assertNotIn("src/index.ts", self.generate.call_args.kwargs["content"])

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
        self.generate.return_value = json.dumps(
            {"verdict": "approved", "findings": "Internal source review of src/index.ts"}
        )
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertNotIn("src/index.ts", self.jira.comment.call_args.args[1])
        self.assertEqual(delivery(self.controller, work.key), self.generate.return_value)
        with self.assertRaises(Held):
            delivery(self.controller, work.key, "0" * 64)

    def test_authorized_task_publishes_automatically_once(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["agents"]["engineer"]["permissions"] = ["github.publish"]
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        self.generate.return_value = json.dumps(
            {"changes": {"src/index.ts": "export const page = 2;\n"}}
        )
        publisher = self.enterContext(patch("pam_agent.controller.Publisher")).return_value
        publisher.publish.return_value = "https://github.com/example/publication/pull/12"
        publisher._api.request.return_value = {"object": {"sha": "b" * 40}}
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        publisher.publish.assert_called_once()
        receipt = self.controller.receipt(work)
        self.assertEqual(receipt["number"], 12)
        self.assertIn("pull/12", self.jira.comment.call_args.args[1])
        with patch(
            "pam_agent.controller.GitHubClient.checks",
            return_value={"state": "pending", "sha": "b" * 40},
        ):
            self.assertEqual(self.controller.process(self.jira, work), "skipped")
        publisher.publish.assert_called_once()

    def test_agent_without_permission_cannot_publish(self):
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        self.generate.return_value = json.dumps(
            {"changes": {"src/index.ts": "export const page = 2;\n"}}
        )
        self.controller.process(self.jira, work)
        with self.assertRaises(Held):
            self.controller._publish(self.jira, work)

    def test_unrelated_profile_change_does_not_change_task_key(self):
        work = self.request("editor", "article")
        config = self.controller.config.model_copy(deep=True)
        config.agents["editor"].name = "Different display name"
        config.agents["editor"].jobs["market-research"].enabled = False
        self.assertEqual(route(config, "example", "editor", work.issue).key, work.key)

    def test_plan_approval_grants_child_and_stop_revokes_it(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["projects"]["example"].update(
            approval_mode="plan",
            require_sprint=True,
            sprint_field="customfield_10020",
            sprint_auto_start=True,
        )
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        parent = Issue(
            "DEMO-20",
            "Plan work",
            "Requested outcome",
            "example-planner",
            "Ready",
            ("pam-job-plan",),
            issue_type="Initiative",
            hierarchy_level=1,
            outside_sprint=True,
        )
        child = Issue(
            "DEMO-21",
            "Research",
            "Compare results",
            "example-editor",
            "Ready",
            ("pam-job-market-research",),
            "DEMO-20",
            "Task",
            sprint_id=7,
        )
        history = {parent.key: [], child.key: []}
        issues = {parent.key: parent, child.key: child}
        self.jira.issue.side_effect = issues.get
        self.jira.comments.side_effect = history.get

        def comment(key, text):
            aid = issues[key].assignee
            history[key].append(Comment(str(len(history[key]) + 1), aid, text, aid))
            return history[key][-1].id

        self.jira.comment.side_effect = comment
        self.jira.create_task.return_value = child.key
        self.jira.scrum_boards.return_value = [{"id": 5}]
        self.jira.active_sprints.return_value = []
        self.jira.create_sprint.return_value = {"id": 7, "state": "future", "originBoardId": 5}
        self.jira.sprint.return_value = {"id": 7, "state": "future"}
        self.jira.start_sprint.return_value = {"id": 7, "state": "active"}
        work = route(self.controller.config, "example", "planner", parent)
        self.generate.return_value = json.dumps(
            {
                "tasks": [
                    {
                        "agent": "editor",
                        "job": "market-research",
                        "title": "Research",
                        "description": "Compare results",
                    }
                ]
            }
        )
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        command = history[parent.key][-1].text.splitlines()[-1]
        self.assertTrue(command.startswith("PAM PLAN "))
        history[parent.key].append(Comment("2", "example-human", command, "example-human"))
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(self.jira.create_task.call_args.kwargs["sprint_id"], 7)
        self.jira.start_sprint.assert_called_once_with(7, 14)
        task = route(self.controller.config, "example", "editor", child)
        self.generate.return_value = "Comparison complete"
        self.assertEqual(self.controller.process(self.jira, task), "dispatched")
        self.assertFalse(any(c.text.startswith("Review the") for c in history[child.key]))
        history[parent.key].append(Comment("4", "example-human", "PAM STOP", "example-human"))
        with self.assertRaises(Held):
            self.controller.verify(self.jira, task)

    def test_sprint_selection_never_picks_between_multiple_boards_or_active_sprints(self):
        work = self.request("planner", "plan")
        work.project.require_sprint = True
        work.project.sprint_auto_start = True
        self.jira.scrum_boards.return_value = [{"id": 5}, {"id": 6}]
        with self.assertRaisesRegex(Held, "Select.*Scrum board"):
            self.controller._plan_sprint(self.jira, work, "unused")
        work.project.sprint_board_id = 5
        self.jira.active_sprints.return_value = [{"id": 7}, {"id": 8}]
        with self.assertRaisesRegex(Held, "one active sprint"):
            self.controller._plan_sprint(self.jira, work, "unused")
        self.jira.active_sprints.return_value = [{"id": 7}]
        self.assertEqual(self.controller._plan_sprint(self.jira, work, "unused"), 7)
        self.jira.create_sprint.assert_not_called()
        self.jira.start_sprint.assert_not_called()

    def test_review_feedback_updates_same_pull_request_without_new_approval(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["agents"]["engineer"]["permissions"] = ["github.publish"]
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        head = "b" * 40
        publisher = self.enterContext(patch("pam_agent.controller.Publisher")).return_value
        publisher.publish.return_value = "https://github.com/example/publication/pull/12"
        publisher._api.request.return_value = {"object": {"sha": head}}
        self.generate.return_value = json.dumps(
            {"changes": {"src/index.ts": "export const page = 2;"}}
        )
        self.controller.process(self.jira, work)
        receipt = self.controller.receipt(work)
        self.controller.state.set_record(
            "feedback-" + self.controller._receipt_key(work),
            {
                "head": head,
                "verdict": "changes_requested",
                "findings": "Use the correct value",
                "review": "qa-1",
            },
        )
        self.generate.return_value = json.dumps(
            {"changes": {"src/index.ts": "export const page = 3;"}}
        )
        self.snapshot.return_value = (head, {"src/index.ts": "export const page = 2;"})
        publisher.update.return_value = (receipt["url"], "c" * 40)
        with patch(
            "pam_agent.controller.GitHubClient.request", return_value={"object": {"sha": head}}
        ):
            self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        publisher.publish.assert_called_once()
        publisher.update.assert_called_once()
        self.assertEqual(publisher.update.call_args.args[3], receipt["branch"])
        self.assertEqual(publisher.update.call_args.args[4], 12)
        self.assertIn("Use the correct value", self.generate.call_args.kwargs["content"])
        self.assertEqual(
            len([c for c in self.jira.comments.return_value if c.text.startswith("Review the")]), 1
        )

    def test_engineering_and_quality_iterate_on_the_same_revision(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["agents"]["engineer"]["permissions"] = ["github.publish"]
        data["projects"]["example"]["share_reviews"] = True
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        engineering = Issue(
            "DEMO-30",
            "Implement feature",
            "Keep the value correct",
            "example-engineer",
            "Ready",
            ("pam-job-implement", "pam-repo-site"),
        )
        quality = Issue(
            "DEMO-31",
            "Review feature",
            "Check the value",
            "example-reviewer",
            "Ready",
            ("pam-job-inspect", "pam-repo-site", "pam-after-DEMO-30"),
        )
        issues = {i.key: i for i in (engineering, quality)}
        history = {key: [] for key in issues}
        self.jira.issue.side_effect = issues.get
        self.jira.comments.side_effect = history.get

        def post(key, message):
            actor = issues[key].assignee
            item = Comment(str(len(history[key]) + 1), actor, message, actor)
            history[key].append(item)
            return item.id

        self.jira.comment.side_effect = post
        work = route(self.controller.config, "example", "engineer", engineering)
        review = route(self.controller.config, "example", "reviewer", quality)
        current = [REVISION]
        publisher = self.enterContext(patch("pam_agent.controller.Publisher")).return_value

        def publish(*args):
            current[0] = "b" * 40
            return "https://github.com/example/publication/pull/12"

        def update(*args):
            current[0] = "c" * 40
            return "https://github.com/example/publication/pull/12", current[0]

        publisher.publish.side_effect = publish
        publisher.update.side_effect = update
        publisher._api.request.side_effect = lambda *args, **kw: {"object": {"sha": current[0]}}
        self.enterContext(
            patch(
                "pam_agent.controller.GitHubClient.request",
                side_effect=lambda *a, **k: {"object": {"sha": current[0]}},
            )
        )
        self.snapshot.side_effect = lambda *a, **k: (k.get("revision", REVISION), FILES)
        for job in (work, review):
            self.assertEqual(self.controller.process(self.jira, job), "requested")
            history[job.issue.key].append(
                Comment(
                    "2", "example-human", self.controller.approval(job.key).command, "example-human"
                )
            )
            self.generate.return_value = (
                json.dumps({"changes": {"src/index.ts": "export const page = 2;"}})
                if job == work
                else json.dumps(
                    {
                        "verdict": "changes_requested",
                        "findings": "Value needs a correction within this task",
                    }
                )
            )
            self.assertEqual(self.controller.process(self.jira, job), "dispatched")
        self.generate.return_value = json.dumps(
            {"changes": {"src/index.ts": "export const page = 3;"}}
        )
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        publisher.update.assert_called_once()
        self.assertIn("Value needs a correction", self.generate.call_args.kwargs["content"])
        self.generate.return_value = json.dumps(
            {"verdict": "approved", "findings": "Correction verified in source; CI still required"}
        )
        self.assertEqual(self.controller.process(self.jira, review), "dispatched")
        self.assertEqual(self.snapshot.call_args.kwargs["revision"], "c" * 40)
        self.assertEqual(
            len([c for c in history[quality.key] if c.text.startswith("Review the")]), 1
        )
        self.assertEqual(
            len([c for c in history[engineering.key] if c.text.startswith("Review the")]), 1
        )

    def test_review_tasks_are_created_by_coordinator_once_and_pr_is_assigned(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["agents"]["engineer"]["permissions"] = ["github.publish"]
        data["projects"]["example"].update(planner_agent="planner", github_reviewer="reviewer")
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        coordinator = Mock(spec=JiraClient)
        coordinator.create_task.return_value = "DEMO-90"
        self.controller.client = Mock(return_value=coordinator)
        publisher = self.enterContext(patch("pam_agent.controller.Publisher")).return_value
        publisher.publish.return_value = "https://github.com/example/publication/pull/12"
        publisher._api.request.return_value = {"object": {"sha": "b" * 40}}
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        self.generate.return_value = json.dumps(
            {"changes": {"src/index.ts": "export const page = 2;"}}
        )
        self.controller.process(self.jira, work)
        with patch(
            "pam_agent.controller.GitHubClient.checks",
            return_value={"state": "pending", "sha": "b" * 40, "checks": []},
        ):
            self.controller.process(self.jira, work)
        self.controller.client.assert_called_with("example", "planner")
        coordinator.create_task.assert_called_once()
        args = coordinator.create_task.call_args
        self.assertEqual(args.args[-1], "example-human")
        self.assertEqual(args.kwargs["labels"], ("pam-review",))
        self.assertIn("https://github.com/example/publication/pull/12", args.args[4])
        publisher.assign.assert_called_once_with("example/publication", 12, "reviewer")
        self.jira.create_task.assert_not_called()

    def test_article_draft_creates_one_human_review_task(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["projects"]["example"]["planner_agent"] = "planner"
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        coordinator = Mock(spec=JiraClient)
        coordinator.create_task.return_value = "DEMO-91"
        self.controller.client = Mock(return_value=coordinator)
        work = self.request("editor", "article")
        self.approve(self.command)
        self.generate.return_value = f"Draft based on {SOURCE}"
        self.controller.process(self.jira, work)
        self.controller.process(self.jira, work)
        coordinator.create_task.assert_called_once()
        self.assertEqual(coordinator.create_task.call_args.args[-1], "example-human")

    def approved_document(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["projects"]["example"].update(
            approval_mode="plan",
            planner_agent="planner",
            wiki_space_id="44",
            wiki_pages={"notes": "23"},
        )
        data["agents"]["engineer"]["jobs"]["document"] = {
            "kind": "docs",
            "instructions": "Document the approved behavior.",
        }
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        parent = Issue(
            "DEMO-40",
            "Approved plan",
            "Document the change",
            "example-planner",
            "Ready",
            ("pam-job-plan",),
        )
        child = Issue(
            "DEMO-41",
            "Update notes",
            "Append the approved detail",
            "example-engineer",
            "Ready",
            ("pam-job-document", "pam-page-notes", "pam-edit"),
            parent.key,
        )
        work = route(self.controller.config, "example", "engineer", child)
        command = "PAM PLAN " + "e" * 32
        history = {
            parent.key: [Comment("1", "example-human", command, "example-human")],
            child.key: [],
        }
        issues = {parent.key: parent, child.key: child}
        self.jira.issue.side_effect = issues.get
        self.jira.comments.side_effect = history.get
        self.jira.comment.side_effect = lambda key, text: history[key].append(
            Comment(str(len(history[key]) + 1), issues[key].assignee, text, issues[key].assignee)
        ) or str(len(history[key]))
        self.controller.state.set_record(
            self.controller._grant_key(work),
            {
                "scope": self.controller._task_scope(work),
                "parent": parent.key,
                "parent_scope": digest(
                    parent.summary, parent.description, parent.assignee, parent.labels
                ),
                "command": command,
            },
        )
        page = Page("23", "44", "Notes", 7, "<p>Existing notes.</p>")
        self.enterContext(patch("pam_agent.controller.wiki_jobs.fetch", return_value=page))
        client = self.enterContext(patch("pam_agent.wiki_jobs._client")).return_value
        client.update.side_effect = lambda page, result, before_write: before_write() or 8
        self.generate.return_value = json.dumps({"action": "append", "text": "Approved detail."})
        return work, client, history

    def test_planned_document_edit_uses_plan_approval_without_another_gate(self):
        work, client, history = self.approved_document()
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        client.update.assert_called_once()
        self.assertIn("Approved detail.", client.update.call_args.args[1])
        self.assertFalse(any("Approved detail." in c.text for c in history[work.issue.key]))
        self.assertFalse(any(c.author == "example-human" for c in history[work.issue.key]))

    def test_stop_cancels_planned_document_write(self):
        work, client, history = self.approved_document()
        self.controller.process(self.jira, work)
        history["DEMO-40"].append(Comment("2", "example-human", "PAM STOP", "example-human"))
        with self.assertRaises(Held):
            self.controller.process(self.jira, work)
        client.update.assert_not_called()

    def test_renamed_planning_hierarchy_is_accepted_outside_sprint(self):
        config = self.controller.config.model_copy(deep=True)
        config.projects["example"].require_sprint = True
        config.projects["example"].sprint_field = "customfield_10020"
        issue = Issue(
            "DEMO-20",
            "Scope",
            "Plan outcome",
            "example-planner",
            "Ready",
            ("pam-job-plan",),
            issue_type="Initiative",
            hierarchy_level=1,
            outside_sprint=True,
        )
        self.assertEqual(route(config, "example", "planner", issue).job.kind, "plan")
        with self.assertRaises(Held):
            route(config, "example", "planner", replace(issue, outside_sprint=False))

    def test_plan_prompt_supplies_only_its_projects_confluence_inventory(self):
        config = self.controller.config.model_copy(deep=True)
        config.projects["example"].wiki_space_id = "88"
        config.projects["example"].wiki_pages = {"operations": "901", "decisions": "902"}
        issue = Issue(
            "DEMO-20",
            "Scope",
            "Plan documentation work",
            "example-planner",
            "Ready",
            ("pam-job-plan",),
        )
        work = route(config, "example", "planner", issue)
        _, content = prompts(config, work, {})
        self.assertEqual(
            json.loads(content)["confluence"],
            {
                "space_id": "88",
                "pages": {"operations": "901", "decisions": "902"},
            },
        )

    def test_prewrite_retry_preserves_approval_and_reserves_each_attempt(self):
        self.metered()
        work = self.request("editor", "market-research")
        self.approve(self.command)
        clock = [time.time()]
        self.enterContext(patch("pam_agent.controller.time.time", side_effect=lambda: clock[0]))
        self.generate.side_effect = [TimeoutError(), "Results are ready"]
        with self.assertRaises(TimeoutError):
            self.controller.process(self.jira, work)
        after_first = self.controller.state.available_microusd()
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        self.generate.assert_called_once()
        clock[0] += self.controller.config.runtime.retry_backoff_seconds + 1
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertLess(self.controller.state.available_microusd(), after_first)
        self.assertEqual(self.generate.call_count, 2)
        runs = [r for r in self.controller.state.recent(20) if r["job"] == work.job_id]
        self.assertEqual({r["status"] for r in runs}, {"failed", "review"})
        self.assertEqual(len({r["key"] for r in runs}), 2)
        self.assertEqual(
            len([c for c in self.jira.comments.return_value if c.text.startswith("Review the")]), 1
        )

    def test_prewrite_retries_are_bounded_and_stop_prevents_another_attempt(self):
        work = self.request("editor", "market-research")
        self.approve(self.command)
        clock = [time.time()]
        self.enterContext(patch("pam_agent.controller.time.time", side_effect=lambda: clock[0]))
        self.generate.side_effect = TimeoutError()
        for _ in range(3):
            with self.assertRaises(TimeoutError):
                self.controller.process(self.jira, work)
            clock[0] += self.controller.config.runtime.retry_backoff_seconds + 1
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        self.assertEqual(self.generate.call_count, 3)
        second = self.request("editor", "market-research", key="DEMO-2")
        self.approve(self.command)
        with self.assertRaises(TimeoutError):
            self.controller.process(self.jira, second)
        self.approve("PAM STOP")
        clock[0] += self.controller.config.runtime.retry_backoff_seconds + 1
        with self.assertRaises(Held):
            self.controller.process(self.jira, second)
        self.assertEqual(self.generate.call_count, 4)

    def test_unknown_jira_write_outcome_never_enters_retry_loop(self):
        work = self.request("editor", "market-research")
        self.approve(self.command)
        self.generate.return_value = "Results ready"
        self.jira.comment.side_effect = JiraError("Unconfirmed")
        with self.assertRaises(JiraError):
            self.controller.process(self.jira, work)
        self.assertIsNone(self.controller.state.get_record("retry-" + work.key))
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        self.generate.assert_called_once()

    def test_successful_plan_retry_keeps_its_plan_for_later_approval(self):
        work = self.request("planner", "plan")
        self.approve(self.command)
        clock = [time.time()]
        self.enterContext(patch("pam_agent.controller.time.time", side_effect=lambda: clock[0]))
        plan = json.dumps(
            {
                "tasks": [
                    {
                        "agent": "editor",
                        "job": "market-research",
                        "title": "Compare",
                        "description": "Review supplied evidence",
                    }
                ]
            }
        )
        self.generate.side_effect = [TimeoutError(), plan]
        with self.assertRaises(TimeoutError):
            self.controller.process(self.jira, work)
        clock[0] += self.controller.config.runtime.retry_backoff_seconds + 1
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.approve(self.jira.comment.call_args.args[1].splitlines()[-1])
        self.jira.create_task.return_value = "DEMO-2"
        self.assertEqual(self.controller.process(self.jira, work), "dispatched")
        self.assertEqual(self.controller.process(self.jira, work), "skipped")
        self.jira.create_task.assert_called_once()
        self.assertEqual(self.generate.call_count, 2)

    def test_confluence_remapping_invalidates_inherited_task_scope(self):
        work, _, _ = self.approved_document()
        self.assertTrue(self.controller._automatic(self.jira, work))
        work.project.wiki_pages["notes"] = "24"
        with self.assertRaisesRegex(Held, "scope changed"):
            self.controller._automatic(self.jira, work)

    def test_new_file_permission_cannot_overwrite_unread_existing_source(self):
        data = yaml.safe_load(self.settings.path.read_bytes())
        data["projects"]["example"]["repositories"]["site"]["allow_new_files"] = True
        self.settings.path.write_text(yaml.safe_dump(data))
        self.controller = Controller(self.settings, self.http)
        work = self.request("engineer", "implement", "pam-repo-site")
        self.approve(self.command)
        self.generate.return_value = json.dumps(
            {"changes": {"src/unread.ts": "export const overwrite = true;"}}
        )
        with patch(
            "pam_agent.controller.GitHubClient.snapshot_commit",
            return_value=(REVISION, "b" * 40, {"src/unread.ts": {"sha": "c" * 40}}),
        ):
            with self.assertRaisesRegex(Held, "selected before editing"):
                self.controller.process(self.jira, work)
        self.assertIsNone(self.controller.state.proposal(work.key))
        self.jira.comment.assert_not_called()

import contextlib
import getpass
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import yaml

from pam_agent.config import Config, Settings
from pam_agent.controller import journal
from pam_agent.manage import (
    SetupError,
    configure_confluence,
    configure_github,
    configure_sprints,
    connect,
    hidden_secret,
    migrate,
    service,
)
from pam_agent.state import StateError

ROOT = Path(__file__).resolve().parents[1]


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.private = self.root / "private"
        self.private.mkdir(mode=0o700)
        self.path = self.private / "settings.yaml"
        self.settings = Settings(self.path)
        self.data = yaml.safe_load((ROOT / "pam.example.yaml").read_text())
        self.secrets = self.private / "secrets.json"
        self.secrets.write_text(json.dumps({"PAM_JIRA_ENGINEER": "test-only-token"}))
        self.secrets.chmod(0o600)
        self.write()
        self.state = journal(self.settings, self.settings.read()[0], initialize=True)
        self.assertTrue(self.state.claim("existing", "example", "engineer", "code", "local"))
        self.state.finish("existing", "succeeded")

    def write(self):
        self.path.write_text(yaml.safe_dump(self.data))
        self.path.chmod(0o600)

    def legacy(self):
        (self.root / ".installed-bundle").write_text("legacy-format")
        self.data["agents"]["planner"]["jobs"]["briefing"] = {
            "kind": "research",
            "instructions": "Review project progress",
        }
        self.data["projects"]["example"]["sprint_field"] = "customfield_123"
        self.write()
        binding = self.private / "meeting-binding.json"
        binding.write_text(
            json.dumps(
                {
                    "ticket": "AUTO",
                    "cloud": self.data["projects"]["example"]["cloud_id"],
                    "pam": self.data["agents"]["planner"]["account_id"],
                    "github": True,
                    "replies": True,
                }
            )
        )
        binding.chmod(0o600)

    def test_migration_preserves_identity_credentials_and_existing_journal(self):
        self.legacy()
        old_keys = self.secrets.read_bytes()
        old_ids = {key: agent["account_id"] for key, agent in self.data["agents"].items()}
        migrate(self.settings, approval_mode="plan")
        config, _ = self.settings.read()
        self.assertEqual(old_ids, {key: agent.account_id for key, agent in config.agents.items()})
        self.assertEqual(old_keys, self.secrets.read_bytes())
        self.assertTrue(journal(self.settings, config).completed("existing"))
        self.assertFalse(config.runtime.dispatch)
        self.assertEqual(config.agents["engineer"].permissions, ["github.publish"])
        self.assertEqual(config.projects["example"].approval_mode, "plan")
        self.assertEqual(config.projects["example"].meeting.agent, "planner")
        self.assertTrue(config.projects["example"].require_sprint)
        self.assertEqual(len(list((self.private / "backup").glob("journal-*.sqlite3"))), 1)

    def test_explicit_private_overrides_do_not_create_new_identities(self):
        self.legacy()
        self.data["agents"]["reviewer"]["jobs"]["defect-plan"] = {
            "kind": "plan",
            "instructions": "Plan follow-up work",
            "enabled": True,
        }
        self.write()
        before_agents = set(self.data["agents"])
        migrate(
            self.settings,
            approval_mode="plan",
            github_reviewer="owner-user",
            repository_paths=["src/", "tests/", "package.json"],
        )
        config, _ = self.settings.read()
        project = config.projects["example"]
        self.assertEqual(set(config.agents), before_agents)
        self.assertEqual(project.github_reviewer, "owner-user")
        self.assertEqual(project.planner_agent, "planner")
        self.assertFalse(config.agents["reviewer"].jobs["defect-plan"].enabled)
        self.assertEqual(project.meeting.reply_hours, 24)
        self.assertTrue(project.sprint_auto_start)
        for repository in project.repositories.values():
            self.assertEqual(repository.paths, ["src/", "tests/", "package.json"])
            self.assertEqual(repository.files, [])
            self.assertTrue(repository.allow_new_files)

    def test_repeat_migration_preserves_edited_meeting_and_permissions(self):
        self.legacy()
        migrate(self.settings)
        config, revision = self.settings.read()
        config.agents["engineer"].permissions = []
        config.projects["example"].meeting.schedule = "friday 13:15"
        config.projects["example"].meeting.timezone = "Europe/London"
        self.settings.update(config, revision, save=True)
        before = self.path.read_bytes()
        migrate(self.settings)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(list((self.private / "backup").glob("journal-*.sqlite3"))), 1)

    def test_generic_configuration_does_not_gain_privileges_or_meeting(self):
        before = self.path.read_bytes()
        migrate(self.settings)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.settings.read()[0].agents["engineer"].permissions, [])
        self.assertIsNone(self.settings.read()[0].projects["example"].meeting)
        self.assertFalse((self.private / "backup").exists())

    def test_generic_overrides_validate_existing_journal_before_saving(self):
        (self.private / "state/state.sqlite3").unlink()
        before = self.path.read_bytes()
        with self.assertRaises(StateError):
            migrate(self.settings, approval_mode="plan")
        self.assertEqual(self.path.read_bytes(), before)

    def test_mixed_configuration_preserves_unrelated_current_project(self):
        self.legacy()
        generic = self.settings.read()[0].projects["example"].model_dump(exclude_none=True)
        generic.update(name="Other project", space="OTHER", agents=["editor"])
        self.data["projects"]["another"] = generic
        self.write()
        before = self.settings.read()[0].projects["another"].model_dump()
        migrate(self.settings)
        after = self.settings.read()[0].projects["another"].model_dump()
        self.assertEqual(before, after)

    def test_missing_journal_or_live_dispatch_cannot_be_migrated(self):
        self.legacy()
        path = self.private / "state/state.sqlite3"
        path.unlink()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "journal missing"):
            migrate(self.settings)
        self.assertFalse(path.exists())
        self.assertEqual(self.path.read_bytes(), before)
        self.data["runtime"]["dispatch"] = True
        self.write()
        with self.assertRaisesRegex(ValueError, "Pause"):
            migrate(self.settings)

    def test_connect_prompts_only_for_missing_references(self):
        with patch("getpass.getpass", return_value="test-only-new-token") as prompt:
            connect(self.settings)
        expected = {model["token_env"] for model in self.data["models"].values()}
        expected.update(agent["token_env"] for agent in self.data["agents"].values())
        expected.update(
            repo["token_env"]
            for project in self.data["projects"].values()
            for repo in project["repositories"].values()
        )
        self.assertEqual(prompt.call_count, len(expected) - 1)
        with patch("getpass.getpass", side_effect=AssertionError("repeated credential prompt")):
            connect(self.settings)
        self.assertEqual(
            json.loads(self.secrets.read_text())["PAM_JIRA_ENGINEER"], "test-only-token"
        )

    def test_hidden_credentials_refuse_terminal_echo_fallback(self):
        import warnings

        def fallback(prompt):
            warnings.warn("echo fallback", getpass.GetPassWarning, stacklevel=2)
            self.fail("Fallback attempted to read an exposed credential")

        with patch("getpass.getpass", side_effect=fallback):
            with self.assertRaisesRegex(SetupError, "interactive terminal"):
                hidden_secret("Hidden key > ")

    def test_github_ci_read_scope_failure_accepts_hidden_replacement(self):
        config, _ = self.settings.read()
        repository = next(iter(config.projects["example"].repositories.values()))
        values = {
            repository.token_env: "old-contents-token",
            "PAM_MEETING_GITHUB_READ": "unchanged-pr-feed",
        }
        revision = "1" * 40
        requests = []

        def response(request):
            self.assertEqual(request.method, "GET")
            requests.append(request)
            if request.url.path.endswith("/git/ref/heads/" + repository.base):
                return httpx.Response(
                    200,
                    json={
                        "ref": "refs/heads/" + repository.base,
                        "object": {"type": "commit", "sha": revision},
                    },
                )
            if request.url.path.endswith("/check-runs"):
                if request.headers["authorization"] == "Bearer old-contents-token":
                    return httpx.Response(403, json={"message": "Resource not accessible"})
                return httpx.Response(200, json={"total_count": 0, "check_runs": []})
            self.assertTrue(request.url.path.endswith("/status"))
            return httpx.Response(200, json={"sha": revision, "statuses": [], "state": "pending"})

        http = httpx.Client(transport=httpx.MockTransport(response))
        with (
            patch("pam_agent.manage.httpx.Client", return_value=http),
            patch("getpass.getpass", return_value="new-ci-read-token") as prompt,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            configure_github(self.settings, values)
        prompt.assert_called_once()
        self.assertEqual(len(requests), 5)
        saved = json.loads(self.secrets.read_text())
        self.assertEqual(saved[repository.token_env], "new-ci-read-token")
        self.assertEqual(saved["PAM_MEETING_GITHUB_READ"], "unchanged-pr-feed")
        self.assertNotIn("new-ci-read-token", output.getvalue())
        self.assertNotIn("new-ci-read-token", self.path.read_text())

    def test_confluence_discovers_pages_and_stores_only_references_in_config(self):
        def response(api, method, endpoint, **kwargs):
            self.assertEqual(method, "GET")
            if endpoint == "rest/api/user/current":
                return {"accountId": api.account_id, "active": True}
            if endpoint == "api/v2/spaces":
                return {"results": [{"id": "42", "name": "Documentation"}]}
            self.assertEqual(endpoint, "api/v2/pages")
            self.assertEqual(kwargs["params"]["space-id"], "42")
            if kwargs["params"].get("cursor") == "next":
                return {"results": [{"id": str(i)} for i in range(101, 126)]}
            return {
                "results": [{"id": str(i)} for i in range(1, 101)],
                "_links": {"next": "/wiki/api/v2/pages?cursor=next"},
            }

        values = json.loads(self.secrets.read_text())
        with (
            patch("builtins.input", side_effect=["y", "1"]),
            patch("getpass.getpass", return_value="private-confluence-test-token"),
            patch("pam_agent.confluence.Confluence._request", response),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            configure_confluence(self.settings, values)
        config, _ = self.settings.read()
        self.assertEqual(len(config.projects["example"].wiki_pages), 125)
        self.assertEqual(config.projects["example"].wiki_space_id, "42")
        self.assertTrue(all(a.jobs["docs"].enabled for a in config.agents.values()))
        self.assertNotIn("private-confluence-test-token", self.path.read_text())
        self.assertNotIn("private-confluence-test-token", output.getvalue())
        self.assertIn("private-confluence-test-token", self.secrets.read_text())

    def test_sprint_setup_selects_board_without_remote_mutation(self):
        config, revision = self.settings.read()
        project = config.projects["example"]
        project.planner_agent = "planner"
        project.require_sprint = True
        project.sprint_field = "customfield_123"
        self.settings.update(config, revision, save=True)
        with (
            patch("pam_agent.jira.JiraClient") as client,
            patch("builtins.input", return_value="2"),
        ):
            api = client.return_value
            api.scrum_boards.return_value = [{"id": 1, "name": "One"}, {"id": 2, "name": "Two"}]
            configure_sprints(
                self.settings, {config.agents["planner"].token_env: "test-only-token"}
            )
            self.assertEqual(api.verify_identity.call_count, 2)
            self.assertEqual(
                [call[0] for call in api.method_calls],
                ["verify_identity", "scrum_boards", "verify_identity", "active_sprints"],
            )
        self.assertEqual(self.settings.read()[0].projects["example"].sprint_board_id, 2)

    def test_sprint_scope_failure_accepts_private_replacement_and_preserves_identity(self):
        from pam_agent.jira import JiraError

        config, revision = self.settings.read()
        project = config.projects["example"]
        project.planner_agent = "planner"
        project.require_sprint = True
        project.sprint_field = "customfield_123"
        self.settings.update(config, revision, save=True)
        reference = config.agents["planner"].token_env
        values = {reference: "old-token"}
        with (
            patch("pam_agent.jira.JiraClient") as client,
            patch("getpass.getpass", return_value="new-scoped-token"),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            api = client.return_value
            api.scrum_boards.side_effect = [
                JiraError("Jira GET returned HTTP 403"),
                [{"id": 8, "name": "Project"}],
            ]
            configure_sprints(self.settings, values)
            self.assertEqual(api.verify_identity.call_count, 3)
            self.assertTrue(
                all(
                    call.args[3] == config.agents["planner"].account_id
                    for call in client.call_args_list
                )
            )
        self.assertEqual(json.loads(self.secrets.read_text())[reference], "new-scoped-token")
        self.assertEqual(self.settings.read()[0].projects["example"].sprint_board_id, 8)
        self.assertNotIn("new-scoped-token", output.getvalue())

    def test_enable_requires_api_budget_but_allows_subscription_only_jobs(self):
        from pam_agent.cli import main

        self.data.pop("budget", None)
        self.write()
        with patch.object(sys, "argv", ["pam", "--config", str(self.path), "enable"]):
            self.assertEqual(main(), 2)
        self.assertFalse(self.settings.read()[0].runtime.dispatch)
        for model in self.data["models"].values():
            model["provider"] = "codex"
            model.pop("token_env", None)
        self.write()
        with patch.object(sys, "argv", ["pam", "--config", str(self.path), "enable"]):
            self.assertEqual(main(), 0)
        self.assertTrue(self.settings.read()[0].runtime.dispatch)

    def test_service_confirms_lingering_and_application_health(self):
        responses = iter(
            [
                subprocess.CompletedProcess([], 0, stdout="no\n"),
                subprocess.CompletedProcess([], 0),
                subprocess.CompletedProcess([], 0, stdout="yes\n"),
            ]
        )

        def process(command, **kwargs):
            if command[0] == "loginctl":
                return next(responses)
            return subprocess.CompletedProcess(command, 0)

        http = MagicMock()
        http.__enter__.return_value = http
        http.get.return_value.status_code = 200
        http.get.return_value.json.return_value = {"health": {"ok": True}}
        with (
            patch.dict(os.environ, {"PAM_ADMIN_TOKEN": "a" * 36, "PAM_SCHEDULER_TOKEN": "b" * 36}),
            patch("pam_agent.manage.subprocess.run", side_effect=process) as run,
            patch("pam_agent.manage.httpx.Client", return_value=http),
            patch("pam_agent.manage.Path.home", return_value=self.root),
        ):
            service(self.settings, start=True)
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(sum(c[:2] == ["loginctl", "show-user"] for c in calls), 2)
        self.assertTrue(any(c[:3] == ["systemctl", "--user", "is-active"] for c in calls))
        self.assertIn(
            " -I -m pam_agent.cli --config ",
            (self.root / ".config/systemd/user/pam.service").read_text(),
        )
        http.get.assert_called_once()

    def test_service_rejects_missing_admin_before_starting(self):
        with (
            patch.dict(os.environ, {"PAM_ADMIN_TOKEN": ""}),
            patch("pam_agent.manage.subprocess.run") as run,
        ):
            with self.assertRaises(ValueError):
                service(self.settings, start=True)
        run.assert_not_called()


class InstallerTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("pam_installer", ROOT / "install.py")
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.temp / "installation"
        self.root.mkdir(mode=0o700)
        (self.root / "venv/bin").mkdir(parents=True)
        (self.root / "venv/bin/python").touch()
        private = self.root / "private"
        private.mkdir(mode=0o700)
        (private / "settings.yaml").write_text("runtime: {dispatch: false}")
        (private / "settings.yaml").chmod(0o600)
        self.wheel = self.temp / "pam_agent.whl"
        self.wheel.touch()

    def test_cleanup_matches_exact_known_files_preserves_edited_and_unrelated(self):
        known = self.root / "old.py"
        edited = self.root / "edited.py"
        unrelated = self.root / "notes.txt"
        for path, content in (
            (known, b"old application"),
            (edited, b"local edits"),
            (unrelated, b"personal file"),
        ):
            path.write_bytes(content)
        download = self.temp / "old-installer.sh"
        download.write_bytes(b"old installer")
        manifest = {
            "application": {
                "old.py": hashlib.sha256(known.read_bytes()).hexdigest(),
                "edited.py": hashlib.sha256(b"original").hexdigest(),
            },
            "downloads": {"old-installer.sh": hashlib.sha256(download.read_bytes()).hexdigest()},
        }
        package = self.temp / "package"
        package.mkdir()
        (package / "legacy-files.json").write_text(json.dumps(manifest))
        with (
            patch.object(self.installer, "__file__", str(package / "install.py")),
            patch.object(self.installer, "run"),
        ):
            self.installer.upgrade(self.root, self.wheel)
        self.assertFalse(known.exists())
        self.assertFalse(download.exists())
        self.assertEqual(edited.read_bytes(), b"local edits")
        self.assertEqual(unrelated.read_bytes(), b"personal file")
        self.assertTrue((self.root / "private/settings.yaml").exists())

    def test_fresh_install_uses_supplied_generic_example(self):
        fresh = self.temp / "fresh"
        with patch.object(self.installer, "run") as command:
            self.installer.upgrade(fresh, self.wheel)
        config = Config.model_validate(
            yaml.safe_load((fresh / "private/settings.yaml").read_bytes())
        )
        self.assertEqual(list(config.projects), ["example"])
        self.assertFalse(config.runtime.dispatch)
        self.assertTrue(any("init" in call.args for call in command.call_args_list))
        self.assertTrue((fresh / "pam").is_file())
        self.assertIn('venv/bin/python" -I -m pam_agent.cli', (fresh / "pam").read_text())

    def test_failed_upgrade_restores_package_settings_and_journal(self):
        package = self.root / "venv/lib/package.py"
        package.parent.mkdir()
        package.write_text("old package")
        private = self.root / "private"
        (private / "state").mkdir()
        database = private / "state/state.sqlite3"
        database.write_bytes(b"old journal")
        settings = private / "settings.yaml"
        original = settings.read_bytes()

        def failing_install(*args):
            if "install" in args:
                package.write_text("broken replacement")
                settings.write_text("changed configuration")
                database.write_bytes(b"changed journal")
                raise RuntimeError("simulated interrupted upgrade")

        with patch.object(self.installer, "run", side_effect=failing_install):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                self.installer.upgrade(self.root, self.wheel)
        self.assertEqual(package.read_text(), "old package")
        self.assertEqual(settings.read_bytes(), original)
        self.assertEqual(database.read_bytes(), b"old journal")

    def test_running_worker_blocks_package_installation(self):
        import fcntl

        with (self.root / "private/worker.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(self.installer, "run") as commands:
                with self.assertRaises(BlockingIOError):
                    self.installer.upgrade(self.root, self.wheel)
                self.assertFalse(any("install" in call.args for call in commands.call_args_list))

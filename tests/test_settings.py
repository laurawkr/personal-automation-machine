import copy
import os
import secrets
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import yaml

from pam_agent.api import create_app
from pam_agent.config import Settings
from pam_agent.controller import journal

EXAMPLE = Path(__file__).resolve().parents[1] / "pam.example.yaml"


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory).resolve() / "config.yaml"
        self.path.write_bytes(EXAMPLE.read_bytes())
        self.path.chmod(0o600)
        self.settings = Settings(self.path)
        journal(self.settings, self.settings.read()[0], initialize=True)
        admin, scheduler = secrets.token_urlsafe(), secrets.token_urlsafe()
        self.admin = {"Authorization": f"Bearer {admin}"}
        self.scheduler = {"Authorization": f"Bearer {scheduler}"}
        with patch.dict(os.environ, PAM_ADMIN_TOKEN=admin, PAM_SCHEDULER_TOKEN=scheduler):
            self.client = await self.enterAsyncContext(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=create_app(self.settings)),
                    base_url="http://testserver",
                )
            )

    async def test_admin_and_scheduler_are_separate_and_dispatch_starts_disabled(self):
        self.assertEqual((await self.client.get("/api/config")).status_code, 401)
        for path in ("/api/config", "/api/status"):
            self.assertEqual((await self.client.get(path, headers=self.scheduler)).status_code, 401)
        for path in ("/api/tick", "/api/maintain"):
            self.assertEqual(
                (await self.client.post(path, headers=self.admin, json={})).status_code, 401
            )
        tick = await self.client.post("/api/tick", headers=self.scheduler, json={})
        self.assertEqual(tick.status_code, 400)
        maintenance = await self.client.post("/api/maintain", headers=self.scheduler, json={})
        self.assertEqual(maintenance.status_code, 200)
        self.assertEqual(maintenance.json()["running"], 0)

    async def test_missing_journal_is_never_recreated_by_status_or_scheduler(self):
        path = self.path.parent / "state" / "state.sqlite3"
        path.rename(path.with_suffix(".offline"))
        status = await self.client.get("/api/status", headers=self.admin)
        self.assertEqual(status.status_code, 400)
        for endpoint in ("maintain", "tick"):
            response = await self.client.post(f"/api/{endpoint}", headers=self.scheduler, json={})
            self.assertEqual(response.status_code, 400)
        self.assertFalse(path.exists())

    async def test_job_overrides_persist_only_on_save_and_stale_edits_are_rejected(self):
        draft = (await self.client.get("/api/config", headers=self.admin)).json()
        jobs = draft["config"]["agents"]["editor"]["jobs"]
        jobs["article"]["model"] = "general"
        jobs["market-research"]["model"] = "writing"
        preview = await self.client.post("/api/validate", headers=self.admin, json=draft)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(self.path.read_bytes(), EXAMPLE.read_bytes())

        saved = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        jobs["article"]["model"] = "engineering"
        stale = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(stale.status_code, 409)
        current, revision = self.settings.read()
        self.assertEqual(revision, saved.json()["revision"])
        self.assertEqual(current.resolve("editor", "article"), "general")
        self.assertEqual(current.resolve("editor", "market-research"), "writing")

    async def test_only_the_admin_can_read_the_budget(self):
        data = yaml.safe_load(self.path.read_bytes())
        for binding in data["models"].values():
            binding["model"] = "test-model"
        data["budget"] = {
            "monthly_usd": 25,
            "pipeline_usd": 20,
            "rates": {
                "test-model": {"input_cents_per_million": 40, "output_cents_per_million": 150}
            },
        }
        self.path.write_text(yaml.safe_dump(data))
        status = await self.client.get("/api/status", headers=self.admin)
        self.assertEqual(status.json()["health"]["budget"]["available_microusd"], 20_000_000)
        maintenance = await self.client.post("/api/maintain", headers=self.scheduler, json={})
        self.assertEqual(maintenance.status_code, 200)
        self.assertNotIn("budget", maintenance.json())

    async def test_invalid_edits_and_journal_relocation_leave_configuration_unchanged(self):
        draft = (await self.client.get("/api/config", headers=self.admin)).json()
        runtime = draft["config"]["runtime"]
        for key, value, status in (("retention_days", 0, 422), ("state_dir", "fresh-state", 400)):
            with self.subTest(field=key), patch.dict(runtime, {key: value}):
                result = await self.client.post("/api/config", headers=self.admin, json=draft)
                self.assertEqual(result.status_code, status)
                self.assertEqual(self.path.read_bytes(), EXAMPLE.read_bytes())

    async def test_duplicate_yaml_keys_and_insecure_permissions_block_reads(self):
        self.path.write_bytes(b"version: 1\n" + EXAMPLE.read_bytes())
        self.assertEqual(
            (await self.client.get("/api/config", headers=self.admin)).status_code, 400
        )
        self.path.write_bytes(EXAMPLE.read_bytes())
        for path, mode in ((self.path, 0o640), (self.path.parent, 0o750)):
            with self.subTest(path=path):
                previous = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode)
                try:
                    self.assertEqual(
                        (await self.client.get("/api/config", headers=self.admin)).status_code, 400
                    )
                finally:
                    path.chmod(previous)

    async def test_admin_can_manage_agents_jobs_projects_and_permissions(self):
        draft = (await self.client.get("/api/config", headers=self.admin)).json()
        config = draft["config"]
        agent = copy.deepcopy(config["agents"]["editor"])
        agent.update(
            name="Support specialist", account_id="support-user", token_env="PAM_JIRA_SUPPORT"
        )
        agent["permissions"] = ["github.publish"]
        agent["jobs"]["analysis"] = {
            "kind": "research",
            "instructions": "Analyze supplied evidence",
            "model": "writing",
        }
        config["agents"]["support"] = agent
        project = copy.deepcopy(next(iter(config["projects"].values())))
        project.update(
            name="Another project", space="HELP", agents=["support"], planner_agent="support"
        )
        project["meeting"] = {
            "agent": "support",
            "job": "analysis",
            "title": "Support review",
            "schedule": "friday 10:30",
            "timezone": "Europe/London",
        }
        config["projects"]["help"] = project
        config["runtime"]["dispatch"] = True
        for headers in ({}, self.scheduler):
            result = await self.client.post("/api/config", headers=headers, json=draft)
            self.assertEqual(result.status_code, 401)
        result = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(result.status_code, 200, result.text)
        loaded, _ = self.settings.read()
        self.assertEqual(loaded.resolve("support", "analysis"), "writing")
        self.assertEqual(loaded.projects["help"].agents, ["support"])
        self.assertEqual(loaded.agents["support"].permissions, ["github.publish"])
        self.assertTrue(loaded.runtime.dispatch)
        self.assertEqual(loaded.projects["help"].meeting.timezone, "Europe/London")
        # Deleting an agent and its project is an ordinary authenticated config edit.
        draft = result.json()
        del draft["config"]["agents"]["support"]
        del draft["config"]["projects"]["help"]
        result = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("support", self.settings.read()[0].agents)

    async def test_invalid_relationships_and_secret_values_are_rejected(self):
        baseline = (await self.client.get("/api/config", headers=self.admin)).json()
        before = self.path.read_bytes()
        for field, value in (
            ("agents", ["missing"]),
            ("planner_agent", "missing"),
            ("meeting", {"agent": "editor", "job": "missing"}),
            ("site_url", "https://user:password@example.com"),
            ("wiki_space_id", "123"),
        ):
            draft = copy.deepcopy(baseline)
            next(iter(draft["config"]["projects"].values()))[field] = value
            with self.subTest(field=field):
                result = await self.client.post("/api/config", headers=self.admin, json=draft)
                self.assertEqual(result.status_code, 422, result.text)
                self.assertEqual(self.path.read_bytes(), before)
        draft = copy.deepcopy(baseline)
        draft["config"]["agents"]["editor"]["token_env"] = "secret-value-instead-of-reference"
        result = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(result.status_code, 422)
        self.assertNotIn("secret-value-instead-of-reference", result.text)
        self.assertEqual(self.path.read_bytes(), before)

    async def test_meeting_identity_and_schedule_are_configurable(self):
        draft = (await self.client.get("/api/config", headers=self.admin)).json()
        project = next(iter(draft["config"]["projects"].values()))
        project["meeting"] = {
            "agent": "editor",
            "job": "market-research",
            "schedule": "tuesday 08:15",
        }
        draft["config"]["agents"]["editor"]["name"] = "Morgan"
        result = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(result.status_code, 200, result.text)
        config, _ = self.settings.read()
        self.assertEqual(config.agents["editor"].name, "Morgan")
        meeting = next(iter(config.projects.values())).meeting
        self.assertEqual(meeting.agent, "editor")
        self.assertEqual(meeting.schedule, "tuesday 08:15")

    async def test_subscription_model_needs_no_api_secret_or_rate(self):
        draft = (await self.client.get("/api/config", headers=self.admin)).json()
        draft["config"]["models"]["subscription"] = {
            "provider": "codex",
            "model": "account-model",
            "codex_home": "~/.codex",
        }
        draft["config"]["agents"]["editor"]["jobs"]["article"]["model"] = "subscription"
        result = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(result.status_code, 200, result.text)
        config, _ = self.settings.read()
        self.assertIsNone(config.models["subscription"].token_env)
        self.assertEqual(config.resolve("editor", "article"), "subscription")
        draft = result.json()
        draft["config"]["models"]["subscription"]["token_env"] = "PAM_OPENAI_KEY"
        result = await self.client.post("/api/config", headers=self.admin, json=draft)
        self.assertEqual(result.status_code, 422)

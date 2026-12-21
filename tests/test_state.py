import json
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pam_agent.state import State, StateError

FIELDS = ("sample", "writer", "article", "default")


class StateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "runtime"
        self.state = State(self.root, min_free_mb=0)

    def test_private_directory_and_database(self):
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root)
        for path in (alias, alias / "nested"):
            with self.assertRaises(StateError):
                State(path)
        self.root.chmod(0o755)
        with self.assertRaises(StateError):
            self.state.claim("ticket", *FIELDS)
        self.root.chmod(0o700)
        db = self.root / "state.sqlite3"
        db.chmod(0o644)
        with self.assertRaises(StateError):
            State(self.root)
        db.unlink()
        outside = self.root.parent / "external"
        db.symlink_to(outside)
        with self.assertRaises(StateError):
            State(self.root)
        self.assertFalse(outside.exists())

    def test_single_claim_across_concurrent_workers_and_restarts(self):
        def claim(_):
            return State(self.root, min_free_mb=0).claim("one", *FIELDS, limit=8)

        with ThreadPoolExecutor(max_workers=8) as workers:
            self.assertEqual(sum(workers.map(claim, range(8))), 1)
        self.assertFalse(self.state.claim("two", *FIELDS))
        self.state.finish("one", "uncertain")
        self.assertFalse(claim(0))
        self.assertTrue(self.state.claim("two", *FIELDS))
        with self.assertRaises(StateError):
            self.state.finish("one", "succeeded")
        self.assertFalse(self.state.health()["ok"])

    def test_budget_is_shared_across_projects_and_jobs_but_resets_at_utc_midnight(self):
        with patch("pam_agent.state.time.time", return_value=86399):
            self.assertTrue(self.state.claim("one", *FIELDS, daily_limit=1))
            self.state.finish("one", "failed")
            for job in ("approval", "publish"):
                self.assertTrue(
                    self.state.claim(job, "sample", "writer", job, "local", daily_limit=1)
                )
                self.state.finish(job, "succeeded")
            self.assertFalse(
                self.state.claim("two", "other", "writer", "research", "small", daily_limit=1)
            )
            self.assertFalse(self.state.completed("two"))
        with patch("pam_agent.state.time.time", return_value=86400):
            self.assertTrue(self.state.claim("two", *FIELDS, daily_limit=1))

    def test_proposals_expire_without_replaying_work(self):
        with self.assertRaises(StateError):
            self.state.save_proposal("one", "draft")
        self.state.claim("one", *FIELDS)
        self.state.save_proposal("one", "draft")
        self.state.save_proposal("one", "draft")
        with self.assertRaises(StateError):
            self.state.save_proposal("one", "changed")
        self.state.finish("one", "review")
        self.assertNotIn("draft", json.dumps(self.state.recent()))
        self.assertEqual(self.state.proposal("one"), "draft")
        with patch("pam_agent.state.time.time", return_value=time.time() + 15 * 86400):
            self.assertEqual(self.state.maintain()["history_removed"], 1)
        self.assertIsNone(self.state.proposal("one"))
        self.assertTrue(self.state.completed("one"))
        self.assertFalse(self.state.claim("one", *FIELDS))

    def test_storage_limits_fail_closed(self):
        with self.assertRaises(StateError):
            State(self.root, min_free_mb=10**12).claim("one", *FIELDS)
        self.state.claim("one", *FIELDS)
        with self.assertRaises(StateError):
            self.state.save_proposal("one", "é" * 262145)
        with patch("pam_agent.state._TOTAL_PROPOSAL_BYTES", 3), self.assertRaises(StateError):
            self.state.save_proposal("one", "draft")
        self.state.finish("one", "blocked")
        with patch("pam_agent.state._MAX_CLAIMS", 1), self.assertRaises(StateError):
            self.state.claim("two", *FIELDS)

    def test_stale_job_with_dead_worker_is_held(self):
        self.state.claim("ticket", *FIELDS)
        with (
            patch("pam_agent.state.time.time", return_value=time.time() + 86400),
            patch("pam_agent.state._alive", return_value=False),
        ):
            report = self.state.maintain()
        self.assertEqual(report["uncertain"], 1)
        self.assertFalse(self.state.claim("ticket", *FIELDS))

    def test_unrelated_database_is_preserved(self):
        path = self.root / "state.sqlite3"
        path.unlink()
        path.touch(mode=0o600)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("CREATE TABLE runs (note TEXT); INSERT INTO runs VALUES ('preserve');")
        before = path.read_bytes()
        with self.assertRaises(StateError):
            State(self.root)
        with self.assertRaises(StateError):
            self.state.maintain()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [path])

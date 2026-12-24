import json
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pam_agent.config import Budget
from pam_agent.state import BudgetExceeded, State, StateError

FIELDS = ("sample", "writer", "article", "default")
BUDGET = Budget(
    monthly_usd=10,
    other_usd=7,
    pipeline_usd=1,
    rates={"default": {"input_cents_per_million": 35, "output_cents_per_million": 170}},
)


class StateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "runtime"
        self.state = State(self.root, min_free_mb=0, initialize=True)

    def test_only_explicit_initialization_creates_a_journal(self):
        missing = self.root.parent / "missing"
        with self.assertRaisesRegex(StateError, "pam init"):
            State(missing)
        with patch("pam_agent.state.sqlite3.sqlite_version_info", (3, 34, 1)):
            with self.assertRaisesRegex(StateError, "SQLite"):
                State(missing, initialize=True)
        self.assertFalse(missing.exists())
        (self.root / "state.sqlite3").rename(self.root / "offline")
        with self.assertRaisesRegex(StateError, "Restore"):
            State(self.root, budget=BUDGET)
        with self.assertRaisesRegex(StateError, "Restore"):
            self.state.health()
        self.assertFalse((self.root / "state.sqlite3").exists())

    def test_initializing_existing_journal_preserves_claims_and_reservations(self):
        metered = State(self.root, budget=BUDGET, min_free_mb=0)
        self.assertTrue(metered.claim("job", *FIELDS, reserve_microusd=42))
        path = self.root / "state.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA user_version=0")
        with self.assertRaisesRegex(StateError, "pam init"):
            State(self.root)
        for _ in range(2):
            upgraded = State(self.root, budget=BUDGET, initialize=True)
            self.assertTrue(upgraded.completed("job"))
            self.assertEqual(upgraded.available_microusd(), 999_958)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE charges")
        for initialize in (True, False):
            with self.assertRaisesRegex(StateError, "incomplete"):
                State(self.root, budget=BUDGET, initialize=initialize)

    def test_legacy_unmetered_journal_requires_explicit_upgrade(self):
        self.state.claim("job", *FIELDS)
        with closing(sqlite3.connect(self.root / "state.sqlite3")) as db, db:
            db.executescript("PRAGMA user_version=0; DROP TABLE charges;")
        with self.assertRaisesRegex(StateError, "legacy ledger"):
            State(self.root, initialize=True, budget=BUDGET)
        self.assertTrue(State(self.root, initialize=True).completed("job"))
        self.assertTrue(State(self.root).completed("job"))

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

    def test_parallel_workers_cannot_reserve_the_same_balance(self):
        def claim(key):
            state = State(self.root, min_free_mb=0, budget=BUDGET)
            try:
                return state.claim(
                    key, key, key, "article", "default", limit=8, reserve_microusd=600_000
                )
            except BudgetExceeded:
                return False

        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(sum(workers.map(claim, ["a", "b", "c", "d"])), 1)
        state = State(self.root, min_free_mb=0, budget=BUDGET)
        self.assertEqual(state.available_microusd(), 400_000)
        self.assertEqual(state.health()["claims"], 1)

    def test_monthly_ledger_survives_cleanup_and_resets_at_utc_boundary(self):
        state = State(self.root, min_free_mb=0, budget=BUDGET, retention_days=1)
        with patch("pam_agent.state.time.time", return_value=0):
            with self.assertRaises(BudgetExceeded):
                state.claim("retry", *FIELDS, daily_limit=1, reserve_microusd=1_000_001)
            self.assertTrue(
                state.claim("retry", *FIELDS, daily_limit=1, reserve_microusd=1_000_000)
            )
            state.settle("retry", 123)
            with self.assertRaises(StateError):
                state.settle("retry", 0)
            state.finish("retry", "review")
            self.assertTrue(state.claim("lost", *FIELDS, reserve_microusd=999_877))
            state.finish("lost", "failed")
            self.assertTrue(state.claim("local", "sample", "writer", "publish", "local"))
            state.finish("local", "succeeded")
        with patch("pam_agent.state.time.time", return_value=31 * 86400 - 1):
            status = state.maintain()
            self.assertEqual(status["history_removed"], 3)
            balance = status["budget"]
            self.assertEqual(balance["spent_microusd"], 123)
            self.assertEqual(balance["reserved_microusd"], 999_877)
            self.assertEqual(balance["available_microusd"], 0)
            self.assertEqual(balance["buffer_usd"], 2)
        with patch("pam_agent.state.time.time", return_value=31 * 86400):
            self.assertEqual(state.available_microusd(), 1_000_000)
            state.settle("lost", 10)
            self.assertEqual(state.available_microusd(), 1_000_000)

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

    def test_overrun_is_recorded_even_when_settlement_raises(self):
        state = State(self.root, min_free_mb=0, budget=BUDGET)
        with self.assertRaises(StateError):
            state.claim("ticket", *FIELDS)
        self.assertTrue(state.claim("ticket", *FIELDS, reserve_microusd=12))
        with self.assertRaises(StateError):
            state.settle("ticket", 13)
        self.assertFalse(state.health()["ok"])
        self.assertEqual(state.available_microusd(), 999_987)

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
        for initialize in (True, False):
            with self.assertRaises(StateError):
                State(self.root, initialize=initialize)
        with self.assertRaises(StateError):
            self.state.maintain()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [path])

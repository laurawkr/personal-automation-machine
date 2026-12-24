"""Single-host job journal with bounded proposal storage."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .config import Budget

_STALE = 6 * 3600
_MAX_CLAIMS = 250_000
_MAX_HISTORY = 2_000
_APPLICATION_ID = int.from_bytes(b"PAM1", "big")
_SCHEMA_VERSION = 2
_MISSING = "Missing PAM journal. Restore existing state or run pam init for a new installation."
_LEDGER = """
    CREATE TABLE charges (
        key TEXT PRIMARY KEY, month TEXT NOT NULL, reserved INTEGER NOT NULL, billed INTEGER
    ) WITHOUT ROWID
"""
_PROPOSAL_BYTES = 512 * 1024
_TOTAL_PROPOSAL_BYTES = 32 * 1024 * 1024
_TERMINAL = {"succeeded", "failed", "blocked", "review", "uncertain"}


class StateError(RuntimeError):
    pass


class BudgetExceeded(StateError):
    pass


def _month(timestamp: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(timestamp))


def _private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    valid = (
        stat.S_ISDIR(info.st_mode)
        if directory
        else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    )
    if not valid or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise StateError("State requires an owner-only directory and private, single-link files.")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


class State:
    def __init__(
        self,
        root: Path,
        *,
        retention_days: int = 14,
        min_free_mb: int = 512,
        budget: Budget | None = None,
        initialize: bool = False,
    ):
        if sqlite3.sqlite_version_info < (3, 35, 0):
            raise StateError("PAM requires SQLite 3.35 or later.")
        if retention_days < 1 or min_free_mb < 0:
            raise ValueError("Invalid retention or free-space threshold.")
        self.root = Path(root).absolute()
        self.retention_days = retention_days
        self.min_free_mb = min_free_mb
        self.budget = budget
        if self.root.resolve() != self.root:
            raise StateError("State path must not traverse links or parent references.")
        self._path = self.root / "state.sqlite3"
        if initialize:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            _private(self.root, directory=True)
        except FileNotFoundError:
            raise StateError(_MISSING) from None
        lock = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if initialize else fcntl.LOCK_SH)
            if initialize and not (self._path.exists() or self._path.is_symlink()):
                self._create()
            else:
                with self._db(write=initialize) as db:
                    self._check_schema(db, initialize)
        finally:
            os.close(lock)

    def _check_schema(self, db: sqlite3.Connection, initialize: bool) -> None:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if not {"claims", "usage", "runs", "proposals"} <= tables:
            raise StateError("Incomplete PAM journal. Restore the database from backup.")
        if version == 0 and initialize:
            # Older installations created the ledger only when metering was enabled.
            if "charges" not in tables:
                if self.budget and db.execute("SELECT 1 FROM claims LIMIT 1").fetchone():
                    raise StateError("Missing legacy ledger. Reconcile spending before upgrading.")
                db.execute(_LEDGER)
            db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            db.execute(
                "CREATE TABLE IF NOT EXISTS records (key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
        elif version == 1 and initialize:
            db.execute(
                "CREATE TABLE IF NOT EXISTS records (key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        elif version in (0, 1):
            raise StateError("Run pam init to upgrade the existing journal.")
        elif version != _SCHEMA_VERSION or not {"charges", "records"} <= tables:
            raise StateError("Incompatible or incomplete PAM journal. Verify the database.")

    def _create(self) -> None:
        if any(p.exists() or p.is_symlink() for p in self._sidecars()):
            raise StateError("Unexpected state database sidecar.")
        self._path.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.executescript(f"""
                BEGIN IMMEDIATE;
                PRAGMA application_id={_APPLICATION_ID};
                PRAGMA user_version={_SCHEMA_VERSION};
                {_LEDGER};
                CREATE TABLE records (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE claims (digest BLOB PRIMARY KEY) WITHOUT ROWID;
                CREATE TABLE usage (
                    day INTEGER, agent TEXT, calls INTEGER, PRIMARY KEY (day, agent)
                ) WITHOUT ROWID;
                CREATE TABLE runs (
                    key TEXT PRIMARY KEY, project TEXT, agent TEXT, job TEXT, model TEXT,
                    status TEXT, detail TEXT, started INTEGER, finished INTEGER, pid INTEGER
                );
                CREATE INDEX run_status ON runs(status, started);
                CREATE TABLE proposals (
                    key TEXT PRIMARY KEY REFERENCES runs(key) ON DELETE CASCADE,
                    payload TEXT NOT NULL, size INTEGER NOT NULL
                );
                COMMIT;
            """)

    def _sidecars(self) -> Iterator[Path]:
        for suffix in ("-journal", "-shm", "-wal"):
            yield self._path.with_name(self._path.name + suffix)

    @staticmethod
    def _verify(db: sqlite3.Connection) -> None:
        try:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
        except sqlite3.DatabaseError:
            raise StateError("Could not identify the PAM state database.") from None
        if app_id != _APPLICATION_ID:
            raise StateError("Refusing to use a database without the PAM application ID.")

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            _private(self.root, directory=True)
            _private(self._path, directory=False)
        except FileNotFoundError:
            raise StateError(_MISSING) from None
        for sidecar in self._sidecars():
            try:
                _private(sidecar, directory=False)
            except FileNotFoundError:
                pass
        uri = self._path.as_uri() + "?mode=ro"
        if write:
            # Verify ownership before a read-write connection can recover a rollback journal.
            with closing(sqlite3.connect(uri, uri=True, timeout=10)) as reader:
                self._verify(reader)
            uri = self._path.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db, db:
            self._verify(db)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _free_mb(self) -> int:
        return shutil.disk_usage(self.root).free // (1024 * 1024)

    def _check_space(self) -> None:
        if self._free_mb() < self.min_free_mb:
            raise StateError("Insufficient free space for new work.")

    def completed(self, key: str) -> bool:
        """True for any existing claim, including running and ambiguous outcomes."""
        with self._db() as db:
            digest = hashlib.sha256(key.encode()).digest()
            return (
                db.execute("SELECT 1 FROM claims WHERE digest=?", (digest,)).fetchone() is not None
            )

    def _balance(self, db: sqlite3.Connection, month: str) -> dict:
        budget = self.budget
        if budget is None:
            raise StateError("Monthly budget not configured.")
        spent, held, overruns = db.execute(
            "SELECT coalesce(sum(billed), 0), "
            "coalesce(sum(reserved) FILTER (WHERE billed IS NULL), 0), "
            "count(*) FILTER (WHERE billed > reserved) "
            "FROM charges WHERE month=?",
            (month,),
        ).fetchone()
        return {
            "month": month,
            "monthly_usd": budget.monthly_usd,
            "other_usd": budget.other_usd,
            "pipeline_usd": budget.pipeline_usd,
            "buffer_usd": budget.monthly_usd - budget.other_usd - budget.pipeline_usd,
            "spent_microusd": spent,
            "reserved_microusd": held,
            "overruns": overruns,
            "available_microusd": max(0, budget.pipeline_usd * 1_000_000 - spent - held),
        }

    def available_microusd(self) -> int:
        with self._db() as db:
            return self._balance(db, _month(time.time()))["available_microusd"]

    def can_prepare(self, agent: str, *, limit: int, daily_limit: int) -> bool:
        """Skip source reads and token counting when a local limit already blocks work."""
        self._check_space()
        with self._db() as db:
            if db.execute("SELECT count(*) FROM claims").fetchone()[0] >= _MAX_CLAIMS:
                raise StateError("Claim history at capacity. Pause intake for review.")
            active = db.execute("SELECT count(*) FROM runs WHERE status='running'").fetchone()[0]
            today = db.execute(
                "SELECT calls FROM usage WHERE day=? AND agent=?",
                (int(time.time()) // 86400, agent),
            ).fetchone()
            return active < limit and (today is None or today[0] < daily_limit)

    def settle(self, key: str, cost_microusd: int) -> None:
        if type(cost_microusd) is not int or cost_microusd < 0:
            raise ValueError("Invalid usage cost.")
        with self._db(write=True) as db:
            result = db.execute(
                "UPDATE charges SET billed=? WHERE key=? AND billed IS NULL RETURNING reserved",
                (cost_microusd, key),
            ).fetchone()
            if result is None:
                raise StateError("No outstanding reservation for this job.")
        if cost_microusd > result[0]:
            raise StateError("Reported usage exceeded the reservation. Check pricing and limits.")

    def claim(
        self,
        key: str,
        project: str,
        agent: str,
        job: str,
        model: str,
        *,
        limit: int = 1,
        daily_limit: int = 20,
        reserve_microusd: int | None = None,
        subscription: bool = False,
    ) -> bool:
        fields = (key, project, agent, job, model)
        if (
            limit < 1
            or daily_limit < 1
            or any(not v or len(v) > 512 or not v.isprintable() for v in fields)
        ):
            raise ValueError("Invalid job metadata or concurrency limit.")
        digest = hashlib.sha256(key.encode()).digest()
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM claims WHERE digest=?", (digest,)).fetchone():
                return False
            if (
                db.execute("SELECT count(*) FROM runs WHERE status='running'").fetchone()[0]
                >= limit
            ):
                return False
            self._check_space()
            # Deleting old claims could silently replay a ticket after history expires.
            if db.execute("SELECT count(*) FROM claims").fetchone()[0] >= _MAX_CLAIMS:
                raise StateError("Claim history at capacity. Pause intake for review.")
            now = int(time.time())
            if job not in {"approval", "publish"}:
                counted = db.execute(
                    "INSERT INTO usage VALUES (?, ?, 1) ON CONFLICT(day, agent) "
                    "DO UPDATE SET calls=calls+1 WHERE calls < ?",
                    (now // 86400, agent, daily_limit),
                )
                if not counted.rowcount:
                    return False
                if self.budget and not subscription:
                    if type(reserve_microusd) is not int or reserve_microusd <= 0:
                        raise StateError("Generation requires a cost reservation.")
                    month = _month(now)
                    if reserve_microusd > self._balance(db, month)["available_microusd"]:
                        # Roll back the daily counter too, so a deferred job can run later.
                        raise BudgetExceeded("Insufficient monthly budget.")
                    db.execute(
                        "INSERT INTO charges (key, month, reserved) VALUES (?, ?, ?)",
                        (key, month, reserve_microusd),
                    )
            db.execute("INSERT INTO claims VALUES (?)", (digest,))
            db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, 'running', '', ?, NULL, ?)",
                (*fields, now, os.getpid()),
            )
        return True

    def save_proposal(self, key: str, payload: str) -> None:
        size = len(payload.encode())
        if not 0 < size <= _PROPOSAL_BYTES:
            raise StateError("Proposal must be nonempty and at most 512 KiB.")
        with self._db(write=True) as db:
            if not db.execute(
                "SELECT 1 FROM runs WHERE key=? AND status='running'", (key,)
            ).fetchone():
                raise StateError("No active claim for this proposal.")
            previous = db.execute("SELECT payload FROM proposals WHERE key=?", (key,)).fetchone()
            if previous:
                if previous[0] != payload:
                    raise StateError("A saved proposal cannot be replaced.")
                return
            used = db.execute("SELECT coalesce(sum(size), 0) FROM proposals").fetchone()[0]
            if used + size > _TOTAL_PROPOSAL_BYTES:
                raise StateError("Proposal storage at capacity.")
            self._check_space()
            db.execute("INSERT INTO proposals VALUES (?, ?, ?)", (key, payload, size))

    def proposal(self, key: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT payload FROM proposals WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def get_record(self, key: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT payload FROM records WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def set_record(self, key: str, value: dict) -> None:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if len(key) > 160 or len(payload.encode()) > _PROPOSAL_BYTES:
            raise StateError("Record exceeds limits")
        with self._db(write=True) as db:
            total = db.execute("SELECT coalesce(sum(length(payload)), 0) FROM records").fetchone()[
                0
            ]
            if total + len(payload.encode()) > _TOTAL_PROPOSAL_BYTES:
                raise StateError("Record capacity exceeded")
            db.execute(
                "INSERT INTO records VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
                (key, payload),
            )

    def finish(self, key: str, status: str, *, detail: str = "") -> None:
        if status not in _TERMINAL or len(detail) > 512 or not detail.isprintable():
            raise ValueError("Invalid completion status or detail.")
        with self._db(write=True) as db:
            updated = db.execute(
                "UPDATE runs SET status=?, detail=?, finished=? WHERE key=? AND status='running'",
                (status, detail, int(time.time()), key),
            )
            if not updated.rowcount:
                raise StateError("No active claim for this key.")

    def recent(self, limit: int = 20) -> list[dict]:
        if not 1 <= limit <= 200:
            raise ValueError("History limit must be between 1 and 200.")
        with self._db() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT key, project, agent, job, model, status, detail, started, finished "
                    "FROM runs ORDER BY rowid DESC LIMIT ?",
                    (limit,),
                )
            ]

    def health(self) -> dict:
        with self._db() as db:
            running, stale = db.execute(
                "SELECT count(*), count(*) FILTER (WHERE started <= ?) FROM runs WHERE status='running'",
                (int(time.time()) - _STALE,),
            ).fetchone()
            uncertain = db.execute("SELECT count(*) FROM runs WHERE status='uncertain'").fetchone()[
                0
            ]
            claims = db.execute("SELECT count(*) FROM claims").fetchone()[0]
            used = db.execute("SELECT coalesce(sum(size), 0) FROM proposals").fetchone()[0]
            healthy = db.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
            balance = self._balance(db, _month(time.time())) if self.budget else None
        free = self._free_mb()
        return {
            **({"budget": balance} if balance else {}),
            "ok": healthy
            and not (stale or uncertain)
            and not (balance and balance["overruns"])
            and free >= self.min_free_mb
            and claims < _MAX_CLAIMS
            and used <= _TOTAL_PROPOSAL_BYTES - _PROPOSAL_BYTES,
            "free_mb": free,
            "running": running,
            "stale": stale,
            "uncertain": uncertain,
            "claims": claims,
            "claim_capacity": _MAX_CLAIMS,
            "proposal_bytes": used,
            "proposal_capacity": _TOTAL_PROPOSAL_BYTES,
            "sqlite_ok": healthy,
        }

    def maintain(self) -> dict:
        now = int(time.time())
        with self._db(write=True) as db:
            if self.budget:
                db.execute("DELETE FROM charges WHERE month < ?", (_month(now - 62 * 86400),))
            db.execute("DELETE FROM usage WHERE day < ?", (now // 86400 - self.retention_days,))
            old = db.execute(
                "SELECT key, pid FROM runs WHERE status='running' AND started <= ?", (now - _STALE,)
            ).fetchall()
            for row in old:
                if not _alive(row["pid"]):
                    db.execute(
                        "UPDATE runs SET status='uncertain', finished=? WHERE key=?",
                        (now, row["key"]),
                    )
            pruned = db.execute(
                "DELETE FROM runs WHERE finished < ? OR rowid IN "
                "(SELECT rowid FROM runs WHERE finished IS NOT NULL "
                "ORDER BY finished DESC, rowid DESC LIMIT -1 OFFSET ?)",
                (now - 86400 * self.retention_days, _MAX_HISTORY),
            ).rowcount
        return {**self.health(), "history_removed": pruned}

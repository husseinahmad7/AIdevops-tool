import contextlib
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

from .errors import require
from .models import Plan
from .util import canonical, digest, utcnow


class State:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / "state.sqlite"
        with self.connection() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
                INSERT OR IGNORE INTO meta VALUES ('generation', 0);
                CREATE TABLE IF NOT EXISTS plans (hash TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS approvals (
                    plan TEXT PRIMARY KEY, principal TEXT NOT NULL, expires REAL NOT NULL,
                    policy TEXT NOT NULL, consumed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL, principal TEXT NOT NULL,
                    plan TEXT NOT NULL, status TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 0,
                    cancel INTEGER NOT NULL DEFAULT 0, context TEXT NOT NULL DEFAULT '{}',
                    action_outcome TEXT, recovery_outcome TEXT, reason TEXT,
                    created TEXT NOT NULL, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT,
                    kind TEXT NOT NULL, data TEXT NOT NULL, at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS stacks (
                    name TEXT PRIMARY KEY, release TEXT NOT NULL, generation INTEGER NOT NULL,
                    definition TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS backups (
                    snapshot TEXT PRIMARY KEY, stack TEXT NOT NULL, operation TEXT NOT NULL,
                    metadata TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS backup_verifications (
                    snapshot TEXT PRIMARY KEY REFERENCES backups(snapshot) ON DELETE CASCADE,
                    operation TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS stable_contracts (name TEXT PRIMARY KEY, definition TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS release_refs (release TEXT PRIMARY KEY, at REAL NOT NULL);
            """
            )
        os.chmod(self.path, 0o600)

    @contextlib.contextmanager
    def connection(self, *, transaction=False):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if transaction:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def generation(self):
        with self.connection() as db:
            return db.execute(
                "SELECT value FROM meta WHERE key='generation'"
            ).fetchone()[0]

    def plan(self, plan: Plan):
        value = plan.model_dump(mode="json")
        key = digest(value)
        with self.connection() as db:
            db.execute(
                "INSERT OR IGNORE INTO plans VALUES (?, ?)",
                (key, canonical(value).decode()),
            )
        return key

    def get_plan(self, key):
        with self.connection() as db:
            row = db.execute("SELECT data FROM plans WHERE hash=?", (key,)).fetchone()
        require(row is not None, "plan_missing", "Plan does not exist on this host")
        value = json.loads(row[0])
        require(digest(value) == key, "plan_drift", "Canonical plan changed")
        return Plan.model_validate(value)

    def authorize(self, key, principal, policy, seconds):
        plan = self.get_plan(key)
        require(
            plan.policy_digest == policy,
            "stale_policy",
            "Plan policy changed; create a new plan",
        )
        with self.connection(transaction=True) as db:
            current = db.execute(
                "SELECT consumed FROM approvals WHERE plan=?", (key,)
            ).fetchone()
            require(
                current is None or not current[0],
                "approval_consumed",
                "Approval already admitted an operation",
            )
            db.execute(
                "INSERT OR REPLACE INTO approvals VALUES (?, ?, ?, ?, 0)",
                (key, principal, time.time() + seconds, policy),
            )
            self._event(db, None, "authorized", {"plan": key, "principal": principal})

    def admit(self, key, request_id, principal, policy):
        plan = self.get_plan(key)
        with self.connection(transaction=True) as db:
            request_key = principal + ":" + request_id
            previous = db.execute(
                "SELECT id, plan FROM operations WHERE request_key=?", (request_key,)
            ).fetchone()
            if previous:
                require(
                    previous["plan"] == key,
                    "request_reused",
                    "Request ID belongs to a different plan",
                )
                return previous["id"]
            approval = db.execute(
                "SELECT * FROM approvals WHERE plan=?", (key,)
            ).fetchone()
            require(
                approval is not None
                and not approval["consumed"]
                and approval["expires"] >= time.time()
                and approval["policy"] == policy == plan.policy_digest,
                "authorization",
                "An unexpired host-owned approval is required",
            )
            require(
                db.execute(
                    "SELECT 1 FROM operations WHERE status IN ('queued','running','verifying','needs_attention')"
                ).fetchone()
                is None,
                "host_busy",
                "Host has an outstanding operation; inspect or reconcile it first",
            )
            generation = db.execute(
                "SELECT value FROM meta WHERE key='generation'"
            ).fetchone()[0]
            require(
                generation == plan.expected_generation,
                "stale_generation",
                "Host changed; create a new plan",
            )
            operation = uuid.uuid4().hex
            now = utcnow()
            db.execute("UPDATE meta SET value=value+1 WHERE key='generation'")
            db.execute("UPDATE approvals SET consumed=1 WHERE plan=?", (key,))
            db.execute(
                "INSERT INTO operations(id,request_key,principal,plan,status,created,updated) VALUES(?,?,?,?,?,?,?)",
                (operation, request_key, principal, key, "queued", now, now),
            )
            self._event(
                db, operation, "admitted", {"plan": key, "generation": generation + 1}
            )
            return operation

    @staticmethod
    def _event(db, operation, kind, data):
        db.execute(
            "INSERT INTO events(operation,kind,data,at) VALUES(?,?,?,?)",
            (operation, kind, canonical(data).decode(), utcnow()),
        )

    def event(self, operation, kind, data):
        with self.connection() as db:
            self._event(db, operation, kind, data)

    def operation(self, key):
        with self.connection() as db:
            row = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
        require(row is not None, "operation_missing", "Operation does not exist")
        result = dict(row)
        result["context"] = json.loads(result["context"])
        return result

    def update(self, key, **changes):
        require(
            set(changes)
            <= {
                "status",
                "step",
                "context",
                "action_outcome",
                "recovery_outcome",
                "reason",
                "cancel",
            },
            "journal",
            "Invalid journal update",
        )
        if "context" in changes:
            changes["context"] = canonical(changes["context"]).decode()
        changes["updated"] = utcnow()
        with self.connection() as db:
            db.execute(
                "UPDATE operations SET "
                + ",".join(k + "=?" for k in changes)
                + " WHERE id=?",
                (*changes.values(), key),
            )

    def outstanding(self):
        with self.connection() as db:
            rows = db.execute(
                "SELECT id FROM operations WHERE status IN ('queued','running','verifying') ORDER BY created"
            ).fetchall()
        return [r[0] for r in rows]

    @staticmethod
    def _stack(row):
        if row:
            result = dict(row)
            result["definition"] = json.loads(result["definition"])
            return result
        return None

    def stack(self, name):
        with self.connection() as db:
            return self._stack(
                db.execute("SELECT * FROM stacks WHERE name=?", (name,)).fetchone()
            )

    def stacks(self):
        with self.connection() as db:
            return [self._stack(row) for row in db.execute("SELECT * FROM stacks")]

    def set_stack(self, name, release, definition):
        with self.connection() as db:
            generation = db.execute(
                "SELECT value FROM meta WHERE key='generation'"
            ).fetchone()[0]
            db.execute(
                "INSERT OR REPLACE INTO stacks VALUES(?,?,?,?)",
                (name, release, generation, canonical(definition).decode()),
            )
            for key in {release, definition.get("previous_release")} - {None}:
                db.execute(
                    "INSERT OR REPLACE INTO release_refs VALUES(?,?)",
                    (key, time.time()),
                )

    def release_references(self):
        with self.connection() as db:
            return dict(db.execute("SELECT release,at FROM release_refs").fetchall())

    def stable_contract(self, name, definition=None):
        with self.connection(transaction=True) as db:
            row = db.execute(
                "SELECT definition FROM stable_contracts WHERE name=?", (name,)
            ).fetchone()
            if definition is not None:
                require(
                    row is None or json.loads(row[0]) == definition,
                    "stable_change",
                    "Stable resource definition changed",
                )
                db.execute(
                    "INSERT OR IGNORE INTO stable_contracts VALUES(?,?)",
                    (name, canonical(definition).decode()),
                )
            return json.loads(row[0]) if row else None

    def backup(self, destination):
        with self.connection() as source:
            target = sqlite3.connect(destination)
            try:
                source.backup(target)
            finally:
                target.close()

    def backup_record(self, snapshot, stack, operation, metadata, verified=False):
        with self.connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO backups VALUES(?,?,?,?,?)",
                (
                    snapshot,
                    stack,
                    operation,
                    canonical(metadata).decode(),
                    int(verified),
                ),
            )

    def mark_verified(self, plan, operation):
        # Keep the original backup operation and metadata. Verification is a
        # separate receipt and does not imply that the live database was switched.
        with self.connection(transaction=True) as db:
            if db.execute(
                "SELECT 1 FROM backup_verifications WHERE snapshot=? AND operation=?",
                (plan.snapshot, operation),
            ).fetchone():
                return
            if plan.action == "rehearse":
                require(
                    not db.execute(
                        "SELECT cancel FROM operations WHERE id=?", (operation,)
                    ).fetchone()["cancel"],
                    "cancelled",
                    "Rehearsal cancelled before recording verification",
                )
            row = db.execute(
                "SELECT metadata FROM backups WHERE snapshot=? AND stack=?",
                (plan.snapshot, plan.stack),
            ).fetchone()
            require(
                row is not None
                and json.loads(row["metadata"])
                == plan.recovery_details["snapshot_metadata"],
                "backup_identity",
                "Snapshot ledger changed since planning",
            )
            db.execute(
                "UPDATE backups SET verified=1 WHERE snapshot=?", (plan.snapshot,)
            )
            db.execute(
                "INSERT OR REPLACE INTO backup_verifications VALUES(?,?,?,?)",
                (plan.snapshot, operation, plan.action, utcnow()),
            )
            self._event(
                db,
                operation,
                "isolated_restore_verified",
                {
                    "snapshot": plan.snapshot,
                    "action": plan.action,
                },
            )

    def backups(self, stack):
        with self.connection() as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT b.*, v.operation AS verification_operation,
                        v.action AS verification_action, v.at AS verified_at
                        FROM backups b LEFT JOIN backup_verifications v
                        ON b.snapshot=v.snapshot WHERE b.stack=?""",
                    (stack,),
                ).fetchall()
            ]

    def completed_jobs(self, release):
        result = set()
        with self.connection() as db:
            rows = db.execute(
                "SELECT operations.context, plans.data FROM operations JOIN plans ON operations.plan=plans.hash"
            ).fetchall()
        for row in rows:
            if json.loads(row["data"])["release"] == release:
                result.update(
                    name
                    for name, status in json.loads(row["context"])
                    .get("jobs", {})
                    .items()
                    if status == "succeeded"
                )
        return result

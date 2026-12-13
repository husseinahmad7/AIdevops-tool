import base64
import json
import os
import shutil
import time
import uuid
from pathlib import Path

from .artifacts import Store
from .errors import require
from .executor import Executor, host_lock
from .models import Release, Request
from .planner import Planner, validate_release
from .policy import Policy, Secrets
from .recovery import PostgresRecovery
from .runtime import Docker, GENERATION, ROLE, SERVICE
from .state import State
from .util import (
    atomic_write,
    canonical,
    file_hash,
    safe_hash,
    safe_id,
    safe_name,
    utcnow,
)


class HostService:
    def __init__(
        self, root: Path, policy_path: Path, *, runtime=None, trusted_test=False
    ):
        self.root, self.policy_path, self.trusted_test = root, policy_path, trusted_test
        self.state = State(root)
        if not trusted_test:
            require(
                not root.is_symlink()
                and root.stat().st_uid == 0
                and root.stat().st_mode & 0o077 == 0,
                "state_permissions",
                "Runner state must be root-owned and private",
            )
        self.store = Store(root / "artifacts")
        self.secrets = Secrets(root)
        self.policy = Policy(policy_path, trusted_test=trusted_test)
        self.runtime = runtime or Docker(root, self.store, self.secrets)
        self.planner = Planner(
            self.state, self.store, self.secrets, self.policy, self.runtime
        )

    def refresh_policy(self):
        self.policy = Policy(self.policy_path, trusted_test=self.trusted_test)
        self.planner.policy = self.policy

    def executor(self):
        self.refresh_policy()
        recovery = PostgresRecovery(
            self.state, self.store, self.secrets, self.policy, self.runtime
        )
        return Executor(
            self.state, self.store, self.secrets, self.policy, self.runtime, recovery
        )

    def _scope(self, principal, capability, stack):
        safe_name(stack)
        self.policy.allow(principal, capability, stack)

    def handle(self, principal, raw):
        self.refresh_policy()
        request = Request.model_validate(raw)
        method, p = request.method, request.params
        parameters = {
            "doctor": set(),
            "inspect": {"stack"},
            "verify": {"stack"},
            "plan": {"action", "release", "snapshot"},
            "approve": {"plan_hash"},
            "apply": {"plan_hash"},
            "status": {"operation"},
            "logs": {"stack", "service", "tail"},
            "cancel": {"operation"},
            "resume": {"operation"},
            "acknowledge": {"operation", "reason", "observed_fingerprint"},
            "secret_put": {"name", "value", "stack"},
            "backups": {"stack"},
            "upload_start": {"stack", "digest", "size"},
            "upload_chunk": {"upload", "offset", "data"},
            "upload_finish": {"upload"},
            "seal": {"release"},
        }
        require(
            method in parameters and set(p) <= parameters[method],
            "request",
            "Unknown method or request parameters",
        )
        if method == "doctor":
            self.policy.allow(principal, "read")
            server = self.runtime.commands.json(
                ["docker", "version", "--format", "{{json .Server}}"]
            )
            real = any(c.get("Name") == "Engine" for c in server.get("Components", []))
            return {
                "version": 1,
                "host_id": self.policy.value.host_id,
                "capabilities": self.policy.value.principals[principal].capabilities,
                "docker_engine": real,
                "platform": {"os": server.get("Os"), "arch": server.get("Arch")},
                "generation": self.state.generation(),
                "observed_at": utcnow(),
            }
        if method == "secret_put":
            self._scope(principal, "admin", p["stack"])
            return {
                "reference": self.secrets.put(p["name"], p["value"], stack=p["stack"])
            }
        if method == "inspect":
            self._scope(principal, "read", p["stack"])
            current = self.state.stack(p["stack"])
            containers = self.runtime.containers(p["stack"])
            return {
                "stack": current,
                "observed_fingerprint": self.runtime.fingerprint(
                    p["stack"], containers=containers
                ),
                "observed_at": utcnow(),
                "services": [
                    {
                        "service": c["Config"]["Labels"].get(SERVICE),
                        "role": c["Config"]["Labels"].get(ROLE),
                        "generation": c["Config"]["Labels"].get(GENERATION),
                        "image": c["Image"],
                        "running": c["State"].get("Running"),
                        "health": c["State"].get("Health", {}).get("Status"),
                    }
                    for c in containers
                ],
            }
        if method == "verify":
            from .observations import verify_stack

            self._scope(principal, "read", p["stack"])
            return verify_stack(self, p["stack"])
        if method == "plan":
            self._budget()
            require(
                p.get("action", "deploy")
                in {"deploy", "rollback", "maintenance", "backup", "restore"},
                "action",
                "Unsupported plan action",
            )
            return self.planner.create(
                principal,
                p.get("action", "deploy"),
                safe_hash(p["release"]),
                p.get("snapshot"),
            )
        if method in {"approve", "apply"}:
            key = safe_hash(p["plan_hash"])
            plan = self.state.get_plan(key)
            self._scope(principal, method, plan.stack)
            if method == "approve":
                self.state.authorize(
                    key,
                    principal,
                    self.policy.fingerprint,
                    self.policy.value.approval_seconds,
                )
                return {
                    "plan_hash": key,
                    "authorization": "recorded on host",
                    "admission_ttl_seconds": self.policy.value.approval_seconds,
                }
            # Retrying an admitted request bypasses changed runtime preconditions, never policy scope.
            with self.state.connection() as db:
                row = db.execute(
                    "SELECT id,plan FROM operations WHERE request_key=?",
                    (principal + ":" + request.request_id,),
                ).fetchone()
            if row:
                require(
                    row["plan"] == key,
                    "request_reused",
                    "Request belongs to another plan",
                )
                return self._operation(row["id"])
            with host_lock(self.root):
                self._budget()
                self.planner.revalidate(plan)
                release = self.store.release(plan.release)
                if (
                    plan.previous_release is not None
                    and plan.stack in self.policy.value.auto_deploy
                    and plan.action in {"deploy", "rollback"}
                    and not any(s.role == "job" for s in release.spec.services.values())
                ):
                    self.state.authorize(
                        key,
                        "policy:auto_deploy",
                        self.policy.fingerprint,
                        self.policy.value.approval_seconds,
                    )
                operation = self.state.admit(
                    key, request.request_id, principal, self.policy.fingerprint
                )
            return self._operation(operation)
        if method in {"status", "cancel", "resume", "acknowledge"}:
            operation = safe_id(p["operation"])
            op = self.state.operation(operation)
            plan = self.state.get_plan(op["plan"])
            self._scope(
                principal,
                (
                    "read"
                    if method == "status"
                    else "apply" if method == "cancel" else "admin"
                ),
                plan.stack,
            )
            if method == "cancel":
                require(
                    op["status"] in {"queued", "running", "verifying"},
                    "operation_terminal",
                    "Operation is not running",
                )
                self.state.update(operation, cancel=1)
            elif method == "resume":
                with host_lock(self.root):
                    require(
                        op["status"] == "needs_attention"
                        and plan.policy_digest == self.policy.fingerprint,
                        "resume",
                        "Only an inspected operation under its original policy can resume",
                    )
                    self.state.update(operation, status="queued", cancel=0)
                    self.state.event(
                        operation, "operator_resume", {"principal": principal}
                    )
            elif method == "acknowledge":
                with host_lock(self.root):
                    require(
                        op["status"] == "needs_attention"
                        and isinstance(p.get("reason"), str)
                        and 10 <= len(p["reason"]) <= 500,
                        "acknowledgement",
                        "Explain the manual reconciliation in 10–500 characters",
                    )
                    require(
                        safe_hash(p["observed_fingerprint"])
                        == self.runtime.fingerprint(plan.stack),
                        "runtime_drift",
                        "Inspect current state before acknowledging manual reconciliation",
                    )
                    self.state.update(
                        operation,
                        status="failed",
                        action_outcome="failed",
                        recovery_outcome="operator_acknowledged",
                    )
                    self.state.event(
                        operation,
                        "manual_reconciliation_acknowledged",
                        {
                            "principal": principal,
                            "reason": self.secrets.redact(p["reason"]),
                            "not_runtime_verified": True,
                        },
                    )
            return self._operation(operation)
        if method == "logs":
            self._scope(principal, "read", p["stack"])
            return self.runtime.logs(
                p["stack"], safe_name(p["service"]), int(p.get("tail", 100))
            )
        if method == "backups":
            self._scope(principal, "read", p["stack"])
            return {"backups": self.state.backups(p["stack"]), "observed_at": utcnow()}
        if method == "upload_start":
            self._scope(principal, "plan", p["stack"])
            key = safe_hash(p["digest"])
            size = p["size"]
            require(
                isinstance(size, int)
                and 0 <= size <= self.policy.value.max_artifact_bytes,
                "artifact_size",
                "Artifact exceeds host quota",
            )
            if self.store.blob(key).exists():
                self._budget()
                require(
                    file_hash(self.store.blob(key)) == key
                    and self.store.blob(key).stat().st_size == size,
                    "artifact_drift",
                    "Existing artifact changed",
                )
                os.utime(self.store.blob(key), None)
                return {"present": True}
            self._budget(additional=size)
            upload = uuid.uuid4().hex
            temporary = self.root / "uploads"
            temporary.mkdir(exist_ok=True, mode=0o700)
            atomic_write(
                temporary / (upload + ".json"),
                canonical(
                    {
                        "principal": principal,
                        "stack": p["stack"],
                        "digest": key,
                        "size": size,
                        "created": time.time(),
                    }
                ),
            )
            atomic_write(temporary / upload, b"")
            return {"present": False, "upload": upload}
        if method in {"upload_chunk", "upload_finish"}:
            upload = safe_id(p["upload"])
            path = self.root / "uploads" / upload
            metadata = json.loads(path.with_suffix(".json").read_text())
            require(
                metadata["principal"] == principal
                and time.time() - metadata["created"] < 86400,
                "upload_owner",
                "Upload expired or belongs to another principal",
            )
            self._scope(principal, "plan", metadata["stack"])
            if method == "upload_chunk":
                require(
                    isinstance(p["data"], str) and len(p["data"]) <= 1400000,
                    "chunk_size",
                    "Upload chunk is too large",
                )
                try:
                    chunk = base64.b64decode(p["data"], validate=True)
                except ValueError:
                    require(False, "chunk_encoding", "Invalid base64 chunk")
                require(
                    path.stat().st_size == p["offset"]
                    and p["offset"] + len(chunk) <= metadata["size"],
                    "chunk_offset",
                    "Unexpected upload offset or length",
                )
                self._budget(additional=len(chunk))
                with path.open("ab") as stream:
                    stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                return {"offset": path.stat().st_size}
            require(
                path.stat().st_size == metadata["size"]
                and file_hash(path) == metadata["digest"],
                "artifact_hash",
                "Upload length/checksum mismatch",
            )
            with path.open("rb") as stream:
                self.store.put_bytes_stream(metadata["digest"], stream)
            path.unlink()
            path.with_suffix(".json").unlink()
            return {"digest": metadata["digest"]}
        if method == "seal":
            release = Release.model_validate(p["release"])
            self._scope(principal, "plan", release.spec.stack)
            validate_release(release)
            self._budget(additional=len(canonical(release.model_dump(mode="json"))))
            return {"release": self.store.seal(release)}
        raise AssertionError("Unreachable method")

    def _operation(self, key):
        op = self.state.operation(key)
        return {
            k: op[k]
            for k in (
                "id",
                "plan",
                "status",
                "step",
                "action_outcome",
                "recovery_outcome",
                "reason",
                "created",
                "updated",
            )
        }

    def _budget(self, additional=0):
        usage = sum(
            p.stat().st_size
            for p in (self.root / "artifacts").rglob("*")
            if p.is_file()
        )
        usage += (
            sum(
                p.stat().st_size
                for p in (self.root / "uploads").glob("*")
                if p.is_file()
            )
            if (self.root / "uploads").exists()
            else 0
        )
        require(
            usage + additional <= self.policy.value.max_artifact_bytes,
            "artifact_quota",
            "Artifact quota reached; review retained releases",
        )
        require(
            shutil.disk_usage(self.root).free
            >= additional + self.policy.value.reserve_bytes,
            "disk_reserve",
            "Insufficient free storage above runner reserve",
        )
        require(
            self.state.path.stat().st_size <= self.policy.value.audit_limit_bytes,
            "audit_quota",
            "Back up and archive the audit journal before further mutations",
        )

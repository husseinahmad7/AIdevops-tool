import json
import re
from typing import get_args

from .compose import (
    SECRET_REF,
    SERVICE_KEYS,
    dependency_order,
    secret_refs,
    stable_fingerprints,
    validate_lifecycle,
)
from .errors import require
from .models import DATA_ACTIONS, SNAPSHOT_ACTIONS, Action, Plan
from .util import canonical, digest, memory_bytes, safe_name


def validate_release(release):
    """The privileged host validates independently of the untrusted packager."""
    compose = release.compose
    require(
        all(
            name in release.spec.services
            and release.spec.services[name].role == "http"
            and 1 <= len(checks) <= 8
            for name, checks in release.spec.verification.items()
        ),
        "verification",
        "Only declared HTTP services accept verification contracts",
    )
    require(
        len(canonical(release.model_dump(mode="json"))) <= 512 * 1024,
        "manifest_size",
        "Executable release manifest exceeds 512 KiB",
    )
    require(
        set(compose) == {"services", "networks", "volumes"},
        "release_subset",
        "Invalid compiled Compose document",
    )
    require(
        set(compose["services"]) == set(release.spec.services),
        "release_subset",
        "Role/service mismatch",
    )
    require(
        set(release.images) == {*release.spec.services, "_ingress"},
        "release_subset",
        "Image set mismatch",
    )
    for name in compose["networks"]:
        safe_name(name)
        definition = compose["networks"][name] or {}
        require(
            set(definition) <= {"driver", "internal"}
            and definition.get("driver", "bridge") == "bridge",
            "release_subset",
            "Only owned bridge networks are supported",
        )
    require(
        all(not d for d in compose["volumes"].values()),
        "release_subset",
        "External/custom volumes are forbidden",
    )
    for name in compose["volumes"]:
        safe_name(name)
    for name, service in compose["services"].items():
        safe_name(name)
        policy = release.spec.services[name]
        require(
            set(service) <= SERVICE_KEYS - {"build", "env_file", "ports", "deploy"},
            "release_subset",
            "Executable release contains unsupported fields",
        )
        require(
            service.get("image") == release.images[name].image_id,
            "image_identity",
            "Runtime image must be an immutable loaded image ID",
        )
        require(
            isinstance(service.get("networks"), list)
            and set(service["networks"]) <= set(compose["networks"]),
            "release_subset",
            "Invalid network contract",
        )
        require(
            isinstance(service.get("environment"), dict),
            "release_subset",
            "Environment must be classified",
        )
        for value in service["environment"].values():
            require(
                isinstance(value, str)
                and "$" not in value
                or isinstance(value, dict)
                and set(value) == {"secret"}
                and bool(SECRET_REF.fullmatch(value["secret"])),
                "release_subset",
                "Invalid classified environment",
            )
        require(
            not any(
                str(k).startswith(("io.aidevops.", "traefik."))
                for k in service.get("labels", {})
            ),
            "release_subset",
            "Reserved labels",
        )
        mapped = set()
        for volume in service.get("volumes", []):
            require(
                set(volume) == {"type", "source", "target", "read_only"}
                and isinstance(volume["target"], str)
                and volume["target"].startswith("/"),
                "release_subset",
                "Invalid volume contract",
            )
            mapped.add(volume["target"])
            if volume["type"] == "volume":
                require(
                    volume["source"] in compose["volumes"]
                    and (policy.role == "stateful" or volume["read_only"] is True),
                    "release_subset",
                    "Unsupported writable volume sharing",
                )
            else:
                require(
                    volume["type"] == "bind"
                    and volume["read_only"] is True
                    and isinstance(volume["source"], dict),
                    "release_subset",
                    "Only read-only config binds are supported",
                )
                source = volume["source"]
                require(
                    set(source) == {"config"}
                    and source["config"] in release.configs
                    or set(source) == {"secret"}
                    and bool(SECRET_REF.fullmatch(source["secret"])),
                    "release_subset",
                    "Invalid file binding",
                )
        require(
            set(release.images[name].volumes) <= mapped,
            "image_volume",
            "Image-declared volumes must be mapped",
        )
        if policy.role == "http":
            require(
                policy.replica_safe
                and policy.domain
                and policy.port
                and service.get("mem_limit"),
                "http_contract",
                "HTTP service is not eligible for blue/green",
            )
            memory_bytes(service["mem_limit"])
        for dep, condition in service.get("depends_on", {}).items():
            require(
                dep in release.spec.services
                and isinstance(condition, dict)
                and set(condition) <= {"condition", "required"},
                "release_subset",
                "Invalid dependency",
            )
            require(
                condition.get("condition", "service_started")
                in {
                    "service_started",
                    "service_healthy",
                    "service_completed_successfully",
                },
                "release_subset",
                "Unsupported dependency readiness",
            )
            require(
                condition.get("required", True) is True,
                "release_subset",
                "Optional dependencies require a separate adapter",
            )
            require(
                policy.role != "job"
                or release.spec.services[dep].role in {"stateful", "job"},
                "job_dependency",
                "Pre-release jobs can depend only on stable services or earlier jobs",
            )
            require(
                release.spec.services[dep].role != "job"
                or condition.get("condition") == "service_completed_successfully",
                "job_dependency",
                "Job dependencies must require successful completion",
            )
            require(
                policy.role != "stateful"
                or release.spec.services[dep].role == "stateful",
                "stable_dependency",
                "Stable reverse dependency is unsupported",
            )
            require(
                policy.role != "http"
                or release.spec.services[dep].role not in {"worker", "scheduler"},
                "worker_dependency",
                "Direct HTTP-to-worker discovery is unsupported",
            )
    dependency_order(compose)
    validate_lifecycle(release.spec, compose)


class Planner:
    def __init__(self, state, store, secrets, policy, runtime):
        self.state, self.store, self.secrets = state, store, secrets
        self.policy, self.runtime = policy, runtime

    @staticmethod
    def check_namespace(stack, other):
        # Traefik keys are STACK--SERVICE. A prefix collision makes removal and
        # verification ambiguous, even if the deployments use different domains.
        require(
            stack == other
            or not (
                (stack + "--").startswith(other + "--")
                or (other + "--").startswith(stack + "--")
            ),
            "route_namespace",
            "Stack route prefix overlaps another deployed stack",
        )

    def references(self, release, action):
        refs = secret_refs(release)
        self.secrets.allow(refs, release.spec.stack)
        backup = self.policy.value.backup
        host_refs = (
            {backup.password_ref, *backup.environment.values()} if backup else set()
        )
        require(
            not set(refs).intersection(host_refs),
            "secret_purpose",
            "Backup credentials cannot be mounted into application services",
        )
        return [*refs, *host_refs] if action in DATA_ACTIONS else refs

    def create(self, principal, action, release_hash, snapshot=None):
        release = self.store.release(release_hash)
        validate_release(release)
        stack = release.spec.stack
        self.policy.allow(principal, "plan", stack)
        environment = self.policy.environment(stack)
        # Bind the generation before inspecting any stack. An admission racing
        # these reads must invalidate this plan, never attach it to newer state.
        generation = self.state.generation()
        require(
            not self.state.outstanding(),
            "host_busy",
            "Wait for the current operation before planning",
        )
        previous = self.state.stack(stack)
        stable_contract = self.state.stable_contract(stack)
        require(
            stable_contract is None or stable_contract == stable_fingerprints(release),
            "stable_change",
            "Stable resource definition changed, including resources from an interrupted first deployment",
        )
        if action == "rollback":
            require(
                previous is not None and previous["release"] != release_hash,
                "rollback_target",
                "Choose a different retained release",
            )
            jobs = {
                name for name, p in release.spec.services.items() if p.role == "job"
            }
            require(
                jobs <= self.state.completed_jobs(release_hash),
                "migration_receipt",
                "Rollback cannot rerun migration jobs; historical success receipts are required",
            )
        require(
            action in get_args(Action),
            "action",
            "Unsupported action",
        )
        require(
            (
                (isinstance(snapshot, str) and re.fullmatch(r"[0-9a-f]{64}", snapshot))
                if action in SNAPSHOT_ACTIONS
                else snapshot is None
            ),
            "snapshot",
            "Only rehearsal and restore require a full snapshot ID",
        )
        if previous:
            current = self.store.release(previous["release"])
            require(
                current.images["_ingress"].image_id
                == release.images["_ingress"].image_id,
                "ingress_upgrade",
                "Ingress image changes require separate host maintenance",
            )
            require(
                stable_fingerprints(current) == stable_fingerprints(release),
                "stable_change",
                "Stable service changes require a dedicated adapter; application deployment will not apply or ignore them",
            )
            require(
                set(current.spec.services) == set(release.spec.services),
                "service_set",
                "Adding/removing services requires an ownership migration adapter",
            )
            if action in {"deploy", "rollback"}:
                require(
                    release.spec.mixed_versions_compatible
                    and release.spec.data_backward_compatible
                    and release.spec.queue_backward_compatible,
                    "compatibility",
                    "Mixed HTTP, data and queue compatibility must be declared before blue/green",
                )
        if action in DATA_ACTIONS:
            require(
                previous is not None
                and previous["release"] == release_hash
                and release.spec.database is not None,
                "database",
                "Recovery operates on the current configured database",
            )
            require(
                self.policy.value.backup is not None,
                "backup_configuration",
                "Configure a backup repository and independent recovery material",
            )
            backup = self.policy.value.backup
            require(
                backup.recovery_material_external,
                "recovery_material",
                "Confirm independently recoverable backup credentials",
            )
            if environment == "production":
                require(
                    backup.off_host
                    and backup.repository.startswith(("s3:", "sftp:"))
                    and not any(
                        host in backup.repository
                        for host in ("localhost", "127.0.0.1", "[::1]")
                    ),
                    "off_host",
                    "Production recovery requires a declared off-host S3/SFTP repository",
                )
            if action in SNAPSHOT_ACTIONS:
                row = next(
                    (b for b in self.state.backups(stack) if b["snapshot"] == snapshot),
                    None,
                )
                require(
                    row is not None,
                    "snapshot",
                    "Snapshot must belong to this stack's backup ledger",
                )
                metadata = json.loads(row["metadata"])
                require(
                    bool(release.spec.database.assertions),
                    "assertion",
                    "Configure at least one database assertion before validating a snapshot",
                )
                require(
                    metadata.get("repository_digest")
                    == digest({"repository": backup.repository}),
                    "backup_repository",
                    "Select the snapshot's original repository in host policy before restoring",
                )
        self.runtime.preflight(
            release,
            self.policy.value,
            capacity=action in {"deploy", "rollback", "maintenance"},
        )
        for other in self.state.stacks():
            if other["name"] != stack:
                self.check_namespace(stack, other["name"])
                domains = {
                    s.domain
                    for s in self.store.release(other["release"]).spec.services.values()
                    if s.domain
                }
                require(
                    not domains.intersection(
                        s.domain for s in release.spec.services.values() if s.domain
                    ),
                    "domain_conflict",
                    "Domain is owned by another stack",
                )
        refs = self.references(release, action)
        changes = {
            "deploy": [
                "verify and load sealed images",
                "preserve stable definitions",
                "stage HTTP group",
                "fence and hand over workers",
                "switch and verify every group route",
                "soak and drain previous HTTP",
            ],
            "rollback": [
                "stage retained release against current state",
                "fence workers",
                "change only this stack's routes",
                "verify and soak",
            ],
            "maintenance": [
                "stop application services",
                "start sealed replacement with stable dependencies unchanged",
                "verify application and routes",
            ],
            "backup": [
                "consistent PostgreSQL dump and roles",
                "snapshot runner recovery material",
                "upload encrypted backup",
                "record verified repository snapshot",
            ],
            "rehearse": [
                "download and verify the selected snapshot",
                "restore PostgreSQL into isolated temporary storage without networking",
                "validate the database assertions, major version, locale and extensions",
                "remove only the rehearsal resources and record verification",
            ],
            "restore": [
                "download and verify selected backup",
                "restore into isolated fresh storage",
                "run restore assertions",
                "quiesce writers",
                "switch database storage",
                "verify application",
            ],
        }[action]
        previous_item = self.store.release(previous["release"]) if previous else None
        changes_by_service = []
        for name in release.spec.services:
            after = {
                "definition": release.compose["services"][name],
                "contract": release.spec.services[name].model_dump(mode="json"),
                "verification": [
                    check.model_dump(mode="json")
                    for check in release.spec.verification.get(name, [])
                ],
            }
            before = (
                {
                    "definition": previous_item.compose["services"][name],
                    "contract": previous_item.spec.services[name].model_dump(
                        mode="json"
                    ),
                    "verification": [
                        check.model_dump(mode="json")
                        for check in previous_item.spec.verification.get(name, [])
                    ],
                }
                if previous_item and name in previous_item.spec.services
                else None
            )
            if before != after:
                changes_by_service.append(
                    {"service": name, "before": before, "after": after}
                )
        recovery_details = {}
        if action in DATA_ACTIONS:
            recovery_details = {
                "live_storage_cutover": action == "restore",
                "database": release.spec.database.model_dump(mode="json"),
                "coverage": "one configured PostgreSQL database plus roles and runner material; other application data requires its own procedure",
                "off_host": self.policy.value.backup.off_host,
            }
            if action in SNAPSHOT_ACTIONS:
                recovery_details["snapshot_metadata"] = metadata
        plan = Plan(
            host_id=self.policy.value.host_id,
            stack=stack,
            environment=environment,
            action=action,
            release=release_hash,
            previous_release=previous["release"] if previous else None,
            expected_generation=generation,
            policy_digest=self.policy.fingerprint,
            observed_fingerprint=self.runtime.fingerprint(stack),
            secret_fingerprint=self.secrets.fingerprint(refs),
            snapshot=snapshot,
            changes=changes,
            service_changes=changes_by_service,
            recovery_details=recovery_details,
            downtime=(
                "explicit maintenance interruption"
                if action in {"maintenance", "restore"}
                else (
                    "no planned interruption to live services"
                    if action in {"backup", "rehearse"}
                    else "worker handover; HTTP requires the declared compatibility contract"
                )
            ),
            permitted_recovery=(
                ["restore owned application routes and compatible worker definitions"]
                if action in {"deploy", "rollback", "maintenance"}
                else ["preserve original data and stop for operator inspection"]
            ),
        )
        require(
            self.state.generation() == generation,
            "stale_generation",
            "Host changed while planning",
        )
        key = self.state.plan(plan)
        return {"plan_hash": key, "plan": plan.model_dump(mode="json")}

    def revalidate(self, plan):
        require(
            plan.policy_digest == self.policy.fingerprint,
            "stale_policy",
            "Host policy changed",
        )
        current = self.state.stack(plan.stack)
        require(
            (current["release"] if current else None) == plan.previous_release,
            "stale_generation",
            "Current release changed since planning",
        )
        for other in self.state.stacks():
            self.check_namespace(plan.stack, other["name"])
        release = self.store.release(plan.release)
        validate_release(release)
        self.store.seal(release)
        require(
            self.runtime.fingerprint(plan.stack) == plan.observed_fingerprint,
            "runtime_drift",
            "Observed Docker/routing state changed; create a new plan",
        )
        refs = self.references(release, plan.action)
        require(
            self.secrets.fingerprint(refs) == plan.secret_fingerprint,
            "secret_drift",
            "Secret data changed outside versioning",
        )
        self.runtime.preflight(
            release,
            self.policy.value,
            capacity=plan.action in {"deploy", "rollback", "maintenance"},
        )

import contextlib
import fcntl
import time

from .compose import stable_fingerprints
from .errors import OpsError, require
from .models import DATA_ACTIONS
from .util import atomic_write, canonical


@contextlib.contextmanager
def host_lock(root, *, blocking=False):
    with (root / "mutation.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise OpsError("host_busy", "Another host mutation is running") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


class Executor:
    def __init__(self, state, store, secrets, policy, runtime, recovery=None):
        self.state, self.store, self.secrets = state, store, secrets
        self.policy, self.runtime, self.recovery = policy, runtime, recovery

    def run(self, operation):
        with host_lock(self.state.root):
            op = self.state.operation(operation)
            if op["status"] not in {"queued", "running", "verifying"}:
                return
            plan = self.state.get_plan(op["plan"])
            release = self.store.release(plan.release)
            self.runtime.satisfied_jobs = (
                self.state.completed_jobs(plan.release)
                if plan.action == "rollback"
                else set()
            )
            generation = "r" + operation[:12]
            context = op["context"]
            if "previous" not in context:
                context.update(
                    previous=self.state.stack(plan.stack),
                    routes=self.runtime.routes(),
                    generation=generation,
                )
                self.state.update(operation, context=context)
            self.state.update(operation, status="running")
            try:
                # Admission authorized this exact policy. A changed root policy pauses new effects.
                require(
                    self.policy.fingerprint == plan.policy_digest,
                    "stale_policy",
                    "Root policy changed after admission",
                )
                if plan.action in DATA_ACTIONS:
                    require(
                        self.recovery is not None,
                        "recovery_adapter",
                        "Recovery adapter unavailable",
                    )
                    self.recovery.execute(operation, plan, release)
                else:
                    self._deploy(operation, plan, release, generation)
                self.state.update(
                    operation,
                    status="succeeded",
                    action_outcome="succeeded",
                    recovery_outcome="not_needed",
                )
                self.state.event(operation, "completed", {"action": plan.action})
            except OpsError as exc:
                # Data operations and ambiguous jobs are not automatically rewound/replayed.
                if (
                    plan.action == "restore"
                    or exc.code == "rehearsal_cleanup"
                    or exc.code.startswith("job_")
                    or exc.code == "stale_policy"
                ):
                    self.state.update(
                        operation,
                        status="needs_attention",
                        action_outcome="failed",
                        recovery_outcome="not_attempted",
                        reason=exc.code,
                    )
                    self.state.event(operation, "needs_attention", {"code": exc.code})
                    return
                if plan.action in {"backup", "rehearse"}:
                    outcome = "cancelled" if exc.code == "cancelled" else "failed"
                    self.state.update(
                        operation,
                        status=outcome,
                        action_outcome=outcome,
                        recovery_outcome="not_needed",
                        reason=exc.code,
                    )
                    self.state.event(operation, outcome, {"code": exc.code})
                    return
                try:
                    self._recover(operation, release)
                    cancelled = exc.code == "cancelled"
                    self.state.update(
                        operation,
                        status="cancelled" if cancelled else "failed",
                        action_outcome="cancelled" if cancelled else "failed",
                        recovery_outcome="succeeded",
                        reason=exc.code,
                    )
                except (OpsError, OSError):
                    self.state.update(
                        operation,
                        status="needs_attention",
                        action_outcome="failed",
                        recovery_outcome="failed",
                        reason=exc.code,
                    )
                self.state.event(operation, "failed", {"code": exc.code})
            except Exception:
                # Never publish exception text: it can contain runtime configuration or passwords.
                self.state.update(
                    operation,
                    status="needs_attention",
                    action_outcome="unknown",
                    recovery_outcome="not_attempted",
                    reason="unexpected_runner_failure",
                )
                self.state.event(
                    operation, "needs_attention", {"code": "unexpected_runner_failure"}
                )

    def _deploy(self, operation, plan, release, generation):
        runtime = self.runtime
        previous = self.state.operation(operation)["context"]["previous"]
        definition = previous["definition"] if previous else {}

        def stable():
            self.state.stable_contract(plan.stack, stable_fingerprints(release))
            runtime.stable(release, operation, definition)

        def ingress():
            runtime.ensure_ingress(release, self.policy.value)
            runtime.attach_stable(release, generation)
            runtime.connect_ingress(release, generation)

        def maintenance():
            if plan.action == "maintenance":
                runtime.stop_app(release, except_generation=generation)

        def cutover():
            runtime.check_services(release, generation)
            runtime.publish(release, generation, self.policy.value)

        def verify():
            self.state.update(operation, status="verifying")
            deadline = time.monotonic() + release.spec.soak_seconds
            while True:
                runtime.verify_routes(release, generation, self.policy.value)
                runtime.check_services(release, generation)
                if time.monotonic() >= deadline:
                    break
                time.sleep(min(1, max(0, deadline - time.monotonic())))

        def commit():
            self.state.set_stack(
                plan.stack,
                plan.release,
                {
                    "generation": generation,
                    "previous_release": plan.previous_release,
                    "volume_overrides": definition.get("volume_overrides", {}),
                },
            )

        steps = [
            ("images", lambda: runtime.load_images(release)),
            ("stable", stable),
            ("ingress", ingress),
            ("maintenance", maintenance),
            (
                "jobs",
                lambda: (
                    runtime.jobs(release, generation, operation, self.state)
                    if plan.action != "rollback"
                    else None
                ),
            ),
            ("stage_http", lambda: runtime.http(release, generation, operation)),
            ("handover", lambda: runtime.handover(release, generation, operation)),
            ("cutover", cutover),
            ("soak", verify),
            ("retire", lambda: runtime.retire(release, generation)),
            ("commit", commit),
        ]
        for index, (name, effect) in enumerate(steps):
            op = self.state.operation(operation)
            if index < op["step"]:
                continue
            require(
                not op["cancel"],
                "cancelled",
                "Cancellation requested at a safe boundary",
            )
            self.state.event(operation, "step_intent", {"step": name})
            effect()
            self.state.update(operation, step=index + 1)
            self.state.event(operation, "step_observed", {"step": name})

    def _recover(self, operation, failed_release):
        context = self.state.operation(operation)["context"]
        previous = context["previous"]
        if previous:
            release = self.store.release(previous["release"])
            self.runtime.satisfied_jobs = self.state.completed_jobs(previous["release"])
            generation = previous["definition"]["generation"]
            self.runtime.ensure_ingress(release, self.policy.value)
            self.runtime.attach_stable(release, generation)
            self.runtime.connect_ingress(release, generation)
            self.runtime.http(release, generation, operation)
            self.runtime.handover(release, generation, operation)
            # Only immediate recovery under the continuously held host lock uses this snapshot.
            atomic_write(
                self.runtime.routes_path, canonical(context["routes"]), mode=0o644
            )
            self.runtime.verify_routes(release, generation, self.policy.value)
            self.runtime.check_services(release, generation)
            self.runtime.stop_app(failed_release, except_generation=generation)
            self.state.set_stack(
                release.spec.stack, previous["release"], previous["definition"]
            )
        else:
            atomic_write(
                self.runtime.routes_path, canonical(context["routes"]), mode=0o644
            )
            self.runtime.stop_app(failed_release)

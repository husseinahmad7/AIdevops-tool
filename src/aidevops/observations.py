"""Fresh stack evidence, deliberately separate from durable operation outcomes."""

from .errors import OpsError, require
from .executor import host_lock
from .runtime import live_services
from .util import digest, utcnow


def liveness(containers):
    return digest(
        sorted(
            (
                {
                    "id": c["Id"],
                    "running": c.get("State", {}).get("Running"),
                    "status": c.get("State", {}).get("Status"),
                    "paused": c.get("State", {}).get("Paused"),
                    "restarting": c.get("State", {}).get("Restarting"),
                    "dead": c.get("State", {}).get("Dead"),
                    "health": c.get("State", {}).get("Health", {}).get("Status"),
                    "started": c.get("State", {}).get("StartedAt"),
                    "finished": c.get("State", {}).get("FinishedAt"),
                    "restarts": c.get("RestartCount"),
                }
                for c in containers
            ),
            key=lambda value: value["id"],
        )
    )


def verify_stack(host, stack):
    report = {
        "stack": stack,
        "host_id": host.policy.value.host_id,
        "started_at": utcnow(),
        "status": "unknown",
        "success": False,
        "scope": "managed containers and declared HTTP contracts; not browser acceptance or restore verification",
        "services": [],
        "http_checks": [],
    }
    try:
        # A nonblocking lock avoids probing halfway through cutover. It grants no
        # mutation authority and never alters stack state or operation receipts.
        with host_lock(host.root):
            current = host.state.stack(stack)
            require(current is not None, "stack_missing", "Stack is not deployed")
            report.update(
                release=current["release"],
                generation=current["definition"]["generation"],
            )
            generation = host.state.generation()
            release = host.store.release(current["release"])
            containers = host.runtime.containers(stack)
            before = host.runtime.fingerprint(stack, containers=containers)
            report["observed_fingerprint"] = before
            before_liveness = liveness(containers)
            report["services"] = live_services(
                host.runtime, release, report["generation"], containers
            )
            jobs = [
                name
                for name, service in release.spec.services.items()
                if service.role == "job"
            ]
            if jobs:
                completed = host.state.completed_jobs(current["release"])
                for name in jobs:
                    report["services"].append(
                        {
                            "service": name,
                            "role": "job",
                            "evidence": "historical_job_receipt",
                            "success": name in completed,
                        }
                    )
            if any(s.role == "http" for s in release.spec.services.values()):
                report["http_checks"] = host.runtime.verify_routes(
                    release, report["generation"], host.policy.value, attempts=2
                )
                require(
                    isinstance(report["http_checks"], list)
                    and bool(report["http_checks"]),
                    "http_observation",
                    "No fresh HTTP observations returned",
                )
            after = host.runtime.containers(stack)
            require(
                host.state.generation() == generation
                and host.state.stack(stack) == current
                and host.runtime.fingerprint(stack, containers=after) == before,
                "observation_changed",
                "Runtime changed during verification",
            )
            require(
                liveness(after) == before_liveness,
                "observation_changed",
                "Container health changed during verification",
            )
            report["success"] = all(item["success"] for item in report["services"])
            report["status"] = "passed" if report["success"] else "failed"
    except OpsError as exc:
        report["reason"] = exc.code
        # Never expose response text, errors from child commands, or secret values.
        report["status"] = (
            "unknown"
            if exc.code
            in {
                "host_busy",
                "stack_missing",
                "observation_changed",
                "http_unreachable",
                "http_deadline",
                "command_unavailable",
                "command_failed",
                "invalid_response",
                "output_limit",
            }
            else "failed"
        )
    report["observed_at"] = utcnow()
    return report

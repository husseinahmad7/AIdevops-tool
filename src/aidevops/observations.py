"""Fresh stack evidence, deliberately separate from durable operation outcomes."""

from .errors import OpsError, require
from .executor import host_lock
from .runtime import GENERATION, OWNER, ROLE, SERVICE, STACK
from .util import digest, utcnow


def liveness(containers):
    return digest(
        sorted(
            (
                {
                    "id": c["Id"],
                    "running": c.get("State", {}).get("Running"),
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
            before = host.runtime.fingerprint(stack)
            report["observed_fingerprint"] = before
            release = host.store.release(current["release"])
            containers = host.runtime.containers(stack)
            before_liveness = liveness(containers)
            completed = host.state.completed_jobs(current["release"])
            for name, service in release.spec.services.items():
                if service.role == "job":
                    result = {
                        "service": name,
                        "role": "job",
                        "evidence": "historical_job_receipt",
                        "success": name in completed,
                    }
                else:
                    expected_generation = (
                        "stable" if service.role == "stateful" else report["generation"]
                    )
                    matching = [
                        c
                        for c in containers
                        if c.get("Config", {}).get("Labels", {}).get(OWNER)
                        == "aidevops"
                        and c["Config"]["Labels"].get(STACK) == stack
                        and c["Config"]["Labels"].get(SERVICE) == name
                        and c["Config"]["Labels"].get(ROLE) == service.role
                        and c["Config"]["Labels"].get(GENERATION) == expected_generation
                    ]
                    state = matching[0].get("State", {}) if len(matching) == 1 else {}
                    declared = bool(
                        release.compose["services"][name].get("healthcheck")
                    )
                    health = state.get("Health", {}).get("Status")
                    healthy = (
                        health == "healthy" if declared or health is not None else True
                    )
                    result = {
                        "service": name,
                        "role": service.role,
                        "evidence": (
                            "container_healthcheck"
                            if declared or health
                            else "process_running_only"
                        ),
                        "running": bool(state.get("Running")),
                        "health": health,
                        "success": len(matching) == 1
                        and bool(state.get("Running"))
                        and healthy
                        and matching[0].get("Image")
                        == host.runtime.local_image_id(release.images[name].image_id),
                    }
                report["services"].append(result)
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
            require(
                host.state.generation() == generation
                and host.state.stack(stack) == current
                and host.runtime.fingerprint(stack) == before,
                "observation_changed",
                "Runtime changed during verification",
            )
            require(
                liveness(host.runtime.containers(stack)) == before_liveness,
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
            }
            else "failed"
        )
    report["observed_at"] = utcnow()
    return report

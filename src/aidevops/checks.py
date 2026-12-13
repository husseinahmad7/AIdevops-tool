"""Local, read-only checks. Expose counts and roles, never compiled values."""

from .compose import compile_project, dependency_order, has_healthcheck
from .errors import OpsError
from .util import memory_bytes


def check_project(root, platform=None):
    try:
        spec, compose, builds, _ = compile_project(root, platform=platform)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        RecursionError,
    ) as exc:
        # In particular, Pydantic and parser exceptions can quote secret inputs.
        raise OpsError(
            "configuration",
            "Check the project files, field types and lifecycle settings in aidevops.yml",
        ) from exc
    services = []
    warnings = []
    http_memory = 0
    for name in dependency_order(compose):
        policy = spec.services[name]
        service = compose["services"][name]
        healthcheck = has_healthcheck(service)
        contracts = len(spec.verification.get(name, []))
        if policy.role == "http":
            http_memory += memory_bytes(service["mem_limit"])
            if not contracts:
                warnings.append(
                    {
                        "code": "readiness_only",
                        "service": name,
                        "message": "Add a version or asset check to identify the expected release.",
                    }
                )
        if policy.role in {"worker", "scheduler"} and not healthcheck:
            warnings.append(
                {
                    "code": "heartbeat_missing",
                    "service": name,
                    "message": "Declare a heartbeat healthcheck or verify one is built into the image.",
                }
            )
        bindings = [
            value["secret"]
            for value in service["environment"].values()
            if isinstance(value, dict)
        ] + [
            volume["source"]["secret"]
            for volume in service["volumes"]
            if isinstance(volume["source"], dict) and "secret" in volume["source"]
        ]
        if any(ref.endswith("@" + "0" * 32) for ref in bindings):
            warnings.append(
                {
                    "code": "placeholder_secret",
                    "service": name,
                    "message": "Replace the example reference with a version provisioned on the target.",
                }
            )
        services.append(
            {
                "service": name,
                "role": policy.role,
                "source": "build" if name in builds else "image",
                "compose_healthcheck": healthcheck,
                "additional_http_checks": contracts,
                "secret_bindings": len(bindings),
            }
        )
    if not (
        spec.mixed_versions_compatible
        and spec.data_backward_compatible
        and spec.queue_backward_compatible
    ):
        warnings.append(
            {
                "code": "compatibility_undeclared",
                "message": "Check mixed-version, data and queue compatibility before a blue/green upgrade.",
            }
        )
    return {
        "scope": "local configuration only",
        "stack": spec.stack,
        "platform": platform,
        "services": services,
        "candidate_http_memory_bytes": http_memory,
        "warnings": warnings,
    }

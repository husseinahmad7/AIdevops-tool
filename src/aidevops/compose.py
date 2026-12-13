"""Compile the supported Compose subset; never execute source Compose directly."""

import copy
import re
from pathlib import Path

import yaml

from .errors import OpsError, require
from .models import StackSpec
from .util import memory_bytes, project_path, safe_name

SERVICE_KEYS = {
    "image",
    "build",
    "command",
    "entrypoint",
    "environment",
    "env_file",
    "networks",
    "volumes",
    "ports",
    "healthcheck",
    "depends_on",
    "restart",
    "mem_limit",
    "cpus",
    "deploy",
    "working_dir",
    "user",
    "read_only",
    "tmpfs",
    "stop_grace_period",
    "init",
    "labels",
    "expose",
}
BUILD_KEYS = {"context", "dockerfile", "args", "target", "secrets", "platforms"}
SECRET_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}@[0-9a-f]{32}$")


class ProjectLoader(yaml.SafeLoader):
    """Reject repeated explicit keys before PyYAML expands merge keys."""

    def compose_mapping_node(self, anchor):
        node = super().compose_mapping_node(anchor)
        keys = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode):
                raise OpsError("configuration", "Use scalar YAML keys")
            identity = (key.tag, key.value)
            require(
                identity not in keys,
                "duplicate_key",
                f"Duplicate YAML key on line {key.start_mark.line + 1}",
            )
            keys.add(identity)
        return node


def load_yaml(path: Path):
    require(
        path.is_file() and not path.is_symlink(),
        "configuration",
        "Provide local Compose and aidevops.yml files without symlinks",
    )
    require(
        path.stat().st_size <= 1024 * 1024, "input_size", "Configuration exceeds 1 MiB"
    )
    try:
        result = yaml.load(path.read_text(), Loader=ProjectLoader)
        require(
            isinstance(result, dict), "configuration", "Configuration must be a mapping"
        )
        return result
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise OpsError("configuration", "Invalid YAML configuration") from exc


def find_compose(root: Path) -> Path:
    for name in (
        "compose.yaml",
        "compose.yml",
        "docker-compose.yml",
        "docker-compose.yaml",
    ):
        if (root / name).is_file():
            return root / name
    raise OpsError("compose_missing", "No Compose file found")


def mapping(value):
    if value is None:
        return {}
    if isinstance(value, list):
        require(
            all(isinstance(v, str) and "=" in v for v in value),
            "environment",
            "Use KEY=value environment entries",
        )
        return dict(v.split("=", 1) for v in value)
    require(isinstance(value, dict), "configuration", "Expected a mapping")
    return value.copy()


def validate_image_reference(reference):
    require(
        isinstance(reference, str)
        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,1023}", reference)),
        "image",
        "Image references must be explicit",
    )


def healthcheck_disabled(service):
    check = service.get("healthcheck") or {}
    return check.get("disable") is True or check.get("test") == ["NONE"]


def has_healthcheck(service):
    return bool(service.get("healthcheck")) and not healthcheck_disabled(service)


def validate_lifecycle(spec, compose):
    """Shared invariants for source compilation and independent host validation."""
    services = compose["services"]
    domains = set()
    for name, service in services.items():
        policy = spec.services[name]
        require(
            service.get("healthcheck") is None
            or isinstance(service["healthcheck"], dict),
            "healthcheck",
            "Use a Compose healthcheck mapping",
        )
        if policy.role == "http":
            require(
                policy.domain not in domains,
                "domain_conflict",
                "Each HTTP service needs its own hostname",
            )
            domains.add(policy.domain)
    for service in services.values():
        for dep, condition in service.get("depends_on", {}).items():
            kind = condition.get("condition", "service_started")
            require(
                kind != "service_completed_successfully"
                or spec.services[dep].role == "job",
                "job_dependency",
                "Only jobs can be required to complete successfully",
            )
            require(
                kind != "service_healthy" or not healthcheck_disabled(services[dep]),
                "healthcheck",
                "A service_healthy dependency cannot disable its healthcheck",
            )
    if spec.database:
        require(
            spec.database.service in services
            and spec.services[spec.database.service].role == "stateful",
            "database",
            "Database must name a stable service",
        )


def compile_project(root: Path, *, platform=None):
    root = root.resolve()
    spec = StackSpec.model_validate(load_yaml(root / "aidevops.yml"))
    original = load_yaml(find_compose(root))
    require(
        set(original) - {"version", "services", "networks", "volumes"}
        <= {k for k in original if k.startswith("x-")},
        "compose_subset",
        "Unsupported top-level Compose field",
    )
    services = original.get("services", {})
    require(
        bool(services) and set(services) == set(spec.services),
        "service_roles",
        "Every Compose service needs an explicit lifecycle role",
    )
    networks = original.get("networks") or {"default": {}}
    volumes = original.get("volumes") or {}
    for name, definition in networks.items():
        safe_name(name)
        definition = definition or {}
        require(
            set(definition) <= {"driver", "internal"}
            and definition.get("driver", "bridge") == "bridge",
            "compose_subset",
            "Only owned bridge networks are supported",
        )
    for name, definition in volumes.items():
        safe_name(name)
        require(
            not definition,
            "compose_subset",
            "V1 supports owned default-driver named volumes only",
        )
    result = {
        "services": {},
        "networks": copy.deepcopy(networks),
        "volumes": copy.deepcopy(volumes),
    }
    builds = {}
    scanned_contexts = set()
    files = {}
    for name, source in services.items():
        safe_name(name)
        require(isinstance(source, dict), "compose_subset", "Service must be a mapping")
        require(
            set(source) - SERVICE_KEYS <= {k for k in source if k.startswith("x-")},
            "compose_subset",
            f"Unsupported Compose fields in {name}",
        )
        policy = spec.services[name]
        service = {
            k: copy.deepcopy(v)
            for k, v in source.items()
            if k
            not in {"build", "environment", "env_file", "volumes", "ports", "labels"}
            and not k.startswith("x-")
        }
        require(
            "build" in source or "image" in source,
            "image_missing",
            f"{name} needs image or build",
        )
        if "build" in source:
            build = source["build"]
            build = {"context": build} if isinstance(build, str) else build
            require(
                isinstance(build, dict) and set(build) <= BUILD_KEYS,
                "build_subset",
                "Unsupported Compose build option",
            )
            context = project_path(root, build.get("context", "."))
            dockerfile = project_path(context, build.get("dockerfile", "Dockerfile"))
            require(
                context.is_dir() and dockerfile.is_file(),
                "build_context",
                "Local context and Dockerfile are required",
            )
            if context not in scanned_contexts:
                for path in context.rglob("*"):
                    require(
                        not path.is_symlink(),
                        "build_symlink",
                        "Build contexts containing symlinks are unsupported",
                    )
                scanned_contexts.add(context)
            require(
                not build.get("platforms")
                or build["platforms"] in (["linux/amd64"], ["linux/arm64"])
                and (platform is None or build["platforms"] == [platform]),
                "platform",
                "Only the selected single platform may be built",
            )
            args = mapping(build.get("args"))
            require(
                all(
                    re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
                    and isinstance(v, str)
                    and "$" not in v
                    for k, v in args.items()
                ),
                "build_args",
                "Build args must be literal, explicitly nonsecret strings",
            )
            require(
                not build.get("target")
                or bool(
                    re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}", build["target"])
                ),
                "build_target",
                "Invalid Dockerfile target",
            )
            require(
                not build.get("secrets"),
                "build_secret",
                "Compose build secrets require an explicit Podman secret file via package --build-secret; declarations alone cannot grant file access",
            )
            builds[name] = {
                **build,
                "context": str(context),
                "dockerfile": str(dockerfile),
                "args": args,
            }
        else:
            validate_image_reference(source["image"])
        env = {}
        env_files = source.get("env_file", [])
        env_files = [env_files] if isinstance(env_files, str) else env_files
        for filename in env_files:
            require(
                isinstance(filename, str),
                "env_file",
                "Only local env_file paths are supported",
            )
            env_path = project_path(root, filename)
            for line in env_path.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    require(
                        "=" in line and not line.startswith("export "),
                        "env_file",
                        "Use simple KEY=value env_file entries",
                    )
                    key, value = line.split("=", 1)
                    env[key] = value.strip("\"'")
        env.update(mapping(source.get("environment")))
        require(
            set(policy.secrets) <= set(env),
            "secret_binding",
            "Secret binding does not name an environment key",
        )
        compiled_env = {}
        for key, value in env.items():
            require(
                re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is not None,
                "environment",
                "Invalid environment key",
            )
            if key in policy.public_environment:
                require(
                    key not in policy.secrets
                    and value is not None
                    and "$" not in str(value),
                    "environment",
                    "Public environment values must be literal and cannot also be secret",
                )
                compiled_env[key] = str(value)
            else:
                ref = policy.secrets.get(key, "")
                require(
                    bool(SECRET_REF.fullmatch(ref)),
                    "secret_binding",
                    f"Provision a versioned secret binding for {name}.{key}",
                )
                compiled_env[key] = {"secret": ref}
        service["environment"] = compiled_env
        service["networks"] = source.get("networks") or ["default"]
        require(
            isinstance(service["networks"], list)
            and set(service["networks"]) <= set(networks),
            "networks",
            "Use declared network names without per-service options",
        )
        labels = mapping(source.get("labels"))
        require(
            all(not str(k).startswith(("io.aidevops.", "traefik.")) for k in labels),
            "labels",
            "Tool and ingress labels are reserved",
        )
        service["labels"] = labels
        compiled_volumes = []
        for volume in source.get("volumes", []):
            require(
                isinstance(volume, str),
                "volumes",
                "Use explicit source:target[:ro] volume declarations",
            )
            parts = volume.split(":")
            require(
                len(parts) in {2, 3} and parts[1].startswith("/"),
                "volumes",
                "Anonymous volumes are unsupported",
            )
            source_name, target = parts[:2]
            read_only = len(parts) == 3 and parts[2] == "ro"
            require(len(parts) == 2 or read_only, "volumes", "Unsupported volume mode")
            if source_name in volumes:
                require(
                    policy.role == "stateful" or read_only,
                    "writable_volume",
                    "Writable volumes belong to stable services; replica-safe HTTP cannot write shared storage",
                )
                compiled_volumes.append(
                    {
                        "type": "volume",
                        "source": source_name,
                        "target": target,
                        "read_only": read_only,
                    }
                )
            else:
                relative = str(project_path(root, source_name).relative_to(root))
                require(
                    read_only,
                    "bind_mount",
                    "Only declared read-only configuration binds are supported",
                )
                if relative in spec.secret_files:
                    ref = spec.secret_files[relative]
                    require(
                        bool(SECRET_REF.fullmatch(ref)),
                        "secret_binding",
                        "File secrets require immutable versions",
                    )
                    binding = {"secret": ref}
                else:
                    require(
                        relative in spec.public_files,
                        "config_classification",
                        "Declare bind files as public_files or secret_files",
                    )
                    path = project_path(root, relative)
                    require(
                        path.is_file() and path.stat().st_size <= 1024 * 1024,
                        "config_file",
                        "Only configuration files up to 1 MiB are supported",
                    )
                    files[relative] = path
                    binding = {"config": relative}
                compiled_volumes.append(
                    {
                        "type": "bind",
                        "source": binding,
                        "target": target,
                        "read_only": True,
                    }
                )
        service["volumes"] = compiled_volumes
        deps = source.get("depends_on", {})
        deps = (
            {dep: {"condition": "service_started"} for dep in deps}
            if isinstance(deps, list)
            else deps
        )
        require(
            isinstance(deps, dict) and set(deps) <= set(services),
            "dependencies",
            "Dependency names must exist",
        )
        for dep, condition in deps.items():
            require(
                isinstance(condition, dict)
                and set(condition) <= {"condition", "required"},
                "dependencies",
                "Unsupported dependency condition",
            )
            require(
                condition.get("required", True) is True,
                "dependencies",
                "Optional dependencies require a separate adapter",
            )
            require(
                policy.role != "job" or spec.services[dep].role in {"stateful", "job"},
                "job_dependency",
                "Pre-release jobs cannot depend on application services",
            )
            require(
                spec.services[dep].role != "job"
                or condition.get("condition") == "service_completed_successfully",
                "job_dependency",
                "Job dependencies must require successful completion",
            )
            require(
                condition.get("condition", "service_started")
                in {
                    "service_started",
                    "service_healthy",
                    "service_completed_successfully",
                },
                "dependencies",
                "Unsupported dependency condition",
            )
            if policy.role == "stateful":
                require(
                    spec.services[dep].role == "stateful",
                    "stable_dependency",
                    "Stable services cannot depend on application generations",
                )
            if policy.role == "http":
                require(
                    spec.services[dep].role not in {"worker", "scheduler"},
                    "worker_dependency",
                    "HTTP-to-worker discovery needs a separate adapter; use a stable queue",
                )
        service["depends_on"] = deps
        for key in (
            "command",
            "entrypoint",
            "working_dir",
            "user",
            "tmpfs",
            "healthcheck",
            "expose",
        ):
            require(
                "$" not in str(service.get(key, "")),
                "interpolation",
                "Runtime interpolation outside classified environment is unsupported",
            )
        if policy.role == "http":
            require(
                policy.replica_safe and policy.port and policy.domain,
                "http_contract",
                "HTTP needs replica_safe, port, domain and readiness contract",
            )
            require(
                not source.get("ports"),
                "host_port",
                "HTTP ports are managed by ingress; remove service ports",
            )
            require(
                "mem_limit" in service,
                "capacity",
                "HTTP needs mem_limit for temporary-capacity checks",
            )
            memory_bytes(service["mem_limit"])
        else:
            require(
                not source.get("ports"),
                "host_port",
                "Published non-HTTP ports are not supported by the automatic deployment adapter",
            )
        require(
            not service.get("deploy"),
            "compose_subset",
            "Use mem_limit/cpus; Swarm deploy declarations are unsupported",
        )
        service.pop("deploy", None)
        result["services"][name] = service
    dependency_order(result)
    validate_lifecycle(spec, result)
    return spec, result, builds, files


def dependency_order(compose):
    pending = set(compose["services"])
    result = []
    while pending:
        ready = sorted(
            n
            for n in pending
            if set(compose["services"][n].get("depends_on", {})) <= set(result)
        )
        require(
            bool(ready), "dependency_cycle", "Compose dependency cycle is unsupported"
        )
        result.extend(ready)
        pending.difference_update(ready)
    return result


def secret_refs(release):
    refs = set()
    for service in release.compose["services"].values():
        for value in service.get("environment", {}).values():
            if isinstance(value, dict):
                refs.add(value["secret"])
        for volume in service.get("volumes", []):
            if isinstance(volume["source"], dict) and "secret" in volume["source"]:
                refs.add(volume["source"]["secret"])
    return sorted(refs)


def stable_fingerprints(release):
    from .util import digest

    return {
        name: digest(
            {
                "config": release.compose["services"][name],
                "image": release.images[name].image_id,
            }
        )
        for name, policy in release.spec.services.items()
        if policy.role == "stateful"
    }

import copy
import http.client
import ipaddress
import json
import shutil
import socket
import ssl
import tempfile
import time
from pathlib import Path

from .compose import dependency_order, has_healthcheck
from .errors import OpsError, require
from .models import AcmeDirectory
from .process import Commands
from .util import atomic_write, canonical, digest, file_hash, memory_bytes, utcnow
from .verification import probe, service_checks

OWNER = "io.aidevops.owner"
STACK = "io.aidevops.stack"
SERVICE = "io.aidevops.service"
GENERATION = "io.aidevops.generation"
ROLE = "io.aidevops.role"
OPERATION = "io.aidevops.operation"
CERT_SOURCE = "io.aidevops.certificate-source"


def certificate_source(policy):
    if isinstance(policy.tls, AcmeDirectory):
        return "acme-" + digest(policy.tls.model_dump(mode="json"))
    return "provided" if policy.tls == "provided" else "acme"


LOG_OPTIONS = {
    "max-size": "10m",
    "max-file": "5",
    "compress": "true",
    "mode": "non-blocking",
    "max-buffer-size": "4m",
}


def running(state):
    # Docker can retain Running=true while the process is paused or restarting.
    return (
        state.get("Running") is True
        and state.get("Status") == "running"
        and not any(state.get(flag) for flag in ("Paused", "Restarting", "Dead"))
    )


def live_services(runtime, release, generation, containers):
    """Use the same service evidence at cutover, during soak and on user demand."""
    by_service = {}
    for container in containers:
        labels = container.get("Config", {}).get("Labels") or {}
        if labels.get(OWNER) == "aidevops" and labels.get(STACK) == release.spec.stack:
            by_service.setdefault(labels.get(SERVICE), []).append(container)
    results = []
    for name, policy in release.spec.services.items():
        if policy.role == "job":
            continue
        expected = "stable" if policy.role == "stateful" else generation
        candidates = by_service.get(name, [])
        matches = [
            c
            for c in candidates
            if c["Config"]["Labels"].get(ROLE) == policy.role
            and c["Config"]["Labels"].get(GENERATION) == expected
        ]
        item = matches[0] if len(matches) == 1 else {}
        state = item.get("State", {})
        health = state.get("Health", {}).get("Status")
        needs_health = (
            has_healthcheck(release.compose["services"][name]) or health is not None
        )
        reason = None
        if not matches:
            reason = "missing_container"
        elif len(matches) > 1:
            reason = "duplicate_container"
        elif not running(state):
            reason = "not_running"
        elif needs_health and health != "healthy":
            reason = "healthcheck_failed"
        elif item.get("Image") != runtime.local_image_id(release.images[name].image_id):
            reason = "image_drift"
        elif any(
            c is not item
            and c.get("State", {}).get("Running")
            and (
                policy.role in {"worker", "scheduler"}
                or c["Config"]["Labels"].get(ROLE) in {"worker", "scheduler"}
            )
            for c in candidates
        ):
            reason = "unfenced_worker"
        logging = item.get("HostConfig", {}).get("LogConfig")
        results.append(
            {
                "service": name,
                "role": policy.role,
                "evidence": (
                    "container_healthcheck" if needs_health else "process_running_only"
                ),
                "running": running(state),
                "state": state.get("Status"),
                "health": health,
                "log_policy_match": (
                    logging.get("Type") == "local"
                    and all(
                        (logging.get("Config") or {}).get(k) == v
                        for k, v in LOG_OPTIONS.items()
                    )
                    if logging
                    else None
                ),
                "success": reason is None,
                "reason": reason,
            }
        )
    return results


class Docker:
    def __init__(self, root, store, secrets, commands=None):
        self.root, self.store, self.secrets = root, store, secrets
        self.commands = commands or Commands()
        self.satisfied_jobs = set()
        # JSON is valid YAML; the file provider recognizes YAML/TOML extensions only.
        self.routes_path = root / "ingress" / "dynamic" / "routes.yaml"

    def inspect(self, kind, name):
        ids = self.commands.run(
            [
                "docker",
                kind,
                "ls",
                *(["--all"] if kind == "container" else []),
                "--filter",
                "name=^" + name + "$",
                "--format",
                "{{.Name}}" if kind == "volume" else "{{.ID}}",
            ]
        )
        if not ids.strip():
            return None
        objects = self.commands.json(["docker", kind, "inspect", name])
        return objects[0] if objects else None

    def containers(self, stack=None):
        args = [
            "docker",
            "container",
            "ls",
            "--all",
            "--filter",
            f"label={OWNER}=aidevops",
            "--format",
            "{{.ID}}",
        ]
        if stack:
            args += ["--filter", f"label={STACK}={stack}"]
        ids = self.commands.run(args).decode().split()
        return (
            self.commands.json(["docker", "container", "inspect", *ids]) if ids else []
        )

    def routes(self):
        return (
            json.loads(self.routes_path.read_text())
            if self.routes_path.exists()
            else {"http": {"routers": {}, "services": {}, "middlewares": {}}}
        )

    def fingerprint(self, stack, *, containers=None):
        selected = []
        if containers is None:
            containers = self.containers(stack)
        for container in containers:
            config = container["Config"]
            selected.append(
                {
                    "id": container["Id"],
                    "image": container["Image"],
                    "labels": config.get("Labels"),
                    "command": config.get("Cmd"),
                    "entrypoint": config.get("Entrypoint"),
                    "env": config.get("Env"),
                    "mounts": [
                        {
                            k: m.get(k)
                            for k in ("Type", "Name", "Source", "Destination", "RW")
                        }
                        for m in container.get("Mounts", [])
                    ],
                    "restart": container["HostConfig"].get("RestartPolicy"),
                    "logging": container["HostConfig"].get("LogConfig"),
                    "limits": {
                        k: container["HostConfig"].get(k)
                        for k in (
                            "Memory",
                            "NanoCpus",
                            "CpuShares",
                            "CapAdd",
                            "Privileged",
                            "SecurityOpt",
                            "ReadonlyRootfs",
                            "PortBindings",
                            "NetworkMode",
                        )
                    },
                    "networks": {
                        name: sorted(value.get("Aliases") or [])
                        for name, value in container.get("NetworkSettings", {})
                        .get("Networks", {})
                        .items()
                    },
                }
            )
        routes = self.routes()
        owned = {
            kind: {k: v for k, v in values.items() if k.startswith(stack + "--")}
            for kind, values in routes["http"].items()
        }
        return self.secrets.fingerprint_data(
            {"containers": sorted(selected, key=lambda c: c["id"]), "routes": owned}
        )

    def preflight(self, release, policy, capacity=True):
        server = self.commands.json(
            ["docker", "version", "--format", "{{json .Server}}"]
        )
        require(
            any(c.get("Name") == "Engine" for c in server.get("Components", [])),
            "docker_required",
            "Target must run real Docker Engine, not Podman compatibility",
        )
        version = str(server.get("ApiVersion", "0.0")).split(".")
        require(
            len(version) == 2
            and all(p.isdigit() for p in version)
            and tuple(map(int, version)) >= (1, 48),
            "docker_version",
            "Docker Engine 28+ (API 1.48+) is required for stable gateway priorities",
        )
        require(
            b"--gw-priority"
            in self.commands.run(["docker", "network", "connect", "--help"]),
            "docker_cli",
            "Docker CLI 28+ with gateway priorities is required",
        )
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(
            server.get("Arch"), server.get("Arch")
        )
        platform = str(server.get("Os", "linux")) + "/" + str(arch)
        require(
            all(
                i.platform.split("/")[:2] == platform.split("/")[:2]
                for i in release.images.values()
            ),
            "platform",
            "Release platform differs from Docker target",
        )
        self.commands.run(["docker", "compose", "version", "--short"])
        stack = release.spec.stack
        for name in release.compose["volumes"]:
            existing = self.inspect("volume", f"ad-{stack}-{name}")
            if existing:
                require(
                    existing.get("Labels", {}).get(OWNER) == "aidevops"
                    and existing.get("Labels", {}).get(STACK) == stack,
                    "ownership",
                    "Volume exists without ownership; implicit adoption is forbidden",
                )
        for name, item in release.spec.services.items():
            if item.role != "stateful":
                continue
            existing = self.inspect(
                "container", self.prefix(stack, "stable") + "-" + name
            )
            if existing:
                labels = existing["Config"].get("Labels", {})
                require(
                    labels.get(OWNER) == "aidevops"
                    and labels.get(STACK) == stack
                    and labels.get(SERVICE) == name,
                    "ownership",
                    "Stable container exists without matching ownership",
                )
        require(
            shutil.disk_usage(self.root).free >= policy.reserve_bytes,
            "disk_reserve",
            "Runner storage reserve is insufficient",
        )
        if capacity:
            sizes = {image.blob: image.size for image in release.images.values()}
            require(
                shutil.disk_usage(self.root).free
                >= policy.reserve_bytes + 2 * max(sizes.values()),
                "disk_capacity",
                "Runner needs temporary space to verify imported images",
            )
            docker_root = (
                self.commands.run(["docker", "info", "--format", "{{.DockerRootDir}}"])
                .decode()
                .strip()
            )
            require(
                shutil.disk_usage(docker_root).free
                >= policy.reserve_bytes + 3 * sum(sizes.values()),
                "disk_capacity",
                "Docker needs space for imported images and its reserve",
            )
            memory = {
                line.split(":")[0]: int(line.split()[1]) * 1024
                for line in Path("/proc/meminfo").read_text().splitlines()
            }
            required = sum(
                memory_bytes(release.compose["services"][n]["mem_limit"])
                for n, p in release.spec.services.items()
                if p.role == "http"
            )
            require(
                memory.get("MemAvailable", 0) >= required + 128 * 1024**2,
                "memory_capacity",
                "Insufficient temporary capacity for the HTTP group",
            )
        self.check_certificate_files(policy)
        ingress = self.inspect("container", "aidevops-ingress")
        if ingress:
            self.check_certificate_source(ingress, policy)
            require(
                ingress["Config"].get("Labels", {}).get(OWNER) == "aidevops",
                "ownership",
                "Ingress container is not owned by this runner",
            )
            require(
                ingress["Image"]
                == self.local_image_id(release.images["_ingress"].image_id),
                "ingress_upgrade",
                "Ingress image changes require a separate host maintenance procedure",
            )
            networks = ingress.get("NetworkSettings", {}).get("Networks", {})
            require(
                "bridge" in networks
                and all(
                    n == "bridge"
                    or endpoint.get("GwPriority", 0)
                    < networks["bridge"].get("GwPriority", 0)
                    for n, endpoint in networks.items()
                ),
                "ingress_gateway",
                "Ingress gateway priority changed; reconcile host networking before deployment",
            )
        else:
            for port in (policy.http_port, policy.https_port, policy.admin_port):
                with socket.socket() as probe:
                    require(
                        probe.connect_ex(("127.0.0.1", port)) != 0,
                        "port_conflict",
                        "A required ingress port is already occupied",
                    )

    def load_images(self, release):
        from .artifacts import canonicalize_export, inspect_archive

        seen = set()
        for image in release.images.values():
            if image.image_id in seen:
                continue
            mapping = self.root / "images" / (image.image_id.split(":")[1] + ".json")
            if mapping.exists():
                local = json.loads(mapping.read_text())
                try:
                    info = self.commands.json(
                        ["docker", "image", "inspect", local["id"]]
                    )[0]
                    require(
                        local["config"] == image.image_id
                        and local["blob"] == image.blob
                        and info["Id"] == local["id"],
                        "image_identity",
                        "Runtime image mapping changed",
                    )
                    seen.add(image.image_id)
                    continue
                except OpsError as exc:
                    if exc.code != "command_failed":
                        raise
            self.commands.run(
                ["docker", "image", "load", "--input", self.store.blob(image.blob)],
                timeout=1800,
            )
            tag = "aidevops-bundle:" + image.image_id.split(":")[1]
            info = self.commands.json(["docker", "image", "inspect", tag])[0]
            require(
                f"{info['Os']}/{info['Architecture']}"
                == "/".join(image.platform.split("/")[:2]),
                "image_identity",
                "Loaded Docker image identity/platform differs from the exported artifact",
            )
            if info["Id"] != image.image_id:
                # Docker's containerd store identifies manifests, while Podman exports
                # identify image configurations. Verify the engine's exact config bytes
                # before recording its immutable local identity; never execute the tag.
                with tempfile.TemporaryDirectory(
                    dir=self.root, prefix=".image-check-"
                ) as temporary:
                    raw, normalized = (
                        Path(temporary) / "engine.tar",
                        Path(temporary) / "canonical.tar",
                    )
                    self.commands.run(
                        ["docker", "image", "save", "--output", raw, info["Id"]],
                        timeout=1800,
                    )
                    canonicalize_export(raw, normalized)
                    observed, platform, volumes = inspect_archive(normalized)
                    require(
                        (observed, platform, sorted(volumes))
                        == (image.image_id, image.platform, sorted(image.volumes)),
                        "image_identity",
                        "Docker's imported configuration differs from the sealed image",
                    )
            atomic_write(
                mapping,
                canonical(
                    {"config": image.image_id, "blob": image.blob, "id": info["Id"]}
                ),
            )
            seen.add(image.image_id)

    def local_image_id(self, config_id):
        mapping = self.root / "images" / (config_id.split(":")[1] + ".json")
        if not mapping.exists():
            return config_id
        value = json.loads(mapping.read_text())
        require(
            value["config"] == config_id,
            "image_identity",
            "Runtime image mapping changed",
        )
        return value["id"]

    @staticmethod
    def prefix(stack, generation):
        return f"ad-{stack}-{generation}"

    def network(self, name, *, internal=False, stack=None):
        existing = self.inspect("network", name)
        if existing:
            require(
                existing.get("Labels", {}).get(OWNER) == "aidevops"
                and existing.get("Labels", {}).get(STACK) == (stack or "_host"),
                "ownership",
                "Network name belongs to another owner",
            )
        else:
            self.commands.run(
                [
                    "docker",
                    "network",
                    "create",
                    "--driver",
                    "bridge",
                    "--label",
                    f"{OWNER}=aidevops",
                    "--label",
                    f"{STACK}={stack or '_host'}",
                    *(["--internal"] if internal else []),
                    name,
                ]
            )

    def networks(self, release, generation):
        stack = release.spec.stack
        result = {}
        for name, definition in release.compose["networks"].items():
            actual = self.prefix(stack, generation) + "-" + name
            self.network(
                actual, internal=bool((definition or {}).get("internal")), stack=stack
            )
            result[name] = actual
        ingress = self.prefix(stack, generation) + "-ingress"
        self.network(ingress, stack=stack)
        result["_ingress"] = ingress
        return result

    def volume(self, stack, name):
        actual = f"ad-{stack}-{name}"
        existing = self.inspect("volume", actual)
        if existing:
            require(
                existing.get("Labels", {}).get(OWNER) == "aidevops"
                and existing.get("Labels", {}).get(STACK) == stack,
                "ownership",
                "Volume exists without ownership; implicit adoption is forbidden",
            )
        else:
            self.commands.run(
                [
                    "docker",
                    "volume",
                    "create",
                    "--label",
                    f"{OWNER}=aidevops",
                    "--label",
                    f"{STACK}={stack}",
                    actual,
                ]
            )
        return actual

    def _materialize(self, value):
        if isinstance(value, dict) and set(value) == {"secret"}:
            return self.secrets.get(value["secret"])
        return value

    def definition(
        self, release, generation, operation, names, *, volume_overrides=None
    ):
        stack = release.spec.stack
        networks = self.networks(release, generation)
        private = self.root / "runtime" / stack / generation
        private.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = {
            "services": {},
            "networks": {k: {"external": True, "name": v} for k, v in networks.items()},
            "volumes": {},
        }
        for name in names:
            source = copy.deepcopy(release.compose["services"][name])
            source["image"] = self.local_image_id(release.images[name].image_id)
            policy = release.spec.services[name]
            source.pop("depends_on", None)
            source["container_name"] = self.prefix(stack, generation) + "-" + name
            source["pull_policy"] = "never"
            source["labels"].update(
                {
                    OWNER: "aidevops",
                    STACK: stack,
                    SERVICE: name,
                    GENERATION: generation,
                    ROLE: policy.role,
                    OPERATION: operation,
                }
            )
            source["restart"] = "no" if policy.role == "job" else "unless-stopped"
            source["logging"] = {
                "driver": "local",
                "options": LOG_OPTIONS.copy(),
            }
            source["environment"] = {
                k: self._materialize(v) for k, v in source["environment"].items()
            }
            for index, volume in enumerate(source["volumes"]):
                if volume["type"] == "volume":
                    logical = volume["source"]
                    actual = (volume_overrides or {}).get(logical) or self.volume(
                        stack, logical
                    )
                    data["volumes"][logical] = {"external": True, "name": actual}
                else:
                    binding = volume["source"]
                    path = private / f"{name}-config-{index}"
                    if "secret" in binding:
                        content = self.secrets.get(binding["secret"]).encode()
                    else:
                        content = self.store.blob(
                            release.configs[binding["config"]]
                        ).read_bytes()
                    # Parent 0700 prevents access by other host users; container users can read the bind.
                    atomic_write(path, content, mode=0o444)
                    volume["source"] = str(path)
            if policy.role == "http":
                source["networks"] = [*source["networks"], "_ingress"]
            data["services"][name] = source

        # Compose interpolates strings even in JSON. Escape classified values only at this boundary.
        def escape(value):
            if isinstance(value, str):
                return value.replace("$", "$$")
            if isinstance(value, dict):
                return {k: escape(v) for k, v in value.items()}
            if isinstance(value, list):
                return [escape(v) for v in value]
            return value

        path = private / ("-".join(names) + ".json")
        atomic_write(path, canonical(escape(data)))
        return path

    def up(self, release, generation, operation, name, volume_overrides=None):
        container_name = self.prefix(release.spec.stack, generation) + "-" + name
        existing = self.inspect("container", container_name)
        if existing:
            require(
                existing["Config"].get("Labels", {}).get(OWNER) == "aidevops"
                and existing["Image"]
                == self.local_image_id(release.images[name].image_id),
                "ownership",
                "Container name or image is inconsistent with this operation",
            )
        path = self.definition(
            release, generation, operation, [name], volume_overrides=volume_overrides
        )
        self.commands.run(
            [
                "docker",
                "compose",
                "--project-name",
                self.prefix(release.spec.stack, generation),
                "--file",
                path,
                "up",
                "--detach",
                "--no-build",
                "--pull",
                "never",
                "--no-deps",
                name,
            ],
            timeout=300,
        )
        return container_name

    def wait(self, name, attempts=30, condition="service_healthy", job=False):
        for _ in range(attempts):
            container = self.inspect("container", name)
            require(container is not None, "readiness", "Expected container is missing")
            state = container["State"]
            if job:
                if state["Status"] == "exited":
                    require(
                        state["ExitCode"] == 0,
                        "job_failed",
                        "Container job exited unsuccessfully; it will not be replayed",
                    )
                    return
            else:
                health = state.get("Health", {}).get("Status")
                if running(state) and (
                    health == "healthy"
                    or health is None
                    and condition == "service_started"
                ):
                    return
                require(
                    state["Status"] not in {"dead", "exited"},
                    "readiness",
                    "Container exited before readiness",
                )
            time.sleep(1)
        raise OpsError(
            "readiness_timeout",
            "Container did not meet its declared readiness deadline",
        )

    def stable(self, release, operation, definition):
        self.networks(release, "stable")
        for name in dependency_order(release.compose):
            if release.spec.services[name].role != "stateful":
                continue
            current = self.prefix(release.spec.stack, "stable") + "-" + name
            overrides = definition.get("volume_overrides", {})
            existing = self.inspect("container", current)
            if existing is None:
                self.up(release, "stable", operation, name, overrides)
            else:
                require(
                    existing["Config"].get("Labels", {}).get(OWNER) == "aidevops"
                    and existing["Image"]
                    == self.local_image_id(release.images[name].image_id),
                    "stable_drift",
                    "Stable service image/ownership differs from its immutable contract",
                )
                if not existing["State"].get("Running"):
                    self.commands.run(["docker", "start", current])
            self.wait(
                current,
                condition=(
                    "service_healthy"
                    if has_healthcheck(release.compose["services"][name])
                    else "service_started"
                ),
            )

    def attach_stable(self, release, generation):
        networks = self.networks(release, generation)
        for name, policy in release.spec.services.items():
            if policy.role != "stateful":
                continue
            container = self.prefix(release.spec.stack, "stable") + "-" + name
            info = self.inspect("container", container)
            require(info is not None, "stable_missing", "Stable dependency is missing")
            attached = info.get("NetworkSettings", {}).get("Networks", {})
            for logical in release.compose["services"][name]["networks"]:
                if networks[logical] not in attached:
                    self.commands.run(
                        [
                            "docker",
                            "network",
                            "connect",
                            "--alias",
                            name,
                            networks[logical],
                            container,
                        ]
                    )

    def dependencies(self, release, generation, name):
        for dep, condition in (
            release.compose["services"][name].get("depends_on", {}).items()
        ):
            role = release.spec.services[dep].role
            if role == "job" and dep in self.satisfied_jobs:
                continue
            gen = "stable" if role == "stateful" else generation
            self.wait(
                self.prefix(release.spec.stack, gen) + "-" + dep,
                condition=condition.get("condition", "service_started"),
                job=condition.get("condition") == "service_completed_successfully",
            )

    def jobs(self, release, generation, operation, state):
        for name in dependency_order(release.compose):
            if release.spec.services[name].role != "job":
                continue
            container_name = self.prefix(release.spec.stack, generation) + "-" + name
            context = state.operation(operation)["context"]
            receipts = context.setdefault("jobs", {})
            if name not in receipts:
                self.dependencies(release, generation, name)
                # Intent precedes creation. An ambiguous missing job is never recreated automatically.
                receipts[name] = "intent"
                state.update(operation, context=context)
                self.up(release, generation, operation, name)
            else:
                require(
                    self.inspect("container", container_name) is not None,
                    "job_ambiguous",
                    "Job intent exists but its container is missing; operator reconciliation required",
                )
            self.wait(
                container_name,
                attempts=release.spec.services[name].readiness_attempts,
                job=True,
            )
            receipts[name] = "succeeded"
            state.update(operation, context=context)

    def http(self, release, generation, operation):
        for name in dependency_order(release.compose):
            policy = release.spec.services[name]
            if policy.role != "http":
                continue
            self.dependencies(release, generation, name)
            container = self.up(release, generation, operation, name)
            self.wait(
                container,
                attempts=policy.readiness_attempts,
                condition=(
                    "service_healthy"
                    if has_healthcheck(release.compose["services"][name])
                    else "service_started"
                ),
            )
            # The Linux Docker host reaches the owned bridge address before cutover.
            # Use the real Host header (framework host validation also applies here).
            self.connect_ingress(release, generation)
            self.verify_staged(release, generation, name, container)

    def fence(self, container, seconds):
        info = self.inspect("container", container)
        if not info:
            return
        require(
            info["Config"].get("Labels", {}).get(OWNER) == "aidevops",
            "ownership",
            "Refusing to fence an unowned container",
        )
        self.commands.run(["docker", "container", "update", "--restart=no", container])
        self.commands.run(
            ["docker", "container", "stop", "--time", str(seconds), container],
            timeout=seconds + 30,
        )
        stopped = self.inspect("container", container)
        require(
            stopped is not None and not stopped["State"].get("Running"),
            "fencing",
            "Old container did not stop",
        )
        try:
            diagnostic = self.commands.run(
                ["docker", "logs", "--tail", "100", container],
                timeout=15,
                combine_output=True,
            )
            atomic_write(
                self.root / "diagnostics" / (container + ".log"),
                self.secrets.redact(diagnostic.decode(errors="replace")).encode()[
                    -128 * 1024 :
                ],
            )
        except OpsError:
            pass
        self.commands.run(["docker", "container", "rm", container])

    def handover(self, release, generation, operation):
        for container in self.containers(release.spec.stack):
            labels = container["Config"].get("Labels", {})
            if (
                labels.get(ROLE) in {"worker", "scheduler"}
                and labels.get(GENERATION) != generation
            ):
                self.fence(
                    container["Name"].lstrip("/"),
                    release.spec.services[labels[SERVICE]].drain_seconds,
                )
        for name in dependency_order(release.compose):
            policy = release.spec.services[name]
            if policy.role in {"worker", "scheduler"}:
                self.dependencies(release, generation, name)
                container = self.up(release, generation, operation, name)
                self.wait(
                    container,
                    attempts=policy.readiness_attempts,
                    condition=(
                        "service_healthy"
                        if has_healthcheck(release.compose["services"][name])
                        else "service_started"
                    ),
                )

    def check_certificate_files(self, policy):
        if policy.tls == "provided":
            self.check_provided_certificate()
        if isinstance(policy.tls, AcmeDirectory) and policy.tls.ca_sha256:
            ca = self.root / "ingress" / "acme-authority.pem"
            require(
                ca.is_file()
                and not ca.is_symlink()
                and ca.stat().st_uid == 0
                and ca.stat().st_mode & 0o022 == 0
                and ca.stat().st_size <= 1024**2
                and file_hash(ca) == policy.tls.ca_sha256,
                "acme_authority",
                "ACME authority file is missing, unsafe or has changed",
            )
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=ca)
            except (OSError, ValueError) as exc:
                raise OpsError("acme_authority", "Invalid ACME authority PEM") from exc

    def check_provided_certificate(self):
        directory = self.root / "ingress" / "provided"
        chain, key = directory / "fullchain.pem", directory / "privkey.pem"
        require(
            directory.is_dir()
            and not directory.is_symlink()
            and directory.stat().st_uid == 0
            and directory.stat().st_mode & 0o077 == 0
            and all(
                p.is_file()
                and not p.is_symlink()
                and p.stat().st_uid == 0
                and p.stat().st_mode & 0o022 == 0
                for p in (chain, key)
            )
            and key.stat().st_mode & 0o077 == 0,
            "tls_files",
            "Provide a root-owned certificate chain and private key in the private ingress directory",
        )
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
                chain, key, password=lambda: ""
            )
        except (OSError, ValueError) as exc:
            raise OpsError(
                "tls_files", "Unable to load the provided certificate and matching key"
            ) from exc

    @staticmethod
    def check_certificate_source(ingress, policy):
        labels = ingress["Config"].get("Labels") or {}
        require(
            labels.get(CERT_SOURCE, "acme") == certificate_source(policy),
            "ingress_upgrade",
            "Changing the ingress certificate source requires separate host maintenance",
        )

    def ensure_ingress(self, release, policy):
        provided = policy.tls == "provided"
        self.check_certificate_files(policy)
        existing = self.inspect("container", "aidevops-ingress")
        if existing:
            self.check_certificate_source(existing, policy)
            if not existing["State"].get("Running"):
                self.commands.run(["docker", "start", "aidevops-ingress"])
            return
        self.routes_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        if not self.routes_path.exists():
            atomic_write(self.routes_path, canonical(self.routes()), mode=0o644)
        source = certificate_source(policy)
        certs = self.root / "ingress" / ("certs" if source == "acme" else source)
        certs.mkdir(exist_ok=True, mode=0o700)
        bind = "127.0.0.1:" if policy.local_only else ""
        args = [
            "docker",
            "run",
            "--detach",
            "--name",
            "aidevops-ingress",
            "--network",
            "bridge",
            "--restart",
            "unless-stopped",
            "--label",
            f"{OWNER}=aidevops",
            "--label",
            f"{CERT_SOURCE}={source}",
            "--publish",
            f"{bind}{policy.http_port}:80",
            "--publish",
            f"{bind}{policy.https_port}:443",
            "--publish",
            f"127.0.0.1:{policy.admin_port}:8080",
            "--mount",
            f"type=bind,src={self.routes_path.parent},dst=/dynamic,readonly",
            "--mount",
            f"type=bind,src={certs},dst=/certs" + (",readonly" if provided else ""),
            "--log-driver",
            "local",
            "--log-opt",
            "max-size=10m",
            "--log-opt",
            "max-file=5",
        ]
        custom = policy.tls if isinstance(policy.tls, AcmeDirectory) else None
        if custom and custom.ca_sha256:
            ca = self.root / "ingress" / "acme-authority.pem"
            args.extend(
                ["--mount", f"type=bind,src={ca},dst=/acme-authority.pem,readonly"]
            )
        args.extend(
            [
                self.local_image_id(release.images["_ingress"].image_id),
                "--entrypoints.web.address=:80",
                "--entrypoints.websecure.address=:443",
                "--providers.file.directory=/dynamic",
                "--providers.file.watch=true",
                "--api.insecure=true",
                "--ping=true",
            ]
        )
        if not provided:
            args.extend(
                [
                    "--certificatesresolvers.acme.acme.storage=/certs/acme.json",
                    "--certificatesresolvers.acme.acme.httpchallenge.entrypoint=web",
                ]
            )
        if custom:
            args.append(
                f"--certificatesresolvers.acme.acme.caserver={custom.directory}"
            )
            if custom.ca_sha256:
                args.append(
                    "--certificatesresolvers.acme.acme.cacertificates=/acme-authority.pem"
                )
        self.commands.run(args)

    def connect_ingress(self, release, generation):
        network = self.networks(release, generation)["_ingress"]
        info = self.inspect("container", "aidevops-ingress")
        if network not in info.get("NetworkSettings", {}).get("Networks", {}):
            self.commands.run(
                [
                    "docker",
                    "network",
                    "connect",
                    "--gw-priority=-1",
                    network,
                    "aidevops-ingress",
                ]
            )

    def verify_staged(self, release, generation, name, container):
        service = release.spec.services[name]
        for attempt in range(service.readiness_attempts):
            try:
                info = self.inspect("container", container)
                labels = (info or {}).get("Config", {}).get("Labels", {})
                require(
                    labels.get(OWNER) == "aidevops"
                    and labels.get(STACK) == release.spec.stack
                    and labels.get(SERVICE) == name
                    and labels.get(GENERATION) == generation,
                    "ownership",
                    "Staged HTTP container ownership differs",
                )
                network = self.prefix(release.spec.stack, generation) + "-ingress"
                address = (
                    info.get("NetworkSettings", {})
                    .get("Networks", {})
                    .get(network, {})
                    .get("IPAddress", "")
                )
                ip = ipaddress.ip_address(address)
                require(
                    ip.version == 4 and not ip.is_unspecified and not ip.is_loopback,
                    "http_address",
                    "Staged HTTP bridge address is unavailable",
                )
                deadline = time.monotonic() + 30
                for check, readiness in service_checks(release.spec, name):
                    probe(
                        str(ip),
                        service.port,
                        service.domain,
                        check,
                        readiness=readiness,
                        deadline=deadline,
                    )
                return
            except ValueError as exc:
                raise OpsError(
                    "http_address", "Staged HTTP bridge address is unavailable"
                ) from exc
            except OpsError:
                if attempt + 1 == service.readiness_attempts:
                    raise
                time.sleep(1)

    def check_services(self, release, generation):
        for item in live_services(
            self, release, generation, self.containers(release.spec.stack)
        ):
            require(
                item["success"],
                item["reason"],
                "Candidate service did not pass runtime checks",
            )

    def publish(self, release, generation, policy):
        routes = self.routes()
        if policy.tls == "provided":
            routes["tls"] = {
                "certificates": [
                    {
                        "certFile": "/certs/fullchain.pem",
                        "keyFile": "/certs/privkey.pem",
                    }
                ]
            }
        for values in routes["http"].values():
            for key in list(values):
                if key.startswith(release.spec.stack + "--"):
                    del values[key]
        for name, service_policy in release.spec.services.items():
            if service_policy.role != "http":
                continue
            key = release.spec.stack + "--" + name
            backend = self.prefix(release.spec.stack, generation) + "-" + name
            router = {
                "rule": f"Host(`{service_policy.domain}`)",
                "entryPoints": ["websecure" if policy.tls else "web"],
                "service": key,
                "middlewares": [key],
            }
            if policy.tls:
                router["tls"] = (
                    {} if policy.tls == "provided" else {"certResolver": "acme"}
                )
            routes["http"]["routers"][key] = router
            routes["http"]["services"][key] = {
                "loadBalancer": {
                    "servers": [{"url": f"http://{backend}:{service_policy.port}"}]
                }
            }
            routes["http"]["middlewares"][key] = {
                "headers": {"customResponseHeaders": {"X-Aidevops-Release": generation}}
            }
        atomic_write(self.routes_path, canonical(routes), mode=0o644)

    def verify_routes(self, release, generation, policy, *, attempts=30):
        deadline = time.monotonic() + 90
        consecutive = 0
        for attempt in range(attempts):
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", policy.admin_port, timeout=2
                )
                try:
                    conn.request("GET", "/api/rawdata")
                    response = conn.getresponse()
                    raw = response.read(2 * 1024 * 1024 + 1)
                    require(
                        response.status == 200 and len(raw) <= 2 * 1024 * 1024,
                        "routing",
                        "Invalid ingress observation",
                    )
                    data = json.loads(raw)
                finally:
                    conn.close()
                expected = self.routes()["http"]["routers"]
                expected_keys = {
                    release.spec.stack + "--" + name
                    for name, service in release.spec.services.items()
                    if service.role == "http"
                }
                require(
                    {
                        key
                        for key in expected
                        if key.startswith(release.spec.stack + "--")
                    }
                    == expected_keys,
                    "routing",
                    "Stored routes differ from the current HTTP service set",
                )
                require(
                    all(
                        data.get("routers", {}).get(key + "@file", {}).get("status")
                        == "enabled"
                        for key in expected_keys
                    ),
                    "routing",
                    "Routers have not converged",
                )
                for name, service in release.spec.services.items():
                    if service.role != "http":
                        continue
                    key = release.spec.stack + "--" + name + "@file"
                    servers = (
                        data.get("services", {})
                        .get(key, {})
                        .get("loadBalancer", {})
                        .get("servers", [])
                    )
                    expected_url = f"http://{self.prefix(release.spec.stack, generation)}-{name}:{service.port}"
                    require(
                        [server.get("url") for server in servers] == [expected_url],
                        "routing",
                        "Backend configuration has not converged",
                    )
                checks = []
                for name, service in release.spec.services.items():
                    if service.role != "http":
                        continue
                    for index, (check, readiness) in enumerate(
                        service_checks(release.spec, name)
                    ):
                        result = probe(
                            service.domain if policy.tls else "127.0.0.1",
                            policy.https_port if policy.tls else policy.http_port,
                            service.domain,
                            check,
                            tls=bool(policy.tls),
                            generation=generation,
                            readiness=readiness,
                            deadline=deadline,
                        )
                        checks.append({"service": name, "check": index, **result})
                consecutive += 1
                if consecutive >= 2:
                    return checks
            except (OpsError, OSError, ValueError, http.client.HTTPException) as exc:
                consecutive = 0
                if attempt + 1 == attempts or time.monotonic() >= deadline:
                    if isinstance(exc, OpsError):
                        raise
                    if isinstance(exc, (OSError, http.client.HTTPException)):
                        raise OpsError(
                            "http_unreachable",
                            "Ingress observation could not be completed",
                        ) from exc
                    break
            if time.monotonic() >= deadline:
                break
            time.sleep(1)
        raise OpsError(
            "routing",
            "Every router/backend did not converge to the expected generation",
        )

    def retire(self, release, generation):
        for container in self.containers(release.spec.stack):
            labels = container["Config"].get("Labels", {})
            if labels.get(ROLE) == "http" and labels.get(GENERATION) != generation:
                self.fence(
                    container["Name"].lstrip("/"),
                    release.spec.services[labels[SERVICE]].drain_seconds,
                )
        # Release inactive generation connectivity immediately; retaining it until
        # optional artifact GC would eventually exhaust Docker's address pools.
        self.collect(
            set(),
            [{"name": release.spec.stack, "definition": {"generation": generation}}],
        )

    def stop_app(self, release, *, except_generation=None):
        for container in self.containers(release.spec.stack):
            labels = container["Config"].get("Labels", {})
            if (
                labels.get(ROLE) != "stateful"
                and labels.get(GENERATION) != except_generation
            ):
                self.fence(
                    container["Name"].lstrip("/"),
                    release.spec.services[labels[SERVICE]].drain_seconds,
                )

    def logs(self, stack, service, tail=100):
        require(1 <= tail <= 500, "log_limit", "Log tail must be between 1 and 500")
        candidates = [
            c
            for c in self.containers(stack)
            if c["Config"].get("Labels", {}).get(SERVICE) == service
        ]
        result = []
        for container in candidates:
            raw = self.commands.run(
                [
                    "docker",
                    "logs",
                    "--timestamps",
                    "--tail",
                    str(tail),
                    container["Id"],
                ],
                timeout=15,
                combine_output=True,
            )
            text = self.secrets.redact(raw.decode(errors="replace"))[-128 * 1024 :]
            result.append(
                {
                    "service": service,
                    "container": container["Id"],
                    "generation": container["Config"]["Labels"][GENERATION],
                    "text": text,
                }
            )
        return {
            "observed_at": utcnow(),
            "logs": result,
            "completeness": "bounded tail; driver/buffer loss is possible",
        }

    def collect(self, candidate_images, stacks):
        """Collect only proven tool imports and inactive owned connectivity."""
        removed_tags = []
        for image_id in candidate_images:
            image_id = self.local_image_id(image_id)
            try:
                info = self.commands.json(["docker", "image", "inspect", image_id])[0]
            except OpsError:
                continue
            tags = info.get("RepoTags") or []
            if not tags or any(
                not tag.startswith(("aidevops-bundle:", "localhost/aidevops-bundle:"))
                for tag in tags
            ):
                continue
            in_use = self.commands.run(
                [
                    "docker",
                    "container",
                    "ls",
                    "--all",
                    "--filter",
                    "ancestor=" + image_id,
                    "--format",
                    "{{.ID}}",
                ]
            )
            if in_use.strip():
                continue
            # No force: Docker also refuses dependencies/races that invalidate this observation.
            self.commands.run(["docker", "image", "rm", *tags])
            removed_tags.extend(tags)
        removed_networks = []
        for stack in stacks:
            name, generation = stack["name"], stack["definition"]["generation"]
            for container in self.containers(name):
                labels = container["Config"].get("Labels", {})
                if (
                    labels.get(ROLE) == "job"
                    and labels.get(GENERATION) != generation
                    and not container["State"].get("Running")
                ):
                    self.fence(container["Name"].lstrip("/"), 30)
            networks = self.commands.run(
                [
                    "docker",
                    "network",
                    "ls",
                    "--filter",
                    f"label={OWNER}=aidevops",
                    "--filter",
                    f"label={STACK}={name}",
                    "--format",
                    "{{.Name}}",
                ]
            )
            for network in networks.decode().splitlines():
                if network.startswith(
                    self.prefix(name, generation) + "-"
                ) or network.startswith(self.prefix(name, "stable") + "-"):
                    continue
                info = self.inspect("network", network)
                endpoints = []
                safe = True
                for endpoint in (info.get("Containers") or {}).values():
                    endpoint_name = endpoint["Name"]
                    container = self.inspect("container", endpoint_name)
                    labels = container["Config"].get("Labels", {}) if container else {}
                    if (
                        labels.get(OWNER) != "aidevops"
                        or not (
                            labels.get(ROLE) == "stateful" and labels.get(STACK) == name
                        )
                        and endpoint_name != "aidevops-ingress"
                    ):
                        safe = False
                        break
                    endpoints.append(endpoint_name)
                if safe:
                    for endpoint in endpoints:
                        self.commands.run(
                            ["docker", "network", "disconnect", network, endpoint]
                        )
                    self.commands.run(["docker", "network", "rm", network])
                    removed_networks.append(network)
        return {
            "observed": True,
            "removed_image_tags": removed_tags,
            "removed_networks": removed_networks,
            "volumes_removed": False,
        }

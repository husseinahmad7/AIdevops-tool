import io
import json
import tarfile

import pytest

from aidevops.artifacts import inspect_archive
from aidevops.models import HostPolicy, Image, Release, ServicePolicy, StackSpec
from aidevops.service import HostService
from aidevops.util import canonical, digest


def image_archive(path, *, marker="v1", tags=None, platform="amd64"):
    config = canonical(
        {
            "architecture": platform,
            "os": "linux",
            "config": {"Labels": {"version": marker}},
        }
    )
    config_name = digest(json.loads(config)) + ".json"
    manifest = canonical(
        [
            {
                "Config": config_name,
                "RepoTags": tags or ["aidevops-bundle:" + digest(json.loads(config))],
                "Layers": [],
            }
        ]
    )
    with tarfile.open(path, "w") as archive:
        for name, data in [("manifest.json", manifest), (config_name, config)]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return inspect_archive(path)


class FakeCommands:
    def json(self, args):
        return {"Components": [{"Name": "Engine"}], "Os": "linux", "Arch": "amd64"}


class FakeRuntime:
    """Contract simulator only; never presented as Docker validation."""

    def __init__(self, root):
        self.commands = FakeCommands()
        self.routes_path = root / "ingress/routes.yaml"
        self.current_routes = {
            "http": {
                "routers": {"other--web": {"release": "untouched"}},
                "services": {},
                "middlewares": {},
            }
        }
        self.observed = "before"
        self.effects = []
        self.fail = None
        self.policy = None

    def preflight(self, *_, **__):
        self.effects.append("preflight")

    def fingerprint(self, stack, *, containers=None):
        return digest({"runtime": self.observed, "stack": stack})

    def containers(self, stack=None):
        return []

    def routes(self):
        if self.routes_path.exists():
            return json.loads(self.routes_path.read_text())
        return self.current_routes

    def effect(self, name):
        from aidevops.errors import OpsError

        self.effects.append(name)
        if self.fail == name:
            self.fail = None
            raise OpsError(
                "job_ambiguous" if name == "jobs" else "injected_failure",
                "Contract fixture failure",
            )

    def load_images(self, *_):
        self.effect("images")

    def stable(self, *_):
        self.effect("stable")

    def ensure_ingress(self, *args):
        self.policy = args[-1]
        self.effect("ingress")

    def attach_stable(self, *_):
        self.effect("attach")

    def connect_ingress(self, *_):
        self.effect("connect")

    def jobs(self, *_):
        self.effect("jobs")

    def http(self, *_):
        self.effect("http")

    def handover(self, *_):
        self.effect("handover")

    def check_services(self, *_):
        self.effect("check_services")

    def publish(self, *_):
        self.effect("publish")

    def verify_routes(self, *_, **__):
        self.effect("verify")
        return [
            {"service": "web", "check": 0, "status": 200, "evidence": "simulator_only"}
        ]

    def retire(self, *_):
        self.effect("retire")

    def stop_app(self, *_, **__):
        self.effect("stop")


@pytest.fixture
def host(tmp_path):
    root = tmp_path / "host"
    root.mkdir()
    policy = HostPolicy(
        host_id="fixture-host",
        stacks={"demo": "production", "other": "production"},
        principals={
            "observer": {"capabilities": ["read", "plan"], "stacks": ["demo"]},
            "agent": {"capabilities": ["read", "plan", "apply"], "stacks": ["demo"]},
            "operator": {
                "capabilities": ["read", "plan", "apply", "approve", "admin"],
                "stacks": ["demo", "other"],
            },
        },
        reserve_bytes=16 * 1024**2,
    )
    policy_path = tmp_path / "policy.json"
    policy_path.write_bytes(canonical(policy.model_dump(mode="json")))
    runtime = FakeRuntime(root)
    return HostService(root, policy_path, runtime=runtime, trusted_test=True)


@pytest.fixture
def release_factory(host, tmp_path):
    def create(marker="v1", *, stable_image="db-v1", secret_ref=None):
        images = {}
        for name, image_marker in [
            ("web", marker),
            ("db", stable_image),
            ("_ingress", "ingress"),
        ]:
            archive = tmp_path / (name + image_marker + ".tar")
            image_id, platform, volumes = image_archive(archive, marker=image_marker)
            blob = host.store.put(archive)
            images[name] = Image(
                blob=blob,
                size=archive.stat().st_size,
                image_id=image_id,
                platform=platform,
                volumes=volumes,
            )
        spec = StackSpec(
            stack="demo",
            services={
                "web": ServicePolicy(
                    role="http", port=8000, domain="demo.example", replica_safe=True
                ),
                "db": ServicePolicy(role="stateful"),
            },
            mixed_versions_compatible=True,
            data_backward_compatible=True,
            queue_backward_compatible=True,
            soak_seconds=1,
        )
        compose = {
            "services": {
                "web": {
                    "image": images["web"].image_id,
                    "networks": ["default"],
                    "mem_limit": "64m",
                    "environment": {},
                    "volumes": [],
                    "labels": {},
                    "depends_on": {"db": {"condition": "service_started"}},
                },
                "db": {
                    "image": images["db"].image_id,
                    "networks": ["default"],
                    "environment": (
                        {"PASSWORD": {"secret": secret_ref}} if secret_ref else {}
                    ),
                    "volumes": [
                        {
                            "type": "volume",
                            "source": "data",
                            "target": "/data",
                            "read_only": False,
                        }
                    ],
                    "labels": {},
                    "depends_on": {},
                },
            },
            "networks": {"default": {}},
            "volumes": {"data": {}},
        }
        release = Release(spec=spec, compose=compose, images=images)
        return host.store.seal(release)

    return create


def request(host, principal, method, params=None, request_id="a" * 32):
    return host.handle(
        principal,
        {
            "version": 1,
            "request_id": request_id,
            "method": method,
            "params": params or {},
        },
    )

"""Run ONLY on a deliberately disposable real-Docker Linux host.

The core tests' fake runtime is not conformance evidence. This suite imports real
Podman exports, talks to real Docker, switches routes, restarts Docker, and restores PG.
"""

import json
import os
import secrets
import shutil
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

from aidevops.artifacts import Store, package
from aidevops.models import HostPolicy, Release
from aidevops.process import Commands, private_environment
from aidevops.service import HostService
from aidevops.util import atomic_write, canonical

pytestmark = pytest.mark.skipif(
    os.environ.get("AIDEVOPS_DISPOSABLE_HOST") != "1",
    reason="Requires explicit disposable real-Docker host",
)


class Lab:
    def __init__(self, service, base, http_port):
        self.service, self.base, self.http_port = service, base, http_port

    def call(self, method, params):
        return self.service.handle(
            "operator",
            {
                "version": 1,
                "request_id": uuid.uuid4().hex,
                "method": method,
                "params": params,
            },
        )

    def execute(self, release, action="deploy", snapshot=None):
        plan = self.call(
            "plan", {"action": action, "release": release, "snapshot": snapshot}
        )
        self.call("approve", {"plan_hash": plan["plan_hash"]})
        operation = self.call("apply", {"plan_hash": plan["plan_hash"]})
        self.service.executor().run(operation["id"])
        return self.call("status", {"operation": operation["id"]})

    def variant(self, marker, broken=False):
        value = self.base.model_dump(mode="json")
        for name in ("web", "api"):
            value["compose"]["services"][name]["environment"]["APP_VERSION"] = marker
            value["spec"].setdefault("verification", {})[name] = [
                {"path": "/health", "json_equals": {"/version": marker}}
            ]
        if broken:
            value["spec"]["services"]["api"].update(port=65530, readiness_attempts=2)
        return self.service.store.seal(Release.model_validate(value))

    def http(self, path="/health"):
        if self.service.policy.value.tls:
            url = f"https://web.example.test:{self.service.policy.value.https_port}"
        else:
            url = f"http://127.0.0.1:{self.http_port}"
        request = urllib.request.Request(
            url + path,
            headers={"Host": "web.example.test"},
        )
        with urllib.request.urlopen(request, timeout=4) as response:
            return json.load(response)


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    assert (
        os.geteuid() == 0
    ), "Integration fixture must run as root inside the disposable host"
    commands = Commands()
    server = commands.json(["docker", "version", "--format", "{{json .Server}}"])
    assert any(
        c.get("Name") == "Engine" for c in server.get("Components", [])
    ), "Podman is not a Docker target"
    reuse = os.environ.get("AIDEVOPS_REUSE_FIXTURE")
    if reuse:
        assert os.environ.get("AIDEVOPS_KEEP_FIXTURE") == "1"
        record = json.loads(Path(reuse).read_text())
        service = HostService(Path(record["root"]), Path(record["policy"]))
        base = service.store.release(service.state.stack("demo")["release"])
        base.spec.soak_seconds = 2
        yield Lab(
            service,
            base,
            record["http_port"],
        )
        return
    assert not commands.run(
        [
            "docker",
            "ps",
            "--all",
            "--filter",
            "label=io.aidevops.owner=aidevops",
            "--format",
            "{{.ID}}",
        ]
    ).strip(), "Use an isolated host with no existing AIdevops workloads"
    root = tmp_path_factory.mktemp("real-docker")
    state = Path(os.environ.get("AIDEVOPS_TEST_HOST_ROOT", root / "host"))
    assert not state.exists(), "Integration host state must start empty"
    state.mkdir(mode=0o700)
    certs = os.environ.get("AIDEVOPS_TEST_CERTS")
    if certs:
        directory = state / "ingress" / "provided"
        directory.mkdir(mode=0o700, parents=True)
        for filename in ("privkey.pem", "fullchain.pem"):
            atomic_write(directory / filename, (Path(certs) / filename).read_bytes())
    http_port = int(os.environ.get("AIDEVOPS_TEST_HTTP_PORT", "28088"))
    policy = HostPolicy(
        host_id="aidevops-test-" + uuid.uuid4().hex,
        stacks={"demo": "staging"},
        principals={
            "agent": {"capabilities": ["read", "plan", "apply"], "stacks": ["demo"]},
            "operator": {
                "capabilities": ["read", "plan", "apply", "approve", "admin"],
                "stacks": ["demo"],
            },
        },
        tls="provided" if certs else False,
        http_port=http_port,
        https_port=http_port + 1,
        admin_port=http_port + 2,
        local_only=True,
        reserve_bytes=128 * 1024**2,
    )
    policy_path = root / "policy.json"
    atomic_write(policy_path, canonical(policy.model_dump(mode="json")))
    service = HostService(state, policy_path)
    ref = service.secrets.put("database", secrets.token_hex(24), stack="demo")
    prepared = os.environ.get("AIDEVOPS_PREPARED_STORE")
    if prepared:
        incoming = Store(Path(prepared))
        release_files = sorted((incoming.root / "releases").glob("*.json"))
        assert release_files, "Prepared store must contain a release"
        original = incoming.release(release_files[0].stem)
        for key in {i.blob for i in original.images.values()} | set(
            original.configs.values()
        ):
            service.store.put(incoming.blob(key))
        value = original.model_dump(mode="json")
    else:
        project = root / "project"
        shutil.copytree(
            Path(__file__).resolve().parents[2] / "examples/full-stack", project
        )
        config = yaml.safe_load((project / "aidevops.yml").read_text())
        for entry in config["services"].values():
            for key in entry.get("secrets", {}):
                entry["secrets"][key] = ref
        (project / "aidevops.yml").write_text(yaml.safe_dump(config))
        key = package(project, root / "prepared", "linux/amd64")
        incoming = Store(root / "prepared")
        original = incoming.release(key)
        for blob in {i.blob for i in original.images.values()} | set(
            original.configs.values()
        ):
            service.store.put(incoming.blob(blob))
        value = original.model_dump(mode="json")
    for name, entry in value["compose"]["services"].items():
        for key, item in entry["environment"].items():
            if isinstance(item, dict):
                entry["environment"][key] = {"secret": ref}
                value["spec"]["services"][name]["secrets"][key] = ref
    value["spec"].update(soak_seconds=2)
    # An actual bounded migration job exercises dependency receipts and rollback.
    migration = json.loads(json.dumps(value["compose"]["services"]["api"]))
    migration.pop("healthcheck", None)
    migration["command"] = [
        "python",
        "-c",
        "import os,psycopg; c=psycopg.connect(host=os.environ['DB_HOST'],dbname=os.environ['DB_NAME'],user=os.environ['DB_USER'],password=os.environ['DB_PASSWORD']); c.execute('CREATE TABLE IF NOT EXISTS migration_runs (id bigserial PRIMARY KEY)'); c.execute('INSERT INTO migration_runs DEFAULT VALUES'); c.commit(); c.close()",
    ]
    value["compose"]["services"]["migrate"] = migration
    value["images"]["migrate"] = value["images"]["api"]
    value["spec"]["services"]["migrate"] = {
        "role": "job",
        "public_environment": value["spec"]["services"]["api"]["public_environment"],
        "secrets": {"DB_PASSWORD": ref},
    }
    value["compose"]["services"]["api"]["depends_on"]["migrate"] = {
        "condition": "service_completed_successfully"
    }
    base = Release.model_validate(value)
    lab = Lab(service, base, http_port)
    release = service.store.seal(base)
    initial = lab.execute(release)
    assert initial["status"] == "succeeded", initial
    assert lab.http("/write")["count"] >= 1
    yield lab
    report = os.environ.get("AIDEVOPS_INTEGRATION_REPORT")
    if report:
        atomic_write(
            Path(report),
            canonical(
                {
                    "root": str(state),
                    "policy": str(policy_path),
                    "http_port": http_port,
                    "current": service.state.stack("demo"),
                }
            ),
        )
    if os.environ.get("AIDEVOPS_KEEP_FIXTURE") == "1":
        return
    # Only fixture-created, explicitly labelled resources, on the consented disposable host.
    for container in service.runtime.containers("demo"):
        commands.run(["docker", "rm", "--force", container["Id"]])
    commands.run(["docker", "rm", "--force", "aidevops-ingress"])
    for kind in ("network", "volume"):
        names = commands.run(
            [
                "docker",
                kind,
                "ls",
                "--filter",
                "label=io.aidevops.stack=demo",
                "--format",
                "{{.Name}}",
            ]
        )
        for name in names.decode().splitlines():
            commands.run(["docker", kind, "rm", name])


def test_bluegreen_preserves_requests_and_persistent_data(lab):
    before = lab.http("/read")["count"]
    errors = []
    observed = []
    stop = threading.Event()

    def traffic():
        while not stop.wait(0.05):
            try:
                observed.append(lab.http("/read"))
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    thread = threading.Thread(target=traffic)
    thread.start()
    try:
        result = lab.execute(lab.variant("v2"))
    finally:
        stop.set()
        thread.join()
    assert result["status"] == "succeeded", result
    assert observed and not errors, errors
    assert lab.http()["version"] == "v2"
    assert lab.http("/read")["count"] == before
    verified = lab.call("verify", {"stack": "demo"})
    assert verified["success"], verified
    assert any("json" in check["assertions"] for check in verified["http_checks"])
    networks = lab.service.runtime.commands.run(
        [
            "docker",
            "network",
            "ls",
            "--filter",
            "label=io.aidevops.stack=demo",
            "--format",
            "{{.Name}}",
        ]
    )
    assert (
        len(networks.splitlines()) <= 4
    ), "Successful retirement must release old address pools"
    assert (
        len(
            [
                c
                for c in lab.service.runtime.containers("demo")
                if c["Config"]["Labels"].get("io.aidevops.role") == "scheduler"
                and c["State"]["Running"]
            ]
        )
        == 1
    )


def test_paused_worker_fails_fresh_verification_even_while_http_serves(lab):
    before = lab.call("verify", {"stack": "demo"})
    assert before["success"], before
    worker = next(s for s in before["services"] if s["service"] == "worker")
    assert (
        worker["evidence"] == "container_healthcheck" and worker["health"] == "healthy"
    )
    assert worker["log_policy_match"] is True
    container = f"ad-demo-{before['generation']}-worker"
    commands = lab.service.runtime.commands
    commands.run(["docker", "pause", container])
    try:
        result = lab.call("verify", {"stack": "demo"})
        assert result["status"] == "failed" and not result["success"], result
        assert result["http_checks"]
        worker = next(s for s in result["services"] if s["service"] == "worker")
        assert worker["reason"] == "not_running" and worker["state"] == "paused"
    finally:
        commands.run(["docker", "unpause", container])
    lab.service.runtime.wait(container)
    assert lab.call("verify", {"stack": "demo"})["success"]


def test_failed_readiness_retains_previous_release(lab):
    before = lab.service.state.stack("demo")["release"]
    result = lab.execute(lab.variant("bad", broken=True))
    assert result["status"] == "failed", result
    assert result["recovery_outcome"] == "succeeded", result
    assert lab.service.state.stack("demo")["release"] == before
    assert lab.http()["version"] != "bad"


def test_wrong_application_version_is_rejected_before_cutover(lab):
    before = lab.service.state.stack("demo")["release"]
    value = lab.service.store.release(lab.variant("wrong-contract")).model_dump(
        mode="json"
    )
    value["spec"]["verification"]["api"][0]["json_equals"][
        "/version"
    ] = "expected-other-version"
    value["spec"]["services"]["api"]["readiness_attempts"] = 2
    key = lab.service.store.seal(Release.model_validate(value))
    result = lab.execute(key)
    assert result["status"] == "failed", result
    assert result["recovery_outcome"] == "succeeded", result
    assert lab.service.state.stack("demo")["release"] == before
    assert lab.http()["version"] != "wrong-contract"


def test_rollback_uses_historical_migration_receipts(lab):
    retained = lab.service.state.stack("demo")["release"]
    assert lab.execute(lab.variant("rollback-source"))["status"] == "succeeded"

    def count():
        return lab.service.runtime.commands.run(
            [
                "docker",
                "exec",
                "ad-demo-stable-db",
                "psql",
                "-U",
                "app",
                "-d",
                "app",
                "-Atc",
                "SELECT count(*) FROM migration_runs",
            ]
        ).strip()

    before = count()
    result = lab.execute(retained, action="rollback")
    assert result["status"] == "succeeded", result
    assert count() == before


def test_old_scheduler_stays_fenced_after_docker_restart(lab):
    result = lab.execute(lab.variant("restart-proof"))
    assert result["status"] == "succeeded", result
    lab.service.runtime.commands.run(["systemctl", "restart", "docker"], timeout=90)
    for attempt in range(60):
        try:
            assert lab.http()["version"] == "restart-proof"
            break
        except Exception:
            assert attempt < 59
            time.sleep(1)
    schedulers = [
        c
        for c in lab.service.runtime.containers("demo")
        if c["Config"]["Labels"].get("io.aidevops.role") == "scheduler"
    ]
    assert len(schedulers) == 1 and schedulers[0]["State"]["Running"]


@pytest.fixture
def postgres_snapshot(lab):
    root = lab.service.root.parent
    external = os.environ.get("AIDEVOPS_TEST_SFTP") == "1"
    if external:
        password_file = Path("/root/lab-restic-password")
        password = password_file.read_text().strip()
        repository = "sftp:ad-backup:/repo/" + uuid.uuid4().hex
    else:
        password = secrets.token_hex(24)
        password_file = root / ("external-restic-password-" + uuid.uuid4().hex)
        atomic_write(password_file, password.encode())
        repository = str(root / ("repository-" + uuid.uuid4().hex))
    lab.service.runtime.commands.run(
        ["restic", "--repo", repository, "--password-file", password_file, "init"],
        env=private_environment(),
    )
    ref = lab.service.secrets.put("restic", password, stack="demo")
    policy = json.loads(lab.service.policy_path.read_text())
    policy["backup"] = {
        "repository": repository,
        "off_host": external,
        "recovery_material_external": True,
        "password_ref": ref,
    }
    atomic_write(lab.service.policy_path, canonical(policy))
    lab.service.refresh_policy()
    before = lab.http("/read")["count"]
    previous_snapshots = {
        row["snapshot"] for row in lab.call("backups", {"stack": "demo"})["backups"]
    }
    release = lab.service.state.stack("demo")["release"]
    result = lab.execute(release, action="backup")
    assert result["status"] == "succeeded", result
    snapshots = [
        row
        for row in lab.call("backups", {"stack": "demo"})["backups"]
        if row["snapshot"] not in previous_snapshots
    ]
    assert len(snapshots) == 1 and not snapshots[0]["verified"]
    lab.http("/write")
    assert lab.http("/read")["count"] == before + 1
    return release, snapshots[0], before


def test_rehearsal_leaves_live_storage_and_writes_intact(lab, postgres_snapshot):
    release, snapshot, before = postgres_snapshot
    runtime = lab.service.runtime
    stack = lab.service.state.stack("demo")
    active = runtime.inspect("container", "ad-demo-stable-db")
    result = lab.execute(release, action="rehearse", snapshot=snapshot["snapshot"])
    assert result["status"] == "succeeded", result
    assert lab.service.state.stack("demo") == stack
    assert runtime.inspect("container", "ad-demo-stable-db")["Id"] == active["Id"]
    assert lab.http("/read")["count"] == before + 1
    assert lab.call("verify", {"stack": "demo"})["success"]
    row = next(
        b
        for b in lab.service.state.backups("demo")
        if b["snapshot"] == snapshot["snapshot"]
    )
    assert row["verified"] and row["verification_action"] == "rehearse"
    assert row["operation"] == snapshot["operation"]
    assert row["verification_operation"] == result["id"]
    assert runtime.inspect("container", "ad-restore-" + result["id"][:12]) is None
    assert runtime.inspect("volume", "ad-restore-data-" + result["id"][:12]) is None
    assert not (lab.service.root / "recovery" / result["id"] / "download").exists()


def test_postgres_backup_isolated_restore_and_cutover(lab, postgres_snapshot):
    release, snapshot, before = postgres_snapshot
    result = lab.execute(release, action="restore", snapshot=snapshot["snapshot"])
    assert result["status"] == "succeeded", result
    assert lab.http("/read")["count"] == before
    assert next(
        row
        for row in lab.call("backups", {"stack": "demo"})["backups"]
        if row["snapshot"] == snapshot["snapshot"]
    )["verified"]
    assert lab.service.state.stack("demo")["definition"]["volume_overrides"]
    assert not (lab.service.root / "recovery" / result["id"] / "download").exists()


def test_systemd_resumes_after_runner_is_killed(lab):
    commands = lab.service.runtime.commands
    unit = Path("/etc/systemd/system/aidevops-integration.service")
    assert not unit.exists(), "Use a disposable host without another integration runner"
    atomic_write(
        unit,
        f"[Unit]\nAfter=docker.service\n[Service]\nExecStart={sys.executable} -m aidevops.host serve --root {lab.service.root} --policy {lab.service.policy_path}\nRestart=always\nRestartSec=1\nUMask=0077\n".encode(),
        0o644,
    )
    commands.run(["systemctl", "daemon-reload"])
    commands.run(["systemctl", "start", "aidevops-integration"])
    try:
        deadline = time.monotonic() + 240
        while lab.service.state.outstanding():
            assert time.monotonic() < deadline
            time.sleep(0.5)
        value = lab.service.store.release(lab.variant("runner-resumed")).model_dump(
            mode="json"
        )
        value["spec"]["soak_seconds"] = 12
        release = lab.service.store.seal(Release.model_validate(value))
        plan = lab.call("plan", {"release": release})
        lab.call("approve", {"plan_hash": plan["plan_hash"]})
        operation = lab.call("apply", {"plan_hash": plan["plan_hash"]})["id"]
        deadline = time.monotonic() + 240
        while lab.service.state.operation(operation)["status"] != "verifying":
            assert time.monotonic() < deadline
            assert lab.service.state.operation(operation)["status"] in {
                "queued",
                "running",
            }
            time.sleep(0.5)
        commands.run(
            [
                "systemctl",
                "kill",
                "--kill-who=main",
                "--signal=SIGKILL",
                "aidevops-integration",
            ]
        )
        while (result := lab.service.state.operation(operation))["status"] in {
            "queued",
            "running",
            "verifying",
        }:
            assert time.monotonic() < deadline
            time.sleep(0.5)
        assert result["status"] == "succeeded", lab.call(
            "status", {"operation": operation}
        )
        assert lab.http()["version"] == "runner-resumed"
        with lab.service.state.connection() as db:
            observed = [
                json.loads(row[0])["step"]
                for row in db.execute(
                    "SELECT data FROM events WHERE operation=? AND kind='step_observed'",
                    (operation,),
                )
            ]
        assert len(observed) == len(set(observed)) == 11
    finally:
        commands.run(["systemctl", "stop", "aidevops-integration"])
        unit.unlink()
        commands.run(["systemctl", "daemon-reload"])

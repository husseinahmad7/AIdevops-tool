"""Only for the manual two-VM disaster lab. Never import customer backups here."""

import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

from test_docker_runtime import Lab, lab as lab

from aidevops.models import HostPolicy
from aidevops.policy import Secrets
from aidevops.process import Commands, private_environment
from aidevops.recovery import verified_payload
from aidevops.service import HostService
from aidevops.util import atomic_write, canonical, digest, file_hash, safe_hash

ROOT = Path("/var/lib/aidevops")
LAB = Path("/var/lib/aidevops-fixture")
REPO = LAB / "repository"
PASSWORD = LAB / "password"
RECEIPT = LAB / "receipt.json"


def require_lab():
    if (
        os.geteuid() != 0
        or os.environ.get("AIDEVOPS_DISPOSABLE_HOST") != "1"
        or sys.flags.optimize
        or not PASSWORD.is_file()
    ):
        raise SystemExit(
            "Requires the disposable two-server fixture with assertions enabled"
        )


def machine():
    # Compare hardware-assigned VM identity separately from the kernel boot ID.
    return {
        "vm": file_hash(Path("/sys/class/dmi/id/product_uuid")),
        "boot": file_hash(Path("/proc/sys/kernel/random/boot_id")),
    }


def restic(*args):
    return Commands().run(
        ["restic", "--repo", REPO, "--password-file", PASSWORD, *args],
        env=private_environment(),
        timeout=900,
    )


def data_fingerprint(demo):
    # Bind the actual ordered rows, including the random marker and migration receipt.
    rows = demo.service.runtime.commands.run(
        [
            "docker",
            "exec",
            "ad-demo-stable-db",
            "psql",
            "-XAt",
            "-U",
            "app",
            "-d",
            "app",
            "-c",
            "SELECT id, version FROM events ORDER BY id; SELECT count(*) FROM migration_runs;",
        ]
    )
    return digest(rows.decode())


def test_source(request):
    require_lab()
    demo = request.getfixturevalue("lab")
    host = demo.service
    assert host.root == ROOT and not REPO.exists() and not RECEIPT.exists()
    restic("init")
    ref = host.secrets.put("restic", PASSWORD.read_text().strip(), stack="demo")
    config = host.policy.value.model_dump(mode="json")
    config["backup"] = {
        "repository": str(REPO),
        "password_ref": ref,
        "off_host": False,
        "recovery_material_external": True,
    }
    atomic_write(host.policy_path, canonical(config))
    host.refresh_policy()
    release = demo.variant("source-" + uuid.uuid4().hex)
    assert demo.execute(release)["status"] == "succeeded"
    count = demo.http("/write")["count"]
    rows = data_fingerprint(demo)
    operation = demo.execute(release, action="backup")
    assert operation["status"] == "succeeded", operation["reason"]
    (snapshot,) = host.state.backups("demo")
    assert snapshot["operation"] == operation["id"] and not snapshot["verified"]
    metadata = json.loads(snapshot["metadata"])
    assert metadata["completed_jobs"] == ["migrate"]
    assert demo.http("/write")["count"] == count + 1
    assert data_fingerprint(demo) != rows
    atomic_write(
        RECEIPT,
        canonical(
            {
                **machine(),
                "snapshot": snapshot["snapshot"],
                "metadata_digest": digest(metadata),
                "repository": metadata["repository_id"],
                "release": release,
                "operation": operation["id"],
                "rows_digest": rows,
                "count": count,
                "snapshot_unix": int(time.time()),
            }
        ),
    )
    print(
        f"Backup captured {count} rows. A later write was deliberately outside the snapshot."
    )


def recover(issuer):
    require_lab()
    start = time.monotonic()
    receipt = json.loads(RECEIPT.read_bytes())
    assert all(
        receipt[k] != value for k, value in machine().items()
    ), "Distinct VM and boot IDs required"
    assert not ROOT.exists(), "Destination must have no runner state"
    commands = Commands()
    assert not commands.run(
        ["docker", "ps", "-aq", "--filter", "label=io.aidevops.owner=aidevops"]
    ).strip()
    assert not commands.run(
        ["docker", "volume", "ls", "-q", "--filter", "label=io.aidevops.stack=demo"]
    ).strip()
    print(
        "Different VM and kernel confirmed. No prior runner state or managed workload."
    )
    snapshot = safe_hash(receipt["snapshot"])
    assert json.loads(restic("cat", "config"))["id"] == receipt["repository"]
    (remote,) = json.loads(restic("--json", "snapshots", snapshot))
    assert remote["id"] == snapshot
    assert {"aidevops", "stack:demo", "operation:" + receipt["operation"]} <= set(
        remote["tags"]
    )
    restic("--no-cache", "check", "--read-data")
    with tempfile.TemporaryDirectory(dir=LAB) as work:
        restic("restore", snapshot, "--verify", "--target", work)
        payload, metadata = verified_payload(Path(work))
        assert digest(metadata) == receipt["metadata_digest"]
        assert metadata["stack"] == "demo" and metadata["release"] == receipt["release"]
        assert metadata["operation"] == receipt["operation"]
        assert metadata["repository_id"] == receipt["repository"]
        assert metadata["repository_digest"] == digest({"repository": str(REPO)})
        source_policy = HostPolicy.model_validate_json(
            (payload / "host-policy.json").read_bytes()
        )
        assert source_policy.stacks == {"demo": "staging"}
        ROOT.mkdir(mode=0o700)
        for name in ("artifacts", "secrets"):
            shutil.copytree(payload / name, ROOT / name)
        shutil.copy2(payload / "state.sqlite", ROOT / "state.sqlite")
    # A new target owns its own identity and authority. Never install source logins,
    # trust roots, timers or approval decisions on the replacement machine.
    ref = Secrets(ROOT).put("restic", PASSWORD.read_text().strip(), stack="demo")
    ca = LAB / "directory.pem"
    atomic_write(ROOT / "ingress/acme-authority.pem", ca.read_bytes())
    policy = HostPolicy(
        host_id="replacement-" + uuid.uuid4().hex,
        stacks={"demo": "staging"},
        principals={"operator": {"stacks": ["demo"], "capabilities": ["admin"]}},
        local_only=True,
        http_port=80,
        https_port=443,
        tls={"directory": issuer, "ca_sha256": file_hash(ca)},
        backup={
            "repository": str(REPO),
            "off_host": False,
            "recovery_material_external": True,
            "password_ref": ref,
        },
    )
    assert policy.host_id != source_policy.host_id
    policy_path = LAB / "policy.json"
    atomic_write(policy_path, canonical(policy.model_dump(mode="json")))
    host = HostService(ROOT, policy_path)
    state = host.state
    (current,) = state.stacks()
    assert current["name"] == "demo" and current["release"] == receipt["release"]
    assert current["definition"] == metadata["definition"]
    assert (
        sorted(state.completed_jobs(current["release"])) == metadata["completed_jobs"]
    )
    (pending,) = state.outstanding()
    op = state.operation(pending)
    plan = state.get_plan(op["plan"])
    assert pending == receipt["operation"] and op["status"] == "running"
    assert plan.host_id == source_policy.host_id and plan.action == "backup"
    assert plan.release == current["release"] and plan.stack == "demo"
    with state.connection(transaction=True) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        db.execute("DELETE FROM approvals")
    release = host.store.release(current["release"])
    demo = Lab(host, release, policy.http_port)
    # SQLite was copied during the upload. Do not replay it or mark it successful.
    state.update(pending, status="needs_attention", reason="interrupted_source_backup")
    demo.call(
        "acknowledge",
        {
            "operation": pending,
            "observed_fingerprint": host.runtime.fingerprint("demo"),
            "reason": "Independent repository checked on replacement host. Source retired.",
        },
    )
    assert state.operation(pending)["status"] == "failed" and not state.outstanding()
    assert not state.backups("demo")
    state.backup_record(snapshot, "demo", pending, metadata)
    for key in {current["release"], current["definition"]["previous_release"]}:
        assert key and host.store.seal(host.store.release(key)) == key
    host.runtime.load_images(release)
    print(
        "Restored checksummed state and sealed images. Retired the source admission without replay."
    )
    result = demo.execute(current["release"], action="restore", snapshot=snapshot)
    assert result["status"] == "succeeded", result["reason"]
    (verified,) = state.backups("demo")
    assert verified["verified"] and verified["verification_action"] == "restore"
    assert verified["verification_operation"] == result["id"]
    assert state.stack("demo")["definition"]["volume_overrides"]
    assert demo.http("/read")["count"] == receipt["count"]
    assert (
        data_fingerprint(demo) == receipt["rows_digest"]
    ), "Restored rows or migration count differ"
    checks = demo.call("verify", {"stack": "demo"})
    assert checks["success"] and {
        item["service"] for item in checks["http_checks"]
    } == {"api", "web"}
    schedulers = [
        c
        for c in host.runtime.containers("demo")
        if c["Config"]["Labels"].get("io.aidevops.role") == "scheduler"
    ]
    assert len(schedulers) == 1 and schedulers[0]["State"]["Running"]
    print(
        f"Restored {receipt['count']} rows with exact ordered data and migration count, one scheduler and both HTTPS routes."
    )
    assert demo.http("/write")["count"] == receipt["count"] + 1
    assert demo.http("/read")["count"] == receipt["count"] + 1
    print(
        f"New write read back. Recovery checks took {time.monotonic()-start:.1f}s after download. Snapshot age {int(time.time()) - receipt['snapshot_unix']}s."
    )


if __name__ == "__main__":
    recover(sys.argv[1])

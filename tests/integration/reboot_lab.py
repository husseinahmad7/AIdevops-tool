"""Two halves of the opt-in recovery lab. Only the parent may reboot its own VM."""

import json
import os
import sys
import time
from pathlib import Path

from test_docker_runtime import Lab

from aidevops.service import HostService
from aidevops.util import atomic_write, canonical

RECEIPT = Path("/root/aidevops-boot.json")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
MARKER = "reboot-candidate"


def submit(lab, **params):
    plan = lab.call("plan", params)
    lab.call("approve", {"plan_hash": plan["plan_hash"]})
    return lab.call("apply", {"plan_hash": plan["plan_hash"]})["id"]


def until(lab, operation, wanted):
    deadline = time.monotonic() + 360
    while time.monotonic() < deadline:
        op = lab.service.state.operation(operation)
        if op["status"] == wanted:
            return op
        assert op["status"] in {"queued", "running", "verifying"}, (
            op["status"],
            op["reason"],
        )
        time.sleep(0.5)
    raise TimeoutError(f"Operation never reached {wanted}")


def start(lab):
    assert not RECEIPT.exists()
    state = lab.service.state
    (snapshot,) = state.backups("demo")
    assert snapshot["verification_action"] == "rehearse"
    before = lab.http("/read")["count"]
    lab.base.spec.soak_seconds = 90
    release = lab.variant(MARKER)
    operation = submit(lab, release=release)
    assert until(lab, operation, "verifying")["step"] == 8
    # The journal enters verification before the file provider has necessarily
    # reloaded the routes. Require both backends and the public HTTPS contracts.
    lab.service.runtime.verify_routes(
        lab.service.store.release(release),
        "r" + operation[:12],
        lab.service.policy.value,
    )
    assert lab.http()["version"] == MARKER
    atomic_write(
        RECEIPT,
        canonical(
            {
                "boot": BOOT_ID.read_text(),
                "release": release,
                "operation": operation,
                "count": before,
                "snapshot": snapshot["snapshot"],
            }
        ),
    )
    assert state.operation(operation)["status"] == "verifying"
    print("Candidate reached HTTPS soak. Deployment still in progress.")


def finish(lab):
    receipt = json.loads(RECEIPT.read_text())
    assert BOOT_ID.read_text() != receipt["boot"], "Kernel boot ID did not change"
    op = receipt["operation"]
    state = lab.service.state
    until(lab, op, "succeeded")
    stack = state.stack("demo")
    assert stack["release"] == receipt["release"]
    assert stack["definition"]["generation"] == "r" + op[:12]
    with state.connection() as db:
        events = db.execute(
            "SELECT kind, data FROM events WHERE operation=? ORDER BY sequence", (op,)
        ).fetchall()
    observed = [
        json.loads(data)["step"] for kind, data in events if kind == "step_observed"
    ]
    assert len(observed) == len(set(observed)) == 11
    assert (
        sum(
            kind == "step_intent" and json.loads(data)["step"] == "soak"
            for kind, data in events
        )
        >= 2
    ), "No evidence of interrupted and resumed verification"
    assert lab.http()["version"] == MARKER
    assert lab.http("/read")["count"] == receipt["count"]
    schedulers = [
        c
        for c in lab.service.runtime.containers("demo")
        if c["Config"]["Labels"].get("io.aidevops.role") == "scheduler"
    ]
    assert len(schedulers) == 1 and schedulers[0]["State"]["Running"]
    assert lab.call("verify", {"stack": "demo"})["success"]
    print(
        "Boot ID changed. Same operation resumed its soak, observed all 11 steps once, and retained one scheduler."
    )
    # Make the second restore fetch data without the first rehearsal's local cache.
    cache = lab.service.root / "restic-cache"
    if cache.exists():
        cache.rename(cache.with_name("cache-before-reboot-test"))
    rehearsal = submit(
        lab, release=stack["release"], action="rehearse", snapshot=receipt["snapshot"]
    )
    until(lab, rehearsal, "succeeded")
    (row,) = state.backups("demo")
    assert row["snapshot"] == receipt["snapshot"] and row["verified"]
    assert row["verification_operation"] == rehearsal
    assert state.stack("demo") == stack
    assert lab.http("/read")["count"] == receipt["count"]
    assert lab.call("verify", {"stack": "demo"})["success"]
    print(
        "Fresh SFTP rehearsal passed after reboot. Live generation and post-backup write survived."
    )


def main():
    if (
        os.geteuid() != 0
        or os.environ.get("AIDEVOPS_DISPOSABLE_HOST") != "1"
        or not Path("/root/lab-restic-password").is_file()
        or sys.flags.optimize
    ):
        raise SystemExit("Requires the disposable recovery VM with assertions enabled")
    service = HostService(Path("/var/lib/aidevops"), Path("/etc/aidevops/policy.json"))
    assert service.policy.value.tls == "provided"
    assert service.policy.value.backup.repository.startswith("sftp:ad-backup:/repo/")
    base = service.store.release(service.state.stack("demo")["release"])
    lab = Lab(service, base, service.policy.value.http_port)
    {"start": start, "finish": finish}[sys.argv[1]](lab)


if __name__ == "__main__":
    main()

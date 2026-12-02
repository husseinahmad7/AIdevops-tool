import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from aidevops.errors import OpsError
from aidevops.maintenance import garbage_collect
from aidevops.policy import Secrets
from aidevops.recovery import PostgresRecovery
from aidevops.util import canonical, digest
from conftest import request


def configure(host, **values):
    policy = json.loads(host.policy_path.read_text())
    policy.update(values)
    host.policy_path.write_bytes(canonical(policy))
    host.refresh_policy()


def test_fingerprints_are_private_stable_and_concurrent(host, tmp_path):
    data = {"PASSWORD": "guessable"}
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(lambda _: host.secrets.fingerprint_data(data), range(16))
        )
    assert len(set(results)) == 1
    assert results[0] != digest(data)
    other = tmp_path / "other"
    other.mkdir()
    assert Secrets(other).fingerprint_data(data) != results[0]
    assert host.secrets.fingerprint_data({"PASSWORD": "changed"}) != results[0]


def test_collection_pins_approvals_current_previous_and_backup(host, release_factory):
    configure(host, gc_enabled=True, keep_releases=2)
    current, previous, backup, approved, obsolete, newer, newest = [
        release_factory(str(i)) for i in range(7)
    ]
    host.state.set_stack("demo", current, {"previous_release": previous})
    host.state.backup_record("a" * 64, "demo", "fixture", {"release": backup})
    plan = request(host, "agent", "plan", {"release": approved})
    request(host, "operator", "approve", {"plan_hash": plan["plan_hash"]})
    result = garbage_collect(host)
    assert result["removed_releases"] == [obsolete]
    for key in (current, previous, backup, approved, newer, newest):
        assert host.store.release(key)


def test_uncertain_operation_blocks_collection(host, release_factory):
    configure(host, gc_enabled=True)
    plan = request(host, "agent", "plan", {"release": release_factory()})
    request(host, "operator", "approve", {"plan_hash": plan["plan_hash"]})
    op = request(host, "agent", "apply", {"plan_hash": plan["plan_hash"]})
    host.state.update(op["id"], status="needs_attention")
    with pytest.raises(OpsError, match="reconciliation"):
        garbage_collect(host)


def test_collection_preserves_recently_superseded_rollback_artifacts(
    host, release_factory
):
    configure(host, gc_enabled=True, keep_releases=2)
    first, second, third, fourth = [release_factory(str(i)) for i in range(4)]
    host.state.set_stack("demo", first, {})
    host.state.set_stack("demo", second, {"previous_release": first})
    host.state.set_stack("demo", third, {"previous_release": second})
    assert first not in garbage_collect(host)["removed_releases"]
    with host.state.connection() as db:
        db.execute(
            "UPDATE release_refs SET at=? WHERE release=?", (time.time() - 301, first)
        )
    assert first in garbage_collect(host)["removed_releases"]
    assert host.store.release(fourth)


def retention_fixture(host):
    configure(
        host,
        backup={
            "repository": "/fixture",
            "off_host": False,
            "recovery_material_external": True,
            "password_ref": "restic@" + "a" * 32,
            "keep_daily": 1,
        },
    )
    for number, date, verified in (
        (1, "2026-01-01", True),
        (2, "2026-01-02", False),
        (3, "2026-01-03", False),
    ):
        host.state.backup_record(
            str(number) * 64,
            "demo",
            "fixture",
            {"created": date + "T00:00:00Z", "repository_id": "f" * 64},
            verified,
        )
    host.state.backup_record(
        "4" * 64, "other", "fixture", {"created": "2025-01-01T00:00:00Z"}
    )
    return PostgresRecovery(
        host.state, host.store, host.secrets, host.policy, host.runtime
    )


def test_retention_protects_last_verified_and_other_stack(host):
    recovery = retention_fixture(host)
    calls = []

    def restic(args, directory):
        calls.append(args)
        return canonical(
            [{"id": str(i) * 64, "tags": ["aidevops", "stack:demo"]} for i in (1, 2, 3)]
        )

    recovery.restic = restic
    recovery.retain("demo", Path("/unused"), "fixture", "f" * 64)
    assert calls[-1] == ["forget", "2" * 64, "--prune"]
    assert {row["snapshot"] for row in host.state.backups("demo")} == {
        "1" * 64,
        "3" * 64,
    }
    assert len(host.state.backups("other")) == 1


def test_retention_refuses_changed_ownership_and_preserves_ledger(host):
    recovery = retention_fixture(host)
    recovery.restic = lambda *_: canonical([{"id": "2" * 64, "tags": ["stack:demo"]}])
    with pytest.raises(OpsError, match="ownership"):
        recovery.retain("demo", Path("/unused"), "fixture", "f" * 64)
    assert len(host.state.backups("demo")) == 3


def test_failed_remote_retention_preserves_ledger(host):
    recovery = retention_fixture(host)

    def restic(args, directory):
        if args[0] == "forget":
            raise OpsError("command_failed", "fixture")
        return canonical([{"id": "2" * 64, "tags": ["aidevops", "stack:demo"]}])

    recovery.restic = restic
    with pytest.raises(OpsError):
        recovery.retain("demo", Path("/unused"), "fixture", "f" * 64)
    assert len(host.state.backups("demo")) == 3


def test_repository_change_never_forgets_the_previous_repository(host):
    recovery = retention_fixture(host)
    host.state.backup_record(
        "5" * 64,
        "demo",
        "fixture",
        {"created": "2027-01-01T00:00:00Z", "repository_id": "e" * 64},
        verified=True,
    )
    calls = []

    def restic(args, directory):
        calls.append(args)
        return canonical(
            [{"id": str(i) * 64, "tags": ["aidevops", "stack:demo"]} for i in (1, 2, 3)]
        )

    recovery.restic = restic
    recovery.retain("demo", Path("/unused"), "fixture", "f" * 64)
    assert calls[-1] == ["forget", "2" * 64, "--prune"]
    assert "5" * 64 in {row["snapshot"] for row in host.state.backups("demo")}

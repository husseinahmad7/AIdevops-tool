"""Simulated host boundaries. Real rehearsal coverage lives in the Docker lab."""

import asyncio
from pathlib import Path

import pytest
from conftest import request
from test_maintenance import configure

from aidevops import cli, mcp_server
from aidevops.errors import OpsError
from aidevops.models import Database
from aidevops.recovery import PostgresRecovery
from aidevops.runtime import Docker
from aidevops.util import canonical, digest


@pytest.fixture
def snapshot_plan(host, release_factory):
    password = host.secrets.put("restic", "test-password", stack="demo")
    repository = "sftp:fixture@backup.example:/restic"
    configure(
        host,
        backup={
            "repository": repository,
            "off_host": True,
            "recovery_material_external": True,
            "password_ref": password,
        },
        auto_deploy=["demo"],
    )
    item = host.store.release(release_factory())
    item.spec.database = Database(service="db", name="demo")
    key = host.store.seal(item)
    host.state.set_stack("demo", key, {"generation": "current"})
    metadata = {
        "operation": "c" * 32,
        "repository_id": "d" * 64,
        "repository_digest": digest({"repository": repository}),
        "release": key,
        "stack": "demo",
        "database": "demo",
        "image": item.images["db"].image_id,
        "major": 17,
        "locale": {},
        "extensions": [],
    }
    host.state.backup_record("a" * 64, "demo", metadata["operation"], metadata)
    host.runtime.prefix = Docker.prefix
    host.runtime.inspect = lambda *_: None
    return {"release": key, "snapshot": "a" * 64, "action": "rehearse"}


def authorize(host, params):
    plan = request(host, "agent", "plan", params)
    approval = {"plan_hash": plan["plan_hash"]}
    request(host, "operator", "approve", approval)
    return request(host, "agent", "apply", approval)["id"]


def test_rehearsal_and_cutover_need_distinct_authority(host, snapshot_plan):
    rehearsal = request(host, "agent", "plan", snapshot_plan)
    restore = request(host, "agent", "plan", {**snapshot_plan, "action": "restore"})
    assert rehearsal["plan"]["recovery_details"]["live_storage_cutover"] is False
    assert restore["plan"]["recovery_details"]["live_storage_cutover"] is True
    assert rehearsal["plan_hash"] != restore["plan_hash"]
    key = {"plan_hash": rehearsal["plan_hash"]}
    with pytest.raises(OpsError, match="approval"):
        request(host, "agent", "apply", key)
    request(host, "operator", "approve", key)
    with pytest.raises(OpsError, match="approval"):
        request(host, "agent", "apply", {"plan_hash": restore["plan_hash"]})
    assert request(host, "agent", "apply", key)["status"] == "queued"


@pytest.mark.parametrize("snapshot", [None, "abc", "b" * 64])
def test_only_an_exact_snapshot_from_this_ledger_is_accepted(
    host, snapshot_plan, snapshot
):
    with pytest.raises(OpsError) as err:
        request(host, "agent", "plan", {**snapshot_plan, "snapshot": snapshot})
    assert err.value.code == "snapshot"


def test_rehearsal_preserves_original_receipt_and_never_stops_writers(
    host, snapshot_plan, monkeypatch
):
    operation = authorize(host, snapshot_plan)
    before = host.state.stack("demo")
    effects = []

    def isolate(self, op, plan, release, directory):
        effects.append("validate")
        (directory / "download").mkdir()
        (directory / "download" / "database.dump").write_bytes(b"private")

    monkeypatch.setattr(PostgresRecovery, "validate_snapshot", isolate)
    monkeypatch.setattr(
        PostgresRecovery, "discard_isolated", lambda *_: effects.append("remove")
    )
    host.executor().run(operation)
    assert effects == ["validate", "remove"]
    assert host.state.stack("demo") == before
    assert host.state.operation(operation)["status"] == "succeeded"
    assert "stop" not in host.runtime.effects and "publish" not in host.runtime.effects
    row = host.state.backups("demo")[0]
    assert row["operation"] == "c" * 32 and row["verified"]
    assert row["verification_operation"] == operation
    assert row["verified_at"] and row["verification_action"] == "rehearse"
    assert not (host.root / "recovery" / operation / "download").exists()


@pytest.mark.parametrize("when", ["queued", "running"])
def test_cancelled_rehearsal_cleans_up_without_a_receipt(
    host, snapshot_plan, monkeypatch, when
):
    operation = authorize(host, snapshot_plan)

    def cancel():
        request(host, "agent", "cancel", {"operation": operation})

    def isolate(self, op, plan, release, directory):
        assert when == "running"
        (directory / "download").mkdir()
        cancel()

    if when == "queued":
        cancel()
    monkeypatch.setattr(PostgresRecovery, "validate_snapshot", isolate)
    host.executor().run(operation)
    assert host.state.operation(operation)["status"] == "cancelled"
    assert not host.state.backups("demo")[0]["verified"]
    assert not any((host.root / "recovery" / operation).iterdir())


def test_failed_assertion_removes_only_owned_scratch_and_never_records_success(
    host, snapshot_plan, monkeypatch
):
    operation = authorize(host, snapshot_plan)
    labels = {
        "io.aidevops.operation": operation,
        "io.aidevops.owner": "aidevops",
        "io.aidevops.stack": "demo",
    }

    def isolate(self, op, plan, release, directory):
        (directory / "restore.env").write_bytes(b"private")
        (directory / "download").mkdir()
        raise OpsError("restore_assertion", "Invalid assertion")

    commands = []
    host.runtime.fence = lambda container, timeout: commands.append(container)
    host.runtime.inspect = lambda kind, _: (
        {"Config": {"Labels": labels}} if kind == "container" else {"Labels": labels}
    )
    host.runtime.commands.run = commands.append
    monkeypatch.setattr(PostgresRecovery, "validate_snapshot", isolate)
    host.executor().run(operation)
    op = host.state.operation(operation)
    assert op["status"] == "failed" and op["reason"] == "restore_assertion"
    assert commands == [
        "ad-restore-" + operation[:12],
        ["docker", "volume", "rm", "ad-restore-data-" + operation[:12]],
    ]
    assert not any((host.root / "recovery" / operation).iterdir())
    assert not host.state.backups("demo")[0]["verified"]
    assert "stop" not in host.runtime.effects


def test_foreign_scratch_volume_blocks_verification_and_requires_inspection(
    host, snapshot_plan, monkeypatch
):
    operation = authorize(host, snapshot_plan)
    monkeypatch.setattr(PostgresRecovery, "validate_snapshot", lambda *_: None)
    host.runtime.inspect = lambda kind, _: (
        {"Labels": {"io.aidevops.operation": "other"}} if kind == "volume" else None
    )
    host.runtime.commands.run = lambda *_: pytest.fail("Cannot remove unowned storage")
    host.executor().run(operation)
    op = host.state.operation(operation)
    assert op["status"] == "needs_attention" and op["reason"] == "rehearsal_cleanup"
    assert not host.state.backups("demo")[0]["verified"]


@pytest.mark.parametrize("tamper", ["repository", "tags", "manifest", "metadata"])
def test_snapshot_identity_and_integrity_fail_before_creating_resources(
    host, snapshot_plan, tamper, monkeypatch
):
    operation = authorize(host, snapshot_plan)

    def restic(self, args, directory):
        if args[0] == "cat":
            return canonical({"id": ("e" if tamper == "repository" else "d") * 64})
        if args[0] == "snapshots":
            tags = ["aidevops", "stack:demo", "operation:" + "c" * 32]
            return canonical(
                [{"id": "a" * 64, "tags": tags[:-1] if tamper == "tags" else tags}]
            )
        assert args[0] == "restore"
        target = Path(args[3])
        files = {
            "metadata.json": b"{}",
            "database.dump": b"dump",
            "globals.sql": b"",
            "state.sqlite": b"",
            "host-policy.json": b"{}",
        }
        import hashlib

        for name, data in files.items():
            (target / name).write_bytes(data)
        checksums = {
            name: hashlib.sha256(data).hexdigest() for name, data in files.items()
        }
        if tamper == "manifest":
            del checksums["database.dump"]
        (target / "checksums.json").write_bytes(canonical(checksums))

    monkeypatch.setattr(PostgresRecovery, "restic", restic)
    host.runtime.commands.run = lambda *_: pytest.fail("No Docker mutation expected")
    host.executor().run(operation)
    assert host.state.operation(operation)["reason"] == {
        "repository": "backup_repository",
        "manifest": "backup_integrity",
    }.get(tamper, "backup_identity")
    assert not host.state.backups("demo")[0]["verified"]


def test_cli_and_mcp_rehearse_use_current_host_release_without_upload(
    monkeypatch, tmp_path
):
    class Client:
        host_info = {"capabilities": ["read", "plan", "apply"]}

        def call(self, method, params, **_):
            if method == "inspect":
                return {"stack": {"release": "b" * 64}}
            assert method == "plan" and params == {
                "action": "rehearse",
                "release": "b" * 64,
                "snapshot": "a" * 64,
            }
            return {"plan_hash": "c" * 64}

    for module in (cli, mcp_server):
        monkeypatch.setattr(module, "target_client", lambda *_: Client())
        monkeypatch.setattr(
            module, "upload", lambda *_: pytest.fail("No local store or upload")
        )
    args = cli.parser().parse_args(
        ["rehearse", "--target", "staging", "--stack", "demo", "--snapshot", "a" * 64]
    )
    assert cli.execute(args) == {"plan_hash": "c" * 64}
    server = mcp_server.create_server(tmp_path / "inventory", tmp_path / "store")
    result = asyncio.run(
        server.call_tool(
            "plan_operation",
            {
                "target": "staging",
                "action": "rehearse",
                "release": "b" * 64,
                "snapshot": "a" * 64,
            },
        )
    )
    assert "c" * 64 in str(result)
    assert not (tmp_path / "store").exists()

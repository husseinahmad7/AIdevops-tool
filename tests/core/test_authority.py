import json
import time

import pytest

from aidevops.errors import OpsError
from aidevops.util import canonical
from conftest import request


def plan(host, release_factory, **kwargs):
    return request(host, "agent", "plan", {"release": release_factory(**kwargs)})[
        "plan_hash"
    ]


def test_agent_cannot_self_approve_or_relabel_production(host, release_factory):
    key = plan(host, release_factory)
    assert host.state.get_plan(key).environment == "production"
    with pytest.raises(OpsError, match="approve"):
        request(host, "agent", "approve", {"plan_hash": key})
    with pytest.raises(OpsError, match="parameters"):
        request(
            host,
            "agent",
            "apply",
            {"plan_hash": key, "approved": True, "environment": "development"},
        )
    with pytest.raises(OpsError, match="approval"):
        request(host, "agent", "apply", {"plan_hash": key})


def test_admission_consumes_approval_and_retries_same_operation(host, release_factory):
    key = plan(host, release_factory)
    request(host, "operator", "approve", {"plan_hash": key})
    before = host.state.generation()
    first = request(host, "agent", "apply", {"plan_hash": key})
    host.runtime.observed = "changed-by-admitted-operation"
    second = request(host, "agent", "apply", {"plan_hash": key})
    assert first["id"] == second["id"]
    assert host.state.generation() == before + 1
    with pytest.raises(OpsError):
        request(host, "agent", "apply", {"plan_hash": key}, request_id="b" * 32)


def test_expired_approval_and_secret_drift_do_not_admit(host, release_factory):
    ref = request(
        host,
        "operator",
        "secret_put",
        {"stack": "demo", "name": "database", "value": "top-secret"},
    )["reference"]
    key = plan(host, release_factory, secret_ref=ref)
    request(host, "operator", "approve", {"plan_hash": key})
    with host.state.connection() as db:
        db.execute("UPDATE approvals SET expires=?", (time.time() - 1,))
    with pytest.raises(OpsError, match="approval"):
        request(host, "agent", "apply", {"plan_hash": key})
    request(host, "operator", "approve", {"plan_hash": key})
    (host.secrets.root / ref).write_text("modified-secret")
    with pytest.raises(OpsError, match="Secret data changed"):
        request(host, "agent", "apply", {"plan_hash": key})
    assert host.state.generation() == 0


def test_read_principal_cannot_apply_and_scope_cannot_cross_stacks(
    host, release_factory
):
    key = plan(host, release_factory)
    request(host, "operator", "approve", {"plan_hash": key})
    with pytest.raises(OpsError, match="apply"):
        request(host, "observer", "apply", {"plan_hash": key})
    with pytest.raises(OpsError, match="scope"):
        request(host, "agent", "inspect", {"stack": "other"})


def test_diagnostic_events_do_not_invalidate_deployment_generation(
    host, release_factory
):
    key = plan(host, release_factory)
    host.state.event(None, "observed", {"result": "unknown"})
    request(host, "operator", "approve", {"plan_hash": key})
    assert request(host, "agent", "apply", {"plan_hash": key})["status"] == "queued"


def test_policy_change_invalidates_approval(host, release_factory):
    key = plan(host, release_factory)
    request(host, "operator", "approve", {"plan_hash": key})
    value = json.loads(host.policy_path.read_text())
    value["approval_seconds"] = 400
    host.policy_path.write_bytes(canonical(value))
    with pytest.raises(OpsError, match="policy changed"):
        request(host, "agent", "apply", {"plan_hash": key})


def test_uploaded_executable_cannot_bypass_compose_validator(host, release_factory):
    release = host.store.release(release_factory()).model_dump(mode="json")
    release["compose"]["services"]["web"]["privileged"] = True
    with pytest.raises(OpsError, match="unsupported"):
        request(host, "agent", "seal", {"release": release})


def test_known_secret_reference_cannot_cross_stack_scope(host, release_factory):
    ref = request(
        host,
        "operator",
        "secret_put",
        {"stack": "other", "name": "database", "value": "other-stack-password"},
    )["reference"]
    with pytest.raises(OpsError) as failure:
        request(host, "agent", "plan", {"release": release_factory(secret_ref=ref)})
    assert failure.value.code == "secret_scope"


def test_provider_credentials_cannot_be_mounted_into_applications(
    host, release_factory
):
    ref = request(
        host,
        "operator",
        "secret_put",
        {"stack": "demo", "name": "restic", "value": "provider-password"},
    )["reference"]
    policy = json.loads(host.policy_path.read_text())
    policy["backup"] = {
        "repository": "s3:https://backup.example/repo",
        "off_host": True,
        "recovery_material_external": True,
        "password_ref": ref,
    }
    host.policy_path.write_bytes(canonical(policy))
    with pytest.raises(OpsError) as failure:
        request(host, "agent", "plan", {"release": release_factory(secret_ref=ref)})
    assert failure.value.code == "secret_purpose"


@pytest.mark.parametrize("method", ["plan", "seal"])
def test_artifact_quota_also_bounds_nonexecuting_writes(host, release_factory, method):
    key = release_factory()
    # Sparse data exercises logical quota without allocating a large test file.
    with (host.store.blobs / "quota-fixture").open("wb") as stream:
        stream.truncate(host.policy.value.max_artifact_bytes)
    params = {
        "release": (
            key if method == "plan" else host.store.release(key).model_dump(mode="json")
        )
    }
    with pytest.raises(OpsError) as failure:
        request(host, "agent", method, params)
    assert failure.value.code == "artifact_quota"
    with host.state.connection() as db:
        assert db.execute("SELECT count(*) FROM plans").fetchone()[0] == 0


@pytest.mark.parametrize("other", ["demo--ops", "demo-"])
def test_ambiguous_traefik_prefix_cannot_be_planned_or_admitted(
    host, release_factory, other
):
    release = release_factory()
    key = request(host, "agent", "plan", {"release": release})["plan_hash"]
    request(host, "operator", "approve", {"plan_hash": key})
    host.state.set_stack(other, release, {"generation": "r1"})
    for method, params in [
        ("plan", {"release": release}),
        ("apply", {"plan_hash": key}),
    ]:
        with pytest.raises(OpsError) as failure:
            request(host, "agent", method, params)
        assert failure.value.code == "route_namespace"
    assert not host.state.outstanding()


def test_concurrent_change_during_plan_cannot_be_bound_to_new_generation(
    host, release_factory
):
    def change(*_, **__):
        with host.state.connection() as db:
            db.execute("UPDATE meta SET value=value+1 WHERE key='generation'")

    host.runtime.preflight = change
    with pytest.raises(OpsError) as error:
        plan(host, release_factory)
    assert error.value.code == "stale_generation"
    with host.state.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0

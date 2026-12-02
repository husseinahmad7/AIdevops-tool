import pytest

from aidevops.errors import OpsError
from aidevops.service import HostService
from conftest import request


def admit(host, release, request_id="a" * 32):
    key = request(host, "agent", "plan", {"release": release})["plan_hash"]
    request(host, "operator", "approve", {"plan_hash": key})
    return request(host, "agent", "apply", {"plan_hash": key}, request_id=request_id)[
        "id"
    ]


def test_execute_persists_terminal_observations_and_reconnects(host, release_factory):
    release = release_factory()
    operation = admit(host, release)
    host.executor().run(operation)
    assert host.state.operation(operation)["status"] == "succeeded"
    assert host.state.stack("demo")["release"] == release
    reopened = HostService(
        host.root, host.policy_path, runtime=host.runtime, trusted_test=True
    )
    assert (
        request(reopened, "observer", "status", {"operation": operation})[
            "action_outcome"
        ]
        == "succeeded"
    )


def test_failed_rollout_remains_failed_after_successful_recovery(host, release_factory):
    first = release_factory("v1")
    initial = admit(host, first)
    host.executor().run(initial)
    second = release_factory("v2")
    operation = admit(host, second, request_id="b" * 32)
    host.runtime.fail = "verify"
    host.executor().run(operation)
    result = request(host, "observer", "status", {"operation": operation})
    assert result["status"] == "failed"
    assert result["action_outcome"] == "failed"
    assert result["recovery_outcome"] == "succeeded"
    assert host.state.stack("demo")["release"] == first
    assert (
        host.runtime.routes()["http"]["routers"]["other--web"]["release"] == "untouched"
    )


def test_job_uncertainty_stops_automatic_replay(host, release_factory):
    operation = admit(host, release_factory())
    host.runtime.fail = "jobs"
    host.executor().run(operation)
    assert host.state.operation(operation)["status"] == "needs_attention"
    assert "publish" not in host.runtime.effects
    assert "stop" not in host.runtime.effects


def test_stable_changes_block_even_after_failed_first_release(host, release_factory):
    operation = admit(host, release_factory())
    host.runtime.fail = "http"
    host.executor().run(operation)
    assert host.state.operation(operation)["status"] == "failed"
    assert host.state.stack("demo") is None
    changed = release_factory("v2", stable_image="db-v2")
    with pytest.raises(OpsError, match="Stable resource"):
        request(host, "agent", "plan", {"release": changed})


def test_resume_skips_observed_steps_and_handles_unobserved_step(host, release_factory):
    operation = admit(host, release_factory())
    host.state.update(operation, step=1, status="running")
    host.executor().run(operation)
    assert "images" not in host.runtime.effects
    assert host.state.operation(operation)["status"] == "succeeded"


def test_cancellation_recovers_at_boundary(host, release_factory):
    operation = admit(host, release_factory())
    request(host, "agent", "cancel", {"operation": operation})
    host.executor().run(operation)
    result = host.state.operation(operation)
    assert result["status"] == "cancelled"
    assert result["action_outcome"] == "cancelled"
    assert "images" not in host.runtime.effects

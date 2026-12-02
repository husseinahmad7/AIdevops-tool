import sys

import pytest

from aidevops.errors import OpsError
from aidevops.process import Commands
from aidevops.runtime import Docker


@pytest.mark.parametrize("api_version", ["1.47", None, "invalid"])
def test_unsupported_gateway_api_is_rejected_before_effects(
    host, release_factory, api_version
):
    class UnsupportedEngine:
        def json(self, args):
            return {"Components": [{"Name": "Engine"}], "ApiVersion": api_version}

        def run(self, args):
            pytest.fail("Unsupported engine must be rejected before other commands")

    runtime = Docker(host.root, host.store, host.secrets, commands=UnsupportedEngine())
    with pytest.raises(OpsError) as failure:
        runtime.preflight(host.store.release(release_factory()), host.policy.value)
    assert failure.value.code == "docker_version"


def test_preflight_rejects_unowned_data_before_mutation(host, release_factory):
    runtime = Docker(host.root, host.store, host.secrets)
    seen = []

    class ReadOnlyCommands:
        def json(self, args):
            assert args[:2] == ["docker", "version"]
            return {
                "Components": [{"Name": "Engine"}],
                "Os": "linux",
                "Arch": "amd64",
                "ApiVersion": "1.48",
            }

        def run(self, args):
            if args == ["docker", "network", "connect", "--help"]:
                return b"--gw-priority"
            assert args[:3] == ["docker", "compose", "version"]
            seen.append(args)
            return b"v2"

    runtime.commands = ReadOnlyCommands()
    runtime.inspect = lambda kind, name: {"Labels": {}} if kind == "volume" else None
    with pytest.raises(OpsError, match="implicit adoption"):
        runtime.preflight(
            host.store.release(release_factory()), host.policy.value, capacity=False
        )
    assert seen


def test_large_child_output_is_a_failure_without_leaking_content():
    with pytest.raises(OpsError) as failure:
        Commands().run(
            [sys.executable, "-c", "import sys; sys.stdout.write('private' * 1300000)"]
        )
    assert failure.value.code == "output_limit"
    assert "private" not in str(failure.value)


def test_failed_child_output_does_not_expose_secrets():
    with pytest.raises(OpsError) as failure:
        Commands().run(
            [sys.executable, "-c", "import sys; print('test-password'); sys.exit(1)"]
        )
    assert failure.value.code == "command_failed"
    assert "test-password" not in str(failure.value)


def test_timeout_stops_a_child_and_never_reports_success():
    with pytest.raises(OpsError) as failure:
        Commands().run(
            [sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.05
        )
    assert failure.value.code == "command_unavailable"


def test_log_capture_includes_stderr_when_requested():
    result = Commands().run(
        [
            sys.executable,
            "-c",
            "import sys; print('out'); print('error', file=sys.stderr)",
        ],
        combine_output=True,
    )
    assert b"out" in result and b"error" in result


def test_declared_worker_drain_is_not_cut_short_by_default_command_timeout(host):
    from aidevops.runtime import OWNER

    calls = []
    info = {"Config": {"Labels": {OWNER: "aidevops"}}, "State": {"Running": True}}

    class StopCommands:
        def run(self, args, *, timeout=300, **_):
            calls.append(args)
            if args[:3] == ["docker", "container", "stop"]:
                assert timeout == 630
                info["State"]["Running"] = False
            if args[:3] == ["docker", "container", "rm"]:
                assert not info["State"]["Running"]
            return b""

    runtime = Docker(host.root, host.store, host.secrets, commands=StopCommands())
    runtime.inspect = lambda *_: info
    runtime.fence("owned-worker", 600)
    assert calls[0][:3] == ["docker", "container", "update"]
    assert calls[-1][:3] == ["docker", "container", "rm"]

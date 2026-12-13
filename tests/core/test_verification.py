import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from aidevops.errors import OpsError
from aidevops.executor import host_lock
from aidevops.models import HttpCheck, Release, StackSpec
from aidevops.runtime import Docker, GENERATION, OWNER, ROLE, SERVICE, STACK
from aidevops.util import canonical, digest
from aidevops.verification import assert_response, probe
from conftest import request
from test_executor import admit


@pytest.fixture
def http_endpoint():
    requests = []
    routes = {
        "/health": (
            200,
            {"Content-Type": "application/json"},
            b'{"version":"v1","schema":79}',
        ),
        "/asset.js": (200, {}, b"console.log('v1');\n"),
        "/redirect": (302, {"Location": "/health"}, b""),
        "/large": (200, {}, b"private-response" * 10),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, dict(self.headers)))
            if self.path == "/slowheaders":
                try:
                    self.wfile.write(b"HTTP/1.0 200 OK\r\n")
                    for _ in range(10):
                        time.sleep(0.05)
                        self.wfile.write(b"X-Slow: value\r\n")
                    requests.append(("headers_completed", {}))
                    self.wfile.write(b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if self.path == "/truncated":
                self.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Length: 20\r\n\r\nshort")
                return
            status, headers, body = routes[self.path]
            if (
                self.path != "/api/rawdata"
                and self.headers.get("Host") != "app.example"
            ):
                status = 400
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.02), daemon=True
    )
    thread.start()
    yield server.server_port, routes, requests
    server.shutdown()
    server.server_close()
    thread.join()


def test_real_http_checks_host_version_schema_and_asset_bytes(http_endpoint):
    port, _, requests = http_endpoint
    check = HttpCheck(
        path="/health",
        headers={"content-type": "application/json"},
        json_equals={"/version": "v1", "/schema": 79},
    )
    result = probe("127.0.0.1", port, "app.example", check)
    assert result["assertions"] == ["status", "headers", "json"]
    assert "version" not in json.dumps(result)
    asset = HttpCheck(
        path="/asset.js",
        body_sha256=hashlib.sha256(b"console.log('v1');\n").hexdigest(),
    )
    probe("127.0.0.1", port, "app.example", asset)
    with pytest.raises(OpsError, match="checksum"):
        probe(
            "127.0.0.1",
            port,
            "app.example",
            asset.model_copy(update={"body_sha256": "0" * 64}),
        )
    assert requests[0][1]["Accept-Encoding"] == "identity"
    assert requests[0][1]["Cache-Control"] == "no-cache"


def test_redirect_is_not_followed_and_bodies_are_bounded(http_endpoint):
    port, _, requests = http_endpoint
    with pytest.raises(OpsError) as failure:
        probe("127.0.0.1", port, "app.example", HttpCheck(path="/redirect"))
    assert failure.value.code == "http_status"
    assert [path for path, _ in requests] == ["/redirect"]
    with pytest.raises(OpsError) as failure:
        probe("127.0.0.1", port, "app.example", HttpCheck(path="/large", max_bytes=8))
    assert failure.value.code == "http_body_limit"
    assert "private-response" not in str(failure.value)


def test_slow_headers_cannot_extend_deadline_and_truncated_body_fails(http_endpoint):
    port, _, requests = http_endpoint
    with pytest.raises(OpsError):
        probe(
            "127.0.0.1",
            port,
            "app.example",
            HttpCheck(path="/slowheaders"),
            deadline=time.monotonic() + 0.15,
        )
    assert not any(path == "headers_completed" for path, _ in requests)
    with pytest.raises(OpsError) as failure:
        probe("127.0.0.1", port, "app.example", HttpCheck(path="/truncated"))
    assert failure.value.code == "http_body_incomplete"


@pytest.mark.parametrize(
    "body,pointer,expected",
    [
        (b'{"version":"private-value"}', "/version", "v1"),
        (b'{"ready":true}', "/ready", 1),
        (b'{"version":"v1","version":"v2"}', "/version", "v2"),
        (b'{"value":NaN}', "/value", None),
        (b'{"value":1e9999}', "/value", 1.0),
        (b'{"value":[]}', "/value/01", None),
        (b"private-response", "/version", "v1"),
    ],
)
def test_bad_json_fails_without_exposing_body(body, pointer, expected):
    with pytest.raises(OpsError) as failure:
        assert_response(
            HttpCheck(path="/health", json_equals={pointer: expected}), 200, [], body
        )
    assert failure.value.code == "http_json"
    assert "private" not in str(failure.value)


def test_rfc6901_arrays_and_duplicate_release_headers():
    check = HttpCheck(path="/health", json_equals={"/a~1b/~0items/0": "v1"})
    assert_response(
        check,
        200,
        [("X-Aidevops-Release", "r1")],
        b'{"a/b":{"~items":["v1"]}}',
        generation="r1",
    )
    with pytest.raises(OpsError, match="generation"):
        assert_response(
            check,
            200,
            [("X-Aidevops-Release", "r1"), ("x-aidevops-release", "r1")],
            b"{}",
            generation="r1",
        )


def test_routed_verification_needs_two_full_sweeps_and_checks_application(
    http_endpoint, host, release_factory, monkeypatch
):
    import aidevops.runtime as module

    port, routes, requests = http_endpoint
    release = host.store.release(release_factory())
    release.spec.services["web"].domain = "app.example"
    release.spec.verification = {
        "web": [HttpCheck(path="/health", json_equals={"/version": "v1"})]
    }
    runtime = Docker(host.root, host.store, host.secrets)
    policy = host.policy.value.model_copy(
        update={"tls": False, "admin_port": port, "http_port": port}
    )
    runtime.publish(release, "r1", policy)
    routes["/api/rawdata"] = (
        200,
        {},
        canonical(
            {
                "routers": {"demo--web@file": {"status": "enabled"}},
                "services": {
                    "demo--web@file": {
                        "loadBalancer": {
                            "servers": [{"url": "http://ad-demo-r1-web:8000"}]
                        }
                    }
                },
            },
        ),
    )
    routes["/health"][1]["X-Aidevops-Release"] = "r1"
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    observed = runtime.verify_routes(release, "r1", policy, attempts=2)
    assert any("json" in check["assertions"] for check in observed)
    assert len([path for path, _ in requests if path == "/api/rawdata"]) == 2
    routes["/health"] = (
        200,
        {"X-Aidevops-Release": "r1"},
        b'{"version":"private-bad-version"}',
    )
    with pytest.raises(OpsError) as failure:
        runtime.verify_routes(release, "r1", policy, attempts=2)
    assert failure.value.code == "http_json"
    assert "private" not in str(failure.value)

    runtime.routes_path.write_bytes(
        canonical({"http": {"routers": {}, "services": {}, "middlewares": {}}})
    )
    with pytest.raises(OpsError, match="Stored routes"):
        runtime.verify_routes(release, "r1", policy, attempts=2)


@pytest.mark.parametrize(
    "value",
    [
        {"path": "https://other.example/"},
        {"path": "//other.example/"},
        {"path": "/bad\r\nHost: other"},
        {"path": "/fragment#part"},
        {"path": "/", "max_bytes": 2**22},
        {"path": "/", "json_equals": {"/bad~2": 1}},
        {"path": "/", "headers": {"Set-Cookie": "secret"}},
        {"path": "/", "headers": {"X-Version": "1", "x-version": "2"}},
        {"path": "/", "request_headers": {"Authorization": "secret"}},
    ],
)
def test_verification_contract_rejects_unsafe_or_unbounded_inputs(value):
    with pytest.raises(ValidationError):
        HttpCheck.model_validate(value)


def test_old_sealed_release_hash_is_preserved_and_host_validates_targets(
    host, release_factory
):
    key = release_factory()
    original = host.store.release(key).model_dump(mode="json")
    assert "verification" not in original["spec"]
    assert digest(Release.model_validate(original).model_dump(mode="json")) == key
    for target in ("missing", "db"):
        value = json.loads(canonical(original))
        value["spec"]["verification"] = {target: [{"path": "/health"}]}
        with pytest.raises(ValidationError):
            request(host, "agent", "seal", {"release": value})
    value["spec"]["verification"] = {
        "web": [{"path": "/health", "json_equals": {"/version": "v1"}}]
    }
    sealed = request(host, "agent", "seal", {"release": value})["release"]
    assert sealed != key
    assert host.store.release(sealed).spec.verification["web"][0].json_equals == {
        "/version": "v1"
    }


def test_staged_checks_bind_owned_generation_and_preserve_host_header(
    host, release_factory, monkeypatch
):
    import aidevops.runtime as module

    release = host.store.release(release_factory())
    release.spec.verification = {
        "web": [HttpCheck(path="/version", json_equals={"/version": "v1"})]
    }
    release.spec.services["web"].readiness_attempts = 1
    runtime = Docker(host.root, host.store, host.secrets)
    info = {
        "Config": {
            "Labels": {
                OWNER: "aidevops",
                STACK: "demo",
                SERVICE: "web",
                GENERATION: "r1",
            }
        },
        "NetworkSettings": {
            "Networks": {"ad-demo-r1-ingress": {"IPAddress": "172.18.0.4"}}
        },
    }
    runtime.inspect = lambda *_: info
    calls = []

    def observe(address, port, domain, check, **kwargs):
        calls.append((address, port, domain, check.path))
        assert_response(
            check,
            200,
            [],
            b'{"version":"wrong-version"}',
            readiness=kwargs["readiness"],
        )

    monkeypatch.setattr(module, "probe", observe)
    with pytest.raises(OpsError, match="JSON"):
        runtime.verify_staged(release, "r1", "web", "ad-demo-r1-web")
    assert calls == [
        ("172.18.0.4", 8000, "demo.example", "/health"),
        ("172.18.0.4", 8000, "demo.example", "/version"),
    ]
    info["Config"]["Labels"][GENERATION] = "r0"
    with pytest.raises(OpsError, match="ownership"):
        runtime.verify_staged(release, "r1", "web", "ad-demo-r1-web")
    assert len(calls) == 2


def test_host_plan_exposes_changed_verification_for_review(host, release_factory):
    first = release_factory()
    operation = admit(host, first)
    host.executor().run(operation)
    release = host.store.release(first)
    release.spec.verification = {
        "web": [HttpCheck(path="/health", json_equals={"/version": "v1"})]
    }
    second = host.store.seal(release)
    plan = request(host, "agent", "plan", {"release": second})
    changes = plan["plan"]["service_changes"]
    assert len(changes) == 1
    assert changes[0]["service"] == "web"
    assert changes[0]["before"]["verification"] == []
    assert changes[0]["after"]["verification"][0]["json_equals"] == {"/version": "v1"}


def active_stack(host, release_factory):
    key = release_factory()
    operation = admit(host, key)
    host.executor().run(operation)
    release = host.store.release(key)
    generation = host.state.stack("demo")["definition"]["generation"]
    containers = [
        {
            "Config": {
                "Labels": {
                    OWNER: "aidevops",
                    STACK: "demo",
                    SERVICE: name,
                    ROLE: service.role,
                    GENERATION: "stable" if service.role == "stateful" else generation,
                }
            },
            "Id": name,
            "Image": release.images[name].image_id,
            "State": {"Running": True, "Status": "running"},
        }
        for name, service in release.spec.services.items()
    ]
    host.runtime.containers = lambda _: containers
    host.runtime.local_image_id = lambda image: image
    return key, operation, containers


def test_fresh_observation_can_fail_after_successful_deploy_without_rewriting_receipt(
    host, release_factory
):
    _, operation, containers = active_stack(host, release_factory)
    report = request(host, "observer", "verify", {"stack": "demo"})
    assert report["status"] == "passed" and report["success"]
    assert report["http_checks"]
    assert report["services"][0]["evidence"] == "process_running_only"
    containers[0]["State"]["Health"] = {"Status": "unhealthy"}
    report = request(host, "observer", "verify", {"stack": "demo"})
    assert report["status"] == "failed" and not report["success"]
    assert (
        request(host, "observer", "status", {"operation": operation})["action_outcome"]
        == "succeeded"
    )
    assert {
        "release",
        "generation",
        "observed_fingerprint",
        "started_at",
        "observed_at",
    } <= report.keys()


def test_observation_unknown_on_missing_busy_or_changed_runtime(host, release_factory):
    assert (
        request(host, "observer", "verify", {"stack": "demo"})["reason"]
        == "stack_missing"
    )
    active_stack(host, release_factory)
    with host_lock(host.root):
        report = request(host, "observer", "verify", {"stack": "demo"})
    assert report["reason"] == "host_busy" and not report["success"]
    old = host.runtime.verify_routes

    def changed(*args, **kwargs):
        host.runtime.observed = "changed"
        return old(*args, **kwargs)

    host.runtime.verify_routes = changed
    report = request(host, "observer", "verify", {"stack": "demo"})
    assert report["status"] == "unknown" and report["reason"] == "observation_changed"


def test_verify_has_no_cross_stack_or_caller_selected_probe_authority(host):
    with pytest.raises(OpsError):
        request(host, "observer", "verify", {"stack": "other"})
    with pytest.raises(OpsError, match="parameters"):
        request(
            host, "observer", "verify", {"stack": "demo", "url": "http://elsewhere"}
        )


def test_process_crash_during_http_observation_is_unknown(host, release_factory):
    _, _, containers = active_stack(host, release_factory)
    old = host.runtime.verify_routes

    def crashed(*args, **kwargs):
        containers[0]["State"]["Running"] = False
        return old(*args, **kwargs)

    host.runtime.verify_routes = crashed
    report = request(host, "observer", "verify", {"stack": "demo"})
    assert report["status"] == "unknown" and not report["success"]
    assert report["reason"] == "observation_changed"


@pytest.mark.parametrize("success,exit_code", [(True, 0), (False, 2)])
def test_cli_verification_exit_status(monkeypatch, capsys, success, exit_code):
    import aidevops.cli as module

    monkeypatch.setattr(
        "sys.argv", ["aidevops", "verify", "--target", "production", "--stack", "demo"]
    )
    monkeypatch.setattr(
        module,
        "execute",
        lambda _: {"success": success, "status": "passed" if success else "unknown"},
    )
    assert module.main() == exit_code
    assert json.loads(capsys.readouterr().out)["data"]["success"] is success


def test_http_verification_targets_are_only_http_services():
    with pytest.raises(ValidationError):
        StackSpec(
            stack="demo",
            services={"worker": {"role": "worker"}},
            verification={"worker": [{"path": "/"}]},
        )


@pytest.mark.parametrize(
    "status,flag",
    [("paused", "Paused"), ("restarting", "Restarting"), ("dead", "Dead")],
)
def test_inactive_services_fail_despite_running_flag_and_healthy_result(
    host, release_factory, status, flag, monkeypatch
):
    key, _, containers = active_stack(host, release_factory)
    containers[0]["State"].update(
        {"Status": status, flag: True, "Health": {"Status": "healthy"}}
    )
    result = request(host, "observer", "verify", {"stack": "demo"})
    assert result["status"] == "failed" and not result["success"]
    assert result["services"][0]["reason"] == "not_running"
    runtime = Docker(host.root, host.store, host.secrets)
    runtime.containers = lambda _: containers
    with pytest.raises(OpsError) as error:
        runtime.check_services(host.store.release(key), result["generation"])
    assert error.value.code == "not_running"
    runtime.inspect = lambda *_: containers[0]
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(OpsError):
        runtime.wait("worker", attempts=1, condition="service_started")


def test_overlapping_schedulers_fail_verification_but_http_can_overlap(
    host, release_factory
):
    import copy
    from aidevops.runtime import live_services

    key, _, containers = active_stack(host, release_factory)
    release = host.store.release(key)
    generation = host.state.stack("demo")["definition"]["generation"]
    web = next(c for c in containers if c["Config"]["Labels"][SERVICE] == "web")
    old = copy.deepcopy(web)
    old["Id"] = "previous"
    old["Config"]["Labels"][GENERATION] = "older"
    containers.append(old)
    assert all(
        item["success"]
        for item in live_services(host.runtime, release, generation, containers)
    )
    release.spec.services["web"].role = "scheduler"
    for c in (old, web):
        c["Config"]["Labels"][ROLE] = "scheduler"
    services = live_services(host.runtime, release, generation, containers)
    assert (
        next(s for s in services if s["service"] == "web")["reason"]
        == "unfenced_worker"
    )


def test_verify_uses_two_snapshots_and_only_reports_log_policy_match(
    host, release_factory, monkeypatch
):
    from aidevops.runtime import LOG_OPTIONS

    _, _, containers = active_stack(host, release_factory)
    calls = []

    def snapshot(stack):
        calls.append(stack)
        return containers

    host.runtime.containers = snapshot
    monkeypatch.setattr(
        host.state, "completed_jobs", lambda _: pytest.fail("No jobs in the stack")
    )
    for c in containers:
        c["HostConfig"] = {
            "LogConfig": {
                "Type": "local",
                "Config": {**LOG_OPTIONS, "unrelated": "withheld-input"},
            }
        }
    containers[1]["HostConfig"]["LogConfig"]["Config"]["max-file"] = "99"
    result = request(host, "observer", "verify", {"stack": "demo"})
    assert calls == ["demo", "demo"]
    assert [s["log_policy_match"] for s in result["services"]] == [True, False]
    assert "withheld-input" not in json.dumps(result)


def test_docker_failure_means_observation_unknown(host, release_factory):
    active_stack(host, release_factory)

    def unavailable(*_):
        raise OpsError("command_failed", "private Docker response")

    host.runtime.containers = unavailable
    result = request(host, "observer", "verify", {"stack": "demo"})
    assert result["status"] == "unknown" and not result["success"]
    assert "private" not in json.dumps(result)

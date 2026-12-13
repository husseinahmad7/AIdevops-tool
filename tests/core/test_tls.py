import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aidevops.errors import OpsError
from aidevops.models import HostPolicy, HttpCheck
from aidevops.process import Commands
from aidevops.runtime import CERT_SOURCE, Docker
from aidevops.verification import probe


def test_real_tls_requires_both_trust_and_matching_hostname(tmp_path, monkeypatch):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    Commands().run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
            "-keyout",
            key,
            "-out",
            cert,
        ]
    )

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.send_header("X-Aidevops-Release", "r1")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()

    def observe(host):
        return probe(
            host,
            server.server_port,
            "localhost",
            HttpCheck(path="/health"),
            tls=True,
            generation="r1",
        )

    try:
        with pytest.raises(OpsError) as failure:
            observe("localhost")
        assert failure.value.code == "http_tls_certificate"
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        with pytest.raises(OpsError) as failure:
            observe("127.0.0.1")
        assert failure.value.code == "http_tls_certificate"
        assert observe("localhost")["assertions"] == ["status", "release_header"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_certificate_mode_is_host_controlled_and_read_only(
    host, release_factory, monkeypatch
):
    runtime = Docker(host.root, host.store, host.secrets)
    release = host.store.release(release_factory())
    values = host.policy.value.model_dump(mode="json")
    values["tls"] = "provided"
    provided = HostPolicy.model_validate(values)
    with pytest.raises(OpsError, match="certificate"):
        runtime.ensure_ingress(release, provided)
    with pytest.raises(OpsError, match="maintenance"):
        runtime.check_certificate_source({"Config": {"Labels": {}}}, provided)
    observed = []
    monkeypatch.setattr(runtime, "check_provided_certificate", lambda: None)
    monkeypatch.setattr(runtime, "inspect", lambda *_: None)
    monkeypatch.setattr(runtime.commands, "run", observed.append)
    runtime.ensure_ingress(release, provided)
    assert CERT_SOURCE + "=provided" in observed[0]
    assert any(arg.endswith("dst=/certs,readonly") for arg in observed[0])
    assert not any("resolver" in arg for arg in observed[0])
    runtime.publish(release, "r1", provided)
    routes = runtime.routes()
    assert routes["http"]["routers"]["demo--web"]["tls"] == {}
    assert routes["tls"]["certificates"] == [
        {"certFile": "/certs/fullchain.pem", "keyFile": "/certs/privkey.pem"}
    ]
    assert "/ingress/provided" not in json.dumps(routes)
    assert host.policy.value.tls is True


@pytest.mark.parametrize(
    "directory",
    [
        "http://authority.test/dir",
        "https://u:p@authority.test/dir",
        "https://authority.test/dir?key=x",
        "https://authority.test/dir#key",
    ],
)
def test_acme_directory_requires_https_and_no_credentials(host, directory):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        HostPolicy.model_validate(
            {**host.policy.value.model_dump(), "tls": {"directory": directory}}
        )


def test_issuer_selection_is_host_bound_and_separates_acme_state(
    host, release_factory, monkeypatch
):
    from aidevops.runtime import certificate_source

    runtime = Docker(host.root, host.store, host.secrets)
    release = host.store.release(release_factory())
    url = "https://acme-staging-v02.api.letsencrypt.org/directory"
    policy = HostPolicy.model_validate(
        {**host.policy.value.model_dump(), "tls": {"directory": url}}
    )
    offered = []
    monkeypatch.setattr(runtime, "inspect", lambda *_: None)
    monkeypatch.setattr(runtime.commands, "run", offered.append)
    runtime.ensure_ingress(release, policy)
    (args,) = offered
    source = certificate_source(policy)
    assert source.startswith("acme-") and CERT_SOURCE + "=" + source in args
    assert f"--certificatesresolvers.acme.acme.caserver={url}" in args
    assert "--certificatesresolvers.acme.acme.httpchallenge.entrypoint=web" in args
    assert any(s.endswith("/" + source + ",dst=/certs") for s in args)
    assert not any("cacertificates" in s for s in args)
    existing = {"Config": {"Labels": {CERT_SOURCE: source}}}
    runtime.check_certificate_source(existing, policy)
    with pytest.raises(OpsError, match="maintenance"):
        runtime.check_certificate_source(existing, host.policy.value)
    with pytest.raises(OpsError, match="maintenance"):
        runtime.check_certificate_source({"Config": {"Labels": {}}}, policy)
    runtime.publish(release, "r1", policy)
    assert runtime.routes()["http"]["routers"]["demo--web"]["tls"] == {
        "certResolver": "acme"
    }


def test_private_acme_rejects_missing_or_linked_authority(host, release_factory):
    runtime = Docker(host.root, host.store, host.secrets)
    policy = HostPolicy.model_validate(
        {
            **host.policy.value.model_dump(),
            "tls": {"directory": "https://ca.example.test/dir", "ca_sha256": "4" * 64},
        }
    )
    for linked in (False, True):
        if linked:
            (host.root / "ingress").mkdir(exist_ok=True)
            (host.root / "ingress" / "acme-authority.pem").symlink_to(host.policy_path)
        with pytest.raises(OpsError) as failure:
            runtime.ensure_ingress(host.store.release(release_factory()), policy)
        assert failure.value.code == "acme_authority"

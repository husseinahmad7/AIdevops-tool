import base64
import json
import subprocess
import time
import uuid
from pathlib import Path

from pydantic import Field

from .artifacts import Store
from .errors import OpsError, require
from .models import Model, Request
from .util import canonical


class Target(Model):
    host: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,253}$")
    user: str = Field(pattern=r"^ado-[a-z][a-z0-9-]{0,23}$")
    port: int = Field(default=22, ge=1, le=65535)
    host_id: str
    identity: str | None = None
    known_hosts: str | None = None


class SSHClient:
    def __init__(self, target: Target):
        self.target = target
        self.host_info = None

    def call(self, method, params=None, request_id=None):
        request = Request(
            request_id=request_id or uuid.uuid4().hex,
            method=method,
            params=params or {},
        )
        target = self.target
        args = [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "ConnectTimeout=10",
            "-p",
            str(target.port),
            "-l",
            target.user,
        ]
        control = Path.home() / ".cache" / "aidevops" / "ssh"
        control.mkdir(parents=True, exist_ok=True, mode=0o700)
        args += [
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPersist=60",
            "-o",
            "ControlPath=" + str(control / "%C"),
        ]
        if target.identity:
            args += [
                "-o",
                "IdentitiesOnly=yes",
                "-i",
                str(Path(target.identity).expanduser()),
            ]
        if target.known_hosts:
            args += [
                "-o",
                "UserKnownHostsFile=" + str(Path(target.known_hosts).expanduser()),
            ]
        # No caller-supplied remote command: the key's root-owned forced command is the gateway.
        args += [target.host]
        try:
            response = subprocess.run(
                args,
                input=canonical(request.model_dump(mode="json")) + b"\n",
                capture_output=True,
                timeout=1800,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OpsError(
                "unreachable",
                "SSH did not return an observation; retry the same plan/request identity",
            ) from exc
        require(
            response.returncode == 0,
            "unreachable",
            "SSH gateway unavailable; no deployment success is implied",
        )
        require(
            len(response.stdout) <= 2 * 1024**2,
            "response_size",
            "Oversized host response",
        )
        try:
            value = json.loads(response.stdout)
        except ValueError as exc:
            raise OpsError(
                "protocol", "Host returned an invalid protocol response"
            ) from exc
        if not value.get("ok"):
            error = value.get("error", {})
            raise OpsError(
                error.get("code", "host_failure"),
                error.get("message", "Host request failed"),
            )
        data = value["data"]
        if method == "doctor":
            require(
                data["host_id"] == target.host_id,
                "host_identity",
                "Host identity differs from the enrolled target",
            )
        return data

    def verify(self):
        return self.call("doctor")


def target_client(path: Path, name: str):
    data = json.loads(path.expanduser().read_text())
    require(
        name in data.get("targets", {}),
        "target",
        "Target is not enrolled in the local target inventory",
    )
    client = SSHClient(Target.model_validate(data["targets"][name]))
    # Each CLI invocation or MCP tool call gets a new, freshly verified client.
    client.host_info = client.verify()
    return client


def upload(client, store: Store, release_hash):
    release = store.release(release_hash)
    for key in {i.blob for i in release.images.values()} | set(
        release.configs.values()
    ):
        path = store.blob(key)
        result = client.call(
            "upload_start",
            {"stack": release.spec.stack, "digest": key, "size": path.stat().st_size},
        )
        if result["present"]:
            continue
        offset = 0
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                client.call(
                    "upload_chunk",
                    {
                        "upload": result["upload"],
                        "offset": offset,
                        "data": base64.b64encode(chunk).decode(),
                    },
                )
                offset += len(chunk)
        client.call("upload_finish", {"upload": result["upload"]})
    result = client.call("seal", {"release": release.model_dump(mode="json")})
    require(
        result["release"] == release_hash,
        "release_identity",
        "Host sealed a different release identity",
    )
    return release_hash


def wait(client, operation, timeout=3600):
    deadline = time.monotonic() + timeout
    while True:
        status = client.call("status", {"operation": operation})
        if status["status"] not in {"queued", "running", "verifying"}:
            return status
        require(
            time.monotonic() < deadline,
            "wait_timeout",
            "Operation is still admitted; reconnect with status, do not redeploy",
        )
        time.sleep(1)

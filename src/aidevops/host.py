import argparse
import json
import os
import re
import signal
import socket
import socketserver
import sys
import threading
from pathlib import Path

from pydantic import ValidationError

from .errors import OpsError, require
from .service import HostService
from .util import atomic_write, canonical

MAX_FRAME = 2 * 1024 * 1024


def reply_error(exc):
    if isinstance(exc, OpsError):
        return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
    return {
        "ok": False,
        "error": {
            "code": (
                "invalid_request"
                if isinstance(exc, (ValidationError, KeyError, ValueError, TypeError))
                else "host_failure"
            ),
            "message": "Request failed; no runtime success is implied",
        },
    }


def serve(root, policy):
    service = HostService(root, policy)
    stop = threading.Event()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(300)
            import struct

            _, uid, _ = struct.unpack(
                "3i",
                self.request.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                ),
            )
            if uid != 0:
                return
            raw = self.rfile.readline(MAX_FRAME + 1)
            try:
                require(
                    len(raw) <= MAX_FRAME,
                    "frame_size",
                    "Request exceeds protocol frame limit",
                )
                message = json.loads(raw)
                # Principal is supplied by the root-only forced-command gateway, never the request.
                result = {
                    "ok": True,
                    "data": service.handle(message["principal"], message["request"]),
                }
            except Exception as exc:
                result = reply_error(exc)
            self.wfile.write(canonical(result) + b"\n")

    def worker():
        while not stop.is_set():
            for operation in service.state.outstanding():
                if stop.is_set():
                    break
                try:
                    service.executor().run(operation)
                except OpsError as exc:
                    if exc.code != "host_busy":
                        service.state.update(
                            operation,
                            status="needs_attention",
                            action_outcome="unknown",
                            reason=exc.code,
                        )
                except Exception:
                    service.state.update(
                        operation,
                        status="needs_attention",
                        action_outcome="unknown",
                        reason="worker_failure",
                    )
            stop.wait(1)

    socket_path = root / "control.sock"
    if socket_path.exists():
        require(
            socket_path.is_socket() and socket_path.stat().st_uid == 0,
            "socket_owner",
            "Refusing to replace an unowned socket",
        )
        with socket.socket(socket.AF_UNIX) as probe:
            require(
                probe.connect_ex(str(socket_path)) != 0,
                "already_running",
                "Runner already owns the socket",
            )
        socket_path.unlink()
    with socketserver.ThreadingUnixStreamServer(str(socket_path), Handler) as server:
        os.chmod(socket_path, 0o600)
        server.daemon_threads = True
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        def shutdown(*_):
            stop.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        try:
            server.serve_forever(poll_interval=0.5)
        finally:
            stop.set()
            socket_path.unlink(missing_ok=True)


def gateway(root, principal):
    require(
        re.fullmatch(r"[a-z][a-z0-9-]{0,23}", principal) is not None,
        "principal",
        "Invalid enrolled principal",
    )
    raw = sys.stdin.buffer.readline(MAX_FRAME + 1)
    require(len(raw) <= MAX_FRAME, "frame_size", "Protocol request exceeds limit")
    request = json.loads(raw)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(1800)
        client.connect(str(root / "control.sock"))
        client.sendall(canonical({"principal": principal, "request": request}) + b"\n")
        stream = client.makefile("rb")
        response = stream.readline(MAX_FRAME + 1)
        require(
            len(response) <= MAX_FRAME, "frame_size", "Protocol response exceeds limit"
        )
        sys.stdout.buffer.write(response)


def enroll(principal, public_key, executable):
    from .process import Commands

    require(
        re.fullmatch(r"[a-z][a-z0-9-]{0,23}", principal) is not None,
        "principal",
        "Invalid principal",
    )
    key = public_key.read_text().strip()
    require(
        re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+(?: [^\r\n]+)?", key) is not None,
        "public_key",
        "Enrollment accepts one Ed25519 public key",
    )
    Commands().run(["ssh-keygen", "-lf", "-"], input=(key + "\n").encode())
    username = "ado-" + principal
    import pwd

    try:
        user = pwd.getpwnam(username)
        require(
            user.pw_dir == "/var/lib/aidevops-login/" + principal,
            "account_exists",
            "Existing login account has a different home",
        )
    except KeyError:
        Commands().run(
            [
                "useradd",
                "--system",
                "--create-home",
                "--home-dir",
                "/var/lib/aidevops-login/" + principal,
                "--shell",
                "/bin/sh",
                username,
            ]
        )
    home = Path("/var/lib/aidevops-login") / principal
    home.mkdir(parents=True, exist_ok=True)
    os.chown(home, 0, 0)
    os.chmod(home, 0o755)
    ssh = home / ".ssh"
    ssh.mkdir(exist_ok=True)
    os.chown(ssh, 0, 0)
    os.chmod(ssh, 0o755)
    command = f"/usr/bin/sudo -n {executable} gateway --principal {principal}"
    atomic_write(
        ssh / "authorized_keys", f'restrict,command="{command}" {key}\n'.encode(), 0o644
    )
    sudoers = Path("/etc/sudoers.d") / ("aidevops-" + principal)
    content = f"{username} ALL=(root) NOPASSWD: {executable} gateway --principal {principal}\n"
    temporary = sudoers.with_suffix(".pending")
    atomic_write(temporary, content.encode(), 0o440)
    Commands().run(["visudo", "-cf", temporary])
    os.replace(temporary, sudoers)


def install(policy_path, executable):
    from .policy import Policy
    from .process import Commands

    require(
        str(executable) == "/opt/aidevops/venv/bin/aidevops-host",
        "install_path",
        "Install the wheel into /opt/aidevops/venv before provisioning",
    )
    require(
        executable.is_file() and executable.stat().st_uid == 0,
        "install_owner",
        "Runner executable must be root-owned",
    )
    destination = Path("/etc/aidevops/policy.json")
    # Validate before installing; policy has no executable hooks.
    Policy(policy_path)
    atomic_write(destination, policy_path.read_bytes())
    unit = """[Unit]
Description=AIdevops durable Docker host runner
After=docker.service network-online.target
Wants=docker.service

[Service]
ExecStart=/opt/aidevops/venv/bin/aidevops-host serve
Restart=on-failure
RestartSec=2
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/var/lib/aidevops
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

[Install]
WantedBy=multi-user.target
"""
    Path("/var/lib/aidevops").mkdir(exist_ok=True, mode=0o700)
    atomic_write(Path("/etc/systemd/system/aidevops.service"), unit.encode(), 0o644)
    Commands().run(["systemctl", "daemon-reload"])
    Commands().run(["systemctl", "enable", "--now", "aidevops.service"])


def main():
    parser = argparse.ArgumentParser(
        description="Privileged local runner; never expose this entrypoint as a general SSH shell"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("serve", "gateway"):
        child = sub.add_parser(name)
        child.add_argument("--root", type=Path, default=Path("/var/lib/aidevops"))
        if name == "serve":
            child.add_argument(
                "--policy", type=Path, default=Path("/etc/aidevops/policy.json")
            )
        else:
            child.add_argument("--principal", required=True)
    child = sub.add_parser("install")
    child.add_argument("--policy", type=Path, required=True)
    child = sub.add_parser("enroll")
    child.add_argument("principal")
    child.add_argument("--public-key", type=Path, required=True)
    sub.add_parser("install-timers")
    child = sub.add_parser("maintenance")
    child.add_argument("kind", choices=["backup", "retention"])
    child.add_argument("--stack")
    args = parser.parse_args()
    try:
        require(
            os.geteuid() == 0,
            "root_required",
            "Host administration requires root; the laptop CLI does not",
        )
        if args.action == "serve":
            serve(args.root, args.policy)
        elif args.action == "gateway":
            gateway(args.root, args.principal)
        elif args.action == "install":
            install(args.policy, Path(sys.argv[0]).resolve())
        elif args.action == "enroll":
            enroll(args.principal, args.public_key, Path(sys.argv[0]).resolve())
        else:
            from .maintenance import (
                garbage_collect,
                install_timers,
                rotate_files,
                scheduled_backup,
            )

            service = HostService(
                Path("/var/lib/aidevops"), Path("/etc/aidevops/policy.json")
            )
            if args.action == "install-timers":
                install_timers(service)
            elif args.kind == "backup":
                require(
                    args.stack is not None, "stack", "Backup schedule requires --stack"
                )
                import time

                result = scheduled_backup(service, args.stack)
                deadline = time.monotonic() + 7200
                while result["status"] in {"queued", "running", "verifying"}:
                    require(
                        time.monotonic() < deadline,
                        "backup_timeout",
                        "Scheduled backup did not finish before its deadline",
                    )
                    time.sleep(1)
                    result = service._operation(result["id"])
                print(json.dumps(result))
                require(
                    result["status"] == "succeeded",
                    "backup_failed",
                    "Scheduled backup did not succeed; inspect its operation",
                )
            else:
                print(
                    json.dumps(
                        {
                            "artifacts": garbage_collect(service),
                            "file_logs": rotate_files(service),
                        }
                    )
                )
    except Exception as exc:
        print(json.dumps(reply_error(exc)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

import argparse
import json
import sys
from pathlib import Path
from typing import get_args

import yaml
from pydantic import ValidationError

from .artifacts import Store, package
from .checks import check_project
from .client import target_client, upload, wait
from .compose import find_compose, load_yaml
from .errors import OpsError, require
from .models import DATA_ACTIONS, SNAPSHOT_ACTIONS, Action, StackSpec
from .util import atomic_write, safe_name


def initialize(root, stack):
    root = root.resolve()
    require(
        not (root / "aidevops.yml").exists(),
        "configuration_exists",
        "aidevops.yml already exists",
    )
    source = load_yaml(find_compose(root))
    require(
        sys.stdin.isatty(),
        "interactive_required",
        "Init needs explicit lifecycle answers; copy examples/full-stack/aidevops.yml for noninteractive setup",
    )
    services = {}
    for name in source.get("services", {}):
        role = input(f"{name}: role [http/worker/scheduler/job/stateful]: ").strip()
        policy = {"role": role, "public_environment": [], "secrets": {}}
        if role == "http":
            policy.update(
                domain=input("  hostname: ").strip(),
                port=int(input("  internal HTTP port: ")),
                replica_safe=input(
                    "  replica-safe with no singleton startup work? [yes/NO]: "
                )
                == "yes",
            )
        services[name] = policy
    spec = StackSpec(stack=safe_name(stack), services=services)
    atomic_write(
        root / "aidevops.yml",
        yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False).encode(),
    )
    return {
        "configuration": str(root / "aidevops.yml"),
        "next": "Classify public environment values and bind immutable secrets; add HTTP mem_limit and remove host ports. Packaging rejects incomplete contracts.",
    }


def parser():
    result = argparse.ArgumentParser(
        description="Policy-controlled Compose operations; JSON output is observation, never fabricated success"
    )
    result.add_argument(
        "--targets", type=Path, default=Path.home() / ".config/aidevops/targets.json"
    )
    result.add_argument(
        "--store", type=Path, default=Path.home() / ".cache/aidevops/artifacts"
    )
    sub = result.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("project", type=Path, nargs="?", default=Path.cwd())
    init.add_argument("--stack", required=True)
    check = sub.add_parser(
        "check",
        help="Check project configuration offline without building or deploying",
    )
    check.add_argument("project", type=Path, nargs="?", default=Path.cwd())
    check.add_argument("--platform", choices=["linux/amd64", "linux/arm64"])
    check.add_argument(
        "--strict", action="store_true", help="Exit 2 if the project has warnings"
    )
    for command in ("package", "deploy"):
        child = sub.add_parser(command)
        child.add_argument("project", type=Path, nargs="?", default=Path.cwd())
        child.add_argument(
            "--platform", choices=["linux/amd64", "linux/arm64"], required=True
        )
        child.add_argument(
            "--build-secret", action="append", default=[], metavar="ID=FILE"
        )
        if command == "deploy":
            child.add_argument("--target", required=True)
            child.add_argument(
                "--approve",
                action="store_true",
                help="Human approval of the printed exact plan; host approve capability is required",
            )
            child.add_argument("--no-wait", action="store_true")
    plan = sub.add_parser("plan")
    plan.add_argument("--release", required=True)
    plan.add_argument(
        "--action",
        choices=get_args(Action),
        default="deploy",
    )
    plan.add_argument("--snapshot")
    plan.add_argument("--target", required=True)
    for command in ("apply", "approve"):
        child = sub.add_parser(command)
        child.add_argument("plan_hash")
        child.add_argument("--target", required=True)
        if command == "apply":
            child.add_argument("--no-wait", action="store_true")
    for command in ("status", "cancel", "resume", "acknowledge"):
        child = sub.add_parser(command)
        child.add_argument("operation")
        child.add_argument("--target", required=True)
        if command == "acknowledge":
            child.add_argument("--reason", required=True)
            child.add_argument("--observed-fingerprint", required=True)
    for command in (
        "doctor",
        "inspect",
        "verify",
        "logs",
        "backups",
        "backup",
        "rehearse",
        "restore",
        "rollback",
    ):
        child = sub.add_parser(command)
        child.add_argument("--target", required=True)
        if command != "doctor":
            child.add_argument("--stack", required=True)
        if command == "logs":
            child.add_argument("--service", required=True)
            child.add_argument("--tail", type=int, default=100)
        if command == "rollback":
            child.add_argument("--release", required=True)
        if command in SNAPSHOT_ACTIONS:
            child.add_argument("--snapshot", required=True)
    secret = sub.add_parser("secret-put")
    secret.add_argument("name")
    secret.add_argument("--stack", required=True)
    secret.add_argument("--target", required=True)
    secret.add_argument("--from-file", type=Path)
    return result


def execute(args):
    if args.command == "init":
        return initialize(args.project, args.stack)
    if args.command == "check":
        return check_project(args.project, args.platform)
    if args.command in {"package", "deploy"}:
        build_secrets = {}
        for item in args.build_secret:
            require("=" in item, "build_secret", "Use ID=FILE for build-secret")
            key, filename = item.split("=", 1)
            build_secrets[key] = Path(filename).expanduser().resolve()
        release = package(
            args.project, args.store, args.platform, build_secrets=build_secrets
        )
        if args.command == "package":
            return {"release": release, "store": str(args.store)}
    client = target_client(args.targets, args.target)
    if args.command == "doctor":
        return client.host_info
    if args.command == "deploy":
        upload(client, Store(args.store), release)
        plan = client.call("plan", {"action": "deploy", "release": release})
        print(json.dumps(plan, indent=2), file=sys.stderr)
        if args.approve:
            client.call("approve", {"plan_hash": plan["plan_hash"]})
        result = client.call(
            "apply", {"plan_hash": plan["plan_hash"]}, request_id=plan["plan_hash"][:32]
        )
        return result if args.no_wait else wait(client, result["id"])
    if args.command == "plan":
        if args.action not in DATA_ACTIONS:
            upload(client, Store(args.store), args.release)
        return client.call(
            "plan",
            {"action": args.action, "release": args.release, "snapshot": args.snapshot},
        )
    if args.command in {"apply", "approve"}:
        result = client.call(
            args.command,
            {"plan_hash": args.plan_hash},
            request_id=args.plan_hash[:32] if args.command == "apply" else None,
        )
        return (
            wait(client, result["id"])
            if args.command == "apply" and not args.no_wait
            else result
        )
    if args.command in {"status", "cancel", "resume", "acknowledge"}:
        params = {"operation": args.operation}
        if args.command == "acknowledge":
            params.update(
                reason=args.reason, observed_fingerprint=args.observed_fingerprint
            )
        return client.call(args.command, params)
    if args.command == "secret-put":
        if args.from_file:
            value = args.from_file.read_text()
        elif sys.stdin.isatty():
            from getpass import getpass

            value = getpass("Secret value (not echoed): ")
        else:
            value = sys.stdin.read(1024**2 + 1)
        return client.call(
            "secret_put", {"stack": args.stack, "name": args.name, "value": value}
        )
    if args.command in DATA_ACTIONS | {"rollback"}:
        current = client.call("inspect", {"stack": args.stack})["stack"]
        require(current is not None, "stack_missing", "Stack is not deployed")
        release = args.release if args.command == "rollback" else current["release"]
        # Recovery always returns a reviewable plan; approval/apply are separate commands.
        return client.call(
            "plan",
            {
                "action": args.command,
                "release": release,
                "snapshot": getattr(args, "snapshot", None),
            },
        )
    return client.call(
        args.command,
        {
            key: getattr(args, key)
            for key in ("stack", "service", "tail")
            if hasattr(args, key)
        },
    )


def main():
    args = parser().parse_args()
    try:
        result = execute(args)
        print(json.dumps({"ok": True, "data": result}, indent=2))
        if args.command == "check" and args.strict and result["warnings"]:
            return 2
        if args.command == "verify" and result.get("success") is not True:
            return 2
        if (
            args.command in {"deploy", "apply"}
            and not args.no_wait
            and result.get("status") != "succeeded"
        ):
            return 2
        return 0
    except (OpsError, ValidationError, OSError, ValueError) as exc:
        error = (
            {"code": exc.code, "message": str(exc)}
            if isinstance(exc, OpsError)
            else {
                "code": "configuration",
                "message": "Invalid or missing configuration; no deployment success is implied",
            }
        )
        print(json.dumps({"ok": False, "error": error}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

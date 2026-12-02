import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from .errors import require
from .executor import host_lock
from .models import Request
from .util import atomic_write, digest, safe_hash, safe_name


def garbage_collect(service):
    """Delete only unreferenced tool artifacts; never docker system prune or data volumes."""
    if not service.policy.value.gc_enabled:
        return {"enabled": False}
    with host_lock(service.root):
        with service.state.connection() as db:
            require(
                db.execute(
                    "SELECT 1 FROM operations WHERE status IN ('queued','running','verifying','needs_attention')"
                ).fetchone()
                is None,
                "host_busy",
                "Cannot collect while execution or manual reconciliation is outstanding",
            )
        pinned = set()
        for stack in service.state.stacks():
            pinned.add(stack["release"])
            if stack["definition"].get("previous_release"):
                pinned.add(stack["definition"]["previous_release"])
        with service.state.connection() as db:
            for row in db.execute(
                "SELECT plan FROM approvals WHERE consumed=0 AND expires>=?",
                (time.time(),),
            ):
                plan = service.state.get_plan(row[0])
                pinned.update(filter(None, (plan.release, plan.previous_release)))
            for row in db.execute("SELECT metadata FROM backups"):
                pinned.add(json.loads(row[0])["release"])
            for row in db.execute(
                "SELECT plan FROM operations WHERE status IN ('queued','running','verifying','needs_attention')"
            ):
                plan = service.state.get_plan(row[0])
                pinned.update(filter(None, (plan.release, plan.previous_release)))
        releases = {}
        references = service.state.release_references()
        paths = service.store.root / "releases"
        for path in paths.glob("*.json"):
            key = safe_hash(path.stem)
            item = service.store.release(key)
            if references.get(key, 0) + item.spec.rollback_seconds >= time.time():
                pinned.add(key)
            releases.setdefault(item.spec.stack, []).append(
                (path.stat().st_mtime, key, path)
            )
        removed = []
        candidate_images = set()
        for items in releases.values():
            for _, key, _ in sorted(items, reverse=True)[
                : service.policy.value.keep_releases
            ]:
                pinned.add(key)
            for _, key, path in items:
                if key not in pinned:
                    candidate_images.update(
                        i.image_id for i in service.store.release(key).images.values()
                    )
                    path.unlink()
                    removed.append(key)
        referenced = set()
        pinned_images = set()
        for path in paths.glob("*.json"):
            item = service.store.release(path.stem)
            referenced.update(i.blob for i in item.images.values())
            referenced.update(item.configs.values())
            pinned_images.update(i.image_id for i in item.images.values())
        for path in service.store.blobs.iterdir():
            if (
                re.fullmatch(r"[0-9a-f]{64}", path.name)
                and path.name not in referenced
                and time.time() - path.stat().st_mtime > 86400
            ):
                path.unlink()
        uploads = service.root / "uploads"
        for metadata in uploads.glob("*.json") if uploads.exists() else []:
            if time.time() - metadata.stat().st_mtime > 86400:
                (uploads / metadata.stem).unlink(missing_ok=True)
                metadata.unlink()
        runtime_result = (
            service.runtime.collect(
                candidate_images - pinned_images, service.state.stacks()
            )
            if hasattr(service.runtime, "collect")
            else {"observed": False}
        )
        service.state.event(
            None,
            "artifact_collection",
            {"removed_releases": removed, "runtime_collection": runtime_result},
        )
        return {"removed_releases": removed, "runtime_collection": runtime_result}


def rotate_files(service):
    with host_lock(service.root):
        rules = []
        for item in service.policy.value.file_logs:
            safe_name(item.stack)
            safe_name(item.service)
            path = Path(item.path)
            prefix = Path("/var/log/aidevops") / item.stack
            require(
                path.is_absolute()
                and path.resolve().is_relative_to(prefix)
                and not path.is_symlink()
                and bool(re.fullmatch(r"/[A-Za-z0-9_./-]+", item.path)),
                "log_path",
                "File rotation is limited to literal, non-symlink paths below /var/log/aidevops/STACK",
            )
            current = service.state.stack(item.stack)
            require(
                current is not None, "stack_missing", "File-log stack is not deployed"
            )
            release = service.store.release(current["release"])
            require(
                item.service in release.spec.services,
                "service_missing",
                "File-log service is not managed",
            )
            generation = (
                "stable"
                if release.spec.services[item.service].role == "stateful"
                else current["definition"]["generation"]
            )
            container = (
                service.runtime.prefix(item.stack, generation) + "-" + item.service
            )
            rules.append(
                f'"{item.path}" {{\n size {item.size}\n rotate {item.keep}\n'
                " compress\n delaycompress\n missingok\n notifempty\n postrotate\n"
                f" /usr/bin/docker kill --signal={item.reopen_signal} {container}\n"
                " endscript\n}\n"
            )
        if not rules:
            return {"configured": 0}
        config = service.root / "logrotate.conf"
        atomic_write(config, "\n".join(rules).encode())
        service.runtime.commands.run(
            ["logrotate", "--state", service.root / "logrotate.state", config]
        )
        service.state.event(None, "file_logs_rotated", {"configured": len(rules)})
        return {"configured": len(rules)}


def scheduled_backup(service, stack):
    require(
        stack in service.policy.value.scheduled_backup,
        "schedule_policy",
        "This stack has no root-authorized backup schedule",
    )
    principal = "_scheduler"
    service.policy.allow(principal, "plan", stack)
    service.policy.allow(principal, "apply", stack)
    date = datetime.now(timezone.utc).date().isoformat()
    request_id = digest(
        {"date": date, "stack": stack, "policy": service.policy.fingerprint}
    )[:32]
    with service.state.connection() as db:
        previous = db.execute(
            "SELECT id FROM operations WHERE request_key=?",
            (principal + ":" + request_id,),
        ).fetchone()
    if previous:
        return service._operation(previous[0])
    current = service.state.stack(stack)
    require(
        current is not None,
        "stack_missing",
        "Cannot schedule backup of an undeployed stack",
    )
    plan = service.planner.create(principal, "backup", current["release"])
    service.state.authorize(
        plan["plan_hash"],
        "policy:scheduled_backup",
        service.policy.fingerprint,
        service.policy.value.approval_seconds,
    )
    request = Request(
        request_id=request_id, method="apply", params={"plan_hash": plan["plan_hash"]}
    )
    return service.handle(principal, request.model_dump(mode="json"))


def install_timers(service):
    commands = service.runtime.commands
    for stack in service.policy.value.scheduled_backup:
        safe_name(stack)
        require(
            service.policy.value.backup is not None,
            "backup_configuration",
            "Configure backup destination before installing a timer",
        )
        name = "aidevops-backup-" + stack
        unit = (
            f"[Unit]\nDescription=AIdevops policy-controlled backup for {stack}\n"
            "After=aidevops.service\nRequires=aidevops.service\n[Service]\nType=oneshot\n"
            f"ExecStart=/opt/aidevops/venv/bin/aidevops-host maintenance backup --stack {stack}\n"
            "UMask=0077\nTimeoutStartSec=3h\n"
        )
        timer = (
            f"[Unit]\nDescription=Daily backup for {stack}\n[Timer]\n"
            "OnCalendar=*-*-* 02:00:00 UTC\nRandomizedDelaySec=15m\nPersistent=true\n"
            f"Unit={name}.service\n[Install]\nWantedBy=timers.target\n"
        )
        atomic_write(
            Path("/etc/systemd/system") / (name + ".service"), unit.encode(), 0o644
        )
        atomic_write(
            Path("/etc/systemd/system") / (name + ".timer"), timer.encode(), 0o644
        )
    name = "aidevops-retention"
    unit = (
        "[Unit]\nDescription=AIdevops owned-artifact and configured file-log maintenance\n"
        "After=aidevops.service\n[Service]\nType=oneshot\n"
        "ExecStart=/opt/aidevops/venv/bin/aidevops-host maintenance retention\nUMask=0077\n"
    )
    timer = "[Unit]\nDescription=AIdevops hourly maintenance\n[Timer]\nOnUnitActiveSec=1h\nOnBootSec=10m\nPersistent=true\n[Install]\nWantedBy=timers.target\n"
    atomic_write(
        Path("/etc/systemd/system") / (name + ".service"), unit.encode(), 0o644
    )
    atomic_write(Path("/etc/systemd/system") / (name + ".timer"), timer.encode(), 0o644)
    commands.run(["systemctl", "daemon-reload"])
    for name in [
        "aidevops-retention",
        *(
            "aidevops-backup-" + stack
            for stack in service.policy.value.scheduled_backup
        ),
    ]:
        commands.run(["systemctl", "enable", "--now", name + ".timer"])

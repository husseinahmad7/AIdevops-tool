"""Conservative CI selection. Stdlib only; safe to run before installing dependencies."""

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

LEGACY_SERVICES = (
    "api-gateway",
    "user-management",
    "infrastructure-monitor",
    "ai-prediction",
    "log-analysis",
    "cicd-optimization",
    "resource-optimization",
    "natural-language",
    "notification",
    "reporting",
)


def select(paths, *, full=False):
    core = docker = full
    legacy = set(LEGACY_SERVICES) if full else set()
    for path in paths:
        first = path.split("/", 1)[0]
        if first in LEGACY_SERVICES:
            legacy.add(first)
            # Core tests also exercise legacy fail-closed authorization contracts.
            core = True
        elif path in {
            ".github/workflows/recovery-lab.yml",
            "tests/integration/github_recovery.sh",
            "tests/integration/provision_guest.sh",
            "tests/integration/reboot_lab.py",
            ".github/workflows/disaster-lab.yml",
            "tests/integration/disaster_lab.py",
            "tests/integration/github_disaster.sh",
            "tests/integration/public_site.sh",
        }:
            # These files are exclusive to manual VM experiments. Changes to
            # the shared Docker fixture still select the full integration lane.
            core = True
        elif path.startswith(("src/", "examples/", "tests/integration/")) or path in {
            "pyproject.toml",
            "uv.lock",
            "MANIFEST.in",
            ".github/workflows/runner.yml",
            ".github/workflows/release-runner.yml",
        }:
            core = docker = True
        elif path.startswith("tests/core/"):
            core = True
        elif path == "scripts/select_ci.py" or path == ".github/workflows/ci.yml":
            core = True
            legacy.update(LEGACY_SERVICES)
        elif path == "docker-compose.yml":
            core = True
            legacy.update(LEGACY_SERVICES)
        elif (
            path.startswith(("site/", "docs/", ".agents/", ".impeccable/"))
            or path == ".github/workflows/pages.yml"
            or path.endswith((".md", ".png", ".svg"))
        ):
            continue
        elif path in {".gitignore", ".gitattributes", "LICENSE"}:
            continue
        else:
            # Unknown shared tooling can affect any lane. Never silently skip it.
            core = docker = True
            legacy.update(LEGACY_SERVICES)
    ordered = [name for name in LEGACY_SERVICES if name in legacy]
    return {"core": core, "docker": docker, "legacy": ordered}


def changed_paths(event_name, event, *, run=subprocess.check_output):
    if event_name not in {"push", "pull_request"}:
        return None
    base = (
        event.get("before")
        if event_name == "push"
        else event.get("pull_request", {}).get("base", {}).get("sha")
    )
    if (
        not isinstance(base, str)
        or not re.fullmatch(r"[0-9a-f]{40}", base)
        or base == "0" * 40
    ):
        return None
    try:
        if event_name == "pull_request":
            # Checkout uses GitHub's tested merge commit. Diff from its merge base.
            base = run(["git", "merge-base", base, "HEAD"], timeout=30).decode().strip()
            if not re.fullmatch(r"[0-9a-f]{40}", base):
                return None
        # No rename detection: moving a file selects both its old and new lanes.
        raw = run(
            ["git", "diff", "--name-only", "-z", "--no-renames", base, "HEAD", "--"],
            timeout=30,
        )
        return [
            name.decode("utf-8", errors="strict") for name in raw.split(b"\0") if name
        ]
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--event-path", default=os.environ.get("GITHUB_EVENT_PATH", ""))
    args = parser.parse_args()
    try:
        event = json.loads(Path(args.event_path).read_text())
        if not isinstance(event, dict):
            raise ValueError("Invalid event")
        paths = changed_paths(args.event_name, event)
    except (OSError, ValueError, TypeError, AttributeError):
        paths = None
    selection = select(
        paths or [], full=paths is None or os.environ.get("CI_FORCE_FULL") == "true"
    )
    values = {
        "core": str(selection["core"]).lower(),
        "docker": str(selection["docker"]).lower(),
        "has_legacy": str(bool(selection["legacy"])).lower(),
        "legacy_matrix": json.dumps(
            {"service": selection["legacy"]}, separators=(",", ":")
        ),
    }
    print(json.dumps({"selection": selection, "diff_available": paths is not None}))
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write("".join(f"{key}={value}\n" for key, value in values.items()))


if __name__ == "__main__":
    main()

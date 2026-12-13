import json
import runpy
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SELECTOR = runpy.run_path(str(ROOT / "scripts/select_ci.py"))
select = SELECTOR["select"]
changed_paths = SELECTOR["changed_paths"]


@pytest.mark.parametrize(
    "paths,core,docker,legacy",
    [
        (["docs/runner/OPERATIONS.md", "README.md"], False, False, []),
        (
            ["site/index.html", "site/styles.css", ".github/workflows/pages.yml"],
            False,
            False,
            [],
        ),
        (["src/aidevops/runtime.py"], True, True, []),
        (
            [
                ".github/workflows/recovery-lab.yml",
                "tests/integration/github_recovery.sh",
                "tests/integration/provision_guest.sh",
                "tests/integration/reboot_lab.py",
                ".github/workflows/disaster-lab.yml",
                "tests/integration/disaster_lab.py",
                "tests/integration/github_disaster.sh",
                "tests/integration/public_site.sh",
            ],
            True,
            False,
            [],
        ),
        (
            [
                "tests/integration/test_docker_runtime.py",
                "tests/integration/reboot_lab.py",
            ],
            True,
            True,
            [],
        ),
        (["tests/core/test_authority.py"], True, False, []),
        (["api-gateway/app/auth.py"], True, False, ["api-gateway"]),
        (
            ["log-analysis/app/deleted.py", "reporting/app/moved.py"],
            True,
            False,
            ["log-analysis", "reporting"],
        ),
        (
            ["api-gateway-extra/app/auth.py"],
            True,
            True,
            list(SELECTOR["LEGACY_SERVICES"]),
        ),
        (["unknown-shared-config"], True, True, list(SELECTOR["LEGACY_SERVICES"])),
    ],
)
def test_ci_selection_preserves_affected_lanes(paths, core, docker, legacy):
    assert select(paths) == {"core": core, "docker": docker, "legacy": legacy}


def test_missing_or_unsafe_base_never_becomes_a_docs_only_run():
    def unavailable(*_, **__):
        raise subprocess.CalledProcessError(128, "git")

    for event in ({}, {"before": "0" * 40}, {"before": "--help"}, {"before": "a" * 40}):
        assert changed_paths("push", event, run=unavailable) is None
    assert changed_paths("workflow_dispatch", {}) is None
    assert changed_paths("workflow_call", {}) is None
    assert select([], full=True) == {
        "core": True,
        "docker": True,
        "legacy": list(SELECTOR["LEGACY_SERVICES"]),
    }


def test_real_git_deletion_and_move_select_both_lanes(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "-q")
    (tmp_path / "log-analysis/app").mkdir(parents=True)
    source = tmp_path / "log-analysis/app/example.py"
    source.write_text("print('example')\n")
    git("add", ".")
    git(
        "-c",
        "user.name=CI fixture",
        "-c",
        "user.email=ci@example.test",
        "commit",
        "-qm",
        "base",
    )
    base = git("rev-parse", "HEAD").decode().strip()
    (tmp_path / "reporting/app").mkdir(parents=True)
    source.rename(tmp_path / "reporting/app/example.py")
    git("add", "-A")
    git(
        "-c",
        "user.name=CI fixture",
        "-c",
        "user.email=ci@example.test",
        "commit",
        "-qm",
        "move",
    )

    def run(args, **kwargs):
        return subprocess.check_output(args, cwd=tmp_path, **kwargs)

    paths = changed_paths(
        "pull_request", {"pull_request": {"base": {"sha": base}}}, run=run
    )
    assert select(paths)["legacy"] == ["log-analysis", "reporting"]


def test_cli_emits_fixed_outputs_and_full_validation_for_reusable_release(tmp_path):
    event, output = tmp_path / "event.json", tmp_path / "output"
    base = (
        subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
    )
    event.write_text(json.dumps({"before": base}))
    import os
    import sys

    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_OUTPUT": str(output),
        "CI_FORCE_FULL": "true",
    }
    subprocess.check_call(
        [sys.executable, str(ROOT / "scripts/select_ci.py")], env=env, cwd=ROOT
    )
    lines = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert lines["core"] == lines["docker"] == lines["has_legacy"] == "true"
    assert json.loads(lines["legacy_matrix"])["service"] == list(
        SELECTOR["LEGACY_SERVICES"]
    )

import asyncio
import json
import shutil
from pathlib import Path

import pytest
import yaml

from aidevops import cli
from aidevops.checks import check_project
from aidevops.compose import compile_project, load_yaml
from aidevops.errors import OpsError
from aidevops.mcp_server import create_server
from aidevops.util import memory_bytes
from conftest import request


@pytest.fixture
def example(tmp_path):
    source = Path(__file__).resolve().parents[2] / "examples/full-stack"
    return shutil.copytree(source, tmp_path / "app")


def edit(path, update):
    value = yaml.safe_load(path.read_text())
    update(value)
    path.write_text(yaml.safe_dump(value))


def test_offline_check_without_build_ssh_or_secret_output(
    example, tmp_path, monkeypatch, capsys
):
    def unexpected(*args, **kwargs):
        pytest.fail("Local validation must not build, create a store or use SSH")

    monkeypatch.setattr(cli, "package", unexpected)
    monkeypatch.setattr(cli, "target_client", unexpected)
    store = tmp_path / "store"
    args = ["aidevops", "--store", str(store), "check", str(example)]
    monkeypatch.setattr("sys.argv", args)
    assert cli.main() == 0
    raw = capsys.readouterr().out
    assert "supplied-separately" not in raw and "database@" not in raw
    assert "DB_PASSWORD" not in raw
    report = json.loads(raw)["data"]
    assert report["scope"] == "local configuration only"
    assert report["candidate_http_memory_bytes"] == 192 * 1024**2
    assert {
        w["service"] for w in report["warnings"] if w["code"] == "placeholder_secret"
    } == {"db", "api", "scheduler", "worker"}
    assert all(
        s["compose_healthcheck"]
        for s in report["services"]
        if s["role"] in {"worker", "scheduler"}
    )
    args.append("--strict")
    assert cli.main() == 2
    path = example / "aidevops.yml"
    path.write_text(path.read_text().replace("0" * 32, "a" * 32))
    assert cli.main() == 0
    assert not store.exists()


def test_check_reports_actionable_lifecycle_warnings(example):
    edit(
        example / "compose.yaml",
        lambda c: c["services"]["scheduler"].pop("healthcheck"),
    )
    edit(
        example / "aidevops.yml",
        lambda c: c.update(verification={}, queue_backward_compatible=False),
    )
    warnings = check_project(example)["warnings"]
    assert {(w["code"], w.get("service")) for w in warnings} >= {
        ("heartbeat_missing", "scheduler"),
        ("readiness_only", "web"),
        ("readiness_only", "api"),
        ("compatibility_undeclared", None),
    }


def test_cli_invalid_input_redacts_parser_details(example, monkeypatch, capsys):
    path = example / "aidevops.yml"
    path.write_text(path.read_text().replace("role: worker", "role: private-input"))
    monkeypatch.setattr("sys.argv", ["aidevops", "check", str(example)])
    assert cli.main() == 1
    result = capsys.readouterr()
    assert not result.out and "private-input" not in result.err
    assert json.loads(result.err)["error"]["code"] == "configuration"


def test_mcp_check_only_scope_does_not_grant_build_or_descendant_access(
    example, tmp_path
):
    server = create_server(
        tmp_path / "missing", tmp_path / "store", check_roots=[example]
    )
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert "check_project" in names and "prepare_release" not in names
    output = asyncio.run(server.call_tool("check_project", {"project": str(example)}))
    assert "placeholder_secret" in str(output) and "database@" not in str(output)
    denied = asyncio.run(
        server.call_tool("check_project", {"project": str(example / "app")})
    )
    assert "check_scope" in str(denied)
    assert not (tmp_path / "store").exists()


def test_duplicate_keys_rejected_without_disclosing_values_and_merge_overrides_work(
    tmp_path,
):
    path = tmp_path / "settings.yml"
    path.write_text(
        "base: &base {role: worker}\nservice: {<<: *base, role: scheduler}\n"
    )
    assert load_yaml(path)["service"]["role"] == "scheduler"
    path.write_text("service:\n  role: worker\n  role: private-input\n")
    with pytest.raises(OpsError, match="line 3") as error:
        load_yaml(path)
    assert error.value.code == "duplicate_key" and "private" not in str(error.value)


@pytest.mark.parametrize("value", ["0", "0m", "1ki", True, -1])
def test_invalid_capacity_is_rejected(value):
    with pytest.raises(OpsError, match="limit"):
        memory_bytes(value)


@pytest.mark.parametrize(
    "change, code",
    [
        (
            lambda c: c["services"]["db"].update(healthcheck={"disable": True}),
            "healthcheck",
        ),
        (
            lambda c: c["services"]["db"].update(healthcheck={"test": ["NONE"]}),
            "healthcheck",
        ),
        (
            lambda c: c["services"]["api"]["depends_on"]["db"].update(
                condition="service_completed_successfully"
            ),
            "job_dependency",
        ),
        (
            lambda c: c["services"]["api"]["build"].update(platforms=["linux/arm64"]),
            "platform",
        ),
        (
            lambda c: c["services"]["db"].update(image="\u0024{REGISTRY}/postgres"),
            "image",
        ),
    ],
)
def test_unusable_local_inputs_rejected_before_build(example, change, code):
    edit(example / "compose.yaml", change)
    with pytest.raises(OpsError) as exc:
        check_project(example, "linux/amd64")
    assert exc.value.code == code


def test_duplicate_http_domains_rejected_by_client_and_host(
    example, host, release_factory
):
    edit(
        example / "aidevops.yml",
        lambda c: c["services"]["api"].update(domain="web.example.test"),
    )
    with pytest.raises(OpsError, match="hostname"):
        compile_project(example)
    value = host.store.release(release_factory()).model_dump(mode="json")
    for mapping in (
        value["spec"]["services"],
        value["compose"]["services"],
        value["images"],
    ):
        mapping["second"] = mapping["web"]
    with pytest.raises(OpsError, match="hostname"):
        request(host, "agent", "seal", {"release": value})

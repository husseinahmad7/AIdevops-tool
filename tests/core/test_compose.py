import json
import shutil
from pathlib import Path

import pytest
import yaml

from aidevops.compose import compile_project
from aidevops.errors import OpsError
from aidevops.planner import validate_release
from conftest import request


@pytest.fixture
def project(tmp_path):
    source = Path(__file__).resolve().parents[2] / "examples/full-stack"
    target = tmp_path / "app"
    shutil.copytree(source, target)
    return target


def change(project, transform):
    path = project / "compose.yaml"
    value = yaml.safe_load(path.read_text())
    transform(value)
    path.write_text(yaml.safe_dump(value))


def test_full_fixture_compiles_without_raw_environment_secrets(project):
    spec, compose, builds, _ = compile_project(project)
    assert set(builds) == {"api", "web", "worker", "scheduler"}
    assert "supplied-separately" not in json.dumps(compose)
    assert compose["services"]["api"]["environment"]["DB_PASSWORD"] == {
        "secret": "database@" + "0" * 32
    }
    assert spec.database.service == "db"


@pytest.mark.parametrize(
    "field,value",
    [("privileged", True), ("network_mode", "host"), ("container_name", "existing")],
)
def test_unsupported_privilege_or_namespace_rejected_before_build(
    project, field, value
):
    change(project, lambda c: c["services"]["api"].update({field: value}))
    with pytest.raises(OpsError, match="Unsupported Compose"):
        compile_project(project)


def test_writable_http_storage_and_unclassified_environment_rejected(project):
    change(
        project, lambda c: c["services"]["api"].update(volumes=["database:/uploads"])
    )
    with pytest.raises(OpsError, match="Writable volumes"):
        compile_project(project)
    change(project, lambda c: c["services"]["api"].update(volumes=[]))
    change(
        project,
        lambda c: c["services"]["api"]["environment"].update(
            UNKNOWN_SECRET="do-not-export"
        ),
    )
    with pytest.raises(OpsError, match="secret binding"):
        compile_project(project)


def test_build_symlink_escape_rejected(project, tmp_path):
    (tmp_path / "outside").write_text("private")
    (project / "app" / "leak").symlink_to(tmp_path / "outside")
    with pytest.raises(OpsError, match="symlinks"):
        compile_project(project)


def test_host_rejects_path_traversal_service_names(host, release_factory):
    value = host.store.release(release_factory()).model_dump(mode="json")
    for field in (
        value["spec"]["services"],
        value["compose"]["services"],
        value["images"],
    ):
        field["../../escape"] = field.pop("web")
    with pytest.raises(OpsError, match="name"):
        request(host, "agent", "seal", {"release": value})


def test_host_rejects_tag_resolution_and_inline_build(host, release_factory):
    release = host.store.release(release_factory())
    release.compose["services"]["web"]["image"] = "alpine:latest"
    with pytest.raises(OpsError, match="immutable"):
        validate_release(release)

import io
import tarfile

import pytest

from aidevops.artifacts import inspect_archive, source_image
from aidevops.errors import OpsError
from conftest import image_archive, request


def test_archive_identity_is_exported_config_not_builder_id(tmp_path):
    first = image_archive(tmp_path / "image.tar", marker="one")
    second = image_archive(tmp_path / "other.tar", marker="two")
    assert first[0].startswith("sha256:")
    assert first[0] != second[0]
    assert first[1] == "linux/amd64"


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../../escape", tarfile.REGTYPE),
        ("/etc/passwd", tarfile.REGTYPE),
        ("link", tarfile.SYMTYPE),
    ],
)
def test_unsafe_archive_members_rejected(tmp_path, name, kind):
    path = tmp_path / "bad.tar"
    with tarfile.open(path, "w") as archive:
        item = tarfile.TarInfo(name)
        item.type = kind
        if kind == tarfile.REGTYPE:
            item.size = 1
            archive.addfile(item, io.BytesIO(b"x"))
        else:
            item.linkname = "../outside"
            archive.addfile(item)
    with pytest.raises(OpsError):
        inspect_archive(path)


def test_unrelated_repository_tags_rejected(tmp_path):
    with pytest.raises(OpsError, match="bundle tag"):
        image_archive(tmp_path / "image.tar", tags=["postgres:latest"])


def test_reserved_tag_cannot_overwrite_another_image_identity(tmp_path):
    with pytest.raises(OpsError, match="configuration identity"):
        image_archive(tmp_path / "image.tar", tags=["aidevops-bundle:" + "a" * 64])


def test_upload_checks_offset_owner_and_digest(host):
    import base64
    import hashlib

    raw = b"sealed configuration"
    key = hashlib.sha256(raw).hexdigest()
    start = request(
        host,
        "agent",
        "upload_start",
        {"stack": "demo", "digest": key, "size": len(raw)},
    )
    with pytest.raises(OpsError, match="principal"):
        request(host, "operator", "upload_finish", {"upload": start["upload"]})
    with pytest.raises(OpsError, match="offset"):
        request(
            host,
            "agent",
            "upload_chunk",
            {
                "upload": start["upload"],
                "offset": 2,
                "data": base64.b64encode(raw).decode(),
            },
        )
    request(
        host,
        "agent",
        "upload_chunk",
        {
            "upload": start["upload"],
            "offset": 0,
            "data": base64.b64encode(raw).decode(),
        },
    )
    assert (
        request(host, "agent", "upload_finish", {"upload": start["upload"]})["digest"]
        == key
    )
    assert host.store.blob(key).read_bytes() == raw


def test_tampering_prevents_admission(host, release_factory):
    key = release_factory()
    plan = request(host, "agent", "plan", {"release": key})["plan_hash"]
    request(host, "operator", "approve", {"plan_hash": plan})
    blob = next(iter(host.store.release(key).images.values())).blob
    host.store.blob(blob).write_bytes(b"corrupted")
    with pytest.raises(OpsError, match="corrupted"):
        request(host, "agent", "apply", {"plan_hash": plan})


def test_local_source_image_needs_no_registry_or_new_podman_flags():
    class OfflineImages:
        def json(self, args):
            assert args == ["podman", "image", "inspect", "localhost/my-app:v1"]
            return [{"Id": "a" * 64, "Os": "linux", "Architecture": "amd64"}]

        def run(self, *_args, **_kwargs):
            pytest.fail("A matching local image must not contact a registry")

    assert (
        source_image(OfflineImages(), "localhost/my-app:v1", "linux/amd64") == "a" * 64
    )


@pytest.mark.parametrize(
    "existing", [None, {"Id": "b" * 64, "Os": "linux", "Architecture": "arm64"}]
)
def test_missing_or_wrong_platform_source_uses_portable_pull(existing):
    class Images:
        def __init__(self):
            self.image = existing
            self.pulls = 0

        def json(self, _):
            if self.image is None:
                raise OpsError("command_failed", "Image absent")
            return [self.image]

        def run(self, args, **_):
            assert args == [
                "podman",
                "pull",
                "--platform",
                "linux/amd64",
                "docker.io/library/example:v1",
            ]
            self.pulls += 1
            self.image = {"Id": "a" * 64, "Os": "linux", "Architecture": "amd64"}

    images = Images()
    assert (
        source_image(images, "docker.io/library/example:v1", "linux/amd64") == "a" * 64
    )
    assert images.pulls == 1


def test_failed_source_pull_never_becomes_an_image():
    class BrokenImages:
        def json(self, _):
            raise OpsError("command_failed", "Image absent")

        def run(self, *_args, **_kwargs):
            raise OpsError("command_failed", "Registry unavailable")

    with pytest.raises(OpsError, match="Registry unavailable"):
        source_image(BrokenImages(), "docker.io/library/example:v1", "linux/amd64")


def test_package_builds_once_per_recipe_per_invocation(tmp_path):
    import shutil
    from pathlib import Path

    import yaml

    from aidevops.artifacts import Store, package

    class RecordingBuilder:
        def __init__(self):
            self.builds = 0
            self.exports = 0

        def json(self, args):
            assert args[:3] == ["podman", "image", "inspect"]
            return [{"Id": "c" * 64, "Os": "linux", "Architecture": "amd64"}]

        def run(self, args, **kwargs):
            if args[1] == "build":
                self.builds += 1
            elif args[1] == "save":
                self.exports += 1
                image_archive(
                    args[args.index("--output") + 1], marker=str(self.exports)
                )
            else:
                assert args[1] in {"tag", "untag"}

    source = Path(__file__).resolve().parents[2] / "examples/full-stack"
    project = shutil.copytree(source, tmp_path / "project")
    store = Store(tmp_path / "store")
    builder = RecordingBuilder()
    first = store.release(package(project, store.root, "linux/amd64", builder))
    assert (builder.builds, builder.exports) == (1, 3)
    assert (
        len({first.images[s].blob for s in ("api", "web", "worker", "scheduler")}) == 1
    )
    assert (
        first.compose["services"]["api"]["environment"]
        != first.compose["services"]["web"]["environment"]
    )
    path = project / "compose.yaml"
    value = yaml.safe_load(path.read_text())
    value["services"]["api"]["build"]["args"] = {"MODE": "special"}
    value["services"]["web"]["build"]["target"] = "dependencies"
    path.write_text(yaml.safe_dump(value))
    second = store.release(package(project, store.root, "linux/amd64", builder))
    assert (builder.builds, builder.exports) == (4, 8)
    assert (
        len({second.images[s].blob for s in ("api", "web", "worker", "scheduler")}) == 3
    )
    assert first.images["worker"].blob != second.images["worker"].blob


def test_seal_reads_shared_blob_once_but_checks_each_claim(
    host, release_factory, monkeypatch
):
    import aidevops.artifacts as module

    release = host.store.release(release_factory())
    release.images["another"] = release.images["web"].model_copy()
    seen = []
    original = module.inspect_archive

    def inspect(path):
        seen.append(path)
        return original(path)

    monkeypatch.setattr(module, "inspect_archive", inspect)
    host.store.seal(release)
    assert len(seen) == len(set(seen)) == 3
    release.images["another"].size += 1
    with pytest.raises(OpsError, match="size"):
        host.store.seal(release)
    release.images["another"].size -= 1
    release.images["another"].image_id = "sha256:" + "a" * 64
    with pytest.raises(OpsError, match="identity"):
        host.store.seal(release)

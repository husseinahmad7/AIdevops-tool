import io
import tarfile

import pytest

from aidevops.artifacts import inspect_archive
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

import json
import re
import shutil
import tarfile
import tempfile
import uuid
from pathlib import Path, PurePosixPath

from .compose import compile_project, find_compose, load_yaml, validate_image_reference
from .errors import OpsError, require
from .models import Image, Release
from .process import Commands
from .util import atomic_write, canonical, digest, file_hash, project_path, safe_hash


def canonicalize_export(source: Path, destination: Path):
    """Podman adds legacy layer symlinks. Copy only regular manifest-referenced bytes.

    No source member is extracted. Host uploads still reject all links. Deterministic
    headers and a config-derived reserved tag also deduplicate repeated exports.
    """
    import hashlib
    import io

    with tarfile.open(source, "r:") as archive:
        members = {}
        for member in archive:
            name = PurePosixPath(member.name)
            require(
                not name.is_absolute()
                and ".." not in name.parts
                and member.name not in members,
                "archive_path",
                "Unsafe exported archive member",
            )
            members[member.name] = member
        manifest_member = members.get("manifest.json")
        require(
            manifest_member is not None
            and manifest_member.isfile()
            and manifest_member.size < 1024**2,
            "archive_manifest",
            "Invalid exported manifest",
        )
        manifest = json.load(archive.extractfile(manifest_member))
        require(
            isinstance(manifest, list) and len(manifest) == 1,
            "archive_images",
            "Export must contain exactly one image",
        )
        entry = manifest[0]
        names = [entry["Config"], *entry["Layers"]]
        require(
            len(names) == len(set(names)),
            "archive_path",
            "Duplicate image/config member",
        )
        for name in names:
            require(
                name in members and members[name].isfile(),
                "archive_path",
                "Referenced image bytes must be regular members",
            )
        require(
            members[entry["Config"]].size <= 10 * 1024**2,
            "archive_config",
            "Exported image config is too large",
        )
        config = archive.extractfile(members[entry["Config"]]).read()
        entry["RepoTags"] = ["aidevops-bundle:" + hashlib.sha256(config).hexdigest()]
        with tarfile.open(destination, "w", format=tarfile.PAX_FORMAT) as output:
            raw_manifest = canonical(manifest)
            info = tarfile.TarInfo("manifest.json")
            info.size = len(raw_manifest)
            output.addfile(info, io.BytesIO(raw_manifest))
            for name in names:
                info = tarfile.TarInfo(name)
                info.size = members[name].size
                info.mode = 0o644
                output.addfile(info, archive.extractfile(members[name]))


def inspect_archive(path: Path):
    """Validate the outer archive without extraction or importing repository tags."""
    try:
        with tarfile.open(path, "r:") as archive:
            members = {}
            for member in archive:
                parts = PurePosixPath(member.name)
                require(
                    not parts.is_absolute()
                    and ".." not in parts.parts
                    and member.name not in members,
                    "archive_path",
                    "Unsafe or duplicate archive member",
                )
                require(
                    member.isfile() or member.isdir(),
                    "archive_path",
                    "Archive links and special files are forbidden",
                )
                require(
                    member.offset_data + member.size <= path.stat().st_size,
                    "archive_size",
                    "Archive member exceeds the available bytes",
                )
                members[member.name] = member
                require(
                    len(members) <= 100000,
                    "archive_size",
                    "Too many image archive members",
                )
            require(
                "manifest.json" in members and members["manifest.json"].size < 1024**2,
                "archive_manifest",
                "Docker archive manifest missing or too large",
            )
            manifest = json.load(archive.extractfile(members["manifest.json"]))
            require(
                isinstance(manifest, list) and len(manifest) == 1,
                "archive_images",
                "Each archive must contain exactly one image",
            )
            entry = manifest[0]
            tags = entry.get("RepoTags") or []
            require(
                len(tags) == 1
                and tags[0].startswith(
                    ("aidevops-bundle:", "localhost/aidevops-bundle:")
                )
                and "@" not in tags[0],
                "archive_tags",
                "Only a tool-owned bundle tag is permitted",
            )
            config = members.get(entry.get("Config"))
            require(
                config is not None and config.isfile() and config.size <= 10 * 1024**2,
                "archive_config",
                "Invalid Docker image configuration",
            )
            raw = archive.extractfile(config).read()
            import hashlib

            image_id = "sha256:" + hashlib.sha256(raw).hexdigest()
            require(
                tags == ["aidevops-bundle:" + image_id.split(":")[1]],
                "archive_tags",
                "Bundle tag must match its immutable configuration identity",
            )
            data = json.loads(raw)
            require(
                all(
                    layer in members and members[layer].isfile()
                    for layer in entry.get("Layers", [])
                ),
                "archive_layers",
                "Image layer missing",
            )
            platform = f"{data.get('os')}/{data.get('architecture')}"
            if data.get("variant"):
                platform += "/" + data["variant"]
            return (
                image_id,
                platform,
                list((data.get("config") or {}).get("Volumes") or {}),
            )
    except (tarfile.TarError, ValueError, KeyError, TypeError) as exc:
        raise OpsError("archive_invalid", "Invalid Docker image archive") from exc


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.blobs = root / "blobs"
        self.blobs.mkdir(parents=True, exist_ok=True, mode=0o700)
        (root / "releases").mkdir(exist_ok=True, mode=0o700)

    def blob(self, key):
        return self.blobs / safe_hash(key)

    def put(self, source: Path):
        key = file_hash(source)
        target = self.blob(key)
        if not target.exists():
            with source.open("rb") as stream:
                self.put_bytes_stream(key, stream)
        require(file_hash(target) == key, "artifact_drift", "Stored artifact changed")
        return key

    def put_bytes_stream(self, key, stream):
        import os

        fd, filename = tempfile.mkstemp(dir=self.blobs, prefix=".upload-")
        try:
            with os.fdopen(fd, "wb") as output:
                shutil.copyfileobj(stream, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            path = Path(filename)
            require(
                file_hash(path) == key, "artifact_hash", "Artifact checksum mismatch"
            )
            os.replace(path, self.blob(key))
            directory = os.open(self.blobs, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(filename).unlink(missing_ok=True)

    def seal(self, release: Release):
        value = release.model_dump(mode="json")
        key = digest(value)
        path = self.root / "releases" / (key + ".json")
        # A release often runs several commands from one image. Read the archive
        # once per seal, but independently check every service's claimed metadata.
        inspected = {}
        for image in release.images.values():
            blob = self.blob(image.blob)
            if image.blob not in inspected:
                require(
                    blob.is_file() and file_hash(blob) == image.blob,
                    "artifact_hash",
                    "Image blob is missing or corrupted",
                )
                inspected[image.blob] = (blob.stat().st_size, inspect_archive(blob))
            size, (image_id, platform, volumes) = inspected[image.blob]
            require(size == image.size, "artifact_hash", "Image blob size differs")
            require(
                (image_id, platform, sorted(volumes))
                == (image.image_id, image.platform, sorted(image.volumes)),
                "image_identity",
                "Exported image identity does not match release",
            )
        for blob_key in set(release.configs.values()):
            require(
                file_hash(self.blob(blob_key)) == blob_key,
                "artifact_hash",
                "Configuration blob mismatch",
            )
        atomic_write(path, canonical(value))
        return key

    def release(self, key):
        path = self.root / "releases" / (safe_hash(key) + ".json")
        require(path.is_file(), "release_missing", "Release is not uploaded")
        value = json.loads(path.read_text())
        require(digest(value) == key, "artifact_drift", "Release manifest changed")
        return Release.model_validate(value)


def source_image(commands, reference, platform):
    """Resolve local images first; Podman 4.x pull has no --policy option."""

    def inspect():
        values = commands.json(["podman", "image", "inspect", reference])
        require(
            isinstance(values, list) and len(values) == 1,
            "image_identity",
            "Expected one source image",
        )
        return values[0]

    def image_platform(value):
        return f"{value.get('Os')}/{value.get('Architecture')}" + (
            "/" + value["Variant"] if value.get("Variant") else ""
        )

    try:
        info = inspect()
    except OpsError as exc:
        if exc.code != "command_failed":
            raise
        info = None
    if info is None or image_platform(info) != platform:
        commands.run(
            ["podman", "pull", "--platform", platform, reference], timeout=1800
        )
        info = inspect()
    require(
        image_platform(info) == platform,
        "platform",
        "Source image platform does not match target",
    )
    require(
        bool(re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", info.get("Id", ""))),
        "image_identity",
        "Source image has no immutable ID",
    )
    return info["Id"]


def package(
    root: Path,
    output: Path,
    platform: str,
    commands=None,
    build_secrets=None,
    proxy_image="docker.io/library/traefik:v3.6",
):
    commands = commands or Commands()
    build_secrets = build_secrets or {}
    spec, compose, builds, files = compile_project(root, platform=platform)
    validate_image_reference(proxy_image)
    root = root.resolve()
    require(
        not output.resolve().is_relative_to(root),
        "output_path",
        "Artifact store must be outside the source project",
    )
    store = Store(output)
    images = {}
    # No cache across invocations. Platform, excluded files and build secret
    # mounts are shared by every build in this invocation.
    prepared = {}
    for name in [*compose["services"], "_ingress"]:
        if name in builds:
            build = builds[name]
            source_key = ("build", canonical(build))
        else:
            reference = (
                proxy_image
                if name == "_ingress"
                else compose["services"][name]["image"]
            )
            source_key = ("image", reference)
        if source_key in prepared:
            images[name] = prepared[source_key].model_copy(deep=True)
            continue
        tag = f"aidevops-bundle:{spec.stack}-{name.replace('_', '')}-{uuid.uuid4().hex}"
        if name in builds:
            with tempfile.TemporaryDirectory(prefix="aidevops-context-") as temporary:
                context = Path(temporary) / "context"
                source = Path(build["context"])
                excluded = {project_path(root, p) for p in spec.secret_files}
                excluded.update(
                    {find_compose(root).resolve(), (root / "aidevops.yml").resolve()}
                )
                original = load_yaml(find_compose(root))
                for source_service in original["services"].values():
                    env_files = source_service.get("env_file", [])
                    env_files = [env_files] if isinstance(env_files, str) else env_files
                    excluded.update(project_path(root, p) for p in env_files)
                excluded.update(Path(p).resolve() for p in build_secrets.values())

                # No declared secret is copied into the sanitized context.
                def ignored(directory, entries, excluded=excluded):
                    return [
                        entry
                        for entry in entries
                        if (Path(directory) / entry).resolve() in excluded
                        or entry == ".git"
                        or entry == ".env"
                        or entry.startswith(".env.")
                    ]

                shutil.copytree(source, context, ignore=ignored)
                ignore_source = source / ".containerignore"
                if not ignore_source.exists():
                    ignore_source = source / ".dockerignore"
                rules = ignore_source.read_text() if ignore_source.exists() else ""
                ignorefile = Path(temporary) / "ignore"
                ignorefile.write_text(
                    rules
                    + "\n.git\n**/.git\n.env\n.env.*\n**/.env\n**/.env.*\n**/id_rsa\n**/id_ed25519\n"
                )
                dockerfile = Path(build["dockerfile"]).relative_to(source)
                require(
                    (context / dockerfile).is_file(),
                    "dockerfile",
                    "Dockerfile was excluded from build context",
                )
                args = [
                    "podman",
                    "build",
                    "--format",
                    "docker",
                    "--platform",
                    platform,
                    "--ignorefile",
                    ignorefile,
                    "--file",
                    context / dockerfile,
                    "--tag",
                    tag,
                ]
                for key, value in build.get("args", {}).items():
                    args += ["--build-arg", f"{key}={value}"]
                if build.get("target"):
                    args += ["--target", build["target"]]
                for key, path in build_secrets.items():
                    require(
                        key.replace("_", "").isalnum() and Path(path).is_file(),
                        "build_secret",
                        "Invalid build secret",
                    )
                    args += ["--secret", f"id={key},src={Path(path).resolve()}"]
                commands.run([*args, context], timeout=1800)
        else:
            image = source_image(commands, reference, platform)
            commands.run(["podman", "tag", image, tag])
        try:
            with tempfile.TemporaryDirectory(prefix="aidevops-export-") as temporary:
                raw_archive = Path(temporary) / "raw.tar"
                archive = Path(temporary) / "image.tar"
                commands.run(
                    [
                        "podman",
                        "save",
                        "--format",
                        "docker-archive",
                        "--output",
                        raw_archive,
                        tag,
                    ],
                    timeout=1800,
                )
                canonicalize_export(raw_archive, archive)
                image_id, actual_platform, image_volumes = inspect_archive(archive)
                require(
                    actual_platform == platform,
                    "platform",
                    "Built/exported image platform does not match target",
                )
                blob = store.put(archive)
                images[name] = Image(
                    blob=blob,
                    size=archive.stat().st_size,
                    image_id=image_id,
                    platform=platform,
                    volumes=image_volumes,
                )
                prepared[source_key] = images[name]
        finally:
            commands.run(["podman", "untag", tag])
    for name, service in compose["services"].items():
        service["image"] = images[name].image_id
        mapped = {v["target"] for v in service.get("volumes", [])}
        require(
            set(images[name].volumes) <= mapped,
            "image_volume",
            f"Map every image-declared volume explicitly for {name}",
        )
    configs = {name: store.put(path) for name, path in files.items()}
    release = Release(spec=spec, compose=compose, images=images, configs=configs)
    return store.seal(release)

"""PostgreSQL logical backups and isolated restore, with no live-volume copying."""

import json
import re
import secrets as random_secrets
import shutil

from .errors import OpsError, require
from .process import private_environment
from .util import atomic_write, canonical, digest, utcnow


class PostgresRecovery:
    def __init__(self, state, store, secrets, policy, runtime):
        self.state, self.store, self.secrets = state, store, secrets
        self.policy, self.runtime = policy, runtime
        self.commands = runtime.commands

    def postgres(
        self,
        args,
        *,
        container,
        user,
        database="postgres",
        input=None,
        stdin=None,
        stdout=None,
    ):
        return self.commands.run(
            [
                "docker",
                "exec",
                *(["--interactive"] if input is not None or stdin is not None else []),
                container,
                *args[:1],
                *args[1:],
                "--username",
                user,
                "--no-password",
                *(
                    ["--dbname", database]
                    if args[0] in {"psql", "pg_dump", "pg_restore"}
                    else []
                ),
            ],
            input=input,
            stdin=stdin,
            stdout=stdout,
            timeout=3600,
        )

    def query(self, container, user, database, sql):
        return (
            self.postgres(
                [
                    "psql",
                    "--no-psqlrc",
                    "--tuples-only",
                    "--no-align",
                    "--set",
                    "ON_ERROR_STOP=1",
                ],
                container=container,
                user=user,
                database=database,
                input=(sql + "\n").encode(),
            )
            .decode()
            .strip()
        )

    def restic(self, args, directory):
        policy = self.policy.value.backup
        require(
            policy is not None,
            "backup_configuration",
            "Backup repository is not configured",
        )
        password_file = directory / ".restic-password"
        atomic_write(password_file, self.secrets.get(policy.password_ref).encode())
        env = private_environment(
            {key: self.secrets.get(ref) for key, ref in policy.environment.items()}
        )
        env["RESTIC_PASSWORD_FILE"] = str(password_file)
        env["RESTIC_CACHE_DIR"] = str(self.state.root / "restic-cache")
        try:
            return self.commands.run(
                ["restic", "--repo", policy.repository, "--json", *args],
                env=env,
                timeout=7200,
            )
        finally:
            password_file.unlink(missing_ok=True)

    def execute(self, operation, plan, release):
        directory = self.state.root / "recovery" / operation
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        database = release.spec.database
        require(database is not None, "database", "No configured PostgreSQL database")
        container = self.runtime.prefix(plan.stack, "stable") + "-" + database.service
        if plan.action == "backup":
            self.backup(operation, plan, release, directory, container)
        elif plan.action == "rehearse":
            try:
                require(
                    not self.state.operation(operation)["cancel"],
                    "cancelled",
                    "Rehearsal cancelled before snapshot validation",
                )
                self.validate_snapshot(operation, plan, release, directory)
            finally:
                self.cleanup_rehearsal(operation, plan.stack, directory)
            self.state.mark_verified(plan, operation)
        else:
            require(plan.action == "restore", "action", "Unsupported recovery action")
            self.restore(operation, plan, release, directory, container)

    def metadata(self, release, container):
        db = release.spec.database
        version = self.query(container, db.user, db.name, "SHOW server_version_num;")
        major = int(version) // 10000
        require(
            15 <= major <= 18,
            "postgres_version",
            "PostgreSQL adapter supports majors 15 through 18",
        )
        tablespaces = self.query(
            container,
            db.user,
            db.name,
            "SELECT count(*) FROM pg_tablespace WHERE spcname NOT IN ('pg_default','pg_global');",
        )
        require(
            tablespaces == "0",
            "postgres_tablespaces",
            "Custom tablespaces require a separate recovery adapter",
        )
        info = self.query(
            container,
            db.user,
            db.name,
            "SELECT json_build_object('encoding',pg_encoding_to_char(encoding),'collation',datcollate,'ctype',datctype) FROM pg_database WHERE datname=current_database();",
        )
        extensions = self.query(
            container,
            db.user,
            db.name,
            "SELECT COALESCE(json_agg(json_build_object('name',extname,'version',extversion) ORDER BY extname), '[]') FROM pg_extension;",
        )
        return {
            "major": major,
            "database": db.name,
            "image": release.images[db.service].image_id,
            "locale": json.loads(info),
            "extensions": json.loads(extensions),
            "created": utcnow(),
        }

    def backup(self, operation, plan, release, directory, container):
        db = release.spec.database
        payload = directory / "payload"
        payload.mkdir(exist_ok=True, mode=0o700)
        metadata = self.metadata(release, container)
        repository_id = json.loads(self.restic(["cat", "config"], directory)).get("id")
        require(
            isinstance(repository_id, str)
            and re.fullmatch(r"[0-9a-f]{64}", repository_id) is not None,
            "backup_repository",
            "Repository identity is invalid",
        )
        metadata.update(
            repository_id=repository_id,
            repository_digest=digest(
                {"repository": self.policy.value.backup.repository}
            ),
        )
        database_bytes = int(
            self.query(
                container,
                db.user,
                db.name,
                "SELECT pg_database_size(current_database());",
            )
        )
        current = self.state.stack(plan.stack)
        pinned = {plan.release}
        if current["definition"].get("previous_release"):
            pinned.add(current["definition"]["previous_release"])
        blobs = set()
        for key in pinned:
            item = self.store.release(key)
            blobs.update(image.blob for image in item.images.values())
            blobs.update(item.configs.values())
        required = (
            self.policy.value.reserve_bytes
            + 2 * database_bytes
            + sum(self.store.blob(key).stat().st_size for key in blobs)
            + 2 * self.state.path.stat().st_size
        )
        require(
            shutil.disk_usage(directory).free >= required,
            "backup_capacity",
            "Insufficient backup workspace above the runner reserve",
        )
        with (payload / "database.dump").open("wb") as stream:
            self.postgres(
                ["pg_dump", "--format=custom"],
                container=container,
                user=db.user,
                database=db.name,
                stdout=stream,
            )
        with (payload / "globals.sql").open("wb") as stream:
            self.postgres(
                ["pg_dumpall", "--globals-only"],
                container=container,
                user=db.user,
                stdout=stream,
            )
        self.state.backup(payload / "state.sqlite")
        # The off-host bundle contains active and last-good executable artifacts.
        recovery_store = payload / "artifacts"
        recovery_store.mkdir(exist_ok=True, mode=0o700)
        refs = set()
        from .compose import secret_refs

        for release_hash in pinned:
            item = self.store.release(release_hash)
            (recovery_store / "releases").mkdir(exist_ok=True)
            shutil.copy2(
                self.store.root / "releases" / (release_hash + ".json"),
                recovery_store / "releases" / (release_hash + ".json"),
            )
            (recovery_store / "blobs").mkdir(exist_ok=True)
            for key in {i.blob for i in item.images.values()} | set(
                item.configs.values()
            ):
                destination = recovery_store / "blobs" / key
                if not destination.exists():
                    shutil.copy2(self.store.blob(key), destination)
            refs.update(secret_refs(item))
        secret_directory = payload / "secrets"
        secret_directory.mkdir(exist_ok=True, mode=0o700)
        for ref in refs:
            atomic_write(secret_directory / ref, self.secrets.get(ref).encode())
            shutil.copy2(
                self.secrets.root / (".scope-" + ref),
                secret_directory / (".scope-" + ref),
            )
        self.secrets.fingerprint_data({})
        shutil.copy2(
            self.secrets.root / ".integrity-key", secret_directory / ".integrity-key"
        )
        atomic_write(payload / "host-policy.json", self.policy.path.read_bytes())
        metadata.update(
            stack=plan.stack,
            release=plan.release,
            operation=operation,
            definition=current["definition"],
            completed_jobs=sorted(self.state.completed_jobs(plan.release)),
        )
        atomic_write(payload / "metadata.json", canonical(metadata))
        from .util import file_hash

        hashes = {
            str(p.relative_to(payload)): file_hash(p)
            for p in payload.rglob("*")
            if p.is_file()
        }
        atomic_write(payload / "checksums.json", canonical(hashes))
        result = self.restic(
            [
                "backup",
                "--tag",
                "aidevops",
                "--tag",
                "stack:" + plan.stack,
                "--tag",
                "operation:" + operation,
                str(payload),
            ],
            directory,
        )
        messages = [json.loads(line) for line in result.splitlines() if line.strip()]
        summary = next((m for m in messages if m.get("message_type") == "summary"), {})
        snapshot = summary.get("snapshot_id")
        require(
            isinstance(snapshot, str)
            and bool(re.fullmatch(r"[0-9a-f]{8,64}", snapshot)),
            "backup_result",
            "Restic did not return a snapshot identity",
        )
        snapshots = json.loads(self.restic(["snapshots", snapshot], directory))
        require(
            len(snapshots) == 1
            and "operation:" + operation in snapshots[0].get("tags", []),
            "backup_result",
            "Uploaded snapshot could not be observed",
        )
        snapshot = snapshots[0]["id"]
        self.state.backup_record(snapshot, plan.stack, operation, metadata)
        self.state.event(
            operation,
            "backup_uploaded",
            {
                "snapshot": snapshot,
                "metadata_digest": digest(metadata),
                "restore_verified": False,
            },
        )
        # Keep no duplicate plaintext dump after encrypted upload succeeds.
        shutil.rmtree(payload)
        self.retain(plan.stack, directory, operation, repository_id)

    def retain(self, stack, directory, operation, repository_id):
        records = sorted(
            [
                row
                for row in self.state.backups(stack)
                if json.loads(row["metadata"]).get("repository_id") == repository_id
            ],
            key=lambda row: json.loads(row["metadata"])["created"],
            reverse=True,
        )
        keep = set()
        dates = set()
        verified = next((row["snapshot"] for row in records if row["verified"]), None)
        if verified:
            keep.add(verified)
        for row in records:
            date = json.loads(row["metadata"])["created"][:10]
            if date not in dates and len(dates) < self.policy.value.backup.keep_daily:
                keep.add(row["snapshot"])
                dates.add(date)
        candidates = {row["snapshot"] for row in records} - keep
        if not candidates:
            return
        remote = json.loads(
            self.restic(["snapshots", "--tag", "stack:" + stack], directory)
        )
        owned = {
            row["id"]
            for row in remote
            if {"aidevops", "stack:" + stack} <= set(row.get("tags", []))
        }
        require(
            candidates <= owned,
            "backup_retention",
            "Snapshot ownership changed; retention stopped",
        )
        self.restic(["forget", *sorted(candidates), "--prune"], directory)
        with self.state.connection() as db:
            for snapshot in candidates:
                db.execute(
                    "DELETE FROM backups WHERE snapshot=? AND stack=?",
                    (snapshot, stack),
                )
        self.state.event(
            operation, "backup_retention", {"forgotten": sorted(candidates)}
        )

    @staticmethod
    def scratch_names(operation):
        return "ad-restore-" + operation[:12], "ad-restore-data-" + operation[:12]

    def discard_isolated(self, operation, stack):
        isolated, volume = self.scratch_names(operation)
        label_keys = {
            "io.aidevops.owner": "aidevops",
            "io.aidevops.stack": stack,
            "io.aidevops.operation": operation,
        }
        for kind, name in (("container", isolated), ("volume", volume)):
            existing = self.runtime.inspect(kind, name)
            if existing is None:
                continue
            settings = existing.get("Config", {}) if kind == "container" else existing
            labels = settings.get("Labels") or {}
            require(
                all(labels.get(k) == v for k, v in label_keys.items()),
                "ownership",
                "Refusing to remove a resource outside this isolated restore",
            )
            if kind == "container":
                self.runtime.fence(isolated, 30)
            else:
                self.commands.run(["docker", "volume", "rm", volume])

    def cleanup_rehearsal(self, operation, stack, directory):
        try:
            try:
                self.discard_isolated(operation, stack)
            finally:
                (directory / "restore.env").unlink(missing_ok=True)
                if (directory / "download").exists():
                    shutil.rmtree(directory / "download")
        except (OpsError, OSError) as exc:
            raise OpsError(
                "rehearsal_cleanup",
                "Inspect isolated restore resources before retrying",
            ) from exc

    def validate_snapshot(self, operation, plan, release, directory):
        from .util import file_hash

        require(
            plan.snapshot is not None
            and re.fullmatch(r"[0-9a-f]{64}", plan.snapshot) is not None,
            "snapshot",
            "Restore requires a full snapshot identity",
        )
        row = next(
            (
                b
                for b in self.state.backups(plan.stack)
                if b["snapshot"] == plan.snapshot
            ),
            None,
        )
        selected = plan.recovery_details.get("snapshot_metadata")
        require(
            row is not None and selected and selected == json.loads(row["metadata"]),
            "backup_identity",
            "Selected snapshot metadata differs from the reviewed plan",
        )
        repository_id = json.loads(self.restic(["cat", "config"], directory)).get("id")
        require(
            isinstance(repository_id, str)
            and re.fullmatch(r"[0-9a-f]{64}", repository_id) is not None
            and selected.get("repository_id") == repository_id,
            "backup_repository",
            "Selected snapshot belongs to another repository identity",
        )
        op = self.state.operation(operation)
        context = op["context"]
        if not context.get("restored"):
            remote = json.loads(self.restic(["snapshots", plan.snapshot], directory))
            require(
                len(remote) == 1
                and remote[0].get("id") == plan.snapshot
                and {
                    "aidevops",
                    "stack:" + plan.stack,
                    "operation:" + selected["operation"],
                }
                <= set(remote[0].get("tags") or []),
                "backup_identity",
                "Snapshot identity or ownership changed",
            )
            destination = directory / "download"
            destination.mkdir(exist_ok=True, mode=0o700)
            # On a retry, download again instead of trusting plaintext left by a
            # previous process. Restic verifies the selected snapshot's data.
            self.restic(
                ["restore", plan.snapshot, "--target", str(destination), "--verify"],
                directory,
            )
            candidates = list(destination.rglob("metadata.json"))
            require(
                len(candidates) == 1, "backup_manifest", "Backup payload is ambiguous"
            )
            payload = candidates[0].parent
            require(
                not any(p.is_symlink() for p in destination.rglob("*")),
                "backup_integrity",
                "Unexpected link in backup",
            )
            hashes = json.loads((payload / "checksums.json").read_text())
            files = {
                str(p.relative_to(payload)) for p in payload.rglob("*") if p.is_file()
            } - {"checksums.json"}
            require(
                isinstance(hashes, dict)
                and set(hashes) == files
                and {
                    "metadata.json",
                    "database.dump",
                    "globals.sql",
                    "state.sqlite",
                    "host-policy.json",
                }
                <= files
                and all(
                    file_hash(payload / key) == value for key, value in hashes.items()
                ),
                "backup_integrity",
                "Backup files or checksums differ from the manifest",
            )
            metadata = json.loads((payload / "metadata.json").read_text())
            require(
                metadata == selected
                and metadata["stack"] == plan.stack
                and metadata["database"] == release.spec.database.name
                and metadata["image"]
                == release.images[release.spec.database.service].image_id,
                "backup_identity",
                "Backup identity does not match the planned snapshot and database",
            )
            context["restore_metadata"] = metadata
        database = release.spec.database
        isolated, volume = self.scratch_names(operation)
        source = release.compose["services"][database.service]
        mounts = [
            v for v in source["volumes"] if v["type"] == "volume" and not v["read_only"]
        ]
        require(
            len(mounts) == 1,
            "postgres_volume",
            "PostgreSQL recovery requires one explicit writable data volume",
        )
        logical = mounts[0]["source"]
        if not context.get("restored"):
            self.discard_isolated(operation, plan.stack)
            self.commands.run(
                [
                    "docker",
                    "volume",
                    "create",
                    "--label",
                    "io.aidevops.owner=aidevops",
                    "--label",
                    "io.aidevops.stack=" + plan.stack,
                    "--label",
                    "io.aidevops.operation=" + operation,
                    volume,
                ]
            )
            bootstrap = "ad_restore_" + operation[:16]
            env_file = directory / "restore.env"
            atomic_write(
                env_file,
                f"POSTGRES_USER={bootstrap}\nPOSTGRES_PASSWORD={random_secrets.token_hex(32)}\nPOSTGRES_DB={bootstrap}\n".encode(),
            )
            args = [
                "docker",
                "run",
                "--detach",
                "--name",
                isolated,
                "--network",
                "none",
                "--restart",
                "no",
                "--label",
                "io.aidevops.owner=aidevops",
                "--label",
                "io.aidevops.stack=" + plan.stack,
                "--label",
                "io.aidevops.operation=" + operation,
                "--env-file",
                env_file,
                "--mount",
                f"type=volume,src={volume},dst={mounts[0]['target']}",
                self.runtime.local_image_id(release.images[database.service].image_id),
            ]
            try:
                self.commands.run(args)
            finally:
                env_file.unlink(missing_ok=True)
            for attempt in range(60):
                try:
                    self.query(isolated, bootstrap, bootstrap, "SELECT 1;")
                    break
                except OpsError:
                    require(
                        attempt < 59,
                        "restore_startup",
                        "Isolated database failed to initialize",
                    )
                    import time

                    time.sleep(1)
            with (payload / "globals.sql").open("rb") as stream:
                self.postgres(
                    ["psql", "--no-psqlrc", "--set", "ON_ERROR_STOP=1"],
                    container=isolated,
                    user=bootstrap,
                    database=bootstrap,
                    stdin=stream,
                )
            with (payload / "database.dump").open("rb") as stream:
                self.postgres(
                    [
                        "pg_restore",
                        "--exit-on-error",
                        "--clean",
                        "--if-exists",
                        "--create",
                    ],
                    container=isolated,
                    user=bootstrap,
                    database="template1",
                    stdin=stream,
                )
            for sql in database.assertions:
                statement = sql.strip().rstrip(";")
                require(
                    statement.lower().startswith("select ")
                    and ";" not in statement
                    and "--" not in statement
                    and "/*" not in statement,
                    "assertion",
                    "Restore assertions must be single SELECT boolean queries",
                )
                output = (
                    self.postgres(
                        [
                            "psql",
                            "--no-psqlrc",
                            "--quiet",
                            "--tuples-only",
                            "--no-align",
                            "--set",
                            "ON_ERROR_STOP=1",
                        ],
                        container=isolated,
                        user=bootstrap,
                        database=database.name,
                        input=(
                            "BEGIN READ ONLY;\n" + statement + ";\nROLLBACK;\n"
                        ).encode(),
                    )
                    .decode()
                    .strip()
                )
                require(
                    output in {"t", "true", "1"},
                    "restore_assertion",
                    "A restore assertion did not return true",
                )
            observed = self.metadata(release, isolated)
            require(
                observed["major"] == context["restore_metadata"]["major"]
                and observed["locale"] == context["restore_metadata"]["locale"]
                and observed["extensions"] == context["restore_metadata"]["extensions"],
                "restore_validation",
                "Restored database metadata differs from backup",
            )
            context["restored"] = True
            context["restore_volume"] = volume
            self.state.update(operation, context=context)
        return context, logical

    def restore(self, operation, plan, release, directory, original):
        require(
            plan.action == "restore", "action", "Live cutover requires a restore plan"
        )
        context, logical = self.validate_snapshot(operation, plan, release, directory)
        self.state.mark_verified(plan, operation)
        isolated, volume = self.scratch_names(operation)
        # Writers are quiesced only after isolated validation, preserving the original volume.
        self.runtime.satisfied_jobs = set(
            context["restore_metadata"].get("completed_jobs", [])
        )
        self.runtime.stop_app(release)
        self.runtime.fence(isolated, 30)
        self.runtime.fence(original, 30)
        current = self.state.stack(plan.stack)
        definition = current["definition"]
        definition.setdefault("volume_overrides", {})[logical] = volume
        self.runtime.stable(release, operation, definition)
        generation = "r" + operation[:12]
        self.runtime.ensure_ingress(release, self.policy.value)
        self.runtime.attach_stable(release, generation)
        self.runtime.connect_ingress(release, generation)
        self.runtime.http(release, generation, operation)
        self.runtime.handover(release, generation, operation)
        self.runtime.check_services(release, generation)
        self.runtime.publish(release, generation, self.policy.value)
        self.runtime.verify_routes(release, generation, self.policy.value)
        self.runtime.check_services(release, generation)
        definition["generation"] = generation
        self.state.set_stack(plan.stack, plan.release, definition)
        self.state.event(
            operation,
            "database_cutover",
            {"snapshot": plan.snapshot, "original_volume_preserved": True},
        )
        # The durable restored marker makes subsequent resume independent of dump files.
        if (directory / "download").exists():
            shutil.rmtree(directory / "download")

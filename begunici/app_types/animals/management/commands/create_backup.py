"""Validate pg_dump while streaming to age. Only ciphertext reaches the backup volume."""
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ._sql_backup import (
    AUTO_NAME, ENCRYPTED_NAME, HEADER, available, backup_root, connection_args, database_env,
    encrypted_digest, sql_digest,
)

LEGACY_FORMAT = object()


@contextmanager
def creation_lock(root):
    """Lock the directory across web workers and scheduled commands. No stale PID on crash."""
    if os.name == "nt":
        import msvcrt
        with (root / ".backup.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            yield
    else:
        import fcntl
        fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)


def encrypt_dump(command, db, recipient, out):
    # Never materialize plaintext. An invalid dump or a failure of either
    # subprocess leaves only an unpublished, encrypted .part file.
    with subprocess.Popen(["age", "--encrypt", "-r", recipient], stdin=subprocess.PIPE,
                          stdout=out, stderr=subprocess.DEVNULL) as age:
        with subprocess.Popen(command, env=database_env(db), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as dump:
            sql_digest(dump.stdout, snapshot=age.stdin)
        if dump.returncode:
            raise CommandError("pg_dump завершился с ошибкой. Предыдущие копии сохранены.")
    if age.returncode:
        raise CommandError("Не удалось зашифровать копию age. Предыдущие копии сохранены.")
    os.fsync(out.fileno())
    return encrypted_digest(out)


class Command(BaseCommand):
    help = "Создание зашифрованной SQL-копии базы данных."

    def execute(self, *args, **options):
        # Neither the management CLI nor call_command (including HTTP and
        # scheduled jobs) may enter the pre-encryption Python compatibility path.
        if not getattr(settings, "BACKUP_AGE_RECIPIENT", ""):
            raise CommandError("Задайте открытый ключ X25519 в BACKUP_AGE_RECIPIENT.")
        return super().execute(*args, **options)

    def add_arguments(self, parser):
        parser.add_argument("--auto", action="store_true", help="Создать автоматическую копию за сегодня.")

    def handle(self, *args, **options):
        automatic = options["auto"]
        name = datetime.now().strftime("auto_backup_%Y-%m-%d.sql" if automatic else "backup_%Y-%m-%d_%H-%M-%S.sql")
        db = settings.DATABASES["default"]
        command = ["pg_dump", *connection_args(db), "--format=plain", "--no-owner", "--no-privileges",
                   "--lock-wait-timeout=60s",
                   "--dbname=" + db["NAME"]]
        # Older embedded configurations predate the setting. The deployed settings
        # always define it, including when the environment variable is missing.
        recipient = getattr(settings, "BACKUP_AGE_RECIPIENT", LEGACY_FORMAT)
        if recipient is not LEGACY_FORMAT and (
            not isinstance(recipient, str) or not re.fullmatch(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}", recipient)
        ):
            raise CommandError("Задайте открытый ключ X25519 в BACKUP_AGE_RECIPIENT.")
        try:
            root = backup_root(create=True)
            if recipient is LEGACY_FORMAT:
                destination = self.legacy_dump(root, name, command, db)
            else:
                with creation_lock(root):
                    destination = self.encrypted_dump(root, name, command, db, recipient)
                    # The Compose deployment keeps every archive until the owner
                    # confirms independent storage and a retention policy.
                    if automatic and os.environ.get("BACKUP_KEEP_ALL") != "1":
                        self.rotate(root, destination, encrypted=True)
        except OSError as exc:
            raise CommandError("Не удалось создать копию. Проверьте занятость, место, наличие age и pg_dump.") from exc

        if automatic and recipient is LEGACY_FORMAT:
            self.rotate(root, destination, encrypted=False)
        # BackupManager checks for this exact marker.
        self.stdout.write(self.style.SUCCESS(f"Backup created successfully: {destination}"))
        return str(destination)

    def encrypted_dump(self, root, name, command, db, recipient):
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=root, suffix=".part", delete=False) as out:
                pending = Path(out.name)
                digest = encrypt_dump(command, db, recipient, out)
            destination = root / f"{Path(name).stem}_{digest}.sql.age"
            os.replace(pending, destination)
            pending = None
            return destination
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def legacy_dump(self, root, name, command, db):
        pending = None
        try:
            destination = root / name
            with tempfile.NamedTemporaryFile(dir=root, suffix=".part", delete=False) as out:
                pending = Path(out.name)
                # A SQL comment keeps the script directly usable with psql. It detects corruption, not forgery.
                out.write(HEADER + b"0" * 64 + b"\n")
                out.flush()
                start = out.tell()
                result = subprocess.run(command, env=database_env(db), stdout=out, stderr=subprocess.DEVNULL)
                if result.returncode:
                    raise CommandError("pg_dump завершился с ошибкой. Предыдущие копии сохранены.")
                out.seek(start)
                digest = sql_digest(out)
                # pg_dump can set O_APPEND on its inherited stdout. A separate
                # descriptor is required to overwrite the reserved checksum.
                with pending.open("r+b") as header:
                    if not os.path.samestat(os.fstat(out.fileno()), os.fstat(header.fileno())):
                        raise CommandError("Временная копия изменилась.")
                    header.seek(len(HEADER))
                    header.write(digest)
                    header.flush()
                    os.fsync(header.fileno())
                    header.seek(0)
                    if header.readline() != HEADER + digest + b"\n":
                        raise CommandError("Ошибка записи контрольной суммы.")
            os.replace(pending, destination)
            pending = None
            return destination
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def rotate(self, root, destination, *, encrypted):
        # Do not rotate legacy files during the transition to encrypted storage.
        pattern = ENCRYPTED_NAME if encrypted else AUTO_NAME
        try:
            older = [path for path, _ in available(root)
                     if path != destination and path.name.startswith("auto_") and pattern.fullmatch(path.name)]
            # A restart can produce several encrypted files on the same day.
            # First retain the newest copy for each of the last three days.
            # Keep recent same-day copies only while fewer dates are available.
            by_day = {}
            for path in [destination, *older]:
                by_day.setdefault(path.name[:len("auto_backup_YYYY-MM-DD")], path)
            keep = set(list(by_day.values())[:3])
            for path in older:
                if len(keep) < 3:
                    keep.add(path)
                elif path not in keep:
                    path.unlink()
        except OSError:
            self.stderr.write("Копия сохранена. Проверьте очистку старых автоматических копий.")

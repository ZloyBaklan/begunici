"""Validate PostgreSQL scripts, including archives encrypted for an offline age identity."""
from contextlib import contextmanager
import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path

from django.conf import settings
from django.core.management.base import CommandError


AUTO_NAME = re.compile(r"auto_backup_[0-9]{4}-[0-9]{2}-[0-9]{2}\.sql")
MANUAL_NAME = re.compile(r"(?:safety_)?backup_[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}\.sql")
ENCRYPTED_NAME = re.compile(
    r"(?:auto_backup_[0-9]{4}-[0-9]{2}-[0-9]{2}|backup_[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2})"
    r"_(?P<digest>[a-f0-9]{64})\.sql\.age"
)
AGE_HEADER = b"age-encryption.org/v1\n-> X25519 "
HEADER = b"-- Begunici SQL v1 sha256="
START = re.compile(rb"\A(?:\\restrict [a-zA-Z0-9]+\r?\n\s*)?--\r?\n-- PostgreSQL database dump\r?\n--\r?\n")
END = re.compile(rb"\n-- PostgreSQL database dump complete\r?\n--\s*(?:\\unrestrict [a-zA-Z0-9]+\s*)?\Z")


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def backup_root(*, create=False):
    root = Path(settings.BASE_DIR).resolve() / "backups"
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or is_link(info):
        raise CommandError("Ожидается локальная папка резервных копий без перенаправлений.")
    return root


def available(root, *, rejected=None):
    """Optionally collect unusable backup entries during the same directory scan."""
    copies = []
    for path in root.iterdir():
        if not (AUTO_NAME.fullmatch(path.name) or MANUAL_NAME.fullmatch(path.name)
                or ENCRYPTED_NAME.fullmatch(path.name)):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if (info is not None and stat.S_ISREG(info.st_mode) and not is_link(info)
                and info.st_nlink == 1 and info.st_size):
            copies.append((path, info))
        elif rejected is not None:
            rejected.add(path)
    return sorted(copies, key=lambda item: (item[1].st_ctime_ns, item[0].name), reverse=True)


def sql_digest(stream, *, snapshot=None):
    """Check pg_dump framing in bounded memory, copying the same bytes when restoring."""
    head = tail = b""
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        if not head:
            head = chunk[:4096]
        tail = (tail + chunk)[-4096:]
        digest.update(chunk)
        if snapshot is not None:
            snapshot.write(chunk)
    if not START.match(head) or not END.search(tail):
        raise CommandError("Нет начала или конца полной SQL-копии pg_dump.")
    return digest.hexdigest().encode("ascii")


def encrypted_digest(stream):
    """Hash the ciphertext so it can also be verified without the private identity."""
    stream.seek(0)
    if stream.read(len(AGE_HEADER)) != AGE_HEADER:
        raise CommandError("Ожидается зашифрованная копия age (X25519).")
    stream.seek(0)
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return digest


@contextmanager
def checked_file(path, selected, *, encrypted_only=False):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        actual = os.fstat(stream.fileno())
        current = path.lstat()
        if (is_link(current) or not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                or not os.path.samestat(selected, actual) or not os.path.samestat(current, actual)
                or actual.st_size != selected.st_size or actual.st_mtime_ns != selected.st_mtime_ns):
            raise CommandError("Выбранный файл изменился.")
        match = ENCRYPTED_NAME.fullmatch(path.name)
        if match:
            if encrypted_digest(stream) != match["digest"]:
                raise CommandError("Контрольная сумма зашифрованной копии не совпадает.")
        elif encrypted_only:
            raise CommandError("Передавать можно только зашифрованные резервные копии.")
        yield stream


def verified_snapshot(path, selected, snapshot, *, trust_legacy, identity_file=None):
    # Never give psql the original path or an unverified decryption stream.
    with checked_file(path, selected) as stream:
        if ENCRYPTED_NAME.fullmatch(path.name):
            if not identity_file:
                raise CommandError("Для зашифрованной копии нужен --identity-file.")
            identity = Path(identity_file)
            if (not identity.is_absolute() or identity.resolve().is_relative_to(path.parent.resolve())
                    or not identity.is_file() or is_link(identity.lstat())):
                raise CommandError("Укажите отдельный обычный файл ключа вне каталога копий.")
            result = subprocess.run(
                ["age", "--decrypt", "-i", str(identity)], stdin=stream, stdout=snapshot, stderr=subprocess.DEVNULL,
            )
            if result.returncode:
                raise CommandError("Копия не расшифрована. Проверьте ключ и целостность архива.")
            snapshot.seek(0)
            sql_digest(snapshot)
        else:
            if identity_file:
                raise CommandError("Вместе с --identity-file выберите зашифрованную копию.")
            first = stream.readline(128)
            if first.startswith(HEADER):
                expected = first[len(HEADER):].rstrip(b"\r\n")
                if not re.fullmatch(rb"[0-9a-f]{64}", expected) or sql_digest(stream, snapshot=snapshot) != expected:
                    raise CommandError("Контрольная сумма SQL-копии не совпадает.")
            elif trust_legacy:
                stream.seek(0)
                sql_digest(stream, snapshot=snapshot)
            else:
                raise CommandError("Для старой копии без SHA-256 отдельно проверьте источник и укажите --trust-legacy.")
    snapshot.seek(0)
    # pg_dump 17 emits a setting unknown to the project's PostgreSQL 16.
    # Touch only the prologue in the verified, private copy, never COPY data.
    head = snapshot.read(4096)
    if b"-- Dumped from database version 16." in head:
        match = re.search(
            rb"(?m)^SET statement_timeout = 0;\r?\nSET lock_timeout = 0;\r?\n"
            rb"SET idle_in_transaction_session_timeout = 0;\r?\n(SET transaction_timeout = 0;)\r?$",
            head,
        )
        if match and head.index(b"SET statement_timeout") == match.start():
            snapshot.seek(match.start(1))
            snapshot.write(b"-- ")
    snapshot.seek(0)


def connection_args(db):
    return [f"--host={db['HOST']}", f"--port={db['PORT']}", f"--username={db['USER']}", "--no-password"]


def database_env(db):
    env = os.environ.copy()
    for key in ("PGSERVICE", "PGSERVICEFILE", "PGHOSTADDR", "PGDATABASE", "PGOPTIONS"):
        env.pop(key, None)
    env["PGPASSWORD"] = db["PASSWORD"] or ""
    env["PGCONNECT_TIMEOUT"] = "15"
    return env

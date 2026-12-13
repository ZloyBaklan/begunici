"""Verify every encrypted local backup against Yandex Disk. Never modify the source volume."""
import os
from pathlib import Path
import re
import time

import requests
import yadisk
from django.core.checks import Tags
from django.core.management.base import BaseCommand, CommandError

from ._sql_backup import ENCRYPTED_NAME, available, backup_root, checked_file, is_link


SUCCESS = Path("/tmp/cloud.success")
REQUEST_OPTIONS = {"timeout": (5, 60), "n_retries": 0}
FIELDS = ["type", "size", "sha256"]


def cloud_settings(root):
    folder = os.environ.get("YANDEX_FOLDER_PATH", "").rstrip("/")
    if (not re.fullmatch(r"(?:app:|disk:)?/[^\\\x00-\x1f]+", folder)
            or any(part in {"", ".", ".."} for part in folder.split("/")[1:])):
        raise CommandError("Укажите подтверждённый каталог Яндекс Диска в YANDEX_FOLDER_PATH.")
    token = os.environ.get("YANDEX_ACCESS_TOKEN", "").strip()
    filename = os.environ.get("YANDEX_TOKEN_FILE", "")
    if bool(token) == bool(filename):
        raise CommandError("Укажите только один из двух параметров YANDEX_TOKEN_FILE и YANDEX_ACCESS_TOKEN.")
    if filename:
        path = Path(filename)
        try:
            if (not path.is_absolute() or path.resolve().is_relative_to(root)
                    or not path.is_file() or is_link(path.lstat()) or path.stat().st_size > 8192):
                raise ValueError
            token = path.read_text(encoding="ascii").strip()
        except (OSError, ValueError, RuntimeError):
            raise CommandError("Проверьте отдельный файл YANDEX_TOKEN_FILE и доступ к нему.") from None
    if not re.fullmatch(r"[!-~]{1,8192}", token):
        raise CommandError("Проверьте формат токена Яндекс Диска.")
    return folder, token


def verify_copy(client, folder, path, info, *, upload):
    remote = f"{folder}/{path.name}"
    # Use the same verified descriptor for upload. A prior local receipt proves
    # nothing about the current account, destination or state of the object.
    with checked_file(path, info, encrypted_only=True) as stream:
        try:
            meta = client.get_meta(remote, fields=FIELDS)
        except yadisk.exceptions.PathNotFoundError:
            if not upload:
                raise
            if not client.exists(folder):
                client.mkdir(folder)
            try:
                client.upload(stream, remote, overwrite=False)
            except yadisk.exceptions.PathExistsError:
                # A concurrent uploader may have just finished. Verify its bytes too.
                pass
            meta = client.get_meta(remote, fields=FIELDS)
        digest = ENCRYPTED_NAME.fullmatch(path.name)["digest"]
        if (meta.type != "file" or meta.size != info.st_size
                or not isinstance(meta.sha256, str) or meta.sha256.lower() != digest):
            raise CommandError("Размер, тип или SHA-256 объекта на Диске не подтверждены.")


class Command(BaseCommand):
    # This file-only worker must be able to deliver existing copies even when
    # the website's URL configuration (e.g. catalogue views) cannot be loaded.
    requires_system_checks = (Tags.compatibility, Tags.files, Tags.models, Tags.security)
    help = ("Яндекс Диск. Без флагов и с --status только сверяет копии. "
            "Запуском службы и журналом управляет Docker Compose, локальный кеш не нужен.")

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--check-once", action="store_true", help="Отправить недостающие копии и сверить все.")
        mode.add_argument("--status", action="store_true", help="Только сверить копии без отправки.")
        mode.add_argument("--daemon", action="store_true", help="Выполнять отправку и сверку в цикле.")

    def handle(self, *args, **options):
        # call_command() can supply keyword flags without argparse validation.
        if sum(bool(options[name]) for name in ("daemon", "check_once", "status")) > 1:
            raise CommandError("Укажите только один режим облачной службы.")
        daemon = options["daemon"]
        upload = daemon or options["check_once"]
        if daemon:
            self.clear_health()
        while True:
            try:
                self.check_for_new_backups(upload=upload)
            except CommandError as exc:
                if not daemon:
                    raise
                self.clear_health()
                self.stderr.write(f"{exc} Повтор через 60 секунд.")
                time.sleep(60)
            else:
                if not daemon:
                    return
                # Only the daemon owns this marker, never a parallel status probe.
                try:
                    self.clear_health()
                    SUCCESS.touch(mode=0o600, exist_ok=False)
                except OSError:
                    raise CommandError("Не удалось записать метку контроля облачной службы.") from None
                time.sleep(300)

    @staticmethod
    def clear_health():
        try:
            SUCCESS.unlink(missing_ok=True)
        except OSError:
            raise CommandError("Не удалось сбросить метку контроля облачной службы.") from None

    def check_for_new_backups(self, *, upload):
        try:
            root = backup_root()
            folder, token = cloud_settings(root)
            # A writer can publish a new .age file at any time. Count damaged
            # siblings in the same scan, leaving later arrivals for the next pass.
            rejected = set()
            files = [(path, info) for path, info in available(root, rejected=rejected)
                     if ENCRYPTED_NAME.fullmatch(path.name)]
        except OSError:
            raise CommandError("Проверьте подключение и доступность каталога резервных копий.") from None
        if not files:
            raise CommandError("Нет доступных зашифрованных копий для облачной проверки.")
        try:
            client = yadisk.YaDisk(token=token, default_args=REQUEST_OPTIONS.copy())
        except Exception:
            raise CommandError("Не удалось открыть клиент Яндекс Диска.") from None
        failed = sum(1 for path in rejected if ENCRYPTED_NAME.fullmatch(path.name))
        network_failures = 0
        for path, info in files:
            try:
                verify_copy(client, folder, path, info, upload=upload)
            except Exception as exc:
                # HTTP exceptions may contain a token, a signed URL or a response body.
                # Never echo third-party messages or traces in CLI or daemon logs.
                failed += 1
                self.stderr.write(f"Копия {path.name} не подтверждена ({type(exc).__name__}).")
                # An offline farm shouldn't wait for a separate timeout on each
                # historical file. The next pass starts with the newest copy.
                if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
                    network_failures += 1
                    if network_failures >= 2:
                        raise CommandError("Нет устойчивой связи с Яндекс Диском. Сверка не завершена.") from None
                    continue
            network_failures = 0
        if failed:
            raise CommandError(f"Облачная проверка не пройдена. Число неподтверждённых копий — {failed}.")
        self.stdout.write(f"На Яндекс Диске сверены размер и SHA-256 копий (всего {len(files)}).")

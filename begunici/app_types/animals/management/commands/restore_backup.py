"""Restore a trusted age or legacy SQL backup only into a separate empty recovery database."""
import re
import subprocess
import tempfile
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ._sql_backup import available, backup_root, connection_args, database_env, verified_snapshot


# psql runs the checks and script on the same connection in one transaction.
# The only substituted value is the strictly validated recovery database name.
CHECK_EMPTY = """
DO $guard$
BEGIN
    IF pg_catalog.current_database() <> '{target}' OR NOT pg_catalog.pg_try_advisory_xact_lock(81154002) THEN
        RAISE EXCEPTION 'Unexpected or busy recovery database';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('information_schema', 'public'))
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE relnamespace = 'public'::regnamespace)
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE pronamespace = 'public'::regnamespace)
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_type WHERE typnamespace = 'public'::regnamespace)
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname <> 'plpgsql')
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_largeobject_metadata)
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid())
    THEN
        RAISE EXCEPTION 'Recovery database must be empty and unused';
    END IF;
END;
$guard$;
"""
CHECK_RESULT = """
DO $guard$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.django_migrations) THEN
        RAISE EXCEPTION 'Missing Django migration history';
    END IF;
    -- Check the effective ACL entries inside the transaction, without
    -- altering existing roles or granting any rights to the application.
    IF EXISTS (
        SELECT FROM pg_catalog.pg_namespace n,
            LATERAL pg_catalog.aclexplode(COALESCE(n.nspacl, pg_catalog.acldefault('n', n.nspowner))) a
        WHERE n.nspname = 'public' AND a.grantee = 0 AND a.privilege_type = 'CREATE'
    ) OR EXISTS (
        SELECT FROM pg_catalog.pg_class c, LATERAL pg_catalog.aclexplode(c.relacl) a
        WHERE c.relnamespace = 'public'::regnamespace AND a.grantee = 0
    ) OR EXISTS (
        SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_attribute col ON col.attrelid = c.oid,
            LATERAL pg_catalog.aclexplode(col.attacl) a
        WHERE c.relnamespace = 'public'::regnamespace AND a.grantee = 0
    ) THEN
        RAISE EXCEPTION 'Unexpected PUBLIC privileges in recovery database';
    END IF;
END;
$guard$;
"""


class Command(BaseCommand):
    help = "Восстановление доверенной SQL-копии только в отдельную пустую базу recovery_…"

    def add_arguments(self, parser):
        parser.add_argument("--file", help="Точное имя копии из списка, без пути.")
        parser.add_argument("--number", type=int, help="Номер копии из списка.")
        parser.add_argument("--list", action="store_true", help="Только показать список локальных копий.")
        parser.add_argument("--target", help="Имя отдельной пустой базы recovery_…")
        parser.add_argument("--force", action="store_true", help="Подтвердить доверенный источник без диалога.")
        parser.add_argument("--trust-legacy", action="store_true", help="Разрешить проверенный старый дамп без SHA-256.")
        parser.add_argument("--identity-file", help="Абсолютный путь к закрытому ключу age вне каталога копий.")

    def handle(self, *args, **options):
        db = settings.DATABASES["default"]
        target = options["target"] or ""
        if not options["list"] and (not re.fullmatch(r"recovery_[a-z0-9_]{1,48}", target) or target == db["NAME"]):
            raise CommandError("Укажите отдельную пустую базу recovery_… через --target. Рабочая БД запрещена.")
        try:
            try:
                files = available(backup_root())
            except FileNotFoundError:
                files = []
            if options["list"]:
                self.list_backups(files)
                return
            selected = self.select_file(files, options["file"], options["number"])
            if selected is None:
                self.stdout.write("Операция отменена.")
                return
            path, info = selected
            self.stdout.write(f"Копия {path.name}, целевая база {target}.")
            if not options["force"]:
                self.stdout.write("SQL содержит исполняемые команды. Проверьте происхождение копии независимо от SHA-256.")
                if input("Если доверяете источнику, введите имя целевой базы для подтверждения: ") != target:
                    self.stdout.write("Операция отменена.")
                    return
            with tempfile.TemporaryFile() as snapshot:
                verified_snapshot(path, info, snapshot, trust_legacy=options["trust_legacy"],
                                  identity_file=options.get("identity_file"))
                command = [
                    "psql", *connection_args(db), "--no-psqlrc", "--quiet", "--set=ON_ERROR_STOP=on",
                    "--single-transaction", "--dbname=" + target,
                    "--command=" + CHECK_EMPTY.format(target=target), "--file=-", "--command=" + CHECK_RESULT,
                ]
                result = subprocess.run(command, env=database_env(db), stdin=snapshot,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if result.returncode:
                    raise CommandError("Восстановление прервано. Проверьте пустоту базы, SQL и полномочия PUBLIC.")
        except (KeyboardInterrupt, EOFError):
            raise CommandError("Восстановление прервано. Проверьте состояние отдельной базы.") from None
        except OSError as exc:
            raise CommandError("Проверьте папку копий, свободное место и наличие psql и age.") from exc
        self.stdout.write(self.style.SUCCESS(f"Копия восстановлена в {target}. Сверьте данные. Сервис не переключался."))

    def list_backups(self, files):
        if not files:
            self.stdout.write("Файлы бэкапов не найдены.")
        for index, (path, info) in enumerate(files, 1):
            created = datetime.fromtimestamp(info.st_ctime).strftime("%Y-%m-%d %H:%M:%S")
            self.stdout.write(f"{index:2d}. {path.name} | {info.st_size / 1024**2:.1f} MB | {created}")

    def select_file(self, files, filename, number):
        if filename is not None and number is not None:
            raise CommandError("Укажите только имя или только номер копии.")
        if filename is not None:
            for path, info in files:
                if path.name == filename:
                    return path, info
            raise CommandError("Укажите точное имя файла из --list без пути.")
        if number is None:
            self.list_backups(files)
            if not files:
                raise CommandError("Нет доступных копий.")
            try:
                number = int(input("Введите номер бэкапа (0 для отмены): "))
            except ValueError:
                raise CommandError("Введите число.") from None
            if number == 0:
                return None
        if not 1 <= number <= len(files):
            raise CommandError("Неверный номер копии.")
        return files[number - 1]

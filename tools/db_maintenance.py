"""Local Begunici maintenance. Never echo connection secrets or raw database results."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import db_roles
else:
    import db_roles


ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".env"
DB = os.environ.get("BEGUNICI_DB_CONTAINER", "begunici-postgres")
PSQL = ["psql", "-X", "-w", "-qAt", "-U", "admin", "-d", "begunici", "-v", "ON_ERROR_STOP=1"]
PG16_IMAGE = re.compile(r"postgres:16\.(0|[1-9][0-9]?)(?:-(?:bookworm|trixie))?(@sha256:[0-9a-f]{64})?")
LOCAL_PG_IMAGE = re.compile(r"begunici-db:16\.16-([0-9a-f]{64})")
BASE_LABEL = "org.begunici.postgres.base"
VERIFIED_BASE = "postgres:16.16-bookworm@sha256:cd0e9518bda5f2ea667ff84d22795d089720c883f288e215d97ce57437e8ef37"


def docker(*args, data=None, source=None, output=subprocess.PIPE):
    p = subprocess.run(["docker", *args], input=data, stdin=source, stdout=output,
                       stderr=subprocess.PIPE, cwd=ROOT)
    if p.returncode:
        raise RuntimeError(f"Ошибка Docker ({args[0]}). Проверьте контейнер, том и доступность БД.")
    return p.stdout


def sql(container, query, *, database="begunici"):
    if database != "begunici" and not re.fullmatch(r"recovery_[a-z0-9_]{1,48}", database):
        raise RuntimeError("Укажите begunici или имя отдельной базы recovery_…")
    client = PSQL.copy()
    client[client.index("-d") + 1] = database
    return docker("exec", "-i", container, *client, data=query.encode()).decode().strip()


def fingerprint(container, *, database="begunici"):
    # Hash each row, sort the fixed-width hashes, then hash the set with multiplicity.
    # Only counts and digests cross the container boundary. Run with writers stopped.
    summary = sql(container, r"""
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL DateStyle TO 'ISO, YMD';
SET LOCAL bytea_output TO 'hex';
SET LOCAL extra_float_digits TO 3;
SET LOCAL row_security TO off;
SELECT format($q$SELECT 'T', %L, count(*),
 encode(sha256(string_agg(h, ''::bytea ORDER BY h)), 'hex')
 FROM (SELECT sha256(convert_to(row_to_json(t)::text, 'UTF8')) h FROM public.%I t) r$q$, relname, relname)
FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'
ORDER BY relname COLLATE "C"
\gexec
SELECT format($q$SELECT 'S', %L, last_value, is_called FROM public.%I$q$, relname, relname)
FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'S'
ORDER BY relname COLLATE "C"
\gexec
COMMIT;
""", database=database)
    tables = [line for line in summary.splitlines() if line.startswith("T|")]
    sequences = [line for line in summary.splitlines() if line.startswith("S|")]
    if not any(row.startswith("T|django_migrations|") for row in tables):
        raise RuntimeError("В выбранной базе нет ожидаемой схемы Django.")
    return dict(tables=len(tables), sequences=len(sequences),
                rows=sum(int(row.split("|")[2]) for row in tables),
                sha256=hashlib.sha256(summary.encode()).hexdigest())


def guard(volume, *, applying, checking=False):
    db_roles.no_overrides()
    if ENV.is_symlink() or not ENV.is_file():
        raise RuntimeError("Требуется обычный локальный файл .env.")
    info = json.loads(docker("inspect", DB))[0]
    mounts = [m for m in info["Mounts"] if m["Destination"] == "/var/lib/postgresql/data"]
    if len(mounts) != 1 or mounts[0].get("Name") != volume or not info["State"]["Running"]:
        raise RuntimeError("Контейнер БД остановлен или подключён другой том.")
    project = info["Config"]["Labels"]["com.docker.compose.project"]
    if info["Config"]["Labels"]["com.docker.compose.service"] != "db":
        raise RuntimeError("Неожиданный сервис БД.")
    check_running_image(info)
    if checking:
        return info
    others = docker("ps", "--filter", "label=com.docker.compose.project=" + project,
                    "--format", "{{.Names}}").decode().splitlines()
    if set(others) != {DB}:
        raise RuntimeError("Сначала остановите приложения этого проекта. Оставьте запущенной только БД.")
    if sql(DB, """SELECT count(*) FROM pg_stat_activity
                  WHERE backend_type='client backend' AND pid<>pg_backend_pid();""") != "0":
        raise RuntimeError("Сначала отключите остальные клиенты от кластера.")
    if applying:
        if info["HostConfig"]["PortBindings"] or info["HostConfig"]["NetworkMode"] == "host":
            raise RuntimeError("Для смены пароля требуется БД без опубликованных портов.")
        if sql(DB, "SHOW log_statement; SHOW password_encryption;").splitlines() != ["none", "scram-sha-256"]:
            raise RuntimeError("Проверьте log_statement и password_encryption.")
        if sql(DB, "SELECT count(*) FROM public.django_migrations;") == "0":
            raise RuntimeError("Пустая база. Проверьте имя тома.")
    return info


def image_minor(reference, *, require_digest=False):
    if LOCAL_PG_IMAGE.fullmatch(reference):
        return 16
    match = PG16_IMAGE.fullmatch(reference)
    if not match or (require_digest and not match[2]):
        raise RuntimeError("Нужен postgres:16.x с SHA-256 для перехода или проверенный образ begunici-db:16.16-…")
    return int(match[1])


def verified_image_id(reference, minor):
    image = json.loads(docker("image", "inspect", reference))[0]
    if not any(item.startswith(f"PG_VERSION=16.{minor}-") for item in image["Config"]["Env"]):
        raise RuntimeError("Версия образа PostgreSQL не подтверждена.")
    local = LOCAL_PG_IMAGE.fullmatch(reference)
    if local and (image["Id"] != "sha256:" + local[1]
                  or (image["Config"].get("Labels") or {}).get(BASE_LABEL) != VERIFIED_BASE):
        raise RuntimeError("Не совпадают ID локального образа PostgreSQL или метка базового образа.")
    return image["Id"]


def check_running_image(info):
    reference = info["Config"]["Image"]
    # An offline DR run pins the exact local image ID instead of a tag.
    if re.fullmatch(r"sha256:[0-9a-f]{64}", reference) and info["Image"] == reference:
        if verified_image_id(reference, 16) != reference or sql(DB, "SHOW server_version_num;") != "160016":
            raise RuntimeError("Не подтверждён образ восстановления.")
        return 16
    minor = image_minor(reference)
    if LOCAL_PG_IMAGE.fullmatch(reference) and (
        info["Image"] != verified_image_id(reference, minor)
        or (info["Config"].get("Labels") or {}).get(BASE_LABEL) != VERIFIED_BASE
    ):
        raise RuntimeError("Работающий контейнер не соответствует проверенному локальному образу PostgreSQL.")
    if sql(DB, "SHOW server_version_num;") != str(160000 + minor):
        raise RuntimeError("Версия PostgreSQL не совпадает с образом.")
    return minor


def checked_upgrade_id(reference, info):
    """Never infer compatibility from a floating tag or permit a downgrade."""
    minor = image_minor(reference, require_digest=True)
    if minor < check_running_image(info):
        raise RuntimeError("Понижение версии PostgreSQL запрещено.")
    return verified_image_id(reference, minor)


def check_upgrade(folder, volume, info, reference):
    folder = folder.resolve()
    if folder.is_relative_to(ROOT):
        raise RuntimeError("Используйте проверенную резервную копию вне проекта.")
    target_id = checked_upgrade_id(reference, info)
    record = json.loads((folder / "upgrade.json").read_text(encoding="utf-8"))
    verified = json.loads((folder / "verified.json").read_text(encoding="utf-8"))
    with (folder / "begunici.dump").open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if (record != dict(container=DB, volume=volume, source=info["Image"], target=target_id, dump=digest)
            or verified != fingerprint(DB)):
        raise RuntimeError("Не совпадают копия, том, образы или состояние БД после репетиции восстановления.")


def tunnel_port():
    if __package__:
        from .check_services import expected_bindings, Alarm
    else:
        from check_services import expected_bindings, Alarm
    try:
        return next(iter(expected_bindings(False, True)["db"]))[1]
    except Alarm as error:
        raise RuntimeError(str(error)) from None


def plan(volume, upgrade_from=None, *, db_tunnel=False):
    """Compare the live PostgreSQL mount and the resolved Compose model without printing secrets."""
    info = guard(volume, applying=False) if upgrade_from else json.loads(docker("inspect", DB))[0]
    project = info["Config"]["Labels"]["com.docker.compose.project"]
    port = tunnel_port() if db_tunnel else None
    if db_tunnel and upgrade_from:
        raise RuntimeError("При смене версии PostgreSQL отключите публикацию порта.")
    overlay = ["-f", "docker-compose.override.yml"] if db_tunnel else []
    config = json.loads(docker("compose", "-p", project, "-f", "docker-compose.yml", *overlay,
                               "--profile", "catalog-sync", "--profile", "backup", "--profile", "storefront",
                               "--profile", "maintenance",
                               "config", "--format", "json"))
    db = config["services"]["db"]
    data = "/var/lib/postgresql/data"
    disk = [m.get("Name") for m in info["Mounts"] if m["Destination"] == data]
    planned = [m.get("source") for m in db["volumes"] if m.get("target") == data]
    if disk != [volume] or planned != ["pgdata"] or config["volumes"]["pgdata"]["name"] != volume:
        raise RuntimeError("Имена томов расходятся. Не запускайте обновление.")
    ports = db.get("ports", [])
    safe = not ports if not db_tunnel else (len(ports) == 1 and isinstance(ports[0], dict)
        and ports[0].get("host_ip") == "127.0.0.1" and ports[0].get("target") == 5432
        and ports[0].get("published") == port and ports[0].get("protocol") == "tcp")
    if (not safe or db.get("network_mode") == "host" or db.get("container_name") != DB
            or info["Config"]["Labels"]["com.docker.compose.service"] != "db"):
        raise RuntimeError("Проверьте публикацию порта и имя контейнера PostgreSQL.")
    if upgrade_from:
        check_upgrade(upgrade_from, volume, info, db["image"])
    else:
        db_roles.check_ports(info, port)
        check_running_image(info)
        if (info["Config"]["Image"] != db["image"]
                or json.loads(docker("image", "inspect", db["image"]))[0]["Id"] != info["Image"]):
            raise RuntimeError("Образ PostgreSQL изменился. Для перехода нужна проверенная копия --upgrade-from.")
    db_roles.validate_compose(config["services"], db_roles.read_secrets(ENV.read_bytes()))
    outcome = "переход проверен" if upgrade_from else "образ PostgreSQL совпадает"
    binding = f"только 127.0.0.1:{port}" if port else "без публикации порта БД"
    print(f"Проект {project}, том {volume}, {outcome}, {binding}.")


def snapshot(folder, info, volume, verify_image=None):
    """Keep the original dump even when the independent restore check fails."""
    folder = folder.resolve()
    if folder.is_relative_to(ROOT) or folder.exists() or not folder.parent.is_dir():
        raise RuntimeError("Нужна новая папка вне проекта в существующем защищённом каталоге.")
    image = info["Image"]
    target_id = checked_upgrade_id(verify_image, info) if verify_image else None
    before = fingerprint(DB)
    folder.mkdir(mode=0o700)
    with (folder / "server.env").open("xb") as env:
        env.write(ENV.read_bytes())
    dump = folder / "begunici.dump"
    with dump.open("xb") as out:
        docker("exec", DB, "pg_dump", "--no-password", "--format=custom", "-U", "admin",
               "-d", "begunici", output=out)
        out.flush()
        os.fsync(out.fileno())
    for image_id in dict.fromkeys((image, target_id)):
        if image_id is not None:
            verify_restore(dump, image_id, before)
    result = json.dumps(before)
    (folder / "verified.json").write_text(result + "\n", encoding="utf-8")
    if target_id:
        with dump.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        record = dict(container=DB, volume=volume, source=image, target=target_id, dump=digest)
        (folder / "upgrade.json").write_text(json.dumps(record) + "\n", encoding="utf-8")
    print(result)
    print("Копия восстановлена и сверена. Защитите папку с дампом и server.env.")


def verify_restore(dump, image, before):
    # No published ports, no persistent volume, no mount of the project's files.
    cid = docker("run", "-d", "--rm", "--pull=never", "--network", "none",
                 "--tmpfs", "/var/lib/postgresql/data:rw,size=2g",
                 "-e", "POSTGRES_USER=admin", "-e", "POSTGRES_DB=begunici",
                 "-e", "POSTGRES_INITDB_ARGS=--encoding=UTF8 --locale=C",
                 "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
                 image, "-c", "listen_addresses=", "-c", "log_statement=none",
                 "-c", "log_min_error_statement=panic").decode().strip()
    if not re.fullmatch("[0-9a-f]{64}", cid):
        raise RuntimeError("Неверный ID тестового контейнера.")
    try:
        for _ in range(90):
            try:
                docker("exec", cid, "sh", "-ec",
                       'test "$(cat /proc/1/comm)" = postgres && pg_isready -U admin -d begunici')
                break
            except RuntimeError:
                time.sleep(1)
        else:
            raise RuntimeError("Стенд восстановления не запустился.")
        with dump.open("rb") as stream:
            docker("exec", "-i", cid, "pg_restore", "-U", "admin", "-d", "begunici",
                   "--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction", source=stream)
        if before != fingerprint(cid) or before != fingerprint(DB):
            raise RuntimeError("Контрольные суммы отличаются. Остановите переход.")
    finally:
        docker("stop", cid)


def password_file(data, password):
    # Keep unrelated settings, comments, BOM and Windows line endings.
    pattern = rb"(?m)^[ \t]*(?:export[ \t]+)?DB_PASSWORD[ \t]*=[^\r\n]*"
    value = b"DB_PASSWORD=" + password
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    raw = data[len(bom):]
    if re.search(rb"""(?m)^[ \t]*(?:export[ \t]+)?DB_PASSWORD[ \t]*=[ \t]*['"]""", raw):
        raise RuntimeError("DB_PASSWORD с кавычками требует ручной сверки. Файл не изменён.")
    updated, count = re.subn(pattern, value, raw)
    if count > 1:
        raise RuntimeError("Несколько DB_PASSWORD в .env. Файл не изменён.")
    if not count:
        nl = b"\r\n" if b"\r\n" in raw else b"\n"
        updated = raw + (b"" if raw.endswith(b"\n") else nl) + value + nl
    return bom + updated


def prepare(*, roles=False):
    if ENV.is_symlink() or not ENV.is_file() or ENV.stat().st_nlink != 1:
        raise RuntimeError("Требуется обычный локальный файл .env без ссылок.")
    raw = ENV.read_bytes()
    updated = db_roles.provision_file(raw) if roles else password_file(raw, secrets.token_hex(32).encode("ascii"))
    if raw == updated:
        print("Секреты технических ролей уже заданы. Файл не изменён.")
        return
    replace_env(raw, updated)
    if roles:
        print("Подготовлены три пароля служб в .env. PostgreSQL ещё не изменён.")
    else:
        print("Обновлён только DB_PASSWORD в .env. Пароль PostgreSQL ещё не изменён.")


def replace_env(raw, updated):
    """Write the intended bytes only if the settings have not changed."""
    if ENV.is_symlink() or not ENV.is_file() or ENV.stat().st_nlink != 1:
        raise RuntimeError("Требуется обычный локальный файл .env без ссылок.")
    original = ENV.stat()
    # Avoid changing the file owner on a host where Docker commands run via sudo.
    if hasattr(os, "geteuid") and os.geteuid() != original.st_uid:
        raise RuntimeError("Выполните команду от имени владельца .env.")
    temporary = tempfile.NamedTemporaryFile(dir=ROOT, prefix=".env.", delete=False)
    path = Path(temporary.name)
    try:
        with temporary as out:
            out.write(updated)
            out.flush()
            os.fsync(out.fileno())
        if os.name == "posix":
            os.chown(path, -1, original.st_gid)
            path.chmod(stat.S_IMODE(original.st_mode) & 0o660)
        if ENV.read_bytes() != raw:
            raise RuntimeError("Файл .env изменился во время подготовки.")
        os.replace(path, ENV)
    finally:
        path.unlink(missing_ok=True)


def apply(info):
    match = re.findall(rb"(?m)^DB_PASSWORD=([a-f0-9]{64})\r?$", ENV.read_bytes().removeprefix(b"\xef\xbb\xbf"))
    if len(match) != 1 or "POSTGRES_PASSWORD=" + match[0].decode("ascii") not in info["Config"]["Env"]:
        raise RuntimeError("Сначала пересоздайте БД на прежнем томе с подготовленным .env.")
    # psql hashes the new secret locally. Pass it twice on stdin without a TTY, never in argv.
    secret = match[0] + b"\n"
    docker("exec", "-i", info["Id"], *PSQL, "-c", r"\password admin", data=secret * 2)
    ok = docker("exec", info["Id"], "sh", "-ec",
                'export PGPASSWORD="$POSTGRES_PASSWORD"; '
                'psql -X -w -U admin -h 127.0.0.1 -d begunici -Atqc "SELECT 1"')
    if ok.strip() != b"1":
        raise RuntimeError("Не подтверждено подключение с новым паролем.")
    print("Технический пароль PostgreSQL установлен. TCP-подключение проверено.")


def release_tables(info, raw, *, check_only):
    """Resolve the approved graph only for pinned farm/dev checks or offline recovery."""
    project = info["Config"]["Labels"]["com.docker.compose.project"]
    recovery = bool(re.fullmatch(r"begunici_dr_[a-f0-9]{32}", project))
    records = [s for s in raw.decode("utf-8-sig").splitlines()
               if re.match(r"^\s*(?:export\s+)?WEB_IMAGE(?:[=\s]|$)", s)]
    # A local, mutable image must never authorize grants on unexpected tables.
    pattern = "sha256:" if recovery else "begunici-web:(?:farm|dev)-"
    if not recovery and (not check_only or not any(re.search(pattern, s) for s in records)):
        return None
    match = len(records) == 1 and re.fullmatch("WEB_IMAGE=(" + pattern + "([a-f0-9]{64}))", records[0])
    db_roles.require(match and "WEB_IMAGE" not in os.environ,
                     "Проверьте закреплённый WEB_IMAGE и переопределения оболочки.")
    if __package__:
        from . import verify_transition as vt
    else:
        import verify_transition as vt
    # Preserve the fixed table fingerprint for the original one-off transition.
    if not recovery and sql(info["Id"], "SELECT count(*) FROM public.django_migrations;") == "125":
        vt.check_history(info["Id"], upgraded=False)
        return None
    image = "sha256:" + match[2]
    db_roles.require(docker("image", "inspect", "--format", "{{.Id}}", match[1]).decode().strip() == image,
                     "Проверьте ID образа приложения.")
    history, tables = vt.image_release(image, docker)
    vt.check_release_history(info["Id"], history)
    return tables


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    check = sub.add_parser("fingerprint")
    check.add_argument("--container", default=DB)
    check.add_argument("--database", default="begunici", help="begunici или отдельная recovery_…")
    save = sub.add_parser("backup")
    save.add_argument("--volume", required=True)
    save.add_argument("--folder", type=Path, required=True)
    save.add_argument("--verify-image", help="Дополнительно проверить восстановление на postgres:16.x@sha256:…")
    confirm = sub.add_parser("confirm", help="Recheck the frozen source before cloning to a NEW project.")
    confirm.add_argument("--volume", required=True)
    confirm.add_argument("--folder", type=Path, required=True)
    confirm.add_argument("--verify-image", required=True)
    sub.add_parser("role-secrets", help="Prepare separate service passwords in .env without touching PostgreSQL.")
    for action in ("prepare", "plan", "apply", "roles", "check-roles"):
        command = sub.add_parser(action)
        command.add_argument("--volume", required=True)
        if action in ("plan", "check-roles"):
            command.add_argument("--db-tunnel", action="store_true", help="Check loopback-only TCP forwarding.")
        if action == "plan":
            command.add_argument("--upgrade-from", type=Path, help="Папка успешной проверки обоих образов.")
    args = parser.parse_args()
    if args.action == "role-secrets":
        prepare(roles=True)
        return
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", DB):
        raise RuntimeError("Проверьте BEGUNICI_DB_CONTAINER.")
    if args.action == "fingerprint":
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.container):
            raise RuntimeError("Проверьте имя контейнера.")
        print(json.dumps(fingerprint(args.container, database=args.database)))
        return
    if args.action == "plan":
        plan(args.volume, args.upgrade_from, db_tunnel=args.db_tunnel)
        return
    info = guard(args.volume, applying=args.action == "apply", checking=args.action == "check-roles")
    if args.action == "backup":
        snapshot(args.folder, info, args.volume, args.verify_image)
    elif args.action == "confirm":
        check_upgrade(args.folder, args.volume, info, args.verify_image)
        print("Проверены исходный том, отпечаток, дамп и оба образа.")
    elif args.action == "prepare":
        prepare()
    elif args.action in {"roles", "check-roles"}:
        raw = ENV.read_bytes()
        check_only = args.action == "check-roles"
        db_roles.configure(info, raw, sql, docker, check_only=check_only,
                           tables=release_tables(info, raw, check_only=check_only),
                           tunnel_port=tunnel_port() if getattr(args, "db_tunnel", False) else None)
    else:
        apply(info)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        print(str(error) if isinstance(error, RuntimeError) else "Ошибка проверки окружения или Docker.",
              file=sys.stderr)
        sys.exit(1)

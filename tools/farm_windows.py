"""Check, migrate a copy once, or refresh the application on the Windows farm."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tarfile
from urllib.parse import urlsplit

if __package__:
    from . import check_services, db_maintenance as db
else:
    import check_services
    import db_maintenance as db

require = db.db_roles.require
PGDATA = "/var/lib/postgresql/data"
OVERRIDE = "docker-compose.override.yml"
FILES = "docker-compose.yml|" + OVERRIDE
PORTS = b"""services:
  web:
    ports:
      - "${FARM_LAN_IP_1:?Set FARM_LAN_IP_1}:8000:8000"
      - "${FARM_LAN_IP_2:?Set FARM_LAN_IP_2}:8000:8000"
  db:
    ports:
      - "127.0.0.1:${DB_LOCAL_PORT:-54320}:5432"
"""
STAMP = re.compile("[a-z0-9]{4,24}")
WEB = re.compile("begunici-web:farm-([a-f0-9]{64})")
ASSETS = ("bootstrap/dist/css/bootstrap.min.css", "bootstrap/dist/js/bootstrap.bundle.min.js",
          "chart/dist/chart.umd.js")


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_new(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def init(stamp, web, pg):
    require(STAMP.fullmatch(stamp) and WEB.fullmatch(web) and db.LOCAL_PG_IMAGE.fullmatch(pg),
            "Проверьте штамп и теги образов нового выпуска.")
    # Never read or edit the legacy .env or put secrets in command-line arguments.
    template = (db.ROOT / ".env.example").read_text(encoding="utf-8-sig")
    values = dict(line.split("=", 1) for line in template.splitlines() if line and not line.startswith("#"))
    for key in ("FARM_LAN_IP_1", "FARM_LAN_IP_2"):
        values.setdefault(key, "")
    values.update(COMPOSE_PATH_SEPARATOR="|", COMPOSE_FILE=FILES,
                  COMPOSE_PROFILES="backup,cloud,catalog-sync", COMPOSE_PROJECT_NAME="begunici_farm_" + stamp,
                  FARM_DATA_ROOT="../farm-data-" + stamp,
                  DB_CONTAINER_NAME=f"begunici-{stamp}-db", WEB_CONTAINER_NAME=f"begunici-{stamp}-web",
                  WEB_IMAGE=web, POSTGRES_IMAGE=pg, DB_LOCAL_PORT="54320",
                  DB_PASSWORD=secrets.token_hex(32), SECRET_KEY=secrets.token_hex(48))
    raw = "".join(f"{key}={value}\n" for key, value in values.items()).encode()
    raw = db.db_roles.provision_file(raw)
    if db.ENV.exists() or db.ENV.is_symlink():
        raise FileExistsError(".env")
    write_new(db.ROOT / OVERRIDE, PORTS)
    write_new(db.ENV, raw)
    print("Созданы .env и локальные порты сервера. Заполните параметры площадки в .env.")


def local_context():
    require(not os.environ.get("DOCKER_HOST") and db.docker("context", "show").strip() == b"desktop-linux"
            and db.docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}").strip()
            == b"npipe:////./pipe/dockerDesktopLinuxEngine", "Проверьте локальный контекст Docker Desktop.")
    require(not any(k.startswith(("COMPOSE_", "DB_", "FARM_", "WEB_", "POSTGRES_", "CATALOG_", "YANDEX_"))
                    or k in {"BEGUNICI_PGDATA_VOLUME", "SECRET_KEY", "BACKUP_AGE_RECIPIENT", "APP_MODE",
                             "TRUST_PROXY_HEADERS", "HTTPS_ONLY", "ALLOWED_HOSTS", "CSRF_TRUSTED_ORIGINS"}
                    for k in os.environ), "Используйте чистую оболочку без переопределений Compose и .env.")


def check_assets():
    for name in ASSETS:
        path = db.ROOT / "begunici/static/vendor" / name
        require(path.is_file() and path.stat().st_size > 0, f"Нет ресурса {name}. Проверьте состав коммита.")


def build(dockerfile, prefix):
    print("Сборка", dockerfile, flush=True)
    image = db.docker("build", "--quiet", "-f", dockerfile, ".").decode().strip().splitlines()[-1]
    require(re.fullmatch("sha256:[0-9a-f]{64}", image), "Не подтверждён ID нового образа.")
    tag = prefix + image[7:]
    db.docker("image", "tag", image, tag)
    if dockerfile == "Dockerfile":
        db.docker("run", "--rm", "--network", "none", "--read-only", "--pull", "never", tag,
                  "python", "-m", "pip", "check")
        db.docker("run", "--rm", "--network", "none", "--read-only", "--pull", "never", tag,
                  "python", "-c", "import PIL, yadisk, pathlib, sys; "
                  "assert all((pathlib.Path('begunici/static/vendor') / f).is_file() for f in sys.argv[1:])", *ASSETS)
    return tag


def recovery_kit(model, folder):
    """Archive just the software needed by the independent restore procedure."""
    require(folder.is_dir() and not folder.resolve().is_relative_to(db.ROOT), "Укажите отдельную защищённую папку.")
    paths = ["docker-compose.yml"] + ["tools/" + name for name in (
        "recover.py", "db_maintenance.py", "db_roles.py", "check_services.py",
        "verify_transition.py", "pg_service_hba.conf")]
    with tarfile.open(folder / "dr-kit.tar", "x") as archive:
        for name in paths:
            path = db.ROOT / name
            require(path.is_file() and not path.is_symlink(), "Проверьте файлы восстановления.")
            archive.add(path, arcname=name, recursive=False)
    services = model["services"]
    images = [services[s]["image"] for s in ("web", "db")]
    with (folder / "images.tar").open("xb") as out:
        db.docker("image", "save", *images, output=out)
    for image in images:
        print(image, db.docker("image", "inspect", "--format", "{{.Id}}", image).decode().strip())
    for name in ("dr-kit.tar", "images.tar"):
        print(name, sha(folder / name))


def config():
    require(db.ENV.is_file() and not db.ENV.is_symlink() and db.ENV.stat().st_nlink == 1, "Проверьте .env.")
    overlay = db.ROOT / OVERRIDE
    require(overlay.is_file() and not overlay.is_symlink()
            and overlay.read_bytes().replace(b"\r\n", b"\n") == PORTS,
            "Проверьте локальный docker-compose.override.yml. Старый файл использовать нельзя.")
    raw = db.ENV.read_bytes()
    lines = raw.decode("utf-8-sig").splitlines()
    values = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(sep and re.fullmatch("[A-Z][A-Z_0-9]*", key) and key not in values,
                "В .env нужны уникальные строки ИМЯ=значение.")
        values[key] = value
    require(values.get("COMPOSE_FILE") == FILES and values.get("COMPOSE_PATH_SEPARATOR") == "|"
            and values.get("COMPOSE_PROFILES") in ("backup,cloud,catalog-sync", "backup,cloud")
            and not {"BEGUNICI_PGDATA_VOLUME", "YANDEX_ACCESS_TOKEN"}.intersection(values),
            "Проверьте состав Compose, профили, имя тома и файл токена.")
    project = values["COMPOSE_PROJECT_NAME"]
    stamp = project.removeprefix("begunici_farm_")
    require(STAMP.fullmatch(stamp) and project == "begunici_farm_" + stamp
            and values.get("FARM_DATA_ROOT") == "../farm-data-" + stamp, "Проверьте проект и каталог данных.")
    model = json.loads(db.docker("compose", "--env-file", ".env", "--profile", "*", "config", "--format", "json"))
    services = model["services"]
    db.db_roles.validate_compose(services, db.db_roles.read_secrets(raw))
    require(model["name"] == project and services["db"]["container_name"] == f"begunici-{stamp}-db"
            and services["web"]["container_name"] == f"begunici-{stamp}-web"
            and all(model["volumes"][v]["name"] == f"{project}_{v}" for v in ("pgdata", "encrypted_backups")),
            "План указывает на посторонний проект, том или контейнер.")
    check_model(services, values)
    return model


def check_model(services, values):
    expected = check_services.expected_bindings(True, True)
    image = services["web"]["image"]
    match = WEB.fullmatch(image)
    require(match and db.docker("image", "inspect", "--format", "{{.Id}}", image).decode().strip()
            == "sha256:" + match[1], "Проверьте тег образа приложения.")
    pg = services["db"]["image"]
    require(db.LOCAL_PG_IMAGE.fullmatch(pg), "Нужен подготовленный образ PostgreSQL.")
    db.verified_image_id(pg, 16)
    for service, cfg in services.items():
        require(service == "db" or cfg["image"] == image, "Службы должны использовать один образ приложения.")
        ports = cfg.get("ports", [])
        target = 5432 if service == "db" else 8000
        require(not cfg.get("network_mode") and len(ports) == len(expected.get(service, ()))
                and {(p["host_ip"], p["published"]) for p in ports} == expected.get(service, set())
                and all(p["target"] == target and p["protocol"] == "tcp" for p in ports),
            f"Проверьте порты {service}.")
    web = services["web"]["environment"]
    hosts = {h.strip() for h in web["ALLOWED_HOSTS"].split(",")}
    require("localhost" in hosts and all(ip in hosts for ip, _ in expected["web"])
            and "*" not in hosts and "*" not in web["CSRF_TRUSTED_ORIGINS"]
            and web["APP_MODE"] == "internal" and all(web[k].lower() == "false" for k in (
                "DEBUG", "HTTPS_ONLY", "TRUST_PROXY_HEADERS")), "Проверьте хосты, CSRF и режим локальной сети.")
    require(re.fullmatch("age1[023456789acdefghjklmnpqrstuvwxyz]{58}", web["BACKUP_AGE_RECIPIENT"]),
            "Нужен открытый ключ age этой фермы.")
    token = Path(values["YANDEX_TOKEN_PATH"])
    require(token.is_absolute() and not token.resolve().is_relative_to(db.ROOT) and token.is_file()
            and not token.is_symlink() and token.stat().st_nlink == 1 and 0 < token.stat().st_size <= 8192
            and re.fullmatch(rb"[!-~]{1,8192}", token.read_bytes().strip()), "Проверьте внешний файл токена.")
    folder = services["cloud"]["environment"]["YANDEX_FOLDER_PATH"].rstrip("/")
    require(re.fullmatch(r"(?:app:|disk:)?/[^\\\x00-\x1f]+", folder)
            and all(s not in {"", ".", ".."} for s in folder.split("/")[1:]), "Проверьте папку Яндекс Диска.")
    if "catalog-sync" in values["COMPOSE_PROFILES"]:
        sync = services["catalog-sync"]["environment"]
        url = urlsplit(sync["CATALOG_SYNC_URL"])
        require(url.scheme == "https" and url.hostname and url.port != 0 and url.path == "/site/catalog-sync/"
                and not (url.username or url.password or url.query or url.fragment)
                and len(sync["CATALOG_SYNC_KEY"]) >= 32 and 15 <= int(sync["CATALOG_SYNC_INTERVAL"]) <= 86400,
                "Сверьте HTTPS-получатель, ключ и интервал каталога с владельцем витрины.")


def stopped(container, volume):
    info = json.loads(db.docker("inspect", container))[0]
    state = info["State"]
    require(state["Status"] == "exited" and state["ExitCode"] == 0
            and info["Config"]["Labels"]["com.docker.compose.service"] == "db"
            and [m.get("Name") for m in info["Mounts"] if m["Destination"] == PGDATA] == [volume]
            and not db.docker("ps", "-q", "--filter", "volume=" + volume).strip(),
            "БД должна быть штатно остановлена, а том свободен.")
    return info


def archive_path(folder):
    require(folder.is_dir() and not folder.resolve().is_relative_to(db.ROOT),
            "Резервные копии храните вне каталога выпуска.")
    return folder / "cluster.tar.gz"


def offline_tar(image, volume, *, restore=False):
    mode = "" if restore else ",readonly"
    # Never stream binary database data through the Windows PowerShell text pipeline.
    command = ('test -z "$(ls -A /data)" && exec tar -C /data --numeric-owner -xzf -' if restore else
               'test ! -e /data/postmaster.pid && test "$(cat /data/PG_VERSION)" = 16 && '
               'test -z "$(find /data -type l -print -quit)" && exec tar -C /data --numeric-owner -czf - .')
    return ["run", "--rm", "-i", "--network", "none", "--pull=never", "--tmpfs", PGDATA,
            "--mount", f"type=volume,source={volume},target=/data,volume-nocopy{mode}",
            "--entrypoint", "sh", image, "-ec", command]


def freeze(model, folder, container, volume):
    archive = archive_path(folder)
    source = stopped(container, volume)
    require(source["Config"]["Labels"]["com.docker.compose.project"] != model["name"],
            "Нельзя использовать старый проект как новый.")
    image = db.verified_image_id(model["services"]["db"]["image"], 16)
    proof = json.loads((folder / "logical/upgrade.json").read_bytes())
    require(proof == dict(container=container, volume=volume, source=source["Image"], target=image,
                          dump=sha(folder / "logical/begunici.dump")), "Проверьте протокол репетиции.")
    with archive.open("xb") as stream:
        db.docker(*offline_tar(image, volume), output=stream)
        stream.flush()
        os.fsync(stream.fileno())
    write_new(folder / "planned.env", db.ENV.read_bytes())
    record = dict(proof, cluster=sha(archive), settings=sha(db.ENV), project=model["name"],
                  verified=sha(folder / "logical/verified.json"), rows=sha(folder / "oldrows.json"))
    write_new(folder / "source.json", json.dumps(record, sort_keys=True).encode())
    print("Контрольная сумма source.json", sha(folder / "source.json"))


def clone(model, folder, approved):
    archive = archive_path(folder)
    source = (folder / "source.json").read_bytes()
    require(hashlib.sha256(source).hexdigest() == approved.lower(), "Не совпала контрольная сумма source.json.")
    proof = json.loads(source)
    project = model["name"]
    pg = db.verified_image_id(model["services"]["db"]["image"], 16)
    volume = model["volumes"]["pgdata"]["name"]
    old = stopped(proof["container"], proof["volume"])
    require(proof["project"] == project and old["Config"]["Labels"]["com.docker.compose.project"] != project
            and proof["volume"] != volume and proof["target"] == pg and proof["source"] == old["Image"]
            and sha(db.ENV) == proof["settings"] == sha(folder / "planned.env")
            and proof["dump"] == sha(folder / "logical/begunici.dump")
            and proof["verified"] == sha(folder / "logical/verified.json")
            and proof["rows"] == sha(folder / "oldrows.json") and sha(archive) == proof["cluster"],
            "Не совпадают копия, том, настройки или образы. Сохраните оба состояния.")
    require(not db.docker("ps", "-aq", "--filter", "label=com.docker.compose.project=" + project).strip()
            and not db.docker("volume", "ls", "-q", "--filter", f"name=^{project}_").strip(),
            "Для клонирования нужны новый проект и новый том.")
    db.docker("compose", "-p", project, "-f", "docker-compose.yml",
              "create", "--no-build", "--pull", "never", "db")
    target = json.loads(db.docker("inspect", model["services"]["db"]["container_name"]))[0]
    disk = json.loads(db.docker("volume", "inspect", volume))[0]
    require(disk["Labels"]["com.docker.compose.project"] == project
            and disk["Labels"]["com.docker.compose.volume"] == "pgdata"
            and disk["Driver"] == "local" and not disk.get("Options")
            and target["Config"]["Labels"]["com.docker.compose.project"] == project
            and target["State"]["Status"] == "created" and target["Image"] == pg
            and not target["HostConfig"]["PortBindings"]
            and [m.get("Name") for m in target["Mounts"] if m["Destination"] == PGDATA] == [volume]
            and not db.docker("ps", "-q", "--filter", "volume=" + volume).strip(),
            "Не удалось подтвердить пустой целевой том.")
    with archive.open("rb") as stream:
        db.docker(*offline_tar(pg, volume, restore=True), source=stream)
    print("Копия развёрнута на новом томе. База ещё не запущена.")


def export_copy(model, folder):
    volume = model["volumes"]["pgdata"]["name"]
    container = model["services"]["db"]["container_name"]
    require(db.DB == container, "Укажите новый BEGUNICI_DB_CONTAINER.")
    db.guard(volume, applying=True)
    before = db.fingerprint(container)
    require(before == json.loads((folder / "after.json").read_bytes()), "Изменились данные после перехода.")
    dest = folder / "export"
    dest.mkdir()
    write_new(dest / "before.json", json.dumps(before).encode())
    run = ("compose", "-p", model["name"], "-f", "docker-compose.yml", "--profile", "backup",
           "run", "--rm", "-T", "--no-deps", "--pull", "never", "backup")
    path = db.docker(*run, "python", "manage.py", "create_backup").decode().splitlines()[-1]
    match = re.fullmatch(r"/app/backups/(backup_[0-9-]+_[0-9-]+_([a-f0-9]{64})\.sql\.age)", path)
    require(match, "Нет подтверждённого имени копии.")
    out = dest / match[1]
    with out.open("xb") as stream:
        db.docker(*run, "cat", path, output=stream)
    require(sha(out) == match[2] and before == db.fingerprint(container),
            "Контрольная копия не подтверждена.")
    print("Архив", out.name, "\nSHA256 архива", match[2], "\nSHA256 before.json", sha(dest / "before.json"))


def update(model):
    """Routine code-only update. Never create or restart db, apply migrations or change credentials."""
    raw = db.ENV.read_bytes()
    services = model["services"]
    old = services["web"]["image"]
    db.DB = services["db"]["container_name"]
    db.plan(model["volumes"]["pgdata"]["name"], db_tunnel=True)
    compose = ("compose", "--env-file", ".env", "-p", model["name"])
    names = set(db.docker(*compose, "config", "--services").decode().split())
    local = ["web", "feed-calendar", "backup"]
    external = ["cloud"] + (["catalog-sync"] if "catalog-sync" in names else [])
    require(names == {"db", *local, *external}, "Проверьте состав служб.")
    checks = ["--farm", "--backup", "--cloud", "--db-tunnel", "--offline"]
    if "catalog-sync" in names:
        checks.append("--sync")
    require(check_services.main(checks) == 0, "Проверьте состояние действующих служб.")
    web = json.loads(db.docker("inspect", services["web"]["container_name"]))[0]
    require(web["Image"] == "sha256:" + WEB.fullmatch(old)[1]
            and web["Config"]["Labels"]["com.docker.compose.project"] == model["name"]
            and any(m["Destination"] == "/app/backups" and m.get("Name") == model["volumes"]["encrypted_backups"]["name"]
                    for m in web["Mounts"]), "Образ или том копий расходится с настройками.")
    for vol in services["web"]["volumes"]:
        if vol["type"] == "bind":
            require(Path(vol["source"]).is_dir() and vol.get("read_only"), "Проверьте каталоги данных фермы.")

    new = build("Dockerfile", "begunici-web:farm-")
    changed, count = re.subn(rb"(?m)^WEB_IMAGE=" + re.escape(old.encode()) + rb"(?=\r?$)",
                             b"WEB_IMAGE=" + new.encode(), raw)
    require(count == 1, "Нужна единственная строка WEB_IMAGE в .env.")
    start = (*compose, "up", "-d", "--no-build", "--no-deps", "--pull", "never")

    def launch():
        db.docker(*start, "--wait", "--wait-timeout", "180", *local)
        db.docker(*start, *external)
        require(check_services.main(checks) == 0, "Не прошла проверка служб.")
        active = json.loads(db.docker("inspect", services["web"]["container_name"]))[0]
        require(active["Image"] == "sha256:" + WEB.fullmatch(os.environ["WEB_IMAGE"])[1],
                "Фактический образ приложения не совпадает с выбранным.")

    try:
        os.environ["WEB_IMAGE"] = new
        run = (*compose, "run", "--rm", "-T", "--no-deps", "--pull", "never", "web", "python", "manage.py")
        db.docker(*run, "check")
        try:
            db.docker(*run, "migrate", "--check", "--noinput")
        except RuntimeError:
            raise RuntimeError("Проверьте БД и неприменённые миграции. Службы не переключены.") from None
        db.docker(*compose, "exec", "-T", "backup", "python", "manage.py", "create_backup")
        require(db.ENV.read_bytes() == raw, ".env изменился во время сборки.")
        print("Копия создана. Переключение приложения. Предыдущий образ", old, flush=True)
        try:
            launch()
            if changed != raw:
                db.replace_env(raw, changed)
        except (RuntimeError, OSError, ValueError, LookupError, TypeError, KeyboardInterrupt):
            require(db.ENV.read_bytes() == raw, "Параметры изменились. Проверьте службы вручную.")
            os.environ["WEB_IMAGE"] = old
            print("Проверка не прошла. Возвращаю прежний образ.", file=sys.stderr)
            launch()
            raise RuntimeError("Обновление отменено. Прежний образ запущен.") from None
    finally:
        os.environ.pop("WEB_IMAGE", None)
    print("Образ приложения", new, "Проверьте внешние службы после первого цикла.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("init")
    create.add_argument("--stamp", required=True)
    sub.add_parser("check")
    sub.add_parser("update")
    sub.add_parser("kit").add_argument("--folder", type=Path, required=True)
    for name in ("freeze", "clone", "export"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--folder", type=Path, required=True)
        if name == "freeze":
            cmd.add_argument("--container", required=True)
            cmd.add_argument("--volume", required=True)
        if name == "clone":
            cmd.add_argument("--sha256", required=True)
    args = parser.parse_args()
    local_context()
    if args.action == "init":
        require(STAMP.fullmatch(args.stamp) and not db.ENV.exists() and not (db.ROOT / OVERRIDE).exists(),
                "Нужны новый каталог без .env и override и штамп из 4–24 строчных букв или цифр.")
        check_assets()
        init(args.stamp, build("Dockerfile", "begunici-web:farm-"), build("Dockerfile.db", "begunici-db:16.16-"))
        return
    model = config()
    if args.action == "update":
        check_assets()
        update(model)
        return
    if args.action == "kit":
        recovery_kit(model, args.folder.resolve())
        return
    if args.action == "check":
        print("OK", model["name"], "LAN, loopback, роли, файлы и образы. Доставка в облако отдельно.")
        return
    folder = args.folder.resolve()
    archive_path(folder)
    if args.action == "freeze":
        freeze(model, folder, args.container, args.volume)
    elif args.action == "clone":
        clone(model, folder, args.sha256)
    else:
        export_copy(model, folder)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, KeyError, TypeError, IndexError, OSError, check_services.Alarm) as exc:
        print(str(exc) if isinstance(exc, (RuntimeError, check_services.Alarm))
              else "Проверка не пройдена. Сверьте путь, файлы, .env и место на диске.", file=sys.stderr)
        sys.exit(1)

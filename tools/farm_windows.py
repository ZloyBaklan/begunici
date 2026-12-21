"""Install or update the Windows farm or a local development instance."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tarfile
from urllib.parse import urlsplit

if __package__:
    from . import check_services, db_maintenance as db, verify_transition as vt
else:
    import check_services
    import db_maintenance as db
    import verify_transition as vt

require = db.db_roles.require
PGDATA = "/var/lib/postgresql/data"
OVERRIDE = "docker-compose.override.yml"
FILES = "docker-compose.yml|" + OVERRIDE
LEGACY_PORTS = b"""services:
  web:
    ports:
      - "${FARM_LAN_IP_1:?Set FARM_LAN_IP_1}:8000:8000"
      - "${FARM_LAN_IP_2:?Set FARM_LAN_IP_2}:8000:8000"
  db:
    ports:
      - "127.0.0.1:${DB_LOCAL_PORT:-54320}:5432"
"""
# Docker Desktop can allocate the same VM port for two LAN addresses
# targeting the same container port. Keep 8000 on both Windows interfaces.
PORTS = LEGACY_PORTS.replace(b':8000:8000"\n  db:', b':8000:8001"\n  db:').replace(
    b"  web:\n", b'  web:\n    command: ["sh", "-ec", "until python manage.py migrate --check --noinput; '
    b'do sleep 10; done; exec gunicorn begunici.wsgi:application --bind=0.0.0.0:8000 --bind=0.0.0.0:8001 '
    b'--workers=2 --threads=3 --timeout=150 --no-control-socket --forwarded-allow-ips="]\n')
EXTERNAL_PORTS = PORTS + b"""volumes:
  pgdata:
    external: true
    name: "${BEGUNICI_PGDATA_VOLUME:?Set BEGUNICI_PGDATA_VOLUME}"
  encrypted_backups:
    external: true
    name: "${BEGUNICI_BACKUP_VOLUME:?Set BEGUNICI_BACKUP_VOLUME}"
"""
STAMP = re.compile("[a-z0-9]{4,24}")
WEB = re.compile("begunici-web:farm-([a-f0-9]{64})")
DEV = re.compile("begunici-web:dev-([a-f0-9]{64})")
LEGACY_DEV = re.compile("begunici-web:(?:roles-[a-f0-9]{12}|local)")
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
                  FARM_DATA_ROOT=".",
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
                    or k in {"BEGUNICI_PGDATA_VOLUME", "BEGUNICI_BACKUP_VOLUME", "SECRET_KEY",
                             "BACKUP_AGE_RECIPIENT", "APP_MODE",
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


def read_settings():
    require(db.ENV.is_file() and not db.ENV.is_symlink() and db.ENV.stat().st_nlink == 1, "Проверьте .env.")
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
    return raw, values


def local_config():
    raw, values = read_settings()
    require(values.get("COMPOSE_PROFILES") == "backup"
            and not {"COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "BEGUNICI_BACKUP_VOLUME",
                     "FARM_LAN_IP_1", "FARM_LAN_IP_2", "DB_LOCAL_PORT"}.intersection(values)
            and values.get("FARM_DATA_ROOT", ".") == "."
            and not any((db.ROOT / name).exists() for name in (
                OVERRIDE, "docker-compose.override.yaml", "compose.yaml", "compose.yml",
                "compose.override.yml", "compose.override.yaml", "docker-compose.yaml")),
            "update-local предназначена для ПК с профилем backup без серверного override.")
    model = json.loads(db.docker("compose", "--env-file", ".env", "--profile", "*", "config", "--format", "json"))
    project, services, volumes = model["name"], model["services"], model["volumes"]
    db.db_roles.validate_compose(services, db.db_roles.read_secrets(raw))
    pgdata = values.get("BEGUNICI_PGDATA_VOLUME", "")
    require(project == db.ROOT.name.lower() and not project.startswith("begunici_farm_")
            and services["db"]["container_name"] == project + "-postgres"
            and services["web"]["container_name"] == project + "-web"
            and re.fullmatch(re.escape(project) + r"_pgroles_[a-z0-9]{4,24}", pgdata)
            and volumes["pgdata"]["name"] == pgdata
            and volumes["encrypted_backups"]["name"] == project + "_encrypted_backups"
            and not any(v.get("external") for v in volumes.values()),
            "Проверьте локальный проект, имена контейнеров и тома. Серверные тома не разрешены.")
    image = values.get("WEB_IMAGE", "")
    require((DEV.fullmatch(image) or LEGACY_DEV.fullmatch(image))
            and db.LOCAL_PG_IMAGE.fullmatch(services["db"]["image"]),
            "Проверьте WEB_IMAGE и POSTGRES_IMAGE локальной установки.")
    for name, service in services.items():
        require(name == "db" or service["image"] == image, "Службы должны использовать один образ приложения.")
        ports = service.get("ports", [])
        require(not service.get("network_mode") and (not ports if name != "web" else
                len(ports) == 1 and ports[0]["host_ip"] == "127.0.0.1"
                and ports[0]["target"] == 8000 and ports[0]["protocol"] == "tcp"
                and ports[0].get("published") == "8000"), f"Проверьте локальные порты {name}.")
    web = services["web"]["environment"]
    require(web["APP_MODE"] == "internal" and all(web[k].lower() == "false" for k in (
                "DEBUG", "HTTPS_ONLY", "TRUST_PROXY_HEADERS"))
            and re.fullmatch(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}", web["BACKUP_AGE_RECIPIENT"])
            and services["backup"]["environment"]["BACKUP_AGE_RECIPIENT"] == web["BACKUP_AGE_RECIPIENT"],
            "Проверьте режим локального приложения и открытый ключ зашифрованных копий.")
    return model


def config():
    raw, values = read_settings()
    overlay = db.ROOT / OVERRIDE
    require(overlay.is_file() and not overlay.is_symlink(), "Проверьте локальный docker-compose.override.yml.")
    override = overlay.read_bytes().replace(b"\r\n", b"\n")
    require(values.get("COMPOSE_FILE") == FILES and values.get("COMPOSE_PATH_SEPARATOR") == "|"
            and values.get("COMPOSE_PROFILES") in ("backup,cloud,catalog-sync", "backup,cloud")
            and "YANDEX_ACCESS_TOKEN" not in values,
            "Проверьте состав Compose, профили, имя тома и файл токена.")
    project = values["COMPOSE_PROJECT_NAME"]
    external = project == "begunici"
    if external:
        # A renamed installation keeps both existing volumes from the same cutover.
        volume_project = values.get("BEGUNICI_PGDATA_VOLUME", "").removesuffix("_pgdata")
        stamp = volume_project.removeprefix("begunici_farm_")
        prefix = "begunici"
        require(override == EXTERNAL_PORTS and values.get("FARM_DATA_ROOT") == "."
                and STAMP.fullmatch(stamp) and volume_project == "begunici_farm_" + stamp
                and values.get("BEGUNICI_PGDATA_VOLUME") == volume_project + "_pgdata"
                and values.get("BEGUNICI_BACKUP_VOLUME") == volume_project + "_encrypted_backups",
                "Проверьте оба внешних тома одной установки и локальный override.")
    else:
        volume_project = project
        stamp = project.removeprefix("begunici_farm_")
        prefix = "begunici-" + stamp
        require(override in (PORTS, LEGACY_PORTS) and STAMP.fullmatch(stamp) and project == "begunici_farm_" + stamp
                and values.get("FARM_DATA_ROOT") in (".", "../farm-data-" + stamp)
                and not {"BEGUNICI_PGDATA_VOLUME", "BEGUNICI_BACKUP_VOLUME"}.intersection(values),
                "Проверьте проект, локальный override, тома и каталог данных.")
    model = json.loads(db.docker("compose", "--env-file", ".env", "--profile", "*", "config", "--format", "json"))
    services = model["services"]
    db.db_roles.validate_compose(services, db.db_roles.read_secrets(raw))
    require(model["name"] == project and services["db"]["container_name"] == prefix + "-db"
            and services["web"]["container_name"] == prefix + "-web"
            and all(model["volumes"][v]["name"] == f"{volume_project}_{v}"
                    and model["volumes"][v].get("external", False) is external
                    for v in ("pgdata", "encrypted_backups")),
            "План указывает на посторонний проект, том или контейнер.")
    split = override != LEGACY_PORTS
    require(split == any(p["target"] == 8001 for p in services["web"]["ports"]),
            "Проверьте внутренний порт второго адреса фермы.")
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
        split = service == "web" and any(p["target"] == 8001 for p in ports)
        require(not cfg.get("network_mode") and len(ports) == len(expected.get(service, ()))
                and {(p["host_ip"], p["published"]) for p in ports} == expected.get(service, set())
                and all(p["protocol"] == "tcp" and p["target"] ==
                        (8001 if split and p["host_ip"] == expected["web_lan2"] else target) for p in ports),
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


def require_cutover(model):
    project = model.get("name", "")
    require(project.startswith("begunici_farm_") and STAMP.fullmatch(project.removeprefix("begunici_farm_"))
            and not any(v.get("external") for v in model["volumes"].values()),
            "Первичный переход запрещён для установленного проекта с внешними томами.")


def freeze(model, folder, container, volume):
    require_cutover(model)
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
    require_cutover(model)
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
    require_cutover(model)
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


@contextmanager
def update_lock():
    # Windows releases the file even when the terminal is closed mid-update.
    path = db.ROOT / ".env.update.lock"
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_TEMPORARY", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except (FileExistsError, PermissionError):
        raise RuntimeError("Обновление уже выполняется или нет доступа к каталогу.") from None
    try:
        yield
    finally:
        os.close(fd)
        if os.name != "nt":
            path.unlink()


def verified_backup(compose, *, stopped):
    command = ((*compose, "run", "--rm", "-T", "--no-deps", "--pull", "never", "backup")
               if stopped else (*compose, "exec", "-T", "backup"))
    print("Создаю зашифрованную копию БД.", flush=True)
    lines = db.docker(*command, "python", "manage.py", "create_backup").decode().splitlines()
    path = lines[-1] if lines else ""
    match = re.fullmatch(r"/app/backups/(backup_[0-9-]+_[0-9-]+_([a-f0-9]{64})\.sql\.age)", path)
    require(match, "Нет подтверждённого имени зашифрованной копии.")
    checksum = db.docker(*command, "sha256sum", "--", path).decode().split()
    require(checksum == [match[2], path], "Контрольная сумма копии не совпала.")
    print("Копия проверена по SHA-256", match[1], flush=True)


def migration_job(old_id, new_id):
    roles = db.db_roles
    try:
        before, existing, original = vt.image_release(old_id, db.docker, with_files=True)
        after, target, files = vt.image_release(new_id, db.docker, with_files=True)
    except (RuntimeError, ValueError):
        raise RuntimeError("Не удалось сверить образы. Проверьте историю миграций, зависимости и таблицы. "
                           "Действующие службы не остановлены.") from None
    require(all(pair in after for pair in before) and set(existing) <= set(target)
            and (before != after or existing == target),
            "Выпуск меняет прежнюю историю или удаляет таблицы. Нужен отдельный переход.")
    for pair, digest in original.items():
        require(files.get(pair) == digest, "Изменён ранее применённый файл миграции " + ".".join(pair)
                + ". Верните исходный файл и оформите изменение новой миграцией.")
    return dict(before=before, after=after, created=sorted(set(target) - set(existing)),
                old_sql=roles.preflight(existing), new_sql=roles.preflight(target),
                verify=roles.VERIFY, grant=roles.NEW_OBJECT_GRANTS)


READ_ONLY = ("-e", "PGOPTIONS=-cdefault_transaction_read_only=on")


def migration_run(compose, job, *, apply):
    worker = Path(__file__).with_name("farm_migrations.py").read_text(encoding="utf-8-sig")
    args = () if apply else READ_ONLY
    try:
        result = db.docker(*compose, "--profile", "maintenance", "run", "--rm", "-T", "--no-deps",
                           "--pull", "never", *args, "migrate", "python", "-B", "-c", worker,
                           data=json.dumps(dict(job, apply=apply)).encode())
    except RuntimeError:
        if apply:
            raise RuntimeError("Не подтверждено выполнение плана миграций.") from None
        raise RuntimeError("Не удалось проверить план. Сверьте подключение migrate, историю БД и "
                           "служебные роли. Действующие службы не остановлены.") from None
    report = json.loads(result.splitlines()[-1])
    if "blocked" in report:
        raise RuntimeError("Для этой миграции нужен отдельный план. " + report["blocked"])
    plan = report["plan"]
    require(isinstance(plan, list) and sorted(job["before"] + plan) == job["after"]
            and (not apply or plan == job["plan"]), "Не совпадает план миграций.")
    return plan


def migrate_release(compose, job, apps, volume, raw, changed, old, new, launch):
    """Keep the original image until the backup is verified. Never undo a committed schema."""
    print("Миграции", ", ".join(".".join(pair) for pair in job["plan"]), flush=True)
    print("Останавливаю службы приложения. PostgreSQL продолжает работать.", flush=True)
    attempted = False
    try:
        os.environ["WEB_IMAGE"] = old
        db.docker(*compose, "stop", "--timeout", "120", *apps)
        db.guard(volume, applying=False)
        fingerprint = db.fingerprint(db.DB)
        verified_backup(compose, stopped=True)
        db.guard(volume, applying=False)
        require(db.fingerprint(db.DB) == fingerprint, "База менялась во время резервирования.")
        # Pin the new version before DDL. A lost Docker response must not select old code.
        db.replace_env(raw, changed)
        os.environ["WEB_IMAGE"] = new
        print("Применяю проверенный план одной транзакцией.", flush=True)
        attempted = True
        migration_run(compose, job, apply=True)
    except (Exception, KeyboardInterrupt) as error:
        if attempted:
            try:
                db.guard(volume, applying=False)
                vt.check_release_history(db.DB, job["before"])
                require(db.fingerprint(db.DB) == fingerprint, "База изменилась.")
                db.replace_env(changed, raw)
            except (Exception, KeyboardInterrupt):
                raise RuntimeError("Результат миграций требует проверки. Службы оставлены остановленными. "
                                   "Не запускайте старый образ и не повторяйте обновление.") from None
        require(db.ENV.read_bytes() == raw, "Изменился .env. Проверьте службы вручную.")
        os.environ["WEB_IMAGE"] = old
        print("Возвращаю прежние службы.", file=sys.stderr)
        launch()
        reason = str(error) if isinstance(error, RuntimeError) else "Проверьте журнал обновления."
        raise RuntimeError("Обновление отменено. Прежние службы запущены. " + reason) from None
    try:
        vt.check_release_history(db.DB, job["after"])
        db.docker(*compose, "run", "--rm", "-T", "--no-deps", "--pull", "never", *READ_ONLY,
                  "web", "python", "manage.py", "migrate", "--check", "--noinput")
        # A fresh dump also exercises the backup role on any new tables.
        verified_backup(compose, stopped=True)
        require(db.ENV.read_bytes() == changed, "Параметры изменились.")
        launch()
    except (Exception, KeyboardInterrupt):
        raise RuntimeError("Миграции применены. Проверьте копию и службы новой версии. "
                           "Старый образ не запускайте. Не повторяйте миграции.") from None


def local_snapshot(model, active):
    """Confirm the actual local services, including a one-time transition from a mutable tag."""
    services = model["services"]
    tag = services["web"]["image"]
    web_id = active["web"]["Image"]
    pinned = DEV.fullmatch(tag)
    require((pinned and web_id == "sha256:" + pinned[1]) or LEGACY_DEV.fullmatch(tag),
            "ID запущенного сайта не совпадает с WEB_IMAGE.")
    require(db.docker("image", "inspect", "--format", "{{.Id}}", tag).decode().strip() == web_id,
            "Тег сайта указывает на другой образ. Проверьте прежнюю сборку до обновления.")
    for service, item in active.items():
        labels = item["Config"]["Labels"]
        require(labels["com.docker.compose.project"] == model["name"]
                and Path(labels["com.docker.compose.project.working_dir"]).resolve() == db.ROOT.resolve(),
                "Обнаружена служба из другой рабочей папки.")
        if service != "db":
            live = dict(line.split("=", 1) for line in item["Config"]["Env"])
            for key in ("DB_PASSWORD", "BACKUP_AGE_RECIPIENT"):
                require(live.get(key) == services[service]["environment"].get(key),
                        f"Настройки {service} не совпадают с локальным .env.")
    require(check_services.volume(active["db"], PGDATA) == model["volumes"]["pgdata"]["name"]
            and check_services.volume(active["web"], "/app/backups") == model["volumes"]["encrypted_backups"]["name"],
            "Запущенные службы используют другие тома.")
    prior = {}
    reference = None
    for name in ("feed-calendar", "backup"):
        item = active[name]
        if item["Image"] == web_id:
            continue
        # A previous 'compose build web' may have replaced the only tag for these images.
        # Read the actual container's Django graph, with no migration or database write.
        require(not pinned and item["Config"]["Image"] == tag
                and re.fullmatch("sha256:[0-9a-f]{64}", item["Image"]),
                f"Посторонний образ {name}. Службы не переключены.")
        if reference is None:
            reference = vt.image_release(web_id, db.docker, with_files=True)
        release = vt.parse_release(db.docker("exec", *READ_ONLY, item["Id"], "python", "-B", "-c",
                                             vt.IMAGE_GRAPH), with_files=True)
        require(release == reference, f"История или файлы миграций {name} отличаются от сайта.")
        prior[name] = item["Image"]
    if prior:
        print("У фоновых служб прежняя сборка. Миграции совпадают. Обновлю все три службы.", flush=True)
    return prior


def check_data_directories(mounts):
    problems = []
    for mount in mounts:
        if mount["type"] != "bind":
            continue
        path = Path(mount["source"])
        try:
            if not stat.S_ISDIR(path.stat().st_mode):
                problems.append(f"Ожидалась папка, найден файл {path}")
        except FileNotFoundError:
            problems.append(f"Не найдена папка {path}")
        except PermissionError:
            problems.append(f"Нет доступа к папке {path}")
        except OSError:
            problems.append(f"Не удалось проверить путь {path}")
        if mount.get("read_only") is not True:
            problems.append(f"Требуется подключение только для чтения (:ro) для {path}")
    if problems:
        raise RuntimeError("Обновление остановлено до сборки. Службы продолжают работать.\n"
                           + "\n".join(problems))


def update_preflight(model, *, development):
    services = model["services"]
    old = services["web"]["image"]
    db.DB = services["db"]["container_name"]
    volume = model["volumes"]["pgdata"]["name"]
    db.plan(volume, db_tunnel=not development)
    compose = ("compose", "--env-file", ".env", "-p", model["name"])
    names = set(db.docker(*compose, "config", "--services").decode().split())
    local = ["web", "feed-calendar", "backup"]
    external = [] if development else ["cloud"] + (["catalog-sync"] if "catalog-sync" in names else [])
    require(names == {"db", *local, *external}, "Проверьте состав служб.")
    if development:
        checks = ["--backup"]
        status = check_services.main(checks, local_preflight=lambda active: local_snapshot(model, active))
    else:
        checks = ["--farm", "--backup", "--cloud", "--db-tunnel", "--offline"]
        if "catalog-sync" in names:
            checks.append("--sync")
        status = check_services.main(checks)
    require(status == 0, "Проверьте состояние действующих служб.")
    web = json.loads(db.docker("inspect", services["web"]["container_name"]))[0]
    require((development or web["Image"] == "sha256:" + WEB.fullmatch(old)[1])
            and web["Config"]["Labels"]["com.docker.compose.project"] == model["name"]
            and any(m["Destination"] == "/app/backups" and m.get("Name") == model["volumes"]["encrypted_backups"]["name"]
                    for m in web["Mounts"]), "Образ или том копий расходится с настройками.")
    check_data_directories(services["web"]["volumes"])
    return compose, local, external, checks, web["Image"]


def update(model, *, development=False):
    """Only update application services. Never create or restart PostgreSQL."""
    raw = db.ENV.read_bytes()
    services = model["services"]
    original = services["web"]["image"]
    volume = model["volumes"]["pgdata"]["name"]
    compose, local, external, checks, old_id = update_preflight(model, development=development)
    # Pin a mutable local tag by its actual image ID for all fallback operations.
    old = old_id if development and LEGACY_DEV.fullmatch(original) else original
    new = build("Dockerfile", "begunici-web:dev-" if development else "begunici-web:farm-")
    new_id = "sha256:" + (DEV if development else WEB).fullmatch(new)[1]
    changed, count = re.subn(rb"(?m)^WEB_IMAGE=" + re.escape(original.encode()) + rb"(?=\r?$)",
                             b"WEB_IMAGE=" + new.encode(), raw)
    require(count == 1, "Нужна единственная строка WEB_IMAGE в .env.")
    start = (*compose, "up", "-d", "--no-build", "--no-deps", "--pull", "never")

    def launch():
        db.docker(*start, "--wait", "--wait-timeout", "180", *local)
        if external:
            db.docker(*start, *external)
        require(check_services.main(checks) == 0, "Не прошла проверка служб.")
        active = json.loads(db.docker("inspect", services["web"]["container_name"]))[0]
        require(active["Image"] == (new_id if os.environ["WEB_IMAGE"] == new else old_id),
                "Фактический образ приложения не совпадает с выбранным.")

    try:
        os.environ["WEB_IMAGE"] = new
        run = (*compose, "run", "--rm", "-T", "--no-deps", "--pull", "never", *READ_ONLY,
               "web", "python", "manage.py")
        print("Проверяю Django и файлы миграций.", flush=True)
        db.docker(*run, "check")
        try:
            db.docker(*run, "makemigrations", "--dry-run", "--check", "--noinput")
        except RuntimeError:
            raise RuntimeError("Проверьте модели и файлы миграций на ПК. Службы не переключены.") from None
        print("Сверяю версии приложения, историю БД и план миграций.", flush=True)
        job = migration_job(old_id, new_id)
        job["plan"] = migration_run(compose, job, apply=False)
        require(db.ENV.read_bytes() == raw, ".env изменился во время сборки.")
        print("Предыдущий образ", old, flush=True)
        if job["plan"]:
            migrate_release(compose, job, local + external, volume, raw, changed, old, new, launch)
        else:
            print("Новых миграций нет.", flush=True)
            verified_backup(compose, stopped=False)
            require(db.ENV.read_bytes() == raw, ".env изменился во время копирования.")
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
    print("Обновление завершено. Применено миграций", len(job["plan"]))
    print("Образ приложения", new)
    if development:
        print("Локальный сайт http://127.0.0.1:8000/")
    else:
        print("Проверьте облако и синхронизацию после первого цикла.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("init")
    create.add_argument("--stamp", required=True)
    sub.add_parser("check")
    sub.add_parser("update")
    sub.add_parser("update-local", help="Обновить приложение на локальном ПК без облака и синхронизации.")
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
    if args.action in {"update", "update-local"}:
        with update_lock():
            check_assets()
            if args.action == "update-local":
                update(local_config(), development=True)
            else:
                update(config())
        return
    model = config()
    if args.action == "kit":
        recovery_kit(model, args.folder.resolve())
        return
    if args.action == "check":
        check_data_directories(model["services"]["web"]["volumes"])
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

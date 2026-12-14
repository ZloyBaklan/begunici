"""Read-only site monitor. Supply the expected profiles, e.g. --farm --backup --sync --cloud.

Run from the installed bundle with a trusted .env. Exit 0 confirms this sample,
1 means alarm, 2 means invalid arguments. Never forward Docker output to logs.
"""
import argparse
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
PGDATA = "/var/lib/postgresql/data"
BACKUPS = "/app/backups"
PRIVATE_LANS = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
LOG_SETTINGS = {
    "log_statement": "none",
    "log_min_error_statement": "panic",
    "log_parameter_max_length": "0",
    "log_parameter_max_length_on_error": "0",
    "log_min_duration_statement": "-1",
    "log_min_duration_sample": "-1",
    "log_duration": "off",
    "log_transaction_sample_rate": "0",
    "logging_collector": "off",
    "log_destination": "stderr",
}


class Alarm(Exception):
    """Only fixed messages, service names from the allowlist and numbers are safe."""


def require(ok, message):
    if not ok:
        raise Alarm(message)


def docker(*args):
    # Do not let a shell override the site's project, profiles or Compose files.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("COMPOSE_", "FARM_LAN_IP_")) and k != "DB_LOCAL_PORT"}
    result = subprocess.run(
        ["docker", *args], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True,
    )
    return result.stdout.decode("utf-8").strip()


def inventory(args):
    expected = {"db", "web", "catalog-cleanup" if args.storefront else "feed-calendar"}
    for enabled, service in ((args.https, "proxy"), (args.backup, "backup"),
                             (args.cloud, "cloud"), (args.sync, "catalog-sync")):
        if enabled:
            expected.add(service)
    ids = docker("compose", "--env-file", ".env", "--profile", "*", "ps", "-a", "-q").split()
    require(ids and all(re.fullmatch("[a-f0-9]{12,64}", cid) for cid in ids),
            "Compose: no containers or invalid response")
    items = json.loads(docker("inspect", "--type", "container", *ids))
    require(len(items) == len(ids), "Compose: incomplete inspection")
    services = {}
    projects = set()
    for cid, item in zip(ids, items):
        require(item["Id"].startswith(cid) and re.fullmatch("[a-f0-9]{64}", item["Id"]),
                "Compose: container changed")
        labels = item["Config"]["Labels"]
        projects.add(labels["com.docker.compose.project"])
        name = labels["com.docker.compose.service"]
        if args.storefront and name == "feed-calendar" and item["State"]["Status"] != "exited":
            require("APP_MODE=public" in item["Config"]["Env"], "feed-calendar: wrong application mode")
            expected.add(name)
        if name not in expected or labels.get("com.docker.compose.oneoff", "").lower() == "true":
            require(item["State"]["Status"] in {"exited", "dead"}, "Compose: unexpected active service")
            continue
        require(name not in services, f"{name}: duplicate container")
        services[name] = item
    require(len(projects) == 1 and all(projects), "Compose: project mismatch")
    missing = expected - services.keys()
    require(not missing, "Compose: missing " + ", ".join(sorted(missing)))
    return services


def expected_bindings(farm, tunnel):
    """Compare published endpoints with the site's explicit settings, never with shell overrides."""
    if not (farm or tunnel):
        return {}
    lines = (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines()

    def value(key, default=""):
        entries = [line for line in lines if re.match(r"^\s*(?:export\s+)?" + key + r"(?:[=\s]|$)", line)]
        if not entries:
            return default
        require(len(entries) == 1 and entries[0].startswith(key + "="), f".env: check {key}")
        return entries[0].split("=", 1)[1] or default

    expected = {}
    if farm:
        try:
            addresses = {IPv4Address(value(key)) for key in ("FARM_LAN_IP_1", "FARM_LAN_IP_2")}
            valid = len(addresses) == 2 and all(
                any(ip in subnet for subnet in PRIVATE_LANS) for ip in addresses
            )
        except ValueError:
            valid = False
        require(valid, ".env: expected two distinct private IPv4 farm addresses")
        expected["web"] = {(str(ip), "8000") for ip in addresses} | {("127.0.0.1", "8000")}
        expected["web_lan2"] = value("FARM_LAN_IP_2")
        overlay = ROOT / "docker-compose.override.yml"
        if overlay.is_file():
            contents = overlay.read_text(encoding="utf-8-sig")
            if "${FARM_LAN_IP_2" in contents:
                expected["web_split"] = ":8000:8001" in contents
    if tunnel:
        port = value("DB_LOCAL_PORT", "54320")
        require(re.fullmatch("[1-9][0-9]{0,4}", port) and int(port) <= 65535 and not (farm and port == "8000"),
                ".env: check DB_LOCAL_PORT")
        expected["db"] = {("127.0.0.1", port)}
    return expected


def check_container(name, item, args, bindings):
    state, host = item["State"], item["HostConfig"]
    require(state["Status"] == "running" and state["Running"], f"{name}: not running")
    status = state.get("Health", {}).get("Status")
    if args.offline and name in {"cloud", "catalog-sync"} and status in {"unhealthy", "starting"}:
        print(f"WARNING {name}: {status}, verify again online", file=sys.stderr)
    else:
        require(status == "healthy", f"{name}: health check failed or missing")
    require(host["RestartPolicy"]["Name"] == "unless-stopped", f"{name}: restart policy")
    logs = host["LogConfig"]
    require(logs["Type"] == "local" and logs["Config"].get("max-size") == "10m"
            and logs["Config"].get("max-file") == "5", f"{name}: log rotation")
    require(host["NetworkMode"] != "host" and not host["NetworkMode"].startswith("container:")
            and not host["PublishAllPorts"], f"{name}: unsafe network")
    expected = set()
    if name == "proxy":
        expected = {"8080/tcp", "8443/tcp"}
    if name == "web" and not args.https:
        expected = {"8000/tcp"}
    if name == "db" and name in bindings:
        expected = {"5432/tcp"}
    split = None
    for ports in (host["PortBindings"] or {}, item["NetworkSettings"]["Ports"] or {}):
        if name == "web" and name in bindings and not args.https:
            uses_second = bool(ports.get("8001/tcp"))
            require((split is None or split == uses_second)
                    and uses_second == bindings.get("web_split", uses_second),
                    "web: inconsistent port mappings")
            split = uses_second
            actual = sorted((key, b["HostIp"], b["HostPort"])
                            for key, entries in ports.items() for b in entries or [])
            wanted = sorted(("8001/tcp" if split and ip == bindings["web_lan2"] else "8000/tcp", ip, port)
                            for ip, port in bindings["web"])
            require(actual == wanted, "web: unexpected address or host port")
            continue
        require({port for port, entries in ports.items() if entries} == expected,
                f"{name}: published ports")
        if name in bindings:
            entries = ports["5432/tcp" if name == "db" else "8000/tcp"]
            require(len(entries) == len(bindings[name])
                    and {(b["HostIp"], b["HostPort"]) for b in entries} == bindings[name],
                    f"{name}: unexpected address or host port")
        elif name == "web" and not args.https:
            require(all(b["HostIp"] in {"127.0.0.1", "::1"} for b in ports["8000/tcp"]),
                    "web: expected loopback binding")


def check_database_credentials(services):
    # Check the running containers, not the environment intended for the next deployment.
    passwords = {}
    for name, item in services.items():
        entries = item["Config"]["Env"]
        env = dict(s.split("=", 1) for s in entries)
        require(len(env) == len(entries), f"{name}: duplicate environment variable")
        db_keys = {key for key in env if key.startswith(("DB_", "POSTGRES_")) or key in {
            "DATABASE_URL", "PGUSER", "PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGSERVICEFILE",
            "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE",
        }}
        if name in {"cloud", "proxy"}:
            require(not db_keys, f"{name}: unexpected database configuration")
            continue
        if name == "db":
            role = "admin"
            require(db_keys <= {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB", "POSTGRES_INITDB_ARGS"}
                    and env.get("POSTGRES_USER") == role, "db: unexpected database configuration")
            password = env.get("POSTGRES_PASSWORD", "")
        else:
            role = "begunici_backup" if name == "backup" else "begunici_app"
            require(db_keys == {"DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME"}
                    and env["DB_USER"] == role and env["DB_HOST"] == "db"
                    and env["DB_PORT"] == "5432" and env["DB_NAME"] == "begunici",
                    f"{name}: unexpected database configuration")
            password = env["DB_PASSWORD"]
        require(re.fullmatch("[0-9a-f]{64}", password), f"{name}: invalid database password format")
        require(passwords.setdefault(role, password) == password, f"{name}: inconsistent database credentials")
    require(len(set(passwords.values())) == len(passwords), "db: roles share database credentials")
    if "cloud" in services:
        db_networks = services["db"]["NetworkSettings"]["Networks"]
        upload_networks = services["cloud"]["NetworkSettings"]["Networks"]
        require(db_networks and upload_networks and set(db_networks).isdisjoint(upload_networks),
                "cloud: expected a network isolated from PostgreSQL")


def volume(item, target, *, writable=True):
    mounts = [m for m in item["Mounts"] if m["Destination"] == target]
    require(len(mounts) == 1 and mounts[0]["Type"] == "volume" and mounts[0].get("Name"),
            f"{target}: missing persistent volume")
    require(mounts[0]["RW"] is writable, f"{target}: wrong mount access mode")
    return mounts[0]["Name"]


def free_space(item, path, args):
    fields = docker("exec", item["Id"], "df", "-Pk", path).splitlines()[-1].split()
    size, available = int(fields[-5]), int(fields[-3])
    require(size > 0 and 0 <= available <= size, f"{path}: invalid disk usage")
    mib = available // 1024
    percent = available * 100 // size
    require(mib >= args.min_free_mib and percent >= args.min_free_percent,
            f"{path}: low disk space ({mib} MiB, {percent}% free)")
    return mib


def check(args, *, local_preflight=None):
    bindings = expected_bindings(args.farm, args.db_tunnel)
    services = inventory(args)
    web, db = services["web"], services["db"]
    # Config.Image is just a tag. An old bot can use that tag with different dependencies.
    require(re.fullmatch("sha256:[0-9a-f]{64}", web["Image"]), "web: invalid image ID")
    # Only the updater's local preflight may reconcile an earlier web-only rebuild.
    # CLI monitoring and the post-update check always require identical images.
    prior = {}
    if local_preflight is not None:
        require(not (args.farm or args.db_tunnel or args.storefront or args.https)
                and set(services) == {"db", "web", "backup", "feed-calendar"}, "Unexpected local services")
        prior = local_preflight(services)
    for name, item in services.items():
        if name not in {"db", "proxy"}:
            require(item["Image"] == prior.get(name, web["Image"]), f"{name}: image differs from web")
        check_container(name, item, args, bindings)
    check_database_credentials(services)
    env = dict(s.split("=", 1) for s in web["Config"]["Env"])
    require(env["APP_MODE"] == ("public" if args.storefront else "internal"), "web: wrong application mode")
    enabled = str(args.https).lower()
    require(env["DEBUG"].lower() == "false" and env["HTTPS_ONLY"].lower() == enabled
            and env["TRUST_PROXY_HEADERS"].lower() == enabled, "web: TLS, proxy trust or debug")
    volume(db, PGDATA)
    backup_volume = volume(web, BACKUPS)
    for name in ("backup", "cloud"):
        if name in services:
            require(volume(services[name], BACKUPS, writable=name != "cloud") == backup_volume,
                    f"{name}: backup volume mismatch")
    keys = ", ".join(f"'{key}'" for key in LOG_SETTINGS)
    sql = f"SELECT name, setting FROM pg_catalog.pg_settings WHERE name IN ({keys})"
    rows = docker("exec", db["Id"], "psql", "-X", "-w", "-U", "admin", "-d", "begunici",
                  "-v", "ON_ERROR_STOP=1", "-Atqc", sql)
    require(dict(row.split("|", 1) for row in rows.splitlines()) == LOG_SETTINGS,
            "db: PostgreSQL logging settings")
    pg_free = free_space(db, PGDATA, args)
    backup_free = free_space(web, BACKUPS, args)
    print(f"OK services={len(services)} pg_free_mib={pg_free} backup_free_mib={backup_free}")


def main(argv=None, *, local_preflight=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("https", "backup", "cloud", "storefront", "sync", "farm", "db-tunnel"):
        parser.add_argument("--" + flag, action="store_true")
    parser.add_argument("--offline", action="store_true",
                        help="Farm only: warn on pending or failed cloud and catalog probes. Keep all other checks.")
    parser.add_argument("--min-free-mib", type=int, default=1024)
    parser.add_argument("--min-free-percent", type=int, default=10)
    args = parser.parse_args(argv)
    if args.min_free_mib < 1 or not 1 <= args.min_free_percent <= 100:
        parser.error("positive MiB threshold and 1..100 percent required")
    if args.cloud and not args.backup:
        parser.error("--cloud requires --backup")
    if args.sync and args.storefront:
        parser.error("--sync requires internal mode")
    if args.farm and (args.https or args.storefront):
        parser.error("--farm requires internal mode without the container proxy")
    if args.offline and not args.farm:
        parser.error("--offline requires --farm")
    try:
        check(args, local_preflight=local_preflight)
    except Alarm as error:
        print(f"ALARM {error}", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError):
        print("ALARM Docker unavailable, probe failed or invalid response", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

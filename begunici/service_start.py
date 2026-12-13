"""Entrypoint for long-running Compose services. Never apply migrations on startup."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time


def probe(service):
    ttl = {"calendar": 180, "cleanup": 3900, "cloud": 900, "backup": 90000,
           "sync": int(os.getenv("CATALOG_SYNC_INTERVAL", "120")) + 180}[service]
    try:
        return 0 <= time.time() - Path(f"/tmp/{service}.success").stat().st_mtime < ttl
    except OSError:
        return False


def ready():
    try:
        result = subprocess.run(
            [sys.executable, "manage.py", "migrate", "--check", "--noinput"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def backup_once(marker):
    try:
        if ready() and subprocess.run(
            [sys.executable, "manage.py", "create_backup", "--auto"], check=False
        ).returncode == 0:
            marker.touch()
            return 86400
    except OSError:
        pass
    marker.unlink(missing_ok=True)
    print("Backup failed. Check migrations, key, storage and database. Retry in 300s.", file=sys.stderr)
    return 300


def main(service, *args):
    if service == "probe":
        raise SystemExit(0 if probe(*args) else 1)
    if service == "cloud":
        # The uploader does not share the web signing key or database credentials.
        os.environ["SECRET_KEY"] = secrets.token_hex(40)
        os.execv(sys.executable, [sys.executable, "manage.py", "yandex_backup_bot", *(args or ["--daemon"])])
    if service == "backup":
        while True:
            time.sleep(backup_once(Path("/tmp/backup.success")))
    if service == "feed-calendar" and os.getenv("APP_MODE", "").strip().lower() == "public":
        # The public site has no internal feed calendar. Avoid restart loops.
        while True:
            Path("/tmp/calendar.success").touch()
            time.sleep(60)
    commands = {
        "web": ["gunicorn", "begunici.wsgi:application", "--bind=0.0.0.0:8000", "--workers=2",
                "--threads=3", "--timeout=150", "--no-control-socket", "--forwarded-allow-ips="],
        "feed-calendar": [sys.executable, "manage.py", "refresh_feed_calendar", "--watch"],
        "catalog-sync": [sys.executable, "manage.py", "sync_public_catalog", "--watch"],
        "catalog-cleanup": [sys.executable, "manage.py", "cleanup_catalog", "--watch"],
    }
    command = commands[service]
    while not ready():
        print("Waiting for PostgreSQL and applied migrations. Run migrate --check for diagnosis.", file=sys.stderr)
        time.sleep(10)
    os.environ["SERVICE_PROBE"] = "1"
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(*sys.argv[1:])

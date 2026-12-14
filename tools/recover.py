"""Recover one trusted encrypted Begunici database in a new, offline PostgreSQL volume."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

if __package__:
    from .db_maintenance import ENV, docker, fingerprint, verified_image_id
    from .verify_transition import check_release_history, check_release_tables, image_release
else:
    from db_maintenance import ENV, docker, fingerprint, verified_image_id
    from verify_transition import check_release_history, check_release_tables, image_release

PGDATA = "/var/lib/postgresql/data"
NAME = re.compile(r"(?:auto_backup_\d{4}-\d\d-\d\d|backup_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)_([0-9a-f]{64})\.sql\.age")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def preflight(args):
    require(not hasattr(os, "getuid") or os.getuid() != 0, "Run as the non-root owner of the input files.")
    require(all("," not in str(p.resolve()) for p in (args.file, args.identity)), "Use paths without commas.")
    match = NAME.fullmatch(args.file.name)
    require(match and match[1] == args.sha256 and args.file.is_file() and not args.file.is_symlink()
            and args.file.name.isascii() and args.file.stat().st_nlink == 1,
            "Use the original file and trusted SHA-256.")
    with args.file.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == args.sha256, "Checksum mismatch.")
    require(args.identity.is_file() and not args.identity.is_symlink()
            and not args.identity.resolve().is_relative_to(args.file.resolve().parent),
            "Use a separate identity outside the backup directory.")
    require(not ENV.is_symlink() and ENV.is_file(), "Supply the protected site .env.")
    records = [line for line in ENV.read_text(encoding="utf-8-sig").splitlines()
               if re.match(r"^\s*(?:export\s+)?DB_PASSWORD\s*=", line)]
    require(len(records) == 1 and re.fullmatch(r"DB_PASSWORD=[0-9a-f]{64}", records[0]),
            "Expected one site DB_PASSWORD from the upgraded installation.")
    for image in (args.web_id, args.pg_id):
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", image)
                and docker("image", "inspect", "--format", "{{.Id}}", image).decode().strip() == image,
                "Check the approved image IDs.")
    require(verified_image_id(args.pg_id, 16) == args.pg_id, "Expected PostgreSQL 16.16.")
    return records[0].split("=")[1]


def launch(*args, env):
    result = subprocess.run(["docker", "run", "--pull=never", *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    require(not result.returncode, "Recovery container failed. Check storage, file access, key and versions.")
    return result.stdout.decode().strip()


def recover(args):
    password = preflight(args)
    expected = json.loads(args.before.read_bytes()) if args.before else None
    if args.before:
        require(isinstance(expected, dict) and set(expected) == {"tables", "sequences", "rows", "sha256"}
                and isinstance(expected["sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", expected["sha256"])
                and all(type(expected[k]) is int and expected[k] >= 0 for k in ("tables", "sequences", "rows")),
                "Invalid reference fingerprint.")
    env = dict(os.environ, POSTGRES_PASSWORD=password, DB_PASSWORD=password, SECRET_KEY=secrets.token_hex(40))
    tag = "begunici-dr-" + secrets.token_hex(12)
    volume = tag + "-data"
    print("New isolated volume:", volume, flush=True)
    require(not docker("volume", "ls", "-q", "--filter", f"name=^{volume}$").strip(), "Existing volume.")
    history, tables = image_release(args.web_id, docker)
    docker("volume", "create", "--label", "begunici.recovery=" + tag, volume)
    info = json.loads(docker("volume", "inspect", volume))[0]
    require(info["Labels"].get("begunici.recovery") == tag and info["Driver"] == "local"
            and not info.get("Options"), "Unexpected volume.")
    docker("network", "create", "--internal", tag)
    cid = None
    try:
        # Start with only the maintenance database. No existing begunici DB to overwrite.
        cid = launch("-d", "--rm", "--network", tag, "--name", tag,
                     "--mount", f"type=volume,source={volume},target={PGDATA},volume-nocopy",
                     "-e", "POSTGRES_USER=admin", "-e", "POSTGRES_DB=postgres", "-e", "POSTGRES_PASSWORD",
                     "-e", "POSTGRES_INITDB_ARGS=--encoding=UTF8 --locale=C",
                     args.pg_id, "-c", "log_statement=none", "-c", "log_min_error_statement=panic",
                     "-c", "log_parameter_max_length_on_error=0", env=env)
        for _ in range(120):
            try:
                docker("exec", cid, "pg_isready", "-h", "127.0.0.1", "-U", "admin", "-d", "postgres")
                break
            except RuntimeError:
                time.sleep(1)
        else:
            raise RuntimeError("New PostgreSQL did not become ready.")
        docker("exec", cid, "createdb", "-U", "admin", "-T", "template0", "recovery_check")
        common = ["--rm", "--network", tag, "--read-only", "--cap-drop=ALL",
                  "--security-opt=no-new-privileges", "--tmpfs", f"/tmp:rw,size={args.tmp_mib}m,mode=1777",
                  "-e", "DB_PASSWORD", "-e", "SECRET_KEY", "-e", "DB_USER=admin",
                  "-e", "DB_NAME=begunici", "-e", "DB_HOST=" + tag, "-e", "DB_PORT=5432"]
        user = f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else "10001:10001"
        launch(*common, "--user", user,
               "--mount", f"type=bind,src={args.file.resolve().parent},dst=/app/backups,readonly",
               "--mount", f"type=bind,src={args.identity.resolve()},dst=/run/key,readonly",
               args.web_id, "python", "manage.py", "restore_backup", "--file", args.file.name,
               "--target", "recovery_check", "--identity-file", "/run/key", "--force", env=env)
        result = fingerprint(cid, database="recovery_check")
        print(json.dumps(result), flush=True)
        require(expected is None or expected == result, "Recovered fingerprint mismatch. Keep isolated.")
        check_release_history(cid, history, database="recovery_check")
        check_release_tables(cid, tables, database="recovery_check")
        docker("exec", cid, "psql", "-X", "-w", "-U", "admin", "-d", "postgres", "-v", "ON_ERROR_STOP=1",
               "-c", "ALTER DATABASE recovery_check RENAME TO begunici")
        launch(*common, "-e", "PGOPTIONS=-cdefault_transaction_read_only=on",
               args.web_id, "python", "manage.py", "migrate", "--check", "--noinput", env=env)
        require(fingerprint(cid) == result, "Fingerprint changed.")
    finally:
        if cid:
            docker("stop", "-t", "120", cid)
        docker("network", "rm", tag)
    if expected is None:
        print("No reference fingerprint. Manual reconciliation required before use.")
    print("Recovery stopped. No service switched. Preserve original volumes.")
    print("DR_VOLUME=" + volume)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--sha256", required=True, help="Independent trusted digest of the ciphertext")
    parser.add_argument("--web-id", required=True)
    parser.add_argument("--pg-id", required=True)
    parser.add_argument("--before", type=Path, help="Fingerprint for this exact snapshot taken with writers stopped")
    parser.add_argument("--tmp-mib", type=int, default=2048)
    args = parser.parse_args()
    require(args.tmp_mib > 0, "Invalid tmpfs size.")
    recover(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(str(error) if isinstance(error, RuntimeError) else "Recovery inputs unavailable or invalid.",
              file=sys.stderr)
        sys.exit(1)

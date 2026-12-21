"""PostgreSQL 16 service logins for Begunici. No Django users or application rows."""
import base64
import hashlib
import hmac
import os
import re
import secrets


SERVICES = {"web": "app", "feed-calendar": "app", "catalog-sync": "app",
            "catalog-cleanup": "app", "backup": "backup", "migrate": "migrate"}
PASSWORDS = {"admin": "DB_PASSWORD", "app": "DB_APP_PASSWORD",
             "backup": "DB_BACKUP_PASSWORD", "migrate": "DB_MIGRATE_PASSWORD"}
LOGINS = ("begunici_app", "begunici_backup", "begunici_migrate")
MARKER = "Begunici service role v1 (begunici.public)"
# The two original Django histories (125 and 128) have the same 100 tables.
# Additional manual_backup_* copies are read for complete dumps, never reassigned.
SCHEMA = "1bdc8869cef063d4f6622db879e624a485dd7bec37e64bb22a6bd182aa6210b9"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def no_overrides():
    require(not set(PASSWORDS.values()).intersection(os.environ),
            "Уберите переопределения паролей БД из оболочки.")


def read_secrets(raw, *, initialize=False):
    no_overrides()
    lines = raw.decode("utf-8-sig").splitlines()
    result = {}
    for kind, key in PASSWORDS.items():
        records = [s for s in lines if re.match(r"^\s*(?:export\s+)?" + key + r"(?:[=\s]|$)", s)]
        if initialize and kind != "admin" and records in ([], [key + "="]):
            continue
        require(len(records) == 1 and re.fullmatch(key + "=[0-9a-f]{64}", records[0]),
                f"Проверьте единственную строку {key} в .env (64 символа 0-9, a-f).")
        result[kind] = records[0].split("=")[1]
    require(len(set(result.values())) == len(result), "Для каждой роли БД нужен отдельный пароль.")
    return result


def provision_file(raw):
    values = read_secrets(raw, initialize=True)
    if len(values) == len(PASSWORDS):
        return raw
    require(len(values) == 1, "Неполный комплект секретов БД. Восстановите согласованный .env.")
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    raw = raw[len(bom):]
    eol = b"\r\n" if b"\r\n" in raw else b"\n"
    for kind, key in PASSWORDS.items():
        if kind == "admin":
            continue
        prefix = key.encode() + b"="
        record = prefix + secrets.token_hex(32).encode()
        raw, n = re.subn(rb"(?m)^" + prefix + rb"(?=\r?$)", record, raw)
        if not n:
            raw += (b"" if raw.endswith(b"\n") else eol) + record + eol
    read_secrets(raw)
    return bom + raw


def validate_compose(services, values):
    db = services["db"]["environment"]
    require(db.get("POSTGRES_USER") == "admin" and db.get("POSTGRES_DB") == "begunici"
            and db.get("POSTGRES_PASSWORD") == values["admin"]
            and not set(PASSWORDS.values()).intersection(db), "Проверьте параметры db.")
    for name, kind in SERVICES.items():
        env = services.get(name, {}).get("environment", {})
        expected = dict(DB_HOST="db", DB_NAME="begunici", DB_PORT="5432",
                        DB_USER="begunici_" + kind, DB_PASSWORD=values[kind])
        actual = {k: v for k, v in env.items() if k.startswith(("DB_", "POSTGRES_", "PG")) or k == "DATABASE_URL"}
        require(actual == expected, f"Проверьте подключение {name}.")
    job = services["migrate"]
    require(job.get("profiles") == ["maintenance"] and job.get("restart") == "no",
            "Миграции разрешены только отдельным заданием.")


def scram(password):
    # The generated passwords are ASCII hex. Only a salted verifier goes into SQL.
    salt = secrets.token_bytes(16)
    iterations = 32768
    key = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    stored = hashlib.sha256(hmac.digest(key, b"Client Key", "sha256")).digest()
    server = hmac.digest(key, b"Server Key", "sha256")

    def b64(data):
        return base64.b64encode(data).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored)}:{b64(server)}"


def create_logins(values):
    commands = []
    for name in LOGINS:
        verifier = scram(values[name.removeprefix("begunici_")])
        commands.append(f"""CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD '{verifier}';
            COMMENT ON ROLE {name} IS '{MARKER}';""")
    commands.append("ALTER ROLE begunici_backup SET default_transaction_read_only = on;")
    return "\n".join(commands)


# Do not use REASSIGN OWNED, cluster-wide built-in reader roles or grants on other databases.
HBA = """
SELECT current_database()='begunici' AND current_user='admin'
   AND current_setting('hba_file')='/etc/begunici/pg_service_hba.conf'
   AND current_setting('log_statement')='none'
   AND current_setting('log_min_error_statement')='panic'
   AND current_setting('password_encryption')='scram-sha-256'
   AND NOT EXISTS (SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL)
   AND (SELECT count(*)=3 FROM pg_hba_file_rules
        WHERE user_name=ARRAY['begunici_app','begunici_backup','begunici_migrate']
        AND ((rule_number=1 AND type='host' AND database=ARRAY['begunici'] AND auth_method='scram-sha-256')
          OR (rule_number=2 AND type='host' AND database=ARRAY['all'] AND auth_method='reject')
          OR (rule_number=3 AND type='local' AND database=ARRAY['all'] AND auth_method='reject')));
"""
ROLE_STATE = f"""
WITH managed AS (SELECT * FROM pg_roles WHERE rolname IN ('begunici_app','begunici_backup','begunici_migrate'))
SELECT CASE WHEN count(*)=0 THEN 'empty'
 WHEN count(*)=3 AND bool_and(rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication
       OR rolinherit OR rolbypassrls) AND coalesce(shobj_description(oid,'pg_authid'),'')='{MARKER}')
   AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member IN (SELECT oid FROM managed)
                                            OR roleid IN (SELECT oid FROM managed))
 THEN 'managed' ELSE 'foreign' END FROM managed;
"""


# Fail before granting access to any unknown installation. The public CREATE and
# TEMP defaults can only be tightened here if no other login would be affected.
def preflight(tables=None):
    """Only image_release may supply a table list, never the live installation."""
    digest = SCHEMA
    # Allow an empty database only for the original bootstrap procedure.
    nonempty = "EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r') AND"
    if tables is not None:
        require(isinstance(tables, (tuple, list)) and len(tables) >= 100
                and all(isinstance(t, str) and re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", t)
                        and not t.startswith("manual_backup_") for t in tables)
                and len(set(tables)) == len(tables) and "django_migrations" in tables,
                "Проверьте список таблиц из закреплённого образа.")
        digest = hashlib.sha256(",".join(sorted(tables)).encode("ascii")).hexdigest()
        require(len(tables) > 100 or digest == SCHEMA, "Не совпадают таблицы исходного выпуска.")
        nonempty = ""
    return f"""
DO $pre$
BEGIN
 IF EXISTS (SELECT FROM pg_roles WHERE rolcanlogin AND rolname NOT IN
              ('admin','begunici_app','begunici_backup','begunici_migrate'))
 OR EXISTS (SELECT FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('information_schema','public'))
 OR EXISTS (SELECT FROM pg_largeobject_metadata)
 OR EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace
                AND (relkind NOT IN ('i','r','S') OR relrowsecurity
                  OR relowner NOT IN (SELECT oid FROM pg_roles WHERE rolname IN ('admin','begunici_migrate'))))
 OR EXISTS (SELECT FROM pg_proc WHERE pronamespace='public'::regnamespace
             AND (proname <> 'animals_capture_rejection_change' OR prokind <> 'f' OR pronargs <> 0 OR prosecdef
               OR proowner NOT IN (SELECT oid FROM pg_roles WHERE rolname IN ('admin','begunici_migrate'))))
 OR ({nonempty}
        (SELECT encode(sha256(convert_to(string_agg(relname,',' ORDER BY relname COLLATE "C"),'UTF8')),'hex')
          FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r'
          AND relname !~ '^manual_backup_') IS DISTINCT FROM '{digest}')
 THEN RAISE EXCEPTION 'Unexpected database layout or other logins'; END IF;
END $pre$;
"""


PREFLIGHT = preflight()
GRANTS = """
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE begunici FROM PUBLIC;
GRANT CONNECT ON DATABASE begunici TO begunici_app,begunici_backup,begunici_migrate;
GRANT USAGE ON SCHEMA public TO begunici_app,begunici_backup,begunici_migrate;
GRANT CREATE ON SCHEMA public TO begunici_migrate;
DO $own$
DECLARE obj record;
BEGIN
 FOR obj IN SELECT relname FROM pg_class WHERE relnamespace='public'::regnamespace
            AND relkind='r' AND relowner='admin'::regrole AND relname !~ '^manual_backup_'
 LOOP
   -- ALTER TABLE also transfers indexes and linked identity/serial sequences.
   EXECUTE format('ALTER TABLE public.%I OWNER TO begunici_migrate',obj.relname);
 END LOOP;
 IF to_regprocedure('public.animals_capture_rejection_change()') IS NOT NULL THEN
   ALTER FUNCTION public.animals_capture_rejection_change() OWNER TO begunici_migrate;
 END IF;
END $own$;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO begunici_app,begunici_backup;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO begunici_app,begunici_backup;
DO $dml$
DECLARE obj record;
BEGIN
 FOR obj IN SELECT relname,relkind FROM pg_class WHERE relnamespace='public'::regnamespace
        AND relkind IN ('r','S') AND relname NOT IN ('django_migrations','django_migrations_id_seq')
        AND relname !~ '^manual_backup_'
 LOOP
   IF obj.relkind='r' THEN
     EXECUTE format('GRANT INSERT, UPDATE, DELETE ON TABLE public.%I TO begunici_app',obj.relname);
   ELSE
     EXECUTE format('GRANT USAGE ON SEQUENCE public.%I TO begunici_app',obj.relname);
   END IF;
 END LOOP;
END $dml$;
"""

# Called by the owner inside the same transaction that created these objects.
# Pass only the difference between the two verified release graphs. Bind the
# list outside the dollar-quoted block so no name can become executable SQL.
NEW_OBJECT_GRANTS = """
SELECT set_config('begunici.new_tables', array_to_json(%s::text[])::text, true);
DO $grant$
DECLARE tbl text; obj oid; seq text;
BEGIN
 IF current_database() <> 'begunici' OR current_user <> 'begunici_migrate'
 THEN RAISE EXCEPTION 'Unexpected migration connection'; END IF;
 FOR tbl IN SELECT json_array_elements_text(current_setting('begunici.new_tables')::json)
 LOOP
   SELECT oid INTO STRICT obj FROM pg_class
     WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'
       AND relowner = 'begunici_migrate'::regrole AND relname::text = tbl
       AND NOT has_table_privilege('begunici_app',oid,'SELECT')
       AND NOT has_table_privilege('begunici_backup',oid,'SELECT')
       AND tbl ~ '^[a-z_][a-z0-9_]{0,62}$' AND tbl !~ '^manual_backup_' AND tbl <> 'django_migrations';
   EXECUTE 'GRANT SELECT ON TABLE public.' || quote_ident(tbl) || ' TO begunici_backup';
   EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.' || quote_ident(tbl) || ' TO begunici_app';
   FOR seq IN SELECT s.relname FROM pg_depend d JOIN pg_class s ON s.oid = d.objid
       WHERE d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass
         AND d.refobjid = obj AND d.refobjsubid > 0 AND d.deptype IN ('a','i')
         AND s.relnamespace = 'public'::regnamespace AND s.relkind = 'S'
         AND s.relowner = 'begunici_migrate'::regrole AND s.relname !~ '^manual_backup_'
         -- pg_depend also returns indexes. PostgreSQL may reorder WHERE predicates.
         AND CASE WHEN s.relkind = 'S' THEN
               NOT has_sequence_privilege('begunici_app',s.oid,'SELECT')
               AND NOT has_sequence_privilege('begunici_backup',s.oid,'SELECT')
             ELSE FALSE END
         AND s.relname <> 'django_migrations_id_seq'
   LOOP
     EXECUTE 'GRANT SELECT ON SEQUENCE public.' || quote_ident(seq) || ' TO begunici_backup';
     EXECUTE 'GRANT SELECT, USAGE ON SEQUENCE public.' || quote_ident(seq) || ' TO begunici_app';
   END LOOP;
 END LOOP;
END $grant$;
"""

VERIFY = """
DO $verify$
DECLARE r text;
BEGIN
 FOREACH r IN ARRAY ARRAY['begunici_app','begunici_backup','begunici_migrate']
 LOOP
   IF NOT has_database_privilege(r, 'begunici', 'CONNECT')
      OR has_database_privilege(r, 'begunici', 'CREATE,TEMPORARY')
      OR NOT has_schema_privilege(r, 'public','USAGE')
      OR has_schema_privilege(r, 'public','CREATE') <> (r='begunici_migrate')
   THEN RAISE EXCEPTION 'Unexpected role privileges'; END IF;
 END LOOP;
 IF EXISTS (
    SELECT FROM pg_class c CROSS JOIN (VALUES ('begunici_app'),('begunici_backup')) AS login(u)
     WHERE relnamespace='public'::regnamespace AND relkind='r'
       AND (NOT has_table_privilege(u,c.oid,'SELECT')
         OR has_table_privilege(u,c.oid,'TRUNCATE,REFERENCES,TRIGGER')
         OR CASE WHEN u='begunici_app' AND relname <> 'django_migrations' AND relname !~ '^manual_backup_'
                THEN NOT (has_table_privilege(u,c.oid,'INSERT') AND has_table_privilege(u,c.oid,'UPDATE')
                     AND has_table_privilege(u,c.oid,'DELETE'))
                ELSE has_any_column_privilege(u,c.oid,'INSERT,UPDATE') OR has_table_privilege(u,c.oid,'DELETE') END
         OR (relname !~ '^manual_backup_' AND relowner <> 'begunici_migrate'::regrole)))
 OR EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='S'
         AND CASE WHEN relkind = 'S' THEN
              NOT has_sequence_privilege('begunici_backup',oid,'SELECT')
              OR has_sequence_privilege('begunici_backup',oid,'USAGE,UPDATE')
              OR NOT has_sequence_privilege('begunici_app',oid,'SELECT')
              OR has_sequence_privilege('begunici_app',oid,'UPDATE')
              OR has_sequence_privilege('begunici_app',oid,'USAGE') <>
                 (relname <> 'django_migrations_id_seq' AND relname !~ '^manual_backup_')
             ELSE FALSE END)
 THEN RAISE EXCEPTION 'Unexpected relation privileges'; END IF;
END $verify$;
"""


def check_connections(container, values, docker):
    # No password in process arguments, Docker metadata or diagnostic output.
    for name in LOGINS:
        expected = "on" if name == "begunici_backup" else "off"
        command = """IFS= read -r PGPASSWORD
export PGPASSWORD
exec psql -X -w -U "$1" -h 127.0.0.1 -d begunici -Atqc "SELECT current_user; SHOW transaction_read_only" """
        credential = values[name.removeprefix("begunici_")]
        try:
            result = docker("exec", "-i", container, "sh", "-ec", command, "check", name,
                            data=(credential + "\n").encode())
        except RuntimeError:
            raise RuntimeError(f"Вход {name} не подтверждён. Сверьте том и исходный .env.") from None
        require(result.decode().splitlines() == [name, expected], f"Проверьте режим {name}.")


def check_ports(info, tunnel_port=None):
    """Validate both the requested and live mapping. Maintenance requires no mapping."""
    host = info["HostConfig"]
    require(host["NetworkMode"] != "host" and not host["NetworkMode"].startswith("container:")
            and not host.get("PublishAllPorts"),
            "БД не должна использовать host или автоматическую публикацию портов.")
    wanted = {}
    if tunnel_port is not None:
        require(re.fullmatch(r"[1-9][0-9]{0,4}", tunnel_port) and int(tunnel_port) <= 65535,
                "Проверьте DB_LOCAL_PORT.")
        wanted = {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": tunnel_port}]}
    for ports in (host["PortBindings"], info.get("NetworkSettings", {}).get("Ports")):
        require({k: v for k, v in (ports or {}).items() if v} == wanted,
                "Проверьте адрес и порт БД. Для настройки ролей отключите публикацию.")


def configure(info, raw, sql, docker, *, check_only, tunnel_port=None, tables=None):
    require(check_only or tunnel_port is None, "Изменение ролей с открытым портом запрещено.")
    check_ports(info, tunnel_port)
    layout = preflight(tables)
    values = read_secrets(raw)
    container = info["Id"]
    require("POSTGRES_PASSWORD=" + values["admin"] in info["Config"]["Env"],
            "Проверьте контейнер и административный пароль.")
    require(sql(container, HBA) == "t", "Проверьте правила pg_service_hba.conf и настройки журнала.")
    state = sql(container, ROLE_STATE)
    require(state == "managed" or (state == "empty" and not check_only),
            "Роли отсутствуют, заняты или изменены. Перезапись запрещена.")
    if state == "managed":
        check_connections(container, values, docker)
    if check_only:
        sql(container, "BEGIN READ ONLY;\n" + layout + VERIFY + "COMMIT;")
    else:
        bootstrap = create_logins(values) if state == "empty" else ""
        try:
            sql(container, "BEGIN; SET LOCAL lock_timeout='5s'; SET LOCAL statement_timeout='90s';\n"
                + layout + bootstrap + GRANTS + VERIFY + "COMMIT;")
        except RuntimeError:
            raise RuntimeError("Настройка ролей не подтверждена. Проверьте состав схемы, наличие других "
                               "логинов и блокировок. Оставьте службы остановленными.") from None
        if bootstrap:
            check_connections(container, values, docker)
    print("OK: 3 подключения PostgreSQL, служебные роли и доступ к таблицам и последовательностям.")

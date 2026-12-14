"""Validate installed migration history and the separate one-off 125 -> 128 transition."""
import argparse
import hashlib
import json
from pathlib import Path
import re

if __package__:
    from .db_maintenance import DB, sql
    from .db_roles import SCHEMA
else:
    from db_maintenance import DB, sql
    from db_roles import SCHEMA

# All original fields, including file bytes and financial XML, remain in their original columns.
ADDED = {
    "animals_useractionlog": {"actor_id", "actor_name"},
    "feed_inventory_feedversion": {"attachment_source_id"},
    "vet_inventory_vetversion": {"attachment_source_id"},
}
UNEXPECTED = {"one_c_exportissue", "one_c_postingconfirmation"}
GROW = {"django_migrations"}
PRIOR = "f31b3344440fe2c6f4020014b56c80d86cfe534896e85cc889e491578824ca4b"
DELTA = {"animals.0054_preserve_log_author", "feed_inventory.0007_attachment_source",
         "vet_inventory.0011_attachment_source"}

# The first numbered migrations of each app make up the audited 128. Keep
# the original digest even when newer releases add migrations or entire apps.
BASELINE_COUNTS = {
    "admin": 3, "animals": 54, "auth": 12, "clinical": 1, "contenttypes": 2,
    "feed_inventory": 7, "inventory": 6, "one_c": 6, "public_site": 1,
    "sessions": 1, "vet_inventory": 11, "veterinary": 24,
}

# Read the graph from the approved release itself, including Django's own
# migrations. No host files, site credentials or restored database are used.
IMAGE_GRAPH = "remaining = " + repr(BASELINE_COUNTS) + """
import hashlib, inspect, json, os, secrets, django
from pathlib import Path
os.environ.update(DJANGO_SETTINGS_MODULE="begunici.settings", SECRET_KEY=secrets.token_hex(40))
django.setup()
from django.db.migrations.loader import MigrationLoader
loader = MigrationLoader(None)
if loader.detect_conflicts() or loader.replacements:
    raise SystemExit("Conflicting or squashed migrations require a separate release review.")
history = sorted(loader.graph.nodes)
def digest(key):
    source = Path(inspect.getfile(type(loader.graph.nodes[key]))).read_text(encoding="utf-8-sig")
    return hashlib.sha256(source.encode()).hexdigest()

baseline = []
for key in history:
    if remaining.get(key[0], 0):
        baseline.append(key)
        remaining[key[0]] -= 1
if any(remaining.values()) or set().union(*(loader.graph.forwards_plan(key) for key in baseline)) != set(baseline):
    raise SystemExit("Incomplete baseline or a new dependency in the original migrations.")

def tables(state):
    names = ["django_migrations"]
    for model in state.apps.get_models(include_auto_created=True):
        meta = model._meta
        if meta.managed and not meta.proxy and not meta.swapped:
            names.append(meta.db_table)
    return sorted(names)

print(json.dumps(dict(history=history, baseline=baseline, files=[digest(key) for key in history],
                      original=tables(loader.project_state(nodes=baseline)),
                      tables=tables(loader.project_state()))))
"""


def _check_baseline(history, *, upgraded):
    older = [entry for entry in history if entry not in DELTA]
    if (len(history) != (128 if upgraded else 125) or len(older) != 125
            or (set(history) & DELTA) != (DELTA if upgraded else set())
            or hashlib.sha256("\n".join(older).encode()).hexdigest() != PRIOR):
        raise ValueError("Unexpected migration history. Stop and review the installation.")


def check_history(container, *, upgraded):
    history = sql(container, """
        SELECT app || '.' || name FROM public.django_migrations
        ORDER BY app COLLATE "C", name COLLATE "C";
    """).splitlines()
    _check_baseline(history, upgraded=upgraded)


def image_release(web_id, docker, *, with_files=False):
    """Return sorted migration pairs and managed tables for a pinned, baseline-compatible image."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", web_id):
        raise ValueError("Expected an immutable application image ID.")
    payload = docker("run", "--rm", "--pull=never", "--network", "none",
                     "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                     web_id, "python", "-B", "-c", IMAGE_GRAPH)
    return parse_release(payload, with_files=with_files)


def parse_release(payload, *, with_files=False):
    """Validate metadata before comparing a running service with a pinned release."""
    release = json.loads(payload)
    if not isinstance(release, dict) or set(release) != {"history", "baseline", "original", "tables", "files"}:
        raise ValueError("Invalid release metadata in the approved application image.")
    history, baseline = release["history"], release["baseline"]
    for pairs in (history, baseline):
        if (not isinstance(pairs, list)
                or any(not isinstance(pair, list) or len(pair) != 2 or not all(
                    isinstance(value, str) and re.fullmatch(r"\w+", value) for value in pair) for pair in pairs)
                or pairs != sorted(pairs) or len({tuple(pair) for pair in pairs}) != len(pairs)):
            raise ValueError("Invalid migration graph in the approved application image.")
    _check_baseline([".".join(pair) for pair in baseline], upgraded=True)
    if not all(pair in history for pair in baseline):
        raise ValueError("Missing original migration in the approved application image.")
    original, tables = release["original"], release["tables"]
    for names in (original, tables):
        if (not isinstance(names, list)
                or any(not isinstance(name, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name)
                       or name.startswith("manual_backup_") for name in names)
                or names != sorted(set(names))):
            raise ValueError("Invalid managed table names in the approved application image.")
    if (len(original) != 100 or hashlib.sha256(",".join(original).encode()).hexdigest() != SCHEMA
            or not set(original) <= set(tables) or (history == baseline and original != tables)):
        raise ValueError("Original managed tables changed in the approved application image.")
    files = release["files"]
    if (not isinstance(files, list) or len(files) != len(history) or not all(
            isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in files)):
        raise ValueError("Invalid migration file digests.")
    if with_files:
        return history, tables, dict(zip(map(tuple, history), files))
    return history, tables


def check_release_history(container, history, *, database="begunici"):
    """Compare every migration record, retaining duplicate and unknown rows."""
    actual = json.loads(sql(container, """
        SELECT coalesce(json_agg(json_build_array(app,name)
                     ORDER BY app COLLATE "C", name COLLATE "C"), '[]'::json)
        FROM public.django_migrations;
    """, database=database))
    if not history or actual != history:
        raise ValueError("Migration history differs from the approved application image.")


def check_release_tables(container, tables, *, database="begunici"):
    """Exclude the separately retained manual copies from the managed application schema."""
    actual = json.loads(sql(container, """
        SELECT coalesce(json_agg(relname ORDER BY relname COLLATE "C"), '[]'::json)
        FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r'
            AND relname !~ '^manual_backup_';
    """, database=database))
    if not tables or actual != tables:
        raise ValueError("Managed tables differ from the approved application image.")


def inventory(container):
    raw = sql(container, """
        SELECT c.relname, a.attname
        FROM pg_class c JOIN pg_attribute a ON c.oid=a.attrelid
        WHERE c.relkind='r' AND c.relnamespace='public'::regnamespace
              AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname COLLATE "C", a.attnum;
    """)
    tables = {}
    for row in raw.splitlines():
        table, col = row.split("|")
        if not all(re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name) for name in (table, col)):
            raise ValueError("Unexpected SQL identifier.")
        tables.setdefault(table, []).append(col)
    return tables


def capture(container, before=None):
    check_history(container, upgraded=before is not None)
    tables = inventory(container)
    required = set(ADDED) | GROW | {"one_c_reference", "one_c_operationidentity",
                                   "django_content_type", "auth_permission"}
    if not required <= tables.keys():
        raise ValueError("Missing prior migrations or unexpected schema.")
    if UNEXPECTED.intersection(tables) or {"inn", "kpp"}.intersection(tables["one_c_reference"]):
        raise ValueError("Expected 1C schema 0006. Keep the existing installation stopped for review.")
    if before is None:
        if any(set(tables[t]) & cols for t, cols in ADDED.items()):
            raise ValueError("Expected a pre-upgrade database.")
        limits = {t: int(sql(container, f'SELECT coalesce(max(id),0) FROM public."{t}";')) for t in GROW}
    else:
        if set(tables) != set(before["tables"]):
            raise ValueError("Unexpected set of tables.")
        for t, fields in ADDED.items():
            if not fields <= set(tables[t]):
                raise ValueError("Migration is incomplete.")
            tables[t] = [c for c in tables[t] if c not in fields]
        if tables != before["tables"]:
            raise ValueError("Original columns changed.")
        limits = {t: int(before["limits"][t]) for t in GROW}
    commands = ["BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;", "SET LOCAL TIME ZONE 'UTC';",
                "SET LOCAL DateStyle TO 'ISO,YMD'; SET LOCAL bytea_output TO 'hex';",
                "SET LOCAL extra_float_digits TO 3; SET LOCAL row_security TO off;"]
    for table, columns in sorted(tables.items()):
        cols = ", ".join(f'"{c}"' for c in columns)
        where = f" WHERE id <= {limits[table]}" if table in GROW else ""
        commands.append(f"""
            SELECT '{table}',count(*),encode(sha256(string_agg(h, ''::bytea ORDER BY h)), 'hex')
            FROM (SELECT sha256(convert_to(row_to_json(t)::text, 'UTF8')) h
                  FROM (SELECT {cols} FROM public."{table}"{where}) t) hashes;
        """)
    commands.append("COMMIT;")
    rows = sql(container, "\n".join(commands)).splitlines()
    if len(rows) != len(tables):
        raise ValueError("Incomplete comparison.")
    digest = hashlib.sha256("\n".join(rows).encode()).hexdigest()
    result = dict(tables=tables, limits=limits, sha256=digest, rows=sum(int(x.split("|")[1]) for x in rows))
    if before and result != before:
        raise ValueError("Pre-existing rows changed. Keep writers stopped.")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("before", "plan", "after"))
    parser.add_argument("file", type=Path)
    parser.add_argument("--container", default=DB)
    args = parser.parse_args()
    if args.stage == "plan":
        names = [s for s in args.file.read_text(encoding="utf-8-sig").splitlines() if s and not s[0].isspace()]
        if (len(names) != 4 or names[0] != "Planned operations:" or set(names[1:]) != DELTA):
            raise ValueError("Unexpected migration plan. Do not apply it.")
        check_history(args.container, upgraded=False)
        print("Verified 125 prior migrations and the three expected operations.")
        return
    if args.stage == "before":
        result = capture(args.container)
        with args.file.open("x", encoding="utf-8") as out:
            json.dump(result, out, sort_keys=True)
    else:
        before = json.loads(args.file.read_text(encoding="utf-8"))
        if not isinstance(before, dict) or set(before) != {"tables", "limits", "sha256", "rows"}:
            raise ValueError("Invalid pre-upgrade reference.")
        result = capture(args.container, before)
    print(f"Verified {len(result['tables'])} tables, {result['rows']} old rows, SHA256 {result['sha256']}")


if __name__ == "__main__":
    main()

"""Compare pre-upgrade public data across the three migrations (1C stays on 0006), without exposing field values."""
import argparse
import hashlib
import json
from pathlib import Path
import re

from db_maintenance import DB, sql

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


def check_history(container, *, upgraded):
    history = sql(container, """
        SELECT app || '.' || name FROM public.django_migrations
        ORDER BY app COLLATE "C", name COLLATE "C";
    """).splitlines()
    older = [entry for entry in history if entry not in DELTA]
    if (len(history) != (128 if upgraded else 125) or len(older) != 125
            or (set(history) & DELTA) != (DELTA if upgraded else set())
            or hashlib.sha256("\n".join(older).encode()).hexdigest() != PRIOR):
        raise ValueError("Unexpected migration history. Stop and review the installation.")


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

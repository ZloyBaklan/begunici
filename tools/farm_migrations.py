"""Django worker for farm_windows.update, executed only inside the candidate migrate image."""
import hashlib
import inspect
import json
import os
from pathlib import Path
import sys

import django
from django.core.management import call_command
from django.db import connection, migrations, models, transaction
from django.db.migrations.executor import MigrationExecutor


# A reviewed extension of the original 128, never an app-wide exemption.
INCOMING = ("one_c", "0007_incoming_exchange")
LITTER_SIZE = ("veterinary", "0025_tag_imported_litter_size")
SEASONAL_FEED = ("feed_inventory", "0008_seasonal_rations")
DISCOUNTED_MEAT = ("inventory", "0007_discounted_meat")
REVIEWED = {
    DISCOUNTED_MEAT: ("0006_product_storefront", "32d16771b8dc797e5ce91b042f68e062d0f8a985fa4d789756ae4330650ae9da"),
    SEASONAL_FEED: ("0007_attachment_source", "8e9711eb9ccfc1155b2dc41f4f5c301166b17b23a705a8ca1313f632f5a814c1"),
    INCOMING: ("0006_exportdocument_bshp_xml", "cd1667731ac7525ac9be4085350cf0e772b1417fb7d762c08a6568cd4a0e93ba"),
    LITTER_SIZE: ("0024_placemovement_separate_act_key", "76b06a78e31053195c525dddc60972bc701712a6d90cfed73669ca9c135a0ff1"),
}
INCOMING_TABLES = {"one_c_importbatch", "one_c_item", "one_c_receipt", "one_c_syncstate"}


def require(condition):
    if not condition:
        raise RuntimeError("Unexpected migration plan or database state.")


def reviewed_file(migration, job):
    key = migration.app_label, migration.name
    previous, expected = REVIEWED[key]
    source = Path(inspect.getfile(type(migration))).read_text(encoding="utf-8-sig")
    if hashlib.sha256(source.encode()).hexdigest() != expected or [key[0], previous] not in job["before"]:
        return False
    if key == INCOMING:
        return {name for name in job["created"] if name.startswith("one_c_")} == INCOMING_TABLES
    return True


def protected_rows(cursor, plan):
    # Keep the original documents, user assignments and tag data intact. Only
    # digests are compared, and neither rows nor digests leave the transaction.
    tables = ["auth_user", "auth_group", "auth_user_groups", "auth_group_permissions",
              "auth_user_user_permissions"]
    if INCOMING in plan:
        tables += ["one_c_adjustmentreview", "one_c_exportdocument", "one_c_operationidentity",
                   "one_c_reference", "one_c_sourcebinding"]
    if LITTER_SIZE in plan:
        tables.append("veterinary_tag")
    if DISCOUNTED_MEAT in plan:
        tables.append("inventory_product")
    if SEASONAL_FEED in plan:
        tables += ["feed_inventory_" + name for name in (
            "feedproduct", "feednorm", "feedorder", "feeddocument", "feedversion", "feedmovement",
            "feedaudit", "barnfeeddocument", "barnfeedmovement", "barnfeedperiod",
        )]
    result = {}
    for table in tables:
        row = "to_jsonb(t) - 'imported_litter_size'" if table == "veterinary_tag" else "to_jsonb(t)"
        where = """WHERE t."group" !~ '^(summer|winter)_'""" if table == "feed_inventory_feednorm" else ""
        if table == "inventory_product":
            where = "WHERE t.code <> 'discounted-meat'"
        cursor.execute(f"""
            SELECT count(*), encode(sha256(string_agg(h, ''::bytea ORDER BY h)), 'hex')
            FROM (SELECT sha256(convert_to(({row})::text,'UTF8')) h FROM public.{table} t {where}) rows
        """)
        result[table] = cursor.fetchone()
    return result


def simple(field):
    return (type(field).__module__.startswith("django.db.models.fields")
            and not field.generated and not field.has_db_default())


def safe_operation(op, state, app, created_models):
    if type(op) is migrations.CreateModel:
        return (not {"db_table", "managed", "proxy", "swappable", "permissions",
                     "default_permissions", "required_db_features", "required_db_vendor"}.intersection(op.options)
                and all(simple(field) for _, field in op.fields))
    if type(op) is migrations.AddIndex:
        return type(op.index) is models.Index and bool(op.index.fields) and not op.index.condition
    if type(op) is migrations.AddConstraint:
        # A constraint on a table created in this plan cannot reject pre-existing rows.
        return ((app, op.model_name_lower) in created_models
                and type(op.constraint) in (models.CheckConstraint, models.UniqueConstraint))
    if type(op) is migrations.AddField:
        field = op.field
        if not simple(field) or field.primary_key or field.unique:
            return False
        if field.many_to_many:
            return not field.remote_field.through and not field.db_table
        if field.null:
            return not field.has_default() or field.default is None
        # A trigger writes this table without using the Django model's Python defaults.
        if (app, op.model_name_lower) == ("animals", "animalrejectionhistory"):
            return False
        return (not field.is_relation and field.has_default()
                and type(field.default) in (str, bool, int, float))
    if type(op) is migrations.AlterField:
        old = state.models[app, op.model_name_lower].get_field(op.name)
        new = op.field
        if (not simple(old) or type(new) is not type(old) or old.is_relation or old.primary_key
                or old.unique or old.null and not new.null):
            return False
        # Allow form/display metadata, dropping NOT NULL and widening an existing varchar.
        _, _, args, left = old.deconstruct()
        _, _, other, right = new.deconstruct()
        if (type(old) is models.CharField and old.max_length and new.max_length
                and new.max_length >= old.max_length):
            left.pop("max_length", None)
            right.pop("max_length", None)
        for key in ("null", "verbose_name", "help_text", "blank", "choices", "validators", "editable"):
            left.pop(key, None)
            right.pop(key, None)
        return args == other and left == right
    return False


def check_history(cursor, expected):
    cursor.execute('SELECT app, name FROM public.django_migrations ORDER BY app COLLATE "C", name COLLATE "C"')
    require([list(row) for row in cursor] == expected)


def execute(job):
    apply = job["apply"]
    require(type(apply) is bool and connection.vendor == "postgresql" and connection.features.can_rollback_ddl)
    with transaction.atomic(durable=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout='5s'")
        cursor.execute("SET LOCAL statement_timeout='180s'")
        cursor.execute("SELECT current_user, current_database(), current_setting('transaction_read_only')")
        require(cursor.fetchone() == ("begunici_migrate", "begunici", "off" if apply else "on"))
        if apply:
            cursor.execute("LOCK TABLE public.django_migrations IN EXCLUSIVE MODE")
            cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' "
                           "AND pid<>pg_backend_pid()")
            require(cursor.fetchone() == (0,))
        cursor.execute(job["old_sql"])
        cursor.execute(job["verify"])
        check_history(cursor, job["before"])
        executor = MigrationExecutor(connection)
        loader = executor.loader
        loader.check_consistent_history(connection)
        require(not loader.detect_conflicts() and not loader.replacements)
        require([list(key) for key in sorted(loader.graph.nodes)] == job["after"])
        steps = executor.migration_plan(loader.graph.leaf_nodes())
        plan = [[m.app_label, m.name] for m, backwards in steps if not backwards]
        require(len(plan) == len(steps) and sorted(job["before"] + plan) == job["after"])
        reviewed = set()
        created_models = set()
        if steps:
            state = loader.project_state(nodes=[tuple(pair) for pair in job["before"]])
            for migration, _ in steps:
                app = migration.app_label
                name = app + "." + migration.name
                key = (app, migration.name)
                if (not migration.atomic or app in {"auth", "admin", "contenttypes", "sessions"}
                        or (app == "one_c" and key != INCOMING)
                        or type(migration).apply is not migrations.Migration.apply):
                    return {"blocked": name}
                if key in REVIEWED:
                    if not reviewed_file(migration, job):
                        return {"blocked": name + " (файл или исходная схема отличаются от проверенной версии)"}
                    reviewed.add(key)
                for op in migration.operations:
                    checked_tag = (key == LITTER_SIZE and type(op) is migrations.AddConstraint
                                   and op.model_name_lower == "tag" and type(op.constraint) is models.CheckConstraint
                                   and op.constraint.name == "tag_imported_litter_size_positive")
                    checked_seed = (key in {SEASONAL_FEED, DISCOUNTED_MEAT} and key in reviewed
                                    and type(op) is migrations.RunPython and op.code.__name__ == "seed")
                    if not checked_tag and not checked_seed and not safe_operation(op, state, app, created_models):
                        return {"blocked": name + " " + type(op).__name__}
                    op.state_forwards(app, state)
                    if type(op) is migrations.CreateModel:
                        created_models.add((app, op.name_lower))
        if apply:
            require(plan and plan == job["plan"])
            if reviewed:
                before = protected_rows(cursor, reviewed)
            if SEASONAL_FEED in reviewed:
                cursor.execute("""SELECT count(*) FROM public.feed_inventory_feednorm
                                  WHERE "group" ~ '^(summer|winter)_'""")
                require(cursor.fetchone() == (0,))
            call_command("migrate", interactive=False, verbosity=0)
            check_history(cursor, job["after"])
            cursor.execute(job["new_sql"])
            if job["created"]:
                cursor.execute(job["grant"], [job["created"]])
            cursor.execute(job["verify"])
            if reviewed:
                require(before == protected_rows(cursor, reviewed))
            if DISCOUNTED_MEAT in reviewed:
                cursor.execute("""SELECT count(*) FROM public.inventory_product
                                  WHERE code='discounted-meat' AND name='Мясо (уценка)' AND category='meat'
                                    AND NOT counted AND price_unit='kg' AND parts_per_animal IS NULL""")
                require(cursor.fetchone() == (1,))
            if SEASONAL_FEED in reviewed:
                cursor.execute("""SELECT count(*) FROM public.feed_inventory_feedproduct p
                                  WHERE p.plan_product_id IS NULL AND
                                    (SELECT count(*) FROM public.feed_inventory_feednorm n
                                     WHERE n.product_id=p.id AND n."group" ~ '^(summer|winter)_') <> 12""")
                require(cursor.fetchone() == (0,))
    return {"plan": plan}


if __name__ == "__main__":
    os.environ["DJANGO_SETTINGS_MODULE"] = "begunici.settings"
    django.setup()
    print(json.dumps(execute(json.load(sys.stdin))))

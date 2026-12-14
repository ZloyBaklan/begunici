"""Django worker for farm_windows.update, executed only inside the candidate migrate image."""
import json
import os
import sys

import django
from django.core.management import call_command
from django.db import connection, migrations, models, transaction
from django.db.migrations.executor import MigrationExecutor


def require(condition):
    if not condition:
        raise RuntimeError("Unexpected migration plan or database state.")


def simple(field):
    return (type(field).__module__.startswith("django.db.models.fields")
            and not field.generated and not field.has_db_default())


def safe_operation(op, state, app):
    if type(op) is migrations.CreateModel:
        return (not {"db_table", "managed", "proxy", "swappable", "permissions",
                     "default_permissions", "required_db_features", "required_db_vendor"}.intersection(op.options)
                and all(simple(field) for _, field in op.fields))
    if type(op) is migrations.AddIndex:
        return type(op.index) is models.Index and bool(op.index.fields) and not op.index.condition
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
        if steps:
            state = loader.project_state(nodes=[tuple(pair) for pair in job["before"]])
            for migration, _ in steps:
                app = migration.app_label
                name = app + "." + migration.name
                if (not migration.atomic or app in {"one_c", "auth", "admin", "contenttypes", "sessions"}
                        or type(migration).apply is not migrations.Migration.apply):
                    return {"blocked": name}
                for op in migration.operations:
                    if not safe_operation(op, state, app):
                        return {"blocked": name + " " + type(op).__name__}
                    op.state_forwards(app, state)
        if apply:
            require(plan and plan == job["plan"])
            call_command("migrate", interactive=False, verbosity=0)
            check_history(cursor, job["after"])
            cursor.execute(job["new_sql"])
            if job["created"]:
                cursor.execute(job["grant"], [job["created"]])
            cursor.execute(job["verify"])
    return {"plan": plan}


if __name__ == "__main__":
    os.environ["DJANGO_SETTINGS_MODULE"] = "begunici.settings"
    django.setup()
    print(json.dumps(execute(json.load(sys.stdin))))

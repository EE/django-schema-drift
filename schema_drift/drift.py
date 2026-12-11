"""Compare the database schema with the schema the models would create.

`makemigrations --check` proves the models agree with migration state;
this proves the database does too,
which a `SeparateDatabaseAndState` with mismatched halves, a stray `RunSQL` or a hand fix breaks.
The schema editor builds every model in a scratch schema,
both schemas are flattened into comparable lines as a restore would print them,
and the scratch schemas are rolled back with the transaction.

Index and constraint names are compared only where `Meta` gives them, since migrations drop those by name;
Django finds the rest by their columns, so their names drift harmlessly.
Accepted differences go to `settings.SCHEMA_DRIFT_IGNORE`, spelled as `check_schema_drift` prints them.
"""
import contextlib
import sys
from collections import Counter
from collections.abc import Iterator

from django.apps import apps as installed_apps
from django.apps.registry import Apps
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import DatabaseError, connection, transaction
from django.db.backends.utils import CursorWrapper
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState


REFERENCE_SCHEMA = 'schema_drift_reference'
RESTORED_SCHEMA = 'schema_drift_restored'
# The snapshot locks every table it reads, and a foreign key to a table outside the schema being built locks it.
# Waiting for a lock would queue the application's queries behind the check.
LOCK_TIMEOUT = '2s'
SIGNS = '"-" lines are only in the models, "+" lines only in the database.'


def find_drift(apps: Apps = installed_apps) -> tuple[set[str], set[str]]:
    """Return the schema lines only the models in `apps` have, and those only the database has."""
    models = [model for model in apps.get_models() if model._meta.can_migrate(connection)]
    names = [named.name for model in models for named in [*model._meta.indexes, *model._meta.constraints]]
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        cursor.execute('SELECT current_schema()')
        [(live_schema,)] = cursor.fetchall()
        live = _snapshot(cursor, live_schema, names)

        cursor.execute(f'CREATE SCHEMA {REFERENCE_SCHEMA}')
        with _leading(cursor, REFERENCE_SCHEMA):
            # Collected and run as one batch, which is faster than a round trip per statement.
            with connection.schema_editor(collect_sql=True, atomic=False) as editor:
                editor.create_model(MigrationRecorder.Migration)
                for model in models:
                    editor.create_model(model)
                # A foreign key needs the key it references, which can be a deferred `unique_together`
                # of a model created after it.
                editor.deferred_sql.sort(key=lambda sql: 'FOREIGN KEY' in str(sql))
            cursor.execute('\n'.join(editor.collected_sql))
            reference = _snapshot(cursor, REFERENCE_SCHEMA, names)

        transaction.set_rollback(True)

    ignored = set(getattr(settings, 'SCHEMA_DRIFT_IGNORE', ()))
    return reference - live - ignored, live - reference - ignored


def signed(only_in_models: set[str], only_in_database: set[str]) -> list[str]:
    """Prefix each line with its sign, as `SIGNS` explains.

    Sorted by line, so both sides of a changed column or index sit next to each other.
    """
    lines = [(line, '-') for line in only_in_models] + [(line, '+') for line in only_in_database]
    return [f'{sign} {line}' for line, sign in sorted(lines)]


def find_migration_drift() -> Iterator[str]:
    """Apply every migration to an empty database, comparing it after each with the migration state.

    Yields `<opener> -> <closer> <signed line>`:
    a database with `opener` applied and `closer` not differs from its migration state by that line.
    `end` as the closer means no migration closes it.
    """
    executor = MigrationExecutor(connection)
    if connection.introspection.table_names():
        raise RuntimeError('find_migration_drift migrates the database, so it needs an empty one.')
    state = ProjectState(real_apps=executor.loader.unmigrated_apps)
    opened: dict[str, str] = {}
    for migration, _ in executor.migration_plan(executor.loader.graph.leaf_nodes(), clean_start=True):
        # Data migrations print progress; stdout is for the drift.
        with contextlib.redirect_stdout(sys.stderr):
            state = executor.apply_migration(state, migration)
        name = f'{migration.app_label}.{migration.name}'
        try:
            only_in_state, only_in_database = find_drift(state.apps)
        except (FieldDoesNotExist, DatabaseError) as error:
            yield f'{name} cannot be built: {str(error).splitlines()[0]}'
            continue
        drift = signed(only_in_state, only_in_database)
        for line in [line for line in opened if line not in drift]:
            yield f'{opened.pop(line)} -> {name} {line}'
        for line in drift:
            opened.setdefault(line, name)
    for line, opener in opened.items():
        yield f'{opener} -> end {line}'


def _snapshot(cursor: CursorWrapper, schema: str, names: list[str]) -> set[str]:
    """Flatten a schema into one line per table, column, constraint and index, as Postgres renders them.

    `pg_upgrade` and restores rebuild a schema from its printed definitions,
    and Postgres prints some rebuilt expressions differently, `kind IN ('a', 'b')` among them.
    A second rebuild prints them as the first did, so the lines come from a rebuilt copy.
    Only the index and constraint names in `names` are spelled out; a repeated line gets `(copy n)`.
    """
    with _leading(cursor, RESTORED_SCHEMA):
        definitions = [definition for _, definition in _dump(cursor, schema, names) if definition]
        # One batch, which is faster than a round trip per statement.
        cursor.execute(';\n'.join([f'CREATE SCHEMA {RESTORED_SCHEMA}', *definitions]))
        lines = Counter(line for line, _ in _dump(cursor, RESTORED_SCHEMA, names))
        cursor.execute(f'DROP SCHEMA {RESTORED_SCHEMA} CASCADE')
    return {f'{line} (copy {n})' if n > 1 else line for line, count in lines.items() for n in range(1, count + 1)}


def _dump(cursor: CursorWrapper, schema: str, names: list[str]) -> list[tuple[str, str | None]]:
    """Each table, column, constraint and index of `schema`, as a line and as the statement rebuilding it.

    The statements rebuild it in `RESTORED_SCHEMA`, each after what it references; a column is part of its table's.
    """
    cursor.execute(
        """
        WITH tables AS (
            SELECT c.oid, c.relname, format('%%I.%%I', %(restored)s, c.relname) AS copy
            FROM pg_class c
            WHERE c.relnamespace = %(schema)s::regnamespace AND c.relkind IN ('r', 'p')
        ), columns AS (
            SELECT a.attrelid AS oid, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod)
                || CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END
                || CASE a.attidentity WHEN 'a' THEN ' GENERATED ALWAYS AS IDENTITY'
                                      WHEN 'd' THEN ' GENERATED BY DEFAULT AS IDENTITY' ELSE '' END
                || CASE a.attgenerated
                    WHEN '' THEN coalesce(' DEFAULT ' || pg_get_expr(d.adbin, d.adrelid), '')
                    WHEN 's' THEN ' GENERATED ALWAYS AS (' || pg_get_expr(d.adbin, d.adrelid) || ') STORED'
                    ELSE ' GENERATED ALWAYS AS (' || pg_get_expr(d.adbin, d.adrelid) || ') VIRTUAL' END
                AS definition
            FROM pg_attribute a
            JOIN tables t ON t.oid = a.attrelid
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE a.attnum > 0 AND NOT a.attisdropped
        )
        SELECT 'table ' || t.relname,
            format('CREATE TABLE %%s (%%s)', t.copy, (
                SELECT string_agg(quote_ident(attname) || ' ' || definition, ', ' ORDER BY attnum)
                FROM columns WHERE columns.oid = t.oid
            )),
            0 AS step
        FROM tables t

        UNION ALL
        SELECT 'column ' || t.relname || '.' || attname || ' ' || definition, NULL, 0
        FROM columns JOIN tables t USING (oid)

        UNION ALL
        SELECT 'constraint ' || t.relname
            || CASE WHEN con.conname = ANY(%(names)s) THEN '.' || con.conname ELSE '' END
            || ' ' || pg_get_constraintdef(con.oid),
            format('ALTER TABLE %%s ADD CONSTRAINT %%I %%s', t.copy, con.conname, pg_get_constraintdef(con.oid)),
            CASE con.contype WHEN 'f' THEN 2 ELSE 1 END
        FROM pg_constraint con
        JOIN tables t ON t.oid = con.conrelid
        -- NOT NULL is a column property above; Postgres 18 also lists it as a constraint.
        WHERE con.contype <> 'n'

        UNION ALL
        SELECT 'index ' || t.relname
            || CASE WHEN ic.relname = ANY(%(names)s) THEN '.' || ic.relname ELSE '' END
            || ' ' || ix.uniq || ix.method,
            format('CREATE %%sINDEX %%I ON %%s %%s', ix.uniq, ic.relname, t.copy, ix.method),
            1
        FROM pg_index i
        JOIN tables t ON t.oid = i.indrelid
        JOIN pg_class ic ON ic.oid = i.indexrelid
        -- Its name and table are on the line only as `names` asks, so it is printed from `USING` on.
        CROSS JOIN LATERAL (
            SELECT CASE WHEN i.indisunique THEN 'UNIQUE ' ELSE '' END AS uniq,
                substring(pg_get_indexdef(i.indexrelid) FROM 'USING .*') AS method
        ) ix
        -- An index backing a primary key, unique or exclusion constraint is that constraint.
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_constraint con
            WHERE con.conindid = i.indexrelid AND con.conrelid = i.indrelid AND con.contype IN ('p', 'u', 'x')
        )

        ORDER BY step
        """,
        {'schema': schema, 'names': names, 'restored': RESTORED_SCHEMA},
    )
    return [(line, definition) for line, definition, _ in cursor.fetchall()]


@contextlib.contextmanager
def _leading(cursor: CursorWrapper, schema: str) -> Iterator[None]:
    """Put `schema` first on the search path while the block runs.

    Postgres prints a schema's own objects unqualified only while it leads the search path,
    and an unqualified name in a statement goes to the first schema that has it.
    The rest of the path stays for the extension types and operator classes it holds.
    """
    cursor.execute("SELECT current_setting('search_path')")
    [(path,)] = cursor.fetchall()
    cursor.execute("SELECT set_config('search_path', %s, true)", [f'{schema}, {path}'])
    yield
    # Not in a `finally`: after an error the transaction takes no statements, and its rollback restores the path.
    cursor.execute("SELECT set_config('search_path', %s, true)", [path])


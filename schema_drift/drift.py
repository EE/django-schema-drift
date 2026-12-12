"""Compare the database schema with the schema the models would create.

`makemigrations --check` proves the models agree with migration state;
this proves the database does too,
which a `SeparateDatabaseAndState` with mismatched halves, a stray `RunSQL` or a hand fix breaks.
The schema editor builds every model in a scratch schema,
both schemas are flattened into comparable lines as a restore would print them,
and the scratch schemas are rolled back with the transaction.

Index and constraint names are compared only where `Meta` gives them, since migrations drop those by name;
Django finds the rest by their columns, so their names drift harmlessly.
Everything else in the schema, which Django does not create, gets a line too,
and `settings.SCHEMA_DRIFT_EXPECT` lists the ones the database must have.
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

# An object's catalog and its oid there.
Address = tuple[str, int]


def find_drift(apps: Apps = installed_apps) -> tuple[set[str], set[str]]:
    """Return the schema lines only the models in `apps` and `SCHEMA_DRIFT_EXPECT` have,
    and those only the database has.
    """
    models, database = _snapshots(apps, beyond_django=True)
    return _differences(models | set(getattr(settings, 'SCHEMA_DRIFT_EXPECT', ())), database)


def _snapshots(apps: Apps, *, beyond_django: bool) -> tuple[set[str], set[str]]:
    """Snapshot the schema the models in `apps` create, and the database's, as `_snapshot` does."""
    models = [model for model in apps.get_models() if model._meta.can_migrate(connection)]
    names = [named.name for model in models for named in [*model._meta.indexes, *model._meta.constraints]]
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        cursor.execute('SELECT current_schema()')
        [(live_schema,)] = cursor.fetchall()
        live = _snapshot(cursor, live_schema, names, beyond_django=beyond_django)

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
            reference = _snapshot(cursor, REFERENCE_SCHEMA, names, beyond_django=beyond_django)

        transaction.set_rollback(True)
    return reference, live


def _differences(models: set[str], database: set[str]) -> tuple[set[str], set[str]]:
    """Return the lines only `models` have, and those only `database` has, less `SCHEMA_DRIFT_IGNORE`."""
    ignored = set(getattr(settings, 'SCHEMA_DRIFT_IGNORE', ()))
    return models - database - ignored, database - models - ignored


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
            # Migration state describes only what Django creates.
            only_in_state, only_in_database = _differences(*_snapshots(state.apps, beyond_django=False))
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


def _snapshot(cursor: CursorWrapper, schema: str, names: list[str], *, beyond_django: bool) -> set[str]:
    """Flatten a schema into one line per table, column, constraint and index, as Postgres renders them.

    `pg_upgrade` and restores rebuild a schema from its printed definitions,
    and Postgres prints some rebuilt expressions differently, `kind IN ('a', 'b')` among them.
    A second rebuild prints them as the first did, so the lines come from a rebuilt copy.
    Only the index and constraint names in `names` are spelled out; a repeated line gets `(copy n)`.
    With `beyond_django`, every other object of the schema gets a line too, as `_beyond_django` prints it.
    """
    dump = _dump(cursor, schema, names)
    with _leading(cursor, RESTORED_SCHEMA):
        # One batch, which is faster than a round trip per statement.
        cursor.execute(';\n'.join([f'CREATE SCHEMA {RESTORED_SCHEMA}', *[sql for _, sql, _ in dump if sql]]))
        lines = Counter(line for line, _, _ in _dump(cursor, RESTORED_SCHEMA, names))
        cursor.execute(f'DROP SCHEMA {RESTORED_SCHEMA} CASCADE')
    snapshot = {f'{line} (copy {n})' if n > 1 else line for line, count in lines.items() for n in range(1, count + 1)}
    if beyond_django:
        snapshot |= _beyond_django(cursor, schema, dumped={address for _, _, address in dump if address})
    return snapshot


def _dump(cursor: CursorWrapper, schema: str, names: list[str]) -> list[tuple[str, str | None, Address | None]]:
    """Each table, column, constraint and index of `schema`, as a line, the statement rebuilding it and its address.

    The statements rebuild it in `RESTORED_SCHEMA`, each after what it references; a column is part of its table's.
    The address, its catalog and its oid there, tells `_beyond_django` what these lines print; a column has none.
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
            0 AS step, 'pg_class'::regclass AS classid, t.oid AS objid
        FROM tables t

        UNION ALL
        SELECT 'column ' || t.relname || '.' || attname || ' ' || definition, NULL, 0, NULL, NULL
        FROM columns JOIN tables t USING (oid)

        UNION ALL
        SELECT 'constraint ' || t.relname
            || CASE WHEN con.conname = ANY(%(names)s) THEN '.' || con.conname ELSE '' END
            || ' ' || pg_get_constraintdef(con.oid),
            format('ALTER TABLE %%s ADD CONSTRAINT %%I %%s', t.copy, con.conname, pg_get_constraintdef(con.oid)),
            CASE con.contype WHEN 'f' THEN 2 ELSE 1 END,
            'pg_constraint'::regclass, con.oid
        FROM pg_constraint con
        JOIN tables t ON t.oid = con.conrelid
        -- NOT NULL is a column property above; Postgres 18 also lists it as a constraint.
        -- A constraint trigger is a trigger, printed with the triggers.
        WHERE con.contype NOT IN ('n', 't')

        UNION ALL
        SELECT 'index ' || t.relname
            || CASE WHEN ic.relname = ANY(%(names)s) THEN '.' || ic.relname ELSE '' END
            || ' ' || ix.uniq || ix.method,
            format('CREATE %%sINDEX %%I ON %%s %%s', ix.uniq, ic.relname, t.copy, ix.method),
            1, 'pg_class'::regclass, ic.oid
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
    return [
        (line, definition, (classid, objid) if objid else None)
        for line, definition, _, classid, objid in cursor.fetchall()
    ]


def _beyond_django(cursor: CursorWrapper, schema: str, dumped: set[Address]) -> set[str]:
    """A line for each object of `schema` but those `dumped`, and for each row level security switch.

    Django creates none of these, so they are compared with `SCHEMA_DRIFT_EXPECT`.
    Triggers, policies, views and functions are printed in full, a function's body, kept as written, as its md5.
    Any other object, of whatever kind, is named with its definition left out, so nothing in the schema goes unseen.
    Objects an extension installed belong to the extension, and parts of an object to that object.
    The lines are read as found, not rebuilt as `_snapshot` rebuilds tables:
    after `pg_upgrade`, an expression in a view, policy or trigger can come back spelled differently.
    """
    cursor.execute(
        r"""
        WITH own AS (
            -- The schema's objects, less those an extension installed.
            SELECT d.classid, d.objid
            FROM pg_depend d
            WHERE d.refclassid = 'pg_namespace'::regclass AND d.refobjid = %(schema)s::regnamespace
                AND NOT EXISTS (
                    SELECT FROM pg_depend e WHERE (e.classid, e.objid, e.deptype) = (d.classid, d.objid, 'e')
                )
        ), found AS (
            SELECT classid, objid FROM own
            UNION
            -- What hangs on them: triggers, policies, rules, constraints, indexes.
            SELECT d.classid, d.objid
            FROM pg_depend d JOIN own o ON (d.refclassid, d.refobjid) = (o.classid, o.objid)
            WHERE d.deptype = 'a'
        ), members AS (
            SELECT * FROM found f
            -- Part of another object: a table's row type, a view's query, an identity sequence.
            WHERE NOT EXISTS (SELECT FROM pg_depend p WHERE (p.classid, p.objid, p.deptype) = (f.classid, f.objid, 'i'))
                -- Part of a column, and printed on its line: its default, its NOT NULL, the sequence it owns.
                AND NOT EXISTS (
                    SELECT FROM pg_depend p
                    LEFT JOIN pg_constraint c ON p.classid = 'pg_constraint'::regclass AND c.oid = p.objid
                    LEFT JOIN pg_class s ON p.classid = 'pg_class'::regclass AND s.oid = p.objid
                    WHERE (p.classid, p.objid, p.deptype) = (f.classid, f.objid, 'a') AND p.refobjsubid <> 0
                        AND (p.classid = 'pg_attrdef'::regclass OR c.contype = 'n' OR s.relkind = 'S')
                )
        )
        SELECT m.classid::regclass, m.objid, regexp_replace(definition.line, '\s*\n\s*', ' ', 'g'),
            pg_describe_object(m.classid, m.objid, 0)
        FROM members m
        LEFT JOIN LATERAL (
            SELECT 'trigger ' || substring(pg_get_triggerdef(oid, true) FROM '^CREATE (?:CONSTRAINT )?TRIGGER (.*)$')
            FROM pg_trigger
            WHERE m.classid = 'pg_trigger'::regclass AND oid = m.objid

            UNION ALL
            SELECT format('policy %%s.%%s %%s FOR %%s TO %%s', v.tablename, v.policyname, v.permissive, v.cmd,
                    array_to_string(v.roles, ', '))
                || coalesce(' USING (' || v.qual || ')', '') || coalesce(' WITH CHECK (' || v.with_check || ')', '')
            FROM pg_policy p
            JOIN pg_class t ON t.oid = p.polrelid
            JOIN pg_policies v ON (v.schemaname, v.tablename, v.policyname) = (%(schema)s, t.relname, p.polname)
            WHERE m.classid = 'pg_policy'::regclass AND p.oid = m.objid

            UNION ALL
            -- The first line names the function with its schema, which the line names without.
            SELECT CASE prokind WHEN 'p' THEN 'procedure ' ELSE 'function ' END || oid::regprocedure
                || ' md5 ' || md5(regexp_replace(pg_get_functiondef(oid), '^[^\n]*', ''))
            FROM pg_proc
            -- An aggregate has no definition Postgres prints.
            WHERE m.classid = 'pg_proc'::regclass AND oid = m.objid AND prokind <> 'a'

            UNION ALL
            SELECT CASE relkind WHEN 'v' THEN 'view ' ELSE 'materialized view ' END
                || relname || ' ' || btrim(pg_get_viewdef(oid), ' ;')
            FROM pg_class
            WHERE m.classid = 'pg_class'::regclass AND oid = m.objid AND relkind IN ('v', 'm')
        ) definition (line) ON true

        UNION ALL
        SELECT NULL, NULL, format('table %%s %%s ROW LEVEL SECURITY', relname, switch), NULL
        FROM pg_class
        CROSS JOIN LATERAL (VALUES ('ENABLE', relrowsecurity), ('FORCE', relforcerowsecurity)) s (switch, flipped)
        WHERE relnamespace = %(schema)s::regnamespace AND flipped
        """,
        {'schema': schema},
    )
    return {
        line or f'{description} (definition not compared)'
        for classid, objid, line, description in cursor.fetchall()
        if (classid, objid) not in dumped
    }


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


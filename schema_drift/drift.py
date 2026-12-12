"""Compare the database schema with the schema its migrations create.

`makemigrations --check` proves the models agree with migration state;
this proves the database does too,
which a `SeparateDatabaseAndState` with mismatched halves, a stray `RunSQL` or a hand fix breaks.
The reference is the state of the migrations the database has applied, which `migrate` built it from,
not the installed models:
they differ where the autodetector does not look, `contrib.auth`'s many-to-many ids among them,
and by what migrations not yet applied will do.
The schema editor builds every model of that state in a scratch schema,
both schemas are flattened into comparable lines as a restore would print them,
and the scratch schemas are rolled back with the transaction.

Every object in a schema gets a line, so nothing there goes unseen.
Index and constraint names are compared only where `Meta` gives them, since migrations drop those by name;
Django finds the rest by their columns, so their names drift harmlessly.
`settings.SCHEMA_DRIFT_EXPECT` lists the lines the database has beyond the models, from `RunSQL` or by hand,
and `settings.SCHEMA_DRIFT_IGNORE` the differences accepted, both spelled as `check_schema_drift` prints them.
"""
import contextlib
import sys
from collections import Counter
from collections.abc import Iterator

from django.apps.registry import Apps
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import DatabaseError, connection, transaction
from django.db.backends.utils import CursorWrapper
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState


REFERENCE_SCHEMA = 'schema_drift_reference'
RESTORED_SCHEMA = 'schema_drift_restored'
# The snapshot locks every table it reads, and a foreign key to a table outside the schema being built locks it.
# Waiting for a lock would queue the application's queries behind the check.
LOCK_TIMEOUT = '2s'
SIGNS = '"-" lines are missing from the database, "+" lines are only in it.'


def find_drift() -> tuple[set[str], set[str]]:
    """Return the lines the database lacks, and those only it has,
    against the schema the migrations it has applied create.

    This is the comparison `find_migration_drift` makes after every migration, made on the database at hand.
    """
    loader = MigrationLoader(connection)
    # `django_migrations` also lists migrations since deleted or replaced by a squash, which the graph lacks.
    applied = [key for key in loader.applied_migrations if key in loader.graph.nodes]
    return _drift(loader.project_state(applied).apps, final=len(applied) == len(loader.graph.nodes))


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
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes(), clean_start=True)
    for migration, _ in plan:
        # Data migrations print progress; stdout is for the drift.
        with contextlib.redirect_stdout(sys.stderr):
            state = executor.apply_migration(state, migration)
        name = f'{migration.app_label}.{migration.name}'
        try:
            drift = signed(*_drift(state.apps, final=migration is plan[-1][0]))
        except (FieldDoesNotExist, DatabaseError) as error:
            yield f'{name} cannot be built: {str(error).splitlines()[0]}'
            continue
        for line in [line for line in opened if line not in drift]:
            yield f'{opened.pop(line)} -> {name} {line}'
        for line in drift:
            opened.setdefault(line, name)
    for line, opener in opened.items():
        yield f'{opener} -> end {line}'


def _setting(name: str) -> set[str]:
    return set(getattr(settings, name, ()))


def _drift(apps: Apps, final: bool) -> tuple[set[str], set[str]]:
    """Return the lines the database lacks, and those only it has, against the schema the models in `apps` create.

    `SCHEMA_DRIFT_EXPECT` describes the database at the end of its history:
    a `final` one must have its lines, one partway through may have them or not.
    """
    models, database = _snapshots(apps)
    expected, ignored = _setting('SCHEMA_DRIFT_EXPECT'), _setting('SCHEMA_DRIFT_IGNORE')
    if final:
        models |= expected
    else:
        ignored |= expected
    return models - database - ignored, database - models - ignored


def _snapshots(apps: Apps) -> tuple[set[str], set[str]]:
    """Snapshot the schema the models in `apps` create, and the database's."""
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
    return reference, live


def _snapshot(cursor: CursorWrapper, schema: str, names: list[str]) -> set[str]:
    """Flatten a schema into one line per object and column, as a restore would print them.

    `pg_upgrade` and restores rebuild a schema from its printed definitions,
    and Postgres prints some rebuilt expressions differently, `kind IN ('a', 'b')` among them.
    A second rebuild prints them as the first did,
    so the lines come from a copy rebuilt with `_dump`'s statements, and only what has none is read as found.
    The statements name objects unqualified, so they go to the copy, which leads the search path.
    Only the index and constraint names in `names` are spelled out; a repeated line gets `(copy n)`.
    """
    with _leading(cursor, schema), _leading(cursor, RESTORED_SCHEMA):
        found = _dump(cursor, schema, names)
        # One batch, which is faster than a round trip per statement.
        cursor.execute(';\n'.join([f'CREATE SCHEMA {RESTORED_SCHEMA}', *[sql for _, sql, _ in found if sql]]))
        lines = Counter(line for line, _, _ in _dump(cursor, RESTORED_SCHEMA, names))
        lines.update(line for line, _, rebuilt in found if not rebuilt)
        cursor.execute(f'DROP SCHEMA {RESTORED_SCHEMA} CASCADE')
    return {f'{line} (copy {n})' if n > 1 else line for line, count in lines.items() for n in range(1, count + 1)}


def _dump(cursor: CursorWrapper, schema: str, names: list[str]) -> list[tuple[str, str | None, bool]]:
    """Each object of `schema` as a line, the statement rebuilding it, and whether a rebuild prints it.

    The objects are those `pg_depend` ties to the schema and what goes away with them,
    less what is part of another object or belongs to an extension.
    Tables, columns, constraints, indexes, views, triggers and policies are printed and rebuilt,
    each statement after what it references; a column is part of its table's.
    A function is printed as found: Postgres keeps it as written, so a restore has nothing to respell.
    Any other object is named, so that nothing in the schema goes unseen.
    """
    cursor.execute(
        r"""
        WITH own AS (
            -- An extension's objects are the extension's.
            SELECT d.classid, d.objid
            FROM pg_depend d
            WHERE (d.refclassid, d.refobjid) = ('pg_namespace'::regclass, %(schema)s::regnamespace)
                AND NOT EXISTS (
                    SELECT FROM pg_depend e WHERE (e.classid, e.objid, e.deptype) = (d.classid, d.objid, 'e')
                )
        ), objects AS (
            SELECT * FROM (
                SELECT classid, objid FROM own
                UNION
                SELECT d.classid, d.objid
                FROM pg_depend d JOIN own o ON (d.refclassid, d.refobjid) = (o.classid, o.objid)
                WHERE d.deptype = 'a'
            ) o
            -- A part Postgres marks internal: a table's row type, a view's query, an identity sequence,
            -- a constraint's index and triggers, a constraint trigger's constraint.
            WHERE NOT EXISTS (SELECT FROM pg_depend p WHERE (p.classid, p.objid, p.deptype) = (o.classid, o.objid, 'i'))
                -- A column's default, NOT NULL and sequence are on its line, as `CREATE TABLE` gives them.
                AND NOT EXISTS (
                    SELECT FROM pg_depend p
                    LEFT JOIN pg_constraint c ON p.classid = 'pg_constraint'::regclass AND c.oid = p.objid
                    LEFT JOIN pg_class s ON p.classid = 'pg_class'::regclass AND s.oid = p.objid
                    WHERE (p.classid, p.objid, p.deptype) = (o.classid, o.objid, 'a') AND p.refobjsubid <> 0
                        AND (p.classid = 'pg_attrdef'::regclass OR c.contype = 'n' OR s.relkind = 'S')
                )
        ), relations AS (
            SELECT c.oid, c.relname, c.relkind, c.relrowsecurity, c.relforcerowsecurity
            FROM objects o JOIN pg_class c ON (o.classid, o.objid) = ('pg_class'::regclass, c.oid)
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
            JOIN relations t ON t.oid = a.attrelid AND t.relkind IN ('r', 'p')
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE a.attnum > 0 AND NOT a.attisdropped
        ), printed AS (
            -- `step` orders the statements: tables, views, what hangs on one table,
            -- then foreign keys, triggers and policies, which reach other objects. NULL: not rebuilt.
            SELECT 'pg_class'::regclass AS classid, t.oid AS objid, 'table ' || t.relname AS line,
                format('CREATE TABLE %%I (%%s)', t.relname, (
                    SELECT string_agg(quote_ident(attname) || ' ' || definition, ', ' ORDER BY attnum)
                    FROM columns WHERE columns.oid = t.oid
                )) AS statement,
                0 AS step
            FROM relations t
            WHERE t.relkind IN ('r', 'p')

            UNION ALL
            SELECT 'pg_class'::regclass, t.oid, 'column ' || t.relname || '.' || attname || ' ' || definition, NULL, 0
            FROM columns JOIN relations t USING (oid)

            UNION ALL
            SELECT 'pg_class'::regclass, t.oid, format('table %%s %%s ROW LEVEL SECURITY', t.relname, switch),
                format('ALTER TABLE %%I %%s ROW LEVEL SECURITY', t.relname, switch), 2
            FROM relations t
            CROSS JOIN LATERAL (
                VALUES ('ENABLE', t.relrowsecurity), ('FORCE', t.relforcerowsecurity)
            ) s (switch, flipped)
            WHERE flipped

            UNION ALL
            SELECT 'pg_class'::regclass, v.oid, lower(v.kind) || ' ' || v.relname || ' ' || v.query,
                format('CREATE %%s %%I AS %%s', v.kind, v.relname, v.query)
                    || CASE v.relkind WHEN 'm' THEN ' WITH NO DATA' ELSE '' END,
                1
            FROM (
                SELECT oid, relname, relkind, CASE relkind WHEN 'v' THEN 'VIEW' ELSE 'MATERIALIZED VIEW' END AS kind,
                    btrim(pg_get_viewdef(oid), ' ;') AS query
                FROM relations WHERE relkind IN ('v', 'm')
            ) v

            UNION ALL
            SELECT 'pg_constraint'::regclass, con.oid, 'constraint ' || t.relname
                || CASE WHEN con.conname = ANY(%(names)s) THEN '.' || con.conname ELSE '' END || ' ' || def,
                format('ALTER TABLE %%I ADD CONSTRAINT %%I %%s', t.relname, con.conname, def),
                CASE con.contype WHEN 'f' THEN 3 ELSE 2 END
            FROM objects o
            JOIN pg_constraint con ON (o.classid, o.objid) = ('pg_constraint'::regclass, con.oid)
            JOIN relations t ON t.oid = con.conrelid
            CROSS JOIN LATERAL pg_get_constraintdef(con.oid) def

            UNION ALL
            SELECT 'pg_class'::regclass, ic.oid, 'index ' || t.relname
                || CASE WHEN ic.relname = ANY(%(names)s) THEN '.' || ic.relname ELSE '' END
                || ' ' || ix.uniq || ix.method,
                format('CREATE %%sINDEX %%I ON %%I %%s', ix.uniq, ic.relname, t.relname, ix.method),
                2
            FROM objects o
            JOIN pg_class ic ON (o.classid, o.objid) = ('pg_class'::regclass, ic.oid)
            JOIN pg_index i ON i.indexrelid = ic.oid
            JOIN relations t ON t.oid = i.indrelid
            -- Its name and table are on the line only as `names` asks, so it is printed from `USING` on.
            CROSS JOIN LATERAL (
                SELECT CASE WHEN i.indisunique THEN 'UNIQUE ' ELSE '' END,
                    substring(pg_get_indexdef(i.indexrelid) FROM 'USING .*')
            ) ix (uniq, method)

            UNION ALL
            SELECT 'pg_trigger'::regclass, tg.oid,
                'trigger ' || substring(def FROM '^CREATE (?:CONSTRAINT )?TRIGGER (.*)$'), def, 3
            FROM objects o
            JOIN pg_trigger tg ON (o.classid, o.objid) = ('pg_trigger'::regclass, tg.oid)
            CROSS JOIN LATERAL pg_get_triggerdef(tg.oid, true) def

            UNION ALL
            SELECT 'pg_policy'::regclass, po.oid, format('policy %%s.%%s %%s', t.relname, po.polname, def),
                format('CREATE POLICY %%I ON %%I %%s', po.polname, t.relname, def), 3
            FROM objects o
            JOIN pg_policy po ON (o.classid, o.objid) = ('pg_policy'::regclass, po.oid)
            JOIN relations t ON t.oid = po.polrelid
            JOIN pg_policies v ON (v.schemaname, v.tablename, v.policyname) = (%(schema)s, t.relname, po.polname)
            CROSS JOIN LATERAL (
                SELECT format('AS %%s FOR %%s TO %%s', v.permissive, v.cmd,
                        (SELECT string_agg(quote_ident(role), ', ') FROM unnest(v.roles) role))
                    || coalesce(' USING (' || v.qual || ')', '') || coalesce(' WITH CHECK (' || v.with_check || ')', '')
            ) d (def)

            UNION ALL
            -- A body is code, often many lines, so the line carries its md5;
            -- the definition's first line, which names the function with its schema, is left out.
            SELECT 'pg_proc'::regclass, p.oid, CASE p.prokind WHEN 'p' THEN 'procedure ' ELSE 'function ' END
                || p.oid::regprocedure || ' md5 ' || md5(regexp_replace(pg_get_functiondef(p.oid), '^[^\n]*', '')),
                NULL, NULL
            FROM objects o
            JOIN pg_proc p ON (o.classid, o.objid) = ('pg_proc'::regclass, p.oid)
            -- An aggregate has no definition Postgres prints.
            WHERE p.prokind <> 'a'
        )
        SELECT regexp_replace(line, '\s*\n\s*', ' ', 'g'), statement, step, objid
        FROM printed

        UNION ALL
        SELECT pg_describe_object(classid, objid, 0) || ' (definition not compared)', NULL, NULL, objid
        FROM objects o
        WHERE NOT EXISTS (SELECT FROM printed p WHERE (p.classid, p.objid) = (o.classid, o.objid))

        -- Views in creation order, which mostly puts each after those it references.
        ORDER BY step, objid
        """,
        {'schema': schema, 'names': names},
    )
    return [(line, statement, step is not None) for line, statement, step, _ in cursor.fetchall()]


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


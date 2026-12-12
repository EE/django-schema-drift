import pytest
from django.core.management import call_command
from django.db import OperationalError, connection, connections

from schema_drift import drift
from schema_drift.drift import find_drift, find_migration_drift


@pytest.mark.django_db
def test_migrated_database_matches_its_migrations():
    """`contrib.auth`'s many-to-many tables have the id `migrate` gives them, not the one its models do."""
    assert find_drift() == (set(), set())


@pytest.mark.django_db
def test_a_database_partway_matches_the_migrations_it_has_applied(empty_schema):
    """It lacks the tables 0005 creates and what `SCHEMA_DRIFT_EXPECT` lists from 0007, as it should."""
    call_command('migrate', 'testapp', '0004', verbosity=0)

    assert find_drift() == (set(), set())


@pytest.mark.django_db
def test_reports_a_column_changed_outside_migrations():
    with connection.cursor() as cursor:
        cursor.execute('ALTER TABLE testapp_author ALTER COLUMN name TYPE text')

    assert find_drift() == (
        {'column testapp_author.name character varying(100) NOT NULL'},
        {'column testapp_author.name text NOT NULL'},
    )


@pytest.mark.django_db
def test_reports_a_renamed_index_or_constraint_only_if_migrations_name_it():
    """Migrations drop `Meta` indexes and constraints by name, and find the rest by their columns."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'testapp_book'")
        for (name,) in cursor.fetchall():
            cursor.execute(f'ALTER INDEX {name} RENAME TO {name}_by_hand')

    assert find_drift() == (
        {
            'constraint testapp_book.book_author_isbn_uniq UNIQUE (author_id, isbn)',
            'index testapp_book.book_isbn_idx USING btree (isbn)',
        },
        {
            'constraint testapp_book UNIQUE (author_id, isbn)',
            'index testapp_book USING btree (isbn)',
        },
    )


@pytest.mark.django_db
def test_reports_a_duplicate_index():
    with connection.cursor() as cursor:
        cursor.execute('CREATE INDEX ON testapp_book (author_id)')

    assert find_drift() == (set(), {'index testapp_book USING btree (author_id) (copy 2)'})


@pytest.mark.django_db
def test_reports_an_expected_object_gone_or_changed():
    """`SCHEMA_DRIFT_EXPECT` lists what testapp's 0007 creates beyond the models."""
    with connection.cursor() as cursor:
        cursor.execute('DROP POLICY book_tenant ON testapp_book')
        cursor.execute(
            'CREATE OR REPLACE FUNCTION book_touch() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RETURN NEW; END$$'
        )

    assert find_drift() == (
        {
            'function book_touch() md5 bdd55ed444d0bec450ffb793379d6858',
            "policy testapp_book.book_tenant AS PERMISSIVE FOR ALL TO public "
            "USING ((author_id = (current_setting('app.author'::text))::bigint))",
        },
        {'function book_touch() md5 9ffec8b27753b54f0b5ef46c055ebddc'},
    )


@pytest.mark.django_db
def test_gives_every_object_one_line():
    """Objects without a printer are named; an extension's objects and a column's sequence are not their own."""
    with connection.cursor() as cursor:
        cursor.execute("""
            CREATE EXTENSION pg_trgm;
            CREATE TYPE mood AS ENUM ('happy');
            CREATE TABLE counter (id serial);
            CREATE RULE book_keep AS ON DELETE TO testapp_book DO INSTEAD NOTHING;
            CREATE MATERIALIZED VIEW author_count AS SELECT count(*) AS authors FROM testapp_author;
            CREATE INDEX ON author_count (authors);
            CREATE CONSTRAINT TRIGGER book_check AFTER INSERT ON testapp_book
                FOR EACH ROW EXECUTE FUNCTION book_touch();
        """)

    assert find_drift() == (set(), {
        'extension pg_trgm (definition not compared)',
        'type mood (definition not compared)',
        'table counter',
        "column counter.id integer NOT NULL DEFAULT nextval('counter_id_seq'::regclass)",
        'rule book_keep on table testapp_book (definition not compared)',
        'materialized view author_count SELECT count(*) AS authors FROM testapp_author',
        'index author_count USING btree (authors)',
        'trigger book_check AFTER INSERT ON testapp_book NOT DEFERRABLE INITIALLY IMMEDIATE '
        'FOR EACH ROW EXECUTE FUNCTION book_touch()',
    })


@pytest.mark.django_db
@pytest.mark.parametrize('objects', [
    'CREATE TABLE t (kind varchar(1) CHECK ({kind_in}))',
    'CREATE TABLE t (kind varchar(1)); CREATE INDEX ON t (kind) WHERE {kind_in}',
    'CREATE TABLE t (kind varchar(1), valid boolean GENERATED ALWAYS AS ({kind_in}) STORED)',
    'CREATE TABLE t (kind varchar(1)); CREATE VIEW v AS SELECT * FROM t WHERE {kind_in}',
    'CREATE TABLE t (kind varchar(1)); CREATE POLICY p ON t USING ({kind_in})',
])
def test_matches_an_upgraded_database_whose_expressions_postgres_respelled(objects):
    with connection.cursor() as cursor:
        for schema, kind_in in [
            ('migrated', "kind IN ('a', 'b')"),
            # How Postgres prints the line above after a restore.
            ('upgraded', "(kind)::text = ANY (ARRAY[('a'::character varying)::text, ('b'::character varying)::text])"),
        ]:
            cursor.execute(f'CREATE SCHEMA {schema}')
            cursor.execute(f'SET LOCAL search_path TO {schema}')
            cursor.execute(objects.format(kind_in=kind_in))

        assert drift._snapshot(cursor, 'migrated', []) == drift._snapshot(cursor, 'upgraded', [])


@pytest.mark.django_db
def test_reports_drift_a_later_migration_hides(empty_schema):
    """The final schema is right, but a database stopped after 0002 or 0005 is not.

    0005 has only built-in operations.
    """
    assert list(find_migration_drift()) == [
        'testapp.0002_book_isbn_too_short -> testapp.0003_book_isbn_repair '
        '+ column testapp_book.isbn character varying(10) NOT NULL',
        'testapp.0002_book_isbn_too_short -> testapp.0003_book_isbn_repair '
        '- column testapp_book.isbn character varying(20) NOT NULL',
        'testapp.0005_review_squashed -> testapp.0006_review_drop_leftover_index '
        '+ index testapp_review USING btree (book_id)',
    ]


@pytest.mark.django_db(transaction=True)
def test_gives_up_on_a_locked_table_instead_of_queueing(monkeypatch):
    monkeypatch.setattr(drift, 'LOCK_TIMEOUT', '100ms')
    other = connections.create_connection('default')
    with other.cursor() as cursor:
        # Releases the lock if the check waits for it after all, so the test fails instead of hanging.
        cursor.execute("SET idle_in_transaction_session_timeout = '10s'")
        cursor.execute('BEGIN; LOCK testapp_book')

        with pytest.raises(OperationalError, match='lock timeout'):
            find_drift()
    other.close()


@pytest.mark.django_db
def test_refuses_to_replay_migrations_on_a_database_with_tables():
    with pytest.raises(RuntimeError, match='needs an empty one'):
        list(find_migration_drift())

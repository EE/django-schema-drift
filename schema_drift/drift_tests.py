import pytest
from django.db import OperationalError, connection, connections

from schema_drift import drift
from schema_drift.drift import find_drift, find_migration_drift


@pytest.mark.django_db
def test_migrated_database_matches_the_models():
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
            "policy testapp_book.book_tenant PERMISSIVE FOR ALL TO public "
            "USING ((author_id = (current_setting('app.author'::text))::bigint))",
        },
        {'function book_touch() md5 9ffec8b27753b54f0b5ef46c055ebddc'},
    )


@pytest.mark.django_db
def test_names_every_object_it_cannot_print_but_not_their_parts():
    """An extension's objects are the extension's, and a column's sequence is printed in its default."""
    with connection.cursor() as cursor:
        cursor.execute("""
            CREATE EXTENSION pg_trgm;
            CREATE TYPE mood AS ENUM ('happy');
            CREATE TABLE counter (id serial);
            CREATE RULE book_keep AS ON DELETE TO testapp_book DO INSTEAD NOTHING;
            CREATE MATERIALIZED VIEW author_names AS SELECT name FROM testapp_author;
            CREATE INDEX ON author_names (name);
            CREATE CONSTRAINT TRIGGER book_check AFTER INSERT ON testapp_book
                FOR EACH ROW EXECUTE FUNCTION book_touch();
            ALTER TABLE testapp_author FORCE ROW LEVEL SECURITY;
        """)

    assert find_drift() == (set(), {
        'extension pg_trgm (definition not compared)',
        'type mood (definition not compared)',
        'table counter',
        "column counter.id integer NOT NULL DEFAULT nextval('counter_id_seq'::regclass)",
        'rule book_keep on table testapp_book (definition not compared)',
        'materialized view author_names SELECT name FROM testapp_author',
        'index author_names_name_idx (definition not compared)',
        'trigger book_check AFTER INSERT ON testapp_book NOT DEFERRABLE INITIALLY IMMEDIATE '
        'FOR EACH ROW EXECUTE FUNCTION book_touch()',
        'table testapp_author FORCE ROW LEVEL SECURITY',
    })


@pytest.mark.django_db
@pytest.mark.parametrize('table', [
    'CREATE TABLE {schema}.t (kind varchar(1) CHECK ({kind_in}))',
    'CREATE TABLE {schema}.t (kind varchar(1)); CREATE INDEX ON {schema}.t (kind) WHERE {kind_in}',
    'CREATE TABLE {schema}.t (kind varchar(1), valid boolean GENERATED ALWAYS AS ({kind_in}) STORED)',
])
def test_matches_an_upgraded_database_whose_expressions_postgres_respelled(table):
    with connection.cursor() as cursor:
        for schema, kind_in in [
            ('migrated', "kind IN ('a', 'b')"),
            # How Postgres prints the line above after a restore.
            ('upgraded', "(kind)::text = ANY (ARRAY[('a'::character varying)::text, ('b'::character varying)::text])"),
        ]:
            cursor.execute(f'CREATE SCHEMA {schema}')
            cursor.execute(table.format(schema=schema, kind_in=kind_in))

        assert (
            drift._snapshot(cursor, 'migrated', [], beyond_django=True)
            == drift._snapshot(cursor, 'upgraded', [], beyond_django=True)
        )


@pytest.mark.django_db
def test_reports_drift_a_later_migration_hides(empty_schema):
    """The final schema is right, but a database stopped after 0002 or 0005 is not.

    0005 has only built-in operations.
    What 0007 creates beyond the models is not reported: migration state describes only what Django creates.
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

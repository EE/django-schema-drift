from django.db import migrations


class Migration(migrations.Migration):
    """Creates what models cannot describe, as projects do with `RunSQL`: settings list it in `SCHEMA_DRIFT_EXPECT`."""

    dependencies = [('testapp', '0006_review_drop_leftover_index')]

    operations = [
        migrations.RunSQL(
            """
            CREATE FUNCTION book_touch() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                NEW.isbn := upper(NEW.isbn);
                RETURN NEW;
            END
            $$;
            CREATE TRIGGER book_touch BEFORE INSERT OR UPDATE ON testapp_book
                FOR EACH ROW EXECUTE FUNCTION book_touch();
            CREATE VIEW testapp_author_books AS
                SELECT author_id, count(*) AS books FROM testapp_book GROUP BY author_id;
            ALTER TABLE testapp_book ENABLE ROW LEVEL SECURITY;
            CREATE POLICY book_tenant ON testapp_book
                USING (author_id = current_setting('app.author')::bigint);
            """,
            """
            DROP POLICY book_tenant ON testapp_book;
            ALTER TABLE testapp_book DISABLE ROW LEVEL SECURITY;
            DROP VIEW testapp_author_books;
            DROP TRIGGER book_touch ON testapp_book;
            DROP FUNCTION book_touch();
            """,
        ),
    ]

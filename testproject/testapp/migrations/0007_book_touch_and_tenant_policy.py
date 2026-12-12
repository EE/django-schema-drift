from django.db import migrations


class Migration(migrations.Migration):
    """Creates what models cannot describe, as projects do with `RunSQL`: settings list it in `SCHEMA_DRIFT_EXPECT`."""

    dependencies = [('testapp', '0006_review_drop_leftover_index')]

    operations = [
        migrations.RunSQL("""
            CREATE FUNCTION book_touch() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                NEW.isbn := upper(NEW.isbn);
                RETURN NEW;
            END
            $$;
            CREATE TRIGGER book_touch BEFORE INSERT OR UPDATE ON testapp_book
                FOR EACH ROW EXECUTE FUNCTION book_touch();
            -- A join, since Postgres 16 stopped qualifying the columns of a view on one table.
            CREATE VIEW testapp_author_books AS
                SELECT a.id, count(*) AS books
                FROM testapp_author a JOIN testapp_book b ON b.author_id = a.id
                GROUP BY a.id;
            ALTER TABLE testapp_book ENABLE ROW LEVEL SECURITY;
            CREATE POLICY book_tenant ON testapp_book
                USING (author_id = current_setting('app.author')::bigint);
        """),
    ]

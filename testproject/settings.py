import os

SECRET_KEY = 'test'
USE_TZ = True
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
# `contrib.auth` sets `AutoField`, which `migrate` ignores for its many-to-many tables.
INSTALLED_APPS = ['django.contrib.contenttypes', 'django.contrib.auth', 'schema_drift', 'testproject.testapp']
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get('POSTGRES_DB', 'schema_drift'),
        'USER': os.environ.get('POSTGRES_USER', 'postgres'),
        'PASSWORD': os.environ.get('POSTGRES_PASSWORD', 'postgres'),
        'HOST': os.environ.get('POSTGRES_HOST', 'localhost'),
    },
}
# What testapp's 0007 creates beyond the models.
SCHEMA_DRIFT_EXPECT = {
    'function book_touch() md5 bdd55ed444d0bec450ffb793379d6858',
    "policy testapp_book.book_tenant AS PERMISSIVE FOR ALL TO public "
    "USING ((author_id = (current_setting('app.author'::text))::bigint))",
    'table testapp_book ENABLE ROW LEVEL SECURITY',
    'trigger book_touch BEFORE INSERT OR UPDATE ON testapp_book FOR EACH ROW EXECUTE FUNCTION book_touch()',
    'view testapp_author_books SELECT a.id, count(*) AS books '
    'FROM (testapp_author a JOIN testapp_book b ON ((b.author_id = a.id))) GROUP BY a.id',
}

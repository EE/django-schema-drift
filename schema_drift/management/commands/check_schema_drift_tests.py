import io

import pytest
from django.core.management import CommandError, call_command
from django.db import connection

from schema_drift.drift import SIGNS


@pytest.mark.django_db
def test_prints_the_lines_on_stdout_and_what_their_signs_mean_on_stderr():
    with connection.cursor() as cursor:
        cursor.execute('ALTER TABLE testapp_author ALTER COLUMN name TYPE text')
    stdout, stderr = io.StringIO(), io.StringIO()

    with pytest.raises(CommandError, match='drifted'):
        call_command('check_schema_drift', stdout=stdout, stderr=stderr)

    assert stdout.getvalue() == (
        '- column testapp_author.name character varying(100) NOT NULL\n'
        '+ column testapp_author.name text NOT NULL\n'
    )
    assert stderr.getvalue() == f'{SIGNS}\n'

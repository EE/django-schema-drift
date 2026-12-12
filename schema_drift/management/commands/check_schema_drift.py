from typing import Any

from django.core.management.base import BaseCommand, CommandError

from schema_drift.drift import SIGNS, find_drift, signed


class Command(BaseCommand):
    help = (
        'Compare the database schema with the one its applied migrations would create, '
        f'and the rest of it with SCHEMA_DRIFT_EXPECT. {SIGNS}'
    )

    def handle(self, *args: Any, **options: Any) -> None:
        lines = signed(*find_drift())
        for line in lines:
            self.stdout.write(line)
        if lines:
            self.stderr.write(SIGNS)
            raise CommandError('The database schema has drifted from its migrations.')

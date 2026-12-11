from typing import Any

from django.core.management.base import BaseCommand, CommandError

from schema_drift.drift import SIGNS, find_drift, signed


class Command(BaseCommand):
    help = f'Compare the database schema with the one the models would create. {SIGNS}'

    def handle(self, *args: Any, **options: Any) -> None:
        lines = signed(*find_drift())
        for line in lines:
            self.stdout.write(line)
        if lines:
            self.stderr.write(SIGNS)
            raise CommandError('The database schema has drifted from the models.')

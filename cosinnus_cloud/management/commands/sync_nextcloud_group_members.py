from django.core.management.base import BaseCommand

from cosinnus.conf import settings
from cosinnus.core.middleware.cosinnus_middleware import initialize_cosinnus_after_startup
from cosinnus_cloud.utils.nextcloud import sync_memberships


class Command(BaseCommand):
    help = (
        'Checks all groups and fix any missing nextcloud group membership associations for users. '
        'Users are added and remove according to the portal membership.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Dry-run without changes.')

    def handle(self, *args, **options):
        if not settings.COSINNUS_CLOUD_ENABLED:
            self.stdout.write('COSINNUS_CLOUD_ENABLED is not True, aborting.')
            return

        dry_run = options['dry_run']
        initialize_cosinnus_after_startup()
        output = sync_memberships(dry_run=dry_run)
        self.stdout.write(output)

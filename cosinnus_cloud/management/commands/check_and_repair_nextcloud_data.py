from django.core.management.base import BaseCommand

from cosinnus.conf import settings
from cosinnus.core.middleware.cosinnus_middleware import initialize_cosinnus_after_startup
from cosinnus.utils.group import get_cosinnus_group_model
from cosinnus_cloud.utils import nextcloud


class Command(BaseCommand):
    help = 'Checks the nextcloud data constancy and repairs broken groups.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Dry-run without changes.')

    def handle(self, *args, **options):
        if not settings.COSINNUS_CLOUD_ENABLED:
            self.stdout.write('COSINNUS_CLOUD_ENABLED is not True, aborting.')
            return

        # dry_run = options['dry_run']
        dry_run = True

        # check group folders
        self.stdout.write(f'{"[dry-run] " if dry_run else ""}Checking group folders...')
        initialize_cosinnus_after_startup()
        group_folders = nextcloud.get_groupfolders()
        for group_folder in group_folders:
            group_folder_id = group_folder['id']
            group_folder_name = group_folder['mount_point']
            nc_groups = group_folder['groups']
            # Note: groups is [] when empty otherwise a dict.
            if nc_groups:
                nc_groups = list(nc_groups.keys())

            # make sure each folder has not more than 1 group assigned
            if len(nc_groups) > 1:
                self.stdout.write(
                    self.style.ERROR(
                        f'{"[dry-run] " if dry_run else ""}[critical] '
                        f'Groupfolder "{group_folder_name} ({group_folder_id})" has multiple groups assigned '
                        f'({nc_groups})!'
                    )
                )
                continue

            # get group by folder id
            folder_group = get_cosinnus_group_model().objects.filter(nextcloud_groupfolder_id=group_folder_id).first()
            if not folder_group:
                self.stdout.write(
                    self.style.WARNING(
                        f'{"[dry-run] " if dry_run else ""}[error] '
                        f'No group found for groupfolder "{group_folder_name} ({group_folder_id})"!'
                    )
                )
                continue

            if len(nc_groups) == 1:
                # check assigned group
                nc_group_id = nc_groups[0]
                if not folder_group.nextcloud_group_id:
                    self.stdout.write(
                        self.style.WARNING(
                            f'{"[dry-run] " if dry_run else ""}[error] '
                            f'Groupfolder "{group_folder_name} ({group_folder_id})" groups ({folder_group.name} '
                            f'[{folder_group.pk}]) nextcloud_group_id is None!'
                        )
                    )
                elif folder_group.nextcloud_group_id != nc_group_id:
                    self.stdout.write(
                        self.style.ERROR(
                            f'{"[dry-run] " if dry_run else ""}[critical] '
                            f'Groupfolder "{group_folder_name} ({group_folder_id})" group "{nc_group_id}" does not '
                            f'match groups ({folder_group.name} [{folder_group.pk}]) nextcloud_group_id '
                            f'"{folder_group.nextcloud_group_id}"!'
                        )
                    )
            else:
                # check unassigned group by mount_point name
                if group_folder_name not in [folder_group.nextcloud_groupfolder_name, folder_group.nextcloud_group_id]:
                    self.stdout.write(
                        self.style.WARNING(
                            f'{"[dry-run] " if dry_run else ""}[error] '
                            f'Groupfolder "{group_folder_name} ({group_folder_id})" mount_point does not match groups '
                            f'({folder_group.name} [{folder_group.pk}]) nextcloud_group_id '
                            f'"{folder_group.nextcloud_group_id}" or nextcloud_groupfolder_name '
                            f'({folder_group.nextcloud_groupfolder_name})!'
                        )
                    )

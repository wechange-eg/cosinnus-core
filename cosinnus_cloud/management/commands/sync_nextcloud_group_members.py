import logging

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from cosinnus.conf import settings
from cosinnus.core.middleware.cosinnus_middleware import (
    initialize_cosinnus_after_startup,
)
from cosinnus.models.group import CosinnusPortal
from cosinnus.utils.group import get_cosinnus_group_model
from cosinnus_cloud.hooks import get_nc_user_id
from cosinnus_cloud.utils import nextcloud
from cosinnus_cloud.utils.nextcloud import OCSException

logger = logging.getLogger('cosinnus')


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
        try:
            initialize_cosinnus_after_startup()
            portal = CosinnusPortal.get_current()
            self.stdout.write(
                f'{"[dry-run] " if dry_run else ""}'
                f'Checking users and fixing any missing or invalid group memberships for portal {portal.slug}.'
            )

            counter = 0
            errors = 0
            users_added = 0
            users_removed = 0

            portal_groups = get_cosinnus_group_model().objects.all()
            total_groups = len(portal_groups)
            for group in portal_groups:
                counter += 1

                # only run this for groups that have a nextcloud group id.
                if group.nextcloud_group_id:
                    # get portal group users
                    portal_user_ids = set(
                        get_nc_user_id(member) for member in get_user_model().objects.filter(id__in=group.members)
                    )
                    # add special NC admin user that should be in all nextcloud groups
                    portal_user_ids.add(settings.COSINNUS_CLOUD_NEXTCLOUD_ADMIN_USERNAME)

                    # get nextcloud group users
                    try:
                        nextcloud_user_ids = set(nextcloud.get_group_users(group.nextcloud_group_id))
                    except OCSException:
                        errors += 1
                        self.stdout.write(
                            "Error (get_group_users of {str(group)}): OCSException: '{e.message}' ({e.statuscode})"
                        )
                        continue
                    except Exception as e:
                        if settings.DEBUG:
                            raise
                        errors += 1
                        self.stdout.write('Error (get_group_users): Exception: ' + str(e))
                        logger.error(
                            'Nextcloud sync_nextcloud_group_members - get_group_users Exception!',
                            extra={'exc': e, 'group': str(group)},
                        )
                        continue

                    # delete cloud group users that are not in portal group
                    users_in_cloud_not_in_portal = nextcloud_user_ids - portal_user_ids
                    for user_id in users_in_cloud_not_in_portal:
                        if dry_run:
                            self.stdout.write(f'[dry-run] Remove "{user_id}" from "{str(group)}".')
                            users_removed += 1
                        else:
                            try:
                                nextcloud.remove_user_from_group(user_id, group.nextcloud_group_id)
                                users_removed += 1
                            except OCSException as e:
                                errors += 1
                                self.stdout.write(
                                    f'Error (remove_user_from_group of "{user_id}" from "{str(group)}"): '
                                    f'OCSException: "{e.message}" ({e.statuscode})'
                                )
                                continue
                            except Exception as e:
                                if settings.DEBUG:
                                    raise
                                errors += 1
                                self.stdout.write('Error (remove_user_from_group): Exception: ' + str(e))
                                logger.error(
                                    'Nextcloud sync_nextcloud_group_members - remove_user_from_group Exception!',
                                    extra={'exc': e, 'group': str(group), 'user': user_id},
                                )
                                continue

                    # add missing users portal group usrs to nextcloud group
                    users_in_portal_not_in_cloud = portal_user_ids - nextcloud_user_ids
                    for user_id in users_in_portal_not_in_cloud:
                        if dry_run:
                            self.stdout.write(f'[dry-run] Add "{user_id}" to "{str(group)}".')
                            users_added += 1
                        else:
                            try:
                                nextcloud.add_user_to_group(user_id, group.nextcloud_group_id)
                                users_added += 1
                            except OCSException as e:
                                errors += 1
                                self.stdout.write(
                                    f'Error (add_user_to_group of "{user_id}" to "{str(group)}"): '
                                    f'OCSException: "{e.message}" ({e.statuscode})'
                                )
                                continue
                            except Exception as e:
                                if settings.DEBUG:
                                    raise
                                errors += 1
                                self.stdout.write('Error (add_user_to_group): Exception: ' + str(e))
                                logger.error(
                                    'Nextcloud sync_nextcloud_group_members - add_user_to_group Exception!',
                                    extra={'exc': e, 'group': str(group), 'user': user_id},
                                )
                                continue

                self.stdout.write(
                    f'{"[dry-run] " if dry_run else ""}'
                    f'{counter}/{total_groups} groups processed, {users_added} groups members added, '
                    f'{users_removed} groups members removed ({errors} Errors)',
                )

            self.stdout.write(
                f'{"[dry-run] " if dry_run else ""}'
                f'Done! {counter}/{total_groups} groups processed, {users_added} groups members added, '
                f'{users_removed} groups members removed  ({errors} Errors).'
            )
        except Exception:
            if settings.DEBUG:
                raise

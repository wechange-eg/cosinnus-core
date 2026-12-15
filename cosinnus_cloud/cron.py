from django_cron import Schedule

from cosinnus.conf import settings
from cosinnus.cron import CosinnusCronJobBase
from cosinnus_cloud.utils.nextcloud import sync_memberships


class NextcloudSyncGroupMembers(CosinnusCronJobBase):
    """Syncs members of all Nextcloud groups.
    Removes and adds users to existing Nextcloud groups according portal memberships.
    """

    RUN_AT_TIMES = [
        '22:00',
    ]
    schedule = Schedule(run_at_times=RUN_AT_TIMES)

    cosinnus_code = 'cosinnus_cloud.sync_group_members'

    def do(self):
        if not settings.COSINNUS_CLOUD_ENABLED:
            return 'Skipped. Cloud is disabled.'
        return sync_memberships(dry_run=False)

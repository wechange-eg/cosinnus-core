from __future__ import unicode_literals

import logging
import traceback
from datetime import datetime, timedelta
from typing import Dict, Optional

from django.conf import settings
from django.db.models import Q, QuerySet
from django.db.models.expressions import F
from django.db.models.functions import Greatest
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.encoding import force_str
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from cosinnus.core.mail import send_html_mail
from cosinnus.models import group as group_module  # noqa # circular import prevention
from cosinnus.models.group import CosinnusPortal
from cosinnus.models.group_extra import ensure_group_type
from cosinnus.models.membership import MEMBER_STATUS
from cosinnus.templatetags.cosinnus_tags import textfield
from cosinnus.utils.group import get_cosinnus_group_model, get_default_portal_group_slugs
from cosinnus.utils.inactivity import format_inactivity_duration, render_inactivity_mail
from cosinnus.utils.permissions import check_ug_admin, check_user_can_receive_emails
from cosinnus.utils.urls import get_domain_for_portal, group_aware_reverse
from cosinnus_cloud.utils.nextcloud import get_group_folder_last_modified
from cosinnus_etherpad.models import Etherpad, EtherpadException
from cosinnus_message.rocket_chat import RocketChatConnection

logger = logging.getLogger('cosinnus')

Group = get_cosinnus_group_model()


def mark_group_for_deletion(group, triggered_by_user=None):
    """Schedule group deletion in COSINNUS_GROUP_DELETION_SCHEDULE_DAYS days.
    Deactivates active groups and send notifications.

    @param group: Group to deactivate for deletion
    @param triggered_by_user: User triggering the deletion, can be None for automatic deactivation
    """
    automatic_deletion = triggered_by_user is None

    # safety guard to avoid deletion of forum, events and default user groups
    if group.slug in get_default_portal_group_slugs():
        logger.warn('Attempted to deactivate default user group!', extra={'group_slug': group.slug})
        return

    if automatic_deletion:
        # ensure last activity threshold has passed
        effective_last_activity = get_effective_last_activity(group)
        last_activity_threshold = timezone.localdate() - timedelta(
            days=settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE['days']
        )
        if effective_last_activity is None or timezone.localdate(effective_last_activity) > last_activity_threshold:
            logger.warning(
                'Automatic group deletion due to inactivity scheduled to early!', extra={'group_id': group.id}
            )
            return

    # send notifications
    portal = CosinnusPortal.get_current()
    for user in group.actual_members.all():
        # consider notification settings for non admin users
        if not check_ug_admin(user, group) and not check_user_can_receive_emails(user):
            continue
        # for deactivated groups only admins are notified
        if not group.is_active and not check_ug_admin(user, group):
            continue

        language = getattr(getattr(user, 'cosinnus_profile', None), 'language', None) or settings.LANGUAGE_CODE
        with translation.override(language):
            mail_subject = _('%(group_type)s %(group_name)s has been deactivated and will be deleted') % {
                'group_type': group.trans.VERBOSE_NAME,
                'group_name': group.name,
            }
            deactivated_groups_url = get_domain_for_portal(portal) + reverse('cosinnus:deactivated-groups')
            mail_context = {
                'group_type': group.trans.VERBOSE_NAME,
                'group_name': group.name,
                'deleted_after_days': settings.COSINNUS_GROUP_DELETION_SCHEDULE_DAYS,
                'deactivation_after': format_inactivity_duration(
                    settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE['days'],
                    settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE,
                    language,
                ),
                'deactivated_groups_url': deactivated_groups_url,
            }
            if automatic_deletion:
                if group.is_active:
                    mail_content = (
                        _(
                            '%(group_type)s %(group_name)s has just been deactivated after %(deactivation_after)s of '
                            'inactivity.\n\n'
                            'The deactivated %(group_type)s will be permanently deleted after '
                            '%(deleted_after_days)s days. '
                            'Until then, reactivation is possible by the admins under %(deactivated_groups_url)s.'
                        )
                        % mail_context
                    )
                else:
                    mail_content = (
                        _(
                            '%(group_type)s %(group_name)s will be deleted after %(deactivation_after)s since '
                            'deactivation.\n\n'
                            'The deactivated %(group_type)s will be permanently deleted after '
                            '%(deleted_after_days)s days. '
                            'Until then, reactivation is possible by the admins under %(deactivated_groups_url)s.'
                        )
                        % mail_context
                    )
            else:
                mail_context.update(
                    {
                        'deleted_by': triggered_by_user.get_full_name(),
                    }
                )
                mail_content = (
                    _(
                        '%(group_type)s %(group_name)s has just been deactivated by the admin %(deleted_by)s.\n\n'
                        'The deactivated %(group_type)s will be permanently deleted after '
                        '%(deleted_after_days)s days. '
                        'Until then, reactivation is possible by the admins under %(deactivated_groups_url)s.'
                    )
                    % mail_context
                )

            # add support mail infotext
            if CosinnusPortal.get_current().support_email:
                mail_link = '[%(mail)s](mailto:%(mail)s)' % {'mail': CosinnusPortal.get_current().support_email}
                support_mail_infotext = _('If you have any questions, please contact %(support_mail_link)s.') % {
                    'support_mail_link': mail_link
                }
                mail_content += '\n\n' + support_mail_infotext

            html_content = textfield(mail_content)
            # when this is an automatic deletion, we want to raise an exception if the mail fails to send
            send_html_mail(user, mail_subject, html_content, raise_on_error=automatic_deletion)

    if group.is_active:
        # deactivate active groups
        group.is_active = False
        # we need to manually reindex or remove index to be sure the index gets removed
        # need to get a typed group first and remove it from index, because after saving it deactived the manager
        # won't find it
        typed_group = ensure_group_type(group)
        typed_group.remove_index()
        typed_group.remove_index_for_all_group_objects()

    # schedule deletion
    deletion_schedule_time = now() + timedelta(days=settings.COSINNUS_GROUP_DELETION_SCHEDULE_DAYS)
    group.scheduled_for_deletion_at = deletion_schedule_time
    if triggered_by_user:
        group.deletion_triggered_by = triggered_by_user
    group.save()


def delete_group(group):
    """Delete group and related objects. Will not work if group is still active!"""
    if group.is_active:
        logger.warning('Aborting group deletion because the group was still active!', extra={'group_id': group.id})
        return

    # safety guard to avoid deletion of forum, events and default user groups
    if group.slug in get_default_portal_group_slugs():
        logger.warn('Attempted to delete default user group!', extra={'group_slug': group.slug})
        return

    # Delete Etherpads/Ethercalcs
    # Note: The automatic deletion of Etherpad instances is normally disabled by the setting
    # COSINNUS_DELETE_ETHERPADS_ON_SERVER_ON_DELETE. However, during group deletion the setting is ignored and the
    # pads are deleted.
    if not getattr(settings, 'COSINNUS_ETHERPAD_DISABLE_HOOKS', False):
        for pad in Etherpad.objects.filter(group=group):
            try:
                pad.client.deletePad(padID=pad.pad_id)
            except EtherpadException as exc:
                # failed deletion of missing padIDs is ok
                if 'padID does not exist' not in str(exc):
                    logger.error(
                        'Could not delete etherpad during group deletion.',
                        extra={'group_slug': group.slug, 'exception': exc},
                    )

    # delete group
    group.delete()


def get_groups_with_effective_last_activity() -> QuerySet:
    """Annotate effective_last_activity with the configured lower bound.

    - Interpret earliest_activity_date at midnight in settings.TIME_ZONE.
    - Fall back to last_activity when no earliest_activity_date is set.
    - Exclude groups without last_activity.
    """
    groups_with_last_activity = Group.objects.exclude(last_activity=None)

    earliest_activity_date = settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE.get('earliest_activity_date')
    if not earliest_activity_date:
        return groups_with_last_activity.annotate(effective_last_activity=F('last_activity'))

    earliest_activity_at = datetime.fromisoformat(earliest_activity_date)
    earliest_activity_at = timezone.make_aware(earliest_activity_at, timezone.get_default_timezone())

    groups_with_last_activity = groups_with_last_activity.annotate(
        effective_last_activity=Greatest('last_activity', earliest_activity_at)
    )
    return groups_with_last_activity


def get_effective_last_activity(group: Group) -> Optional[datetime]:
    """Return the group's effective last activity with the configured lower bound.

    - Interpret earliest_activity_date at midnight in settings.TIME_ZONE.
    - Fall back to last_activity when no earliest_activity_date is set.
    - Return None for groups without last_activity.
    """
    if group.last_activity is None:
        return None

    earliest_activity_date = settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE.get('earliest_activity_date')
    if not earliest_activity_date:
        return group.last_activity

    earliest_activity_at = datetime.fromisoformat(earliest_activity_date)
    earliest_activity_at = timezone.make_aware(earliest_activity_at, timezone.get_default_timezone())
    return max(group.last_activity, earliest_activity_at)


def update_group_last_activity(group, force_ignore_compution_window=False):
    """Updates the group activity field.
    - Groups without a last_activity date will always be calculated.
    - Inactive groups will only be calculdated if the have not been before, and will never be re-calculdated.
    - The complete computation is slow (especially the RC and NC APIs) and recalculation is aborted if we are not now()
        in a timewindow (a few days) near before where *anything* would happen as a result of the recalculation of the
        activity date, e.g. a notification would be sent out or the group would be marked as deleted.
    :param group: Group to be updated.
    :param force_ignore_compution_window: Ignore the computation window set with
        `INACTIVE_DEACTIVATION_ACTIVITY_COMPUTATION_WINDOW_DAYS` and do the computation regardless.
    """
    today = timezone.localdate()

    # Ignore forum, events and default user groups
    if group.slug in get_default_portal_group_slugs():
        return

    # Gather the inactivity-age thresholds at which a warning or deactivation occurs.
    # Only shortly before these thresholds do we recalculate the group's last activity.
    config = settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE
    relevance_timepoint_days = [config['days'] - days_before for days_before in config['warnings']] + [config['days']]

    # ignore groups that have their activity calculated and are inactive themselves
    # (nothing should happen to refresh those)
    if group.last_activity and not group.is_active:
        return

    if not group.last_activity:
        # always calculate activity on groups that have never been calculated before
        is_within_recalculation_window = True
    else:
        # check if we're in a time window for recalculation
        is_within_recalculation_window = False
        effective_last_activity_day = timezone.localdate(get_effective_last_activity(group))
        for days_of_event in relevance_timepoint_days:
            a_bit_before_days_of_event = effective_last_activity_day + timedelta(
                days_of_event - settings.COSINNUS_INACTIVE_DEACTIVATION_ACTIVITY_COMPUTATION_WINDOW_DAYS
            )
            time_of_event = effective_last_activity_day + timedelta(days_of_event)
            if a_bit_before_days_of_event <= today <= time_of_event:
                is_within_recalculation_window = True

    # Ignore last activity computation for groups where last activity not in a timewindow near where *anything* would
    # happen as a result of the recalculation of the activity date
    if not is_within_recalculation_window and not force_ignore_compution_window:
        return

    # Stating with group itself. the absolute minimum last activity is the group's last modified flag
    if not group.last_activity or group.last_modified > group.last_activity:
        group.update_last_activity(group.last_modified)

    # membership changes, only count actual memberships, not requests!
    if group.memberships.filter(status__in=MEMBER_STATUS).exists():
        last_membership_activity = group.memberships.filter(status__in=MEMBER_STATUS).latest('date').date
        last_activity = max(group.last_activity, last_membership_activity)
        if last_activity > group.last_activity:
            group.update_last_activity(last_activity)

    # taggable objects (notes, events, ...)
    base_taggable_models = group.get_registered_base_taggable_models()
    for base_taggable_model in base_taggable_models:
        if base_taggable_model.objects.filter(group=group).exists():
            last_taggable_object_activity = (
                base_taggable_model.objects.filter(group=group).latest('last_modified').last_modified
            )
            last_activity = max(group.last_activity, last_taggable_object_activity)
            if last_activity > group.last_activity:
                group.update_last_activity(last_activity)

    # Etherpad/Ethercalc
    if Etherpad.objects.filter(group=group).exists():
        last_etherpad_activity = Etherpad.objects.filter(group=group).latest('last_accessed').last_accessed
        last_activity = max(group.last_activity, last_etherpad_activity)
        if last_activity > group.last_activity:
            # Abort further computation
            group.update_last_activity(last_activity)

    # To save the further expensive integration service checks, we get the cutoff time, a bit before the closest point
    # in time where any notification about the deactivation would happen.
    # if any of the checks finds a younger datetime, we save it and stop checking further, because it would not result
    # in any actions taken for the group anyways
    last_activity_cutoff_days_from_now = (
        min(relevance_timepoint_days) - settings.COSINNUS_INACTIVE_DEACTIVATION_ACTIVITY_COMPUTATION_WINDOW_DAYS
    )
    last_activity_cutoff = today - timedelta(days=last_activity_cutoff_days_from_now)

    # compute effective last activity again to account for possible changes in last_activity
    effective_last_activity_day = timezone.localdate(get_effective_last_activity(group))

    if effective_last_activity_day > last_activity_cutoff:
        # Abort further computation
        return

    # RocketChat
    if settings.COSINNUS_ROCKET_ENABLED:
        try:
            rocket_chat = RocketChatConnection()
            last_rocket_chat_activity = rocket_chat.get_group_updated_at(group)
            if last_rocket_chat_activity:
                last_activity = max(group.last_activity, last_rocket_chat_activity)
                if last_activity > group.last_activity:
                    group.update_last_activity(last_activity)
        except Exception as e:
            logger.warning(
                'update_group_last_activity: An error occurred when checking RocketChat! Exception in extra.',
                extra={'group_id': group.id, 'exception': force_str(e)},
            )

    # NextCloud
    # Note: Only checking active groups, as the group-folder is detached from deactivated groups and can't be accessed
    # with the implemented CalDav/API call.
    if settings.COSINNUS_CLOUD_ENABLED and group.nextcloud_groupfolder_name and group.is_active:
        try:
            last_next_cloud_activity = get_group_folder_last_modified(group.nextcloud_groupfolder_name)
            last_activity = max(group.last_activity, last_next_cloud_activity)
            if last_activity > group.last_activity:
                group.update_last_activity(last_activity)
        except Exception as e:
            logger.warning(
                'update_group_last_activity: An error occurred when checking NextCloud! Exception in extra.',
                extra={'group_id': group.id, 'exception': force_str(e)},
            )


def get_group_inactivity_notification_candidates() -> Dict[int, QuerySet]:
    """Return groups due to receive an inactivity warning, grouped by warning stage.

    - Accounts for COSINNUS_GROUP_INACTIVITY_SCHEDULE['earliest_activity_date'].
    """
    today = timezone.localdate()
    groups = get_groups_with_effective_last_activity().filter(is_active=True)
    groups = groups.exclude(slug__in=get_default_portal_group_slugs())
    config = settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE
    candidates = {}
    for days_before_deactivation in config['warnings']:
        # get groups that are notified according to the configured interval
        days_after_last_activity = config['days'] - days_before_deactivation
        group_last_activity_date = today - timedelta(days=days_after_last_activity)
        inactive_groups = groups.filter(effective_last_activity__date=group_last_activity_date)
        notify_groups = inactive_groups.filter(
            Q(inactivity_notification_sent_at=None) | Q(inactivity_notification_sent_at__date__lt=today)
        )
        candidates[days_before_deactivation] = notify_groups
    return candidates


def get_groups_due_for_inactivity_deactivation() -> QuerySet:
    """Return groups due for inactivity deactivation.

    - Due on and after the calendar date of effective_last_activity plus the configured period.
    - Accounts for COSINNUS_GROUP_INACTIVITY_SCHEDULE['earliest_activity_date'].
    """
    today = timezone.localdate()
    inactivity_threshold = today - timedelta(days=settings.COSINNUS_GROUP_INACTIVITY_SCHEDULE['days'])
    groups = get_groups_with_effective_last_activity().filter(
        scheduled_for_deletion_at=None, effective_last_activity__date__lte=inactivity_threshold
    )
    return groups.exclude(slug__in=get_default_portal_group_slugs())


def send_group_inactivity_deactivation_notifications() -> int:
    """Send due inactivity warnings, or only count groups during a dry run.

    Notifications are sent only at the exact configured interval. A missed interval is not retried; the final
    deactivation notification remains the safety net.
    """
    groups_notified_count = 0
    for days_before_deactivation, notify_groups in get_group_inactivity_notification_candidates().items():
        for group in notify_groups:
            if settings.COSINNUS_INACTIVITY_DRY_RUN:
                groups_notified_count += 1
                continue

            notification_failed = False
            for admin in group.actual_admins.all():
                try:
                    delete_url = group_aware_reverse('cosinnus:group-schedule-delete', kwargs={'group': group})
                    mail_subject, mail_content = render_inactivity_mail(
                        'group',
                        admin,
                        days_before_deactivation,
                        {
                            'group': group,
                            'group_type': group.trans.VERBOSE_NAME,
                            'group_name': group.name,
                            'delete_group_url': delete_url,
                        },
                    )
                    html_content = textfield(mail_content)
                    send_html_mail(admin, mail_subject, html_content, raise_on_error=True)
                except Exception:
                    logger.critical(
                        'Sending group inactivity notifications failed.',
                        extra={
                            'days_before_deactivation': days_before_deactivation,
                            'group_id': group.pk,
                            'admin_id': admin.pk,
                            'trace': traceback.format_exc(),
                        },
                    )

                    notification_failed = True
                    break

            if notification_failed:
                continue

            # update the notification send timestamp
            group.inactivity_notification_sent_at = now()
            group.save()
            groups_notified_count += 1

    return groups_notified_count

from django.template.loader import render_to_string
from rest_framework import serializers

from cosinnus.api_frontend.serializers.conference import CosinnusConferenceSettingsSerializer
from cosinnus.conf import settings
from cosinnus.models.tagged import get_tag_object_model
from cosinnus.utils.group import get_cosinnus_group_model
from cosinnus.utils.permissions import check_object_write_access
from cosinnus.utils.urls import group_aware_reverse


class CosinnusGroupSettingsSerializer(serializers.ModelSerializer):
    """Serializer for group settings"""

    # group properties
    id = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    url = serializers.URLField(source='get_absolute_url', read_only=True)
    topics = serializers.MultipleChoiceField(
        source='media_tag.get_topic_ids',
        default=list,
        choices=get_tag_object_model().TOPIC_CHOICES,
        read_only=True,
    )
    is_default_group = serializers.BooleanField(source='is_forum_or_default_user_group', read_only=True)

    # BBB settings
    bbb_available = serializers.SerializerMethodField()
    bbb_restricted = serializers.SerializerMethodField()
    bbb_premium = serializers.SerializerMethodField()
    bbb_premium_booking_url = serializers.SerializerMethodField()

    # Events app settings
    events_calendar_url = serializers.SerializerMethodField()
    events_nextcloud_calendar_url = serializers.SerializerMethodField()
    events_ical_url = serializers.SerializerMethodField()
    events_publish_url = serializers.SerializerMethodField()
    events_event_message = serializers.SerializerMethodField()
    events_event_description_required = serializers.SerializerMethodField()
    events_migration_url = serializers.SerializerMethodField()

    # nextcloud
    nextcloud_id = serializers.CharField(source='nextcloud_group_id', read_only=True)

    class Meta:
        model = get_cosinnus_group_model()
        fields = [
            'id',
            'name',
            'url',
            'topics',
            'is_default_group',
            'bbb_available',
            'bbb_restricted',
            'bbb_premium',
            'bbb_premium_booking_url',
            'events_calendar_url',
            'events_nextcloud_calendar_url',
            'events_ical_url',
            'events_publish_url',
            'events_event_message',
            'events_event_description_required',
            'events_migration_url',
            'nextcloud_id',
        ]

    def get_bbb_available(self, obj):
        return settings.COSINNUS_BBB_ENABLE_GROUP_AND_EVENT_BBB_ROOMS

    def get_bbb_restricted(self, obj):
        """
        Flag indicating that BBB integration is admin restricted.
        This is the case if COSINNUS_BBB_ENABLE_GROUP_AND_EVENT_BBB_ROOMS_ADMIN_RESTRICTED is enabled and the groups
        enable_user_premium_choices_until is not set or in the past.
        """
        return obj.group_is_bbb_restricted

    def get_bbb_premium(self, obj):
        """
        Flag indicating that BBB premium features are available and active.
        This is the case if COSINNUS_PREMIUM_CONFERENCES_ENABLED is enabled and the group is currently or will at some
        point ever be premium due to premium blocks.
        """
        return settings.COSINNUS_PREMIUM_CONFERENCES_ENABLED and obj.is_premium_ever

    def get_bbb_premium_booking_url(self, obj):
        """Returns the premium conference booking url if enabled."""
        if settings.COSINNUS_PREMIUM_CONFERENCES_ENABLED:
            return render_to_string('cosinnus/v2/urls/conference_premium_booking_url.html')
        return ''

    def _events_app_disabled(self, obj):
        return 'cosinnus_event' in obj.get_deactivated_apps()

    def get_events_calendar_url(self, obj):
        if not settings.COSINNUS_EVENT_V3_CALENDAR_ENABLED or self._events_app_disabled(obj):
            return None
        return group_aware_reverse('cosinnus:event:calendar', kwargs={'group': obj})

    def get_events_nextcloud_calendar_url(self, obj):
        if not settings.COSINNUS_EVENT_V3_CALENDAR_ENABLED or self._events_app_disabled(obj):
            return None
        user = self.context['request'].user
        return obj.get_user_nextcloud_calendar_url(user)

    def get_events_ical_url(self, obj):
        """Returns the group calendar public event ical feed."""
        if self._events_app_disabled(obj):
            return None
        return group_aware_reverse('cosinnus:team-feed', kwargs={'team_id': obj.id})

    def get_events_publish_url(self, obj):
        """Return the publish-url of the private NextCloud calendar."""
        if not settings.COSINNUS_EVENT_V3_CALENDAR_ENABLED or self._events_app_disabled(obj):
            return None
        return obj.nextcloud_calendar_publish_url

    def get_events_event_message(self, obj):
        if self._events_app_disabled(obj):
            return None
        return settings.COSINNUS_EVENT_V3_CALENDAR_EVENT_MESSAGE

    def get_events_event_description_required(self, obj):
        return settings.COSINNUS_EVENT_V3_CALENDAR_EVENT_DESCRIPTION_REQUIRED

    def get_events_migration_url(self, obj):
        """Returns the calendar migration URL if it should be shown to the current user."""
        if not settings.COSINNUS_EVENT_V3_CALENDAR_ENABLED or self._events_app_disabled(obj):
            return None
        migration_url = None
        user = self.context['request'].user
        if check_object_write_access(obj, user):
            # only group admin can migrate
            migration_dismissed = user.cosinnus_profile.settings.get('calendar_migration_dismissed', False)
            if not migration_dismissed and obj.calendar_migration_required():
                # migration is required and was not dismissed by current user
                migration_url = group_aware_reverse('cosinnus:event:calendar-migrate', kwargs={'group': obj})
        return migration_url

    def to_representation(self, instance):
        data = super().to_representation(instance)
        settings_serializer = CosinnusConferenceSettingsSerializer(parent_object=instance, group=self.instance)
        data['bbb_settings'] = settings_serializer.data
        return data


class CosinnusGroupSerializer(serializers.ModelSerializer):
    """Group serializer, e.g. used by the CosinnusGroupPersonalView API."""

    avatar = serializers.URLField(source='get_avatar_thumbnail_url', read_only=True)
    url = serializers.URLField(source='get_absolute_url', read_only=True)
    member_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = get_cosinnus_group_model()
        fields = [
            'id',
            'name',
            'avatar',
            'url',
            'member_count',
            'description',
        ]

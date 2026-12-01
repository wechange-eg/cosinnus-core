import logging

from django.core.cache import cache
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import MultiPartParser
from rest_framework.renderers import BrowsableAPIRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from cosinnus import VERSION as COSINNUS_VERSION
from cosinnus.api_frontend.handlers.renderers import CosinnusAPIFrontendJSONResponseRenderer
from cosinnus.api_frontend.serializers.attached_objects import (
    CosinnusAttachFileSerializer,
    CosinnusDeleteAttachedFileSerializer,
)
from cosinnus.api_frontend.serializers.tagged import CosinnusTagObjectBookmarkSerializer
from cosinnus.api_frontend.views.mixins import ViewSetActionMixin
from cosinnus.models import BaseTagObject
from cosinnus.utils.group import get_cosinnus_group_model
from cosinnus.utils.permissions import IsCosinnusGroupUser
from cosinnus.views.mixins.reflected_objects import MixReflectedObjectsMixin
from cosinnus_cloud.hooks import get_nc_user_id
from cosinnus_cloud.utils import nextcloud
from cosinnus_cloud.utils.cosinnus import is_calendar_enabled_for_group
from cosinnus_event.calendar.nextcloud_caldav import NextcloudCaldavConnection
from cosinnus_event.calendar.permissions import CosinnusCalendarPermissions
from cosinnus_event.calendar.serializers import (
    CosinnusCalendarBBBRoomUrlsSerializer,
    CosinnusCalendarEventAttendanceWriteSerializer,
    CosinnusCalendarEventBBBRoomSerializer,
    CosinnusCalendarEventReflectSerializer,
    CosinnusCalendarEventSerializer,
    CosinnusCalendarListSerializer,
    CosinnusCalendarSyncedEventListSerializer,
    CosinnusCalendarSyncedEventSerializer,
    CosinnusCalendarSynceRequiredSerializer,
    CosinnusEventDateRangeQueryParameterSerializer,
)
from cosinnus_event.models import Event

logger = logging.getLogger('cosinnus')


class CosinnusCalendarListDateRangeQueryParamsMixin:
    """Filters the list view queryset by "from_date" and "to_date" query parameters."""

    # view parameter to define it the range parameters are required
    data_range_params_required = True

    # validated date range parameter
    date_range_params = None

    def list(self, request, *args, **kwargs):
        # validate and set query parameters
        date_range_params_serializer = CosinnusEventDateRangeQueryParameterSerializer(
            data=request.query_params, required=self.data_range_params_required
        )
        date_range_params_serializer.is_valid(raise_exception=True)
        self.date_range_params = date_range_params_serializer.validated_data
        return super().list(request, *args, **kwargs)

    def filter_by_date_range_query_params(self, queryset):
        # apply query parameter to queryset
        if self.date_range_params:
            queryset = queryset.filter(
                from_date__date__gte=self.date_range_params['from_date'],
                to_date__date__lte=self.date_range_params['to_date'],
            )
        return queryset


class CosinnusCalendarViewSet(ViewSetActionMixin, CosinnusCalendarListDateRangeQueryParamsMixin, viewsets.ModelViewSet):
    """
    Viewset for public events for the v3 calendar app.
    """

    renderer_classes = (
        CosinnusAPIFrontendJSONResponseRenderer,
        BrowsableAPIRenderer,
    )
    serializer_class = CosinnusCalendarEventSerializer
    permission_classes = (CosinnusCalendarPermissions,)
    pagination_class = None

    group = None
    date_range_params = None
    include_reflections = False

    def get_serializer_class(self):
        """Use different serializer for list action."""
        if self.action == 'list':
            return CosinnusCalendarListSerializer
        return self.serializer_class

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['group'] = self.group
        return context

    def initial(self, request, *args, **kwargs):
        # get group from slug
        group_id = kwargs.get('group_id')
        self.group = get_cosinnus_group_model().objects.filter(is_active=True, pk=group_id).first()
        if not self.group:
            raise NotFound()
        return super().initial(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):
        self.include_reflections = request.query_params.get('reflections') == 'true'
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # queryset just for schema generation metadata
            return Event.objects.none()
        queryset = Event.objects.filter(group=self.group)
        if self.include_reflections:
            queryset = MixReflectedObjectsMixin().mix_queryset(queryset, Event, self.group)
        queryset = queryset.prefetch_related('media_tag', 'attendances')
        queryset = queryset.filter(
            media_tag__visibility=BaseTagObject.VISIBILITY_ALL, state=Event.STATE_SCHEDULED, is_hidden_group_proxy=False
        )
        if self.action == 'list':
            # apply query parameters
            queryset = self.filter_by_date_range_query_params(queryset)
        return queryset

    def get_object(self):
        event = super().get_object()
        # check that the event belongs to the group referenced in the url
        if event.group_id != self.group.id:
            raise NotFound()
        return event

    @swagger_auto_schema(method='get', responses={'200': CosinnusCalendarEventAttendanceWriteSerializer})
    @swagger_auto_schema(
        method='post',
        request_body=CosinnusCalendarEventAttendanceWriteSerializer,
    )
    @action(
        detail=True,
        methods=['get', 'post'],
        permission_classes=[CosinnusCalendarPermissions],
    )
    def attendance(self, request, group_id, pk=None):
        """
        Set event attendance for request user.
        The states are: null: "not selected", 0: "not going", 1: "maybe going", 2: "going"
        Note: Implemented as extra action and not a field in the event serializer, because of different permissions.
              Users with only read permissions to the event should be able to set it.
        """
        return self.detail_action_response(request, CosinnusCalendarEventAttendanceWriteSerializer)

    @swagger_auto_schema(request_body=CosinnusAttachFileSerializer)
    @action(
        detail=True,
        methods=['post'],
        permission_classes=[CosinnusCalendarPermissions],
        parser_classes=[MultiPartParser],
    )
    def attach_file(self, request, group_id, pk=None):
        """Action to upload an attachment for an event."""
        return self.detail_action_response(request, CosinnusDeleteAttachedFileSerializer)

    @swagger_auto_schema(request_body=CosinnusAttachFileSerializer)
    @action(
        detail=True,
        methods=['post'],
        permission_classes=[CosinnusCalendarPermissions],
    )
    def delete_attached_file(self, request, group_id, pk=None):
        """Action to delete an attachment."""
        return self.detail_action_response(request, CosinnusDeleteAttachedFileSerializer)

    @swagger_auto_schema(method='get', responses={'200': CosinnusCalendarEventBBBRoomSerializer})
    @swagger_auto_schema(
        methods=['patch', 'post'],
        request_body=CosinnusCalendarEventBBBRoomSerializer,
    )
    @action(
        detail=True,
        methods=['get', 'patch', 'post'],
        permission_classes=[CosinnusCalendarPermissions],
    )
    def bbb_room(self, request, group_id, pk=None):
        """BBB Room and conference settings API."""
        return self.detail_action_response(request, CosinnusCalendarEventBBBRoomSerializer, partial=True)

    @swagger_auto_schema(responses={'200': CosinnusCalendarBBBRoomUrlsSerializer})
    @action(
        detail=True,
        methods=['get'],
        permission_classes=[CosinnusCalendarPermissions],
    )
    def bbb_room_urls(self, request, group_id, pk=None):
        """API for BBB room Urls, used for periodic pull during BBB room creation"""
        return self.detail_action_response(request, CosinnusCalendarBBBRoomUrlsSerializer)

    @swagger_auto_schema(method='get', responses={'200': CosinnusTagObjectBookmarkSerializer})
    @swagger_auto_schema(
        method='post',
        request_body=CosinnusTagObjectBookmarkSerializer,
    )
    @action(
        detail=True,
        methods=['get', 'post'],
        permission_classes=[CosinnusCalendarPermissions],
    )
    def bookmark(self, request, group_id, pk=None):
        """API to bookmark the event."""
        return self.detail_action_response(request, CosinnusTagObjectBookmarkSerializer)

    @swagger_auto_schema(method='get', responses={'200': CosinnusCalendarEventReflectSerializer})
    @swagger_auto_schema(
        methods=['patch', 'post'],
        request_body=CosinnusCalendarEventReflectSerializer,
    )
    @action(
        detail=True,
        methods=['get', 'patch', 'post'],
        permission_classes=[CosinnusCalendarPermissions],
    )
    def reflections(self, request, group_id, pk=None):
        """API to handle event reflection in user groups"""
        return self.detail_action_response(request, CosinnusCalendarEventReflectSerializer)


class CosinnusCalendarSyncedEventsViewSet(
    ViewSetActionMixin,
    CosinnusCalendarListDateRangeQueryParamsMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """
    Viewset for synced private events for the v3 calendar app.
    """

    renderer_classes = (
        CosinnusAPIFrontendJSONResponseRenderer,
        BrowsableAPIRenderer,
    )
    lookup_field = 'nextcloud_calendar_uid'
    serializer_class = CosinnusCalendarSyncedEventSerializer
    permission_classes = (IsCosinnusGroupUser,)
    pagination_class = None
    data_range_params_required = False

    group = None

    def get_serializer_class(self):
        """Use different serializer for list action."""
        if self.action == 'list':
            return CosinnusCalendarSyncedEventListSerializer
        return self.serializer_class

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['group'] = self.group
        return context

    def initial(self, request, *args, **kwargs):
        # get group from slug
        group_id = kwargs.get('group_id')
        self.group = get_cosinnus_group_model().objects.filter(is_active=True, pk=group_id).first()
        if not self.group:
            raise NotFound()
        return super().initial(request, *args, **kwargs)

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # queryset just for schema generation metadata
            return Event.objects.none()
        queryset = Event.objects.filter(group=self.group)
        queryset = queryset.prefetch_related('media_tag', 'attendances')
        queryset = queryset.filter(
            media_tag__visibility=BaseTagObject.VISIBILITY_GROUP,
            state=Event.STATE_SYNCHRONIZED_EVENT,
            is_hidden_group_proxy=False,
        ).exclude(
            nextcloud_calendar_uid=None,
        )
        if self.action == 'list':
            # apply query parameters
            queryset = self.filter_by_date_range_query_params(queryset)
        return queryset

    def get_object(self):
        event = super().get_object()
        # check that the event belongs to the group referenced in the url
        if event.group_id != self.group.id:
            raise NotFound()
        return event

    @swagger_auto_schema(method='get', responses={'200': CosinnusCalendarEventAttendanceWriteSerializer})
    @swagger_auto_schema(
        method='post',
        request_body=CosinnusCalendarEventAttendanceWriteSerializer,
    )
    @action(
        detail=True,
        methods=['get', 'post'],
        permission_classes=[IsCosinnusGroupUser],
    )
    def attendance(self, request, group_id, nextcloud_calendar_uid):
        """
        Set event attendance for request user.
        The states are: null: "not selected", 0: "not going", 1: "maybe going", 2: "going"
        Note: Implemented as extra action and not a field in the event serializer, because of different permissions.
              Users with only read permissions to the event should be able to set it.
        """
        return self.detail_action_response(request, CosinnusCalendarEventAttendanceWriteSerializer)

    @swagger_auto_schema(method='get', responses={'200': CosinnusCalendarEventBBBRoomSerializer})
    @swagger_auto_schema(
        methods=['patch', 'post'],
        request_body=CosinnusCalendarEventBBBRoomSerializer,
    )
    @action(
        detail=True,
        methods=['get', 'patch', 'post'],
        permission_classes=[IsCosinnusGroupUser],
    )
    def bbb_room(self, request, group_id, nextcloud_calendar_uid):
        """BBB Room and conference settings API."""
        return self.detail_action_response(request, CosinnusCalendarEventBBBRoomSerializer, partial=True)

    @swagger_auto_schema(responses={'200': CosinnusCalendarBBBRoomUrlsSerializer})
    @action(
        detail=True,
        methods=['get'],
        permission_classes=[IsCosinnusGroupUser],
    )
    def bbb_room_urls(self, request, group_id, nextcloud_calendar_uid):
        """API for BBB room Urls, used for periodic pull during BBB room creation"""
        return self.detail_action_response(request, CosinnusCalendarBBBRoomUrlsSerializer)

    @swagger_auto_schema(methods=['post', 'put'], request_body=CosinnusCalendarSynceRequiredSerializer)
    @action(
        detail=False,
        methods=['post', 'put'],
        permission_classes=[IsCosinnusGroupUser],
    )
    def sync_required(self, request, group_id):
        """API to inform the Backend that a Caldav sync is required due to changes to internal events."""
        # TODO: unused feature, keeping as there is an issue open for this.
        # return self.detail_action_response(request, CosinnusCalendarSynceRequiredSerializer)
        return Response(status=status.HTTP_404_NOT_FOUND)


class CalendarRepairMembershipView(APIView):
    """
    Attempts to repair a missing or faulty user group membership in the nextcloud group for the given CosinnusGroup.
    Also re-shares the nextcloud calendar for the group.
    """

    renderer_classes = (
        CosinnusAPIFrontendJSONResponseRenderer,
        BrowsableAPIRenderer,
    )
    permission_classes = (IsCosinnusGroupUser,)

    group = None

    RATELIMIT_CALENDER_REPAIR_CACHE_KEY = 'cosinnus/core/v3/calendar/repair/userid/%d/groupid/%d/'
    RATELIMIT_CALENDER_REPAIR_SECONDS = 60

    def initial(self, request, *args, **kwargs):
        # get group
        group_id = kwargs.get('group_id')
        self.group = get_cosinnus_group_model().objects.filter(is_active=True, pk=group_id).first()
        if not self.group:
            raise NotFound()
        return super().initial(request, *args, **kwargs)

    @swagger_auto_schema(
        responses={
            200: openapi.Response(
                description='Success.',
                examples={
                    'application/json': {
                        'data': {'status': 'ok'},
                        'version': COSINNUS_VERSION,
                        'timestamp': 1658414865.057476,
                    }
                },
            ),
            403: openapi.Response(
                description='Bad Request',
                examples={
                    'application/json': {
                        'data': {'detail': 'Rate-limited.'},
                        'version': COSINNUS_VERSION,
                        'timestamp': 1658414865.057476,
                    }
                },
            ),
            503: openapi.Response(
                description='Internal cloud error',
                examples={
                    'application/json': {
                        'data': {'error': 'Internal cloud error'},
                        'version': COSINNUS_VERSION,
                        'timestamp': 1658414865.057476,
                    }
                },
            ),
        }
    )
    def post(self, request, group_id):
        error_response = None
        if not is_calendar_enabled_for_group(self.group):
            error_response = Response(
                status=status.HTTP_403_FORBIDDEN, data={'detail': 'Calendar not enabled for group.'}
            )
        if not self.group.is_active or 'cosinnus_event' in self.group.get_deactivated_apps():
            error_response = Response(
                status=status.HTTP_403_FORBIDDEN, data={'detail': 'Group or group event app is not active.'}
            )
        if not self.group.nextcloud_group_id or not self.group.nextcloud_calendar_url:
            error_response = Response(
                status=status.HTTP_403_FORBIDDEN, data={'detail': 'Calendar not initialized for group.'}
            )

        # log this so we can track the number of repairs happening
        extra = {
            'user_id': request.user.id,
            'group_id': group_id,
        }
        # add info if we blocked the actual repair
        if error_response:
            extra['error_that_prevented_repair'] = error_response.data['detail']
        logger.warning(
            'Info: CalendarRepairMembershipView has been called to repair a group membership',
            extra=extra,
        )

        if error_response:
            return error_response

        # check the cache for a rate limit for this user
        cache_key = self.RATELIMIT_CALENDER_REPAIR_CACHE_KEY % (request.user.id, self.group.id)
        is_rate_limited = bool(cache.get(cache_key, False))
        if is_rate_limited:
            return Response(status=status.HTTP_403_FORBIDDEN, data={'error': 'Rate-limited.'})

        # set cache rate limit before repair attempt so we don't overwhelm the cloud with failing requests
        cache.set(cache_key, True, self.RATELIMIT_CALENDER_REPAIR_SECONDS)

        nc_uid = get_nc_user_id(request.user)
        nc_group_id = self.group.nextcloud_group_id

        try:
            # add user to NC group. group member checks have been done by permission_classes `IsCosinnusGroupUser`.
            nextcloud.add_user_to_group(nc_uid, nc_group_id)

            # re-do calendar share for the group. will have no effect if the calendar is properly shared already
            calendar = NextcloudCaldavConnection()
            calendar.group_calendar_share(self.group)
        except Exception as e:
            logger.error(
                'Error: CalendarRepairMembershipView had an error when trying to repair a group membership',
                extra={
                    'exception': str(e),
                    'user_id': request.user.id,
                    'group_id': group_id,
                },
            )
            return Response(status=status.HTTP_503_SERVICE_UNAVAILABLE, data={'error': 'Internal cloud error'})

        return Response(data={'status': 'ok'})

# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import copy
import logging
from builtins import object

import django
import six
from annoying.functions import get_object_or_None
from django.apps import apps
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction
from django.db.models import JSONField
from django.db.models.signals import class_prepared, post_save
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.crypto import get_random_string
from django.utils.encoding import force_str
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from django_countries.fields import CountryField
from django_prometheus.models import ExportModelOperationsMixin
from haystack.query import SearchQuerySet
from timezone_field import TimeZoneField

from cosinnus.conf import settings
from cosinnus.conf import settings as cosinnus_settings
from cosinnus.core import signals
from cosinnus.core.mail import send_mail_or_fail_threaded
from cosinnus.dynamic_fields.dynamic_fields import CosinnusDynamicFieldsModelMixin
from cosinnus.models import BaseTagObject
from cosinnus.models.group import CosinnusPortal, CosinnusPortalMembership
from cosinnus.models.managed_tags import CosinnusManagedTag, CosinnusManagedTagAssignmentModelMixin
from cosinnus.models.membership import MEMBER_STATUS
from cosinnus.models.mixins.indexes import IndexingUtilsMixin
from cosinnus.models.mixins.translations import TranslateableFieldsModelMixin
from cosinnus.models.recommendations import RecommendationsManagerMixin
from cosinnus.models.tagged import LikeableObjectMixin, LikeObject
from cosinnus.utils.files import get_avatar_filename, image_thumbnail, image_thumbnail_url
from cosinnus.utils.group import get_cosinnus_group_model, get_default_user_group_ids
from cosinnus.utils.html import convert_html_to_plaintext
from cosinnus.utils.urls import group_aware_reverse
from cosinnus.utils.user import filter_active_users, get_newly_registered_user_email, is_user_active
from cosinnus.views.facebook_integration import FacebookIntegrationUserProfileMixin
from cosinnus_deck.models import DeckMigrationMixin

logger = logging.getLogger('cosinnus')

# if a user profile has this settings, its user has not yet confirmed a new email
# address and this long is bound to his old email (or to a scrambled, unusable one if they just registered)
PROFILE_SETTING_EMAIL_TO_VERIFY = 'email_to_verify'
PROFILE_SETTING_EMAIL_VERFICIATION_TOKEN = 'email_verification_pwd'
# a user with the following settings has not set an initial password yet.
# the user can only loginwith the given token and is redirected to the `set password view`
PROFILE_SETTING_PASSWORD_NOT_SET = 'password_not_set'
# a datetime for when the last initial login token was sent for a user account without a password
PROFILE_SETTING_LOGIN_TOKEN_SENT = 'login_token_sent'
# a list of urls to redirect the user to on next page hit (only first in list), enforced by middleware
PROFILE_SETTING_REDIRECT_NEXT_VISIT = 'redirect_next'
# first login datetime, used to determine if user first logged in
PROFILE_SETTING_FIRST_LOGIN = 'first_login'
PROFILE_SETTING_ROCKET_CHAT_ID = 'rocket_chat_id'
PROFILE_SETTING_ROCKET_CHAT_USERNAME = 'rocket_chat_username'
PROFILE_SETTING_ROCKET_CHAT_CONTACT_GROUP_ROOM = 'rocket_chat_contact_group_room__%d'  # arg %d: group.id
PROFILE_SETTING_WORKSHOP_PARTICIPANT = 'is_workshop_participant'
PROFILE_SETTING_WORKSHOP_PARTICIPANT_NAME = 'workshop_participant_name'
PROFILE_SETTING_COSINUS_OAUTH_LOGIN = 'has_logged_in_with_cosinnus_oauth'
PROFILE_SETTING_PERSONAL_DASHBOARD_WIDGETS = 'dashboard_widgets'
PROFILE_SETTING_DISMISSED_GETTING_STARTED_ACTIONS = 'getting_started_actions_dismissed'
# hex color code for user's chosen avatar background color
PROFILE_SETTINGS_AVATAR_COLOR = 'avatar_color'
# a timestamp used to force the logout all older user sessions
PROFILE_SETTING_FORCE_LOGOUT_TIMESTAMP = 'force_logout_timestamp'
# contact info JSON pairs for the frontend API
# example: [{type: "email|phone_number|url", value: "mail@mail.com"}, ...]
PROFILE_DYNAMIC_FIELDS_CONTACTS = 'contact_infos'


class BaseUserProfileManager(models.Manager, RecommendationsManagerMixin):
    use_for_related_fields = True

    # the minimum number of recommendations to return for RecommendationsManagerMixin
    RECOMMENDATIONS_MINIMUM = 10

    def get_for_user(self, user):
        """
        Return the user profile for a given user.

        :param user: Either an int which defines the user's primary key or a
            model instance.
        :return: The user profile for the given model. The concrete subclass of
            ``BaseUserProfile`` as defined by ``COSINNUS_USER_PROFILE_MODEL``.
        :raise TypeError: If user is neither an int nor a model.
        """
        if isinstance(user, int):
            return self.get(user_id=user)
        if isinstance(user, models.Model):
            try:
                profile = self.get(user_id=user.id)
            except get_user_profile_model().DoesNotExist:
                profile = self.create(user_id=user.id)
            return profile
        raise TypeError('user must be of type int or Model but is %s' % type(user))

    def _get_recommendations_from_index(self, user):
        profile = user.cosinnus_profile
        MAX_RECOMMENDATIONS = 10
        MAX_DISTANCE_CANDIDATES = 100

        from cosinnus.forms.search import filter_searchqueryset_for_portal, filter_searchqueryset_for_read_access

        sqs = SearchQuerySet().models(get_user_profile_model()).more_like_this(profile)
        sqs = filter_searchqueryset_for_read_access(sqs, user)
        sqs = filter_searchqueryset_for_portal(sqs, portals=[CosinnusPortal.get_current().id])

        # TODO filter for location, but don't do this for users, only for events etc
        do_rank_location = False

        # filter for location if user has one in its profile
        if (
            do_rank_location
            and sqs.count() > 0
            and profile.media_tag
            and profile.media_tag.location_lat
            and profile.media_tag.location_lon
        ):
            import math

            from django.contrib.gis.geos import Point

            user_location_point = Point(profile.location_lon, profile.location_lat)
            sqs = sqs.distance('location', user_location_point)
            # use only the top 100 or so candidates
            candidates = sqs[:MAX_DISTANCE_CANDIDATES]

            # Re-score in Python by distance: Combines Haystack relevance score with exponential decay
            def calculate_combined_score(result):
                relevance_score = result.score or 1.0
                km = result.distance.km if result.distance else 0
                # Exponential decay multiplier (halves score roughly every 50 km)
                location_multiplier = math.exp(-km / 72.0)
                return relevance_score * location_multiplier

            candidates = sorted(candidates, key=calculate_combined_score, reverse=True)
        else:
            candidates = sqs[:MAX_RECOMMENDATIONS]

        # TODO select found search profiles for simplicity
        profile_queryset = self.prefetch_related('user')

        profile_queryset = profile_queryset.filter(id__in=[sqs_profile.pk for sqs_profile in candidates])
        # reorder the model instances in the same order as the sqs candidates
        profile_map = dict([(profile.pk, profile) for profile in profile_queryset])
        # FIXME later on use a recommendation serializer that can handle both userprofiles and searched user indexes

        # return userprofile instances in the same order of their index results and attach their score for debugging
        returned_items = []
        for sqs_profile in candidates:
            item = profile_map.get(int(sqs_profile.pk))
            setattr(item, 'score', sqs_profile.score)
            returned_items.append(item)
        return returned_items

    def _get_recommendations_from_db(self, user):
        # prefetch user
        queryset = self.prefetch_related('user')

        # exclude self
        queryset = queryset.exclude(user_id=user.pk)

        # filter active user
        queryset = filter_active_users(queryset, filter_on_user_profile_model=True)

        # exclude empty description
        queryset = queryset.exclude(description=None).exclude(description='')

        # exclude users without avatar
        queryset = queryset.exclude(avatar='')

        # check visibility for "logged-in"
        queryset = queryset.filter(media_tag__visibility__gte=BaseTagObject.VISIBILITY_GROUP)

        # order by signup date
        queryset = queryset.order_by('-user__date_joined')

        return queryset


@six.python_2_unicode_compatible
class BaseUserProfile(
    ExportModelOperationsMixin('UserProfile'),
    IndexingUtilsMixin,
    FacebookIntegrationUserProfileMixin,
    CosinnusDynamicFieldsModelMixin,
    TranslateableFieldsModelMixin,
    LikeableObjectMixin,
    CosinnusManagedTagAssignmentModelMixin,
    DeckMigrationMixin,
    models.Model,
):
    """
    This is a base user profile used within cosinnus. To use it, create your
    own model inheriting from this model.

    .. code-block:: python

        from django.db import models
        from cosinnus.models.profile import BaseUserProfile

        class MyUserProfile(BaseUserProfile):
            myfield = models.CharField('myfield', max_length=10)

    Additionally set the settings variable ``COSINNUS_USER_PROFILE_MODEL`` to
    the dotted model path (myapp.MyUserProfile). This works the same way as
    Django's custom user model.

    To get a user's profile e.g in a view use the ``get_for_user()`` method
    on the manager:

    .. code-block:: python

        from myapp.models import MyUserProfile

        def myview(request):
            user = request.user
            profile = MyUserProfile.objects.get_for_user(user)
    """

    # if this or any extending profile models define additional username fields,
    # such as middle name, list the field names here
    ADDITIONAL_USERNAME_FIELDS = []

    if settings.COSINNUS_TRANSLATED_FIELDS_ENABLED:
        translateable_fields = ['description', 'dynamic_fields']
        try:
            translatable_dynamic_fields = settings.COSINNUS_USERPROFILE_EXTRA_FIELDS_TRANSLATED_FIELDS
            dynamic_fields_settings = settings.COSINNUS_USERPROFILE_EXTRA_FIELDS
        except AttributeError:
            pass

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, editable=False, related_name='cosinnus_profile', on_delete=models.CASCADE
    )
    # whether this user's email address has been verified. non-verified users do not receive emails
    email_verified = models.BooleanField(
        _('Email verified'),
        default=False,
        db_index=True,
        help_text=_(
            "Whether this user's email address has been verified. Non-verified users do not "
            'receive emails and depending on portal settings, may not create certain public content.'
        ),
    )
    account_verified = models.BooleanField(
        _('Account verified'),
        default=True,
        db_index=False,
        help_text=_(
            'Whether admin approval for newly registered accounts has been given that this user may '
            'post in the Forum and other autojoin groups.'
        ),
    )
    tos_accepted = models.BooleanField(verbose_name=_('ToS accepted'), default=False, db_index=True)

    avatar = models.ImageField(_('Avatar'), null=True, blank=True, upload_to=get_avatar_filename)
    is_avatar_generated = models.BooleanField(_('Avatar is generated'), default=False)
    description = models.TextField(verbose_name=_('Description'), blank=True, null=True)
    media_tag = models.OneToOneField(
        settings.COSINNUS_TAG_OBJECT_MODEL, blank=True, null=True, editable=False, on_delete=models.SET_NULL
    )
    website = models.URLField(_('Website'), max_length=200, blank=True, null=True)
    language = models.CharField(_('Language'), max_length=2, choices=settings.LANGUAGES, default='de')
    # display and inclusion in forms is dependent on setting `COSINNUS_USER_SHOW_MAY_BE_CONTACTED_FIELD`
    may_be_contacted = models.BooleanField(_('May be contacted'), default=False)

    # UI and other preferences and extra settings for the user account
    settings = JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    dynamic_fields = JSONField(
        default=dict,
        blank=True,
        encoder=DjangoJSONEncoder,
        verbose_name=_('Dynamic extra fields'),
        help_text=(
            'Extra userprofile fields for each portal, as defined in `settings.COSINNUS_USERPROFILE_EXTRA_FIELDS`'
        ),
    )
    inactivity_notification_sent_at = models.DateTimeField(
        _('Inactivity notification sent at'),
        default=None,
        blank=True,
        null=True,
    )
    scheduled_for_deletion_at = models.DateTimeField(
        _('Scheduled for Deletion at'),
        default=None,
        blank=True,
        null=True,
        help_text=_(
            'The date this profile is scheduled for deletion. Will be deleted after this date (ONLY IF the user '
            'account is set to inactive!)'
        ),
    )
    deletion_triggered_by_self = models.BooleanField(_('Deletion triggered by self'), default=False, editable=False)

    # Note: - get-access this property only through `user.is_guest`, and not through `user.cosinnus_profile.is_guest`!
    #       - to set, use user.cosinnus_profile.is_guest = ...
    # Guest user account relations, should be in auth.User but since we're not extending that, it's here.
    # a user with `is_guest=True` has very restricted site access, has no email and their account is destroyed
    # when they end the session by logging out, or their `guest_access_object` relation has been set to null
    # (no matter whether the relation has been set to null manually or the object was deleted)
    _is_guest = models.BooleanField(
        _('Is guest user'),
        default=False,
        editable=False,
        help_text='If this is True and "guest_access_object" is set to None, the user will be deleted!',
    )
    guest_access_object = models.ForeignKey(
        'cosinnus.UserGroupGuestAccess', related_name='guest_users', null=True, on_delete=models.SET_NULL
    )

    managed_tag_assignments = GenericRelation('cosinnus.CosinnusManagedTagAssignment')

    objects = BaseUserProfileManager()

    # These fields will not be included in `get_optional_fields()` and `get_optional_fieldnames()`.
    SKIP_FIELDS = [
        'id',
        'user',
        'user_id',
        'media_tag',
        'media_tag_id',
        'settings',
        'managed_tag_assignments',
        'likes',
        'inactivity_notification_sent_at',
        'scheduled_for_deletion_at',
        'deletion_triggered_by_self',
        '_is_guest',
        'guest_access_object',
        'tos_accepted',
        'email_verified',
        'account_verified',
        'is_avatar_generated',
        'inactivity_notification_sent_at',
        'scheduled_for_deletion_at',
    ] + getattr(cosinnus_settings, 'COSINNUS_USER_PROFILE_ADDITIONAL_FORM_SKIP_FIELDS', [])

    # this indicates that objects of this model are in some way always visible by registered users
    # on the platform, no matter their visibility settings, and thus subject to moderation
    cosinnus_always_visible_by_users_moderator_flag = True

    # User deck migration can be rerun after success (DeckMigrationMixin parameter)
    deck_migration_rerun_allowed = True

    _settings = None

    class Meta(object):
        abstract = True

    def __init__(self, *args, **kwargs):
        super(BaseUserProfile, self).__init__(*args, **kwargs)
        self._settings = copy.deepcopy(self.settings)
        self._dynamic_fields = copy.deepcopy(self.dynamic_fields)
        self._avatar_name = self.avatar.name

    def __str__(self):
        return six.text_type(self.user)

    @property
    def is_guest(self):
        """Block access to `is_guest` as it should only be called on the related user instance.
        This is so that during user/profile creation, the is_guest property can already be patched
        so that model creation hooks properly see the guest status of a user from the start on."""
        raise Exception('Access `user.is_guest` instead of `user.cosinnus_profile.is_guest` when getting the property!')

    @is_guest.setter
    def is_guest(self, value):
        self._is_guest = value

    def get_icon(self):
        """Returns the font-awesome icon specific to this object type"""
        return 'fa-user'

    def get_full_name(self, force=False):
        """Print the full user name, or an "inactive" placeholder for inactive users.
        @param force: if True, will always print the user name, even if they are inactive."""
        user = self.user
        if not user.is_active and not force:
            return str(_('(Deleted User)'))
        full_name = '%s %s' % (user.first_name, user.last_name)
        full_name = full_name.strip()
        if user.is_guest:
            full_name = f'({_("Guest")}) {full_name}'
        return full_name

    def get_extended_full_name(self):
        """Stub extended username, including possible titles, middle names, etc"""
        return self.get_full_name()

    def get_external_full_name(self):
        """Return the display name that external services like
        nextcloud and rocketchat receive for this user"""
        display_name_func = settings.COSINNUS_EXTERNAL_USER_DISPLAY_NAME_FUNC
        if display_name_func is not None and callable(display_name_func):
            return display_name_func(self.user)
        return self.get_full_name()

    def get_full_name_in_mail(self):
        """Return the display name for use as sender name when sending emails"""
        display_name_func = settings.COSINNUS_EMAIL_USER_DISPLAY_NAME_FUNC
        if display_name_func is not None and callable(display_name_func):
            return display_name_func(self.user)
        return self.get_full_name()

    def save(self, *args, **kwargs):
        created = bool(self.pk is None)
        # sanity check for missing media_tag:
        if not self.media_tag:
            from cosinnus.models.tagged import get_tag_object_model

            media_tag = get_tag_object_model()._default_manager.create()
            self.media_tag = media_tag

        existing = None
        try:
            existing = self._meta.model._default_manager.get(user=self.user)
            # workaround for http://goo.gl/4I8Ok
            self.id = existing.id  # force update instead of insert
        except ObjectDoesNotExist:
            pass

        # we add a validate_unique here to double-check unique constraints for direct edits on the
        # JSON field values in `dynamic_fields` via CosinnusDynamicFieldsModelMixin
        self.validate_unique()

        super(BaseUserProfile, self).save(*args, **kwargs)

        if created:
            # send creation signal
            signals.userprofile_created.send(sender=self, profile=self)

        # manual indexing sanity: remove inactive users from index
        if not is_user_active(self.user):
            self.remove_index()

        # send a copy of the ToS to the User via email?
        if settings.COSINNUS_SEND_TOS_AFTER_USER_REGISTRATION and self.user and self.user.email:
            if self.tos_accepted and (not existing or not existing.tos_accepted):
                tos_content = mark_safe(strip_tags(render_to_string('nutzungsbedingungen_content.html')))
                data = {
                    'user': self.user,
                    'site_name': _(settings.COSINNUS_BASE_PAGE_TITLE_TRANS),
                    'domain_url': CosinnusPortal.get_current().get_domain(),
                    'tos_content': tos_content,
                }
                subj_user = '%s - %s' % (_('Terms of Service'), data['site_name'])
                send_mail_or_fail_threaded(
                    get_newly_registered_user_email(self.user),
                    subj_user,
                    'cosinnus/mail/user_terms_of_services.html',
                    data,
                )

        # trigger avatar updated signal
        if not created and self._avatar_name != self.avatar.name:
            signals.userprofile_avatar_updated.send(sender=self.__class__, profile=self)

        self._settings = copy.deepcopy(self.settings)
        self._dynamic_fields = copy.deepcopy(self.dynamic_fields)
        self._avatar_name = self.avatar.name

    def get_absolute_url(self):
        return group_aware_reverse('cosinnus:profile-detail', kwargs={'username': self.user.username})

    def get_unique_identifier(self):
        """Returns a string that can be used to uniquely differentiate a user from another,
        even if they have the same names and avatars.
        As a fast solution, will right now simply display the URL fragment to the user's profile."""
        user_id_fragment = self.get_absolute_url().split('/', 3)[-1]
        return f'@{user_id_fragment.replace("/", "-", 1)[:-1]}'  # -> @user-6 etc.

    @classmethod
    def get_optional_fieldnames(cls):
        """
        Iterates over all fields defined in the user profile and returns a list
        of field names.

        The list will only contain those fields not listed in ``SKIP_FIELDS``.
        """
        return list(set([f.name for f in cls._meta.get_fields()]) - set(cls.SKIP_FIELDS))

    def get_optional_fields(self):
        """
        Iterates over all fields defined in the user profile and returns a list
        of dicts with the keys ``name`` and ``value``.

        The list will only contain those fields not listed in ``SKIP_FIELDS``.
        """
        all_fields = [f.name for f in self._meta.get_fields()]
        optional_fields = []
        for name in all_fields:
            if name in self.SKIP_FIELDS:
                continue
            value = getattr(self, name, None)
            if value:
                field = self._meta.get_field(name)
                optional_fields.append(
                    {
                        'name': field.verbose_name,
                        'value': value,
                    }
                )
        return optional_fields

    @property
    def cosinnus_groups(self):
        """Returns all groups this user is a member or admin of"""
        return get_cosinnus_group_model().objects.get_for_user(self.user)

    @property
    def cosinnus_groups_pks(self):
        """Returns all group ids this user is a member or admin of"""
        return get_cosinnus_group_model().objects.get_for_user_pks(self.user)

    @property
    def cosinnus_projects(self):
        """Returns all projects this user is a member or admin of"""
        from cosinnus.models.group_extra import CosinnusProject

        return CosinnusProject.objects.get_for_user(self.user)

    @property
    def cosinnus_societies(self):
        """Returns all societies this user is a member or admin of"""
        from cosinnus.models.group_extra import CosinnusSociety

        return CosinnusSociety.objects.get_for_user(self.user)

    @property
    def cosinnus_conferences(self):
        """Returns all conferences this user is a member or admin of"""
        from cosinnus.models.group_extra import CosinnusConference

        return CosinnusConference.objects.get_for_user(self.user)

    def get_deactivated_groups(self):
        """Returns a QS of all (untyped) deactivated groups for this user"""
        return get_cosinnus_group_model().objects.get_deactivated_for_user(self.user)

    @property
    def has_deactivated_groups(self):
        """Returns True if the user has any deactivated groups they can re-activate"""
        return self.get_deactivated_groups().count() > 0

    @property
    def avatar_url(self):
        return self.avatar.url if self.avatar else None

    def get_avatar_thumbnail(self, size=(80, 80)):
        return image_thumbnail(self.avatar, size)

    def get_avatar_thumbnail_url(self, size=(80, 80)):
        return image_thumbnail_url(self.avatar, size) or static('images/jane-doe-small.png')

    def get_image_field_for_icon(self):
        return self.avatar or static('images/jane-doe.png')

    def media_tag_object(self):
        key = '_media_tag_cache'
        if not hasattr(self, key):
            setattr(self, key, self.media_tag)
        return getattr(self, key)

    def get_media_tag_fields_rendered(self, request=None):
        """Returns the rendered HTML of the userprofile's media tag fields detail template snippet"""
        data = {
            'object': self,
            'SETTINGS': settings,
        }
        return render_to_string('cosinnus/media_tags_userprofile_readonly.html', data, request=request)

    def get_dynamic_fields_rendered(self, request=None):
        """Returns the rendered HTML of the userprofile's dynamic fields detail template snippet"""
        data = {
            'profile': self,
            'profile_values': self.dynamic_fields,
            'labels': settings.COSINNUS_USERPROFILE_EXTRA_FIELDS,
            'SETTINGS': settings,
            'COSINNUS_MANAGED_TAG_LABELS': CosinnusManagedTag.labels,
        }
        return render_to_string('cosinnus/user/user_profile_dynamic_fields.html', data, request=request)

    def get_dynamic_fields_rendered_plaintext(self, request=None):
        """Returns a text-only version of the dynamic profile fields for this userprofile"""
        return convert_html_to_plaintext(self.get_dynamic_fields_rendered(request=request))

    def get_dynamic_fields_rendered_plaintext_for_index(self, request=None):
        """Returns a text-only version of the dynamic profile fields for this userprofile
        for use in search indexes.
        Will include all rendered versions of all languages, so that both translated fields
        and also their translated labels are included in each language."""
        cur_language = translation.get_language()
        if settings.COSINNUS_TRANSLATED_FIELDS_ENABLED:
            languages = [lang_tuple[0] for lang_tuple in settings.LANGUAGES]
        else:
            languages = [cur_language]
        plaintext = ''
        try:
            for language in languages:
                translation.activate(language)
                plaintext += ' \n ' + convert_html_to_plaintext(self.get_dynamic_fields_rendered(request=request))
        finally:
            translation.activate(cur_language)
        return plaintext

    def get_description_plaintext_for_index(self):
        """Returns a text-only version of the description of this userprofile
        for use in search indexes.
        Will include all rendered versions of all languages, so that all language versions are
        included."""
        cur_language = translation.get_language()
        if settings.COSINNUS_TRANSLATED_FIELDS_ENABLED:
            languages = [lang_tuple[0] for lang_tuple in settings.LANGUAGES]
        else:
            languages = [cur_language]
        plaintext = ''
        try:
            for language in languages:
                translation.activate(language)
                # this triggers retrieving the translated field
                plaintext += ' \n ' + str(self['description'])
        finally:
            translation.activate(cur_language)
        return plaintext

    def add_redirect_on_next_page(self, resolved_url, message=None, priority=False):
        """Adds a redirect-page to the user's settings redirect list.
        A middleware enforces that the user will be redirected to the first URL in the list on the next page hit.
        @param message: (optional) Can be a string, that will be displayed as success-message at redirect time.
                         i18n u_gettext will be applied *later, at redirect time* to this string!
        @param priority: if set to `True`, will insert the redirect as first URL, so it will be the next one in queue"""
        redirects = self.settings.get(PROFILE_SETTING_REDIRECT_NEXT_VISIT, [])
        if resolved_url not in redirects:
            if priority:
                redirects.insert(0, (resolved_url, message))
            else:
                redirects.append((resolved_url, message))
            self.settings[PROFILE_SETTING_REDIRECT_NEXT_VISIT] = redirects
            self.save()

    def pop_next_redirect(self):
        """Tries to remove the first redirect URL in the user's setting's redirect list, and return it.
        @return: A tuple (string resolved URL, message), or False if none existed."""
        redirects = self.settings.get(PROFILE_SETTING_REDIRECT_NEXT_VISIT, [])
        if not redirects:
            return False
        next_redirect = redirects.pop(0)
        if next_redirect:
            self.settings[PROFILE_SETTING_REDIRECT_NEXT_VISIT] = redirects
            self.save(update_fields=['settings'])
            return next_redirect
        return False

    def get_new_rocket_username(self):
        """Builds rocket username based upon first and last name (or ID if not given)"""
        user = self.user
        if user.first_name or user.last_name:
            username = '.'.join(filter(None, [slugify(user.first_name), slugify(user.last_name)]))
        else:
            username = str(user.id)
        # always append the actual user id to always have a unique name
        username += '-' + str(user.id)
        return username

    @property
    def rocket_username(self):
        """Retrieves rocket username from profile settings."""
        if self.user.is_guest:
            return ''
        return self.settings.get(PROFILE_SETTING_ROCKET_CHAT_USERNAME, '')

    @rocket_username.setter
    def rocket_username(self, username):
        """Sets new username for Rocket.Chat"""
        self.settings[PROFILE_SETTING_ROCKET_CHAT_USERNAME] = username

    @property
    def rocket_user_email(self):
        """Returns the email that rocketchat should use for this user.
        Rocket should only ever be given the user's email through this getter.
        Depending on the verification status of the user account,
        this email might be a fake @wechange email instead of the real account's email
        because rocketchat can just not behave and never send emails, and the "mail is verified"
        feature is broken and still sends out emails. We have to prevent that for unverified mails."""
        portal = CosinnusPortal.get_current()
        if portal.email_needs_verification and not self.email_verified:
            return f'unverified_rocketchat_{portal.slug}_{portal.id}_{self.user.id}@wechange.de'
        return self.user.email.lower()

    def get_users_rocket_contact_room_name_for_group(self, group):
        """If a user has contacted the given group before, return the rocketchat private channel
        name that was used for the contact.
        @return: str group name or None"""
        if not group:
            return None
        room_settings_key = PROFILE_SETTING_ROCKET_CHAT_CONTACT_GROUP_ROOM % group.id
        return self.settings.get(room_settings_key, None)

    def set_users_rocket_contact_room_name_for_group(self, group, room_name):
        """Set the rocketchat private channel name used by the user for contacting the given group.
        @return: str group name or None"""
        if not group or not room_name:
            return
        room_settings_key = PROFILE_SETTING_ROCKET_CHAT_CONTACT_GROUP_ROOM % group.id
        self.settings[room_settings_key] = room_name
        type(self).objects.filter(pk=self.pk).update(settings=self.settings)  # save silently

    def delete_users_rocket_contact_room_name_for_group(self, group):
        """Set the rocketchat private channel name used by the user for contacting the given group.
        @return: str group name or None"""
        if not group:
            return
        room_settings_key = PROFILE_SETTING_ROCKET_CHAT_CONTACT_GROUP_ROOM % group.id
        del self.settings[room_settings_key]
        type(self).objects.filter(pk=self.pk).update(settings=self.settings)  # save silently

    @property
    def workshop_user_name(self):
        return self.settings.get(PROFILE_SETTING_WORKSHOP_PARTICIPANT_NAME)

    @property
    def readable_workshop_user_name(self):
        settings_name = self.settings.get(PROFILE_SETTING_WORKSHOP_PARTICIPANT_NAME)
        return settings_name.split('__')[-1]

    @property
    def is_workshop_participant(self):
        return self.settings.get(PROFILE_SETTING_WORKSHOP_PARTICIPANT, False)

    @property
    def get_last_login_token_sent(self):
        return self.settings.get(PROFILE_SETTING_LOGIN_TOKEN_SENT, None)

    @property
    def force_logout_timestamp(self):
        return self.settings.get(PROFILE_SETTING_FORCE_LOGOUT_TIMESTAMP, None)

    def force_logout_user(self, keep_session=None, save=True):
        """Log out all user sessions from the portal and RocketChat.
        :param keep_session:  If a session is passed it remains logged in.
        :param save: If true the profile is saved
        """
        logout_timestamp = timezone.now().timestamp()
        self.settings[PROFILE_SETTING_FORCE_LOGOUT_TIMESTAMP] = logout_timestamp
        if save:
            self.save()
        if settings.COSINNUS_ROCKET_ENABLED:
            from cosinnus_message.integration import ROCKET_SINGLETON

            ROCKET_SINGLETON.do_user_logout(self.user)
        if keep_session:
            from cosinnus.core.middleware.cosinnus_middleware import LOGIN_TIMESTAMP_SESSION_PROPERTY_NAME

            keep_session[LOGIN_TIMESTAMP_SESSION_PROPERTY_NAME] = logout_timestamp

    @property
    def map_embed_url(self):
        url = reverse('cosinnus:map-embed')
        defaults = settings.COSINNUS_DASHBOARD_WIDGET_MAP_DEFAULTS
        if (not defaults or 'location' not in defaults) and not self.media_tag.location:
            return url
        if self.media_tag.location:
            lat = self.media_tag.location_lat
            lon = self.media_tag.location_lon
        else:
            lat = defaults['location'][0]
            lon = defaults['location'][1]
        zoom = defaults.get('zoom', 10)
        content_display = '&people=false&ideas=false&conferences=false'
        return '{}?location_lat={}&location_lon={}&zoom={}{}'.format(url, lat, lon, zoom, content_display)

    def get_user_starred_users(self):
        """Return other users that have beed starred by the profile user."""
        profile_ct = ContentType.objects.get_for_model(get_user_profile_model())
        likeobjects = LikeObject.objects.filter(user=self.user, content_type=profile_ct, starred=True)
        liked_users_ids = likeobjects.values_list('object_id', flat=True)
        liked_users = get_user_profile_model().objects.filter(id__in=liked_users_ids, user__is_active=True)
        return liked_users

    def get_user_starred_objects(self):
        """Return non-user objects liked by the profile user."""
        profile_ct = ContentType.objects.get_for_model(get_user_profile_model())
        exclude_ids = [profile_ct.id]
        liked = LikeObject.objects.filter(user=self.user, starred=True).exclude(content_type_id__in=exclude_ids)
        objects = []
        for like in liked:
            try:
                ct = ContentType.objects.get_for_id(like.content_type.id)
                obj = ct.get_object_for_this_type(pk=like.object_id)
            except Exception as e:
                logger.error(
                    'Error when trying to access a like object!',
                    extra={'exception': force_str(e), 'ct': like.content_type.id, 'obj.id': like.object_id},
                )
                continue
            # filter inactive groups
            if type(obj) is get_cosinnus_group_model() or issubclass(obj.__class__, get_cosinnus_group_model()):
                if not obj.is_active:
                    continue
            elif hasattr(obj, 'group'):
                # also filter inactive parent groups
                if not getattr(obj.group, 'is_active', False):
                    continue
            objects.append(obj)
        return objects

    @classmethod
    def get_getting_started_actions(cls, user):
        """
        Main definition of getting started actions for the user.
        Static method as used by the CosinnusPersonalDashboardGettingStartedWidget and CosinnusGettingStartedAPIView.
        """
        from cosinnus.utils.map import get_map_url_with_selected_filter_params

        profile = user.cosinnus_profile

        # actions settings, sorted as displayed in the dashboard widget
        actions = []
        if CosinnusPortal.get_current().email_needs_verification:
            actions.append(
                {
                    'action_id': 'verify_email',
                    'completed': profile.email_verified,
                    'cta_url': reverse('cosinnus:resend-email-validation'),
                }
            )

        actions.extend(
            [
                {
                    'action_id': 'set_avatar',
                    'completed': bool(profile.avatar) and not profile.is_avatar_generated,
                    'cta_url': reverse('cosinnus:v3-frontend-setup-profile'),
                },
                {
                    'action_id': 'set_about_me',
                    'completed': bool(profile.description),
                    'cta_url': reverse('cosinnus:v3-frontend-setup-profile'),
                },
                {
                    'action_id': 'set_location',
                    'completed': bool(profile.media_tag.location),
                    'cta_url': '/setup/contact',
                },
                {
                    'action_id': 'set_topics',
                    'completed': bool(profile.media_tag.topics),
                    'cta_url': '/setup/interests/',
                },
            ]
        )

        # become member action
        default_user_group_ids = get_default_user_group_ids()
        become_member_completed_qs = user.cosinnus_memberships.filter(
            group__type__in=[get_cosinnus_group_model().TYPE_PROJECT, get_cosinnus_group_model().TYPE_SOCIETY],
            status__in=MEMBER_STATUS,
        )
        become_member_completed_qs = become_member_completed_qs.exclude(group_id__in=default_user_group_ids)
        actions.extend(
            [
                {
                    'action_id': 'become_member',
                    'completed': become_member_completed_qs.exists(),
                    'cta_url': get_map_url_with_selected_filter_params(['groups', 'projects']),
                },
            ]
        )
        if settings.COSINNUS_PAYMENTS_ENABLED or settings.COSINNUS_PAYMENTS_ENABLED_ADMIN_ONLY and user.is_superuser:
            from wechange_payments.models import Subscription

            current_subscription = Subscription.get_current_for_user(user)
            contribution_completed = current_subscription.amount > 0 if current_subscription else False
            actions.append(
                {
                    'action_id': 'make_contribution',
                    'completed': contribution_completed,
                    'cta_url': reverse('wechange-payments:payment'),
                }
            )
        if settings.COSINNUS_IDEAS_ENABLED:
            actions.append(
                {
                    'action_id': 'create_idea',
                    'completed': user.ideas.exists(),
                    'cta_url': reverse('cosinnus:idea-create'),
                }
            )

        # set dismissed as stored in the profile settings
        dismissed_actions = profile.settings.get(PROFILE_SETTING_DISMISSED_GETTING_STARTED_ACTIONS, [])
        for action in actions:
            action['dismissed'] = action['action_id'] in dismissed_actions

        return actions


class UserProfile(BaseUserProfile):
    """Default implementation of the `BaseUserProfile`."""

    timezone = TimeZoneField(default='Europe/Berlin')

    class Meta(object):
        app_label = 'cosinnus'
        swappable = 'COSINNUS_USER_PROFILE_MODEL'


def get_user_profile_model():
    "Return the cosinnus user profile model that is active in this project"
    from cosinnus.conf import settings

    try:
        app_label, model_name = settings.COSINNUS_USER_PROFILE_MODEL.split('.')
    except ValueError:
        raise ImproperlyConfigured("COSINNUS_USER_PROFILE_MODEL must be of the form 'app_label.model_name'")
    user_profile_model = apps.get_model(app_label, model_name)
    if user_profile_model is None:
        raise ImproperlyConfigured(
            "COSINNUS_USER_PROFILE_MODEL refers to model '%s' that has not been installed"
            % settings.COSINNUS_USER_PROFILE_MODEL
        )
    return user_profile_model


def create_user_profile(sender, instance, created, **kwargs):
    """
    Creates (if necessary) or gets a new user profile for the given user
    instance.
    """
    upm = get_user_profile_model()
    upm.objects.get_or_create(user=instance)


if django.VERSION[:2] < (1, 7):

    def setup_user_profile_signal(sender, **kwargs):
        name = '%s.%s' % (sender._meta.app_label, sender._meta.object_name)
        if name == settings.AUTH_USER_MODEL:
            post_save.connect(create_user_profile, sender=sender, dispatch_uid='cosinnus_user_profile_post_save')

    try:
        from django.contrib.auth import get_user_model

        post_save.connect(create_user_profile, sender=get_user_model(), dispatch_uid='cosinnus_user_profile_post_save')
    except Exception:
        if settings.DEBUG:
            from traceback import print_exc

            print_exc()
        class_prepared.connect(setup_user_profile_signal)
else:
    # Django >= 1.7 supports lazy signal registration
    # https://github.com/django/django/commit/eb38257e51
    post_save.connect(
        create_user_profile, sender=settings.AUTH_USER_MODEL, dispatch_uid='cosinnus_user_profile_post_save'
    )


class GlobalUserNotificationSettingManager(models.Manager):
    """Cached acces to user notification settings"""

    _NOTIFICATION_CACHE_KEY = (
        'cosinnus/core/portal/%d/user/%d/globalnotificationsetting'  # portal_id, user_id  --> setting value (int)
    )
    _PORTAL_GROUP_NOTIFICATION_CACHE_KEY = (
        'cosinnus/core/portal/%d/user/%d/portalgroupnotificationsetting'  # portal_id, user_id  --> setting value (int)
    )
    _ROCKETCHAT_NOTIFICATION_CACHE_KEY = (
        'cosinnus/core/portal/%d/user/%d/rocketchatnotificationsetting'  # portal_id, user_id  --> setting value (int)
    )

    def get_for_user(self, user):
        """Returns the cached setting value for this user's global notification setting."""
        setting = cache.get(self._NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id))
        if setting is None:
            setting = self.get_object_for_user(user).setting
            cache.set(
                self._NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id),
                setting,
                settings.COSINNUS_GLOBAL_USER_NOTIFICATION_SETTING_CACHE_TIMEOUT,
            )
        return setting

    def get_portal_group_setting_for_user(self, user):
        """Returns the cached setting value for this user's global notification setting."""
        setting = cache.get(self._PORTAL_GROUP_NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id))
        if setting is None:
            setting = self.get_object_for_user(user).portal_group_setting
            cache.set(
                self._PORTAL_GROUP_NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id),
                setting,
                settings.COSINNUS_GLOBAL_USER_NOTIFICATION_SETTING_CACHE_TIMEOUT,
            )
        return setting

    def get_rocketchat_setting_for_user(self, user):
        """Returns the cached setting value for this user's global notification setting."""
        setting = cache.get(self._ROCKETCHAT_NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id))
        if setting is None:
            setting = self.get_object_for_user(user).rocketchat_setting
            cache.set(
                self._ROCKETCHAT_NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id),
                setting,
                settings.COSINNUS_GLOBAL_USER_NOTIFICATION_SETTING_CACHE_TIMEOUT,
            )
        return setting

    def get_object_for_user(self, user):
        """Returns the settings object for this user, creates one if it didn't exist yet.
        Will return uncached, as this should be asked for seldomly and will need to be fresh anyways"""
        try:
            obj = self.get(user=user, portal=CosinnusPortal.get_current())
        except self.model.DoesNotExist:
            obj = self.create(user=user, portal=CosinnusPortal.get_current())
        return obj

    def clear_cache_for_user(self, user):
        cache.delete(self._NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id))
        cache.delete(self._PORTAL_GROUP_NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id))
        cache.delete(self._ROCKETCHAT_NOTIFICATION_CACHE_KEY % (CosinnusPortal.get_current().id, user.id))


class GlobalUserNotificationSetting(models.Model):
    """
    A global setting for whether users want to receive mail *at all*, or in which intervals.
    """

    # do not send emails ever
    SETTING_NEVER = 0
    # send all emails and notifications immediately
    SETTING_NOW = 1
    # aggregates notifications for a daily email, sends other mail immediately
    SETTING_DAILY = 2
    # aggregates notifications for a weekly email, sends other mail immediately
    SETTING_WEEKLY = 3
    # notifications are sent out based on settings for each project/group, sends other mail immediately
    SETTING_GROUP_INDIVIDUAL = 4

    # choices for portal-wide default-groups
    PORTAL_GROUP_SETTING_CHOICES = (
        (
            SETTING_NEVER,
            pgettext_lazy(
                'answer to "i wish to receive email notifications:"', 'Never (we will not send you any emails)'
            ),
        ),
        (
            SETTING_NOW,
            pgettext_lazy(
                'answer to "i wish to receive email notifications:"', 'Immediately (an individual email per event)'
            ),
        ),
        (SETTING_DAILY, pgettext_lazy('answer to "i wish to receive email notifications:"', 'In a Daily Report')),
        (SETTING_WEEKLY, pgettext_lazy('answer to "i wish to receive email notifications:"', 'In a Weekly Report')),
    )

    # choices for user-created groups, acts as a global cut-off switch to disable all notifications
    # same choices as PORTAL_GROUP_SETTING_CHOICES + one choice for individual settings per group
    SETTING_CHOICES = PORTAL_GROUP_SETTING_CHOICES + (
        (
            SETTING_GROUP_INDIVIDUAL,
            pgettext_lazy(
                'answer to "i wish to receive email notifications:"', 'Individual settings for each Project/Group...'
            ),
        ),
    )

    # no rocketchat notification mails
    ROCKETCHAT_SETTING_OFF = 0
    # all DMs and mentions
    ROCKETCHAT_SETTING_MENTIONS = 1

    ROCKETCHAT_SETTING_CHOICES = (
        (
            ROCKETCHAT_SETTING_OFF,
            pgettext_lazy(
                'answer to "i wish to receive rocketchat email notifications:"', 'No E-Mails for RocketChat messages'
            ),
        ),
        (
            ROCKETCHAT_SETTING_MENTIONS,
            pgettext_lazy(
                'answer to "i wish to receive rocketchat email notifications:"',
                'E-Mails for all direct messages and mentions',
            ),
        ),
    )

    # valid values as sets for convenience
    SETTING_VALID_VALUES = {value for value, label in SETTING_CHOICES}
    PORTAL_GROUP_SETTING_VALID_VALUES = {value for value, label in PORTAL_GROUP_SETTING_CHOICES}
    ROCKETCHAT_SETTING_VALID_VALUES = {value for value, label in ROCKETCHAT_SETTING_CHOICES}

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        editable=False,
        related_name='cosinnus_notification_settings',
        on_delete=models.CASCADE,
    )
    portal = models.ForeignKey(
        'cosinnus.CosinnusPortal',
        verbose_name=_('Portal'),
        related_name='user_notification_settings',
        null=False,
        blank=False,
        default=1,
        on_delete=models.CASCADE,
    )
    setting = models.PositiveSmallIntegerField(
        choices=SETTING_CHOICES,
        default=settings.COSINNUS_DEFAULT_GLOBAL_NOTIFICATION_SETTING,
        help_text=(
            'Determines if the user wants no mail, immediate mails,s aggregated mails, or group specific settings'
        ),
    )
    portal_group_setting = models.PositiveSmallIntegerField(
        choices=PORTAL_GROUP_SETTING_CHOICES,
        default=settings.COSINNUS_DEFAULT_GLOBAL_NOTIFICATION_SETTING_PORTAL_GROUP,
        help_text=(
            'Determines if the user wants no mail, immediate mails, aggregated mails for portal-wide default groups'
        ),
    )
    rocketchat_setting = models.PositiveSmallIntegerField(
        choices=ROCKETCHAT_SETTING_CHOICES,
        default=settings.COSINNUS_DEFAULT_ROCKETCHAT_NOTIFICATION_SETTING,
        help_text='Determines if the user wants rocketchat email notifications',
    )
    last_modified = models.DateTimeField(_('Last modified'), auto_now=True, editable=False)

    objects = GlobalUserNotificationSettingManager()

    class Meta(object):
        unique_together = (
            'user',
            'portal',
        )

    def save(self, *args, **kwargs):
        super(GlobalUserNotificationSetting, self).save(*args, **kwargs)
        self._meta.model.objects.clear_cache_for_user(self.user)

    def user_email(self):
        """Needed for django-admin"""
        return self.user.email


class GlobalBlacklistedEmail(models.Model):
    """
    A list of blacklisted emails that will never ever receive emails from us, to comply with list-unsubscribe.
    Only exception are email-validation mails.
    """

    email = models.EmailField(_('email address'), unique=True, db_index=True)
    created = models.DateTimeField(verbose_name=_('Created'), editable=False, auto_now_add=True)
    portal = models.ForeignKey(
        'cosinnus.CosinnusPortal',
        verbose_name=_('Portal'),
        related_name='blacklisted_emails',
        null=False,
        blank=False,
        default=1,
        on_delete=models.CASCADE,
    )

    @classmethod
    def add_for_email(cls, email):
        """Will add an email to the blacklist if it doesn't exist yet if no user is registered with that email
        or doesn't have a portal membership in this current portal.
        Otherwise will simply set the global "no-email" setting for that user."""
        from django.contrib.auth import get_user_model

        user = get_object_or_None(get_user_model(), email=email, is_active=True)
        portal_membership = get_object_or_None(CosinnusPortalMembership, user=user, group=CosinnusPortal.get_current())
        if portal_membership:
            with transaction.atomic():
                setting_object = GlobalUserNotificationSetting.objects.get_object_for_user(user)
                setting_object.setting = GlobalUserNotificationSetting.SETTING_NEVER
                setting_object.save()
                logger.warn(
                    'GlobalBlacklistedEmail: Set a global user notification to NEVER from blacklist',
                    extra={'email': user.email, 'portal': CosinnusPortal.get_current().id},
                )
                cls.remove_for_email(email)
        else:
            cls.objects.get_or_create(email=email, portal=CosinnusPortal.get_current())

    @classmethod
    def is_email_blacklisted(cls, email):
        return get_object_or_None(cls, email=email, portal=CosinnusPortal.get_current()) is not None

    @classmethod
    def remove_for_email(cls, email):
        """Will remove an email if it exists"""
        entry = get_object_or_None(cls, email=email, portal=CosinnusPortal.get_current())
        if entry:
            entry.delete()


def _make_country_formfield(**kwargs):
    return CountryField(blank=True, blank_label=_('--- No country selected ---')).formfield(**kwargs)


class UserMatchObject(models.Model):
    """
    An object to serve as a "Match" building match connection between users.
    """

    DISLIKE = 0
    LIKE = 1
    IGNORED = 2

    TYPE_CHOICES = (
        (DISLIKE, _('dislike')),
        (LIKE, _('like')),
        (IGNORED, _('ignored')),
    )

    from_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=_('User'),
        help_text=_('Match subject'),
        on_delete=models.CASCADE,
        null=True,
        related_name='match_from_user',
    )
    to_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=_('User'),
        help_text=_('Match object'),
        on_delete=models.CASCADE,
        null=True,
        related_name='match_to_user',
    )
    type = models.PositiveSmallIntegerField(
        verbose_name=_('Match type'), blank=False, choices=TYPE_CHOICES, default=IGNORED
    )

    # connected rocketchat room to this room.
    rocket_chat_room_id = models.CharField(_('RocketChat room id'), max_length=250, null=True, blank=True)
    rocket_chat_room_name = models.CharField(
        _('RocketChat room name'),
        max_length=250,
        null=True,
        blank=True,
        help_text='The verbose room name for linking URLs',
    )

    class Meta(object):
        app_label = 'cosinnus'
        verbose_name = _('User-Match')
        verbose_name_plural = _('User-Matches')
        unique_together = (('from_user', 'to_user'),)

    def __str__(self):
        return f'match: {self.from_user}::{self.to_user}::{self.type}'

    @property
    def group(self):
        """
        Group property attribut which establishes conection to the notification signal `user_match_established`
        for the `UserMatchObject`

        Returns:
            Object: Forum Group
        """
        forum_slug = getattr(settings, 'NEWW_FORUM_GROUP_SLUG', None)
        forum_group = get_object_or_None(
            get_cosinnus_group_model(), slug=forum_slug, portal=CosinnusPortal.get_current()
        )
        return forum_group

    @property
    def description(self):
        return _(f'Match between {self.from_user} and {self.to_user} has been successfully established.')

    def get_icon(self):
        return 'fa-user'

    @property
    def name(self):
        return _(f'You and {self.from_user.get_full_name()} matched!')

    def grant_extra_read_permissions(self, user):
        from cosinnus.utils.permissions import check_user_superuser

        return check_user_superuser(user) or user == self.from_user or user == self.to_user

    def special_alert_check(self, user):
        return user == self.from_user or user == self.to_user

    def get_absolute_url(self):
        return self.get_rocketchat_room_url()

    def get_rocketchat_room_url(self):
        if not settings.COSINNUS_ROCKET_ENABLED:
            return ''
        if not self.rocket_chat_room_id or not self.rocket_chat_room_name:
            self.sync_rocketchat_room()
        if not self.rocket_chat_room_id or not self.rocket_chat_room_name:
            return ''
        room_id = self.rocket_chat_room_name
        return f'{settings.COSINNUS_CHAT_BASE_URL}/group/{room_id}/'

    def sync_rocketchat_room(self, force=False):
        """Can be safely called with force=False without re-creating rooms"""
        if settings.COSINNUS_ROCKET_ENABLED:
            if not self.rocket_chat_room_id or force:
                from cosinnus_message.rocket_chat import RocketChatConnection, RocketChatDownException  # noqa

                short_from_user = slugify(self.from_user.get_full_name()).replace('-', '')[:6]
                short_to_user = slugify(self.to_user.get_full_name()).replace('-', '')[:6]
                room_name = f'match-{short_from_user}-{short_to_user}-{get_random_string(4)}'

                room_topic = _("You've matched!")
                greeting_message = _(
                    'You both have similar interests and were matched, very nice! What appealed to you about the other '
                    "person's profile? What are you working on right now? What are your current topics of interest?"
                )
                greeting_message += (
                    f'\n{self.from_user.get_full_name()} {_("Profile")}: '
                    f'{self.from_user.cosinnus_profile.get_absolute_url()}'
                    f'\n{self.to_user.get_full_name()} {_("Profile")}: '
                    f'{self.to_user.cosinnus_profile.get_absolute_url()}'
                )
                try:
                    rocket = RocketChatConnection()
                    internal_room_id = rocket.create_private_room(
                        room_name,
                        self.from_user,
                        member_users=[self.from_user, self.to_user],
                        additional_admin_users=[self.to_user],
                        room_topic=room_topic,
                        greeting_message=greeting_message,
                    )
                except RocketChatDownException:
                    logger.error(RocketChatConnection.ROCKET_CHAT_DOWN_ERROR)
                    internal_room_id = None
                except Exception as e:
                    logger.exception(e)
                    internal_room_id = None
                if internal_room_id:
                    self.rocket_chat_room_id = internal_room_id
                    self.rocket_chat_room_name = room_name
                    self.save()
                else:
                    logger.error(
                        'Could not create a match chat rocketchat room!',
                        extra={'match-id': self.id, 'from_user_id': self.from_user_id, 'to_user_id': self.to_user_id},
                    )

    def get_match_user_url(self):
        url = reverse('cosinnus:user-match') + f'?user={self.from_user.pk}'
        return url


class UserBlock(models.Model):
    """
    Models the relation of one user blocking another users.
    Note that the existence of an instance of this model signifies the blocking,
    an "unblock" means deleting the instance.
    If an instance of this exists, `user` will no longer see any posts created by `blocked_user`.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Source User',
        help_text='User who has marked a target user as blocked.',
        on_delete=models.CASCADE,
        related_name='user_blocks',
    )
    blocked_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Target User',
        help_text='The target user for the block.',
        on_delete=models.CASCADE,
        related_name='blocked_by',
    )

    last_modified = models.DateTimeField(_('Last modified'), auto_now=True, editable=False)

    class Meta(object):
        app_label = 'cosinnus'
        verbose_name = _('User-Block')
        verbose_name_plural = _('User-Blocks')
        unique_together = (('user', 'blocked_user'),)

    def __str__(self):
        return f'User-Block: {self.user} --> {self.blocked_user}'

    @classmethod
    def block_user(cls, blocking_user, blocked_user):
        """Blocks a user by creating the corresponding instance of this model.
        Does nothing if the user is already blocked."""
        if not blocking_user.pk or not blocked_user.pk:
            return
        cls.objects.get_or_create(user=blocking_user, blocked_user=blocked_user)

    @classmethod
    def unblock_user(cls, blocking_user, unblocked_user):
        """Unblocks a user by deleting the corresponding instance of this model.
        Does nothing if the user is not blocked."""
        if not blocking_user.pk or not unblocked_user.pk:
            return
        cls.objects.filter(user=blocking_user, blocked_user=unblocked_user).delete()

    @classmethod
    def get_blocked_user_ids_for_user(cls, blocking_user):
        """Returns a list of user_ids of users that `blocking_user` has opted to block."""
        if not blocking_user.id:
            return []
        return list(cls.objects.filter(user=blocking_user).values_list('blocked_user__id', flat=True))

    @classmethod
    def get_blocking_user_ids_for_user(cls, blocked_user):
        """Returns a list of user_ids of users that are blocking `blocked_user`."""
        if not blocked_user.id:
            return []
        return list(cls.objects.filter(blocked_user=blocked_user).values_list('user__id', flat=True))

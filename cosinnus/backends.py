# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import logging
import smtplib

import dkim
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.core.mail.backends.smtp import EmailBackend
from django.core.mail.message import sanitize_address
from django.utils.encoding import force_str
from elasticsearch.exceptions import TransportError
from haystack.backends.elasticsearch7_backend import (
    Elasticsearch7SearchBackend,
    Elasticsearch7SearchEngine,
    elasticsearch,
)
from haystack.constants import DJANGO_CT
from haystack.utils import get_identifier, get_model_ct
from urllib3.exceptions import ConnectionError, ProtocolError

from cosinnus.conf import settings
from cosinnus.utils.threading import CosinnusWorkerThread
from cosinnus.utils.user import get_user_by_email_safe

logger = logging.getLogger('cosinnus')


USER_MODEL = get_user_model()


class EmailAuthBackend(ModelBackend):
    """
    Email Authentication Backend

    Allows a user to sign in using an email/password pair rather than
    a username/password pair.
    Disallows guest user accounts from logging in via password.
    """

    def authenticate(self, request, username=None, password=None):
        """Authenticate a user based on email address as the user name."""
        # get find user by email
        email = username.lower().strip()
        user = get_user_by_email_safe(email)

        # handle user not found
        if not user:
            # Run the default password hasher once to reduce the timing
            # difference between an existing and a nonexistent user (#20760).
            USER_MODEL().set_password(password)
            return None

        # handle wrong password
        if not user.check_password(password):
            return None

        # password hasher ran once, so timing is balanced

        # reject guest users
        if user.is_guest:
            return None

        # all checks passed
        return user

    def get_user(self, user_id):
        """Get a User object from the user_id."""
        try:
            user = USER_MODEL._default_manager.get(pk=user_id)
        except USER_MODEL.DoesNotExist:
            return None
        return user if self.user_can_authenticate(user) else None


class DKIMEmailBackend(EmailBackend):
    def _send(self, email_message):
        """A helper method that does the actual sending + DKIM signing."""
        if not email_message.recipients():
            return False
        from_email = sanitize_address(email_message.from_email, email_message.encoding)
        recipients = [sanitize_address(addr, email_message.encoding) for addr in email_message.recipients()]
        message = email_message.message()

        try:
            message_string = message.as_string()
            signature = dkim.sign(
                message_string, settings.DKIM_SELECTOR, settings.DKIM_DOMAIN, settings.DKIM_PRIVATE_KEY
            )
            signed_message = (signature + message_string).encode('utf-8')
            self.connection.sendmail(from_email, recipients, signed_message)
        except smtplib.SMTPException:
            if not self.fail_silently:
                raise
            return False
        return True


class ElasticSearchThreadingState:
    """Holds the current context's state of whether elasticsearch index functions should run threaded or not"""

    local_threading_disabled = False

    def is_elastic_threaded(self):
        """Determines if in the current context, elasticsearch index functions should run threaded or not"""
        return (
            bool(getattr(settings, 'COSINNUS_ELASTIC_BACKEND_RUN_THREADED', True)) and not self.local_threading_disabled
        )


_threading_state = ElasticSearchThreadingState()


class elastic_threading_disabled:
    """Context manager that disables threaded elasticsearch indexing calls within its context"""

    def __enter__(self):
        _threading_state.local_threading_disabled = True

    def __exit__(self, type, value, tb):
        _threading_state.local_threading_disabled = False


def threaded_execution_and_catch_error(f):
    """Will run in a thread and catch all errors"""

    def error_wrapper(self, *args, **kwargs):
        my_self = self

        def do_execute():
            try:
                return f(my_self, *args, **kwargs)
            except (TransportError, ProtocolError, ConnectionError) as e:
                logger.error(
                    (
                        'Could not connect to the ElasticSearch backend for indexing! The search function will not '
                        'work and saving objects on the site will be terribly slow! Exception in extra.'
                    ),
                    extra={'exception': force_str(e)},
                )
            except Exception as e:
                logger.error(
                    'An unknown error occured while indexing an object! Exception in extra.',
                    extra={'exception': force_str(e)},
                )
                if settings.DEBUG:
                    raise

        if _threading_state.is_elastic_threaded():

            class CosinnusElasticsearchExecutionThread(CosinnusWorkerThread):
                def run(self):
                    do_execute()

            CosinnusElasticsearchExecutionThread().start()
        else:
            do_execute()

    return error_wrapper


class RobustElasticSearchBackend(Elasticsearch7SearchBackend):
    """A robust backend that doesn't crash when no connection is available"""

    MIN_GRAM = 2
    MAX_NGRAM = 25

    def __init__(self, *args, **options):
        """Add custom default options"""

        search_filters = ['lowercase']
        if getattr(settings, 'COSINNUS_HAYSTACK_ASCII_FOLDING_ENABLED', True):
            search_filters.append('asciifolding')

        self.DEFAULT_SETTINGS = {
            'settings': {
                'index': {
                    'max_ngram_diff': self.MAX_NGRAM - self.MIN_GRAM + 1,
                },
                'analysis': {
                    'analyzer': {
                        'ngram_analyzer': {
                            'tokenizer': 'standard',
                            'filter': ['haystack_ngram'] + search_filters,
                        },
                        'edgengram_analyzer': {
                            'tokenizer': 'standard',
                            'filter': ['haystack_edgengram'] + search_filters,
                        },
                        'standard_search_analyzer': {
                            'tokenizer': 'standard',
                            'filter': search_filters,
                        },
                    },
                    'filter': {
                        'haystack_ngram': {
                            'type': 'ngram',
                            'min_gram': self.MIN_GRAM,
                            'max_gram': self.MAX_NGRAM,
                        },
                        'haystack_edgengram': {
                            'type': 'edge_ngram',
                            'min_gram': self.MIN_GRAM,
                            'max_gram': self.MAX_NGRAM,
                        },
                    },
                },
            },
        }

        super(RobustElasticSearchBackend, self).__init__(*args, **options)

    def more_like_this(
        self,
        model_instance,
        additional_query_string=None,
        start_offset=0,
        end_offset=None,
        models=None,
        limit_to_registered_models=None,
        result_class=None,
        **kwargs,
    ):
        """
        Override the django haystack function to add some functionality of our own.
        Since handing over additional args to this function would require several class interface changes,
        we hand over the more-like-this settings and flavor via attributes of the search index class `index`.
        """
        from haystack import connections

        if not self.setup_complete:
            self.setup()

        # Deferred models will have a different class ("RealClass_Deferred_fieldname")
        # which won't be in our registry:
        model_klass = model_instance._meta.concrete_model

        index = connections[self.connection_alias].get_unified_index().get_index(model_klass)

        # cosinnus addition: allow specifying field names for the MLT query
        cosinnus_field_names = None
        index_defined_field_names = getattr(index, 'REC_MORE_LIKE_THIS_FIELD_NAMES', None)
        if index_defined_field_names:
            if not isinstance(index_defined_field_names, (list, tuple)):
                logger.error(
                    f'Misconfigured: {str(index)} definition of REC_MORE_LIKE_THIS_FIELD_NAMES ignored '
                    f'because it was not a list or tuple.'
                )
            cosinnus_field_names = index_defined_field_names

        params = {}

        if start_offset is not None:
            params['from_'] = start_offset

        if end_offset is not None:
            params['size'] = end_offset - start_offset

        doc_id = get_identifier(model_instance)

        # More like this Query
        # https://www.elastic.co/guide/en/elasticsearch/reference/current/query-dsl-mlt-query.html
        try:
            # if we have cosinnus recommender fields defined via `REC_MORE_LIKE_THIS_FIELD_NAMES` on the index,
            # we make a multi-query out of this with 'more_like_this' queries with boost values of the boost
            if cosinnus_field_names:
                mlt_field_subqueries = []
                for field_name in cosinnus_field_names:
                    # use the index field's boost as the boost for the MLT subquery
                    index_field_boost = index.fields.get(field_name).boost
                    if index_field_boost is None:
                        index_field_boost = 1.0

                    mlt_field_subqueries.append(
                        {
                            'more_like_this': {
                                'fields': [field_name],
                                'like': [
                                    {
                                        '_index': self.index_name,
                                        '_id': doc_id,
                                    },
                                ],
                                # cosinnus: minimum term frequency is 1 because we match sparse feature vectors and not
                                # document texts
                                'min_term_freq': 1,
                                # cosinnus: minimum document frequency is kept at 1 because rare matches should
                                # still count.
                                # e.g. if the source user and a recommendation candidate are the only ones attending
                                # an event,
                                # that preference match should still be included in the recommendation consideration.
                                'min_doc_freq': 1,
                                # cosinnus: how many features must overlap between the source and a candidate to cause
                                # a recommendation. e.g. with `1`, a single matching liked content would be enough
                                # we set this to be a minimum of 1 to get exhaustive recommendations since we always
                                # display
                                # the n highest only
                                'minimum_should_match': 1,
                                # take this from index definition!
                                'boost': index_field_boost,
                            }
                        }
                    )

                mlt_query = {
                    'query': {
                        'bool': {
                            'should': mlt_field_subqueries,
                        }
                    }
                }
            else:
                # else, use the regular, body index textfield-based more-like-this query
                mlt_query = {
                    'query': {
                        'more_like_this': {
                            'fields': [index.get_content_field()],
                            'like': [
                                {
                                    '_index': self.index_name,
                                    '_id': doc_id,
                                },
                            ],
                        }
                    }
                }

            narrow_queries = []

            if additional_query_string and additional_query_string != '*:*':
                additional_filter = {'query_string': {'query': additional_query_string}}
                narrow_queries.append(additional_filter)

            if limit_to_registered_models is None:
                limit_to_registered_models = getattr(settings, 'HAYSTACK_LIMIT_TO_REGISTERED_MODELS', True)

            if models and len(models):
                model_choices = sorted(get_model_ct(model) for model in models)
            elif limit_to_registered_models:
                # Using narrow queries, limit the results to only models handled
                # with the current routers.
                model_choices = self.build_models_list()
            else:
                model_choices = []

            if len(model_choices) > 0:
                model_filter = {'terms': {DJANGO_CT: model_choices}}
                narrow_queries.append(model_filter)

            if len(narrow_queries) > 0:
                # TODO try: multi-field query might fail with multiple search models supplied!
                mlt_query = {
                    'query': {
                        'bool': {
                            'must': mlt_query['query'],
                            'filter': {'bool': {'must': list(narrow_queries)}},
                        }
                    }
                }

            raw_results = self.conn.search(body=mlt_query, index=self.index_name, _source=True, **params)
        except elasticsearch.TransportError as e:
            if not self.silently_fail:
                raise

            self.log.error(
                "Failed to fetch More Like This from Elasticsearch for document '%s': %s",
                doc_id,
                e,
                exc_info=True,
            )
            raw_results = {}

        return self._process_results(raw_results, result_class=result_class)

    def build_schema(self, *args, **kwargs):
        """Use the standard search_analyzer for ngram fields, so the search query itself won't be n-gramed"""
        content_field_name, mapping = super(RobustElasticSearchBackend, self).build_schema(*args, **kwargs)
        for _field_name, field_mapping in mapping.items():
            if 'analyzer' in field_mapping and field_mapping['analyzer'] == 'ngram_analyzer':
                field_mapping['search_analyzer'] = 'standard_search_analyzer'
            field_class = args[0].get(_field_name)
            if field_class and field_class.field_type == 'nested':
                field_mapping['type'] = 'nested'
                if hasattr(field_class, 'get_properties'):
                    field_mapping['properties'] = field_class.get_properties()
        return (content_field_name, mapping)

    @threaded_execution_and_catch_error
    def update(self, *args, **kwargs):
        super(RobustElasticSearchBackend, self).update(*args, **kwargs)

    @threaded_execution_and_catch_error
    def remove(self, *args, **kwargs):
        super(RobustElasticSearchBackend, self).remove(*args, **kwargs)

    @threaded_execution_and_catch_error
    def clear(self, *args, **kwargs):
        super(RobustElasticSearchBackend, self).clear(*args, **kwargs)


class RobustElasticSearchEngine(Elasticsearch7SearchEngine):
    backend = RobustElasticSearchBackend

from unittest.mock import patch

from django.test import SimpleTestCase

from cosinnus_exchange.serializers import ExchangeGroupSerializer


class ExchangeGroupSerializerTest(SimpleTestCase):
    @patch('cosinnus_exchange.serializers.TOPIC_CHOICES_MAP', {'Mobility': 0, 'Health': 4})
    def test_get_mt_topics_keeps_zero_and_skips_unknown_topics(self):
        obj = {'topics': ['Mobility', 'Unknown', 'Health']}
        self.assertEqual(ExchangeGroupSerializer().get_mt_topics(obj), [0, 4])

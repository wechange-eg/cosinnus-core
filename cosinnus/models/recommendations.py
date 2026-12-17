class RecommendationsManagerMixin:
    """Mixin for manager classes that provides a `get_recommendations` method for APIs or other data sources to use,
    that handles backfilling from the two implementable methods `get_recommendations_from_index` and
    `get_recommendations_from_db`
    Implement the methods"""

    # the minimum number of recommendations to return. if the returned number from the preferred method
    # `get_recommendations_from_index()` does not fulfill this minimum, elements are backfilled from
    # `get_recommendations_from_db()`.
    RECOMMENDATIONS_MINIMUM = 3
    RECOMMENDATIONS_MAXIMUM = 100

    def get_recommendations(self, user):
        # return self.get_recommendations_from_db(user)
        # TODO: backfill too-few recommendation sets with DB-backed recommendations! (bootstrapping / empty profiles)
        items = self._get_recommendations_from_index(user)
        if len(items) < self.RECOMMENDATIONS_MINIMUM:
            # backfill unique items from the db up to the maximum
            added_ids = [item.id for item in items]
            recsfromdb = self._get_recommendations_from_db(user)
            print('RECS FROM DB', recsfromdb)
            for db_item in recsfromdb:
                if len(items) >= self.RECOMMENDATIONS_MAXIMUM:
                    break
                if db_item.id not in added_ids:
                    items.append(db_item)
                    added_ids.append(db_item.id)
        return items[: self.RECOMMENDATIONS_MAXIMUM]

    def _get_recommendations_from_index(self, user):
        """Stub, implement this."""
        raise NotImplementedError('Implement this method in you models.Manager.')

    def _get_recommendations_from_db(self, user):
        """Stub, implement this."""
        raise NotImplementedError('Implement this method in you models.Manager.')

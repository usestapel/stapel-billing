"""Two first reads of GET /subscription must both answer, with one row."""
import pytest
from django.db.models.query import QuerySet

from stapel_billing.models import Subscription


@pytest.mark.django_db
def test_losing_the_create_race_returns_the_winners_row(authed_client, user, monkeypatch):
    """The competing row appears right after the read that found nothing."""
    real_get, real_first = QuerySet.get, QuerySet.first
    raced = []

    def win_the_race():
        if not raced:
            raced.append(True)
            Subscription.objects.create(user=user)

    def get(self, *args, **kwargs):
        try:
            return real_get(self, *args, **kwargs)
        except Subscription.DoesNotExist:
            win_the_race()
            raise

    def first(self):
        row = real_first(self)
        if row is None and self.model is Subscription:
            win_the_race()
        return row

    monkeypatch.setattr(QuerySet, "get", get)
    monkeypatch.setattr(QuerySet, "first", first)

    resp = authed_client.get("/billing/api/subscription")

    assert raced, "the race was never staged"
    assert resp.status_code == 200
    assert Subscription.objects.filter(user=user).count() == 1

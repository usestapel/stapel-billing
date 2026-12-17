"""Route 3 of ``_resolve_local_subscription``: the row found by ``metadata.user_id``.

Pins the v0.29.0 behaviour for a row that names no provider ids yet; the
case of a row naming another subscription is deliberately not pinned here.
"""
import pytest

from stapel_billing import services
from stapel_billing.models import Subscription

from .stripe_ids import sid


@pytest.mark.django_db
class TestRouteByMetadataUserId:
    def test_route_3_finds_a_row_without_provider_ids_and_fills_them(self, user):
        row = Subscription.objects.create(user=user, plan="pro")
        obj = {
            "id": sid("sub", "route3"),
            "customer": sid("cus", "route3"),
            "metadata": {"user_id": str(user.id)},
        }

        found = services._resolve_local_subscription(obj)

        assert found is not None and found.pk == row.pk
        row.refresh_from_db()
        assert row.stripe_subscription_id == sid("sub", "route3")
        assert row.stripe_customer_id == sid("cus", "route3")

    def test_route_3_finds_nothing_for_a_user_without_a_row(self, user):
        obj = {
            "id": sid("sub", "route3none"),
            "customer": sid("cus", "route3none"),
            "metadata": {"user_id": str(user.id)},
        }

        assert services._resolve_local_subscription(obj) is None

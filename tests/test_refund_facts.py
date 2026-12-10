"""``payment.refunded`` for credit payments: money going back is a fact too.

A refund or a lost dispute used to claw the credits back and announce
nothing, so a host counting revenue saw the payment and never its return.
"""

import os
import threading

import pytest
from django.db import connections
from stapel_billing import services

from . import money_events
from .money_events import (
    _dispute_event,
    _package_purchase,
    _payloads,
    _post,
    _redeliver,
    _refund_event,
    _subscription,
    sid,
)

_json_provider = pytest.fixture(autouse=True)(money_events.json_provider)
facts = pytest.fixture(money_events.record_facts)


# ─── Money going back is a fact too ───────────────────────────────────


@pytest.mark.django_db
class TestRefundFact:
    def test_a_full_refund_is_announced_once_with_its_payment(
        self, api_client, user, facts
    ):
        purchase = _package_purchase(user, seed="full")
        event = _refund_event(seed="full", refunded=1000)

        _post(api_client, event)
        _redeliver(api_client, event)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["user_id"] == str(user.id)
        assert "amount_cents" not in payload
        assert payload["refund_amount_minor"] == 1000
        assert payload["payment_amount_cents"] == 1000
        assert payload["refunded_minor"] == 1000
        assert payload["currency"] == "usd"
        assert payload["full"] is True
        assert payload["refund_kind"] == "refund"
        assert payload["transaction_id"] == str(purchase.id)
        assert payload["charge_id"] == sid("ch", "full")
        assert payload["payment_intent_id"] == sid("pi", "full")
        assert payload["provider"] == "stripe"
        assert payload["simulated"] is False
        assert payload["package"] == "standard"
        assert "payment_id" not in payload
        assert payload["refund_id"]

    def test_two_partial_refunds_are_two_facts_for_their_own_amounts(
        self, api_client, user, facts
    ):
        _package_purchase(user, seed="parts")

        _post(api_client, _refund_event(seed="parts", refunded=250))
        _post(api_client, _refund_event(seed="parts", refunded=1000))

        first, second = _payloads(facts["payment.refunded"])
        assert (first["refund_amount_minor"], first["full"]) == (250, False)
        assert (second["refund_amount_minor"], second["full"]) == (750, True)
        assert first["refunded_minor"] == 250
        assert second["refunded_minor"] == 1000
        assert first["refund_id"] != second["refund_id"]

    def test_refunds_delivered_out_of_order_never_count_money_twice(
        self, api_client, user, facts
    ):
        _package_purchase(user, seed="late")

        _post(api_client, _refund_event(seed="late", refunded=1000))
        _post(api_client, _refund_event(seed="late", refunded=250))

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["refund_amount_minor"] == 1000

    def test_the_provider_refund_id_rides_along_when_the_charge_lists_it(
        self, api_client, user, facts
    ):
        _package_purchase(user, seed="listed")
        refund = {
            "id": sid("re", "listed"),
            "object": "refund",
            "amount": 400,
            "created": 1796000000,
            "reason": "requested_by_customer",
            "status": "succeeded",
        }

        _post(api_client, _refund_event(seed="listed", refunded=400, refunds=[refund]))

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["provider_refund_id"] == sid("re", "listed")
        assert payload["reason"] == "requested_by_customer"
        assert payload["created_at"].startswith("2026-")

    def test_a_refund_of_a_payment_with_no_ledger_row_is_still_announced(
        self, api_client, user, facts
    ):
        sub = _subscription(user, plan="pro", seed="unmatched")
        event = _refund_event(
            seed="unmatched", amount=1500, refunded=1500, customer=sub.stripe_customer_id
        )

        _post(api_client, event)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["user_id"] == str(user.id)
        assert payload["refund_amount_minor"] == 1500
        assert "transaction_id" not in payload
        assert payload["plan"] == "pro"

    def test_a_refund_nobody_can_be_named_for_is_not_announced(
        self, api_client, user, facts, caplog
    ):
        _post(api_client, _refund_event(seed="stranger", refunded=1000))

        assert facts["payment.refunded"] == []
        assert "cannot attribute" in caplog.text

    def test_a_zero_refund_is_not_announced(self, api_client, user, facts):
        _package_purchase(user, seed="zero")

        _post(api_client, _refund_event(seed="zero", refunded=0))

        assert facts["payment.refunded"] == []

    def test_the_clawback_still_happens_beside_the_fact(self, api_client, user, facts):
        _package_purchase(user, seed="claw")

        _post(api_client, _refund_event(seed="claw", refunded=1000))

        wallet = services.get_or_create_wallet(user)
        wallet.refresh_from_db()
        assert wallet.balance == 0
        assert len(facts["payment.refunded"]) == 1


@pytest.mark.django_db
class TestDisputeFact:
    def test_a_lost_dispute_is_money_returned_once(self, api_client, user, facts):
        purchase = _package_purchase(user, seed="lost")
        _post(api_client, _dispute_event(
            seed="lost", status="needs_response", event_type="charge.dispute.created"
        ))
        assert facts["payment.refunded"] == []

        lost = _dispute_event(seed="lost", status="lost")
        _post(api_client, lost)
        _redeliver(api_client, lost)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["refund_kind"] == "dispute"
        assert payload["refund_amount_minor"] == 1000
        assert payload["dispute_id"] == sid("dp", "lost")
        assert "amount_cents" not in payload
        assert payload["payment_amount_cents"] == 1000
        assert payload["transaction_id"] == str(purchase.id)
        assert payload["full"] is True

    def test_a_won_dispute_returned_no_money(self, api_client, user, facts):
        _package_purchase(user, seed="won")
        _post(api_client, _dispute_event(
            seed="won", status="needs_response", event_type="charge.dispute.created"
        ))
        _post(api_client, _dispute_event(seed="won", status="won"))

        assert facts["payment.refunded"] == []


@pytest.mark.django_db
class TestRefundContract:
    def test_the_handler_owns_its_transaction(self, user, facts):
        """Called without the webhook view, the fact still leaves inside an
        atomic block the handler opened (conftest's emit guard)."""
        _package_purchase(user, seed="direct")

        services.handle_charge_refunded(_refund_event(seed="direct", refunded=1000))

        assert len(facts["payment.refunded"]) == 1

    def test_the_schema_tells_the_two_shapes_apart(self):
        import json
        from pathlib import Path

        import jsonschema

        schema = json.loads(
            (Path(services.__file__).parent / "schemas" / "emits" / "payment.refunded.json")
            .read_text()
        )
        common = {
            "user_id": "u",
            "currency": "usd",
            "created_at": "2026-12-01T00:00:00+00:00",
            "refund_id": "5f649f71-dfb6-4b7e-ac16-1226124a4b14",
            "refund_amount_minor": 100,
        }
        credit = {**common, "refund_kind": "refund", "provider": "stripe", "simulated": False}
        jsonschema.validate(credit, schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**credit, "refund_kind": None}, schema)
        with pytest.raises(jsonschema.ValidationError):
            # amount_cents is the payment total in the reference shape only;
            # a credit refund never carries it.
            jsonschema.validate({**credit, "amount_cents": 100}, schema)
        reference = {
            **common,
            "payment_id": common["refund_id"],
            "scope_key": "s",
            "status": "succeeded",
            "amount_minor": 400,
            "amount_cents": 400,
            "items": [],
            "refunded_minor": 100,
        }
        jsonschema.validate(reference, schema)
        without_total = dict(reference)
        del without_total["amount_cents"]
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(without_total, schema)


needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)


@needs_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("recorded", [True, False], ids=["with-ledger-row", "without"])
def test_refund_events_for_one_charge_racing_announce_each_step_once(user, facts, recorded):
    """Two partial refunds of one charge, each delivered twice, all at once:
    the money announced adds up to what was refunded, never more. Without a
    ledger row there is no clawback, so nothing but the fact's own lock
    serialises the deliveries."""
    from django.db import connection

    assert connection.vendor == "postgresql"
    if recorded:
        _package_purchase(user, seed="race")
        extra = {}
    else:
        extra = {"customer": _subscription(user, plan="pro", seed="race").stripe_customer_id}
    events = [
        _refund_event(seed="race", refunded=refunded, event_seed=f"race-{refunded}-{copy}", **extra)
        for refunded in (250, 1000)
        for copy in "ab"
    ]
    barrier = threading.Barrier(len(events))
    errors = []

    def deliver(event):
        try:
            barrier.wait(timeout=20)
            services.handle_charge_refunded(event)
        except Exception as exc:  # noqa: BLE001 — asserted below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=deliver, args=(e,)) for e in events]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads), "a delivery hung"
    assert not errors, errors

    announced = _payloads(facts["payment.refunded"])
    assert sum(p["refund_amount_minor"] for p in announced) == 1000
    assert len({p["refund_id"] for p in announced}) == len(announced)
    assert announced[-1]["refunded_minor"] == 1000

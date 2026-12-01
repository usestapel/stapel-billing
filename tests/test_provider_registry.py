"""The provider registry: how an adapter distribution plugs in."""

import pytest

from stapel_billing import payments
from stapel_billing.merchants import Merchant
from stapel_billing.providers.registry import (
    BUILTIN_PROVIDERS,
    provider_table,
    register_payment_provider,
    unregister_payment_provider,
)
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_HEADER, SIGNATURE_OK, STATE, FakeProvider

ADAPTER = "stapel_billing.tests.fake_provider.FakeProvider"


@pytest.fixture
def adapter():
    register_payment_provider("acmepay", ADAPTER)
    yield "acmepay"
    unregister_payment_provider("acmepay")


def test_builtins_are_the_mock_and_stripe_only():
    assert set(BUILTIN_PROVIDERS) == {"mock", "stripe"}


def test_a_registered_adapter_is_resolved_by_name(adapter, settings):
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "REFERENCE_PROVIDERS": {}}
    assert adapter in payments.provider_names()
    assert isinstance(payments.get_reference_provider(adapter), FakeProvider)


def test_registration_is_idempotent_and_a_second_claim_is_refused(adapter):
    register_payment_provider(adapter, ADAPTER)  # ready() running twice
    with pytest.raises(ValueError):
        register_payment_provider(adapter, "stapel_billing.providers.mock.MockProvider")


def test_host_settings_override_a_registered_adapter(adapter, settings):
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "REFERENCE_PROVIDERS": {
        adapter: "stapel_billing.providers.mock.MockProvider"}}
    assert provider_table()[adapter] == "stapel_billing.providers.mock.MockProvider"


def test_a_provider_without_reference_payments_is_unavailable_and_an_error_at_boot(settings, db):
    assert payments.merchant_unavailable_reason(
        Merchant(provider="stripe", account_id="acct", secret="sk")) == "provider_unsupported"
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING,
                               "MERCHANTS": {"*": {"provider": "stripe", "account_id": "a"}}}
    from stapel_billing.checks import check_reference_payments

    assert "stapel_billing.E109" in {f.id for f in check_reference_payments(None)}


def test_the_callback_route_dispatches_to_a_registered_adapter(adapter, settings, db):
    host.reset()
    STATE.reset()
    conf = host.billing_settings(settings.STAPEL_BILLING, provider_b=adapter)
    conf["REFERENCE_PROVIDERS"] = {}
    settings.STAPEL_BILLING = conf
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    p, _ = payments.create_payment(
        payer_id="u-1", items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}],
        method="sbp", idempotency_key="k-1",
    )
    STATE.set_status(p.provider_ref, "succeeded")
    assert payments.handle_callback(
        adapter, body=STATE.notification(p.provider_ref),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip=None,
    ) == (200, "applied")

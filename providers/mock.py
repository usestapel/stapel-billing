"""MockProvider — a reference-payment provider for the prototype posture.

It implements the same interface as a real provider and keeps "its side"
of every payment in ``MockProviderObject``, so the whole real path runs:
create → (callback | polling) → re-fetch → state machine → facts. A tester
drives it from the mock checkout page (the confirmation URL it returns) or
from tests via ``payments.drive_mock``.

It works only while the deployment declares ``stage="prototype"``
(``stapel_core.django.presets.stage``) — never behind a ``USE_MOCK_*``
switch. In any other stage every call refuses with
``ProviderNotConfiguredError`` and the system check
``stapel_billing.E107`` (``W107`` in the prototype stage) names a merchant
configured with it.

Deterministic: the provider reference is derived from the idempotence key,
so a repeated create returns the same object, exactly like a real
provider's idempotence.
"""
from __future__ import annotations

import uuid
from typing import Mapping, Optional

from .base import (
    CallbackVerdict,
    PaymentProvider,
    ProviderNotConfiguredError,
    ProviderPayment,
    ProviderPaymentRequest,
    ProviderRefund,
)

#: Namespace for the deterministic provider reference.
MOCK_NAMESPACE = uuid.UUID("6f1d3c52-6a3e-4d55-9a54-6b0f0d9e2a11")


def mock_allowed() -> bool:
    try:
        from stapel_core.django.presets import stage
    except Exception:  # noqa: BLE001 — a core without postures: no mock
        return False
    return stage() == "prototype"


def mock_ref(idempotence_key: str) -> str:
    """36-character id, the shape real provider ids have."""
    return str(uuid.uuid5(MOCK_NAMESPACE, idempotence_key))


def checkout_path(provider_ref: str) -> str:
    from django.urls import NoReverseMatch, reverse

    try:
        return reverse("payment-mock-checkout", args=[provider_ref])
    except NoReverseMatch:
        return f"/billing/api/v1/payments/mock/{provider_ref}"


def set_mock_state(provider_ref: str, status: str, *, reason: str = "", amount_delta: int = 0) -> None:
    from django.db.models import F

    from ..models import MockProviderObject

    update = {"status": status, "reason": reason}
    if amount_delta:
        update["amount_minor"] = F("amount_minor") + amount_delta
    MockProviderObject.objects.filter(provider_ref=provider_ref).update(**update)


class MockProvider(PaymentProvider):
    name = "mock"
    reference_payments = True

    def _require_prototype(self):
        if not mock_allowed():
            raise ProviderNotConfiguredError(
                "the mock payment provider works only in the prototype posture stage"
            )

    # Credit packages are not sold through the mock.
    def create_checkout_session(self, **kwargs):
        raise ProviderNotConfiguredError("MockProvider sells no credit packages")

    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        raise ProviderNotConfiguredError("MockProvider has no portal")

    def cancel_subscription(self, subscription_id: str) -> None:
        raise ProviderNotConfiguredError("MockProvider has no subscriptions")

    def verify_webhook(self, payload: bytes, signature: str) -> dict:
        raise ValueError("MockProvider sends no Stripe-style webhooks")

    # ── Reference payments ──

    def _snapshot(self, obj, merchant=None) -> ProviderPayment:
        prefix = str(((merchant.options if merchant else None) or {}).get("checkout_base_url") or "")
        base = prefix.rstrip("/") + checkout_path(obj.provider_ref)
        return ProviderPayment(
            provider_ref=obj.provider_ref,
            status=obj.status,
            provider_status=obj.status,
            amount_minor=obj.amount_minor,
            currency=obj.currency,
            account_id=obj.account_id,
            payment_id=str(obj.payment_id),
            confirmation={"type": "redirect", "url": base},
            paid=obj.status == "succeeded",
            test=True,
            reason=obj.reason,
            refunded_minor=obj.refunded_minor,
        )

    def create_payment(self, *, merchant, request: ProviderPaymentRequest) -> ProviderPayment:
        from ..models import MockProviderObject

        self._require_prototype()
        obj, _ = MockProviderObject.objects.get_or_create(
            provider_ref=mock_ref(request.idempotence_key),
            defaults={
                "payment_id": uuid.UUID(request.payment_id),
                "account_id": merchant.account_id,
                "status": "pending",
                "amount_minor": request.amount_minor,
                "currency": request.currency,
            },
        )
        return self._snapshot(obj, merchant)

    def fetch_payment(self, *, merchant, provider_ref: str) -> ProviderPayment:
        from ..models import MockProviderObject

        self._require_prototype()
        obj = MockProviderObject.objects.filter(provider_ref=provider_ref).first()
        if obj is None:
            raise ProviderNotConfiguredError(f"mock object {provider_ref} does not exist")
        return self._snapshot(obj, merchant)

    def capture_payment(self, *, merchant, provider_ref, amount_minor, currency, idempotence_key):
        return self.fetch_payment(merchant=merchant, provider_ref=provider_ref)

    def refund_payment(self, *, merchant, provider_ref: str, amount_minor: int,
                       currency: str, idempotence_key: str) -> ProviderRefund:
        from django.db.models import F

        from ..models import MockProviderObject

        self._require_prototype()
        MockProviderObject.objects.filter(provider_ref=provider_ref).update(
            refunded_minor=F("refunded_minor") + amount_minor
        )
        return ProviderRefund(
            provider_ref=mock_ref(idempotence_key),
            status="succeeded",
            provider_status="succeeded",
            amount_minor=amount_minor,
        )

    def verify_callback(self, *, body: bytes, headers: Mapping[str, str],
                        source_ip: Optional[str]) -> CallbackVerdict:
        # The mock delivers its callbacks in-process (payments.drive_mock);
        # nothing arriving over HTTP is the mock.
        return CallbackVerdict(accepted=False, reason="mock_callbacks_are_in_process")


__all__ = ["MockProvider", "checkout_path", "mock_allowed", "mock_ref", "set_mock_state"]

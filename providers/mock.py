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


#: Prefix of a mock REFUND object's reference (payment objects have none).
REFUND_PREFIX = "rf-"


def mock_refund_ref(idempotence_key: str) -> str:
    return REFUND_PREFIX + mock_ref(f"refund:{idempotence_key}")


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


def set_mock_refund_state(refund_ref: str, status: str, *, reason: str = "") -> None:
    """Move a mock refund; a refund that succeeds counts on its payment."""
    from django.db import transaction
    from django.db.models import F

    from ..models import MockProviderObject

    with transaction.atomic():
        obj = MockProviderObject.objects.select_for_update().get(provider_ref=refund_ref)
        if obj.status == status and status == "succeeded" and obj.reason == "counted":
            return
        counted = obj.reason == "counted"
        MockProviderObject.objects.filter(provider_ref=refund_ref).update(
            status=status, reason="counted" if status == "succeeded" else reason)
        if status == "succeeded" and not counted:
            (MockProviderObject.objects.filter(payment_id=obj.payment_id)
             .exclude(provider_ref__startswith=REFUND_PREFIX)
             .update(refunded_minor=F("refunded_minor") + obj.amount_minor))


class MockProvider(PaymentProvider):
    name = "mock"
    reference_payments = True

    def fetch_invoice_payments(self, *, payment_intent: str) -> list[dict]:
        """Simulated payments carry their own ids on the ledger; no invoices."""
        return []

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
        """Idempotent on the key. ``merchant.options["refund_status"]``
        (``succeeded`` by default, or ``pending``) is what the mock answers;
        a pending refund is finalised with ``payments.drive_mock_refund``."""
        from django.db import transaction

        from ..models import MockProviderObject

        self._require_prototype()
        payment_obj = MockProviderObject.objects.filter(provider_ref=provider_ref).first()
        if payment_obj is None:
            raise ProviderNotConfiguredError(f"mock object {provider_ref} does not exist")
        status = str(((merchant.options if merchant else None) or {}).get("refund_status")
                     or "succeeded")
        with transaction.atomic():
            obj, created = MockProviderObject.objects.get_or_create(
                provider_ref=mock_refund_ref(idempotence_key),
                defaults={
                    "payment_id": payment_obj.payment_id,
                    "account_id": payment_obj.account_id,
                    "status": status,
                    "amount_minor": amount_minor,
                    "currency": currency,
                },
            )
            if created and status == "succeeded":
                set_mock_refund_state(obj.provider_ref, "succeeded")
        return self.fetch_refund(merchant=merchant, provider_ref=obj.provider_ref)

    def fetch_refund(self, *, merchant, provider_ref: str) -> ProviderRefund:
        from ..models import MockProviderObject

        self._require_prototype()
        obj = MockProviderObject.objects.filter(provider_ref=provider_ref).first()
        if obj is None or not provider_ref.startswith(REFUND_PREFIX):
            raise ProviderNotConfiguredError(f"mock refund {provider_ref} does not exist")
        payment_ref = (MockProviderObject.objects.filter(payment_id=obj.payment_id)
                       .exclude(provider_ref__startswith=REFUND_PREFIX)
                       .values_list("provider_ref", flat=True).first()) or ""
        return ProviderRefund(
            provider_ref=obj.provider_ref,
            status=obj.status,
            provider_status=obj.status,
            amount_minor=obj.amount_minor,
            reason="" if obj.reason == "counted" else obj.reason,
            payment_ref=payment_ref,
        )

    def verify_callback(self, *, body: bytes, headers: Mapping[str, str],
                        source_ip: Optional[str]) -> CallbackVerdict:
        # The mock delivers its callbacks in-process (payments.drive_mock);
        # nothing arriving over HTTP is the mock.
        return CallbackVerdict(accepted=False, reason="mock_callbacks_are_in_process")


__all__ = [
    "MockProvider",
    "REFUND_PREFIX",
    "checkout_path",
    "mock_allowed",
    "mock_ref",
    "mock_refund_ref",
    "set_mock_refund_state",
    "set_mock_state",
]

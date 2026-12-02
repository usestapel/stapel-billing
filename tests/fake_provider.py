"""An in-memory reference-payment provider for the core suite.

It plays a real provider's side of the interface — objects with ids that
belong to one merchant account, idempotence keys honoured for a window,
callbacks that pass a transport check and carry only a pointer — so the core
paths (create, callback, poll, refresh, capture, refund) run without any
concrete provider adapter installed. Adapter packages test their own wire
format against their own fakes.

Failure injection (``state.fail_next``): ``"transport"`` (no answer),
``"lost"`` (the provider acted, the answer was lost), ``"reject"`` (a
measured refusal).
"""

from __future__ import annotations

import json
import uuid
from typing import Mapping, Optional

from stapel_billing.providers.base import (
    CallbackVerdict,
    PaymentProvider,
    ProviderPayment,
    ProviderPaymentRequest,
    ProviderRefund,
    ProviderRejected,
    ProviderUnavailable,
)

#: The header the fake's transport check accepts (a stand-in for a signature
#: or a source-address check).
SIGNATURE_HEADER = "X-Fake-Signature"
SIGNATURE_OK = "valid"


class FakeState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.objects: dict = {}
        self.refunds: dict = {}
        self.by_key: dict = {}
        self.calls: list = []
        self.fail_next: list = []
        self.refund_status = "succeeded"
        self.test = False

    def forget_keys(self):
        """The provider's idempotence window has passed."""
        self.by_key.clear()

    def add_object(self, *, account_id, amount_minor, currency="RUB", status="pending",
                   payment_id="", test=False) -> str:
        ref = str(uuid.uuid4())
        self.objects[ref] = {
            "status": status, "amount_minor": amount_minor, "currency": currency,
            "account_id": account_id, "payment_id": payment_id, "reason": "",
            "test": test, "refunded_minor": 0, "held": False,
        }
        return ref

    def set_status(self, ref, status, *, reason="", amount_minor=None, held=False):
        obj = self.objects[ref]
        obj.update({"status": status, "reason": reason, "held": held})
        if amount_minor is not None:
            obj["amount_minor"] = amount_minor

    def ops(self, op):
        return [c for c in self.calls if c["op"] == op]

    def set_refund(self, rid, status, *, reason="", measured=None):
        row = self.refunds[rid]
        row.update({"status": status, "reason": reason})
        if measured is not None:
            row["measured"] = measured

    def refund_notification(self, rid, *, payment_ref=None) -> bytes:
        row = self.refunds.get(rid) or {}
        return json.dumps({"refund_id": rid, "id": payment_ref or row.get("payment", ""),
                           "status": "succeeded"}).encode()

    def notification(self, ref, *, payment_id=None) -> bytes:
        body = {"id": ref}
        if payment_id is not None:
            body["metadata"] = {"payment_id": payment_id}
        return json.dumps(body).encode()


STATE = FakeState()


class FakeProvider(PaymentProvider):
    name = "fake"
    reference_payments = True

    def create_checkout_session(self, **kwargs):  # pragma: no cover - not a credit provider
        raise NotImplementedError

    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:  # pragma: no cover
        raise NotImplementedError

    def cancel_subscription(self, subscription_id: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def verify_webhook(self, payload: bytes, signature: str) -> dict:  # pragma: no cover
        raise ValueError("not a webhook provider")

    def _inject(self, op, merchant=None, key=None):
        STATE.calls.append({"op": op, "account": getattr(merchant, "account_id", None),
                            "secret": getattr(merchant, "secret", None), "key": key})
        if STATE.fail_next:
            failure = STATE.fail_next.pop(0)
            if failure == "transport":
                raise ProviderUnavailable(f"fake {op}: connection reset")
            if failure == "reject":
                raise ProviderRejected("invalid_request", "refused")
            return failure == "lost"
        return False

    def _snapshot(self, ref) -> ProviderPayment:
        obj = STATE.objects[ref]
        status = obj["status"]
        return ProviderPayment(
            provider_ref=ref,
            status="pending" if obj["held"] else status,
            provider_status="held" if obj["held"] else status,
            amount_minor=obj["amount_minor"],
            currency=obj["currency"],
            account_id=obj["account_id"],
            payment_id=obj["payment_id"],
            confirmation={"type": "redirect", "url": f"https://pay.example/checkout/{ref}"},
            paid=status == "succeeded",
            test=obj["test"],
            reason=obj["reason"],
            refunded_minor=obj["refunded_minor"],
            awaiting_capture=obj["held"],
        )

    def create_payment(self, *, merchant, request: ProviderPaymentRequest) -> ProviderPayment:
        lost = self._inject("create", merchant, request.idempotence_key)
        key = ("create", merchant.account_id, request.idempotence_key)
        ref = STATE.by_key.get(key)
        if ref is None:
            ref = STATE.add_object(
                account_id=merchant.account_id, amount_minor=request.amount_minor,
                currency=request.currency, payment_id=str(request.metadata.get("payment_id") or ""),
                test=STATE.test,
            )
            STATE.by_key[key] = ref
        if lost:
            raise ProviderUnavailable("fake create: read timed out after the provider acted")
        return self._snapshot(ref)

    def fetch_payment(self, *, merchant, provider_ref: str) -> ProviderPayment:
        self._inject("fetch", merchant)
        obj = STATE.objects.get(provider_ref)
        if obj is None or obj["account_id"] != merchant.account_id:
            raise ProviderUnavailable("fake fetch: not found for these credentials")
        return self._snapshot(provider_ref)

    def capture_payment(self, *, merchant, provider_ref, amount_minor, currency, idempotence_key):
        self._inject("capture", merchant, idempotence_key)
        obj = STATE.objects[provider_ref]
        obj.update({"status": "succeeded", "held": False})
        return self._snapshot(provider_ref)

    def refund_payment(self, *, merchant, provider_ref: str, amount_minor: int,
                       currency: str, idempotence_key: str) -> ProviderRefund:
        lost = self._inject("refund", merchant, idempotence_key)
        key = ("refund", merchant.account_id, idempotence_key)
        rid = STATE.by_key.get(key)
        if rid is None:
            rid = str(uuid.uuid4())
            STATE.refunds[rid] = {"payment": provider_ref, "amount_minor": amount_minor,
                                  "status": STATE.refund_status}
            STATE.objects[provider_ref]["refunded_minor"] += amount_minor
            STATE.by_key[key] = rid
        if lost:
            raise ProviderUnavailable("fake refund: read timed out after the provider acted")
        return self._refund(rid)

    def _refund(self, rid) -> ProviderRefund:
        row = STATE.refunds[rid]
        return ProviderRefund(provider_ref=rid, status=row["status"], provider_status=row["status"],
                              amount_minor=row.get("measured", row["amount_minor"]),
                              reason=row.get("reason", ""), payment_ref=row["payment"])

    def fetch_refund(self, *, merchant, provider_ref: str) -> ProviderRefund:
        self._inject("fetch_refund", merchant)
        row = STATE.refunds.get(provider_ref)
        if row is None:
            raise ProviderUnavailable("fake fetch_refund: not found")
        return self._refund(provider_ref)

    def verify_callback(self, *, body: bytes, headers: Mapping[str, str],
                        source_ip: Optional[str]) -> CallbackVerdict:
        if (headers or {}).get(SIGNATURE_HEADER) != SIGNATURE_OK:
            return CallbackVerdict(accepted=False, reason="signature_invalid")
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            return CallbackVerdict(accepted=False, reason="body_unreadable")
        if data.get("refund_id"):
            return CallbackVerdict(accepted=True, provider_ref=str(data.get("id") or ""),
                                   event_type="refund", refund_ref=str(data["refund_id"]))
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        return CallbackVerdict(accepted=True, provider_ref=str(data.get("id") or ""),
                               event_type="payment", payment_id=str(metadata.get("payment_id") or ""))


__all__ = ["FakeProvider", "FakeState", "SIGNATURE_HEADER", "SIGNATURE_OK", "STATE"]

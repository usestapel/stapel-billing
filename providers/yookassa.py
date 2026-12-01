"""YooKassaProvider — reference payments through the YooKassa API v3.

Install with the extra: ``pip install "stapel-billing[yookassa]"``.

What it does, per the provider's public API reference (OpenAPI
specification and the "interaction format" / "webhooks" guides):

* ``POST /payments`` with HTTP Basic auth (shop id : secret key) and an
  ``Idempotence-Key`` header (≤ 64 chars; the provider honours it for 24
  hours) — billing passes the payment id, so a retry returns the same
  payment. ``capture: true`` (one stage), ``payment_method_data.type`` from
  the method (``sbp`` → ``sbp``, ``card`` → ``bank_card``, ``sberpay`` →
  ``sberbank``), ``confirmation`` ``redirect`` (default) or ``qr``, our id in
  ``metadata.payment_id``.
* ``GET /payments/{id}`` — the only answer a money decision is taken on.
* ``POST /payments/{id}/capture`` — only for a payment the provider holds
  (``waiting_for_capture``) when ``YOOKASSA_WAITING_FOR_CAPTURE="capture"``.
* ``POST /refunds`` with an ``Idempotence-Key``.
* Callbacks (``{"type": "notification", "event": ..., "object": {...}}``)
  carry no signature; the provider documents checking the source address
  and the object's current status. Both are done: the source IP must be in
  ``YOOKASSA_CALLBACK_NETWORKS`` and the object is re-fetched — the body's
  status and amount are never used.

Status mapping (provider → billing): ``pending`` → pending;
``waiting_for_capture`` → pending (held, see above); ``succeeded`` →
succeeded; ``canceled`` → ``expired`` for ``expired_on_confirmation`` /
``expired_on_capture``, ``cancelled`` for ``canceled_by_merchant``,
otherwise ``failed`` (the reason is kept).

HTTP 500 from the provider means "result unknown" (its own guide): it is a
``ProviderUnavailable`` and the same request is repeated later with the same
key — never read as a failure.

Responses are untrusted structured text and are parsed with pydantic
models (``extra="ignore"``) before anything is read from them.
"""
from __future__ import annotations

import ipaddress
import json
import logging
from typing import Any, Mapping, Optional

from .base import (
    CallbackVerdict,
    PaymentProvider,
    ProviderNotConfiguredError,
    ProviderPayment,
    ProviderPaymentRequest,
    ProviderRefund,
    ProviderRejected,
    ProviderUnavailable,
)

logger = logging.getLogger(__name__)

#: Billing method -> ``payment_method_data.type``.
METHOD_TYPES = {"sbp": "sbp", "card": "bank_card", "sberpay": "sberbank"}

#: Callback events this provider sends about payments and refunds.
CALLBACK_EVENTS = (
    "payment.waiting_for_capture",
    "payment.succeeded",
    "payment.canceled",
    "refund.succeeded",
)

#: ``cancellation_details.reason`` values that mean "nobody paid in time".
EXPIRY_REASONS = ("expired_on_confirmation", "expired_on_capture")

#: Provider ids are 36 characters (PaymentId / RefundId: minLength=maxLength=36).
ID_LENGTH = 36


def _models():
    try:
        from pydantic import BaseModel, ConfigDict
    except ImportError as exc:  # pragma: no cover - the extra installs it
        raise ProviderNotConfiguredError(
            'YooKassaProvider needs the extra: pip install "stapel-billing[yookassa]"'
        ) from exc

    class _Base(BaseModel):
        model_config = ConfigDict(extra="ignore")

    class Amount(_Base):
        value: str
        currency: str

    class Recipient(_Base):
        account_id: Optional[str] = None
        gateway_id: Optional[str] = None

    class Confirmation(_Base):
        type: str
        confirmation_url: Optional[str] = None
        confirmation_data: Optional[str] = None

    class Cancellation(_Base):
        party: Optional[str] = None
        reason: Optional[str] = None

    class PaymentObject(_Base):
        id: str
        status: str
        amount: Amount
        paid: bool = False
        test: bool = False
        recipient: Optional[Recipient] = None
        confirmation: Optional[Confirmation] = None
        cancellation_details: Optional[Cancellation] = None
        metadata: Optional[dict] = None
        created_at: Optional[str] = None
        expires_at: Optional[str] = None
        captured_at: Optional[str] = None
        refunded_amount: Optional[Amount] = None

    class RefundObject(_Base):
        id: str
        payment_id: str
        status: str
        amount: Amount
        cancellation_details: Optional[Cancellation] = None

    class Notification(_Base):
        type: str
        event: str
        object: dict

    return PaymentObject, RefundObject, Notification


def _minor(amount) -> Optional[int]:
    """Minor units in the currency the provider NAMED (never assumed)."""
    from ..payments import decimal_to_minor

    if amount is None:
        return None
    return decimal_to_minor(amount.value, amount.currency)


def map_status(status: str, reason: str) -> str:
    if status == "succeeded":
        return "succeeded"
    if status in ("pending", "waiting_for_capture"):
        return "pending"
    if status == "canceled":
        if reason in EXPIRY_REASONS:
            return "expired"
        if reason == "canceled_by_merchant":
            return "cancelled"
        return "failed"
    # A status this code does not know is not a decision: stay open.
    return "pending"


class YooKassaProvider(PaymentProvider):
    name = "yookassa"

    #: Replaced in tests with a fake (``request(method, url, **kw)`` returning
    #: an object with ``status_code`` and ``json()``/``text``).
    session_factory = None

    # Credit packages are not sold through this provider.
    def create_checkout_session(self, **kwargs):
        raise ProviderNotConfiguredError("YooKassaProvider sells no credit packages")

    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        raise ProviderNotConfiguredError("YooKassaProvider has no portal")

    def cancel_subscription(self, subscription_id: str) -> None:
        raise ProviderNotConfiguredError("YooKassaProvider has no subscriptions")

    def verify_webhook(self, payload: bytes, signature: str) -> dict:
        raise ValueError("YooKassa callbacks go to the payments callback endpoint")

    # ── transport ──

    def _session(self):
        if self.session_factory is not None:
            return self.session_factory()
        import requests

        return requests.Session()

    def _call(self, merchant, method: str, path: str, *, body: Optional[dict] = None,
              idempotence_key: Optional[str] = None) -> dict:
        from ..conf import billing_settings

        if not merchant.account_id or not merchant.secret:
            raise ProviderNotConfiguredError("YooKassa merchant has no shop id or secret key")
        url = str(billing_settings.YOOKASSA_API_URL).rstrip("/") + path
        headers = {"Content-Type": "application/json"}
        if idempotence_key is not None:
            headers["Idempotence-Key"] = idempotence_key[:64]
        timeout = float(billing_settings.YOOKASSA_TIMEOUT_SECONDS or 15)
        try:
            response = self._session().request(
                method, url, json=body, headers=headers,
                auth=(merchant.account_id, merchant.secret), timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001 — every transport failure is "not answered"
            raise ProviderUnavailable(f"yookassa {method} {path}: {type(exc).__name__}") from exc
        status = int(getattr(response, "status_code", 0) or 0)
        try:
            data = response.json()
        except Exception:  # noqa: BLE001
            data = None
        if status == 200 and isinstance(data, dict):
            return data
        code = str((data or {}).get("code") or status) if isinstance(data, dict) else str(status)
        if status in (400, 422) and isinstance(data, dict):
            raise ProviderRejected(code, str(data.get("description") or "")[:200])
        # 401/403: credentials or rights — configuration, not a payment verdict.
        # 404: the object is not visible with these credentials.
        # 429, 5xx, 202: ask again later (500 = "result unknown" per the provider).
        raise ProviderUnavailable(f"yookassa {method} {path}: HTTP {status} {code}")

    # ── mapping ──

    def _snapshot(self, data: Mapping[str, Any]) -> ProviderPayment:
        PaymentObject, _, _ = _models()
        try:
            obj = PaymentObject.model_validate(data)
        except Exception as exc:  # noqa: BLE001 — a malformed answer is no measurement
            raise ProviderUnavailable(f"yookassa: unreadable payment object ({exc.__class__.__name__})") from exc
        reason = (obj.cancellation_details.reason if obj.cancellation_details else "") or ""
        confirmation: dict = {}
        if obj.confirmation is not None:
            if obj.confirmation.type == "qr":
                confirmation = {"type": "qr", "qr_payload": obj.confirmation.confirmation_data or ""}
            else:
                confirmation = {"type": obj.confirmation.type,
                                "url": obj.confirmation.confirmation_url or ""}
        return ProviderPayment(
            provider_ref=obj.id,
            status=map_status(obj.status, reason),
            provider_status=obj.status,
            amount_minor=_minor(obj.amount),
            currency=(obj.amount.currency or "").upper(),
            account_id=(obj.recipient.account_id if obj.recipient else "") or "",
            payment_id=str((obj.metadata or {}).get("payment_id") or ""),
            confirmation=confirmation,
            paid=obj.paid,
            test=obj.test,
            reason=reason,
            expires_at=obj.expires_at,
            succeeded_at=obj.captured_at,
            refunded_minor=_minor(obj.refunded_amount) or 0,
            awaiting_capture=obj.status == "waiting_for_capture",
        )

    def _receipt(self, request, merchant):
        from django.utils.module_loading import import_string

        from ..conf import billing_settings

        builder = billing_settings.YOOKASSA_RECEIPT_BUILDER
        if not builder:
            return None
        fn = import_string(builder) if isinstance(builder, str) else builder
        return fn(request, merchant)

    # ── reference payments ──

    def create_payment(self, *, merchant, request: ProviderPaymentRequest) -> ProviderPayment:
        from ..payments import minor_to_decimal

        types = {**METHOD_TYPES, **dict((merchant.options or {}).get("method_types") or {})}
        method_type = types.get(request.method)
        if not method_type:
            raise ProviderRejected("method_not_supported", request.method)
        per_method = dict((merchant.options or {}).get("confirmation") or {})
        confirmation_type = per_method.get(request.method) or request.confirmation or "redirect"
        if confirmation_type == "qr":
            confirmation = {"type": "qr", "return_url": request.return_url}
        else:
            confirmation = {"type": "redirect", "return_url": request.return_url}
        body = {
            "amount": {
                "value": minor_to_decimal(request.amount_minor, request.currency),
                "currency": request.currency,
            },
            "capture": True,
            "confirmation": confirmation,
            "payment_method_data": {"type": method_type},
            "description": request.description[:128],
            "metadata": {str(k): str(v) for k, v in dict(request.metadata).items()},
        }
        receipt = self._receipt(request, merchant)
        if receipt:
            body["receipt"] = receipt
        data = self._call(merchant, "POST", "/payments", body=body,
                          idempotence_key=request.idempotence_key)
        return self._snapshot(data)

    def fetch_payment(self, *, merchant, provider_ref: str) -> ProviderPayment:
        if len(provider_ref) != ID_LENGTH:
            raise ProviderUnavailable("yookassa: not a payment id")
        return self._snapshot(self._call(merchant, "GET", f"/payments/{provider_ref}"))

    def capture_payment(self, *, merchant, provider_ref: str, amount_minor: int,
                        currency: str, idempotence_key: str) -> ProviderPayment:
        from ..payments import minor_to_decimal

        body = {"amount": {"value": minor_to_decimal(amount_minor, currency), "currency": currency}}
        data = self._call(merchant, "POST", f"/payments/{provider_ref}/capture", body=body,
                          idempotence_key=idempotence_key)
        return self._snapshot(data)

    def refund_payment(self, *, merchant, provider_ref: str, amount_minor: int,
                       currency: str, idempotence_key: str) -> ProviderRefund:
        from ..payments import minor_to_decimal

        _, RefundObject, _ = _models()
        body = {
            "payment_id": provider_ref,
            "amount": {"value": minor_to_decimal(amount_minor, currency), "currency": currency},
        }
        data = self._call(merchant, "POST", "/refunds", body=body,
                          idempotence_key=idempotence_key)
        try:
            obj = RefundObject.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable("yookassa: unreadable refund object") from exc
        status = {"succeeded": "succeeded", "canceled": "failed"}.get(obj.status, "pending")
        return ProviderRefund(
            provider_ref=obj.id,
            status=status,
            provider_status=obj.status,
            amount_minor=_minor(obj.amount),
            reason=(obj.cancellation_details.reason if obj.cancellation_details else "") or "",
        )

    def verify_callback(self, *, body: bytes, headers: Mapping[str, str],
                        source_ip: Optional[str]) -> CallbackVerdict:
        from ..conf import billing_settings

        networks = []
        for raw in billing_settings.YOOKASSA_CALLBACK_NETWORKS or []:
            try:
                networks.append(ipaddress.ip_network(str(raw), strict=False))
            except ValueError:
                logger.error("billing: YOOKASSA_CALLBACK_NETWORKS has an invalid entry %r", raw)
        try:
            address = ipaddress.ip_address(str(source_ip or ""))
        except ValueError:
            return CallbackVerdict(accepted=False, reason="source_ip_missing")
        if not any(address in net for net in networks if net.version == address.version):
            return CallbackVerdict(accepted=False, reason="source_ip_not_allowed")
        _, _, Notification = _models()
        try:
            note = Notification.model_validate(json.loads(body or b"{}"))
        except Exception:  # noqa: BLE001
            return CallbackVerdict(accepted=False, reason="body_unreadable")
        if note.type != "notification":
            return CallbackVerdict(accepted=False, reason="not_a_notification")
        if note.event.startswith("refund."):
            ref = str(note.object.get("payment_id") or "")
        else:
            ref = str(note.object.get("id") or "")
        if len(ref) != ID_LENGTH:
            return CallbackVerdict(accepted=False, event_type=note.event, reason="object_id_invalid")
        metadata = note.object.get("metadata") if isinstance(note.object.get("metadata"), dict) else {}
        return CallbackVerdict(
            accepted=True,
            provider_ref=ref,
            event_type=note.event[:64],
            payment_id=str((metadata or {}).get("payment_id") or "")[:64],
        )


__all__ = ["CALLBACK_EVENTS", "METHOD_TYPES", "YooKassaProvider", "map_status"]

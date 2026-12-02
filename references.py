"""Reference types: what a payment can pay for, and what it costs.

A reference is a host object billing knows only by ``(reference_type,
reference_key)``. The host declares each type in
``STAPEL_BILLING["REFERENCE_TYPES"]``::

    "REFERENCE_TYPES": {
        "acme.invoice": {
            "quote_function": "acme.invoice.quote",   # comm Function name
            # or "quote_callable": "acme.billing.quote_invoice",
            "allow_repeat_payments": False,
            # True when a consumer of this type's payment facts reads only
            # the single-reference shape (top-level reference_type /
            # reference_key): such an item is refused in a multi-item
            # payment instead of being paid and never settled.
            "single_item_only": False,
        },
    }

Billing never trusts an amount from the client: every item is QUOTED
server-side when a payment is created. A quote answers:

    {"payable": bool, "amount_minor": int, "currency": "RUB",
     "scope_key": "...", "description": "...", "facets": {"k": "v"},
     "reason": "..."}   # reason when not payable

The quote is called with ``{"reference_type", "reference_key", "payer_id"}``
and decides access too — "may this payer pay this reference" is host
knowledge, so a reference the payer may not pay answers ``payable: false``
(``reason: "forbidden"``), never a number.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Optional

#: How long a facet key/value may be (the column widths).
FACET_KEY_MAX = 64
FACET_VALUE_MAX = 255


class QuoteUnavailable(RuntimeError):
    """The quote could not be obtained or was not a usable answer.

    Not a verdict about the reference: no amount was measured, so no
    payment is created (nothing is charged on a guess).
    """


class UnknownReferenceType(LookupError):
    pass


@dataclass(frozen=True)
class Quote:
    reference_type: str
    reference_key: str
    payable: bool
    amount_minor: int
    currency: str
    scope_key: str
    description: str = ""
    facets: Mapping[str, str] = field(default_factory=dict)
    reason: str = ""


def reference_types() -> dict:
    from .conf import billing_settings

    raw = billing_settings.REFERENCE_TYPES or {}
    return {str(k): dict(v or {}) for k, v in raw.items() if v is not None}


def reference_type(name: str) -> dict:
    spec = reference_types().get(name)
    if spec is None:
        raise UnknownReferenceType(name)
    return spec


def _call_quote(spec: dict, payload: dict):
    function_name = spec.get("quote_function")
    if function_name:
        from stapel_core.comm import call

        return call(str(function_name), payload)
    dotted = spec.get("quote_callable")
    if dotted:
        from django.utils.module_loading import import_string

        target = import_string(dotted) if isinstance(dotted, str) else dotted
        return target(payload)
    raise QuoteUnavailable(
        f"reference type {payload['reference_type']!r} declares neither "
        "quote_function nor quote_callable"
    )


def quote(reference_type_name: str, reference_key: str, *, payer_id: str) -> Quote:
    """Ask the host what *reference_key* costs this payer, right now.

    Raises :class:`UnknownReferenceType` for an undeclared type and
    :class:`QuoteUnavailable` when the answer is missing or malformed — a
    payable quote without an integer amount is not a quote.
    """
    spec = reference_type(reference_type_name)
    payload = {
        "reference_type": reference_type_name,
        "reference_key": str(reference_key),
        "payer_id": str(payer_id),
    }
    try:
        reply = _call_quote(spec, payload)
    except QuoteUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 — any provider failure is "no measurement"
        raise QuoteUnavailable(f"{reference_type_name}: quote failed ({exc})") from exc
    return parse_quote(reference_type_name, str(reference_key), reply)


def parse_quote(reference_type_name: str, reference_key: str, reply) -> Quote:
    if not isinstance(reply, Mapping):
        raise QuoteUnavailable(f"{reference_type_name}: quote is not an object")
    payable = bool(reply.get("payable"))
    amount = reply.get("amount_minor")
    if payable:
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise QuoteUnavailable(
                f"{reference_type_name}:{reference_key}: payable quote without a "
                "positive integer amount_minor"
            )
        if not reply.get("scope_key"):
            raise QuoteUnavailable(
                f"{reference_type_name}:{reference_key}: payable quote without scope_key"
            )
    else:
        amount = amount if isinstance(amount, int) and not isinstance(amount, bool) else 0
    currency = str(reply.get("currency") or "").upper()
    if payable and len(currency) != 3:
        raise QuoteUnavailable(
            f"{reference_type_name}:{reference_key}: payable quote without a currency"
        )
    facets = {}
    for key, value in dict(reply.get("facets") or {}).items():
        key, value = str(key)[:FACET_KEY_MAX], str(value)[:FACET_VALUE_MAX]
        if key:
            facets[key] = value
    return Quote(
        reference_type=reference_type_name,
        reference_key=reference_key,
        payable=payable,
        amount_minor=int(amount),
        currency=currency,
        scope_key=str(reply.get("scope_key") or ""),
        description=str(reply.get("description") or "")[:255],
        facets=facets,
        reason="" if payable else str(reply.get("reason") or "not_payable")[:64],
    )


def allows_repeat_payments(reference_type_name: str) -> bool:
    spec: Optional[dict] = reference_types().get(reference_type_name)
    return bool(spec and spec.get("allow_repeat_payments"))


def single_item_only(reference_type_name: str) -> bool:
    """Whether *reference_type_name* may only be paid for on its own.

    A payment fact carries the top-level ``reference_type`` /
    ``reference_key`` only when it pays for exactly one reference. A
    subscriber that reads only that shape never sees the item inside a
    multi-item payment, so it would stay unsettled although its money was
    taken. The host declares such types; the default is permissive.
    """
    spec: Optional[dict] = reference_types().get(reference_type_name)
    return bool(spec and spec.get("single_item_only"))


__all__ = [
    "Quote",
    "QuoteUnavailable",
    "UnknownReferenceType",
    "allows_repeat_payments",
    "parse_quote",
    "quote",
    "reference_type",
    "reference_types",
    "single_item_only",
]

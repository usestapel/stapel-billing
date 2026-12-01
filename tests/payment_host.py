"""A test host for reference payments: two scopes, invoices, two merchants.

The quote callable is what a host's ``quote_function`` would be: it owns
access ("may this payer pay this invoice") and the amount due now.
Fixture ids are realistic: provider ids are 36-character UUID-shaped
strings, shop ids are numeric strings, as the provider's reference shows.
"""

from __future__ import annotations

#: reference_key -> {"scope", "amount", "payable", "payers", "facets"}
INVOICES: dict = {}

SCOPE_A = "ws-0b6f1c9e-3d2a-4e8f-9a71-2c4d5e6f7a80"
SCOPE_B = "ws-7d1e2f3a-4b5c-4d6e-8f90-a1b2c3d4e5f6"

#: Realistic merchant account ids (numeric strings) and secret keys (live_/test_ prefixed).
SHOP_A = "100500"
SHOP_B = "100777"
SECRET_A = "test_Fh8hUAVVBGUGbjmlzba6TB0iyUbos_lueTHE-axOwM0"
SECRET_B = "test_Kq2nXyVbPpLmRt7sZw9cJd4eHg6aUf1oNiMb-c3vQsY"

REFERENCE_TYPE = "acme.invoice"


def reset():
    INVOICES.clear()


def add_invoice(key, *, scope=SCOPE_A, amount=450000, payers=("*",), payable=True, facets=None):
    INVOICES[str(key)] = {
        "scope": scope,
        "amount": amount,
        "payable": payable,
        "payers": set(payers),
        "facets": facets or {"unit": "12"},
    }


def quote(payload):
    row = INVOICES.get(payload["reference_key"])
    if row is None:
        return {"payable": False, "reason": "not_found"}
    if "*" not in row["payers"] and payload["payer_id"] not in row["payers"]:
        return {"payable": False, "reason": "forbidden"}
    if not row["payable"] or row["amount"] <= 0:
        return {"payable": False, "reason": "paid", "amount_minor": 0}
    return {
        "payable": True,
        "amount_minor": row["amount"],
        "currency": "RUB",
        "scope_key": row["scope"],
        "description": f"Invoice {payload['reference_key']}",
        "facets": row["facets"],
    }


def quote_returning_none(payload):
    return {"payable": True, "amount_minor": None, "currency": "RUB", "scope_key": SCOPE_A}


def billing_settings(base: dict, *, provider_a="mock", provider_b="fake") -> dict:
    return {
        **base,
        "REFERENCE_PROVIDERS": {"fake": "stapel_billing.tests.fake_provider.FakeProvider"},
        "REFERENCE_TYPES": {
            REFERENCE_TYPE: {"quote_callable": "stapel_billing.tests.payment_host.quote"},
        },
        "MERCHANTS": {
            SCOPE_A: {"provider": provider_a, "account_id": SHOP_A, "secret": SECRET_A,
                      "methods": ["sbp", "card", "sberpay"], "recipient_name": "Recipient A",
                      "test": True},
            SCOPE_B: {"provider": provider_b, "account_id": SHOP_B, "secret": SECRET_B,
                      "methods": ["sbp", "card"], "recipient_name": "Recipient B"},
        },
        "REDIRECT_ALLOWED_ORIGINS": ["https://app.example.com"],
        "PAYMENT_RETURN_URL_PREFIXES": ["acme://payments/"],
        "PAYMENT_RETURN_URL": "https://app.example.com/payments",
    }


PROTOTYPE = {"PRESET": "public_space", "OPTIONS": {"stage": "prototype"}}
LIVE = {"PRESET": "public_space", "OPTIONS": {"stage": "live"}}

"""Per-scope merchant: who receives the money for a scope's references.

Every reference payment is created for exactly one scope (``scope_key``,
opaque to billing), and the money goes to that scope's merchant — the
account at the provider that the host configured for it. Billing never
picks a merchant from the request: the scope comes from the server-side
quotes, and ``STAPEL_BILLING["MERCHANT_RESOLVER"]`` maps it to credentials.

Secrets are never stored in the database and never logged. The default
resolver reads them from the process environment at call time
(``secret_env``); a host with a vault points the resolver at its own
callable. ``Merchant.secret`` is excluded from ``repr`` so a log line or a
traceback that prints a merchant does not print the key.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

#: Methods a merchant offers when its configuration names none.
DEFAULT_METHODS = ("sbp", "card", "sberpay")

#: Width of ``Payment.desk_ref``.
DESK_REF_MAX_LENGTH = 64


@dataclass(frozen=True)
class Merchant:
    """One merchant account at one provider.

    Attributes:
        provider: Registered provider name (``REFERENCE_PROVIDERS``), e.g.
            ``"mock"`` or an adapter's name (``providers/registry.py``).
        account_id: The merchant's public id at the provider (shop id).
        secret: The API secret. Never persisted, never in ``repr``.
        methods: Payment methods this merchant accepts.
        enabled: False = payments are configured but switched off; the
            reason is shown to the payer.
        test: The provider account is a test account (no real money).
        recipient_name: Who the payer pays, as shown before paying.
        currency: Settlement currency of the account.
        reason: Why the merchant is disabled (machine word).
        options: Provider-specific options (confirmation type per method …).
        desk_ref: The host's opaque, stable id of the cash desk (provider
            connection) behind this merchant, at most 64 characters; copied
            onto every payment created through it. Never a secret.
    """

    provider: str
    account_id: str = ""
    secret: str = field(default="", repr=False)
    methods: tuple = DEFAULT_METHODS
    enabled: bool = True
    test: bool = False
    recipient_name: str = ""
    currency: str = "RUB"
    reason: str = ""
    options: Mapping[str, Any] = field(default_factory=dict)
    desk_ref: str = ""

    def __post_init__(self):
        if not isinstance(self.desk_ref, str) or len(self.desk_ref) > DESK_REF_MAX_LENGTH:
            raise ValueError(
                f"Merchant.desk_ref must be a string of at most {DESK_REF_MAX_LENGTH} characters"
            )
        if self.desk_ref and self.desk_ref == self.secret:
            raise ValueError("Merchant.desk_ref must not be the merchant's secret")


def merchant_from_mapping(raw: Mapping[str, Any]) -> Merchant:
    """Build a :class:`Merchant` from a settings dict.

    ``secret_env`` names an environment variable read NOW (per call), so a
    rotated secret takes effect without a restart and the settings module
    never holds the value.
    """
    secret = str(raw.get("secret") or "")
    env_name = raw.get("secret_env")
    if not secret and env_name:
        secret = os.environ.get(str(env_name), "")  # noqa: CFG001 — a per-merchant secret named by config
    methods = raw.get("methods") or DEFAULT_METHODS
    return Merchant(
        provider=str(raw.get("provider") or ""),
        account_id=str(raw.get("account_id") or ""),
        secret=secret,
        methods=tuple(str(m) for m in methods),
        enabled=bool(raw.get("enabled", True)),
        test=bool(raw.get("test", False)),
        recipient_name=str(raw.get("recipient_name") or ""),
        currency=str(raw.get("currency") or "RUB").upper(),
        reason=str(raw.get("reason") or ""),
        options=dict(raw.get("options") or {}),
        desk_ref="" if raw.get("desk_ref") is None else raw.get("desk_ref"),
    )


def settings_merchant_resolver(scope_key: str) -> Optional[Merchant]:
    """Default resolver: ``STAPEL_BILLING["MERCHANTS"]`` by scope, then ``"*"``.

    ``MERCHANTS = {"<scope_key>": {...}, "*": {...}}`` — the ``"*"`` entry is
    the merchant of every scope without its own. No entry = payments are
    unavailable for that scope (``None``).
    """
    from .conf import billing_settings

    table = billing_settings.MERCHANTS or {}
    raw = table.get(scope_key)
    if raw is None:
        raw = table.get("*")
    if raw is None:
        return None
    if isinstance(raw, Merchant):
        return raw
    return merchant_from_mapping(raw)


def resolve_merchant(scope_key: str) -> Optional[Merchant]:
    """The merchant for *scope_key*, through ``MERCHANT_RESOLVER``.

    The resolver may return a :class:`Merchant`, a mapping, or ``None``.
    """
    from .conf import billing_settings

    resolver = billing_settings.MERCHANT_RESOLVER
    result = resolver(scope_key)
    if result is None or isinstance(result, Merchant):
        return result
    if isinstance(result, Mapping):
        return merchant_from_mapping(result)
    raise TypeError(
        f"MERCHANT_RESOLVER returned {type(result).__name__}; expected a "
        "Merchant, a mapping or None"
    )


__all__ = [
    "DEFAULT_METHODS",
    "DESK_REF_MAX_LENGTH",
    "Merchant",
    "merchant_from_mapping",
    "resolve_merchant",
    "settings_merchant_resolver",
]

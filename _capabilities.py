"""stapel-billing capabilities.json emitter — thin shim over stapel_tools.capabilities.

The axis rules are module-level so ``tests/test_contract.py`` reads the same
ones the emitter uses.
"""
from pathlib import Path

from stapel_tools.capabilities import axis_group_rules, run_capabilities_cli


#: Which settings keys are configuration AXES. PAYMENT_PROVIDER selects the
#: payment backend; the ``BILLING_*`` route axes mount URL blocks;
#: CANCEL_SURVEY makes the cancel ask why.
#: CREDIT_PACKAGES / PLANS are catalog-override extension points (curated in
#: docs/capabilities.meta.json); Stripe keys and redirect URLs are
#: secrets/tuning — neither axes nor extension points.
def IS_AXIS(key):  # noqa: N802 - a rule, exported under the name it is used by
    from stapel_billing.conf import SURFACE_AXES

    return key in ("PAYMENT_PROVIDER", "CANCEL_SURVEY") or key in SURFACE_AXES


AXIS_GROUP = axis_group_rules(
    exact={
        "PAYMENT_PROVIDER": "billing.provider",
        "CANCEL_SURVEY": "billing.subscriptions",
        "BILLING_CREDITS": "billing.credits",
        "BILLING_CREDIT_PURCHASES": "billing.credits",
        "BILLING_STRIPE_WEBHOOK": "billing.webhooks",
        "BILLING_INTERNAL_API": "billing.internal",
        "BILLING_REFERENCE_PAYMENTS": "billing.reference_payments",
    }
)


def main(argv=None):
    from stapel_billing._codegen import _configure

    _configure()
    from stapel_billing.conf import DEFAULTS
    from stapel_billing.urls import GATE_REGISTRY

    return run_capabilities_cli(
        argv,
        repo=Path(__file__).resolve().parent,
        canonical_prefix="/billing/api/v1",
        defaults=DEFAULTS,
        registry=GATE_REGISTRY,
        is_axis=IS_AXIS,
        axis_group=AXIS_GROUP,
        prog="stapel-billing-capabilities",
    )


if __name__ == "__main__":
    raise SystemExit(main())

"""Custom error keys for the billing service."""

from stapel_core.django.api.errors import ErrorKeysView, register_service_errors

ERR_404_WALLET_NOT_FOUND = "error.404.wallet_not_found"
ERR_404_SUBSCRIPTION_NOT_FOUND = "error.404.subscription_not_found"
ERR_404_TRANSACTION_NOT_FOUND = "error.404.transaction_not_found"
ERR_402_INSUFFICIENT_CREDITS = "error.402.insufficient_credits"
ERR_400_INVALID_PACKAGE = "error.400.invalid_package"
ERR_400_INVALID_PLAN = "error.400.invalid_plan"
ERR_400_AMOUNT_INVALID = "error.400.amount_invalid"
ERR_400_INVALID_STRIPE_SIGNATURE = "error.400.invalid_stripe_signature"
ERR_400_REDIRECT_URL_NOT_CONFIGURED = "error.400.redirect_url_not_configured"
ERR_400_REDIRECT_URL_NOT_ALLOWED = "error.400.redirect_url_not_allowed"
ERR_400_INVALID_WEBHOOK_PAYLOAD = "error.400.invalid_webhook_payload"
# The cancellation survey (cancellation.py)
ERR_400_CANCELLATION_SURVEY_REQUIRED = "error.400.cancellation_survey_required"
ERR_400_CANCELLATION_REASON_INVALID = "error.400.cancellation_reason_invalid"
ERR_400_CANCELLATION_COMMENT_TOO_SHORT = "error.400.cancellation_comment_too_short"
ERR_400_CANCELLATION_COMMENT_TOO_LONG = "error.400.cancellation_comment_too_long"
ERR_403_FORBIDDEN_BILLING = "error.403.forbidden_billing"
ERR_409_DUPLICATE_WEBHOOK = "error.409.duplicate_webhook_event"
ERR_409_SUBSCRIPTION_NOT_PAID = "error.409.subscription_not_paid"
ERR_409_NO_BILLING_ACCOUNT = "error.409.no_billing_account"
ERR_409_PLAN_NOT_PURCHASABLE = "error.409.plan_not_purchasable"

# Reference payments (payments.py, since 0.26.0)
ERR_400_PAYMENT_ITEMS_INVALID = "error.400.payment_items_invalid"
ERR_400_PAYMENT_ITEMS_MIXED = "error.400.payment_items_mixed"
ERR_400_REFERENCE_TYPE_UNKNOWN = "error.400.reference_type_unknown"
ERR_400_PAYMENT_METHOD_UNAVAILABLE = "error.400.payment_method_unavailable"
ERR_400_IDEMPOTENCY_KEY_INVALID = "error.400.idempotency_key_invalid"
ERR_400_SETTLEMENT_STATUS_INVALID = "error.400.settlement_status_invalid"
ERR_400_MOCK_OUTCOME_INVALID = "error.400.mock_outcome_invalid"
ERR_403_PAYMENTS_FORBIDDEN = "error.403.payments_forbidden"
ERR_404_PAYMENT_NOT_FOUND = "error.404.payment_not_found"
ERR_409_REFERENCE_NOT_PAYABLE = "error.409.reference_not_payable"
ERR_409_PAYMENTS_UNAVAILABLE = "error.409.payments_unavailable"
ERR_409_PAYMENT_AMOUNT_CHANGED = "error.409.payment_amount_changed"
ERR_409_IDEMPOTENCY_KEY_REUSED = "error.409.idempotency_key_reused"
ERR_409_PAYMENT_NOT_REFUNDABLE = "error.409.payment_not_refundable"
ERR_409_REFUND_AMOUNT_INVALID = "error.409.refund_amount_invalid"
ERR_409_PAYMENT_NOT_SUBMITTED = "error.409.payment_not_submitted"
ERR_502_PAYMENT_PROVIDER_UNAVAILABLE = "error.502.payment_provider_unavailable"
ERR_503_QUOTE_UNAVAILABLE = "error.503.quote_unavailable"
ERR_400_PAYMENT_ITEMS_SINGLE_ONLY = "error.400.payment_items_single_only"
# A host that sells no credits (PAYMENT_PROVIDER = None, since 0.26.1)
ERR_501_CREDIT_PURCHASES_DISABLED = "error.501.credit_purchases_disabled"

BILLING_ERRORS = {
    ERR_404_WALLET_NOT_FOUND: "Wallet not found",
    ERR_404_SUBSCRIPTION_NOT_FOUND: "Subscription not found",
    ERR_404_TRANSACTION_NOT_FOUND: "Transaction not found",
    ERR_402_INSUFFICIENT_CREDITS: "Insufficient credits",
    ERR_400_INVALID_PACKAGE: "Invalid credit package",
    ERR_400_INVALID_PLAN: "Invalid subscription plan",
    ERR_400_AMOUNT_INVALID: "Amount must be a positive integer",
    ERR_400_INVALID_STRIPE_SIGNATURE: "Invalid Stripe webhook signature",
    ERR_400_REDIRECT_URL_NOT_CONFIGURED: (
        "Redirect URL not provided and no fallback configured"
    ),
    ERR_400_REDIRECT_URL_NOT_ALLOWED: (
        "Redirect URL origin is not allowlisted for this deployment"
    ),
    ERR_400_INVALID_WEBHOOK_PAYLOAD: "Invalid Stripe webhook payload",
    ERR_400_CANCELLATION_SURVEY_REQUIRED: "Choose a reason for cancelling",
    ERR_400_CANCELLATION_REASON_INVALID: "Unknown cancellation reason",
    ERR_400_CANCELLATION_COMMENT_TOO_SHORT: "The comment must be at least {min_length} characters long",
    ERR_400_CANCELLATION_COMMENT_TOO_LONG: "The comment must be at most {max_length} characters long",
    ERR_403_FORBIDDEN_BILLING: "Forbidden: cannot manage this billing account",
    ERR_409_DUPLICATE_WEBHOOK: "Stripe event already processed",
    ERR_409_SUBSCRIPTION_NOT_PAID: "There is no paid subscription to cancel",
    ERR_409_NO_BILLING_ACCOUNT: (
        "There is no billing account at the payment provider to manage yet"
    ),
    ERR_400_PAYMENT_ITEMS_INVALID: "The payment must name between 1 and 50 distinct items",
    ERR_400_PAYMENT_ITEMS_MIXED: "These items belong to different recipients or currencies and cannot be paid together",
    ERR_400_REFERENCE_TYPE_UNKNOWN: "This kind of item cannot be paid for here",
    ERR_400_PAYMENT_METHOD_UNAVAILABLE: "This payment method is not available for this recipient",
    ERR_400_IDEMPOTENCY_KEY_INVALID: "An idempotency key of up to 255 characters is required",
    ERR_400_SETTLEMENT_STATUS_INVALID: "Unknown settlement status",
    ERR_400_MOCK_OUTCOME_INVALID: "Unknown mock payment outcome",
    ERR_403_PAYMENTS_FORBIDDEN: "You cannot view or manage these payments",
    ERR_404_PAYMENT_NOT_FOUND: "Payment not found",
    ERR_409_REFERENCE_NOT_PAYABLE: "One or more items cannot be paid right now",
    ERR_409_PLAN_NOT_PURCHASABLE: "This plan cannot be bought right now",
    ERR_409_PAYMENTS_UNAVAILABLE: "Online payment is not available for this recipient",
    ERR_409_PAYMENT_AMOUNT_CHANGED: "The amount due has changed; confirm the new amount",
    ERR_409_IDEMPOTENCY_KEY_REUSED: "This idempotency key was already used for a different request",
    ERR_409_PAYMENT_NOT_REFUNDABLE: "Only a succeeded payment can be refunded",
    ERR_409_REFUND_AMOUNT_INVALID: "The refund amount exceeds what can still be refunded",
    ERR_409_PAYMENT_NOT_SUBMITTED: "The payment has not reached the provider yet",
    ERR_502_PAYMENT_PROVIDER_UNAVAILABLE: "The payment provider did not answer; retry with the same idempotency key",
    ERR_503_QUOTE_UNAVAILABLE: "The amount due could not be determined right now",
    ERR_400_PAYMENT_ITEMS_SINGLE_ONLY: "One of these items can only be paid for on its own",
    ERR_501_CREDIT_PURCHASES_DISABLED: "Credits cannot be bought on this service",
}

# Machine-readable recovery hints (remediation) — the canonical "what to do"
# for each key, emitted into the errors.json codegen artifact and consumed by
# the frontend/LLM (frontend-core-architecture §2.5). Vocabulary: retry |
# wait_and_retry | reauthenticate | verify | fix_input | contact_support | bug.
# Declared here (backend = canon) rather than left to the status+name heuristic,
# which lies for several billing keys. Rationale per key:
#
#   * 404 *_not_found (wallet/subscription/transaction) → fix_input, NOT the
#     heuristic's retry-for-404-not_found: retrying the same lookup just loops
#     the failing request. The honest recovery is to correct the identifier
#     (same canon override the notifications/profiles pairs made).
#   * 402 insufficient_credits → fix_input, NOT the heuristic's fall-through
#     retry. This is the payment case: retrying the same spend with the same
#     balance loops forever, and it is not a support/bug matter — the user
#     self-serves by topping up credits or lowering the amount. fix_input is the
#     "the request as-is can't succeed, change what you control" signal; the host
#     maps it to surfacing the top-up / amount affordance.
#   * 400 invalid_package / invalid_plan / amount_invalid → fix_input. Genuine
#     bad-input from the user's request body; matches the heuristic (declared for
#     completeness so every key's canon is explicit).
#   * 400 invalid_stripe_signature / invalid_webhook_payload → contact_support,
#     NOT the heuristic's fix_input. These are machine-to-machine (Stripe → us):
#     there is no user field to "fix". A bad signature/payload means a
#     misconfigured webhook secret or a broken integration — an operator must
#     investigate (precedent: auth's sso_not_configured → contact_support).
#   * 400 redirect_url_not_configured → contact_support, NOT fix_input. This is
#     an operator/deployment misconfiguration (no checkout redirect URL and no
#     FRONTEND_URL fallback), not user input.
#   * 400 redirect_url_not_allowed → contact_support, NOT fix_input. The caller
#     is a first-party client sending its own return URL; a legitimate one that
#     is refused means the deployment has not declared that origin. There is no
#     end-user field to correct, and inviting the client to "try another URL"
#     is exactly the probing the allowlist exists to stop.
#   * 403 forbidden_billing → contact_support, NOT the heuristic's retry-for-403.
#     A genuine authorization boundary ("cannot manage this billing account");
#     retrying loops and re-auth won't grant access — the user asks an admin.
#   * 409 duplicate_webhook_event → retry, NOT the heuristic's fix_input. A
#     re-delivered Stripe event is a benign idempotency signal the service
#     already no-ops; fix_input would falsely flag a field. retry marks it as
#     transient/safe (the actual handler returns 200 for duplicates).
#   * 409 subscription_not_paid → verify, NOT the heuristic's fix_input. There
#     is no input: the cancel endpoint takes no body. The client asked to
#     cancel something that is not there, which means its copy of the
#     subscription disagrees with the server's — re-read GET /subscription and
#     render from `is_paid`. `verify` is the "your state is stale, go look
#     again" signal; fix_input would point the user at a field that does not
#     exist, and retry would loop a request that cannot start succeeding.
#   * 409 no_billing_account → verify, for the same reason: the portal call
#     takes no input, and the account has never paid, so there is nothing at
#     the provider to open. Re-read GET /subscription and offer the portal
#     only when `is_paid` is true.
BILLING_REMEDIATION = {
    ERR_404_WALLET_NOT_FOUND: "fix_input",
    ERR_404_SUBSCRIPTION_NOT_FOUND: "fix_input",
    ERR_404_TRANSACTION_NOT_FOUND: "fix_input",
    ERR_402_INSUFFICIENT_CREDITS: "fix_input",
    ERR_400_INVALID_PACKAGE: "fix_input",
    ERR_400_INVALID_PLAN: "fix_input",
    ERR_400_AMOUNT_INVALID: "fix_input",
    ERR_400_INVALID_STRIPE_SIGNATURE: "contact_support",
    ERR_400_REDIRECT_URL_NOT_CONFIGURED: "contact_support",
    ERR_400_REDIRECT_URL_NOT_ALLOWED: "contact_support",
    ERR_400_INVALID_WEBHOOK_PAYLOAD: "contact_support",
    # The body of POST subscription/cancel: the subscriber completes the survey.
    ERR_400_CANCELLATION_SURVEY_REQUIRED: "fix_input",
    ERR_400_CANCELLATION_REASON_INVALID: "fix_input",
    ERR_400_CANCELLATION_COMMENT_TOO_SHORT: "fix_input",
    ERR_400_CANCELLATION_COMMENT_TOO_LONG: "fix_input",
    ERR_403_FORBIDDEN_BILLING: "contact_support",
    ERR_409_DUPLICATE_WEBHOOK: "retry",
    ERR_409_SUBSCRIPTION_NOT_PAID: "verify",
    ERR_409_NO_BILLING_ACCOUNT: "verify",
    # A plan checkout the caller's subscription state refuses: re-read
    # GET /subscription; params.resolution names what to offer instead.
    ERR_409_PLAN_NOT_PURCHASABLE: "verify",
    # Reference payments: a changed amount, an unpayable item and a reused key
    # mean the client's picture is stale (verify: re-read and re-confirm); a
    # provider that did not answer is retried with the SAME key (retry);
    # a missing quote is transient (wait_and_retry); a recipient without
    # online payment is a deployment fact (contact_support).
    ERR_400_PAYMENT_ITEMS_INVALID: "fix_input",
    ERR_400_PAYMENT_ITEMS_MIXED: "fix_input",
    ERR_400_REFERENCE_TYPE_UNKNOWN: "bug",
    ERR_400_PAYMENT_METHOD_UNAVAILABLE: "fix_input",
    ERR_400_IDEMPOTENCY_KEY_INVALID: "bug",
    ERR_400_SETTLEMENT_STATUS_INVALID: "bug",
    ERR_400_MOCK_OUTCOME_INVALID: "fix_input",
    ERR_403_PAYMENTS_FORBIDDEN: "contact_support",
    ERR_404_PAYMENT_NOT_FOUND: "fix_input",
    ERR_409_REFERENCE_NOT_PAYABLE: "verify",
    ERR_409_PAYMENTS_UNAVAILABLE: "contact_support",
    ERR_409_PAYMENT_AMOUNT_CHANGED: "verify",
    ERR_409_IDEMPOTENCY_KEY_REUSED: "bug",
    ERR_409_PAYMENT_NOT_REFUNDABLE: "verify",
    ERR_409_REFUND_AMOUNT_INVALID: "fix_input",
    ERR_409_PAYMENT_NOT_SUBMITTED: "wait_and_retry",
    ERR_502_PAYMENT_PROVIDER_UNAVAILABLE: "retry",
    ERR_503_QUOTE_UNAVAILABLE: "wait_and_retry",
    # A single-only item in a multi-item payment: pay it separately.
    ERR_400_PAYMENT_ITEMS_SINGLE_ONLY: "fix_input",
    # The deployment sells no credits at all (PAYMENT_PROVIDER = None): a
    # deployment fact no retry changes, like payments_unavailable.
    ERR_501_CREDIT_PURCHASES_DISABLED: "contact_support",
}

register_service_errors(BILLING_ERRORS, remediation=BILLING_REMEDIATION)


class BillingErrorKeysView(ErrorKeysView):
    def get_service_errors(self):
        return BILLING_ERRORS

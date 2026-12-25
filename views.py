"""DRF views for the billing service.

Guest (anonymous session) stance
--------------------------------
With ``AUTH_ANONYMOUS`` on, a guest session is ``is_authenticated``, so a bare
``IsAuthenticated`` says nothing about whether guests belong on a view
(``stapel_core.adoption`` E001/W002). This module's answer follows from what
the endpoints do:

    **money is account business.** A wallet, a ledger, a subscription and a
    Stripe Checkout are all attached to a payer, and a guest session is a
    throwaway identity — it can be minted again with one unauthenticated
    request.

So every wallet/checkout/portal/subscription view denies guests. Two of them
were doing real damage before: ``WalletView`` minted a ``Wallet`` row per
anonymous session, and ``CheckoutView`` let a guest open a *real* Stripe
Checkout whose ``client_reference_id`` names an identity that will be gone by
the time the webhook arrives — a paid session nobody can be credited for.

Two views stay open, deliberately:

* ``CatalogView`` is the public price list — a pricing page is drawn before
  anyone logs in, and it exposes no user data.
* ``StripeWebhookView`` is not a user surface at all: it is signature-gated
  (``verify_webhook`` raises when unconfigured), and Stripe does not
  authenticate.

``InternalDebitView`` is service-to-service (``IsServiceRequest | IsStaffUser``)
and never reachable by a session of any kind.

The gate is added in :meth:`GuestDeniedMixin.get_permissions` rather than by
rewriting each view's ``permission_classes`` — see that class for why.
"""

import logging

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import permissions, status
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView
from stapel_core.django.api.errors import (
    StapelErrorResponse,
    StapelResponse,
)
from stapel_core.django.api.permissions import (
    ANONYMOUS_ALLOWED,
    ANONYMOUS_DENIED,
    IsNotAnonymousUser,
    IsServiceRequest,
    IsStaffUser,
)
from stapel_core.django.openapi.schemas import StapelErrorSerializer

from . import account_closure, cancellation, erased_subjects, redirects, services
from .catalog import CREDIT_PACKAGES, PLANS
from .dto import (
    SimulatedCheckoutResponse,
    CatalogResponse,
    CheckoutResponse,
    CreditDebtResponse,
    CreditHoldResponse,
    CreditLotResponse,
    CreditOperationResponse,
    CustomerPortalResponse,
    ExpiringCreditsResponse,
    PackageResponse,
    PlanResponse,
    SubscriptionResponse,
    TransactionListResponse,
    TransactionResponse,
    WalletResponse,
)
from .errors import (
    ERR_400_INVALID_PACKAGE,
    ERR_400_INVALID_STRIPE_SIGNATURE,
    ERR_400_INVALID_WEBHOOK_PAYLOAD,
    ERR_402_INSUFFICIENT_CREDITS,
    ERR_404_SUBSCRIPTION_NOT_FOUND,
    ERR_404_WALLET_NOT_FOUND,
    ERR_409_NO_BILLING_ACCOUNT,
    ERR_409_PLAN_NOT_PURCHASABLE,
    ERR_409_SUBSCRIPTION_NOT_PAID,
    ERR_501_CREDIT_PURCHASES_DISABLED,
)
from .models import (
    CreditHold,
    CreditLot,
    StripeWebhookEvent,
    Subscription,
    Wallet,
)
from .conf import credit_purchases_disabled
from .providers.base import NoProviderCustomerError, ProviderNotConfiguredError
from .serializers import (
    BillingCapabilitiesSerializer,
    SimulatedCheckoutRequestSerializer,
    SimulatedCheckoutResponseSerializer,
    CatalogResponseSerializer,
    CheckoutRequestSerializer,
    CheckoutResponseSerializer,
    CreditDebitRequestSerializer,
    CreditOperationResponseSerializer,
    CustomerPortalResponseSerializer,
    SubscriptionCancelRequestSerializer,
    SubscriptionResponseSerializer,
    TransactionListResponseSerializer,
    WalletResponseSerializer,
    WalletUpdateRequestSerializer,
)

logger = logging.getLogger(__name__)


def _provider_unavailable(operation: str):
    """Answer for a payment provider that cannot serve the request.

    502, never a 200 with a fabricated payload: the client must not be told a
    payment is under way when no payment system was reached. Same answer the
    subscription cancel has always given when the provider call failed.
    """
    logger.error("Payment provider cannot serve %s", operation)
    return StapelResponse(  # noqa: R006
        {"status": "error"}, status=status.HTTP_502_BAD_GATEWAY
    )


def _credit_purchases_disabled_response():
    """Answer for a host that sells no credits (``PAYMENT_PROVIDER = None``).

    501 with a typed key: the deployment does not offer this at all, which
    is neither a broken provider (502) nor something a retry changes. Never
    a fabricated session.
    """
    return StapelErrorResponse(501, ERR_501_CREDIT_PURCHASES_DISABLED)


# ─── Serializer seams ────────────────────────────────────────


class SerializerSeamMixin:
    """Overridable serializer seam for every billing APIView.

    Host projects can swap the request/response serializer of any view by
    subclassing and setting ``request_serializer_class`` /
    ``response_serializer_class`` (or overriding the getters for
    per-request decisions) — no need to rewrite the HTTP method bodies.
    """

    request_serializer_class = None
    response_serializer_class = None

    def get_request_serializer_class(self):
        return self.request_serializer_class

    def get_response_serializer_class(self):
        return self.response_serializer_class


class GuestDeniedMixin:
    """Deny an anonymous (guest) session — see the module docstring.

    The gate is appended in :meth:`get_permissions` instead of being written
    into ``permission_classes`` because that attribute is not only a gate
    here: ``PermissionAwareAutoSchema`` renders its class names into every
    operation's OpenAPI description, and ``docs/schema.json`` is gated
    byte-for-byte against the monolith aggregate's billing slice, which is
    regenerated in another repository. Enforcement must not wait for that, so
    it lands in the permission layer either way — DRF calls
    ``get_permissions()`` for every request — and ``stapel_anonymous_access``
    keeps the stance readable from the class header, which is exactly the
    case ``ANONYMOUS_DENIED`` names ("the gate lives elsewhere than
    ``permission_classes``"). Moving the class into the attribute is a
    one-line follow-up once the aggregate is regenerated.
    """

    stapel_anonymous_access = ANONYMOUS_DENIED

    def get_permissions(self):
        return [*super().get_permissions(), IsNotAnonymousUser()]


# ─── Mappers ─────────────────────────────────────────────────


def _lot_to_dto(lot: CreditLot) -> CreditLotResponse:
    return CreditLotResponse(
        id=lot.id,
        credits_remaining=lot.credits_remaining,
        credits_initial=lot.credits_initial,
        source=lot.source,
        expires_at=lot.expires_at.isoformat() if lot.expires_at else None,
        created_at=lot.created_at.isoformat(),
    )


def _hold_to_dto(h: CreditHold) -> CreditHoldResponse:
    return CreditHoldResponse(
        id=h.id,
        credits=h.credits,
        type=h.type,
        description=h.description,
        status=h.status,
        expires_at=h.expires_at.isoformat() if h.expires_at else None,
        created_at=h.created_at.isoformat(),
    )


def _debt_to_dto(d) -> CreditDebtResponse:
    return CreditDebtResponse(
        id=d.id,
        credits_outstanding=d.credits_outstanding,
        credits_initial=d.credits_initial,
        reason=d.reason,
        type=d.type,
        description=d.description,
        created_at=d.created_at.isoformat(),
    )


def _wallet_to_dto(w: Wallet) -> WalletResponse:
    """The wallet snapshot: the balance *and* what it is made of.

    The lots go out in the debit walker's own order (expiring soonest,
    non-expiring last), so ``lots[0]`` is literally the next credit to be
    spent and ``expiring_soon`` is the first dated lot in that same list —
    the server answers "what expires next", instead of shipping an unordered
    set and letting every client re-derive the rule.

    ``debts`` ships for the same reason: a wallet that owes credits will
    see its next top-up partly disappear, and an owner told only the
    balance has no way to find out why. They go out oldest-first, the order
    they are actually collected in.
    """
    lots = list(services.live_lots(w))
    earliest = next((lot for lot in lots if lot.expires_at is not None), None)
    debts = list(services.open_debts(w))
    return WalletResponse(
        user_id=w.user_id,
        balance=w.balance,
        currency=w.currency,
        auto_recharge_enabled=w.auto_recharge_enabled,
        auto_recharge_threshold=w.auto_recharge_threshold,
        auto_recharge_package=w.auto_recharge_package,
        low_balance_alert=w.low_balance_alert,
        updated_at=w.updated_at.isoformat(),
        lots=[_lot_to_dto(lot) for lot in lots],
        holds=[_hold_to_dto(h) for h in services.open_holds(w)],
        expiring_soon=(
            ExpiringCreditsResponse(
                credits=earliest.credits_remaining,
                expires_at=earliest.expires_at.isoformat(),
            )
            if earliest is not None
            else None
        ),
        debts=[_debt_to_dto(d) for d in debts],
        debt_outstanding=sum(d.credits_outstanding for d in debts),
    )


def _txn_to_dto(t) -> TransactionResponse:
    return TransactionResponse(
        id=t.id,
        type=t.type,
        amount_cents=t.amount_cents,
        credits_delta=t.credits_delta,
        balance_after=t.balance_after,
        description=t.description,
        metadata=t.metadata or {},
        created_at=t.created_at.isoformat(),
    )


def _sub_to_dto(s: Subscription) -> SubscriptionResponse:
    return SubscriptionResponse(
        plan=s.plan,
        status=s.status,
        stripe_subscription_id=s.stripe_subscription_id,
        current_period_start=s.current_period_start.isoformat()
        if s.current_period_start
        else None,
        current_period_end=s.current_period_end.isoformat()
        if s.current_period_end
        else None,
        cancelled_at=s.cancelled_at.isoformat() if s.cancelled_at else None,
        cancel_at_period_end=s.cancel_at_period_end,
        # Computed here, not left to the client: is_active compares the
        # period end against the clock, and the only clock that decides
        # whether a customer is still entitled is the server's.
        is_paid=s.is_paid,
        is_active=s.is_active,
    )


# ─── Wallet ──────────────────────────────────────────────────


@extend_schema(tags=["Wallet"])
class WalletView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = WalletUpdateRequestSerializer
    response_serializer_class = WalletResponseSerializer

    @extend_schema(responses={200: WalletResponseSerializer})
    def get(self, request):  # noqa: R007
        wallet = services.get_or_create_wallet(request.user)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(_wallet_to_dto(wallet)))

    @extend_schema(
        request=WalletUpdateRequestSerializer,
        responses={200: WalletResponseSerializer},
    )
    def patch(self, request):  # noqa: R007
        wallet = services.get_or_create_wallet(request.user)
        ser = self.get_request_serializer_class()(data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        if getattr(data, "auto_recharge_enabled", None) is not None:
            wallet.auto_recharge_enabled = data.auto_recharge_enabled
        if getattr(data, "auto_recharge_threshold", None) is not None:
            wallet.auto_recharge_threshold = data.auto_recharge_threshold
        if getattr(data, "auto_recharge_package", None) is not None:
            wallet.auto_recharge_package = data.auto_recharge_package
        if getattr(data, "low_balance_alert", None) is not None:
            wallet.low_balance_alert = data.low_balance_alert
        wallet.save()
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(_wallet_to_dto(wallet)))


@extend_schema(tags=["Wallet"])
class TransactionListView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = TransactionListResponseSerializer

    @extend_schema(responses={200: TransactionListResponseSerializer})
    def get(self, request):  # noqa: R007
        wallet = services.get_or_create_wallet(request.user)
        qs = wallet.transactions.order_by("-created_at")[:100]
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                TransactionListResponse(
                    transactions=[_txn_to_dto(t) for t in qs],
                    has_more=False,
                )
            )
        )


# ─── Catalogue ──────────────────────────────────────────────


@extend_schema(tags=["Catalog"])
class CatalogView(SerializerSeamMixin, APIView):
    # The public price list: a pricing page is drawn before anyone logs in.
    stapel_anonymous_access = ANONYMOUS_ALLOWED
    permission_classes = [AllowAny]
    response_serializer_class = CatalogResponseSerializer

    @extend_schema(responses={200: CatalogResponseSerializer})
    def get(self, request):  # noqa: R007
        packages = [
            PackageResponse(
                slug=p.slug,
                name=p.name,
                credits=p.credits,
                price_cents=p.price_cents,
                currency=p.currency,
            )
            for p in CREDIT_PACKAGES
        ]
        plans = [
            PlanResponse(
                slug=p.slug,
                name=p.name,
                price_cents=p.price_cents,
                currency=p.currency,
                monthly_credits_included=p.monthly_credits_included,
                storage_limit_bytes=p.storage_limit_bytes,
                description=p.description,
            )
            for p in PLANS
        ]
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(CatalogResponse(packages=packages, plans=plans))
        )


# ─── Checkout / portal ──────────────────────────────────────


#: Resolve + allowlist a redirect target. Lives in ``redirects.py`` so the
#: rule is one implementation rather than one per endpoint.
_redirect_url = redirects.resolve


@extend_schema(tags=["Checkout"])
class CheckoutView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = CheckoutRequestSerializer
    response_serializer_class = CheckoutResponseSerializer

    @classmethod
    def as_view(cls, **initkwargs):
        """Opted out of ``ATOMIC_REQUESTS`` on every database alias.

        A plan checkout commits its lease before it asks the provider and
        records the session after; a request-wide transaction would hold
        the lease and the row lock through the provider call.
        """
        from django.conf import settings as django_settings
        from django.db import transaction as db_transaction

        view = super().as_view(**initkwargs)
        for alias in django_settings.DATABASES:
            view = db_transaction.non_atomic_requests(using=alias)(view)
        return view

    @extend_schema(
        request=CheckoutRequestSerializer,
        responses={
            200: CheckoutResponseSerializer,
            409: StapelErrorSerializer,
            501: StapelErrorSerializer,
        },
        description=(
            "Start a provider checkout for a credit package or a plan. A plan "
            "is refused with 409 `error.409.plan_not_purchasable` before the "
            "provider is asked, `params`: `reason` (`subscription_active`, "
            "`payment_past_due`, `checkout_in_progress`), `plan`, `status`, "
            "`current_period_end`, `resolution` (`none`: already subscribed; "
            "`manage_payment`: open the portal to pay the open invoice; "
            "`cancel_first`: cancel, then buy; `retry`: once, after the "
            "`Retry-After` header). A subscription set to end at its period "
            "end is not refused. A second plan checkout expires the caller's "
            "previous open plan session."
        ),
    )
    def post(self, request):  # noqa: R007
        if credit_purchases_disabled():
            return _credit_purchases_disabled_response()
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            url, session_id = services.create_checkout_session(
                user=request.user,
                package=getattr(data, "package", None),
                plan=getattr(data, "plan", None),
                success_url=_redirect_url(
                    data.success_url, "CHECKOUT_SUCCESS_URL", "/billing/success"
                ),
                cancel_url=_redirect_url(
                    data.cancel_url, "CHECKOUT_CANCEL_URL", "/billing/cancel"
                ),
            )
        except ProviderNotConfiguredError:
            return _provider_unavailable("checkout")
        except services.PlanCheckoutRefused as refused:
            response = StapelErrorResponse(
                409, ERR_409_PLAN_NOT_PURCHASABLE, params=refused.params
            )
            if refused.retry_after:
                response["Retry-After"] = str(refused.retry_after)
            return response
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(CheckoutResponse(checkout_url=url, session_id=session_id))
        )


@extend_schema(tags=["Checkout"])
class CustomerPortalView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = CustomerPortalResponseSerializer

    @extend_schema(
        responses={200: CustomerPortalResponseSerializer, 501: StapelErrorSerializer},
        description=(
            "A one-time customer-portal link. 409 `error.409.no_billing_account` "
            "when the account never paid (offer it only when `is_paid`); 502 "
            "when the provider cannot open one; 501 "
            "`error.501.credit_purchases_disabled` when this deployment sells "
            "no credits."
        ),
    )
    def get(self, request):  # noqa: R007
        if credit_purchases_disabled():
            return _credit_purchases_disabled_response()
        sub = getattr(request.user, "subscription", None)
        customer_id = sub.stripe_customer_id if sub else ""
        # The return URL is validated first: a foreign origin is refused the
        # same way whether or not the account could have opened a portal.
        return_url = _redirect_url(
            request.query_params.get("return_url"),
            "PORTAL_RETURN_URL",
            "/billing",
        )
        if not customer_id:
            return StapelErrorResponse(409, ERR_409_NO_BILLING_ACCOUNT)
        try:
            url = services.create_customer_portal(
                customer_id=customer_id,
                return_url=return_url,
            )
        except NoProviderCustomerError:
            return StapelErrorResponse(409, ERR_409_NO_BILLING_ACCOUNT)
        except ProviderNotConfiguredError as exc:
            return _provider_unavailable(f"the customer portal ({exc})")
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(CustomerPortalResponse(portal_url=url)))


# ─── Subscription ───────────────────────────────────────────


@extend_schema(tags=["Subscription"])
class SubscriptionView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = SubscriptionResponseSerializer

    @extend_schema(responses={200: SubscriptionResponseSerializer})
    def get(self, request):  # noqa: R007
        # Parallel first reads race to create the row; get_or_create reads
        # the winner's row when its own insert hits the unique constraint.
        sub, _ = Subscription.objects.get_or_create(user=request.user)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(_sub_to_dto(sub)))


@extend_schema(tags=["Subscription"])
class SubscriptionCancelView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = SubscriptionCancelRequestSerializer
    response_serializer_class = SubscriptionResponseSerializer

    @classmethod
    def as_view(cls, **initkwargs):
        """Opted out of ``ATOMIC_REQUESTS`` on every database alias.

        A repeated cancel measures the subscription, and the provider is
        never asked inside a transaction.
        """
        from django.conf import settings as django_settings
        from django.db import transaction as db_transaction

        view = super().as_view(**initkwargs)
        for alias in django_settings.DATABASES:
            view = db_transaction.non_atomic_requests(using=alias)(view)
        return view

    @extend_schema(
        description=(
            "Cancel the authenticated user's subscription at the provider. "
            "The subscription stays active until the end of the period "
            "already paid for: the response carries "
            "`cancel_at_period_end: true` and the `current_period_end` it "
            "runs to. Refused with `error.409.subscription_not_paid` when "
            "there is no paid subscription (`is_paid: false`) — the free "
            "plan is not a subscription and has nothing to cancel. "
            "Repeating it is safe: a subscription already set to end is "
            "re-read at the provider and answers 200 unchanged, is "
            "cancelled again if it renews there, and answers 502 if the "
            "read fails; the body is not read. The body is the "
            "cancellation survey that capabilities `cancel_survey` "
            "describes; it is ignored while the survey is off. An answer "
            "the survey does not accept is refused with 400 "
            "`error.400.cancellation_survey_required`, "
            "`cancellation_reason_invalid`, `cancellation_comment_too_short` "
            "or `cancellation_comment_too_long`, and nothing is cancelled."
        ),
        request=SubscriptionCancelRequestSerializer,
        responses={
            200: SubscriptionResponseSerializer,
            400: StapelErrorSerializer,
            404: StapelErrorSerializer,
            409: StapelErrorSerializer,
            501: StapelErrorSerializer,
            502: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request):  # noqa: R007
        if credit_purchases_disabled():
            return _credit_purchases_disabled_response()
        sub = Subscription.objects.filter(user=request.user).first()
        if not sub:
            return StapelErrorResponse(404, ERR_404_SUBSCRIPTION_NOT_FOUND)
        if not sub.is_paid:
            # A free-plan row exists for everybody — GET /subscription
            # creates one on first read — so "a row was found" is not
            # "there is a subscription". Without this gate the endpoint
            # answered 200 and stamped `cancelled_at` on an account that
            # had never paid, which is what let a client believe the free
            # plan was a cancellable thing.
            return StapelErrorResponse(409, ERR_409_SUBSCRIPTION_NOT_PAID)
        if sub.cancel_at_period_end:
            return self._repeat(sub)
        survey = cancellation.survey_config()
        answer, known = None, set()
        if survey.enabled:
            ser = self.get_request_serializer_class()(data=request.data or {})
            ser.is_valid(raise_exception=True)
            try:
                answer = cancellation.accept_answer(
                    request.user, ser.validated_data, survey
                )
            except cancellation.CancelAlreadyDone:
                return self._repeat(sub)
            except cancellation.CancelRefused as refused:
                return StapelErrorResponse(
                    refused.status, refused.key, params=refused.params
                )
            known = cancellation.answered_surveys(request.user)
        return self._cancel(sub, answer, known)

    def _repeat(self, sub):
        """Answer a cancel that already succeeded once, as the provider has it.

        The row alone is not evidence: after a resume at the provider whose
        webhook was lost it still says "set to end" while the customer is
        charged. The body is not judged and no survey is stored: the first
        answer stays.
        """
        measured = services.measure_subscription(sub.stripe_subscription_id)
        if measured.outcome == services.UNAVAILABLE:
            logger.error("repeated cancel: the subscription of row %s was not measured", sub.pk)
            return self._provider_failed()
        # An adapter that cannot read is sent the cancel again: it is
        # idempotent, and its answer is the only evidence there is.
        if measured.is_renewing or measured.outcome == services.UNSUPPORTED:
            return self._cancel(sub, None, set(), renewed=measured.is_renewing)
        if not self._is_the_customers(sub):
            return self._provider_failed()
        if measured.outcome == services.MEASURED and not sub.cancel_at_period_end:
            sub = cancellation.record_cancel(sub, None, set())
        return self._answer(sub)

    def _is_the_customers(self, sub) -> bool:
        """An account closure that is cancelled later must not resume it."""
        try:
            account_closure.customer_cancelled(sub)
        except account_closure.SubscriptionCancelPending:
            return False  # logged there; the client's retry clears it
        return True

    def _cancel(self, sub, answer, known, *, renewed=False):
        # `is_paid` guarantees a provider id, so this call is unconditional
        # now: there is no "cancel locally only" branch left to take.
        try:
            services.cancel_provider_subscription(sub.stripe_subscription_id)
        except Exception:
            # Do NOT mark cancelled locally: the user would believe
            # the subscription is off while the provider keeps charging.
            # An unconfigured provider raises here too (it used to return
            # quietly, which produced exactly that lie).
            logger.exception("Provider subscription cancel failed")
            return self._provider_failed()
        # The provider cancels AT PERIOD END, so the local row must say the
        # same: the status stays whatever it was (the customer is still
        # entitled to the period they paid for) and the flag is what has
        # changed. Writing `status=cancelled` here instead — which is what
        # "marks it cancelled locally" used to mean — would cut a paying
        # customer off from service they have already bought. The webhook
        # confirms the same two fields a moment later; this write is so the
        # RESPONSE to the click already tells the truth.
        if not self._is_the_customers(sub):
            return self._provider_failed()
        return self._answer(
            cancellation.record_cancel(sub, answer, known, renewed=renewed)
        )

    def _provider_failed(self):
        return StapelResponse(  # noqa: R006
            {"status": "error"},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    def _answer(self, sub):
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(_sub_to_dto(sub)))


# ─── Stripe webhook ─────────────────────────────────────────


@extend_schema(
    tags=["Webhooks"],
    summary="Stripe webhook receiver",
    description=(
        "External Stripe webhook endpoint. The request body is a raw Stripe "
        "Event object (JSON) whose authenticity is verified against the "
        "`Stripe-Signature` header using the configured webhook secret. "
        "Events are processed idempotently. Not called by first-party clients."
    ),
    request=OpenApiTypes.OBJECT,
    parameters=[
        OpenApiParameter(
            "Stripe-Signature",
            str,
            location=OpenApiParameter.HEADER,
            required=True,
            description=(
                "Stripe signature header used to verify the event payload."
            ),
        ),
    ],
    responses={
        200: OpenApiTypes.OBJECT,
        400: StapelErrorSerializer,
        500: OpenApiTypes.OBJECT,
        501: StapelErrorSerializer,
    },
)
class StripeWebhookView(SerializerSeamMixin, APIView):
    """Verify, claim and dispatch one Stripe event.

    Routing is a registry, not a chain: the effective map is
    ``STAPEL_BILLING["STRIPE_WEBHOOK_HANDLERS"]`` merged over
    ``stapel_billing.webhooks.BUILTIN_STRIPE_HANDLERS`` (last-wins per
    event type), so a host adds an event type, replaces a built-in
    reaction, or switches one off with ``None`` — no fork. Everything
    around the handler stays here and cannot be opted out of: signature
    verification, the idempotency claim, the row lock and the processed
    mark. An event type with no handler is acknowledged and logged.
    """

    # Not a user surface: Stripe does not authenticate, the signature does.
    stapel_anonymous_access = ANONYMOUS_ALLOWED
    permission_classes = [AllowAny]

    @classmethod
    def as_view(cls, **initkwargs):
        """Opted out of ``ATOMIC_REQUESTS`` on every database alias.

        The view commits the event claim before the handler and the handler
        commits its own work; a request-wide transaction would hide the
        stored event from a concurrent delivery and keep the provider lookup
        of a refund from ever running.
        """
        from django.conf import settings as django_settings
        from django.db import transaction as db_transaction

        view = super().as_view(**initkwargs)
        for alias in django_settings.DATABASES:
            view = db_transaction.non_atomic_requests(using=alias)(view)
        return view

    def post(self, request):
        if credit_purchases_disabled():
            # Nothing here sells credits, so no provider may post credit
            # events: refuse before the body is parsed or journaled.
            return _credit_purchases_disabled_response()
        sig = request.headers.get("Stripe-Signature", "")
        try:
            event = services.verify_stripe_signature(request.body, sig)
        except ValueError:
            return StapelErrorResponse(400, ERR_400_INVALID_STRIPE_SIGNATURE)
        except Exception:
            logger.exception("Stripe webhook signature verification crashed")
            return StapelErrorResponse(400, ERR_400_INVALID_WEBHOOK_PAYLOAD)

        event_id = event.get("id")
        event_type = event.get("type")
        if not event_id or not event_type:
            return StapelErrorResponse(400, ERR_400_INVALID_WEBHOOK_PAYLOAD)

        # Before anything is stored: an event about an erased or unknown
        # account leaves no row (see erased_subjects).
        refused = erased_subjects.refusal(event)
        if refused:
            erased_subjects.drop(event, refused)
            return StapelResponse({"status": "dropped"}, status=status.HTTP_200_OK)  # noqa: R006

        # Idempotency: skip already-PROCESSED events. An event row without
        # processed_at is a previous failed attempt — Stripe's retry must
        # reprocess it, otherwise a paid checkout is lost forever.
        log, created = StripeWebhookEvent.objects.get_or_create(
            stripe_event_id=event_id,
            defaults={"event_type": event_type, "payload": event},
        )
        if not created and log.processed_at is not None:
            return StapelResponse({"status": "duplicate"}, status=status.HTTP_200_OK)  # noqa: R006

        try:
            # Lock the claim so a concurrent retry of the same event cannot
            # run the handler twice; the processed mark commits atomically
            # with the handler's effects. Routing is a registry, not an
            # if/elif chain: a host adds or replaces one event type through
            # STAPEL_BILLING["STRIPE_WEBHOOK_HANDLERS"] instead of forking
            # this view. Everything around the call — signature, idempotency
            # claim, lock, processed mark — stays outside the handler, so an
            # override cannot opt out of the guarantees that keep a paid
            # checkout from being credited twice.
            #
            # The wrapping itself lives in services.apply_stored_event, and
            # not here, because `billing_replay_webhook_events` runs the very
            # same rows: a replay with its own copy of this block is a second
            # delivery path, and the copy is the one that ends up without the
            # lock. The view still passes the payload it VERIFIED rather than
            # the stored one.
            outcome = services.apply_stored_event(log, event)
            if outcome == services.EVENT_DUPLICATE:
                return StapelResponse(  # noqa: R006
                    {"status": "duplicate"}, status=status.HTTP_200_OK
                )
        except Exception as exc:
            logger.exception("Stripe webhook handler failed")
            if self._erased_meanwhile(event, log):
                return StapelResponse(  # noqa: R006
                    {"status": "dropped"}, status=status.HTTP_200_OK
                )
            log.error = str(exc)
            log.save(update_fields=["error"])
            return StapelResponse(  # noqa: R006
                {"status": "error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        if self._erased_meanwhile(event, log):
            return StapelResponse({"status": "dropped"}, status=status.HTTP_200_OK)  # noqa: R006
        return StapelResponse({"status": "ok"})  # noqa: R006

    @staticmethod
    def _erased_meanwhile(event, log) -> bool:
        """Remove what this delivery stored if its account was erased meanwhile."""
        if not erased_subjects.is_erased(event):
            return False
        StripeWebhookEvent.objects.filter(pk=log.pk).delete()
        erased_subjects.drop(event, erased_subjects.ERASED)
        return True


# ─── Internal service-to-service ────────────────────────────


@extend_schema(tags=["Internal"])
class SimulatedCheckoutView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    """Staff buy a package without a card, and the REAL post-payment path runs.

    THE GATE IS WHO, NEVER A SETTING. ``IsStaffUser`` is checked here, on the
    server, on every call — a fleet rule, and the reason this is not a mock
    payment provider behind an environment flag: a deployment must not behave
    differently because of a variable, and "is this deployment pretending" is
    not a question a reader should have to ask of a settings file.

    The client's control being hidden is NOT the gate. A non-staff account
    that posts this body anyway gets 403 from ``permission_classes``, which is
    what makes the hidden checkbox merely a courtesy.

    The client chooses the PACKAGE and nothing else. Credits, price and
    currency come from the catalogue, so a forged body cannot ask for a
    number: the worst a staff member can do is buy a package they could have
    bought.
    """

    permission_classes = [permissions.IsAuthenticated, IsStaffUser]
    request_serializer_class = SimulatedCheckoutRequestSerializer
    response_serializer_class = SimulatedCheckoutResponseSerializer

    @extend_schema(
        request=SimulatedCheckoutRequestSerializer,
        responses={200: SimulatedCheckoutResponseSerializer, 501: StapelErrorSerializer},
    )
    def post(self, request):  # noqa: R007
        if credit_purchases_disabled():
            return _credit_purchases_disabled_response()
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            result = services.simulate_checkout_completed(
                user=request.user,
                package=data.package,
                actor=request.user.get_username(),
            )
        except ValueError:
            return StapelErrorResponse(400, ERR_400_INVALID_PACKAGE)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                SimulatedCheckoutResponse(
                    transaction_id=result["transaction_id"],
                    credits=result["credits"],
                    balance=result["balance"],
                    session_id=result["session_id"],
                )
            )
        )


@extend_schema(tags=["Checkout"])
class InternalDebitView(SerializerSeamMixin, APIView):
    """Charge a user's wallet from another service (transcription/AI etc.)."""

    permission_classes = [IsServiceRequest | IsStaffUser]
    request_serializer_class = CreditDebitRequestSerializer
    response_serializer_class = CreditOperationResponseSerializer

    @extend_schema(
        request=CreditDebitRequestSerializer,
        responses={200: CreditOperationResponseSerializer},
    )
    def post(self, request):  # noqa: R007
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.filter(id=data.user_id).first()
        if not user:
            return StapelErrorResponse(404, ERR_404_WALLET_NOT_FOUND)
        try:
            txn = services.debit(
                user=user,
                credits=data.credits,
                type=data.type,
                description=data.description,
                metadata=data.metadata or {},
                idempotency_key=getattr(data, "idempotency_key", None),
            )
        except services.InsufficientCreditsError:
            return StapelErrorResponse(402, ERR_402_INSUFFICIENT_CREDITS)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                CreditOperationResponse(
                    transaction_id=txn.id, balance_after=txn.balance_after
                )
            )
        )


@extend_schema(tags=["Capabilities"])
class BillingCapabilitiesView(SerializerSeamMixin, APIView):
    """Which billing surfaces this deployment serves. Public, always on."""

    stapel_anonymous_access = ANONYMOUS_ALLOWED
    permission_classes = [AllowAny]
    authentication_classes = []
    response_serializer_class = BillingCapabilitiesSerializer

    @extend_schema(
        summary="Which billing screens exist here",
        description=(
            "One boolean per route block: the wallet, credit purchases, the "
            "Stripe webhook, the internal API, reference payments — and "
            "whether the mock payment driver answers. Every key is always "
            "present; false means the block's routes are not mounted on this "
            "deployment (404, absent from the schema). Read it before "
            "rendering a wallet, a top-up or a payment screen."
        ),
        responses={200: BillingCapabilitiesSerializer},
    )
    def get(self, request):  # noqa: R007
        from .capabilities import surface_capabilities

        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(surface_capabilities()))

"""HTTP API for reference payments (``payments.py``).

Payer surface (signed-in accounts, guests denied): options, quote, create,
own list, detail (with an optional provider refresh), refund by a holder of
the refund capability. Cabinet surface: a scope's payments for holders of
``PAYMENTS_VIEW_CAPABILITY`` with filters and sorting. Machine surface: the
provider callback (transport-checked by the provider, then re-fetched).
Prototype surface: the mock checkout page and the mock driver, both 404
outside the prototype posture stage.
"""

import logging
from datetime import datetime

from django.http import HttpResponse
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.decorators import method_decorator
from django.utils.html import escape
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import permissions
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView
from stapel_core.django.api.errors import StapelErrorResponse, StapelResponse
from stapel_core.django.api.permissions import ANONYMOUS_ALLOWED
from stapel_core.django.api.serializers import StapelDataclassSerializer
from stapel_core.security.proxy import client_ip

from . import payments
from .errors import (
    ERR_400_PAYMENT_ITEMS_INVALID,
    ERR_403_PAYMENTS_FORBIDDEN,
    ERR_404_PAYMENT_NOT_FOUND,
)
from .payment_dto import (
    PaymentCallbackResponse,
    PaymentConfirmationResponse,
    PaymentCreateRequest,
    PaymentItemResponse,
    PaymentListResponse,
    PaymentMockRequest,
    PaymentMockResponse,
    PaymentOptionsResponse,
    PaymentQuoteItemResponse,
    PaymentQuoteRequest,
    PaymentQuoteResponse,
    PaymentRefundRequest,
    PaymentRefundResponse,
    PaymentResponse,
)
from .views import GuestDeniedMixin, SerializerSeamMixin

logger = logging.getLogger(__name__)

MAX_PAGE = 100


# ─── Serializers ──────────────────────────────────────────────────────


class PaymentQuoteRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentQuoteRequest


class PaymentCreateRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentCreateRequest


class PaymentResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentResponse


class PaymentListResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentListResponse


class PaymentQuoteResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentQuoteResponse


class PaymentOptionsResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentOptionsResponse


class PaymentRefundRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentRefundRequest


class PaymentRefundResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentRefundResponse


class PaymentMockRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentMockRequest


class PaymentMockResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentMockResponse


class PaymentCallbackResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PaymentCallbackResponse


class ProviderCallViewMixin:
    """Opted out of ``ATOMIC_REQUESTS`` on every database alias.

    These views reach the payment provider. Inside a request-wide
    transaction the payment written before the call stays invisible to the
    provider's callback and its rows stay locked for the whole call (a
    retry with the same key waits for it); ``payments`` commits each phase
    itself instead.
    """

    @classmethod
    def as_view(cls, **initkwargs):
        from django.conf import settings as django_settings
        from django.db import transaction as db_transaction

        view = super().as_view(**initkwargs)
        for alias in django_settings.DATABASES:
            view = db_transaction.non_atomic_requests(using=alias)(view)
        return view


# ─── Mappers ──────────────────────────────────────────────────────────


def _iso(value):
    return value.isoformat() if value else None


def payment_to_dto(p) -> PaymentResponse:
    items = []
    for item in p.items.all().prefetch_related("facets"):
        items.append(PaymentItemResponse(
            reference_type=item.reference_type,
            reference_key=item.reference_key,
            amount_minor=item.amount_minor,
            description=item.description,
            facets={f.key: f.value for f in item.facets.all()},
        ))
    confirmation = None
    raw = p.confirmation or {}
    if p.status in ("created", "pending") and (raw.get("url") or raw.get("qr_payload")):
        confirmation = PaymentConfirmationResponse(
            type=str(raw.get("type") or "redirect"),
            url=raw.get("url") or None,
            qr_payload=raw.get("qr_payload") or None,
        )
    return PaymentResponse(
        id=p.id,
        status=p.status,
        status_reason=p.status_reason,
        settlement_status=p.settlement_status,
        needs_review=p.needs_review,
        review_reason=p.review_reason,
        amount_minor=p.amount_minor,
        currency=p.currency,
        method=p.method,
        provider=p.provider,
        provider_ref=p.provider_ref,
        scope_key=p.scope_key,
        payer_id=p.payer_id,
        items=items,
        confirmation=confirmation,
        refunded_minor=p.refunded_minor,
        test=p.test,
        simulated=p.simulated,
        recipient_name=p.recipient_name,
        desk_ref=p.desk_ref,
        funds_captured=payments.funds_captured(p),
        created_at=p.created_at.isoformat(),
        updated_at=p.updated_at.isoformat(),
        succeeded_at=_iso(p.succeeded_at),
        finished_at=_iso(p.finished_at),
    )


def _error(exc: payments.PaymentError):
    return StapelErrorResponse(exc.status, exc.key, params=exc.data or None)


def _user_id(request) -> str:
    return str(request.user.pk)


def _get_payment(payment_id):
    from .models import Payment

    return Payment.objects.filter(pk=payment_id).first()


def _page(request):
    try:
        limit = min(MAX_PAGE, max(1, int(request.query_params.get("limit", 20))))
        offset = max(0, int(request.query_params.get("offset", 0)))
    except (TypeError, ValueError):
        limit, offset = 20, 0
    return limit, offset


def _multi(request, name):
    values = []
    for raw in request.query_params.getlist(name):
        values.extend(v.strip() for v in raw.split(",") if v.strip())
    return values


def _moment(raw, *, end=False):
    if not raw:
        return None
    value = parse_datetime(raw)
    if value is None:
        day = parse_date(raw)
        if day is None:
            return None
        from datetime import timedelta

        from django.utils import timezone

        value = datetime.combine(day, datetime.min.time())
        value = timezone.make_aware(value, timezone.get_current_timezone())
        if end:
            value = value + timedelta(days=1)
    return value


def _int(raw):
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _filters(request) -> dict:
    facets = []
    for raw in request.query_params.getlist("facet"):
        if ":" in raw:
            key, value = raw.split(":", 1)
            facets.append((key, value))
    review = request.query_params.get("needs_review")
    return {
        "status": _multi(request, "status"),
        "method": _multi(request, "method"),
        "settlement_status": _multi(request, "settlement_status"),
        "created_from": _moment(request.query_params.get("created_from")),
        "created_to": _moment(request.query_params.get("created_to"), end=True),
        "min_amount_minor": _int(request.query_params.get("min_amount_minor")),
        "max_amount_minor": _int(request.query_params.get("max_amount_minor")),
        "reference_type": request.query_params.get("reference_type") or None,
        "reference_key": request.query_params.get("reference_key") or None,
        "facets": facets,
        "needs_review": None if review in (None, "") else review.lower() in ("1", "true", "yes"),
        "ordering": request.query_params.get("ordering") or "-created_at",
    }


_LIST_PARAMETERS = [
    OpenApiParameter("status", OpenApiTypes.STR, description="Comma-separated statuses."),
    OpenApiParameter("method", OpenApiTypes.STR, description="Comma-separated methods."),
    OpenApiParameter("settlement_status", OpenApiTypes.STR, description="Comma-separated settlement statuses."),
    OpenApiParameter("created_from", OpenApiTypes.STR, description="ISO date or datetime, inclusive."),
    OpenApiParameter("created_to", OpenApiTypes.STR, description="ISO date (inclusive day) or datetime (exclusive)."),
    OpenApiParameter("min_amount_minor", OpenApiTypes.INT),
    OpenApiParameter("max_amount_minor", OpenApiTypes.INT),
    OpenApiParameter("reference_type", OpenApiTypes.STR),
    OpenApiParameter("reference_key", OpenApiTypes.STR),
    OpenApiParameter("facet", OpenApiTypes.STR, many=True, description="key:value, repeatable (all must match)."),
    OpenApiParameter("needs_review", OpenApiTypes.BOOL),
    OpenApiParameter(
        "ordering", OpenApiTypes.STR,
        description="created_at, amount_minor, status, succeeded_at; prefix - for descending. Default -created_at.",
    ),
    OpenApiParameter("limit", OpenApiTypes.INT, description="1..100, default 20."),
    OpenApiParameter("offset", OpenApiTypes.INT),
]


def _list_response(view, qs, request):
    limit, offset = _page(request)
    count = qs.count()
    rows = list(qs[offset: offset + limit])
    response_cls = view.get_response_serializer_class()
    return StapelResponse(response_cls(PaymentListResponse(
        results=[payment_to_dto(p) for p in rows], count=count, limit=limit, offset=offset,
    )))


# ─── Payer surface ────────────────────────────────────────────────────


@extend_schema(tags=["Payments"])
class PaymentOptionsView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    """Does this scope take online payments, which methods, to whom."""

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = PaymentOptionsResponseSerializer

    @extend_schema(
        parameters=[OpenApiParameter("scope_key", OpenApiTypes.STR, required=True)],
        responses={200: PaymentOptionsResponseSerializer},
    )
    def get(self, request):  # noqa: R007
        scope_key = request.query_params.get("scope_key") or ""
        try:
            merchant = payments._caller_merchant(scope_key) if scope_key else None
            reason = payments.merchant_unavailable_reason(merchant)
        except payments.MerchantResolverFailed:
            merchant, reason = None, payments.RESOLVER_UNAVAILABLE
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(PaymentOptionsResponse(
            scope_key=scope_key,
            available=not reason,
            reason=reason,
            methods=list(merchant.methods) if merchant and not reason else [],
            recipient_name=merchant.recipient_name if merchant else "",
            currency=merchant.currency if merchant else "",
            test=bool(merchant and merchant.test),
        )))


@extend_schema(tags=["Payments"])
class PaymentQuoteView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    """Price a set of items on the server, without creating a payment."""

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = PaymentQuoteRequestSerializer
    response_serializer_class = PaymentQuoteResponseSerializer

    @extend_schema(request=PaymentQuoteRequestSerializer,
                   responses={200: PaymentQuoteResponseSerializer})
    def post(self, request):  # noqa: R007
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        items = [{"reference_type": i.reference_type, "reference_key": i.reference_key}
                 for i in ser.validated_data.items]
        try:
            qs = payments.quote_items(items, payer_id=_user_id(request))
        except payments.PaymentError as exc:
            return _error(exc)
        merchant = qs.merchant
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(PaymentQuoteResponse(
            scope_key=qs.scope_key,
            amount_minor=qs.amount_minor,
            currency=qs.currency,
            items=[PaymentQuoteItemResponse(
                reference_type=q.reference_type, reference_key=q.reference_key,
                payable=q.payable, amount_minor=q.amount_minor, currency=q.currency,
                description=q.description, reason=q.reason,
            ) for q in qs.quotes],
            available=not qs.unavailable_reason,
            unavailable_reason=qs.unavailable_reason,
            methods=list(merchant.methods) if merchant and not qs.unavailable_reason else [],
            recipient_name=merchant.recipient_name if merchant else "",
        )))


@extend_schema(tags=["Payments"])
class PaymentListCreateView(ProviderCallViewMixin, SerializerSeamMixin, GuestDeniedMixin, APIView):
    """Create a payment (POST) or list the caller's own payments (GET)."""

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = PaymentCreateRequestSerializer
    response_serializer_class = PaymentResponseSerializer
    list_serializer_class = PaymentListResponseSerializer

    def get_response_serializer_class(self):
        if self.request is not None and self.request.method == "GET":
            return self.list_serializer_class
        return self.response_serializer_class

    @extend_schema(operation_id="billing_api_v1_payments_list", parameters=_LIST_PARAMETERS,
                   responses={200: PaymentListResponseSerializer})
    def get(self, request):  # noqa: R007
        from .models import Payment

        qs = payments.filter_payments(
            Payment.objects.filter(payer_id=_user_id(request)), **_filters(request)
        )
        return _list_response(self, qs, request)

    @extend_schema(
        request=PaymentCreateRequestSerializer,
        responses={200: PaymentResponseSerializer, 201: PaymentResponseSerializer},
    )
    def post(self, request):  # noqa: R007
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        items = [{"reference_type": i.reference_type, "reference_key": i.reference_key}
                 for i in data.items]
        if not items:
            return StapelErrorResponse(400, ERR_400_PAYMENT_ITEMS_INVALID)
        try:
            payment, created = payments.create_payment(
                payer_id=_user_id(request),
                items=items,
                method=data.method,
                idempotency_key=data.idempotency_key,
                return_url=data.return_url,
                expected_amount_minor=data.expected_amount_minor,
                confirmation=data.confirmation or "redirect",
            )
        except payments.PaymentError as exc:
            return _error(exc)
        response_cls = self.response_serializer_class
        return StapelResponse(response_cls(payment_to_dto(payment)), status=201 if created else 200)


@extend_schema(tags=["Payments"])
class PaymentDetailView(ProviderCallViewMixin, SerializerSeamMixin, GuestDeniedMixin, APIView):
    """One payment, for its payer or a holder of the view capability.

    ``?refresh=true`` asks the provider for the current status first (at
    most every ``PAYMENT_REFRESH_MIN_SECONDS``) — what the app calls after
    the payer comes back from the provider page.
    """

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = PaymentResponseSerializer

    @extend_schema(
        parameters=[OpenApiParameter("refresh", OpenApiTypes.BOOL)],
        responses={200: PaymentResponseSerializer},
    )
    def get(self, request, payment_id):  # noqa: R007
        from django.utils import timezone

        from .conf import billing_settings

        payment = _get_payment(payment_id)
        if payment is None or not payments.can_view_payment(request, payment):
            return StapelErrorResponse(404, ERR_404_PAYMENT_NOT_FOUND)
        if str(request.query_params.get("refresh", "")).lower() in ("1", "true", "yes"):
            floor = int(billing_settings.PAYMENT_REFRESH_MIN_SECONDS or 0)
            fresh = payment.last_checked_at and (
                timezone.now() - payment.last_checked_at
            ).total_seconds() < floor
            if payment.status in ("created", "pending") and not fresh:
                try:
                    payments.refresh_payment(payment)
                except Exception:  # noqa: BLE001 — the stored answer still stands
                    logger.info("billing: refresh of %s failed", payment.id, exc_info=True)
                payment.refresh_from_db()
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(payment_to_dto(payment)))


@extend_schema(tags=["Payments"])
class PaymentRefundView(ProviderCallViewMixin, SerializerSeamMixin, GuestDeniedMixin, APIView):
    """Refund (part of) a succeeded payment — holders of the refund capability."""

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = PaymentRefundRequestSerializer
    response_serializer_class = PaymentRefundResponseSerializer

    @extend_schema(request=PaymentRefundRequestSerializer,
                   responses={200: PaymentRefundResponseSerializer})
    def post(self, request, payment_id):  # noqa: R007
        from .conf import billing_settings

        payment = _get_payment(payment_id)
        if payment is None:
            return StapelErrorResponse(404, ERR_404_PAYMENT_NOT_FOUND)
        if not payments.scope_provider().has_capability(
            request, payment.scope_key, str(billing_settings.PAYMENTS_REFUND_CAPABILITY)
        ):
            # Same answer as GET payments/{id}: a payment the caller may not
            # see does not exist for them (no existence oracle). 403 only
            # to someone who can see it and may not refund it.
            if not payments.can_view_payment(request, payment):
                return StapelErrorResponse(404, ERR_404_PAYMENT_NOT_FOUND)
            return StapelErrorResponse(403, ERR_403_PAYMENTS_FORBIDDEN)
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            refund = payments.refund_payment(
                payment.id,
                idempotency_key=data.idempotency_key,
                amount_minor=data.amount_minor,
                requested_by=_user_id(request),
                reason=data.reason or "",
            )
        except payments.PaymentError as exc:
            return _error(exc)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(PaymentRefundResponse(
            id=refund.id, payment_id=payment.id, amount_minor=refund.amount_minor,
            status=refund.status, provider_ref=refund.provider_ref,
            created_at=refund.created_at.isoformat(),
        )))


# ─── Cabinet surface ──────────────────────────────────────────────────


@extend_schema(tags=["Payments"])
class ScopePaymentListView(SerializerSeamMixin, GuestDeniedMixin, APIView):
    """A scope's payments, for holders of ``PAYMENTS_VIEW_CAPABILITY`` there."""

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = PaymentListResponseSerializer

    @extend_schema(
        parameters=[
            OpenApiParameter("scope_key", OpenApiTypes.STR, required=True),
            OpenApiParameter("payer_id", OpenApiTypes.STR),
            *_LIST_PARAMETERS,
        ],
        responses={200: PaymentListResponseSerializer},
    )
    def get(self, request):  # noqa: R007
        from .conf import billing_settings
        from .models import Payment

        scope_key = request.query_params.get("scope_key") or ""
        if not scope_key or not payments.scope_provider().has_capability(
            request, scope_key, str(billing_settings.PAYMENTS_VIEW_CAPABILITY)
        ):
            return StapelErrorResponse(403, ERR_403_PAYMENTS_FORBIDDEN)
        filters = _filters(request)
        filters["payer_id"] = request.query_params.get("payer_id") or None
        qs = payments.filter_payments(Payment.objects.filter(scope_key=scope_key), **filters)
        return _list_response(self, qs, request)


# ─── Provider callbacks ───────────────────────────────────────────────


@extend_schema(tags=["Payments"], request=None,
               responses={200: PaymentCallbackResponseSerializer})
class PaymentCallbackView(ProviderCallViewMixin, SerializerSeamMixin, APIView):
    """A provider's payment callback, dispatched by registry name.

    Not a user surface: the provider authenticates nobody. The provider's
    transport check runs first (a signature or a source address — the
    adapter's ``verify_callback``), then the
    payment is re-fetched with the recipient's credentials; the body is
    never believed for money. 200 = processed, 403 = not from the provider,
    503 = could not measure now (the provider redelivers).
    """

    stapel_anonymous_access = ANONYMOUS_ALLOWED
    permission_classes = [AllowAny]
    authentication_classes = []
    response_serializer_class = PaymentCallbackResponseSerializer

    def post(self, request, provider):  # noqa: R007
        status_code, outcome = payments.handle_callback(
            provider, body=request.body, headers=dict(request.headers),
            source_ip=client_ip(request),
        )
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(PaymentCallbackResponse(status=outcome)), status=status_code)


# ─── Prototype surface ────────────────────────────────────────────────


@extend_schema(tags=["Payments"])
class PaymentMockView(ProviderCallViewMixin, SerializerSeamMixin, GuestDeniedMixin, APIView):
    """Drive the mock provider for one payment (payer or staff; prototype only)."""

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = PaymentMockRequestSerializer
    response_serializer_class = PaymentMockResponseSerializer

    @extend_schema(request=PaymentMockRequestSerializer,
                   responses={200: PaymentMockResponseSerializer})
    def post(self, request, payment_id):  # noqa: R007
        payment = _get_payment(payment_id)
        if payment is None or not (
            payment.payer_id == _user_id(request) or getattr(request.user, "is_staff", False)
        ):
            return StapelErrorResponse(404, ERR_404_PAYMENT_NOT_FOUND)
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        status = 200
        try:
            outcome = payments.drive_mock(payment, ser.validated_data.outcome)
        except payments.PaymentError as exc:
            return _error(exc)
        except payments.PaymentBusy:
            # Nothing was written: ask again, as a provider callback would.
            outcome, status = "busy", 503
        payment.refresh_from_db()
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(PaymentMockResponse(
            outcome=outcome, payment=payment_to_dto(payment),
        )), status=status)


_MOCK_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mock payment</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:28rem;margin:2rem auto;padding:0 1rem}}
button{{display:block;width:100%;margin:.5rem 0;padding:.8rem;font-size:1rem}}
.note{{color:#555;font-size:.9rem}}
</style></head><body>
<h1>Mock payment</h1>
<p><strong>{amount} {currency}</strong> &middot; {method}</p>
<p>{description}</p>
<p class="note">Prototype stand: no money moves. Choose what the provider reports.</p>
<form method="post">
<button name="outcome" value="succeeded">Pay successfully</button>
<button name="outcome" value="failed">Decline</button>
<button name="outcome" value="cancelled">Cancel</button>
<button name="outcome" value="expired">Let it expire</button>
<button name="outcome" value="pending">Leave pending</button>
<button name="outcome" value="late_success">Expire, then succeed (late success)</button>
<button name="outcome" value="amount_mismatch">Succeed for a different amount</button>
<button name="outcome" value="succeeded_silently">Succeed without a callback (lost webhook)</button>
</form></body></html>"""


@method_decorator(csrf_exempt, name="dispatch")
class MockCheckoutPageView(ProviderCallViewMixin, View):
    """The mock provider's payment page — what the confirmation URL opens.

    The provider reference in the URL is the bearer (as a real provider's
    checkout link is); the page exists only in the prototype posture stage
    and answers 404 everywhere else.
    """

    stapel_contract_exempt = (
        "an HTML tester page standing in for a provider's checkout page; "
        "prototype stage only, never called by a generated client"
    )

    def _payment(self, provider_ref):
        from .models import Payment
        from .providers.mock import mock_allowed

        if not mock_allowed():
            return None
        return Payment.objects.filter(provider="mock", provider_ref=provider_ref).first()

    def get(self, request, provider_ref):
        payment = self._payment(provider_ref)
        if payment is None:
            return HttpResponse("Not found", status=404, content_type="text/plain")
        html = _MOCK_PAGE.format(
            amount=escape(payments.minor_to_decimal(payment.amount_minor, payment.currency)),
            currency=escape(payment.currency),
            method=escape(payment.method),
            description=escape(payment.description),
        )
        return HttpResponse(html, content_type="text/html; charset=utf-8")

    def post(self, request, provider_ref):
        payment = self._payment(provider_ref)
        if payment is None:
            return HttpResponse("Not found", status=404, content_type="text/plain")
        try:
            payments.drive_mock(payment, request.POST.get("outcome", ""))
        except payments.PaymentError:
            return HttpResponse("Bad outcome", status=400, content_type="text/plain")
        except payments.PaymentBusy:
            return HttpResponse("Busy, nothing was recorded: try again", status=503,
                                content_type="text/plain")
        if payment.return_url:
            # Set by hand: the URL was validated at creation and may be an
            # app deep link, a scheme HttpResponseRedirect refuses.
            response = HttpResponse(status=302)
            response["Location"] = payment.return_url
            return response
        return HttpResponse("Done", content_type="text/plain")


__all__ = [
    "MockCheckoutPageView",
    "PaymentCallbackView",
    "PaymentDetailView",
    "PaymentListCreateView",
    "PaymentMockView",
    "PaymentOptionsView",
    "PaymentQuoteView",
    "PaymentRefundView",
    "ProviderCallViewMixin",
    "ScopePaymentListView",
    "payment_to_dto",
]

"""The cancellation survey: why a subscriber cancels, asked by the cancel endpoint.

``POST subscription/cancel`` takes a reason code and a comment while
``CANCEL_SURVEY`` is on. The answer is judged before the provider is asked
and stored in the transaction that marks the subscription. No other way a
subscription ends (the provider's portal, a webhook, dunning, an admin edit,
an account closure) reads this module.

The comment is personal data: it is never logged and never put in the event.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from stapel_core.comm import emit, register_function

from .dto import CancelSurveyCapabilities, SubscriptionCancelRequest
from .errors import (
    ERR_400_CANCELLATION_COMMENT_TOO_LONG,
    ERR_400_CANCELLATION_COMMENT_TOO_SHORT,
    ERR_400_CANCELLATION_REASON_INVALID,
    ERR_400_CANCELLATION_SURVEY_REQUIRED,
    ERR_400_IDEMPOTENCY_KEY_INVALID,
    ERR_409_IDEMPOTENCY_KEY_REUSED,
)

EVENT_SURVEYED = "subscription.cancellation_surveyed"

GET_CANCELLATION_SURVEY = "billing.get_cancellation_survey"
GET_CANCELLATION_SURVEY_SCHEMA = json.loads(
    (Path(__file__).resolve().parent / "schemas" / "functions"
     / f"{GET_CANCELLATION_SURVEY}.json").read_text()
)
REASON_SURVEY_NOT_FOUND = "survey_not_found"

#: A reason code: what is stored, sent in the event and labelled by a client.
REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")

_IDEMPOTENCY_KEY_MAX_LENGTH = 255


class CancelRefused(Exception):
    """The request body is refused; nothing was sent to the provider."""

    def __init__(self, status: int, key: str, params: Optional[dict] = None):
        super().__init__(key)
        self.status = status
        self.key = key
        self.params = params


class CancelAlreadyDone(Exception):
    """This idempotency key belongs to a cancel that succeeded before."""


# ─── Configuration ───────────────────────────────────────────────────


def _reason_codes(value) -> list:
    """``CANCEL_SURVEY_REASONS`` as a list; anything but a list or tuple is empty."""
    return list(value) if isinstance(value, (list, tuple)) else []


def _is_code(value) -> bool:
    return isinstance(value, str) and REASON_CODE.fullmatch(value) is not None


def _positive(value) -> Optional[int]:
    """*value* as a positive int, or None when it is not one."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def survey_config() -> CancelSurveyCapabilities:
    """The survey as this deployment asks it: what the endpoint enforces and
    what ``GET capabilities`` reports.

    A configuration the system check refuses must not keep a subscriber from
    cancelling in a process that ran no check: codes that are not codes are
    left out, a survey without one is off, and an unusable length falls back.
    """
    from .conf import (
        DEFAULTS,
        billing_settings,
        cancel_survey_comment_required,
        cancel_survey_on,
        cancel_survey_required,
    )

    reasons = list(dict.fromkeys(
        code for code in _reason_codes(billing_settings.CANCEL_SURVEY_REASONS)
        if _is_code(code)
    ))
    enabled = cancel_survey_on() and bool(reasons)
    comment_required = enabled and cancel_survey_comment_required()
    minimum = 0
    if comment_required:
        minimum = (_positive(billing_settings.CANCEL_SURVEY_COMMENT_MIN_LENGTH)
                   or DEFAULTS["CANCEL_SURVEY_COMMENT_MIN_LENGTH"])
    maximum = (_positive(billing_settings.CANCEL_SURVEY_COMMENT_MAX_LENGTH)
               or DEFAULTS["CANCEL_SURVEY_COMMENT_MAX_LENGTH"])
    return CancelSurveyCapabilities(
        enabled=enabled,
        required=enabled and cancel_survey_required(),
        reasons=reasons if enabled else [],
        comment_required=comment_required,
        comment_min_length=minimum,
        comment_max_length=max(maximum, minimum),
    )


def config_problems() -> list[str]:
    """What is wrong with the ``CANCEL_SURVEY*`` settings, one line each."""
    from .conf import (
        billing_settings,
        cancel_survey_comment_required,
        cancel_survey_on,
        cancel_survey_required,
    )

    if not cancel_survey_on():
        return [
            f"STAPEL_BILLING[{key!r}] is on but STAPEL_BILLING['CANCEL_SURVEY'] "
            "is off, so no survey is asked."
            for key, on in (
                ("CANCEL_SURVEY_REQUIRED", cancel_survey_required()),
                ("CANCEL_SURVEY_COMMENT_REQUIRED", cancel_survey_comment_required()),
            ) if on
        ]
    problems = []
    codes = _reason_codes(billing_settings.CANCEL_SURVEY_REASONS)
    malformed = [code for code in codes if not _is_code(code)]
    if not codes:
        problems.append("STAPEL_BILLING['CANCEL_SURVEY_REASONS'] must be a "
                        "non-empty list of reason codes.")
    elif malformed:
        problems.append("STAPEL_BILLING['CANCEL_SURVEY_REASONS'] has entries that "
                        f"are not codes ({REASON_CODE.pattern}): {malformed!r}.")
    elif len(set(codes)) != len(codes):
        problems.append("STAPEL_BILLING['CANCEL_SURVEY_REASONS'] repeats a code.")
    lengths = {
        key: _positive(getattr(billing_settings, key))
        for key in ("CANCEL_SURVEY_COMMENT_MIN_LENGTH", "CANCEL_SURVEY_COMMENT_MAX_LENGTH")
    }
    problems += [f"STAPEL_BILLING[{key!r}] must be a positive integer."
                 for key, length in lengths.items() if length is None]
    minimum, maximum = lengths.values()
    if minimum and maximum and maximum < minimum:
        problems.append("STAPEL_BILLING['CANCEL_SURVEY_COMMENT_MAX_LENGTH'] is below "
                        "CANCEL_SURVEY_COMMENT_MIN_LENGTH.")
    return problems


# ─── The answer ──────────────────────────────────────────────────────


def accept_answer(
    user, body: SubscriptionCancelRequest, survey: CancelSurveyCapabilities
) -> Optional[SubscriptionCancelRequest]:
    """The answer to store, trimmed; None when an optional survey is not answered.

    Raises :class:`CancelRefused` for a body the survey does not accept and
    :class:`CancelAlreadyDone` for a replayed ``idempotency_key``.
    """
    from .models import CancellationSurvey

    answer = SubscriptionCancelRequest(
        reason=(body.reason or "").strip(),
        comment=(body.comment or "").strip(),
        idempotency_key=(body.idempotency_key or "").strip(),
    )
    if len(answer.idempotency_key) > _IDEMPOTENCY_KEY_MAX_LENGTH:
        raise CancelRefused(400, ERR_400_IDEMPOTENCY_KEY_INVALID)
    if answer.idempotency_key:
        earlier = CancellationSurvey.objects.filter(
            user=user, idempotency_key=answer.idempotency_key).first()
        if earlier is not None:
            if (earlier.reason, earlier.comment) != (answer.reason, answer.comment):
                raise CancelRefused(409, ERR_409_IDEMPOTENCY_KEY_REUSED)
            raise CancelAlreadyDone
    if not answer.reason:
        if survey.required or answer.comment:
            raise CancelRefused(400, ERR_400_CANCELLATION_SURVEY_REQUIRED,
                                {"reasons": survey.reasons})
        return None
    if answer.reason not in survey.reasons:
        raise CancelRefused(400, ERR_400_CANCELLATION_REASON_INVALID,
                            {"reasons": survey.reasons})
    if len(answer.comment) < survey.comment_min_length:
        raise CancelRefused(400, ERR_400_CANCELLATION_COMMENT_TOO_SHORT,
                            {"min_length": survey.comment_min_length})
    if len(answer.comment) > survey.comment_max_length:
        raise CancelRefused(400, ERR_400_CANCELLATION_COMMENT_TOO_LONG,
                            {"max_length": survey.comment_max_length})
    return answer


def answered_surveys(user) -> set:
    """Ids of the surveys *user* has answered, read before the provider call."""
    from .models import CancellationSurvey

    return set(CancellationSurvey.objects.filter(user=user).values_list("pk", flat=True))


def record_cancel(
    sub, answer: Optional[SubscriptionCancelRequest], known: set, *, renewed: bool = False
):
    """Mark *sub* cancelled after the provider confirmed, and store *answer*.

    One transaction under the subscription's row lock. A survey that is not
    in *known* came from a request that finished meanwhile: the first answer
    stays and *answer* is dropped. A row that already says it ends keeps its
    ``cancelled_at``, unless the provider still *renewed* it: then this is a new
    cancellation, and only a time written since *sub* was read (by that request,
    or by the provider's webhook) stays. Returns the subscription as stored.
    """
    from .models import CancellationSurvey, Subscription

    with transaction.atomic():
        row = Subscription.objects.select_for_update(no_key=True).filter(pk=sub.pk).first()
        if row is None:
            return sub
        cancelled_at = timezone.now()
        # A checkout may have put another subscription on the row meanwhile;
        # that one was not cancelled.
        if row.stripe_subscription_id == sub.stripe_subscription_id:
            outdated = renewed and row.cancelled_at == sub.cancelled_at
            if row.cancel_at_period_end and row.cancelled_at and not outdated:
                cancelled_at = row.cancelled_at
            else:
                row.cancelled_at = cancelled_at
                row.cancel_at_period_end = True
                row.save(update_fields=["cancelled_at", "cancel_at_period_end", "updated_at"])
        # An account erased or merged away meanwhile gets no new row.
        if answer is None or row.user_id != sub.user_id:
            return row
        if CancellationSurvey.objects.filter(user_id=row.user_id).exclude(pk__in=known).exists():
            return row
        survey = CancellationSurvey.objects.create(
            user_id=row.user_id,
            plan=sub.plan,
            reason=answer.reason,
            comment=answer.comment,
            idempotency_key=answer.idempotency_key,
            cancelled_at=cancelled_at,
        )
        emit(
            EVENT_SURVEYED,
            {
                "survey_id": str(survey.pk),
                "user_id": str(survey.user_id),
                "plan": survey.plan,
                "reason": survey.reason,
                "has_comment": bool(survey.comment),
                "cancelled_at": survey.cancelled_at.isoformat(),
            },
            key=str(survey.user_id),
        )
    return row


# ─── billing.get_cancellation_survey ─────────────────────────────────


def get_cancellation_survey(payload: dict) -> dict:
    """Provider for ``billing.get_cancellation_survey``.

    Payload: ``{"survey_id": str}``
    Returns: ``{"ok": bool, "survey": dict | None, "reason": str | None}``.
    ``survey`` carries ``survey_id``, ``user_id``, ``plan``, ``reason``,
    ``comment`` and ``cancelled_at``. An erased account's survey answers
    ``survey_not_found``.
    """
    from .models import CancellationSurvey

    try:
        survey = CancellationSurvey.objects.filter(pk=payload["survey_id"]).first()
    except (ValidationError, ValueError):
        survey = None
    if survey is None:
        return {"ok": False, "survey": None, "reason": REASON_SURVEY_NOT_FOUND}
    return {
        "ok": True,
        "survey": {
            "survey_id": str(survey.pk),
            "user_id": str(survey.user_id),
            "plan": survey.plan,
            "reason": survey.reason,
            "comment": survey.comment,
            "cancelled_at": survey.cancelled_at.isoformat(),
        },
        "reason": None,
    }


def register() -> None:
    """Register the comm Function. Idempotent, like ``entitlements.register``."""
    register_function(
        GET_CANCELLATION_SURVEY, get_cancellation_survey,
        schema=GET_CANCELLATION_SURVEY_SCHEMA,
    )


__all__ = [
    "EVENT_SURVEYED",
    "GET_CANCELLATION_SURVEY",
    "CancelAlreadyDone",
    "CancelRefused",
    "accept_answer",
    "answered_surveys",
    "config_problems",
    "get_cancellation_survey",
    "record_cancel",
    "register",
    "survey_config",
]

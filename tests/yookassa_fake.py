"""An in-memory stand-in for the YooKassa API v3, shaped after its reference.

Objects carry the fields and widths the provider documents: 36-character
ids (``PaymentId``: minLength = maxLength = 36, e.g.
``2b9b0a3f-000f-5000-8000-1c3a9d5e7f21``), ``amount.value`` as a decimal
string, ``recipient.account_id`` / ``gateway_id``, ``confirmation``,
``metadata``, ``cancellation_details``. It honours ``Idempotence-Key`` the
way the provider says it does (same key → the original answer) and can be
told to fail the transport, answer 500, or drop callbacks.

What it CANNOT prove: that the live provider answers this way. It is the
provider's published contract replayed, not the provider.
"""

from __future__ import annotations

import itertools
import json

_counter = itertools.count(1)


def provider_id() -> str:
    n = next(_counter)
    return f"2b9b{n:04x}-000f-5000-8000-{n:012x}"


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body

    @property
    def text(self):
        return json.dumps(self._body)


class FakeYooKassa:
    def __init__(self):
        self.payments: dict = {}
        self.refunds: dict = {}
        self.by_key: dict = {}
        self.calls: list = []
        self.fail_next: list = []  # "transport" | 500 | 401 | 400

    # The provider's session interface
    def __call__(self):
        return self

    def request(self, method, url, json=None, headers=None, auth=None, timeout=None):
        self.calls.append({"method": method, "url": url, "json": json,
                           "headers": dict(headers or {}), "auth": auth})
        lose_response = False
        if self.fail_next:
            failure = self.fail_next.pop(0)
            if failure == "lost":
                lose_response = True
            elif failure == "transport":
                raise ConnectionError("connection reset")
            elif failure == 400:
                return FakeResponse(400, {"type": "error", "id": "ecf255db-cce8-4f15-8fc2-3d7a4678c867",
                                          "code": "invalid_request", "description": "Invalid amount"})
            else:
                return FakeResponse(failure, {"type": "error", "code": "internal_server_error"})
        path = url.split("/v3", 1)[1]
        key = (headers or {}).get("Idempotence-Key")
        if method == "POST" and key and (path, key) in self.by_key:
            return FakeResponse(200, self.by_key[(path, key)])
        if method == "POST" and path == "/payments":
            body = self._create(json, auth)
        elif method == "GET" and path.startswith("/payments/"):
            obj = self.payments.get(path.rsplit("/", 1)[1])
            if obj is None:
                return FakeResponse(404, {"type": "error", "code": "not_found"})
            body = obj
        elif method == "POST" and path.endswith("/capture"):
            obj = self.payments[path.split("/")[2]]
            obj.update({"status": "succeeded", "paid": True, "captured_at": "2026-12-01T10:05:00.000Z"})
            body = obj
        elif method == "POST" and path == "/refunds":
            rid = provider_id()
            body = {"id": rid, "payment_id": json["payment_id"], "status": "succeeded",
                    "amount": json["amount"], "created_at": "2026-12-01T11:00:00.000Z"}
            self.refunds[rid] = body
        else:
            return FakeResponse(404, {"type": "error", "code": "not_found"})
        if method == "POST" and key:
            self.by_key[(path, key)] = dict(body)
        if lose_response:
            raise ConnectionError("read timed out after the provider acted")
        return FakeResponse(200, dict(body))

    def _create(self, body, auth):
        pid = provider_id()
        conf = body.get("confirmation") or {}
        if conf.get("type") == "qr":
            confirmation = {"type": "qr", "confirmation_data": f"https://qr.nspk.ru/AS1A00{pid[:6]}"}
        else:
            confirmation = {"type": "redirect",
                            "confirmation_url": f"https://yoomoney.ru/checkout/payments/v2/contract?orderId={pid}"}
        obj = {
            "id": pid,
            "status": "pending",
            "paid": False,
            "amount": dict(body["amount"]),
            "confirmation": confirmation,
            "created_at": "2026-12-01T10:00:00.000Z",
            "description": body.get("description", ""),
            "metadata": dict(body.get("metadata") or {}),
            "payment_method": {"type": body["payment_method_data"]["type"], "id": pid, "saved": False},
            "recipient": {"account_id": auth[0], "gateway_id": "2012345"},
            "refundable": False,
            "test": True,
        }
        self.payments[pid] = obj
        return obj

    # Driving the provider side
    def set_status(self, pid, status, *, reason=None, value=None):
        obj = self.payments[pid]
        obj["status"] = status
        if status == "succeeded":
            obj["paid"] = True
            obj["refundable"] = True
            obj["captured_at"] = "2026-12-01T10:03:00.000Z"
        if status == "waiting_for_capture":
            obj["paid"] = True
        if status == "canceled":
            obj["cancellation_details"] = {"party": "yoo_money", "reason": reason or "general_decline"}
        if value is not None:
            obj["amount"]["value"] = value

    def notification(self, pid, event):
        return json.dumps({"type": "notification", "event": event,
                           "object": self.payments[pid]}).encode()

"""Runtime lock-order recorder for the credit and plan lane (PostgreSQL only).

The rule (MODULE.md, "Lock order") is a set of forbidden edges, not a total
order: inside one transaction, once a row of the left-hand table has been
locked or written, a row of the right-hand table may not be locked or
written for the first time.

How it observes:

* an ``execute_wrapper`` on every connection sees each statement before the
  server runs it and classifies the locking ones: ``SELECT ... FOR [NO KEY]
  UPDATE`` (every table of the top-level ``FROM``/``JOIN`` unless ``OF``
  names them), ``UPDATE``, ``INSERT``, ``DELETE`` (the target table). A
  ``billing_provider_grant`` statement is labelled with its ``scope``;
* ``transaction.Atomic`` is wrapped so that the outermost block opened by
  the code under test is one transaction. Under a ``django_db`` test that is
  the block one level below the test case's own atomic wrapper; under
  ``transaction=True`` and in worker threads it is a real transaction;
* the order is the order of FIRST touch per table. A table touched again
  later adds no edge; tables touched by one statement add no edge between
  themselves.

What it cannot see, by construction:

* code paths no test runs while the recorder is armed (it only runs on
  PostgreSQL, and only during the call phase of a test, not in fixtures);
* statements of code that opens no atomic block of its own: they run in the
  test case's transaction (in production, a caller's) and belong to no
  recorded transaction;
* anything after the first touch of a table: an edge is "A first touched
  before B first touched";
* raw SQL that does not go through a Django cursor, and locks taken by
  triggers or by host code around billing calls;
* shared locks: ``FOR KEY SHARE`` taken implicitly by foreign-key inserts,
  and ``FOR SHARE``;
* which ROWS were locked: two different rows of one table count as one
  table, so an edge between two rows of the same table is not checked;
* the order inside one statement (a ``FOR UPDATE`` over a join).
"""
from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field

#: Tables of the lane, by label. A table not listed here is not recorded.
TABLES = {
    "billing_wallet": "wallet",
    "billing_subscription": "subscription",
    "billing_credit_lot": "lot",
    "billing_credit_debt": "debt",
    "billing_provider_grant": "grant",
    "billing_stripe_webhook_event": "webhook_event",
    "billing_transaction": "transaction",
    "billing_credit_hold": "hold",
    "billing_hold_allocation": "hold_allocation",
    "billing_pending_subscription_period": "pending_period",
    "billing_comp_period": "comp_period",
}

#: Grant scopes known to the lane. A grant statement whose scope cannot be
#: read is labelled ``grant:?`` and treated as forbidden wherever any scope
#: would be.
GRANT_SCOPES = frozenset({
    "checkout_session",
    "invoice",
    "clawback",
    "refund_fact",
    "plan_bundle",
    "notify_payment",
    "notify_payment_failed",
    "notify_subscription_ending",
    "plan_checkout",
    "plan_checkout_session",
    "erased_user",
    "erased_object",
    "package_checkout_session",
    "erasure_waiting",
    "closure_open",
    "closure_renewal_off",
    "closure_cancelled",
    "closure_renewal_unknown",
    "duplicate_subscription",
    "duplicate_subscription_cancelled",
    "account_row",
    "account_merged",
    "account_subscription",
})

ANY = "*"

#: (after, never, why). ``ANY`` on the left means every other label.
FORBIDDEN_EDGES = (
    ("wallet", "subscription", "the merge-versus-webhook cycle"),
    ("lot", "wallet", "the wallet lock is what serialises lots"),
    ("debt", "wallet", "the wallet lock is what serialises debts"),
    ("grant:invoice", "subscription",
     "invoice claims are taken under the subscription lock"),
    ("grant:checkout_session", "subscription",
     "checkout claims are taken under the subscription lock"),
    ("grant:plan_checkout", "subscription",
     "the plan checkout lease is taken under the subscription lock"),
    ("grant:?", "subscription", "a grant of unknown scope may be any of the above"),
    (ANY, "webhook_event", "the event row is taken first"),
)


def forbidden(after: str, label: str) -> str | None:
    """Why ``after`` → ``label`` is forbidden, or None when it is allowed."""
    for left, right, why in FORBIDDEN_EDGES:
        if right == label and (left == ANY or left == after):
            return why
    return None


_LOCKING_SELECT = re.compile(r"\bFOR\s+(NO\s+KEY\s+)?UPDATE\b", re.I)
_FOR_UPDATE_OF = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\s+OF\s+(.+?)(?:\bNOWAIT\b|\bSKIP\b|$)", re.I | re.S)
_QUOTED = re.compile(r'"([^"]+)"')
_FROM_OR_JOIN = re.compile(r'\b(?:FROM|JOIN)\s+"([^"]+)"', re.I)
_TARGET = {
    "UPDATE": re.compile(r'^\s*UPDATE\s+"([^"]+)"', re.I),
    "INSERT": re.compile(r'^\s*INSERT\s+INTO\s+"([^"]+)"\s*\(([^)]*)\)', re.I),
    "DELETE": re.compile(r'^\s*DELETE\s+FROM\s+"([^"]+)"', re.I),
}
_PARENS = re.compile(r"\([^()]*\)")


def _top_level(sql: str) -> str:
    """*sql* with every parenthesised group removed (subqueries, lists)."""
    previous = None
    while previous != sql:
        previous, sql = sql, _PARENS.sub(" ", sql)
    return sql


def _first_params(params, many):
    if many:
        for row in params or ():
            return row
        return ()
    return params or ()


def _grant_scopes(sql: str, params, many) -> list[str]:
    """The scopes a grant statement names; ``?`` for one that cannot be read."""
    values = _first_params(params, many)
    insert = _TARGET["INSERT"].match(sql)
    if insert:
        columns = _QUOTED.findall(insert.group(2))
        if "scope" in columns and isinstance(values, (list, tuple)):
            index = columns.index("scope")
            # A bulk insert through UNNEST passes one list per column.
            named = values[index] if index < len(values) else None
            named = named if isinstance(named, (list, tuple)) else [named]
            if named:
                return sorted({v if v in GRANT_SCOPES else "?" for v in named})
        return ["?"]
    if isinstance(values, dict):
        values = list(values.values())
    for value in values if isinstance(values, (list, tuple)) else ():
        if isinstance(value, str) and value in GRANT_SCOPES:
            return [value]
    return ["?"]


def classify(sql: str, params=None, many=False) -> list[str]:
    """Labels of the lane's tables this statement locks or writes, in order."""
    head = sql.lstrip()[:7].upper()
    tables: list[str] = []
    if head.startswith("SELECT") or head.startswith("WITH"):
        if not _LOCKING_SELECT.search(sql):
            return []
        of = _FOR_UPDATE_OF.search(sql)
        if of:
            tables = _QUOTED.findall(of.group(1))
        else:
            tables = _FROM_OR_JOIN.findall(_top_level(sql))
    else:
        for verb, pattern in _TARGET.items():
            if head.startswith(verb):
                match = pattern.match(sql)
                if match:
                    tables = [match.group(1)]
                break
    labels: list[str] = []
    for table in tables:
        label = TABLES.get(table)
        if label is None:
            continue
        found = [label]
        if label == "grant":
            found = [f"grant:{scope}" for scope in _grant_scopes(sql, params, many)]
        labels.extend(each for each in found if each not in labels)
    return labels


@dataclass
class Violation:
    test: str
    after: str
    label: str
    why: str
    first_sql: str
    sql: str

    def __str__(self) -> str:
        return (
            f"forbidden lock order {self.after} -> {self.label} ({self.why}) "
            f"in {self.test}\n"
            f"    first {self.after}: {self.first_sql[:240]}\n"
            f"    then  {self.label}: {self.sql[:240]}"
        )


@dataclass
class _Txn:
    seen: dict[str, str] = field(default_factory=dict)
    touched: bool = False


class _ConnState:
    def __init__(self, baseline: int, active: bool):
        self.baseline = baseline
        self.active = active
        self.txn: _Txn | None = None


class Recorder:
    """Collects the edges of every transaction the armed tests open."""

    def __init__(self):
        self.armed = False
        self.vendor = None
        self.transactions = 0
        self.edges: dict[tuple[str, str], int] = {}
        self.violations: list[Violation] = []
        self._test = None
        self._states: dict[int, _ConnState] = {}
        self._expecting: list[list[Violation]] = []
        self._lock = threading.Lock()

    # -- installation ----------------------------------------------------

    def install(self) -> None:
        from django.db import connections
        from django.db.backends.signals import connection_created
        from django.db.transaction import Atomic

        self.vendor = connections["default"].vendor
        if self.vendor != "postgresql":
            return
        self.armed = True
        for conn in connections.all():
            self._attach(conn)
        connection_created.connect(self._on_connection_created, weak=False)

        recorder = self
        real_enter, real_exit = Atomic.__enter__, Atomic.__exit__

        def __enter__(atomic):
            real_enter(atomic)
            recorder._entered(atomic.using)

        def __exit__(atomic, exc_type, exc_value, traceback):
            closing = recorder._closing(atomic.using)
            try:
                return real_exit(atomic, exc_type, exc_value, traceback)
            finally:
                if closing is not None:
                    recorder._finish(closing)

        Atomic.__enter__ = __enter__
        Atomic.__exit__ = __exit__

    def _attach(self, conn) -> None:
        if self not in conn.execute_wrappers:
            conn.execute_wrappers.append(self)

    def _on_connection_created(self, sender, connection, **kwargs):
        self._attach(connection)

    # -- per test --------------------------------------------------------

    def begin_test(self, name: str) -> None:
        from django.db import connections

        conn = connections["default"]
        self._test = name
        self._states = {id(conn): _ConnState(len(conn.atomic_blocks), True)}

    def end_test(self) -> list[Violation]:
        name, self._test = self._test, None
        self._states = {}
        return [v for v in self.violations if v.test == name]

    @contextmanager
    def expecting(self):
        """Collect violations into a list instead of failing the test.

        For the recorder's own tests, which take forbidden edges on purpose.
        Edges taken inside are not added to the session's edge table.
        """
        bucket: list[Violation] = []
        self._expecting.append(bucket)
        try:
            yield bucket
        finally:
            self._expecting.remove(bucket)

    # -- bookkeeping -----------------------------------------------------

    def _state(self, conn) -> _ConnState | None:
        if self._test is None:
            return None
        state = self._states.get(id(conn))
        if state is None:
            # A worker thread's connection: no test atomic around it.
            state = self._states[id(conn)] = _ConnState(0, True)
        return state

    def _entered(self, using) -> None:
        from django.db import transaction

        conn = transaction.get_connection(using)
        state = self._state(conn)
        if state is None or not state.active:
            return
        if len(conn.atomic_blocks) == state.baseline + 1:
            state.txn = _Txn()

    def _closing(self, using):
        from django.db import transaction

        conn = transaction.get_connection(using)
        state = self._state(conn)
        if state is None or state.txn is None:
            return None
        if len(conn.atomic_blocks) == state.baseline + 1:
            txn, state.txn = state.txn, None
            return txn
        return None

    def _finish(self, txn: _Txn) -> None:
        if txn.touched:
            with self._lock:
                self.transactions += 1

    def __call__(self, execute, sql, params, many, context):
        if self.armed and self._test is not None:
            state = self._state(context["connection"])
            if state is not None and state.txn is not None:
                self._record(state.txn, sql, params, many)
        return execute(sql, params, many, context)

    def _record(self, txn: _Txn, sql: str, params, many) -> None:
        labels = [label for label in classify(sql, params, many)
                  if label not in txn.seen]
        if not labels:
            return
        txn.touched = True
        with self._lock:
            for label in labels:
                for after, first_sql in txn.seen.items():
                    if not self._expecting:
                        edge = (after, label)
                        self.edges[edge] = self.edges.get(edge, 0) + 1
                    why = forbidden(after, label)
                    if why is None:
                        continue
                    violation = Violation(
                        test=self._test, after=after, label=label, why=why,
                        first_sql=first_sql, sql=sql,
                    )
                    if self._expecting:
                        self._expecting[-1].append(violation)
                    else:
                        self.violations.append(violation)
            for label in labels:
                txn.seen[label] = sql

    # -- report ----------------------------------------------------------

    def summary_lines(self) -> list[str]:
        if not self.armed:
            return [
                f"lock-order recorder: NOT ARMED (database vendor "
                f"{self.vendor!r}; it runs on PostgreSQL only)"
            ]
        lines = [
            f"lock-order recorder: checked {self.transactions} transactions, "
            f"{len(self.edges)} distinct edges",
        ]
        for (after, label), count in sorted(self.edges.items()):
            mark = "  FORBIDDEN" if forbidden(after, label) else ""
            lines.append(f"  {after} -> {label}: {count}{mark}")
        lines.append(
            "  blind to: paths no armed test runs, fixtures, code with no "
            "atomic block of its own, anything after a table's first touch, "
            "raw SQL outside Django cursors, shared (KEY SHARE) locks, row "
            "identity within a table, locks taken by host code around "
            "billing calls"
        )
        return lines


recorder = Recorder()


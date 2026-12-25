# Changelog

## [Unreleased]

New required member: `BillingCapabilities.cancel_survey` (`GET capabilities`).

### Upgrade

- Run `migrate`: `0018_cancellation_survey` adds one table and changes
  nothing else. It is safe before the new code starts and under the old code.
  After a rollback, 0.30.0 neither exports nor erases stored surveys, and
  their foreign key keeps it from deleting those users' rows.
- Nothing is asked until `STAPEL_BILLING["CANCEL_SURVEY"] = True`. The other
  settings: `CANCEL_SURVEY_REQUIRED` (`False`), `CANCEL_SURVEY_REASONS` (seven
  generic codes), `CANCEL_SURVEY_COMMENT_REQUIRED` (`False`),
  `CANCEL_SURVEY_COMMENT_MIN_LENGTH` (`10`, applied while a comment is
  required), `CANCEL_SURVEY_COMMENT_MAX_LENGTH` (`2000`). An invalid
  combination fails `manage.py check` with `stapel_billing.E117`.
- `GET capabilities` always carries `cancel_survey` with `enabled`,
  `required`, `reasons`, `comment_required`, `comment_min_length` and
  `comment_max_length`. Host code that constructs `BillingCapabilities`
  passes it.
- To make the survey a condition: ship the frontend that asks it, then set
  `CANCEL_SURVEY_REQUIRED`; an older client gets
  `400 error.400.cancellation_survey_required` from that moment.
- The provider's customer portal is not covered. A host that needs the survey
  to be unavoidable disables cancellation in the portal configuration at the
  provider.
- Behaviour change with the survey off too: a repeated
  `POST subscription/cancel` of a subscription already set to end reads the
  subscription at the provider (`fetch_subscription`) instead of sending the
  cancel again. Set to end, ended or unknown there: 200, and `cancelled_at`
  stays. Renewing there (a resume whose webhook was lost): it is cancelled
  again and `cancelled_at` moves. The read failed: 502, nothing changes; an
  unconfigured provider under `ALLOW_UNCONFIGURED_PAYMENT_PROVIDER` therefore
  answers 502 to every repeat. A provider class without `fetch_subscription`
  is sent the cancel again, as before, and `cancelled_at` stays.
- A customer who cancels through `POST subscription/cancel` while their account
  closure is open keeps that cancel when the closure is cancelled, with the
  survey off too: the endpoint clears the closure's record of the renewal it
  turned off. If the record cannot be cleared the answer is 502, and a retry
  clears it. A cancel made at the provider (its portal) is told apart as in
  0.30.0.
- `POST subscription/cancel` is opted out of `ATOMIC_REQUESTS`.
- A service that wants the answers consumes
  `subscription.cancellation_surveyed` and reads the comment with
  `billing.get_cancellation_survey`.

### Added — a cancellation survey on `POST subscription/cancel`

- Optional body `reason`, `comment`, `idempotency_key`. Refused before the
  provider is asked: `error.400.cancellation_survey_required`,
  `cancellation_reason_invalid`, `cancellation_comment_too_short`,
  `cancellation_comment_too_long`.
- `CancellationSurvey` is written in the transaction that marks the
  subscription, and only after the provider confirmed. The first answer wins;
  a repeat stores and announces nothing. Read-only in the admin.
- Event `subscription.cancellation_surveyed`: `survey_id`, `user_id`, `plan`,
  `reason`, `has_comment`, `cancelled_at`; never the comment text.
- comm Function `billing.get_cancellation_survey`.
- The GDPR export lists the surveys (`cancellation_surveys`); an erasure
  deletes them and counts them under the same name; an account merge moves
  them.

## [0.30.0] — 2026-12-25

Migration `0017_erasure_salt_and_release` (two new tables, additive).

### Upgrade

Take the steps in this order.

1. **A payment adapter of your own that sells subscriptions** implements four
   optional methods first; without them an account waits instead of being
   closed or erased:
   - `customer_exists(customer_id)`: without it a subscription the provider does
     not know always waits for `billing_release_erasure`;
   - `cancel_subscription_now(subscription_id)`: without it the erasure of a
     subscribed account waits (or set `ERASURE_SUBSCRIPTION_CANCEL =
     "period_end"`);
   - `resume_subscription(subscription_id)`: without it a cancelled closure
     waits, with an ERROR line, until the subscription is resumed at the
     provider or released;
   - `checkout_session_state(session_id)`: without it (and without
     `expire_checkout_session`) an account that opened a checkout waits for
     `billing_release_erasure`.

   The default of `PaymentProvider.expire_checkout_session` raises
   `NotImplementedError` instead of answering `"expired"`. With an adapter that
   does not implement it, a plan checkout still creates its new session and
   logs a WARNING.
2. **Choose the new settings**; the first new worker already acts on them:
   - `CLOSURE_SUBSCRIPTION_CANCEL = "period_end"` (default): when an account
     closure starts, the subscription stops renewing. `"immediate"` ends it at
     once, which a cancelled closure cannot undo.
   - `ERASURE_SUBSCRIPTION_CANCEL = "immediate"` (default): before an erasure
     blanks the provider ids, the subscription is ended. `"period_end"` only
     turns the renewal off.

   Any other value fails `manage.py check` with `stapel_billing.E116`.
3. **The process that handles erasures and closures needs a working payment
   provider.** An erasure of a subscribed account now waits until the provider
   confirmed the cancel. With `PAYMENT_PROVIDER = None` or no provider key, an
   erasure whose row still names a provider subscription waits. The
   subscription calls of a closure or an erasure make one attempt with an
   8-second deadline on their own HTTP session. A host that must use its own
   `stripe.default_http_client` sets `STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT`, as
   for the invoice-payment lookup. Leave `STRIPE_LOG` and `stripe.log` unset:
   the SDK then prints its lines, ids included, to stderr past the logging
   module.
4. **Allow a second database connection per closure worker** (a pool with
   `max_size` of at least 2): a closure's records need it for a moment, and
   with a pool of one the closure stays pending. The per-account lock between
   erasures and webhooks is PostgreSQL only: there is none on MySQL, and SQLite
   has one writer.
5. **If the provider account is shared with another product**: a webhook whose
   `metadata.user_id` names no user of this service is now answered with 200
   and `{"status": "dropped"}`. It is not stored, and no handler runs, your own
   `STRIPE_WEBHOOK_HANDLERS` included. Do not put a foreign id in
   `metadata.user_id` of events handled here.
6. **Hold erasures, or stop the old workers that handle them, then run the
   migration** (`0017_erasure_salt_and_release`) before the new code takes
   traffic: every webhook reads the new salt table. A worker of 0.29.2 or
   earlier still erases without cancelling, and its webhooks do not wait for an
   erasure.
7. **Start the new code, then resume erasures.** The library itself now handles
   `user.deletion_initiated` and `user.deletion_cancelled`: there is nothing to
   subscribe, but a service that receives events through a bus consumer must
   consume both topics.
8. **After the rollout**:
   - Run `manage.py billing_audit_closed_accounts` once. Rows erased by 0.29.2
     and earlier have no provider id left. Unless the row says the subscription
     had stopped, the command counts it as `cannot be judged`, and it has to be
     checked at the provider. Accounts erased by 0.29.2 and earlier left no
     digest: their late events are recognised only by `metadata.user_id`, once
     that user is gone.
   - Watch the ERROR lines. An erasure or closure whose provider knows neither
     the subscription (or checkout session) nor the customer waits. Check that
     the key belongs to the right account, then run `manage.py
     billing_release_erasure <row> --actor <user id> --reason "<why>"`; the
     ERROR line names the row. The command only reads the provider; `--expire`
     expires an open checkout session. It refuses a row of an account without a
     waiting erasure or closure.
   - The hourly `settle_plan_checkouts` now asks the provider about checkout
     sessions past their lifetime (at most 200 per run) before it drops their
     records. An ERROR line counts the paid ones whose event never arrived:
     send their `checkout.session.completed` again from the provider.
   - Watch the counter `billing_webhook_events_dropped_total{why="unknown"}`,
     or the WARNING line beside it (neither names anybody). Events of an erased
     account are dropped the same way (`why="erased"`).

**Rollback:** roll back the code only and leave the migration in place;
reversing `0017` drops the erasure salt and the release audit.

### Fixed — an erased account's subscription is cancelled at the provider

- `erase_subject` blanked the provider's customer and subscription ids and
  left the subscription renewing. It now ends the subscription first. If the
  provider refuses, times out or cannot be read, the erasure raises
  `account_closure.SubscriptionCancelPending`: nothing is erased, no receipt
  is sent, and the event is delivered again.
- Every attempt reads the subscription before it acts, so a retry after a
  lost answer sends no second cancel; with an adapter that cannot read one,
  the cancel is sent again. A subscription that has already ended counts as
  cancelled. A row without a provider subscription id costs no provider call.
- The erased row records the outcome (`status = "cancelled"`, or
  `cancel_at_period_end` with `"period_end"`). A provider id that was never
  recorded stays NULL instead of becoming `""`.
- "The provider does not know it" is only Stripe's 404 with the code
  `resource_missing`, and only when the same key can read the customer (a
  deleted one too). A key that knows neither holds the erasure, the closure
  and the resume until an operator releases it. A rejected key, a key without
  access, any other 404 and a key of the wrong mode hold them too, and cannot
  be released. `fetch_subscription` returns None for the coded 404 only.
- An event that arrives after the erasure no longer brings the person's data
  back. The erasure keeps digests of the ids it knew, keyed by a random salt
  stored in the database (not by `SECRET_KEY`), and the webhook
  view stores nothing for an event that holds one: no event row, no parked
  billing period. Events that cross an erasure are removed too.
- Every subscription known to be the account's is ended, not only the one on
  its `Subscription` row: one that a stored event, a parked period or the
  account's ledger names, a recorded duplicate, the row of an account merged
  into it, and a row whose user was deleted before the erasure ran. All are
  tried; one that is not confirmed holds the erasure.
- The erasure and the webhooks of one account no longer run beside each other
  on PostgreSQL (an advisory lock per account). A renewal that crossed an erasure
  could leave ledger rows with provider ids and give the wallet back to the
  erased user.
- A cancelled closure turns the renewal on again only when a record says that
  the closure turned it off. The intent is committed before the provider is
  asked and the confirmation after its answer, both apart from the caller's
  transaction, so a crash or a rollback does not lose them. An intent without a
  confirmation resumes nothing: an ERROR line asks a person. The record belongs
  to one closure and counts for no later one. A closure and its cancellation
  may be handled by two workers at once. An erasure that finishes while the
  closure waits for the provider leaves no row behind.
- No provider id is written to the log by a closure or an erasure that waits,
  nor by the Stripe adapter's checkout expiry. What the Stripe SDK and the HTTP
  client under it log about the adapter's own calls is dropped at every level;
  the host's own SDK calls are logged as before.
- `subject_key` may be spelled in upper case.
- The erasure deletes the claims (`ProviderGrant`) that hold an id of the
  account; its later events are recognised by their digests.
- The erasure expires the account's open checkout sessions at the provider
  before it erases anything, under the same rule: not confirmed, not erased.
  A session past its lifetime is asked about as well: it may have been paid.
  Package checkout sessions are now recorded for this, as plan sessions
  already were.
- The erasure also erases stored events that name the account by
  `metadata.user_id`, `client_reference_id`, or one of its ids in the
  `invoice`, `subscription`, `charge` or `payment_intent` field, and
  `customer.*` events; and it deletes the customer's parked periods.
- The erasure scrubs the webhook event rows before it locks the subscription
  and wallet rows, as the lock order in `MODULE.md` requires.

### Known limits

- Accounts erased by 0.29.2 and earlier have no digests; see Upgrade.
- A package checkout opened before this release is not on record, so an
  erasure within its 24 hours cannot expire it. The same holds for the open
  sessions of an account that an earlier release merged into another. If one is paid after
  the erasure, the event is dropped with an ERROR line that names it, and the
  payment (or the new subscription) has to be handled at the provider.
- Core runs an erasure inside a database transaction, and its outbox relay
  holds up to 100 outbox rows meanwhile. Each provider call has 8 seconds: two
  calls for a subscription, a third when the provider does not know it, and up
  to three per open checkout session.
- That deadline does not cover name resolution (DNS), which the system
  resolver does without a timeout.
- A paid checkout session holds the erasure until its event is applied. If the
  event never comes, send it again from the provider.
- The subscription row of an account that an earlier release merged into
  another has no link to the survivor. It is found when a payment of it is on
  the ledger; otherwise the survivor's erasure cannot know of it, and `manage.py
  billing_audit_closed_accounts` lists it as `looks live`.
- An adapter without `checkout_session_state`, even one that has
  `expire_checkout_session`: a session's record is dropped after 30 days, paid
  or not.
- MySQL has no account lock: an erasure and a webhook of the same account can
  run beside each other there.
- A closure's records need a second database connection for a moment. With a
  connection pool of one (`max_size` 1) the closure stays pending. SQLite has
  one writer, so there the records roll back with the caller; a renewal found
  off without a record then gets the ERROR line.
- A customer who, during the closure, turns the renewal on at the provider and
  off again, or turns it off between our read and our cancel, is not told apart
  from the closure: a cancelled closure turns the renewal on. That gap is
  seconds, but with an adapter that cannot read a subscription it lasts until
  the provider's webhook has told us of the customer's cancel. The same holds
  when the event of a cancelled closure never arrives: if the customer then
  turns the renewal on and off again, the next cancellation turns it on.
- A cancelled closure stamped before the closure on record (two clocks, or an
  old event delivered again) turns nothing on: the ERROR line asks a person.
- When a closure and its undo are handled at the same instant by two workers,
  the plan renews correctly but an ERROR line saying it still ends at its
  period end may be logged; check the provider before acting on it.
- With `STRIPE_LOG` or `stripe.log` set, the SDK prints its lines, ids
  included, to stderr past the logging module.
- A duplicate subscription recorded by hand that names no user, neither here
  nor at the provider, is only set to end at its period end by an erasure.
- The salt lives in the database. A restored backup brings the salt and the
  digests of the same moment; erasures made after the backup are undone with
  the data and must be requested again. A salt lost on its own is not
  replaced: `ErasureSaltMissing` stops webhooks and erasures until the row is
  restored. A salt replaced by another value is not noticed.

### Added

- `manage.py billing_release_erasure` and its audit record, `ErasureRelease`
  (read-only in the admin).
- `PaymentProvider.customer_exists` and `checkout_session_state`, optional,
  implemented by the Stripe provider; `expire_checkout_session` may answer `"missing"`.
- `user.deletion_initiated` stops the renewal; `user.deletion_cancelled`
  turns it on again. A renewal the customer had turned off before the closure
  stays off.
- `manage.py billing_audit_closed_accounts`: a read-only report on the
  subscriptions of closed and erased accounts, from local rows.
- `PaymentProvider.bounded_calls`: a context in which each call ends within
  seconds and is not retried; optional, implemented by the Stripe provider.
- `services.EVENT_DROPPED`: what `apply_stored_event` returns, and
  `billing_replay_webhook_events` counts, for an event of an erased account.
- `PaymentProvider.cancel_subscription_now` and `resume_subscription`, both
  optional and implemented by the Stripe provider.

## [0.29.2] — 2026-12-23

No migration.

### Fixed — the beat schedule factory reads no settings

- 0.29.1: when something read Django settings while the host's settings
  module was still importing (for example an import-time settings access in
  another app), `get_billing_beat_schedule()` read `PAYMENT_PROVIDER` before
  `STAPEL_BILLING` was defined; the library default was cached and shadowed
  the host's value, and `stapel_billing.E104` then failed `migrate`. The
  factory now reads no settings, so `BILLING_REFERENCE_PAYMENTS` cannot be
  shadowed that way either.
- The same shadowing could pass every check in 0.29.1: with
  `STRIPE_SECRET_KEY` in the environment the default Stripe provider reports
  itself configured, so a host with its own `PAYMENT_PROVIDER` got no `E104`
  and used Stripe. `PLANS` and `BILLING_REFERENCE_PAYMENTS` could be shadowed
  too.

What an existing host sees:

- `billing-settle-plan-checkouts` and `billing-poll-payments` are in the
  schedule unless `plan_checkouts=False` / `reference_payments=False`. A host
  that sells no plans or takes no reference payments may have up to two more
  beat entries, which do nothing.
- `tasks.poll_payments` returns `{}` without a query or a provider call while
  `BILLING_REFERENCE_PAYMENTS` is off. Rows left open when the axis was
  turned off are kept unchanged, as W110 says.
- `stapel_billing.W109` (a poll entry with the axis off) is gone: that entry
  is now the factory's default.

## [0.29.1] — 2026-12-22

No migration. Consumer edits:

- A host that sells plans and writes its beat schedule by hand adds the
  entry `billing-settle-plan-checkouts` (task
  `stapel_billing.tasks.settle_plan_checkouts`, hourly; W113 when it is
  missing). `get_billing_beat_schedule()` includes it.
- stapel-notifications >= 0.34.2 delivers `billing.duplicate_subscription`.
  `manage.py billing_request_duplicate_notices --requested-before <ISO>`
  is run no earlier than 24 hours after the requests a remote
  stapel-notifications dropped (its `DEDUP_DEFAULT_TTL`; a dropped request
  holds its `dedup_key` that long). With stapel-notifications 0.34.3 and
  later the wait is not needed: they free the key when nothing was
  delivered. The minimum stays 0.34.2.
- Front ends handle `409 error.409.plan_not_purchasable` on `POST checkout`
  by `params.resolution` (`none`, `manage_payment`, `cancel_first`,
  `retry`) and honour the `Retry-After` header of `retry`.
- `services.create_checkout_session` with a plan called inside the
  caller's own database transaction logs a WARNING now and raises from
  0.30.0: call it outside one (`CheckoutView` already opts out of
  `ATOMIC_REQUESTS`).
- Set `PORTAL_RETURN_URL` or `FRONTEND_URL` when plans are sold (W115).
- New settings `CHECKOUT_LEASE_SECONDS` (300) and
  `CHECKOUT_SESSION_TTL_SECONDS` (unset: the provider's 24 hours). The
  plan checkout's lock wait follows `PAYMENT_CLAIM_LOCK_TIMEOUT_MS`.
- Third-party payment adapters may implement
  `expire_checkout_session(session_id)` and set
  `checkout_session_options = True` (then `create_checkout_session`
  receives `idempotence_key` and `expires_in_seconds`); an adapter that
  does neither keeps working with the five keywords it always got.

### Fixed — lock order of the credit and plan lane

- The lane follows a set of forbidden edges (`MODULE.md`, "Lock order"):
  after a wallet, never a subscription; after a lot or debt, never a
  wallet; after an `invoice`, `checkout_session` or `plan_checkout` claim,
  never a subscription; the webhook event row first.
- `merge_wallets` locks the subscription rows of both users and moves the
  subscription before it locks the wallets. The replay check stays first;
  what a merge moves and returns is unchanged.
- `handle_checkout_completed` creates (when missing) and locks the buyer's
  subscription row before it claims a plan session. A row created there is
  removed on every exit that does not write it (a lost claim, a refusal),
  so no session leaves a row that 0.29.0 would not have written.
- `_stamp_subscription_period` locks the user's existing wallet before it
  dates lots, and still creates no wallet. A detached subscription (after a
  merge) locks no wallet and dates the same lots as before.
- The first lock on a subscription row is `select_for_update(no_key=True)`.

### Upgrade notes

- Model signals on `Subscription` change shape; the rows that end up in the
  database do not. A host with `post_save` / `post_delete` receivers on
  `Subscription` sees:
  - on a first plan purchase, `post_save(created=True)` for a default row
    (plan `free`, status `active`, no provider ids), then
    `post_save(created=False)` with the purchased plan. 0.29.0 sent one
    `post_save(created=True)` with the purchased plan;
  - on a redelivered or refused plan session for a user who had no row, a
    `post_save(created=True)` and a `post_delete` for a row that never
    commits.
  No receiver on `Subscription` exists in the Stapel libraries.
- A second renewing subscription of one user (MODULE.md, "Duplicate
  subscriptions"):
  - is now cancelled at its period end by the library, after commit, and
    retried hourly by the new task `stapel_billing.tasks.settle_plan_checkouts`
    (beat entry `billing-settle-plan-checkouts`). `get_billing_beat_schedule()`
    includes it when the catalogue has plans, credit purchases are on and the
    provider is configured, and when called from a settings module;
    `plan_checkouts=False` leaves it out. A host that sells plans and writes
    its beat schedule by hand adds it (W113);
  - emits the new fact `subscription.duplicate_detected`. When the
    duplicate was found at a paid checkout, the customer is told which plan
    continues and that the other one's renewal is being turned off (no
    refund is promised: the overlap is returned by a person; nothing is said
    to be credited) with the notification `billing.duplicate_subscription`, delivered
    by stapel-notifications >= 0.34.2 (0.34.1 and older accept
    the request and drop it). A duplicate found at a renewal (rule
    `unattached_renewal`, or `unmeasured` from an invoice) gets no letter
    and no send-once claim: its payment is booked without a grant and there
    may be no plan that continues; the review row and the ERROR line leave
    it to a person. When stapel-notifications runs in the same process and
    does not register the type, W114 says so, no send-once claim is taken
    (ERROR in the log) and the letter stays owed; after the upgrade
    `manage.py billing_request_duplicate_notices` requests every letter
    still owed, once. When stapel-notifications is another service, this
    library cannot see its registry: pass
    `--requested-before <when the upgrade went live>`, at least 24 hours
    (stapel-notifications' `DEDUP_DEFAULT_TTL`) after the dropped requests:
    every request for one letter carries the same `dedup_key`
    (`billing.duplicate_subscription:<loser>`), stapel-notifications
    delivers one per key and window, and a dropped request holds its key
    (stapel-notifications 0.34.3 and later free the key when nothing was
    delivered, and the wait is not needed);
  - leaves a review row; `manage.py check --database default` (and `migrate`)
    report unresolved ones as W112 until
    `services.resolve_duplicate_subscription(...)` is called. `actor` is the
    person's user or user id (logged by id; an e-mail address is refused).
- A plan checkout whose user's row names another subscription asks the
  provider twice before it is granted (both subscriptions are re-read).
  When the provider cannot be asked, the webhook answers 500 with
  `SubscriptionNotMeasured` and the provider redelivers it; nothing is
  granted until it can. A provider that cannot re-read subscriptions at all
  (`fetch_subscription` raises `NotImplementedError`, outcome
  `unsupported`) is not redelivered: the purchase is granted and adopted
  onto the row; unless the row's subscription had already ended, that one
  is recorded (rule `unmeasured`) and cancelled without a measurement.
- Plan checkout sessions carry `subscription_data.metadata`
  (`user_id`, `plan`) on the provider subscription.
- Not in this release: the report's `--provider-sweep` (live provider
  subscriptions no row names) and its per-orphan list of paid invoices
  without a ledger row; both need new provider list calls.

### Fixed — a second subscription no longer damages the first

- Events of a subscription that is not the one a user's row names no longer
  reach that row through the customer id or `metadata.user_id`: a
  duplicate's `customer.subscription.updated` / `.deleted` cannot overwrite
  or cancel the paying row. Events of a recorded duplicate are dropped.
- A customer who cancelled and buys again is `active` with the new
  subscription's period as soon as the checkout is processed. The provider
  clock now restarts when the row starts naming another subscription, so the
  new subscription's earlier events no longer leave the row `cancelled`.
- Two renewing subscriptions: the session's bundle is granted once and dated
  with its own period; a paid one (`active`, `trialing`) stays over one that
  is not (`past_due`, `unpaid`, `incomplete`, `paused`); otherwise the dearer
  plan stays on the row (same currency; otherwise the newer; a plan no
  longer in the catalogue loses); the other is set not to renew, recorded
  for review and announced, and the customer is told which one continues.
- A duplicate whose cancel was confirmed and that the customer resumes in
  the provider's portal is measured again at its renewal and at its own
  events, cancelled again, logged at ERROR, and its review reopened.
- A renewal of a subscription no row names is booked (zero credits,
  `payment.completed`) for the user its ledger or metadata names instead of
  an ERROR line only. It is recorded and cancelled when measured renewing
  (no letter, see above); a late payment of a subscription that already
  ended or will not renew (one a new purchase replaced) is booked only: no
  review, fact or letter.
- A refund, credit note or dispute of a recorded duplicate's payment takes
  back the unspent credits and opens no debt for the spent part
  (`claw_back_grant(..., suppress_debt=True)`).
- The fact `subscription.duplicate_detected` of a duplicate found at a
  renewal, and a duplicate letter requested later, name the user's
  subscription as the one that continues only while it is paid and live
  (`is_active`: an entitling status and a period not yet over); a row
  cancelled or past its period names none.

### Added

- `services.measure_subscription`, `services.record_duplicate_subscription`,
  `services.resolve_duplicate_subscription`, `tasks.settle_plan_checkouts`.
- `manage.py billing_report_duplicate_subscriptions [--json] [--offline]`:
  read-only list of customers charged by a subscription their row does not
  name, measured at the provider.
- `manage.py billing_request_duplicate_notices [--requested-before ISO]
  [--dry-run]`: requests the duplicate-subscription letters still owed;
  idempotent.
- W114: stapel-notifications in this process does not register a type this
  library requests.

### Changed — a plan checkout is refused while a plan renews

- `POST checkout` with a `plan` answers **`409 error.409.plan_not_purchasable`**
  before the provider is asked, when the caller's paid subscription will
  renew. `params` (always all five keys):
  - `reason`: `subscription_active` (renewing), `payment_past_due`
    (renewing with an unpaid invoice: `past_due`, `unpaid`, `incomplete`,
    `paused`), `checkout_in_progress` (another plan checkout of this user
    is being created, or a previous session is being paid);
  - `resolution`: `none` (already subscribed: refetch `GET subscription`,
    show the current plan), `manage_payment` (offer the portal to pay the
    open invoice), `cancel_first` (offer `POST subscription/cancel`, then
    buy), `retry` (retry once after the `Retry-After` header, seconds);
  - `plan` (the plan asked for), `status` and `current_period_end` (the
    caller's paid subscription, `null` when there is none).
- Not refused, as before: a credit package; a subscription set to end at
  its period end (`cancel_at_period_end: true`, buying again is how a
  customer comes back today); an ended subscription; a free row or a comp
  period alone. A row in any status other than `active`/`trialing` with a
  future period end is first re-read at the provider; a subscription the
  provider cannot be asked about, does not know, or cannot re-read is
  never refused. A measured status this library does not know counts as
  live (a renewing one refuses as `payment_past_due`) and is logged at
  ERROR.
- A second plan checkout of one user expires the previous open plan
  session before it creates a new one, so at most one is payable. When the
  expiry gets no answer the new session is created anyway; when the
  provider refuses it because the old session is complete or being paid,
  no new session is created (`checkout_in_progress`, `retry`) and the
  webhook grants what was paid.
- Two concurrent plan checkouts of one user ask the provider once; the
  other answers `checkout_in_progress`. This holds for a request faster
  than `CHECKOUT_LEASE_SECONDS`: a slower one's lease is collected by the
  next request, which creates its own session; the slow request then
  expires the session it created and does not return its URL.
- `CheckoutView` opts out of `ATOMIC_REQUESTS`. `services.create_checkout_session`
  called inside a database transaction still works and logs a WARNING;
  from 0.30.0 it raises.
- Front ends: map `error.409.plan_not_purchasable` by `params.resolution`.
  No route, axis or capability is added; `GET capabilities` is unchanged,
  and a client reads an absent `capabilities.subscriptions` object as
  every feature off.

### Added — plan checkout seams

- `PaymentProvider.checkout_session_options` (default `False`): a provider
  that sets it receives `idempotence_key` and `expires_in_seconds` in
  `create_checkout_session`; any other provider gets the five keywords it
  always got. `PaymentProvider.expire_checkout_session(session_id)`
  (`expired` / `already_expired` / `paid`, `ProviderUnavailable` when the
  provider did not answer); the default answers `expired` and does nothing.
  `StripeProvider` implements both.
- Settings `CHECKOUT_LEASE_SECONDS` (300) and `CHECKOUT_SESSION_TTL_SECONDS`
  (unset: the provider's 24 hours; held to 1800..86400). One provider call
  takes up to ~242 s at stripe-python 11 (3 attempts x 80 s, plus backoff);
  the expiry of each open session runs before the create.
- W115: plans are sold and neither `PORTAL_RETURN_URL` nor `FRONTEND_URL`
  is set.
- A user's next plan checkout deletes their open-session rows past the
  session lifetime and their stale lease; `erase_subject` deletes the
  user's rows of both kinds; the hourly `tasks.settle_plan_checkouts`
  deletes those of users who never check out again (one DELETE; the task
  now runs two queries when there is nothing to do).
- The plan checkout's lock waits are bounded by
  `PAYMENT_CLAIM_LOCK_TIMEOUT_MS`, the reference payments' setting.

### Tests

- `tests/lock_order.py`: a runtime recorder on PostgreSQL that fails any
  test whose transaction takes a forbidden edge and prints
  `checked N transactions`. The PostgreSQL CI job runs the whole suite.
- `tests/test_subscription_routes.py` pins route 3 of
  `_resolve_local_subscription` (by `metadata.user_id`) for a row without
  provider ids.
- `tests/test_duplicate_subscriptions.py`,
  `tests/test_duplicate_subscription_report.py`,
  `tests/test_duplicate_subscription_notices.py` and the PostgreSQL races
  `tests/test_duplicate_subscriptions_postgres.py` (two deliveries of one
  duplicate's checkout: one grant, one review row, one fact; two different
  sessions over one row: both granted, two losers, the kept one not among
  them).
- `tests/test_plan_checkout.py` and the PostgreSQL races
  `tests/test_plan_checkout_postgres.py` (two concurrent plan checkouts:
  one provider call; a row lock held past the lock timeout: 409, nothing
  written).

## [0.29.0] — 2026-12-17

### Breaking — reference payments are off by default

- `BILLING_REFERENCE_PAYMENTS` defaults to `False`: every `payments/...`
  route (create, lists, options, quote, scope, detail and refresh, refund,
  provider callbacks, the mock driver) is not mounted and
  `get_billing_beat_schedule()` leaves out `billing-poll-payments`. A host
  that takes reference payments adds one line:
  `STAPEL_BILLING["BILLING_REFERENCE_PAYMENTS"] = True` (and passes
  `reference_payments=True` to `get_billing_beat_schedule()` when it builds
  the schedule in its settings module). A host that configures `MERCHANTS`,
  `MERCHANT_RESOLVER`, `REFERENCE_TYPES` or `REFERENCE_PROVIDERS` without it
  gets the system check error `stapel_billing.E110`, which fails
  `manage.py check` and the `manage.py` commands that run checks
  (`migrate`, `runserver`). System checks do not run when gunicorn, uvicorn
  or a celery worker starts a process: there the same condition is one
  ERROR log line (`stapel_billing.E110: …`) from `AppConfig.ready()`, and
  the process starts.

### Upgrade notes

- Run `manage.py check --database default` in the deploy, or read the
  ERROR log line above: a deploy that only starts gunicorn or celery sees
  no check result.
- A host that runs `manage.py migrate --skip-checks` does not see `E110`,
  `E112`, `W109` or the database checks `W110` / `W111` from it. Run
  `manage.py check --database default` separately.
- A beat schedule built in the settings module with
  `get_billing_beat_schedule()` leaves `billing-poll-payments` out: inside
  a settings module Django is not configured yet, so the axis reads its
  default (off) even when the same settings turn it on. Pass
  `reference_payments=True` explicitly.
- `E112` and `W109` read `settings.CELERY_BEAT_SCHEDULE` only. A host whose
  schedule lives in the database (django-celery-beat's
  `DatabaseScheduler`, periodic tasks edited in the admin) or in its own
  cron gets neither: check there that `stapel_billing.tasks.poll_payments`
  runs every minute while reference payments are on.
- While 0.28.0 workers still run (a rolling deploy, or a rollback after
  `0014` was applied) they do not know `poll_gave_up_at`: a 0.28.0 poll
  expires an intent flagged `resubmit_rejected` at its bound
  (`provider_unconfirmed`, `payment.failed`) although its provider object
  may exist, stops tail rows and refunds (the next 0.29 run picks them up,
  see "Polling never stops silently"), and does not record a refund's first
  send. Keep the window short, and look at payments flagged
  `resubmit_rejected` that ended `expired` in it: a provider object that
  turns up later still raises `late_submit` / `late_success`.
- After `migrate` applies `0016_payment_reference_claim` and the new code
  serves, run `manage.py billing_backfill_reference_claims` (dry-run
  first; it can run again at any time). Payments that were open before
  the upgrade hold no claim until it runs, so a second payer could still
  start a payment for their references. Payments a 0.28.x pod writes
  during a rolling deploy hold none either: run it once more after the
  last old pod is gone. It prints contested pairs (an open payment whose
  reference another payment holds) one per line and keeps them nowhere
  else: save the output, a person reconciles each pair. A payment it
  reports `busy` was left as it was; run the command again.
- `409 reference_not_payable` now comes in two shapes of `params`: the
  host's quote refused an item (`params.items`, as before), or another
  payment holds the reference (`params.reason` `payment_in_progress` or
  `paid`, `params.reference_type`, `params.reference_key`). A client must
  understand both and tell `payment_in_progress` (wait, or go back to the
  open payment) from `paid` (nothing to pay).
- `record_refund_outcome`, `record_payment_outcome` and
  `attach_provider_object` act on a person's word: billing measures
  nothing for the first two and only the object named by the person for
  the third. Give them to the people who check the provider, and keep
  the `actor` / `note` they write: those rows are the only record of why
  money was taken as not paid. `close_stuck_payment` and
  `close_stuck_refund` measure first and close only on the provider's own
  answer.

### Added — route off-switch axes

- Five route axes in `STAPEL_BILLING` (booleans, never read from the
  environment): `BILLING_CREDITS` (`wallet`, `wallet/transactions`; on),
  `BILLING_CREDIT_PURCHASES` (`checkout`, `checkout/simulate`; on),
  `BILLING_STRIPE_WEBHOOK` (`webhooks/stripe`; on), `BILLING_INTERNAL_API`
  (`internal/debit`; on), `BILLING_REFERENCE_PAYMENTS` (above; off). A block
  whose axis is off answers 404 and is absent from the OpenAPI schema.
  `products`, `portal`, `subscription`, `subscription/cancel` and
  `error-keys/` are always on.
- Per-block URL factories `get_*_urls(enabled=None)` in
  `stapel_billing.urls` for hosts that assemble their own URLconf, and the
  flag tuples they are gated by (`CREDITS_FLAGS`, …).
- `GET v1/capabilities` (public, unauthenticated):
  `{"credits": {"wallet", "purchases"}, "webhooks": {"stripe"},
  "internal_api", "reference_payments", "mock_driver"}`, every key always
  present. `mock_driver` is true while reference payments are on in the
  prototype posture stage.
- `get_billing_beat_schedule(*, reference_payments=None)`; `None` reads the
  axis once Django settings are ready, the axis default (off) inside a
  settings module.
- System checks `E110` (above), `E111` (`BILLING_CREDIT_PURCHASES` on with
  `BILLING_CREDITS` off), `E112` (axis on, a beat schedule without
  `poll_payments`), `W109` (the beat schedule polls with the axis off), `W110`
  (database check: open reference payments or pending refunds with the axis
  off).

### Added — a review ends with a fact; a person can end it

- `payment.review_cleared` on every path that clears a payment's review
  slot: `cleared_reason`, `cleared_by` (`measurement` — a fetch through the
  desk ended `desk_unreachable` or `desk_changed`; `desk_matched`;
  `operator`), and `actor` / `note` for the operator path.
- `payments.resolve_review(payment, *, actor, note="")`: clears the flag and
  the evidence markers the payment and its pending refunds owe it by, writes
  a `review_resolved` history row (source `operator`) with who and why,
  emits the fact; moves no money, changes no status;
  `payments.ReviewNotOpen` when nothing is in review. Episodes restart at
  the resolution: a later contradicting measurement raises its reason and
  `payment.needs_review` again.
- `funds_captured` (boolean, `payments.funds_captured`) on the payment
  resource and on every reference-payment fact: the provider was measured
  taking the money (`status` `succeeded`), also while in review — the
  reference is occupied by money. Documented per review reason in
  MODULE.md and the `payment.needs_review` schema.
- `resolution` on `payment.needs_review` (`payments.REVIEW_RESOLUTION`):
  `automatic` (`desk_changed`) or `manual` (every other reason).
- `PaymentStatusChange.actor` / `.note` (migration `0013`, expand-only,
  database default `''`).

### Fixed — polling never stops silently

A payment or refund that billing stops measuring no longer stays as it was
last read without anyone being told. It closes only on a final measured "not
paid"; without one it keeps its state and goes to review.

- At the give-up horizon (`PAYMENT_POLL_GIVE_UP_SECONDS`) a payment with a
  provider object (open, a late row, a final row's callback-scheduled
  re-measurement) enters a slow tail instead of leaving the poll set:
  asked every `PAYMENT_POLL_TAIL_INTERVAL_SECONDS` (default 21600) for
  `PAYMENT_POLL_TAIL_SECONDS` (default 2592000) after it entered
  (`Payment.poll_tail_at`). Tail rows are a third population of every poll
  run, asked after every live payment and live refund, at most
  `PAYMENT_POLL_TAIL_BATCH` (default 20) per run. A final unpaid answer in
  the tail fails the payment as usual (`payment.failed`); a success applies
  by the usual rules (`payment.completed`, or `late_success` on a late row).
  `desk_unreachable` is still raised at the horizon; a measurement through
  the restored desk in the tail clears it and applies its result.
- No final answer by the end of the tail (the provider kept answering
  non-final, or could not be asked: provider down, resolver raising, desk
  away): the row keeps its state, records `Payment.poll_gave_up_at` and is
  flagged with the new review reason `poll_gave_up` (`resolution: manual`,
  one `payment.needs_review` per episode). It clears on a measurement that
  finds the object final (`payment.review_cleared`, `cleared_by:
  measurement`, history `poll_measured`) or by `resolve_review`.
- An open payment with a provider object that an older release stopped
  polling (no schedule, no stop evidence) is taken into the tail, also one
  that had already entered it (a 0.28.0 worker clears the schedule of a
  tail row during a rolling deploy or after a rollback, and leaves
  `poll_tail_at`). Past the end of its tail such a row is given up at once
  when the answer is still not final (`poll_gave_up`), instead of staying
  unpolled and unflagged. A payment whose `poll_gave_up` a person resolved
  stays out of the poll.
- Refunds: `PaymentRefund.next_check_at` schedules every look after the
  first (a refund with none, such as one written by 0.28.0, is polled by its
  age as before). Past the horizon a pending refund enters the same tail
  (flagging `desk_unreachable` on its payment when it carries desk evidence,
  as before); at its end, or when its create stayed unanswered past the
  provider's idempotence window, it stays pending, records
  `PaymentRefund.poll_gave_up_at` and flags its payment `poll_gave_up`,
  owed by that refund until it is measured final. `last_error =
  "poll_stopped"` is no longer written. A pending refund that carries it
  from an older release is still not polled; the poll records its stop
  (`poll_gave_up_at`) and flags its payment `poll_gave_up`, and the new
  database check `stapel_billing.W111` counts such refunds (axis on or
  off) until they are final.
- A re-submit of a lost create that the provider rejects (a payment intent
  whose earlier submit went unanswered; a pending refund re-sent by the
  polling job or a replay) no longer marks the row failed: the provider may
  hold the object the first submit made and nothing billing holds can fetch
  it by its key. The row stays open and is not re-sent or expired, records
  `poll_gave_up_at` and is flagged `resubmit_rejected` (`resolution:
  manual`); a payment's clears when its provider object turns up (a
  callback naming the payment id), a refund's by `resolve_review`. The first
  submit's rejection still fails the row.
- `REVIEW_PRECEDENCE`: `… status_after_success, desk_unreachable,
  poll_gave_up, resubmit_rejected, late_success, late_submit, desk_changed`.
- Migration `0014_poll_tail`: four nullable columns, expand-only. During a
  rolling deploy a 0.28.0 worker still stops a row at its horizon (the next
  0.29 run takes an open one into the tail) and expires an intent whose
  re-submit was rejected.
- The poll report gains `tail_due` and `tail_checked`.

### Fixed — a raising merchant resolver answers "unavailable" to callers

- `MERCHANT_RESOLVER` raising on a caller's path no longer escapes as an
  unhandled error (HTTP 500): `quote_items` / `create_payment` (and
  `POST payments/quote`, `POST payments`) answer 503 `quote_unavailable`;
  a payer's replay of an unanswered payment and `refund_payment` (both of
  its desk checks; `POST payments/{id}/refund`) answer 502
  `payment_provider_unavailable`; `refresh_payment` / `refresh_refund`
  raise `payments.MerchantResolverFailed`, a `ProviderUnavailable`
  (`GET payments/{id}?refresh=true` returns the stored answer);
  `GET payments/options` answers `available: false`,
  `reason: "resolver_unavailable"`. Nothing is written; one ERROR log line
  names the scope. The poll and the provider callbacks keep treating a
  raise as a transient error of that row (unchanged).

### Added — a person closes a stuck payment

- `payments.close_stuck_payment(payment, *, actor, note="")`: measures the
  provider object first and closes the open row only on a final "not paid"
  answer (`failed` / `cancelled` / `expired`), writing a history row
  `operator_closed` (source `operator`, `actor`, `note`). Anything else
  closes nothing and raises `payments.PaymentNotClosable` (`reason`:
  `not_open`, `no_provider_object`, `unmeasured`, `not_final`, `paid`).
  Works in every posture. `payments.RESUBMIT_WINDOW` and
  `payments.OPERATOR_CLOSED` join `__all__`.
- `payments.close_stuck_refund(refund, *, actor, note="")`, the same rule
  for a pending refund: its provider refund object is measured first
  (`fetch_refund` through the payment's desk) and the refund closes only on
  a final "not refunded" answer (`failed` / `canceled` / `rejected`), with
  `payment.refund_failed`, its amount refundable again, and a history row on
  the payment `refund_operator_closed` (source `operator`, `actor`,
  `note`). Otherwise `payments.RefundNotClosable` (a `PaymentNotClosable`;
  `reason`: `not_open`, `no_provider_object`, `unmeasured`, `not_final`,
  `refunded` — a paid-out answer is applied as such).

### Added — a person records "not paid" where nothing can be measured

- A pending refund without a provider object that billing stopped
  measuring (a rejected re-send, the idempotence window passed, or
  `poll_stopped` from an older release) had no close path:
  `close_stuck_refund` refuses it (`no_provider_object`), and its amount
  stayed reserved forever. `payments.record_refund_outcome(refund, *,
  actor, note="", outcome)` records, asking nobody, that it paid nothing
  out: `outcome` is `failed` only (`payment.refund_failed`, the amount
  refundable again). A payout is never recorded without its provider
  object (`ValueError`); only a measurement books it.
- An intent whose re-submit was rejected (`created`, no provider object,
  `resubmit_rejected`) is neither re-sent nor expired and
  `close_stuck_payment` refuses it; with the reference claim it refused
  every other payer of its reference until its provider object turned up.
  `payments.record_payment_outcome(payment, *, actor, note="", outcome)`
  records it unpaid (`failed` / `cancelled` only; `succeeded` is a
  `ValueError` — money that moved has a provider object to measure): the
  payment ends with `payment.failed` (`status_reason`
  `recorded_by_operator`) and releases its claim, so the next payer goes
  through.
- Such an intent whose provider does hold an object (the first submit's
  answer was lost) kept its reference until a callback named it.
  `payments.attach_provider_object(payment, *, provider_ref, actor,
  note="")` measures the object the person found (`fetch_payment` through
  the payment's desk) and ties it only when it names the payment and holds
  its amount and currency; it is applied as `refresh_payment` applies a
  measurement (an unpaid final frees the reference, `succeeded` completes
  the payment, an open one is polled), the `resubmit_rejected` /
  `poll_gave_up` clears with `cleared_by: operator`, and a history row
  `operator_attached` plus a journal row `operator_attach` (with the
  `provider_ref`) record it. Refused (`PaymentNotClosable`) as `not_open`,
  `has_provider_object`, `unmeasured`, `foreign_object` or
  `amount_mismatch`. `attach_provider_object` and `OPERATOR_ATTACHED` join
  `payments.__all__`; `apply_snapshot` takes an `operator` keyword for it.
- Both records clear the review the object owed with `cleared_by: operator` (actor
  and note) and write a history row (`refund_operator_recorded` /
  `operator_recorded`, source `operator`, `actor`, `note`). Both refuse
  (`RefundNotClosable` / `PaymentNotClosable`) as `not_open`,
  `has_provider_object` (use `close_stuck_refund` / `close_stuck_payment`)
  or `not_stopped`. `record_refund_outcome`, `record_payment_outcome`,
  `REFUND_OPERATOR_RECORDED`, `OPERATOR_RECORDED`,
  `REFUND_RECORDED_OUTCOMES` and `PAYMENT_RECORDED_OUTCOMES` join
  `payments.__all__`.
- `W111`'s hint names the call for each refund it counts:
  `close_stuck_refund` for one with a provider object,
  `record_refund_outcome(outcome='failed')` for one without that paid
  nothing out (it named `close_stuck_refund` for both, which cannot close
  the second).

### Fixed — a refund's first send is recorded

- `PaymentRefund.submitted` (migration `0015_refund_submitted`, one
  nullable column, expand-only): `False` when the row is written, `True`
  from just before its first provider call. The rejection of a refund's
  first send fails it (`payment.refund_failed`, the amount refundable
  again), whichever path sends it — the request itself, a payer's replay or
  the polling job. Before, a refund row that `refund_payment` wrote and then
  could not send (the merchant resolver raising on its second desk check)
  was flagged `resubmit_rejected` when the provider refused its first send,
  and its amount stayed reserved. A rejected re-send of a refund that was
  sent stays `resubmit_rejected`.
- A refund never sent is sent past the provider's idempotence window too
  (there is no earlier send for the provider to remember); one that was sent
  is still left to a person there.
- A row written by 0.28.0 (`submitted` NULL) is taken as sent. During a
  rolling deploy a 0.28.0 worker that sends a row this release wrote does
  not record the send; if a later re-send is rejected, the refund fails.

### Fixed — two payers can no longer pay one reference at once

- A reference whose type does not allow repeat payments is claimed by the
  payment that pays it: `PaymentReferenceClaim` (unique per
  `(reference_type, reference_key)`), inserted in the transaction that
  inserts the payment. A second payment for it — another payer, or the same
  payer with a new key — is refused with `409 reference_not_payable`,
  `params.reason` `payment_in_progress` (the holder is open) or `paid`
  (succeeded, not refunded in full), plus `reference_type` /
  `reference_key`; nothing is written and the provider is not asked. Before,
  both payments were created and the second success only raised
  `repeat_reference_payment` after the money moved.
- The claim is released when its payment ends `failed` / `cancelled` /
  `expired` or is refunded in full — in full meaning the sum the provider
  actually took (`provider_amount_minor` when it measured one, so an
  overpayment keeps the reference until it is back too; a partial refund
  keeps it). A claim whose holder ended without releasing it is collected
  under the holder's row lock by the next payment that needs the
  reference, which then retries its INSERT once.
- A paid reference stays paid whoever holds the claim: a reference with
  any succeeded payment not refunded in full is refused as `paid`, also
  when no claim exists (a payment from before the upgrade) or an ended
  payment holds a stale one.
- A late success (a payment that ended unpaid and then turned out paid)
  takes its reference back under its row lock. Before, it left the
  reference free and a second payer could pay it again. A reference
  another live or paid payment took meanwhile stays with that payment; the
  late success is flagged `late_success` and the other payment
  `repeat_reference_payment` when it succeeds.
- A late success and a create claiming the same references no longer
  deadlock into a 500. The late success holds the row locks of every
  payment on its references; a create that already claimed one of them
  (not committed yet) can wait for one of those rows while the late
  success waits for its claim. The late success now waits at most
  `PAYMENT_CLAIM_LOCK_TIMEOUT_MS` (Postgres `lock_timeout`, 200 ms by
  default) per reference, then leaves the reference to the create (logged
  as an error) and is booked `succeeded` and flagged `late_success` anyway;
  the create is flagged `repeat_reference_payment` if it succeeds. A
  create Postgres picks as the deadlock victim retries that claim once,
  then answers `409 reference_not_payable` `payment_in_progress`.
- A transaction that loses a lock wait (a deadlock victim, or past a lock
  timeout) rolls back whole and runs once more; a second loss is
  `payments.PaymentBusy`, nothing written. A provider callback answers it
  with 503 (the provider redelivers), so do the prototype mock routes
  (`payments/{id}/mock` with `outcome: "busy"`, and the mock checkout
  page), the poll counts the row
  `unavailable` and asks again later, a create whose provider answer
  cannot be tied returns the intent as it stands (the next resume ties the
  same object), a refund whose answer cannot be applied stays pending and
  is measured again. `record_payment_outcome` / `record_refund_outcome`
  retry the same way and raise `PaymentBusy` on a second loss; the other
  operator calls raise it from the measured answer they apply.
- `manage.py billing_backfill_reference_claims [--dry-run]` claims the
  references of open payments written before the upgrade, oldest first;
  a reference already claimed by another payment is reported
  (`contested`) and left. Paid and ended payments are not claimed (see
  above). A payment whose claim waits past the lock timeout is reported
  `busy` and left. Idempotent.
- The same payer's replay with the same idempotency key still answers with
  the same payment. Types with `allow_repeat_payments: true` are not claimed.
- Migration `0016_payment_reference_claim`: one new table, nothing else
  changes; a 0.28.x pod keeps inserting payments (without claims) after it.

### Changed

- `W108` (reference types without a scheduled poll) is retired: `E110` and
  `E112` cover both of its cases.
- The published contract is emitted with every axis on; against 0.28.0 it adds
  one operation (`billing_api_v1_capabilities_retrieve`) and three component
  schemas. `llms.txt` budget 8850 → 9050.
- `stapel-core>=0.101.0` (`stapel_core.django.surface`); CI installs
  `stapel-tools>=0.91.0`.

## [0.28.0] — 2026-12-12

Needs a minor version: `create_payment`, `refund_payment`, `refresh_payment`,
`refresh_refund`, `handle_callback` and a capture reached through
`apply_snapshot` now refuse to run inside a caller's transaction, an
unanswered payment ends as `expired` instead of staying `created`, a payment
whose desk was replaced is not sent to the provider until the desk matches,
`payment.needs_review` is emitted once per distinct reason (it was once per
payment) and `review_reason` shows the highest-ranking reason, and `Payment`
gains columns (migration `0012`, expand-only). Additive on the wire: two keys
on the payment resource and on the reference-payment facts, and three
`review_reason` values (`desk_changed`, `desk_unreachable`, `late_submit`).

### Added — who was paid, through which desk, frozen at creation

- `Payment.recipient_name` and `Payment.desk_ref`, copied from the resolved
  merchant when the payment is written and never changed after: not by a
  replay of the same key (`desk_ref` is not part of the request
  fingerprint, so a replay after a configuration change returns the original
  payment and snapshot), a re-fetch, a callback or a refund. `save()` and the
  manager's `update()` / `bulk_update()` / `bulk_create(update_conflicts=True)`
  refuse to change them (`models.FrozenFieldError`); raw SQL and
  `save(force_update=True)` on a hand-built instance are not prevented.
- `Merchant.desk_ref` (optional; also the `desk_ref` key of a `MERCHANTS`
  entry or of a mapping returned by `MERCHANT_RESOLVER`): the host's opaque
  id of the cash desk, a string of at most 64 characters, never the secret
  and never containing it or contained in it (from 8 characters,
  `merchants.SECRET_OVERLAP_MIN_LENGTH`). A bad value is
  `merchants.InvalidMerchant` (a `ValueError`), and `E109` for a `MERCHANTS`
  entry; a resolver answer with a bad value is treated as no merchant
  (payments unavailable, callback 503), logged without the value.
- The desk is checked before every provider call on an existing payment
  (re-submit, re-fetch, capture, refund, refund re-fetch). A payment that
  recorded a desk differs from a live merchant that names another desk, no
  desk, or is missing; a payment that recorded none is not compared on the
  desk. An unanswered payment is also compared on provider, account and
  test flag. While they differ no
  call is made with the other credentials: the payment stays in the polling
  set with `last_error = "desk_changed"` (an informational marker; the
  evidence is the new `Payment.desk_changed_at`, kept until the payment is
  measured through its desk), provider callbacks are answered 503 so they
  are retried, and `refund_payment` is refused (409 `payments_unavailable`,
  reason `desk_changed`). The row keeps its normal backoff and horizons.
  Every poll run compares up to ten times `PAYMENT_POLL_BATCH` rows waiting
  on a desk (no provider call, not counted in the batch) besides the
  batch of rows that ask the provider, so neither population starves the
  other; each poll run logs one line with how many rows wait. When the desks match again inside the horizon,
  processing resumes by itself (at once for a payer's replay or
  `?refresh=true`). A mismatch episode that lasts longer than the new
  `PAYMENT_DESK_CHANGE_GRACE_SECONDS` (default 3600) also raises
  `needs_review` / `desk_changed`, for information, with at most one
  `payment.needs_review` per payment per 24 h; the flag clears itself on the
  match (history row `desk_matched`) unless a higher reason took the slot.
  A row in a final state is not touched by a refresh; a provider callback
  for it during a mismatch is answered 503 and schedules one
  re-measurement once the desk matches (no flag, no fact), so a reversal
  reported meanwhile is still recorded.
- Desk evidence is one field per object: `Payment.desk_changed_at` and
  `PaymentRefund.desk_changed_at` (new) are set when a check, callback,
  replay or refresh meets a mismatch, and cleared only by a measurement
  through the desk (a provider answer applied to the payment, or for that
  refund; for an intent, a re-submit taken to the matching desk) — not by a
  match, not by a transient error.
- An object carrying that evidence when its polling stops raises
  `needs_review` / `desk_unreachable` (the provider may hold money: check it
  in the provider's cabinet for the snapshot's desk): an open or late
  payment at its give-up (also when the desk came back but no fetch through
  it answered), an intent that expires after a mismatch held back a
  re-submit and none was sent since (a mismatch met only at the bound
  counts as evidence on the callback path alone; poll and refresh check the
  bound before the desk), a final row's scheduled re-measurement
  at its horizon, and a refund that stops (give-up, or create unanswered
  past its window; flag on the payment). The flag is owed by every object
  carrying evidence (the payment, its pending refunds); time does not clear
  it, a measurement through the desk that leaves no owner does (history row
  `desk_measured`), and the result applies as usual. Each episode raises
  its own fact. No usable merchant for a payment that recorded its desk is
  the same condition as another desk; a resolver that raises is a transient
  error in the poll (the run goes on) and in callbacks (503); on a caller's
  path the exception propagates to the caller.
- `GET/POST payments` answers carry `recipient_name` and `desk_ref`
  (read-only, frozen at creation); `payments/options` and `payments/quote`
  keep the live `recipient_name`. `payment.completed`, `payment.failed`,
  `payment.needs_review`, `payment.refunded` and `payment.refund_failed`
  (reference shape) carry both, read from the payment row; the credit shape
  of `payment.refunded` is unchanged. No event schema version change.
- Migration `0012_payment_recipient_snapshot`: two columns,
  `blank=True, default=""`, with database default `''` so the previous
  release keeps inserting during a rolling deploy; existing rows read blank =
  not recorded; no backfill. Plus nullable `Payment.desk_changed_at`,
  `Payment.desk_notified_at` and `PaymentRefund.desk_changed_at`.
- An open payment whose provider object is not its own (`rejected`) was
  polled for ever by 0.27.1; it now stops at the give-up horizon (unflagged
  unless it carries desk evidence).
- Known limits (documented in MODULE.md): a host that names no `desk_ref`
  and swaps credentials under the same account id cannot be told apart; a
  retired desk's open payments end in `desk_unreachable` at their horizon;
  during a rolling deploy, workers still on 0.27.1 do not check the desk; a
  refund whose create answer was lost past its window keeps the payment
  flagged until the host clears the review; a pending refund stopped
  without desk evidence is not flagged (as in 0.27.1).
- Adapter contract made explicit in MODULE.md: provider `create_payment` and
  `refund_payment` must be idempotent on the supplied key for the re-submit
  window, and must not build a different request body from mutable
  `merchant.options` between submits of one intent.

### Changed — one review reason on the row, every reason in the history

- `payments.REVIEW_PRECEDENCE` ranks the review reasons: money
  contradictions (`amount_mismatch`, `currency_mismatch`,
  `recipient_mismatch`, `held_amount_mismatch`, `refund_amount_mismatch`,
  `repeat_reference_payment`, `status_after_success`) over
  `desk_unreachable` over `late_success` over `late_submit` over
  `desk_changed`; a reason billing does not know is never replaced. A new reason replaces
  `Payment.review_reason` only when it ranks higher (a late success for
  another amount shows `amount_mismatch`, not `late_success`); the history
  keeps every reason. `payment.needs_review` is emitted once per distinct
  reason, carrying that reason, where it used to be emitted only when the
  flag was first raised.

### Fixed — no lock is held while the provider creates a payment

- On a host with `ATOMIC_REQUESTS = True` the whole `POST payments` ran in one
  request transaction, provider call included: the payer's retry with the
  same idempotency key queued on the unique index for as long as the provider
  took to answer, and the payment row stayed invisible, so a provider
  callback that overtook the create's answer was acknowledged as `unmatched`.
  Every payment view that reaches the provider now opts out of
  `ATOMIC_REQUESTS`, and `create_payment`, `refund_payment`,
  `refresh_payment`, `refresh_refund`, `handle_callback` and a capture
  reached through `apply_snapshot` raise
  `payments.ProviderCallInTransaction` when called inside an open
  transaction (`poll_payments` once, before any row); its message names the remedy (`transaction.non_atomic_requests`
  or `ProviderCallViewMixin` on the view, or a call after the commit). Creation is three phases: the intent row (`created`, no
  `provider_ref`) commits first, the provider is asked with no transaction
  open (idempotence key = payment id, unchanged), and the answer is applied
  under that payment's row lock only.
- Concurrent creates with one key ask the provider once. Losers used to
  re-submit while the winner's call was in flight; now one caller at a time
  holds the intent's lease (`next_check_at`, `PAYMENT_POLL_FIRST_SECONDS`
  long, taken by a conditional UPDATE) and the others get `200` with the
  intent as it stands (`status: created`, `confirmation: null`).
- An intent the provider never answered no longer stays `created` for ever:
  `poll_payments` re-submits it with its key inside the provider's
  idempotence window and, past the bound (23 h, or
  `PAYMENT_POLL_GIVE_UP_SECONDS` if shorter), moves it to `expired` with
  reason `provider_unconfirmed` and emits `payment.failed`. The expiry is
  an intent's only end: a callback, poll, replay or refresh that meets it
  past the bound expires it (also during a desk mismatch or under review),
  and the poll finds it whatever its schedule; a payer's replay answers
  with the intent as it then stands (`expired`, or `created` while a
  submit's lease may still run, expired by the next poll). The expiry takes
  the intent's lease in the same UPDATE and no submit is claimed past the
  bound, so a submit in flight is never expired under it. A provider object that turns up later goes to review:
  `late_success` when paid, otherwise `late_submit`, and the row is polled
  until that object is final or for `PAYMENT_POLL_GIVE_UP_SECONDS` after it
  turned up, then stops with `last_error = "poll_stopped"`.
- The happy path's HTTP answers and facts are what 0.27.1 sent plus the two
  snapshot keys (`recipient_name`, `desk_ref`), pinned by
  `tests/test_payment_create_phases.py`.

## [0.27.1] — 2026-12-10

Patch: no API, schema, setting or migration change.

### Fixed — the lookup deadline now bounds a slow-fed answer

- The invoice payments lookup (`StripeProvider.fetch_invoice_payments`)
  promised to end within 10 s, but checked its deadline only after each
  8 KiB chunk, and each socket read waited up to 2 s afresh: a server
  sending one byte every 1.5 s kept a single lookup running for hours, and
  the same held for headers sent that way. A watchdog thread now shuts the
  connection's socket at the deadline, so once a connection is up the
  request, its headers and its body end at the 8-second deadline (within
  ~0.1 s) however slowly they are fed; the stalled read ends as a
  transient failure ("out of time") and the provider redelivers the event.
  Still bounded per 2-second socket wait only: opening a connection (TCP
  connect, proxy tunnel, TLS handshake). Not bounded: DNS resolution. The
  lookup's session mounts its own `HTTPAdapter` to do this; the 1 MiB cap,
  5-page cap, no redirects, no retries and the reject-all cookie policy are
  unchanged. Tested against a loopback server on stripe 8.0.0 and 11.x.

## [0.27.0] — 2026-12-10

Minor: `payment.refunded` now has two shapes, and a
subscriber written for reference payments receives the new one too: it must
skip a payload without `payment_id`. Otherwise additive: new optional fields
on `payment.completed`, one ledger metadata key (`paid_by`), a new handled
event (`invoice_payment.paid`), one setting
(`STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT`), no migration. `docs/llms.txt` is at
exactly its 8600-token budget: the next release that adds surface must trim
or raise the budget deliberately.

### Added — every paid plan invoice is a `payment.completed`

- `payment.completed` for a plan payment carries the provider's
  `billing_reason` (`subscription_create` for the checkout that opened the
  plan, `subscription_cycle`, `subscription_update`, `manual`, ...),
  `attempt_count` and `invoice_id`; the ledger row's metadata carries
  `billing_reason` and `attempt_count`.
- A paid invoice of a plan that bundles no credits wrote no row and emitted
  nothing. It now writes a `SUBSCRIPTION_BONUS` row with `credits_delta` 0,
  `amount_cents` and no lot, and emits `payment.completed` with its
  `transaction_id`. The checkout that opens such a plan does the same; its
  `subscription_create` invoice stays skipped, so the first payment is
  announced once. Lots, the balance cache and `reconcile_wallet_balances`
  are unchanged by the row; a zero-amount invoice records nothing.
- New handler for `invoice_payment.paid` (**hosts must subscribe their
  webhook endpoint to it**): the payment intent (or charge) and amount of
  each payment of an invoice are added to `paid_by` on that invoice's
  ledger rows — a renewal, or the checkout that opened the plan. On provider
  API versions from 2025-03-31 this event is the only place that says which
  payment paid which invoice; an invoice paid in parts gets one entry per
  payment. An event that arrives before the invoice's row is picked up from
  the stored event when the row is written. A plan checkout also records
  the session's `payment_intent` when it has one. `paid_by` is read only to
  attribute refund and dispute facts; the clawback does not read it.
- `PaymentProvider.fetch_invoice_payments(payment_intent=...)` (Stripe:
  `GET /v1/invoice_payments`, sent with API version `2025-03-31.basil`
  through its own `requests` session, so it works on every allowed stripe
  SDK (`>=8,<12`; tested on 8.0.0 and 11.6.1): one 8-second deadline
  checked before each page (at most 5) and after each streamed chunk
  (answer capped at 1 MiB), 2-second socket waits, so it ends within
  10 s; DNS resolution is not bounded; no retries, no `Retry-After`
  sleeps, no redirects, no cookies kept; skipped with a WARNING when the
  ledger's connection is already in a transaction. `StripeWebhookView`
  now opts out of `ATOMIC_REQUESTS` on every alias; new setting `STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT`
  (default `False`) opts into the SDK's client; mock: none; default: `NotImplementedError`),
  and an optional `prepare` step on a webhook handler that
  `apply_stored_event` runs before the handler's transaction.
- A transient lookup failure (connection, timeout, 3xx, 401, 409, 429, 5xx,
  an answer that is not a JSON object, the deadline spent) fails the
  delivery so it is redelivered; a refusal (other 4xx) logs one WARNING with
  the HTTP status and the event goes on unattributed.
- A refund records the charge id beside its payment intent in `paid_by`, so
  a dispute naming only the charge is attributed; `paid_by` is read again
  from stored events after the invoice's row commits.

### Added — `payment.refunded` for credit and plan payments

- `charge.refunded` emits `payment.refunded` once per provider refund (the
  step in the charge's cumulative `amount_refunded`, claimed under
  `ProviderGrant` scope `refund_fact`), inside the webhook transaction; a
  dispute closed lost emits it with `refund_kind: "dispute"`.
- Emitted only for money this library took: the charge or dispute matches
  a ledger row (payment intent, charge or invoice keys, or `paid_by`). When
  nothing matches, the provider is asked once, outside the transaction, for
  the invoice of the payment intent and the answer is recorded in `paid_by`
  (rows written before this version are found this way). A failed call
  fails the delivery so it is redelivered. A customer or subscription match
  alone is not enough — the provider account may sell other things.
  Otherwise, and for a zero refund, one WARNING line and no fact.
- Shape (no `payment_id`, no `amount_cents`): required `user_id`,
  `refund_amount_minor` (this refund), `currency`, `created_at`,
  `refund_id` (UUID stable per provider refund), `refund_kind`, `provider`,
  `simulated`; optional `full`, `refunded_minor`, `payment_amount_cents`,
  `transaction_id`, `package`, `plan`, `charge_id`, `payment_intent_id`,
  `invoice_id`, `provider_refund_id`, `dispute_id`, `reason`.
- `handle_charge_refunded` and `handle_dispute_closed` open their own
  transaction, like the other emitting handlers. The refund fact locks the
  wallet of the refunded payment's row (the module's one lock order:
  wallet, then its lots and debts); it never creates a wallet.

### For consumers

- `payment.refunded` has two shapes. Subscribers written for reference
  payments must skip a payload without `payment_id` (as the credit receipt
  subscriber skips reference payments on `payment.completed`). The schema
  still requires every reference field when `payment_id` is present, and
  the reference emitter is not changed: a test pins its payload's key set
  and amount values.
- `refund_amount_minor` (this refund) is now required at the top level and
  means the same in both shapes; count returned money with it.
  `amount_cents` (the payment total) is required only in the reference
  shape and refused in the credit shape, whose payment total is
  `payment_amount_cents`.
- `payment.completed`, and the `payment_completed` signal (with
  `credits=0`), now also fire for every paid invoice of a plan that bundles
  no credits, `subscription_update` invoices included. Hosts whose
  subscribers report conversions or revenue will start seeing these
  payments, and the bundled receipt subscriber sends
  `billing.payment_succeeded` for them.

### Known, not changed

- An invoice with `billing_reason: "subscription_update"` (a plan change
  invoiced at once) grants the plan's whole monthly bundle again;
  `tests/test_proration_invoice.py` pins today's behaviour.
- A refunded renewal on current provider API versions keeps its credits:
  the clawback still matches only the keys it always matched.

### Not handled

- A refund that later fails at the provider stays announced: the claim is
  the charge's cumulative `amount_refunded`, refund status is not checked,
  and there is no `charge.refund.updated` / `refund.*` handler.
- `full` on a dispute compares the disputed amount with the recorded
  payment, so a dispute after a partial refund reads `false`.

## [0.26.2] — 2026-12-02

Contract artifacts regenerated under stapel-core 0.100.0; floor raised.

## [0.26.1] — 2026-12-02

Patch: additive and opt-in, no migration, no consumer edit. A host that
sets nothing behaves exactly as on 0.26.0 (including `E104` for an
unconfigured Stripe). Why a patch and not a minor: pre-1.0 a minor is the
breaking release; everything here is a new optional setting value, a new
optional per-type flag, a non-abstract provider method with a refusing
default, defaulted dataclass fields and one new event — the release fixes
0.26.0's unfinished refund path and a boot refusal.

### Added — a host that sells no credits (`PAYMENT_PROVIDER = None`)

A host that uses billing only for reference payments could not boot:
`E104` refused the default Stripe provider without keys, and the only way
round it, `ALLOW_UNCONFIGURED_PAYMENT_PROVIDER`, fabricates checkout
sessions. An explicit `STAPEL_BILLING["PAYMENT_PROVIDER"] = None` now says
"no credit-purchase provider": `E104` does not apply, and `POST checkout`,
`POST checkout/simulate`, `GET portal`, `POST subscription/cancel` and
`POST webhooks/stripe` answer `501 error.501.credit_purchases_disabled`
(en/ru/es) before any provider is reached. `services.get_provider()` and
everything on it raise `CreditPurchasesDisabled` (a
`ProviderNotConfiguredError`); `billing_reconcile_subscriptions` exits with
a CommandError. Wallets, `GET subscription`, `GET products` and reference
payments work as usual. `PAYMENT_PROVIDER` stays `no_env`: no environment
variable can switch credits off.

### Fixed — pending refunds are finalised

A refund the provider answered `pending` stayed pending for ever: nothing
re-read it, and the provider's refund callback re-fetched the payment, not
the refund. Now:

- `PaymentProvider.fetch_refund(*, merchant, provider_ref) -> ProviderRefund`
  (non-abstract; `ReferencePaymentsUnsupported` by default),
  `ProviderRefund.payment_ref`, `CallbackVerdict.refund_ref`.
- A refund callback re-fetches the refund and applies that (never the
  body); the refund's payment must match.
- `poll_payments` re-measures pending refunds (back-off from the refund's
  age; a refund whose create answer was lost is re-sent with its key inside
  the idempotence window); past the give-up horizon it stops with an ERROR
  and `last_error = "poll_stopped"`. Its report gains `refunds_due`,
  `refunds_checked`, `refunds_changed`, `refunds_unavailable`.
- `payment.refunded` once per refund under the row locks, whichever path
  measured it first. A refund that ends refused or cancelled is recorded
  (`failed`, provider reason) and emits the new **`payment.refund_failed`**
  (`refund_id`, `refund_amount_minor`, `refunded_minor`, `refund_status`,
  `refund_reason`) — including a refusal at create, which used to be silent.
  A refund measured for another amount raises `needs_review`
  (`refund_amount_mismatch`).
- A refund refused for a scope without a merchant (`409
  payments_unavailable`) leaves no pending row: the provider was never
  asked, so the polling job must not send it later.
- The mock provider keeps refund objects: `merchant.options["refund_status"]
  = "pending"` and `payments.drive_mock_refund(refund, outcome,
  deliver=True)` exercise the whole path on a prototype stand.

### Added — single-only reference types

`REFERENCE_TYPES[type]["single_item_only"] = True` refuses the type inside a
multi-item payment (`400 error.400.payment_items_single_only`,
`data.reference_types`) at quote and create. For types whose consumers read
only the single-reference fact shape (top-level `reference_type` /
`reference_key`, present only when a payment pays for one reference): such
an item used to be paid and never settled. Default false; a boot check could
not see what a subscriber reads, so the refusal is at creation.

### Fixed — no existence oracle on `payments/{id}/refund`

A caller who cannot see a payment now gets 404 `payment_not_found` (as on
`GET payments/{id}`) instead of 403; 403 remains for a caller who can see it
and may not refund it.

### Not changed — `ALLOW_UNCONFIGURED_PAYMENT_PROVIDER`

Reviewed: it is an environment-readable `ALLOW_*` switch that fabricates
checkout sessions in any posture stage (`W104` says so). Gating it by the
prototype stage would change behaviour for current users of the switch
outside that stage (scaffolded developer env files, test settings), so it is
left as is in 0.26.x; a host without credits uses `PAYMENT_PROVIDER = None`.

## [0.26.0] — 2026-12-02

Minor: reference payments — one payment for N host-owned references, through a
per-scope merchant. New tables (migration `0011`, expand-only), new endpoints,
new events, a provider registry and the prototype `mock` provider. Nothing
changes for credit-package, plan or Stripe consumers: the Stripe provider, its
webhook and its journal are untouched. Real providers are separate adapter
distributions (`stapel-billing-<name>`); none ships in this package.

### Added — reference payments (`payments.py`)

- **`Payment` / `PaymentItem`** (+ `PaymentItemFacet`, `PaymentStatusChange`,
  `PaymentRefund`): statuses `created | pending | succeeded | failed |
  cancelled | expired`, `idempotency_key` unique per payer, items =
  `(reference_type, reference_key, amount_minor)`, a separate
  `settlement_status` (`pending | settled | needs_review`) written back by
  the reference owner (`payments.record_settlement`).
- **Server-side quotes.** `REFERENCE_TYPES[type]` names a `quote_function`
  (comm Function) or `quote_callable`; every item is priced at creation and
  the client's amount is never used. `expected_amount_minor` (the total the
  client showed) refuses a stale total with 409 `payment_amount_changed` and
  the fresh numbers.
- **State machine on measured provider objects only** (create answer,
  re-fetch after a callback, polling). Contradictions — success after
  failed/cancelled/expired, failure after success, a success for another
  amount/currency/merchant, a second success for an already paid reference,
  a held payment for another amount — raise `needs_review` with a machine
  reason and emit `payment.needs_review`, never applied silently.
- **Retry per checkpoint.** The row is written before the provider is
  called; the provider idempotence key is the payment id, so a client retry
  or the polling job resumes the same provider payment. Infrastructure
  failures leave the status untouched (`last_error`).
- **Events** `payment.completed` / `payment.failed` (now also for reference
  payments, with `payment_id` + `items`), `payment.needs_review`,
  `payment.refunded` — through the outbox, inside the transition's
  transaction, once per transition. A single-item payment also carries the
  top-level `reference_type` / `reference_key` other modules read.
  `payment.completed.transaction_id` is no longer required (absent for a
  reference payment). The credit receipt subscribers skip reference payments.
- **`PaymentProvider`** gains `create_payment`, `fetch_payment`,
  `capture_payment`, `refund_payment`, `verify_callback` (non-abstract; a
  provider without them raises `ReferencePaymentsUnsupported`).
- **`MockProvider`** (prototype posture stage only; check `E107`/`W107`),
  with a tester page at the confirmation URL and `POST
  payments/{id}/mock` (succeeded, failed, cancelled, expired, pending,
  late_success, amount_mismatch, succeeded_silently).
- **Provider registry** (`providers/registry.py`):
  `register_payment_provider(name, target)` from an adapter app's `ready()`;
  names resolve `REFERENCE_PROVIDERS` > registered adapters > built-ins
  (`mock`, `stripe`). Adapters bring their own settings namespace, checks and
  callback verification; `PaymentProvider.reference_payments` marks a
  provider that takes reference payments (`E109` / `provider_unsupported`
  otherwise). `HELD_PAYMENT_POLICY` (`capture` | `wait`) decides what happens
  to a payment the provider holds for capture.

### Deprecation notice — Stripe moves to its own distribution

The Stripe provider is now the registry's built-in `stripe`. It will move to
`stapel-billing-stripe` (this package keeps a re-export shim with a
`DeprecationWarning` for one minor; the `[stripe]` extra moves with it). See
MODULE.md, **Stripe: planned extraction**, for what the move touches.
- **Per-scope merchant**: `MERCHANT_RESOLVER(scope_key)` → `Merchant`
  (default reads `MERCHANTS`, secrets from the environment per call; never in
  the database, never in `repr`). Journal `PaymentProviderEvent` without
  payloads or secrets.
- **Polling** `tasks.poll_payments` (every minute in
  `get_billing_beat_schedule()`; `W108` when a beat host lacks it), bounded
  per run, with exponential backoff per payment.
- **HTTP**: `payments` (create / own list), `payments/options`,
  `payments/quote`, `payments/scope` (capability holders; filters and
  ordering), `payments/{id}` (`?refresh=true`), `payments/{id}/refund`,
  `payments/{id}/mock`, `payments/callbacks/{provider}`. 18 error keys
  (en/ru/es).
- GDPR: export lists the subject's payments; erasure replaces `payer_id`
  with the pseudonym and keeps the payment (`counts.payments`).

### Fixed before release (independent review)

- A provider object is adopted by a payment only from the create's own
  answer or when its metadata names that payment: a callback could otherwise
  bind an unrelated object visible at the same merchant account.
- `Payment.test` (and the facts' `test`) records the provider's measured
  test-mode flag, not only the merchant's configuration.
- Neither a client retry of a create nor a retry of a refund re-sends to the
  provider after its idempotence window (`RESUBMIT_WINDOW`): the provider no
  longer remembers the key, so a re-send could create a second payment or pay
  a refund out twice. A stale pending refund answers 502 and logs an error.
- Two payments for one reference succeeding at the same moment are
  serialised (row locks over every payment sharing a reference, in pk
  order): one completes, the other raises `repeat_reference_payment`. Both
  this and exactly-once emission under concurrent callback + poll + refresh
  are tested against PostgreSQL.

## [0.25.2] — 2026-11-27

Patch. No migration, no consumer edit.

- **`GET /subscription` no longer answers 500 to parallel first reads.** Two
  requests could both find no row and both insert the free-plan one; the
  loser hit `billing_subscription_user_id_key`. The view now uses
  `get_or_create`.

## [0.25.1] — 2026-11-20

Patch. No migration, no consumer edit. Requires stapel-core 0.99.2.

- **Contract profile 2:** `docs/schema.v2.json` beside the unchanged-profile
  `docs/schema.json`, for a native client generator.
- `errors.json` and `docs/errors.<lang>.md` regenerated under stapel-core 0.99
  (`error.429.rate_limit` text and params, `param_types`, core's
  `error.400.too_many_ids`); the committed-shape test accepts `param_types`.
- Gates: `tests/test_contract_profile2.py` on stapel-tools 0.84.0's
  `contract_gates` (profile 2 of the same surface, bound codes from
  `errors.json`, every example valid, no dead `@action` declaration).

## [0.25.0] — 2026-11-13

Minor: a new comm Function and a raised stapel-core floor. No migration.
Requires stapel-core 0.96.0.

### Added — `billing.credit`, the service-to-service grant

A peer that rewards a user (a referral bonus, a goodwill grant) can now put
credits on a wallet by name, over `services.credit()`, with the same posture as
`billing.debit`: no user-facing route, structural failures, and a REQUIRED
`idempotency_key` — a replay returns the first transaction and the balance it
left and never credits twice (a Postgres test races eight duplicates). `source`
is required (`grant` / `adjustment`), `expires_at` optional. A key already
spent on another amount, source or a debit answers `idempotency_conflict` and
moves nothing. Contract: `schemas/functions/billing.credit.json`.

### Security — a blank `STRICT_CHECKOUT_RECONCILIATION=` keeps the reconciliation on

With stapel-core 0.93.0 through 0.95.x, a boolean setting supplied as an empty
environment variable was read as False, so `STRICT_CHECKOUT_RECONCILIATION=`
(the blank line an env-file template leaves) switched the checkout
reconciliation off, and `LEGACY_IDEMPOTENCY_JSON_LOOKUP=` switched off the
pre-0.11.0 idempotency-key lookup. The floor moves to `stapel-core>=0.96.0`, where a
blank value is "unset" and the default applies; only `0` / `false` / `no` /
`off` turns either gate off. An unrecognised word keeps the default and fails
`manage.py check` with `stapel_core.conf.E004`.

**Check your deployment:** if the environment carries
`STRICT_CHECKOUT_RECONCILIATION` or `LEGACY_IDEMPOTENCY_JSON_LOOKUP` with an
empty value and ran with stapel-core 0.93.0 or newer, checkout sessions were
granted without reconciliation for that period.

## [0.24.1] — 2026-10-22

Patch. No migration. Pair with stapel-notifications 0.27.1 for the final-attempt copy
(an older notifications module renders the ordinary notice instead).

### Added — one more notice when the provider stops retrying

`invoice.payment_failed` with `next_payment_attempt: null` on automatic
collection (not the subscription's first invoice) now carries
`final_attempt: true` on `payment.failed`, and the bundled subscriber sends it
under its own send-once claim (`<invoice>:final`). A declined renewal is told
at most twice: on the first failure and on the last attempt, never once per
provider retry.

### Fixed — a charge that names its invoice is not told twice

`charge.failed` for a charge that names an invoice is skipped; the invoice's
own event tells the payer. Current API versions no longer put the invoice on a
charge, so a host selling subscriptions should leave `charge.failed` off its
endpoint (MODULE.md, "Declined payments").

### Changed — an unmatched refund says the credits stayed

A refund, dispute or credit note naming no grant of ours (for example a
renewal charge refunded on a current API version, where the charge names no
invoice) still claws nothing back; the WARNING now says the credits stay with
the customer. Tests cover both refund shapes on the current API.

## [0.24.0] — 2026-10-22

Minor: the portal endpoint answers 409 where it used to fabricate a link.
No migration.

### Fixed — renewals on current Stripe API versions granted nothing

From API version 2025-03-31 an invoice no longer carries a top-level
`subscription`; the id is at `parent.subscription_details.subscription`
and on each line at `parent.subscription_item_details.subscription`.
`handle_invoice_paid` read only the old field, so on an account using a
current API version every renewal invoice was acknowledged, marked
processed, and granted no credits. The new private resolver reads every
shape (top level, parent, lines); `invoice.payment_failed` attribution uses
it too. A paid subscription invoice that names no readable subscription, or
a subscription no local row holds, now logs an ERROR instead of returning
silently. Re-running a stored renewal through `handle_invoice_paid` stays
idempotent per invoice (`ProviderGrant`, scope `invoice`).

### Changed — `GET /portal` refuses instead of inventing a URL

An account with no provider customer used to get
`200 {"portal_url": "https://example.invalid/stripe-portal-not-configured"}`,
which a client followed to a dead page. It now gets
`409 error.409.no_billing_account` (remediation `verify`: offer the portal
only when `GET /subscription` says `is_paid`). `StripeProvider
.create_portal_session` raises `NoProviderCustomerError` for an empty
customer id, and turns Stripe's refusal (for example a live account whose
portal settings were never saved) into `ProviderNotConfiguredError`, which
the view answers with 502 instead of a 500.

## [0.23.0] — 2026-10-15

Minor: a merge no longer moves grant credits, and two webhook behaviours
change. No migration.

### Changed — grants stay with the account they were given to

`merge_wallets` (the `user.merged` consumer) expires the merged wallet's
unspent lots whose source is in the new `MERGE_FORFEIT_LOT_SOURCES` setting
(default `["grant"]`) instead of moving them, one EXPIRATION row each with
`metadata.merge_forfeit`. Moving them let anyone mint throwaway accounts and
fold their signup grants into one wallet. The survivor keeps its own grants;
purchases and subscription bundles move as before. `[]` restores the old
behaviour. The counts dict gains `forfeited`.

`hold_release` lots now carry the `granting_transaction` of the lot they came
back to, so credits a released reservation returned to a grant are forfeited
with it, and a refund of a grant reclaims them too.

### Fixed — a second partial refund took the first one's credits again

Stripe reports `amount_refunded` cumulatively. The refund clawback now takes
the proportion minus what earlier clawbacks of the same grant already
requested; a full refund or a dispute after a partial refund takes only the
rest.

### Added — `charge.dispute.closed`

`handle_dispute_closed`: a dispute closed as `won` restores what its clawback
took — the reclaimed credits come back as a lot with the grant's source and
expiry, the debt it opened is closed and what that debt already collected is
credited back. Idempotent per event and per clawback row. Any other outcome
changes nothing.

## [0.22.0] — 2026-10-01

### Changed — a user billing has not met yet is met, not "not found"

Measured on a client fleet (2026-09-28..30): guests upload before their
browser has ever called billing, so a peer's `billing.can_afford` asked about
accounts billing had no row for yet. Every answer was `user_not_found`; the
caller could only treat it as "affordable" and page — 20 guests, 40 faults,
10 pages, each about an account that existed, and a real provider outage
page lost among them for 28 hours.

- `billing.can_afford`, `billing.hold` and `billing.debit` accept an optional
  `identity` (`is_anonymous`, `auth_type`, `username`; nothing else — the
  schema refuses privilege keys). With it, a missing row is materialised
  through `stapel_core.django.users.ensure_shadow_user` — the same seam the
  JWT path uses: tombstone/deactivation-aware, gated on
  `JWT_CREATE_USERS_FROM_TOKEN`, race-safe — and the question is answered on
  the real wallet (a host's signup grant lands at that moment). A bare id
  never creates a row.
- `user_not_found` is retired. `user_unknown`: no row and no identity to
  create one from (or creation refused). `user_inactive`: deleted or
  deactivated at the issuer. `REASON_USER_NOT_FOUND` stays importable as an
  alias of `REASON_USER_UNKNOWN`.

### Fixed — a notification test that expired on 2026-09-28

`TestASubscriptionThatWillNotRenewIsAnnounced` carried a literal period end
of 2026-09-28; once it passed, a period that had already ended earned no
letter and two tests went red on unchanged code. The dates are relative to
the clock now.

## [0.21.3] — 2026-09-24

0.21.2 was tagged but never published: its CI failed on nine receipt tests
whose `payment.completed` fixture carried a literal `created_at` of
2026-09-16. The freshness gate (`NOTIFY_MAX_AGE_SECONDS`, seven days)
started refusing it on 2026-09-23, so the suite went red on an unchanged
tree. The fixture is now relative to the clock. Contents otherwise as 0.21.2.

## [0.21.2] — 2026-09-24

### Fixed — a subscription purchase now says how much it charged

The ledger row a paid plan writes (`subscription_bonus`, "Plan bonus" on
checkout and "Plan renewal" on `invoice.paid`) carried `amount_cents=None`.
The same type is also written by free signup grants and plan bundles, so a
reader looking for sales could not tell a paying subscriber from a new free
account: it either missed every subscription or counted every signup. The
row now records what the provider actually charged — `amount_total` of the
checkout session, `amount_paid` of the renewal invoice, falling back to the
catalogue price only when the provider did not say — and `payment.completed`
announces the same figure, so a coupon is no longer reported at full price.

## [0.21.1] — 2026-09-19

### Added — replaying a webhook the provider will never send again

A live `customer.subscription.updated` failed on every delivery with
`value too long for type character varying(16)` — the
`PendingSubscriptionPeriod.status` defect 0.20.1 widened. Stripe retried
for its ~3 days, backed off, and stopped. The column was widened the next
day, and **nothing re-delivered the event**: the stored
`StripeWebhookEvent` row was by then the only copy of a payload that had
never been applied, and this module had no way to run it. The host's
`webhook_unprocessed` invariant counted it, correctly, forever.

    manage.py billing_replay_webhook_events --unprocessed --dry-run
    manage.py billing_replay_webhook_events --unprocessed
    manage.py billing_replay_webhook_events --event evt_...

The replay's safety is that it is **not a second delivery path**. The
wrapping the webhook view used to carry inline — the lock on the
idempotency claim, the handler registry lookup, the stale mark, the
processed mark, one atomic block — moved into
`services.apply_stored_event`, and the view now calls it. A replay that
re-implemented that block is a copy, and the copy is the one that ends up
without the lock, or marking `processed_at` on a handler that raised.

So the guarantees hold under replay because they are the same objects:
the signature was verified when the row was written; grants are claimed
once through `ProviderGrant`, so a double replay of a paid checkout
credits the wallet once; and the 0.20.0 provider-time guard records a
payload older than the state it would overwrite as `ignored_stale`
instead of walking a live subscription backwards. An event that already
has `processed_at` is a no-op.

`--dry-run` lists what would run and runs no handler. It deliberately
does not execute-and-roll-back: a handler's reach is not only the
database, and a rehearsal that sends a letter is not a rehearsal.

Selecting nothing is refused rather than defaulted — "replay every event
ever received" is not something anyone means.

## [0.21.0] — 2026-09-19

### Fixed — the comp command could not comp a real customer

`billing_extend_subscription --user <id> --days 60 --reason "..."` on a
client host answered:

    CommandError: unknown plan 'starter'

`starter` is that deployment's plan. It is in its
`STAPEL_BILLING["PLANS"]`, it is on its subscriptions, and the gate
(`services.extend_subscription`, 0.20.0) asked `slug in Plan.values` —
the enum of the four plans **this library ships**. A host's ladder is
never in that enum, by design, so the check refused every real customer
of every such deployment. The whole comp feature was unusable there from
the day it shipped.

Plan membership is a CONFIGURATION question and now has exactly one
answer, `catalog.get_plan(slug)`, which reads the deployment's catalogue.
The refusal also names what IS configured (`unknown plan 'startr' —
STAPEL_BILLING['PLANS'] configures: free, starter, pro`), because an
operator who mistyped a slug should not have to go read a settings file.

Every other place that asked the enum, or asked the catalogue by hand,
was swept onto it: `entitlements._effective_plan_entry`,
`CheckoutRequestSerializer.validate`, `checks.E102`/`W105`,
`grant_plan_bundle`, `default_plan_bundle_entitlements`,
`handle_checkout_completed`, `handle_invoice_paid`,
`notifications.item_label` and the Stripe provider's plan checkout.

`Subscription.plan` and `CompPeriod.plan` take their `choices` from the
catalogue too (migration `0010`, no DDL — `choices` is form-level
metadata and the ORM never checked it on save, which is why host slugs
were stored happily while the Django admin refused to save the row it was
displaying). `Subscription.is_paid` compares against the field's default
rather than a hardcoded `free`.

The suite ran on nothing but enum plans, which is why none of this was
red: `tests/plans.py` puts a host-defined `starter` in the catalogue the
whole suite uses, and `test_gdpr_and_misc` now fails if that stops being
true.

### Added — an upgrade comp: a better plan for a while, with no provider write

Asked for by the product owner for a live customer: "raise her
subscription level until the end of her current period so she has more
credits" — without touching Stripe. Comp time could not do it. A comp
only mattered once the provider's period stopped entitling, so a comp
granted to a paying customer sat dormant for exactly as long as the
upgrade was supposed to last.

The rule is now: **the higher-ranked of the provider's plan and an open
comp window governs** (`services.effective_plan`). Rank is the plan's
POSITION in `STAPEL_BILLING["PLANS"]`, lowest tier first — not price, not
bundled credits, either of which ranks somebody's ladder upside down (an
invoiced enterprise plan is priced 0). A comp ABOVE the paid plan opens
immediately and governs until it closes; a comp at or below it keeps its
original meaning exactly, and still opens when the paid period does.

    manage.py billing_extend_subscription --subscription <stripe id> \
        --plan pro --until-period-end --grant-bundle --reason "<text>" --apply

`--until <ISO datetime>` and `--until-period-end` name the moment the
window closes (mutually exclusive with `--days`); "until the end of her
current period" is read off the subscription rather than counted in days.

`--grant-bundle` hands over the DIFFERENCE in bundled credits between the
two plans — `pro 2400 - starter 1080 = +1320 credits, expires
2026-10-16T08:46:37Z`, printed exactly like that by the dry run — as a
lot that expires with the window. It is flagged `comped` in the ledger
and excluded by `services.real_money()`, because credits nobody paid for
are not revenue. It is granted at most once while such a lot is live, so
neither a re-run nor `--stack` can double-grant.

Nothing is sent to the provider: no plan change, no proration, no charge.
`Subscription.plan` still mirrors what is being paid for, so a webhook
cannot erase or shorten the window and `billing_reconcile_subscriptions`
reports no drift (`plan` is not one of `RECONCILED_FIELDS`). When the
window closes, entitlement falls back to the paid plan with no action.
The grant emits `subscription.changed` from inside its transaction
(0.20.2's rule) carrying the EFFECTIVE plan plus `comped_until`, so
services holding cached entitlements drop them.

`governing_comp_period` replaces "the window ending furthest out" as the
one that governs: windows legitimately overlap now, and picking by end
date handed back the cheaper plan whenever a long cheap window outlived a
short expensive one.

## [0.20.2] — 2026-09-19

### Fixed — a reconciliation repair announced itself from outside its transaction

Observed on a client host during a real `billing_reconcile_subscriptions`
run. The sweep repaired a drifted subscription with three statements in
autocommit — `save()`, then the bundle stamp, then
`emit("subscription.changed")` — and stapel-core said so:

    emit('subscription.changed') called outside transaction.atomic():
    the outbox row commits detached from the mutation it describes

That is the one thing the transactional outbox exists to prevent. The
outbox row is only a promise about a mutation while the two commit or
roll back together; written from autocommit it is an independent fact, so
a crash one statement later leaves either a repair nobody was told about
or an announcement of a repair that was never made. The repair and its
announcement are now one `transaction.atomic()`. The provider read stays
outside it — a network call must not hold a row open.

### Fixed — the six webhook handlers now carry their own atomic block

Same defect, one level up, and the reason it could happen twice. Each
handler mutates and then emits, and every one of them was atomic only
because the webhook view happened to wrap it. A second caller that did
not know that reproduced the defect in one line once already (the
simulated purchase, 0.18.1) and the reconciliation sweep is the third
instance. `handle_checkout_completed`, `handle_invoice_paid`,
`handle_subscription_updated`, `handle_subscription_deleted`,
`handle_invoice_payment_failed` and `handle_charge_failed` are now
`@transaction.atomic` themselves, so no caller can take the guarantee
away; nesting inside the view's existing block is a free savepoint.

### Added — the suite is red on any emit outside a transaction

A rule with no gate is a rule that gets re-broken, and here the obvious
gate proves nothing: stapel-core's `EMIT_OUTSIDE_ATOMIC` guard only runs
with the outbox on, and pytest-django wraps every `django_db` test in
`transaction.atomic()`, so `in_atomic_block` is True inside a test
whatever the code under test does. `conftest.py` therefore measures
atomic **depth** against a baseline taken after fixture setup: an
`emit()` from library code is accepted only from a block the code under
test opened itself, and refused with core's own
`EmitOutsideAtomicError`. Eight tests fail on the pre-fix reconcile path.
`tests/test_emit_atomicity.py` asserts the gate is live, so it cannot rot
back into inertness unnoticed.

### Upstream ask — stapel-core has no public bus flush

The same run ended with the Kafka client's `Producer terminating with 1
message (464 bytes) still in queue`: the announcement may never have left
the process. The message is produced by the outbox's first-chance
dispatch after commit (`stapel_core/comm/actions.py:196` →
`stapel_core/django/outbox/relay.py:44` → `stapel_core/bus/__init__.py:27`),
inside the management command's own process, and a short-lived command
then exits before librdkafka drains its queue.

Nothing in this library can close that, and no management command in the
fleet can: `BusBackend` (`stapel_core/bus/base.py:12`) declares only
`publish` and `consume`, `KafkaBus` (`stapel_core/bus/backends/kafka.py:33`)
keeps its producer in `self._producer` with no `flush()`, no `close()`
and no `atexit` hook, and `get_bus()` (`stapel_core/bus/router.py:61`)
hands back the backend with nothing flushable on it. Asked upstream:
a `flush(timeout)` on `BusBackend` returning the number of messages still
undelivered, so a command can drain in a `finally` and say what it lost.
Reaching into `_producer` from here would be a private-attribute
workaround in every command in the fleet instead of one fix in core.

## [0.20.1] — 2026-09-19

### Fixed — the new Postgres job could not build its test database

0.20.0 was tagged and never published: the publish workflow waits for a
green CI run on the commit, and the `postgres` job that release ADDED was
red. Not the library — the job. The test harness skips migrations and
builds tables straight from the models, and `migrate --run-syncdb`
creates unmigrated apps BEFORE it applies migrations, so the unmigrated
`users` table's foreign key to `auth_group` pointed at a table that did
not exist yet. SQLite does not check a reference at creation time and had
never noticed.

When `STAPEL_TEST_DATABASE_URL` is set, the suite now runs the real
migration chain instead of skipping it — which is the better gate anyway:
it is the only place the `AlterField` that widens a provider column is
actually executed against a server that enforces the width.

The library code is identical to 0.20.0. Everything below still describes
this release.

## [0.20.0] — 2026-09-19

### Fixed — a paid subscription could be left inactive by out-of-order events

Measured on a client host. Stripe delivered `customer.subscription.created`
(object status `incomplete`, event `created` = T) **after**
`customer.subscription.updated` (status `active`, `created` = T+2). Both
event types share one handler, which wrote whatever the payload said in
**delivery** order — so the older `incomplete` landed on top of `active`,
the plan stopped entitling (`incomplete` is not a granting status), and a
paying customer was shown the paywall. Two of six provider-backed
subscriptions on that host were stuck that way, with every webhook
received, processed and green. Stripe does not promise event order, and
nothing here had ever said what to do when it did not.

Lifecycle state is now applied in **provider time**. `Subscription.
last_provider_event_at` records the provider clock of the newest event
already applied; an event older than that is acknowledged (a 500 would
make Stripe retry it for three days), recorded on the event log as
`ignored_stale`, logged, and not applied. On a tie — Stripe stamps whole
seconds — the more advanced status wins, per an explicit ordering
(`services.LIFECYCLE_RANK`): `incomplete` < `incomplete_expired` <
`trialing` < `active` < `past_due` < `unpaid` < `paused` < `cancelled`.
The lifecycle only ever runs in that direction.

Every webhook path that writes subscription or period state carries the
guard: `customer.subscription.created` / `.updated` / `.deleted`, the
checkout that creates the row (a stale checkout still grants the credits
it paid for — money is a separate fact — but does not resurrect the
status it saw), and the stash a period is parked in when its subscription
row does not exist yet. `invoice.paid`, `invoice.payment_failed` and
`charge.failed` are untouched: they grant or notify, and neither writes
lifecycle state. `services.reconcile_subscriptions` stamps the clock too,
so an event created before a repair and delivered after it can no longer
undo it.

### Fixed — a paying customer's subscription could never activate

`PendingSubscriptionPeriod.status` was `varchar(16)`. It stores the
provider's **raw** status word, and `incomplete_expired` is 18 characters:
on Postgres the INSERT raised `StringDataRightTruncation`, the webhook
answered 500, Stripe retried the same event for ~3 days, and every attempt
died the same way. The column was a copy of `Subscription.status`'s width
from before 0.13.0 widened *that* one to 32 for exactly this word; the
copy was missed.

Every column the provider fills is now a `models.ProviderStringField` —
255, the length Stripe documents its ids to — and that is the only place
the width is decided: `stripe_subscription_id`, `stripe_customer_id`
(both models), `stripe_event_id`, `ProviderGrant.external_id` (already
255, now declared), the raw `status` word and `StripeWebhookEvent.
event_type` (64 → 255; it has never truncated, but the provider adds
event types without asking).

Two mechanisms keep it closed. `tests/test_provider_string_widths.py`
introspects every model: a field whose name says provider-issued id, or
any `ProviderStringField`, must be ≥ 255, and the two columns that mirror
the status vocabulary must be at least as wide as its longest member —
derived from the enum and the translation table, not typed in. And the
webhook fixtures now use **real-length** ids (`tests/stripe_ids.py`:
`sub_` + 24 opaque characters, not `sub_1`) — six-character fakes are how
a column too narrow for a real id passed a whole suite. A `postgres` CI
job runs the lifecycle suites against a real server, because SQLite does
not enforce varchar length and never saw any of this.

### Added — comp periods: subscription time given, not sold

"Put them back on Pro for a month, on us" had no sanctioned shape, so it
was done by editing `Subscription.current_period_end` — a column that
mirrors the provider, which the next subscription webhook overwrites. The
gift disappeared days later, usually noticed by the customer first.

`CompPeriod` is its own row, honoured by `entitlements` while the
provider subscription is not entitling anything beyond the default plan,
and untouchable by any webhook. It records who granted it, when and why.
The window opens when the paid-for period closes, so comp days are added
to the customer's service rather than spent underneath a period they had
already paid for. A live paid plan always governs: comp time never
overrides what somebody is actually paying for.

    manage.py billing_extend_subscription --user <id> --days 60 --reason "..."
    manage.py billing_extend_subscription --user <id> --days 60 --reason "..." --apply

Dry run by default. `--subscription <stripe id>` selects by provider id
instead, `--plan` names the plan when the row is on the default one, and
a second grant while comp time is already running is an **error** unless
`--stack` is passed — two people each granting "a month" without knowing
about the other is how an account ends up comped forever. Stacked time
starts where the existing window ends. No Stripe write happens anywhere
in this path.

The same function backs an admin action on Subscription, gated by a new
`billing.extend_subscription` permission (the gate is WHO, never a
setting). Grant it in the same fixture as the rest of the operator's
permissions or the action is offered to nobody.

### Migration

`0009_provider_time_and_comp_periods` — expand-only, safe to apply while
serving: three added columns, two widened, one new table. The widenings
are binary-coercible on Postgres, so neither table is rewritten; they take
a brief ACCESS EXCLUSIVE lock, and `event_type` is the leading column of
the `(event_type, -received_at)` index, which Postgres rebuilds — the one
part worth timing on a large webhook log. A backfill seeds
`last_provider_event_at` from the newest processed lifecycle event per
provider subscription id, using the webhook log this module already keeps;
rows with no such event stay NULL, which means "accept the next event".

After deploying, the repair for a subscription left inactive by the
ordering defect is the command that already existed:

    manage.py billing_reconcile_subscriptions --dry-run
    manage.py billing_reconcile_subscriptions --subscription <stripe id>

## [0.19.0] — 2026-09-18

### Changed — the erasure protocol is core's; `erase_subject` stays ours

This module hand-wrote the data-owner side of the erasure protocol:
`gdpr.erasure.requested`, `gdpr.owner.probe` and the deprecated
`user.deleted`, plus the receipt id and the emit — sixty lines that nine
libraries carried verbatim. `apps.ready()` now declares the owner instead:

```python
register_gdpr_owner("billing", SUBJECT_TYPES, gdpr.erase_subject)
```

Core builds the same three handlers. The owner name (`billing`), the one
subject type it claims (`account`), the rows it touches and the receipt
payload — `owner`, `subject_type`, `subject_key`, `correlation_id`,
`receipt_id`, `counts` — are unchanged, receipt id included
(`billing:account:<key>:<correlation_id>`).

Why it matters beyond tidiness: a library that both registers a
`GDPRProvider` and hand-writes the protocol made core's provider bridge
stand down for the whole **app** rather than for the named **section** —
`gdpr.W012`. A named registration makes that question exact, and one
erasure leaves exactly one receipt per part. Two receipts assert the
deletion happened twice, which is a false legal record rather than a
duplicate log line.

`stapel_billing.gdpr.erase_subject` now takes `workspace_id` positionally
(it was keyword-only), because that is how core drives it:
`erase(subject_type, subject_key, workspace_id)`. Keyword callers are
unaffected. `stapel_billing.actions` no longer exports
`handle_erasure_requested`, `handle_owner_probe` or `handle_user_deleted`;
reach them through the `GdprOwner` the registration returns.

Floor moves to `stapel-core>=0.85.1`, the release whose provider bridge
yields to a registered owner.

All notable changes to stapel-billing are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.18.2] — 2026-09-17

Patch: delete this module's copies of `gdpr.section.erased` and
`gdpr.owner.alive`.

`stapel-core` owns both facts and has shipped schemas for them since 0.81.0.
These copies validated identically to core's — they differed only in prose —
so nothing was being refused here. They go because identical copies are how
divergent ones start: two sibling modules had already drifted theirs into
pinning `owner` to their own name, which rejects every other owner's receipt
inside the erasure's own transaction, rolling the erasure back while the
orchestrator counts a success.

Floor moves to `stapel-core>=0.81.0`, the release that ships the two schemas.

## [Unreleased]

## [0.28.0] — 2026-12-12

## [0.18.1] — 2026-09-17

### Fixed — the simulated purchase now commits its announcement with its grant

Caught by the stand within minutes of deploying 0.18.0:

    emit('payment.completed') called outside transaction.atomic():
    the outbox row commits detached from the mutation it describes.

The real path gets its atomic block from the webhook view.
`simulate_checkout_completed` called the handler directly and supplied none,
so the outbox row and the grant could commit independently — which is the one
guarantee the transactional outbox exists to give. A simulation that announces
a purchase it might not have made is not a simulation of the real path, which
is the entire claim this feature rests on.


## [0.18.0] — 2026-09-17

### Added — staff buy credits without a card, through the REAL post-payment path

Staff have to exercise the product the way a customer meets it, and "buy
credits" is the one step they could not take: it ends at a card. The usual
answer is a mock payment provider behind an environment flag, which this fleet
forbids — a deployment must not behave differently because of a setting, and
"is this one pretending?" is not a question a reader should have to ask of a
settings file.

So `services.simulate_checkout_completed()` simulates the **return** from the
processor, not the grant. Everything after that return is the code a real
purchase runs: the ownership check, the catalogue reconciliation, the
one-grant-per-session claim, `credit()`, the ledger row, the non-expiring lot,
and `payment.completed` with its notification. A shortcut that credited the
wallet would have exercised none of it, and the exercising is the point.

`POST /billing/api/v1/checkout/simulate` is the endpoint, gated on
`IsStaffUser` **in the view**. A hidden control is not a gate; a non-staff
request that posts the body anyway gets 403. The client names only the
PACKAGE — credits, price and currency come from the catalogue — so a forged
body cannot ask for a number.

### The mark is a flag, and `real_money()` is how you use it

`Transaction.metadata["simulated"]` is the column. The account belongs to a
real person, so nothing about the id can tell a simulated purchase from a paid
one; only the flag can. The same key rides on the emitted `payment.completed`,
because the consumers that must exclude it — revenue reporting, and above all
an ad-conversion reporter that would otherwise train a bidding algorithm on a
purchase that never happened — live in other services and see only the payload.

It is written on **every** purchase row, `False` included, and that is not
tidiness. `exclude(metadata__simulated=True)` over a JSONField also drops every
row where the key is ABSENT, so the obvious revenue query silently discards
real money. A test caught it; in production the only symptom would have been a
revenue number quietly too low. Use `services.real_money(queryset)`, which
handles both the flagged rows and the pre-0.18.0 ones that have no key.

### Changed — `grant_credits` is no longer declared operator-only

0.17.1 registered it with stapel-core so a Staff group fixture naming it would
be refused. The owner overruled that: staff means QA or above, and a staff
member should simply be able to get credits. The registration is gone; the
permission stays, because it is Django-native, shows in the admin log, and is
the audit trail we do want.


## [0.17.1] — 2026-09-17

### Fixed — `grant_credits` declares itself operator-only, beside the model that defines it

0.17.0 made "may grant" a separate permission. It did not stop anyone putting
that permission in a Staff **group** fixture — and the deployment that asked
for the split did exactly that on the same day, because a group fixture is
where permissions obviously go.

It is not. `stapel_core.django.jwt.utils._ensure_user_in_staff_group` enrols
every mirrored non-superuser `is_staff` account into the Staff group on every
JWT request, so the group is not a subset of staff, it *is* staff. The split
survived review and was undone by its own fixture; a view-only operator
granting credits on a live stand is what caught it.

`BillingConfig.ready()` now calls stapel-core's
`register_operator_only_permission("billing.grant_credits")`, next to the
`Wallet.Meta.permissions` that introduces the codename, so the declaration and
the definition are read together. stapel-core >= 0.76.0 then refuses a group
fixture that names it, saying which permission and why. The call is guarded:
on an older stapel-core there is simply no refusal, and the deployment must
keep `grant_credits` out of its group fixture by hand.


## [0.17.0] — 2026-09-17

### Added — "may look at wallets" and "may move credits" are finally two rights

Django only filters a custom admin action by permission when the action says
which permission it needs. The Grant-credits action said nothing, so it was
offered to anyone who could open the wallet changelist.

That is worse than it sounds, because it defeats the narrow permission set it
looks compatible with. A fleet audited on 2026-09-16 gave its non-superuser
operators exactly `view_wallet` and no `add`/`change`/`delete` — deliberately,
so that nobody could hand-edit a balance past the `readonly_fields` that exist
to stop precisely that. The same six view permissions silently carried the
right to create credits out of nothing, and there was no way to hand someone
the list without also handing them the money.

`Wallet.Meta.permissions` now declares `grant_credits`, the action declares
`permissions=["grant_credits"]`, and `WalletAdmin.has_grant_credits_permission`
is the gate Django calls to resolve it. Migration `0008` is options-only — no
schema change, the Permission row is created by Django's own post-migrate
signal, and it is safe to apply while serving.

**This NARROWS an existing deployment.** Before upgrading, add
`billing.grant_credits` to whatever grants your operators `view_wallet`, or
the action disappears for everyone except superusers — which is the state this
release exists to make impossible to arrive at by accident, so it fails in the
safe direction rather than the convenient one.

A trap worth naming, because it cost a test run here: the codename is the
literal `grant_credits`. `get_permission_codename("grant_credits", opts)`
builds `grant_credits_wallet`, which nothing grants, and a gate keyed on it
refuses everybody silently.


## [0.16.1] — 2026-09-16

### Fixed — the admin grant action told the truth about granting, not about not granting

0.15.0 made the action safe to resubmit: a hidden per-rendering token means
one form grants once. It did not make it SAY so. A resubmitted form
short-circuited on its idempotency key, moved nothing — and still reported
"Granted 7 credit(s) to 1 wallet(s)" and wrote a second `LogEntry` for a
change that never happened. Verified on a live stand: two submissions, one
transaction, two admin-log rows and two success messages.

Reporting a grant that did not happen is the same lie as granting twice,
told the other way round, and it is worse in the admin than anywhere else
because the admin log is what an audit reads. The action now compares the
returned transaction's age against the moment the submission started, says
"already granted by this form — nothing moved" with the unchanged balance,
and writes no log row for it.


## [0.16.0] — 2026-09-16

### Fixed — an old payment must not become a new letter

0.14.0's send-once claim silences a redelivery of a payment that was ALREADY
notified. Nothing taken before 0.14.0 has a claim row — the code that writes
them is the code that was missing — so to the claim table a replayed outbox
row from before the fix is indistinguishable from a payment that just
happened. Verified rather than assumed: a 21-day-old `payment.completed`
delivered to the 0.15.0 subscriber produced a receipt, today.

That is not a theoretical replay. The fleet this subscriber was written for
has six real charges in exactly that state, and its owner is writing to those
payers personally — a receipt dated three weeks after the charge would arrive
on top of that and read as a second charge, or as a system that has lost
track of time. Worse than the silence it replaces.

Freshness is now a property of the FACT, checked before the claim, so the
claim table goes on meaning "a letter was sent" and never "a letter was
considered". `STAPEL_BILLING["NOTIFY_MAX_AGE_SECONDS"]` is the window, seven
days by default: an outbox a week behind is an incident a human should be
deciding about, not a queue that should quietly start mailing. `0` switches
the gate off — the deliberate hatch for a host that HAS decided to backfill.

A fact carrying no timestamp is refused rather than sent. `created_at` is
required by this library's own emit schema, so its absence means a malformed
or hand-made payload, and "I cannot tell how old this is" must not resolve to
"mail it". Every refusal is logged at ERROR with its remedy — a gate that
prevents one silence by creating a quieter one has not helped.

`payment.failed` now carries `created_at` (required), stamped at webhook
reconciliation, because no single provider field means "when did this fail"
across both invoice and charge objects.

For `subscription.changed` the gate is the letter's own subject rather than a
clock window, and it is not configurable: "you keep full access until 28
September" posted in October is not a late notice but a false one, so a
period that has already ended sends nothing at whatever
`NOTIFY_MAX_AGE_SECONDS` says.


## [0.15.0] — 2026-09-16

### Added — a deployment's own people can finally use the product

Two affordances were missing and one existed but could not be found. Between
them they meant the same thing in practice: **staff could not test the product
without paying for it.**

**1. `manage.py billing_grant_credits` — a grant path that works from a
terminal.** Until now the only way to put credits on an account without taking
a payment was an admin action behind a browser session, so an operator on the
box, a deploy script or a support engineer over ssh had no way at all:

    manage.py billing_grant_credits --account <id|e-mail> --credits 100 \
        --reason "staff testing" --actor ops@example.com \
        --idempotency-key grant-2026-09-16-01

It refuses the three ways a manual grant goes silently wrong — an account
nothing matches (or an e-mail more than one account matches), a non-positive
amount, an empty reason or actor — with a non-zero exit, because an operator
who walks away believing a grant landed is worse off than one who was told it
did not. With `--idempotency-key` a repeat grants once and *says* it did
nothing; without one, two runs are two grants, because "give them another 100"
is a real instruction. `--dry-run` reports the balance it would change.

Both the command and the admin action now go through one new service,
`services.grant_credits()`, so a grant made from a browser and a grant made
from a terminal are the same ledger row: type `adjustment`, source
`adjustment`, never expiring, with the reason AND the actor on it.
`services.resolve_account()` is the shared id-or-e-mail lookup, raising
`AccountNotFoundError` / `AmbiguousAccountError` rather than returning `None`.

**2. Internal accounts are METERED, NOT CHARGED
(`STAPEL_BILLING["INTERNAL_ACCOUNT_POLICY"] = "meter_only"`).** A staff wallet
at zero used to leave a deployment's own testing with two bad options: refuse
the work, or — under `allow_partial` — serve it and open a `CreditDebt` for
credits nobody intends to collect, which then silently ate the next grant.

Under `meter_only` every operation that would have spent credits still writes
its ledger row, with its type, description and metadata intact, and with
`credits_delta = 0`, `metadata.internal_meter_only = true` and
`metadata.waived_credits = <what it would have cost>`. `debit`, `can_afford`,
`hold` and `capture` all honour it, so a pre-flight gate can no longer refuse
work that the charge behind it was going to waive anyway.

Metered rather than simply not debited, deliberately: the charge path stays
under test on the only accounts that exercise it daily; "what did our own
testing consume" stays a query instead of becoming impossible; and every
report that sums `credits_delta` sees a zero and is unchanged, while reports
that count rows still see the run.

Off by default (`charge`) — "staff" is not a synonym for "ours" in every
deployment, and turning it on silently would stop billing real usage. Who
counts as internal is the host's call through `INTERNAL_ACCOUNT_RESOLVER`
(default: `is_staff or is_superuser`); like `PAYMENT_PROVIDER` it is not read
from the environment. An unrecognised policy spelling reads as `charge`: a
typo in a billing switch must never be the thing that turns the meter off.

### Fixed — the admin grant action a human reaches for first

The action worked. What it did not do was leave a trace: a custom admin action
gets no `LogEntry` for free, so `django_admin_log` was empty after every grant
ever made — and an empty admin log reads as "nobody has ever used this", which
is how a working action gets diagnosed as broken. It now logs the change, with
the transaction id and the resulting balance.

Two more sharp edges went with it. The action was **not safe to resubmit** — a
back button, a double-click or a retried POST was another grant, and the
operator's only clue was a balance that climbed further than they asked for; a
hidden per-rendering token now makes one form grant once. And it accepted the
changelist's **"select all N across pages"**, one click from the action bar,
which would have credited every account in the deployment; select-across is now
refused outright and a single submission is capped at 25 wallets.


## [0.14.0] — 2026-09-16

### Added — the payer finally gets told

`payment.completed` has been emitted since 0.5.0, dispatched faithfully
through the transactional outbox, and consumed by nobody who writes to the
customer. A forensic pass over a live fleet found six real charges on one
account: every emit dispatched, the only subscriber in the deployment re-queued
parked recordings, and the notification journal held no payment type at all.
The provider's own receipts were off on that account too, so the payers learned
they had been charged from their card statement.

`stapel_billing/notifications.py` and three `@on_action` subscribers in
`actions.py` are the missing half. They subscribe to the EXISTING facts rather
than to a new "send an email" event: `payment.completed` is already emitted
inside the webhook's atomic block, so a receipt is produced exactly when money
was taken and committed, and there is no second event to keep in agreement with
the first.

The subscriber is in this library rather than in each host on purpose. The gap
is identical in every host that installs stapel-billing — a second fleet on the
same library was checked the same day and has the same hole — and a defect
identical in every host is a defect in the library. The copy, the channel and
the recipient's language stay upstream in stapel-notifications (≥ 0.20.0),
which knows nothing about plans, packages or billing periods and should not
start.

**Exactly once per payment.** Delivery is at-least-once, so a replayed outbox
row must not produce a second receipt. Each send is claimed through
`claim_provider_object` — the same unique-constraint table the credit grants
use — keyed on the identity of the THING: the transaction id for a payment, the
invoice id for a failure (so the provider's own retry schedule does not mail
somebody daily about one card), and `(subscriber, period_end)` for a pending
cancellation, so a subscription touched eleven times in one period produces one
letter about that period. Claims are taken under `provider="notify"` so the
claim "we told the customer about invoice X" can never collide with "we granted
credits for invoice X". The claim is released and the handler raises if the bus
refuses the publish — claimed-and-never-sent is the one failure mode this
release exists to prevent, so it is not allowed to be the quiet path.

**Two Stripe events that were not in the registry at all.**
`invoice.payment_failed` and `charge.failed` now route to
`handle_invoice_payment_failed` / `handle_charge_failed`. Neither grants nor
claws anything back — a declined charge credited nothing — they emit the new
`payment.failed` fact so the subscriber can be told. Before this, a failing
card produced no fact, no log line and no letter: the plan lapsed on the
provider's retry schedule and the first the person heard of it was losing
access. One of the six charges above succeeded only on the retry after an
`insufficient_funds` decline, and the customer was told about neither the
failure nor the eventual success.

`STAPEL_BILLING["BILLING_PAGE_URL"]` is the call to action on those letters.
Empty by default, and empty means no button — a recoverable declined card must
not be turned into a support ticket by a link that 404s.

### Changed — the two facts now carry what a letter needs

`subscription.changed` always states `cancel_at_period_end`, and it is now
required by the schema. It is the one state no consumer can infer: a subscriber
who cancels stays `status="active"` at the provider for the whole remaining
period, so anything reading only `status` sees a live subscription and says
nothing — which is how two paying customers reached a cancellation date nobody
had told them about, with service owed weeks into the future.

`payment.completed` gained optional `invoice_url`, `period_start` and
`period_end`, read from the renewal invoice, which is the only payload that
knows all three. Absent rather than null when unknown (`_announce_extras`): a
`"period_end": null` emitted because this particular webhook did not carry one
makes every consumer write the same is-null branch and makes the schema's
optional keys meaningless. A `checkout.session.completed` payload carries no
document URL at all, so package receipts go out without a link rather than
acquiring an outbound provider call inside the webhook's atomic block.


## [0.13.0] — 2026-09-12

### Fixed — the billing period Stripe moved, and the reader that never found it

Stripe removed `current_period_start` / `current_period_end` from the
subscription object and put them on each subscription **item** (API version
`2025-03-31.basil` onward). `_apply_stripe_period` read the old place only.
That does not fail — it finds nothing, every time, silently, and leaves the
period NULL while every webhook is received, processed and logged green.

Measured on a live deployment before this release (Stripe `api_version`
`2026-06-24.dahlia`): 21 subscription/invoice events delivered, all
processed, none errored, and all three paid subscriptions carrying
`current_period_start = current_period_end = NULL`. The consequence is not
cosmetic — `current_period_end` is what dates a plan's credit bundle
(`_stamp_subscription_period`), so the bundle a cancelled subscriber keeps
had nothing to expire it, and `is_active` had no clock to check.

`services._stripe_period()` now reads both places, newest first. With
several items the **widest** window wins: the subscription is owed service
until its last item's period ends. The parked-period path
(`_stash_subscription_period`) had the same blind spot and is fixed with it.
Deployments pinned either side of Stripe's change are served by one reader.

### Added — `cancel_at_period_end`, and an API that can say "leaving"

A subscriber who cancels stays `status = "active"` at Stripe for the whole
remainder they paid for; only `cancel_at_period_end` distinguishes them. The
local row had no such column, so two cancelled subscriptions on the live
deployment were byte-identical to subscriptions nobody had touched — and the
only local trace, `cancelled_at`, was written by our own cancel endpoint and
by nothing else.

* `Subscription.cancel_at_period_end` (new column) and `cancelled_at` are
  mirrored from `customer.subscription.updated` / `.deleted`, including the
  provider's own `canceled_at` timestamp. Undoing a cancellation at Stripe
  clears both again.
* `customer.subscription.deleted` uses the provider's `canceled_at` rather
  than "whenever the worker got to it", and clears `cancel_at_period_end` —
  a pending cancellation that has already happened is not pending.

### Added — `is_paid` / `is_active` on the subscription response

`GET /subscription` creates a free-plan row for every user who has never
paid, and that row reads `plan="free", status="active"` — the free tier is
not a subscription in the provider's sense, but nothing in the payload said
so. Every client that decided from `plan`/`status` got it wrong the same
way; on the live deployment that meant a "Cancel subscription" button
offered to 111 accounts with nothing to cancel.

`SubscriptionResponse` now carries three booleans, computed server-side:

* `is_paid` — plan is not free **AND** a `stripe_subscription_id` exists.
  Both halves: a paid plan with no provider object is a checkout that never
  completed, and a provider id on a free plan is a subscription that ended.
* `is_active` — the status entitles (`active` / `trialing`) and, when a
  `current_period_end` is known, it has not passed. The clock that decides
  entitlement is the server's, not the browser's.
* `cancel_at_period_end` — see above.

`Subscription.is_paid` / `.is_active` are the same rule as model properties,
and `models.ENTITLING_SUBSCRIPTION_STATUSES` is the one list they read.

### Changed — cancelling nothing is refused by name

`POST /subscription/cancel` answered **200** for a row with no provider
subscription and stamped `cancelled_at` on it — including every free-plan
row. It now refuses with `error.409.subscription_not_paid` (remediation
`verify`: re-read `GET /subscription`) unless `is_paid`, and a real cancel
writes `cancel_at_period_end = true` **without** moving `status`: the
provider cancels at period end, and marking the row `cancelled` would cut a
customer off from a period they have already paid for.

### Added — `manage.py billing_reconcile_subscriptions`

The repair path for rows a webhook wrote wrongly. Nothing retries an event
the provider already considers delivered, so a reader that misparsed a
payload leaves damage no other mechanism can reach.

`services.reconcile_subscriptions(dry_run=..., stripe_subscription_ids=...)`
re-reads each provider-backed subscription through the new
`PaymentProvider.fetch_subscription()` and repairs status, both period
bounds, `cancel_at_period_end` and `cancelled_at` — through the **same**
helpers the webhook path uses, so the two cannot disagree about what a
payload means. Idempotent (it compares against the provider rather than
accumulating), reports per-row before/after, re-stamps the credit lots a
NULL period had left undated, and leaves free-plan rows alone. A
subscription that is gone at the provider is reported, never guessed at; one
unreadable row does not abandon the rest, and the command exits non-zero if
any row could not be read.

`PaymentProvider.fetch_subscription()` is concrete on the base class and
raises `NotImplementedError` — a provider that cannot re-read is a missing
capability, reported per row, not a false all-clear. `StripeProvider`
implements it.

### Changed — every Stripe status has a local name

`SubscriptionStatus` gains `incomplete_expired`, `unpaid` and `paused`;
`status` widens to 32 chars to hold `incomplete_expired`. An unmapped status
used to leave the row at whatever it already held — so a subscription that
went `unpaid` went on reading `active` and nothing said so. Keeping the
value is still the only safe action, but it is logged at WARNING now.

### Contract

`docs/schema.json` moves: `SubscriptionResponse` gains `cancel_at_period_end`,
`is_paid` and `is_active`, and `POST /subscription/cancel` gains a 409
response. `docs/errors.json` gains `error.409.subscription_not_paid` (ru/es
translations included). Migration `0007` is expand-only (one nullable-free
boolean with a default, one column widening).

## [0.12.1] — 2026-09-07

### Fixed — a released or expired hold no longer kills its idempotency key

`services.hold` treated every finished hold under `(wallet, idempotency_key)`
as spent — `captured`, `released` and `expired` alike — because the unique
row stays in its terminal status forever. A host that reserves, fails
between reserve and settle, gives the credits back and retries could never
reserve again under that key: nothing had been charged and nothing
delivered, yet the key was dead. The host worked around it by re-keying
(`<key>:after:<hold_id>`, bounded hops); every other host carried the same
trap.

The three statuses now mean three different things to `hold()`:

* `held` — the short-circuit, unchanged: the open hold comes back.
* `released` / `expired` — the key is **not** spent. The same row is
  re-armed in place: fresh allocations out of the live lots, a fresh
  `expires_at`, `resolved_at` cleared, `held` again, same `hold_id`. The
  unique constraint stands, and the stale zero-credit allocations are
  replaced rather than appended to. A re-arm reserves like a first hold, so
  short lots refuse it with `InsufficientCreditsError` and the row stays
  released.
* `captured` — billed and delivered, the key is spent: `HoldKeyResolvedError`
  / `billing.hold` → `ok=False, reason="hold_already_resolved"`, exactly as
  before.

Every branch is decided under the wallet's row lock — the lock `capture` and
`release` already take — so two re-arms racing on one released row
serialise: the second sees `held` and short-circuits without a second set of
allocations. `tests/test_lots_and_holds.py` carries the reproduction (hold →
release → hold under one key, hold → capture → hold still refused, the
expired case, and the race).

The HTTP contract is untouched: `hold_already_resolved` is a comm-Function
reason, not an error key in `docs/errors.json`. The `billing.hold` payload
schema description, `MODULE.md` and the docstrings now say "captured only".

## [0.12.0] — 2026-08-30

### Added — a merged guest's credits reach the account they signed in to

This module subscribed `user.deleted` and nothing else, so it had a silent,
wrong answer for the opposite event. `user.merged` (stapel-auth 0.30.0)
fires when a guest account is folded into an account that already exists on
sign-in: `from_user_id` stops existing, and every row that named it belongs
to `into_user_id` now. Nothing is erased. Until this release the guest's
credits stayed in a wallet nobody can sign in to — money the customer paid
for, invisible to them, and beyond the reach of any erasure they could later
request, because nobody ever requests an erasure for an id nobody holds.

The failure had no symptom at the seam: nothing raised, nothing retried,
nothing was logged. `stapel_core.lifecycle.E001` (stapel-core 0.52.1)
reports exactly that silence, and `tests/test_user_merged.py` keeps the
check wired to this suite so the answer cannot go missing again.

**Merge policy — the credits move and the ledger says so.** The new
`services.merge_wallets` (reached by `actions.handle_user_merged`):

* moves the merged wallet's **lots**, and the balance with them. Lots are
  moved rather than summed into an integer because a lot is where the
  credits came from and when they die — adding two balances would silently
  convert a subscription bundle that was about to expire into non-expiring
  cash the deployment can never reclaim;
* moves the transactions, holds and debts, so the survivor's ledger explains
  the survivor's balance without a gap. A hold key the survivor already uses
  is renamed rather than colliding (`billing_credit_hold_unique_idempotency_key`
  is per wallet) — an `IntegrityError` there would be a poison message;
* writes **one explicit `ADJUSTMENT` row** on the survivor for the change.
  The balance is never written silently: a wallet that gained credits with
  no row saying why is a support answer nobody can give;
* closes the merged wallet at zero and stamps the new `Wallet.merged_into`
  (migration `0006`), keeping it as the record that those credits existed
  and where they went rather than deleting it.

`Subscription` is one per user, so the survivor's plan wins when it has one
and the merged row is detached — not cancelled, because cancelling reaches
into Stripe and a merge is not a decision about anybody's billing. A plan
the survivor does not have moves across whole: something someone is paying
for must not evaporate because they signed in.

**Exactly once, provably.** Delivery is at-least-once, so the same event
WILL arrive twice, and a second credit is money the deployment never
received. The guard is a deterministic idempotency key derived from the pair
of account ids (`services.merge_idempotency_key`, the same trick as the
erasure receipt id): the second delivery computes the same key, finds the
ledger row the first one wrote, and returns zeroes without touching a lot.
The key is a digest and not `merge:<from>:<into>`, so the stored column does
not become a second, unscrubbed copy of two account ids beside a `user_id`
this package goes to some trouble to pseudonymize.

Missing ids, an event naming one account twice, and ids no column can parse
are logged and dropped — a raise would make the bus redeliver a payload that
can never succeed. `ValidationError` is caught beside `ValueError` and
`TypeError` on purpose: a UUID column rejects a malformed key with the
former, which is not the latter. An `IntegrityError` is deliberately NOT
swallowed: it means the surviving account is not known to this service yet,
which is an event that is early rather than poison, and redelivery is
exactly what at-least-once delivery is for.

Contract: `schemas/consumes/user.merged.json`.

## [0.11.0] — 2026-08-24

The production-audit wave. Seven findings, all of them the same shape: a
mechanism that existed for one path and silently did nothing on every other
one. Additive throughout — a host on 0.10.0 APIs needs no code change.

### Added

**Plan bundles that no payment provider sells.** Credits entered a wallet
only through a Stripe webhook, so a plan not sold through Stripe granted
nothing at all: a free tier's `monthly_credits_included` was a number in a
catalogue that no code path read, and those users started and stayed at zero.

`services.grant_plan_bundle(user=..., plan_slug=..., period_key=...)` grants
one period's bundle as an **expiring** lot, idempotent per
`(wallet, plan, period)` through the same unique `ProviderGrant` claim the
provider grants use (`provider="local"`, scope `plan_bundle`). Two sweeps in a
month, an operator re-running the job, and a host that also grants at signup
all produce one bundle. `expires_at` defaults to the end of the `YYYY-MM`
period the key names — a bundle that belongs to a period must die with it, or
a free tier quietly becomes a growing balance nobody sold.

`tasks.grant_plan_bundles` drives it (daily in `get_billing_beat_schedule()`),
and **who is entitled is a seam**:
`STAPEL_BILLING["PLAN_BUNDLE_ENTITLEMENTS"]`, because plan membership is host
knowledge. The default reads the local `Subscription` row and skips anything
carrying a `stripe_subscription_id` — those are granted by the provider's
invoices, and granting again here would double them. New check
**`stapel_billing.W106`** when the default plan bundles credits and a
beat-driven host has no entry for the worker.

**Partial charges and tracked debt.** `debit()` was all-or-nothing, so a
consumer that had already done the work could only refuse a completed job or
serve it and let the shortfall vanish. Free service that nothing records is
indistinguishable from a bug.

`debit(..., allow_partial=True)` charges what the wallet has, records the rest
as a `CreditDebt` row, and returns a `DebitResult`
(`debited` / `shortfall` / `debt_id` / `balance`). A debt is not a negative
balance: the balance counts credits that exist, and credits already spent do
not come back into existence because a charge failed — driving it below zero
would make every lot, every expiry and every `balance_after` untrue. Debts are
**collected automatically**: every `credit()` settles the wallet's outstanding
debts oldest-first, inside the same row lock, before the new credits become
spendable (`settle_debts=False` opts one grant out). The wallet endpoint
publishes `debts[]` and `debt_outstanding`.

**Refund / dispute / credit-note clawback.** Nothing handled money going the
other way: the card was refunded, the dispute was lost, the invoice was
credited — and the credits those payments bought stayed spendable. Three
handlers join the 0.10.0 registry (`charge.refunded`,
`charge.dispute.created`, `credit_note.created`) over a new primitive,
`services.claw_back_grant()`, which splits the amount three ways: `reclaimed`
(still in the lots that grant created), `forgiven` (already expired unspent —
the deployment took those credits back once already) and `outstanding`
(already spent, and now a `CreditDebt`). Only the refunded grant's own lots
are touched: taking the shortfall out of the rest of the wallet would pay a
refunded subscription back with credits the customer bought for cash.
Idempotent per **event**, since two partial refunds of one charge are two real
clawbacks.

**Read-only affordability.** `services.can_afford()` / the new
`billing.can_afford` comm Function answer "would a charge of N go through"
without a lock, a hold, a lot or an allocation. Consumers were pre-flighting
with a real `hold()` they immediately released, and every such probe returned
the credits as a *new* `hold_release` lot — an affordability check per request
grew the customer's lot table without bound and slowed every later spend. It
answers from the lots, not the cached balance: a lot past its deadline that
the sweep has not reached still counts in the cache, and a debit would refuse
it.

**Erasure covers the new rows.** `CreditDebt` joins the export
(`credit_debts`) and the free-text scrub — a debt carries the debiting
caller's `description` and `metadata` verbatim, the same problem a hold has —
and the 0.11.0 accounting keys join `LEDGER_METADATA_KEYS`, so what a partial
charge, a settlement or a clawback *was* stays explainable after the person is
gone. The receipt's `counts` gains `credit_debts`.

**Admin: an explicit grant action.** `WalletAdmin` gains "Grant credits",
which goes through `services.credit()` with a required reason written onto the
ledger row. `CreditDebt` gets a read-only admin.

### Fixed

**The phantom hold (`services.hold`).** The idempotency short-circuit matched
an existing hold in ANY status, so re-using a key whose hold had been
released, captured or expired answered "ok, reserved" with **nothing
reserved** — and the capture that followed failed with `hold_not_held`, at the
point where the work was already done and had to be given away. The
short-circuit now covers only a hold that is still `held`; a resolved key
raises `HoldKeyResolvedError` (carrying the hold and its status), and
`billing.hold` answers `ok=False, reason="hold_already_resolved"` with that
status so the caller can tell a finished retry from a new operation that needs
a new key.

**`WalletAdmin.balance` was editable.** It is a *cache* of the live lots: an
edit wrote a number the lots do not support, no ledger row explained it, and
the next operation — which recomputes the cache under the wallet's row lock —
threw the edit away. Now read-only.

**Subscription events are not ordered.** `customer.subscription.updated` with
no local row returned silently, throwing away the only payload that carries
the billing period: the checkout that landed a moment later granted an
**undated** subscription lot, the event that would have dated it was already
marked processed, and the bundle a cancelled subscriber kept never expired.
The period is now parked in `PendingSubscriptionPeriod` under the provider's
subscription id and claimed by the checkout before it reads
`current_period_end`; a row created by checkout without a subscription id is
adopted by customer id; and `handle_subscription_deleted` stamps the period
too, since a cancellation is the last event that carries one.

### Changed

**The idempotency lookup has an index.** Every debit and credit ran its
duplicate guard as `metadata->>'idempotency_key'` — an unindexed scan over the
wallet's entire, ever-growing transaction history, on the charge path.
`Transaction.idempotency_key` is now an indexed column, double-written
alongside the metadata key. Expand-only: rows written before 0.11.0 carry the
key only in `metadata`, so the JSON query stays as a fallback
(`STAPEL_BILLING["LEGACY_IDEMPOTENCY_JSON_LOOKUP"]`, default on) until a host
has backfilled the column.

Checkout grants now also record `stripe_payment_intent` / `stripe_invoice_id`
in their metadata — without them a refund names a payment this deployment
cannot match to the grant it paid for.

`llms.txt` budget raised 4400 → 5400 after trimming: the callable surface grew
by twelve entries, and every one of them is a mechanism a consumer must call
instead of writing its own.

### Migrations

`0005_credit_debt_and_idempotency_index` — expand-only, backfill-free: two new
tables (`billing_credit_debt`, `billing_pending_subscription_period`), one new
nullable-by-default column with its index
(`billing_transaction.idempotency_key`). Nothing is dropped and no data moves;
an 0.10.0 writer keeps working unchanged.

### Contract

`docs/schema.json` gains `CreditDebtResponse` and the wallet response's
`debts` / `debt_outstanding` fields. **Follow-up (not done here):**
`stapel-example-monolith`'s committed aggregate must be regenerated — its
billing slice no longer matches, and `test_matches_monolith_billing_slice`
(workspace-only; skipped in module CI) fails until it is.

## [0.10.0] — 2026-08-24

### Added

**Stripe webhook routing is a registry, not an if/elif chain.**
`StripeWebhookView.post` used to branch over `event["type"]` inline, which
meant a host that wanted to react to `charge.dispute.created`, or to run its
own reconciliation on `checkout.session.completed`, had two options: fork the
view, or subclass it and re-type the whole chain around one changed branch.
Both make the host carry a copy of routing logic this library keeps changing.

The effective map is now `STAPEL_BILLING["STRIPE_WEBHOOK_HANDLERS"]` merged
**over** `stapel_billing.webhooks.BUILTIN_STRIPE_HANDLERS`, last-wins per
event type — the same merge-over-builtins canon as
`STAPEL_NOTIFICATIONS["TYPES"]`. A value is a callable taking the raw event
dict, a dotted path to one, or `None` to switch a built-in off. Readers:
`get_stripe_handler()`, `stripe_handlers()`, `registered_stripe_events()`
(the first two are also package-level lazy exports).

What the registry deliberately does **not** own is the point of it: signature
verification, the idempotency claim, the `select_for_update` lock and the
`processed_at` mark stay in the view and wrap every handler. A host overriding
one event type cannot opt out of the guarantees that keep one paid checkout
from being credited twice — pinned by
`test_an_override_cannot_opt_out_of_the_idempotency_claim`.

New boot check **`stapel_billing.E106`**: a registry entry that does not
import is a payment event that arrives, matches, and cannot run — Stripe
retries, the retry fails identically, and the customer is never credited. The
honest moment to find that is deploy.

Behaviour for a deployment that configures nothing is unchanged: the built-ins
are exactly the six event types the chain carried.

### Changed

CI runs the Django floor (5.1, 5.2) the dependency graph declares, instead of
latest only.

### Note

`CHECKOUT_SUCCESS_URL` / `CHECKOUT_CANCEL_URL` / `PORTAL_RETURN_URL` were
already settings-namespace keys with no placeholder domain (0.7.x, `redirects.py`);
the July backlog entry about hardcoded `example.com` fallbacks is stale.

## [0.9.1] — 2026-08-23

### Fixed

`services.credit()` had no `idempotency_key`, while `services.debit()` did —
a granting caller doing a retry-safe backfill had no way to make a grant
idempotent except faking it through `metadata`, which protects nothing (no
short-circuit, no dedup).

Added `idempotency_key: Optional[str] = None` to `credit()` with exactly
`debit()`'s semantics: with the wallet row locked, a duplicate call (same
key, same wallet) short-circuits and returns the original transaction
without granting again, safe under at-least-once retries. The key is stored
on `Transaction.metadata["idempotency_key"]` — same place, same mechanism as
`debit()`; there is no dedicated column or unique constraint on either side.
`None` keeps the legacy behaviour (every call grants).

No backfill: existing callers using the `metadata` workaround are unaffected
and can migrate to the real parameter at their own pace.

## [0.9.0] — 2026-08-23

Pre-1.0, so a minor is where schema and surface changes live. **This one was
briefed as a patch and is not**, and the reason is the finding itself: the
erasure this release was supposed to *wire up* could never have run.

### The defect

`BillingGDPRProvider.delete()` anonymised a wallet with

```python
try:
    Wallet.objects.filter(user_id=user_id).update(user_id=None)  # anonymise
except Exception:
    pass
```

against a **NOT NULL** column. It raised on every wallet it was ever handed,
the bare `except` swallowed it, and the caller was told the erasure
succeeded. The tests passed because the only ones that existed asserted the
Stripe ids on `Subscription` — the one part of the method that worked.

The second half of the same defect: `Wallet.user` was `on_delete=CASCADE`
while `Transaction.wallet` is `PROTECT`, so deleting the auth user row
cascaded into a wallet the ledger refuses to release and raised
`ProtectedError` — the account deletion failed on the very rows it was meant
to preserve.

Neither is fixable without touching the schema, so this is a minor.

### Added — the erasure seam (`actions.py`, `gdpr.py`)

Until now the only subscriber here was `user.deleted`, the signal stapel-gdpr
0.5.0 deprecated. The request the orchestrator actually sends reached nobody:
a declared data owner whose part would sit unreceipted until it timed out
thirty days later.

- **`gdpr.erasure.requested`** → `handle_erasure_requested`: erase this
  owner's slice of the subject and emit **`gdpr.section.erased`** with
  `counts = {wallets, subscriptions, transactions, credit_holds,
  webhook_events}`, in the **same transaction** as the erasure — a receipt
  cannot survive a rollback of the work it certifies. A deterministic
  `receipt_id` (`billing:<subject_type>:<subject_key>:<correlation_id>`), so a
  redelivery produces the same receipt instead of a second audit trail.
- **`gdpr.owner.probe`** → `handle_owner_probe`, answering
  **`gdpr.owner.alive`** `{owner: "billing", subject_types: ["account"]}`.
  It lives in the same module as the erasure handler on purpose: that
  co-location is the whole evidence. An `alive` emitted from anywhere else
  proves a container is running, not that the erasure path is consumed.
- **`user.deleted`** still works and now routes through the same
  `erase_subject("account", …)` call, so when stapel-gdpr 0.6.0 drops the
  event, deleting the handler deletes no erasure logic.
- All four schemas declared (`schemas/consumes/gdpr.erasure.requested.json`,
  `gdpr.owner.probe.json`, `schemas/emits/gdpr.section.erased.json`,
  `gdpr.owner.alive.json`); `user.deleted`'s consumes schema gains the
  `correlation_id` the receipt echoes.

**Subject types: `account` only.** Every row here hangs off a `Wallet` or a
`Subscription` keyed by exactly one id — the user's. No `workspace_id` column,
no `billing.*` payload carrying an entity id, so a `workspace` or `meeting`
erasure has no key to match on; claiming the type would produce a receipt for
work nobody could have done.

### Changed — erasure removes the person, the bill stays

The deletion-lifecycle spec's §6 verdict for every owner that carries a ledger.
One operation, `stapel_billing.gdpr.erase_subject`, reached identically by the
in-process provider and by the subscriber, so a monolith and a fleet erase the
same rows the same way:

- the ids that **name the subject** are pseudonymized — `erased:<hmac>`, a
  keyed HMAC-SHA256 under the deployment's `SECRET_KEY`, the same funnel as
  `stapel_video.presence.pseudonymize_user` and stapel-agent 0.14.3, down to
  the prefix and the 32-hex truncation. Stable (one subject's rows stay one
  subject), irreversible without the key, idempotent (an existing pseudonym is
  returned as-is). A `SECRET_KEY` rotation splits pseudonyms — documented and
  accepted fleet-wide; the alternative is a second key nobody rotates.
- `description` is blanked and `metadata` is cut to `LEDGER_METADATA_KEYS`
  (`package`, `plan`, `lot_id`, `lots`, `hold_id`, `source`, `expires_at`) on
  every transaction and hold. An allowlist, so a key nobody anticipated falls
  on the erasing side. The Stripe ids this package writes into metadata
  (`stripe_session_id`, `stripe_subscription_id`, `stripe_invoice_id`) are
  deliberately **not** kept: they are the processor's names for the same
  person, and leaving them would keep the row joinable to a live Stripe
  customer after we swore it was not.
- the raw **`StripeWebhookEvent.payload`** rows keyed on the subject's customer
  or subscription id become `{"erased": true}`. By volume this is the largest
  store of a person's PII in the package — email, billing address, card
  details — and no earlier erasure touched it. The rows are found by exact JSON
  key lookup (`data.object.customer`, `data.object.id`), not a text scan. The
  **row stays**: its `stripe_event_id` is the unique key that stops a
  redelivered webhook from crediting a wallet twice, and dropping it would
  trade a privacy promise for a double-grant.
- amounts, credit counts, `balance_after`, lot expiries and timestamps are not
  read and not written. `CreditLot` and `HoldAllocation` are untouched and
  uncounted: they carry no free text and no id of their own, so the wallet's
  pseudonymization is their erasure, and a number for them would inflate the
  receipt.

`anonymize` is now an alias of `delete` rather than a documented no-op — after
the run the rows hold amounts and a pseudonym, which is what an anonymisation
is meant to produce. Two names for one operation, and the alias is named so
nobody looks for a second implementation.

### Changed — schema (migration `0004_erasure_pseudonyms`)

- `Wallet.user` and `Subscription.user`: **nullable**, `on_delete=SET_NULL`
  (was NOT NULL / `CASCADE`). This is what "keep the bill, drop the person"
  means at the database level, and it is what makes the anonymisation above
  actually commit.
- `Wallet.user_pseudonym` / `Subscription.user_pseudonym`: indexed
  `CharField(max_length=64, default="")` — where the keyed HMAC lands.

Expand-only and backfill-free: existing rows keep their owner and get an empty
pseudonym, no old writer can violate the new rule, and no data moves.

**Host impact.** Code that reads `wallet.user` must tolerate `None` on an
erased wallet (`Wallet.objects.filter(user=...)` and every service entry point
are unaffected — they select by a live user). No setting was added, no
function signature changed, and no endpoint's contract moved.

## [0.8.1] — 2026-08-23

### Added — the wallet endpoint publishes what the balance is made of

0.8.0 broke the balance into `CreditLot` rows and reservations, but only
behind the Python API: `GET /billing/api/wallet` still answered with one
integer, so a client that wanted to say "3000 credits expire on the 28th"
could not — the facts existed and the contract hid them.

`WalletResponse` now carries them:

* `lots` — the live lots, **in the debit walker's own order**
  (`expires_at ASC NULLS LAST`, then `created_at`, then `id`). `lots[0]` is
  literally the next credit to be spent. The order is shipped rather than
  left to the client, because a product that sorts the list itself has
  forked the consumption rule and will eventually show a deadline the charge
  does not honour.
* `holds` — reservations still holding credits (`status=held`). Captured,
  released and expired holds are history: their credits are either billed or
  back in the lots, so they say nothing about what the wallet can spend.
* `expiring_soon` — `{credits, expires_at}` of the earliest-expiring live
  lot, or `null`. The one fact a banner needs, so the common case is not a
  client-side scan of `lots`.

Additive: every field already on `WalletResponse` is unchanged, and the three
new ones are optional in the schema. `services.live_lots()` and
`services.open_holds()` are the read-only twins of the consumption walk —
same ordering, no row lock, so reporting the lots never queues against
spending them.

## [0.8.0] — 2026-08-23

### Added — a wallet is a set of credit lots, with expiry

`Wallet.balance` was one integer, so "these 3000 came with February's
subscription and die with it" and "these 500 were bought with a card and never
do" were the same number. They are now separate `CreditLot` rows carrying
`source` (`purchase` / `subscription` / `grant` / `adjustment` /
`hold_release`) and a nullable `expires_at`, and `debit()` walks them
`expires_at ASC NULLS LAST` — expiring-soonest first, so credits die used
rather than unused and the cash a customer paid for is spent last.

`Wallet.balance` survives as a **maintained cache** of the live lots,
recomputed from them inside the same `select_for_update()` block as every
mutation: every read path already expects a cheap scalar, and re-aggregating
the lot table on each of them would be a tax on reads to pay for a property
writes can maintain for free under a lock they already take. `Transaction`
gains a nullable `lot` FK (set when an operation touched exactly one lot; the
full split is always on `metadata["lots"]`).

`expire_credit_lots` (hourly) zeroes lots past their deadline and writes one
`TransactionType.EXPIRATION` row each — its own type, because "the customer
used them" and "the deployment took them back" are different answers to where
the month's credits went. Every wallet operation also sweeps the wallet it
locks, so no ledger row can record a `balance_after` that includes dead
credits. `services.reconcile_wallet_balances()` (daily) reports — never
repairs — a wallet whose cache disagrees with its lots.

`get_billing_beat_schedule()` wires the three workers at once, and system check
`stapel_billing.W105` warns a beat-driven host that schedules none of them: an
unscheduled expiry is silent retention, credits sold as expiring that quietly
never do.

### Added — credit reservations: `hold()` / `capture()` / `release()`

For work priced only after it runs (an LLM answer, a transcription of unknown
length) there was nothing between "not charged" and "charged" — the choice was
to debit an estimate and refund later, and a refund that never runs because
the worker died is a charge for work nobody did.

`hold()` takes the credits out of the lots immediately (a real reservation, not
an overlay: `balance` stays "spendable now", so nobody computes
`balance - sum(open holds)` — an aggregate two concurrent requests would both
read before either wrote) and writes no ledger row, because nothing has been
billed. `capture(actual_credits=...)` writes the one charge that did happen;
`release()` hands the credits back. Both refund **per lot**: `HoldAllocation`
records which lot each held credit came from, and the credits return as a
`hold_release` lot carrying that lot's `expires_at`. Without that, a released
subscription bundle would come back as credits that never expire — a pool the
deployment could never reclaim. A portion whose lot expired while the work ran
comes back already dead and is swept into an `EXPIRATION` row: reserved
credits run out the clock, they are not renewed.

`hold()` needs an `idempotency_key` (unique per wallet); `capture()` /
`release()` do not, because `hold_id` already is one — a repeated capture
returns the original charge, a repeated release is a no-op. `expire_holds`
(hourly) releases holds past `expires_at` and records them as `expired`, so a
pipeline that dies between the reservation and the answer cannot lock a
customer's credits forever; the deadline defaults to the new
`STAPEL_BILLING["HOLD_DEFAULT_TTL_SECONDS"]` (3600).

New comm Functions `billing.hold` / `billing.capture` / `billing.release`
alongside `billing.debit`, same structural-failure envelope (`ok=false` +
`reason`, never an exception) and new reasons `hold_not_found` /
`hold_not_held`. **`billing.debit` and `billing.check_entitlement` are
unchanged** — their payloads and returns are byte-identical to 0.7.1.

### Changed — BREAKING: `credit()` requires `source`

```python
credit(user=u, credits=3000, type=TransactionType.SUBSCRIPTION_BONUS,
       source=LotSource.SUBSCRIPTION, expires_at=sub.current_period_end)
```

`source` is keyword-only and has no default on purpose: a lot that cannot say
where its credits came from cannot be reasoned about later, and defaulting it
would make every un-migrated call site quietly mint credits of an invented
origin. `expires_at` is optional and defaults to `None` (never expires).

The module's own callers are updated: `handle_checkout_completed` grants a
package as `source=purchase, expires_at=None` and a plan bundle as
`source=subscription`; `handle_invoice_paid` dates the renewal from the
invoice's own service period, because at `invoice.paid` the stored
`current_period_end` is still the period that just ended. A first bundle
granted before Stripe said what the period is starts undated and is stamped by
`_stamp_subscription_period` on the next subscription event — otherwise every
subscriber's first month would never expire.

### Migration `0003_credit_lots_and_holds`

Creates the three tables and gives every wallet with credits exactly ONE lot:
`source=adjustment, expires_at=NULL`, sized to the balance it already had. One
lot, and an adjustment one, because the history cannot be replayed into lots
honestly — the ledger records deltas against a single scalar and never said
which credits a debit came out of. Pre-migration credits therefore never
expire and are spent last, so existing balances survive untouched while
everything granted from now on carries its real deadline. Deletion-driven:
nothing is dropped, because nothing is replaced — `Wallet.balance` stays,
demoted from truth to cache. The migration docstring says all of this.

### Also

- GDPR export gains `credit_lots` and `credit_holds` (where a balance came
  from and when it dies is part of the answer to "what do you hold about me").
- `CreditLot` / `CreditHold` admin is read-only: moving credits outside
  `services.py` skips the lock and the ledger row that explains the move.
- New `CONFIG.MD` (the file `pyproject.toml` already shipped as package data
  but the repo never had), MODULE.md "Wallet = lots" + hold-lifecycle
  sections, and the surface intents for the new callables.
- New `stapel-billing[celery]` extra (also folded into `[all]`): the module
  stays celery-optional — the three workers are plain callables a cron can
  drive — but `get_billing_beat_schedule()` builds celery crontab entries and
  now has an extra that says so.
- `docs/errors.json` picks up `error.503.mandate_unavailable` from the current
  `stapel-core` — an upstream key, unrelated to this release, that the
  committed artifact had not been regenerated against.

## [0.7.1] — 2026-08-15

### Changed — `stapel-core` floor raised to 0.26.0

`docs/errors.json` carries an `owner` per entry, and only stapel-core 0.26.0
emits it. The floor lagged behind, so a consumer resolving an older core
regenerated an artifact without `owner` and the drift gate went red — the
field was declared but never required. The floor now matches the artifact
that is committed.

## [0.7.0] — 2026-08-14

### Security — BILL-01 / BILL-02 (audit 2026-08-11)

Grants and entitlement answers no longer fail open.

`billing.check_entitlement` denies a key outside the deployment's vocabulary
(`reason="unknown_key"`) instead of answering "no ceiling configured, go ahead";
the vocabulary is the shipped plan ladder plus `STAPEL_BILLING["ENTITLEMENT_KEYS"]`,
and system check `stapel_billing.E101` refuses the boot when a configured plan
mentions a key nobody declared, so a typo in a paywall is found at deploy.
`ALLOW_UNKNOWN_ENTITLEMENT_KEYS` restores the permissive behaviour for hosts that
need time to declare their keys.

Request-supplied `success_url` / `cancel_url` / `return_url` are checked against an
origin allowlist (`redirects.py`, new `REDIRECT_ALLOWED_ORIGINS`, refusal key
`error.400.redirect_url_not_allowed`) — the payment provider renders that link, so an
unchecked one made checkout an authenticated open redirect. The configured fallbacks
and `FRONTEND_URL` are allowlisted implicitly, so a single-frontend deployment needs
no new configuration; `ALLOW_UNVALIDATED_REDIRECT_URLS` (reported by check
`stapel_billing.W102`) is the escape hatch.

`checkout.session.completed` is reconciled against the catalog entry its metadata
names — mode, settled payment status, currency, amount net of coupon, and buyer
(`client_reference_id` vs `metadata.user_id`) — before any credit or plan is granted
(`STRICT_CHECKOUT_RECONCILIATION`). `invoice.paid` refuses an invoice whose status is
not `paid`.

New `ProviderGrant` model (`billing_provider_grant`, unique on
provider/scope/external_id) claims the *business object* a webhook describes;
`StripeWebhookEvent` only ever claimed the *event*. Stripe describes one paid invoice
in several distinct events, so the previous read-then-credit check over ledger
metadata let two concurrent deliveries both pay out. Migration `0002` also makes
`Subscription.stripe_customer_id` / `stripe_subscription_id` unique when set (webhook
routing was ambiguous between duplicates) and backfills claims from existing ledger
rows so a redelivery of an already-granted invoice/session stays a no-op.

### Security — BILL-03: an unknown plan slug no longer means "unlimited"

**Upgrade note — a deployment can be affected by this without changing anything.**
`billing.check_entitlement` used to answer `allowed=True, limit=None` for every key
when the user's plan slug was absent from `STAPEL_BILLING["PLANS"]`: no entitlement
map resolved, and "no ceiling configured" read as "go ahead". Two ordinary
configuration states triggered it — a renamed or retired plan still carried by live
`Subscription` rows (those subscribers went unlimited while their subscription stayed
ACTIVE), and a host ladder without a `"free"` entry, which is what *every* user
without a subscription row resolves to (`Subscription.plan`'s model default).

That answer is now `allowed=False, limit=None, reason="unknown_plan"`, symmetric with
BILL-01's `unknown_key`. New system check `stapel_billing.E102` refuses the boot when
the default plan slug is not in `PLANS`, so the ladder problem is found at deploy
rather than by everyone being denied at runtime.

* **If your `PLANS` does not contain the slug `"free"`, add it** (or migrate the
  model default in your own migration) — otherwise the boot check fails.
* **If live subscriptions carry slugs you have retired**, restore the slug in `PLANS`
  or migrate those rows.
* `STAPEL_BILLING["ALLOW_UNKNOWN_PLAN_SLUGS"] = True` restores the old permissive
  answer (and silences `E102`) while you do it.

### Security — BILL-04: switches from the environment are coerced, `PAYMENT_PROVIDER` is not read from it

**Upgrade note — read this if you set any billing switch as an environment variable.**
`AppSettings` has no per-key type, so an environment variable arrives as raw text and
every switch was consumed as a bare truth value. `bool("false")` is `True`: setting
`ALLOW_UNKNOWN_ENTITLEMENT_KEYS=false` or `ALLOW_UNVALIDATED_REDIRECT_URLS=false`
*enabled* the hatch it was meant to disable. The mirror image hit the gate that
defaults to on — an empty `STRICT_CHECKOUT_RECONCILIATION=` disabled checkout
reconciliation entirely, because `bool("")` is `False`.

* `ALLOW_UNVALIDATED_REDIRECT_URLS`, `ALLOW_UNKNOWN_ENTITLEMENT_KEYS` and
  `ALLOW_UNKNOWN_PLAN_SLUGS` are now on only for `1` / `true` / `yes` / `on`
  (case- and space-insensitive). **If you relied on any other non-empty string to
  keep a hatch open, it is now closed** — spell it `true`.
* `STRICT_CHECKOUT_RECONCILIATION` is off only for an explicit `0` / `false` / `no` /
  `off`; anything else, including an empty value, keeps the reconciliation on.
* `PAYMENT_PROVIDER` is now `no_env`: it selects the class that handles money, and a
  same-named environment variable in a shared pod or compose file must not swap it.
  **If you configured the provider through a bare `PAYMENT_PROVIDER` environment
  variable, move it into `settings.STAPEL_BILLING["PAYMENT_PROVIDER"]`** (or a flat
  Django setting of the same name) — the environment is ignored for this key.

### Security — BILL-05: the entitlement hatch reports itself

`ALLOW_UNKNOWN_ENTITLEMENT_KEYS` silenced the `E101` typo hunt and then said nothing
at all, so a deployment that opened the paywall hatch "for a week" got no signal from
`manage.py check`. It now emits `stapel_billing.W101` on every boot, symmetric with
the `W102` the redirect hatch has always emitted. No behaviour change beyond the
warning.

### Security — BILL-06: an unconfigured payment provider refuses instead of fabricating

**Upgrade note — this changes what a deployment without Stripe credentials does.**
With an empty `STRIPE_SECRET_KEY` (or no `stripe` SDK) the provider answered every call
with a dev placeholder and told nobody: `POST /billing/api/checkout` returned **200**
with a fabricated `cs_dev_*` session id, `GET /billing/api/portal` returned a link to
nowhere, and `POST /billing/api/subscription/cancel` returned quietly — so the view
stamped `cancelled_at` and reported a cancellation that no payment system had heard of.

* An unconfigured provider now raises `ProviderNotConfiguredError`; the checkout and
  portal endpoints answer **502**, and the cancel endpoint answers 502 *without*
  marking the subscription cancelled locally.
* New system check `stapel_billing.E104` fails the boot when the effective
  `PAYMENT_PROVIDER` reports it has no credentials; `stapel_billing.E103` covers a
  `PAYMENT_PROVIDER` that does not resolve to a `PaymentProvider` subclass.
* **A dev/staging environment that relied on the placeholders must set
  `STAPEL_BILLING["ALLOW_UNCONFIGURED_PAYMENT_PROVIDER"] = True`** — the hatch keeps
  the old behaviour, logs a warning on every use and is reported by check
  `stapel_billing.W104`.
* `PaymentProvider` gained `is_configured()` (default `True`, so third-party providers
  are unaffected); `StripeProvider` overrides it. `cancel_subscription` is now
  documented as *must raise* when unconfigured, instead of *must be a no-op*.

### Security — BILL-07: money endpoints deny anonymous (guest) sessions

**Upgrade note for deployments running with `AUTH_ANONYMOUS`.** A guest session is
`is_authenticated`, so the bare `IsAuthenticated` on every billing view admitted it.
`GET /billing/api/wallet` minted a `Wallet` row per throwaway session and
`POST /billing/api/checkout` opened a real Stripe Checkout whose
`client_reference_id` names an identity that can be discarded and re-minted with one
unauthenticated request — a payment nobody can be credited for.

The wallet, transactions, checkout, portal, subscription and subscription-cancel
views now refuse an anonymous session with **403** (`GuestDeniedMixin`, declared as
`stapel_anonymous_access = ANONYMOUS_DENIED`). Ordinary users are unaffected.
`GET /billing/api/products` (the public price list) and the Stripe webhook stay open
and now say so explicitly (`ANONYMOUS_ALLOWED`). **If a guest-facing flow in your
frontend called any money endpoint, it must convert the session to a real account
first** — there is no opt-out setting: a guest wallet has no owner to bill.

## [0.6.2] — 2026-08-10

### Fixed — this module translates only the keys it owns

`translations/errors.{ru,es}.json` each carried 41 verbatim copies of the
cross-cutting keys stapel-core owns. None was an intentional reword: before
stapel-core 0.22.0 the coverage gate took its canon from the whole in-process
registry, so going green *required* copying them. Core ships those catalogs
itself now and the loader merges them, so the copies were a second, drifting
shadow of texts this module does not answer for — and `test_catalog_gate_green`
went red on them, which is what blocked every tag in this repository.

ru and es go 53 → 12 keys: the ones this module actually owns. Two
machine-translation entries in the test module (network/verification) were
core-owned and went with them; coverage is now scoped through `owned_keys` /
`owner_of_dir`.

The reference does not move: `docs/errors.{en,ru,es}.md` regenerated after the
deletion are **byte-identical** to the ones regenerated before it, because
stapel-core 0.23.1 resolves a key this module does not own from its owner's
catalog (`module_catalog`). Without that fix the prune would have downgraded 41
Russian and Spanish rows to `_(en)_` English fallbacks with nothing saying so;
`test_error_reference_matches_a_fresh_regeneration` now keeps the committed
reference and a fresh regeneration byte-equal.

The `stapel-core` pin moves to `>=0.23.1`: with an older core these pruned
catalogs resolve to English at runtime.

## [0.6.1] — 2026-08-09

### Added — Spanish ships as a language of the library, not as a host override

`translations/errors.es.json` (53 keys) + `docs/errors.es.md`, generated by the
same contour that produces Russian — no hand-written JSON, no product-side
override file. 50 values are lifted verbatim from the curated
`stapel-translate` builtin corpus (`origin: seed:stapel-builtin`), which is what
"clients don't spend tokens" means in practice: the corpus was paid for once.
The remaining 3 are machine translations of this module's own keys, recorded
`origin: llm` — **unreviewed**, and counted as such by the gate now that
stapel-core 0.20.1 stopped treating a curated corpus as human sign-off. Nobody
has read these; `translate_catalogs --approve` is the state transition that
changes that, and it has not been run.

Register and terminology follow the corpus rather than being invented per
module: informal *tú* address, *espacio de trabajo*, *llave de acceso*, *nombre
para mostrar*.

The harness in `tests/test_error_i18n.py` is now language-generic — a language
is a tag in `LANGUAGES` plus whatever the corpus does not carry, and the
catalog, the provenance sidecar, the reference page and the gate all follow.
Adding the next language is not a second copy of this work.

### Fixed — the translation catalogs were built into the wheel and then left out of it

`translations/errors.ru.json` has been in this repository since the i18n wave,
and it has never reached anyone who installed the package. `[tool.setuptools.package-data]`
listed `schemas/`, `migrations/`, `docs/` — and not `translations/`, so setuptools
dropped the directory on the way into the wheel. Verified by installing the built
wheel into an empty virtualenv: no `translations/` under the installed package,
and `load_app_catalogs()` therefore found nothing to merge. Every host running
this module in Russian was silently reading the English canon.

`translations/*.json` is now declared, and the check is the install, not the
manifest: the wheel is built, installed into a clean virtualenv, and the
catalogs are listed on disk.

## [0.5.2] — 2026-08-02

### Packaging / contract

- `docs/llms.txt` — the fifth contract artifact — is now emitted, drift-gated
  by `make contract`/`contract-check`, and badged in the README. `docs/capabilities.json`
  has no `surface` entries yet, so the generated llms.txt's Usage surface
  section is empty (pre-existing gap, not introduced here).
- `docs/llms.txt` is now listed in `package-data` so it ships in the wheel.
- `package-data` also now carries `docs/capabilities.json`, `docs/flows.json`,
  `docs/errors.json` and `CONFIG.MD`.
- Badge canon + Python 3.14 classifier added.

## [0.5.1] — 2026-07-26

### Added — `error-keys/` is finally mounted

`BillingErrorKeysView` has existed since the port but no `urls*.py` ever mounted it — in
*any* stapel library. stapel-translate's `error_collector` polls
`/{prefix}/api/v1/error-keys/` on every service, so the whole endpoint class
answered 404 from Django's URL resolver and the collector harvested nothing
while reporting a plain `HTTP 404`. It is now mounted in `urls_v1.py` at
`error-keys/` (v1 canon), service/staff-gated as the base view declares.

Deliberately **not** in the contract triad: `ErrorKeysView` sets
`schema = None` and `/error-keys` is on the flows allowlist, so `make
contract` is a no-op diff — this is infrastructure, not product surface.

## [0.5.0] - 2026-07-24

Entitlements seam (workspaces-org program §D1, Wave 1). All additive — no
schema/DB changes (entitlements live in the frozen catalogue dataclass,
not in models; `docs/` contract triad unchanged).

### Added
- `PlanCatalogEntry.entitlements: dict[str, int | bool]` (default `{}`) —
  per-plan feature switches (`bool`) and ceilings (`int`). Default-plan
  ladder: free `{workspaces.org: False, workspaces.members.max: 5,
  workspaces.provision_user: False}`; pro 25 members / team 100 members
  with org+provision `True`; enterprise org+provision `True` with no
  member ceiling (an absent key is unrestricted).
- New `entitlements.py` with comm Functions (registered in
  `apps.ready()`, payload contracts in `schemas/functions/`):
  - `billing.check_entitlement` `{user_id, key, quantity=1}` →
    `{allowed, limit, reason}` — resolves the user's effective plan
    (subscription in `active`/`trialing`/`past_due`; none or
    `cancelled`/`incomplete` → the default `free` plan) and checks the
    key. Keys not declared by the plan **allow** (unknown keys never
    deny — conservative OSS default). `quantity` is the prospective
    total (caller counts usage; billing doesn't).
  - `billing.debit` `{user_id, credits, idempotency_key, metadata?,
    description?, type?="adjustment"}` → `{ok, balance, reason,
    transaction_id?}` — comm wrapper over `services.debit` (previously
    internal-HTTP-only) with the same idempotency short-circuit;
    `idempotency_key` required (comm is at-least-once), failures are
    structural (`insufficient_credits` / `user_not_found`), never
    exceptions.
- Public API: `CHECK_ENTITLEMENT`, `DEBIT`, `check_entitlement` exported
  lazily from the package root (the `billing.debit` provider is not
  re-exported — the package-level `debit` stays `services.debit`).

## [0.4.15] - 2026-07-17

Fix-up #2: 0.4.14's regen still baked the old version into
`docs/capabilities.json` (`make contract` ran before the version bump
landed). Re-ran with 0.4.15 already in `pyproject.toml`; verified match,
suite green.

## [0.4.14] - 2026-07-17

Fix-up: 0.4.13's CI/publish failed on contract drift — `docs/capabilities.json`
embeds the package version and wasn't regenerated for the 0.4.13 bump.
Regenerated via `make contract`; no other diff.

## [0.4.13] - 2026-07-17

Fleet follow-up to stapel-core 0.12.0 (legacy shim sweep). No source
changes needed. Full suite green against core 0.12.0.

### Changed
- `stapel-core` dependency ceiling `<0.12` → `<0.13`.

## [0.4.12] - 2026-07-17

### Changed
- `stapel-core` ceiling raised `>=0.10,<0.11` → `>=0.10,<0.12` (core 0.11
  fleet re-pin: default bus, nav, config-checks, error params/language —
  additive for modules).
- `docs/schema.json` regenerated against core 0.11.2 — error object gained
  `error_language` field and a reworded `error` description; no drift
  otherwise.

## [0.4.10] - 2026-07-16

### Fixed — dependency pin

- `stapel-core` requirement was still `>=0.8,<0.9` — three releases behind
  every other stapel-* module (`>=0.10,<0.11`, matching stapel-auth /
  stapel-profiles) and behind the 0.10.1 production fix
  (`users_user.avatar` URLField widening). Bumped to `>=0.10,<0.11`. Full
  suite (136 tests) passes unchanged against core 0.10.1 — no code
  changes were needed.

## [0.4.9] — 2026-07-10

### Fixed
- Re-release of 0.4.8: its publish gate failed on CI missing stapel-tools
  (contract-emission dependency); no code changes beyond the CI fix.

## [0.4.11] — 2026-07-16

### Changed
- **v1 canon sweep §60** (api-versioning.md §2, §6): `urls.py` renamed to
  `urls_v1.py` (paths inside unchanged); the new root `urls.py` mounts it
  under `v1/` and re-exports `GATE_REGISTRY`. Hosts including
  `stapel_billing.urls` under `billing/api/` now serve `/billing/api/v1/...`;
  bare paths no longer exist (sweep lands before the §3 API00x gates are
  enabled).
- Contract artifacts regenerated (`make contract`): `/v1/` in schema paths.
- `_capabilities.py` canonical_prefix → `/billing/api/v1`.
- Lint hygiene to a clean `stapel-verify`: explicit `# noqa` on pre-existing
  findings (R004/R006/R007, CFG001).

## [0.4.8] - 2026-07-09

### Fixed — `subscription.changed.current_period_end` now carries the real period (no more structural `null`)

The `subscription.changed` comm fact advertised `current_period_end`, but no
webhook handler ever populated the model's `current_period_start` /
`current_period_end` from the Stripe subscription object, so the field was
**always emitted as `null`** — a wire value consumers (renewal reminders,
access-expiry gates, proration) could not act on.

- `handle_subscription_updated` and `handle_subscription_deleted` now populate
  the period boundaries from the provider subscription object's unix
  timestamps via the new `_apply_stripe_period` helper, so the emitted
  `current_period_end` is the real renewal/expiry moment.
- A missing period leaves the prior value intact rather than nulling it; the
  field stays `null` **only** at the `checkout.session.completed` milestone
  (whose session payload has no billing period yet — the immediately following
  `customer.subscription.created` event fills it in). `null` now means
  strictly "not yet known", never a fabricated zero timestamp — documented in
  the emit schema (`schemas/emits/subscription.changed.json`) and the
  `_announce_subscription` docstring.

Contract form is unchanged (`current_period_end` was already optional and
nullable) — this is a value-semantics fix, hence a patch bump.

### Added — per-module contract emission: `schema` + `flows` triad (contract-pipeline.md Wave 1)

stapel-billing now emits its **own** API contract per-module, completing the
triad `docs/{schema,flows,errors}.json` (`errors.json` already existed,
unchanged). The frontend codegen can now read billing's committed artifacts
instead of the monolith aggregate at floating `main` — contract-pipeline.md
verdict **A** (contract = a reviewable, version-pinned commit). Copied from the
stapel-auth reference implementation (contract-pipeline.md §7 Wave 1 recipe).

- **Harness** (reuses `stapel_tools.codegen`):
  - `_codegen_settings.py` — single source of truth for the `settings.configure`
    block, shared with `conftest.py` (extracted, no test-behavior change); a
    `contract=True` mode swaps in the production `REST_FRAMEWORK`.
  - `codegen_urls.py` — mounts `stapel_billing.urls` at the canonical
    `billing/api/` prefix (billing has no sibling co-mounted under this prefix
    in the monolith, unlike auth+gdpr).
  - `_codegen.py` — the `python -m stapel_billing._codegen --out docs`
    entrypoint; pins `SCHEMA_PATH_PREFIX="/"` like auth, and additionally
    directly registers the drf-spectacular JWT-cookie auth extension
    (`stapel_core.django.openapi.swagger._register_jwt_auth_extension()`) —
    in the monolith this is a process-global side effect of *another*
    module's `urls.py` calling `get_swagger_urls()`, so a single-module
    harness with no such sibling must trigger it directly or every operation
    is missing its `security`/`JWTCookieAuth` block relative to the monolith
    slice. See MODULE.md for the full explanation.
- **`docs/schema.json`** (new) — drf-spectacular OpenAPI for billing only,
  canonical prefix; **`docs/flows.json`** (new) — `[]` (this module has no
  `@flow_step` annotations yet).
- **Byte-identity** with the monolith aggregate's billing slice (9 paths under
  `/billing/api/` + their 14-component closure) is **exact**: zero diff vs the
  monolith, verified under matching Python 3.12 (drf-spectacular's
  dataclass-derived component `description` text renders `Optional[X]` vs
  `X | None` differently across Python versions — an environment artifact, not
  a harness/mount difference; both sides must run the same interpreter minor
  version to compare byte-for-byte).
- **Gate:** `make contract` / `make contract-check`; `tests/test_contract.py`
  (drift + determinism + canonical-prefix + monolith-slice identity, the last
  skipped when the monolith isn't checked out) is the CI-enforced gate.

## 0.4.7 — 2026-07-06

### Changed — admin-suite AS-5: `@access` category rollout

`StripeWebhookEvent` decorated `@access.ops` (idempotency/delivery log for inbound
Stripe webhooks — read-only journal, mutated only through the webhook claim
protocol, never through the admin) and its `ModelAdmin` swapped to
`stapel_core.django.admin.base.StapelModelAdmin`. `Wallet`, `Transaction`, and
`Subscription` stay undecorated (business tables, implicit `@access.standard`).
No model in this repo carries a secret/token/credential field — Stripe
credentials are process settings, not persisted — so `@access.secret` was not
applicable. Attribute-only change: no migrations.

## 0.4.6 — 2026-07-06

### Added — ru error catalog + bilingual error reference (i18n-shipping волна 2)

Reference-pattern application of the `stapel_core.i18n` catalog contour to the
`errors` domain (i18n-shipping.md §5), copied 1:1 from the stapel-auth pilot.

- `translations/errors.ru.json` — flat `{code: text}` ru catalog covering all
  53 keys, with `translations/.state.json` provenance sidecar. 50 keys seeded
  from the curated `stapel-translate` builtin fixtures (`origin:
  seed:stapel-builtin`, no tokens spent), 3 machine-translated (`origin:
  llm`, unreviewed). `translations/.errors.ru.llm-cache.json` is the
  committed, content-hash translation cache.
- `docs/errors.en.md` · `docs/errors.ru.md` — generated human-readable
  references; README + MODULE.md link both languages.
- `tests/test_error_i18n.py` — `check_translation_catalogs` gate + env-gated
  regen (`STAPEL_REGEN_ERROR_I18N=1`).

## 0.4.5 — 2026-07-06

### Added
- **Declarative error registry + `docs/errors.json` codegen artifact.** All
  twelve service error keys now declare a machine-readable `remediation` hint
  via `register_service_errors(..., remediation=...)` (backend = canon). Where
  the status+name heuristic lies for a billing key, the declaration overrides
  it: the `*_not_found` 404s and `insufficient_credits` (402) declare `fix_input`
  because retrying the same lookup/spend just loops (the heuristic would resolve
  a 404 `not_found` to `retry` and fall a 402 through to `retry`); the webhook
  and config keys — `invalid_stripe_signature`, `invalid_webhook_payload`,
  `redirect_url_not_configured` — declare `contact_support` (machine-to-machine
  or operator misconfiguration, no user field for `fix_input` to point at);
  `forbidden_billing` (403) declares `contact_support` (an authorization
  boundary, where the heuristic's `retry` would loop); `duplicate_webhook_event`
  (409) declares `retry` (a benign idempotency replay the service no-ops, not the
  heuristic's `fix_input`).
- `docs/errors.json` — the language-agnostic error-key registry (53 entries:
  core `COMMON_ERRORS` + cross-cutting keys + the twelve service keys), emitted
  by `generate_error_keys` and consumed by the frontend (`stapel-react` billing
  pair) as the errors-bundle source.
- `tests/test_error_keys.py` — byte-stable drift gate (regenerate-and-diff, same
  discipline as schema.json/flow docs) plus artifact-shape and
  declared-remediation assertions. Regenerate with
  `STAPEL_REGEN_ERROR_KEYS=1 pytest tests/test_error_keys.py`.

### Changed
- Test settings (`conftest.py`) install `stapel_core.django.apps.CommonDjangoConfig`
  so the `generate_error_keys` management command is discoverable for the drift
  gate. No `@flow_step` flows exist in this module (0 flows is valid).


## 0.4.4 — 2026-07-06

### Changed
- Pinned `stapel-core` to the `>=0.8,<0.9` window (library-standard §7.1: one
  minor window; floor `0.8.0` is published on PyPI — no pin into the void).
- CI: added the release-track job (library-standard §7.4) — installs the package
  the way an end user does (`pip install .`, dependencies resolved from PyPI
  strictly by the declared pins, no git-main core, no editable siblings), asserts
  `stapel-core` resolves inside the `0.8` window, and runs an import smoke.
  Advisory (continue-on-error) until the whole stapel graph is on PyPI; becomes
  the blocking precondition for a `vX.Y.Z` tag once it is.


## 0.4.3 — 2026-07-06

### Packaging
- Tests excluded from the built wheel/sdist (the `stapel_billing.tests`
  subpackage is no longer listed in `[tool.setuptools] packages`). Added
  `[project.urls]`, completed the trove classifiers (MIT/OSI, Python 3.13,
  `Typing :: Typed`, OS Independent, `3 :: Only`, Development Status) and a
  `[tool.ruff]` lint section (single source shared with the git hooks/CI).


## 0.4.2 — 2026-07-05

### Changed
- OpenAPI: `@extend_schema` for `SubscriptionCancel` + `StripeWebhook`
  (external Stripe event body documented as opaque object).


## 0.4.1 — 2026-07-05

### Fixed
- `user_id` in comm schemas typed uuid, was integer — rejected valid
  `user.deleted` events. `schemas/consumes/user.deleted.json` and
  `schemas/consumes/user.deletion_initiated.json` now type `user_id` as
  `{"type": "string", "format": "uuid"}`, matching the UUID-pk canonical
  user and the auth/gdpr producers.


## 0.4.0 — 2026-07-04
### Changed
- **Checkout/portal redirect URLs no longer fall back to `example.com`.**
  Resolution order is now: request value → `STAPEL_BILLING` keys
  (`CHECKOUT_SUCCESS_URL`, `CHECKOUT_CANCEL_URL`, `PORTAL_RETURN_URL`,
  all new, empty by default) → derived from the flat `FRONTEND_URL`
  setting/env (`{FRONTEND_URL}/billing/success`, `/billing/cancel`,
  `/billing`). With none configured the request is rejected with the new
  `error.400.redirect_url_not_configured` instead of silently sending
  users to a placeholder domain.

## 0.3.0 — 2026-07-03

No functional changes — version alignment with the Stapel 0.3
release train; stapel-core dependency now `>=0.3.0,<0.4`.


## [0.2.0] - 2026-07-02

### Added
- **PaymentProvider abstraction** (`providers/base.py`): ABC with
  `create_checkout_session`, `create_portal_session`, `cancel_subscription`,
  `verify_webhook(payload, signature) -> event dict` and a `name` attribute.
  `providers/stripe.py` ships `StripeProvider` with the previous behavior
  from `services.py`. Swap the backend without forking via
  `STAPEL_BILLING = {"PAYMENT_PROVIDER": "dotted.path.ToProvider"}`.
- **Settings namespace** (`conf.py`): `billing_settings = AppSettings("STAPEL_BILLING", ...)`
  from stapel-core. Keys: `PAYMENT_PROVIDER` (import string),
  `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `CREDIT_PACKAGES`, `PLANS`.
  Resolution order: `settings.STAPEL_BILLING` dict → flat Django setting →
  environment variable → default.
- **Configurable catalog**: `catalog.py` defaults can be overridden through
  `STAPEL_BILLING={"CREDIT_PACKAGES": [...], "PLANS": [...]}` (dicts are
  converted to the `CreditPackage` / `PlanCatalogEntry` dataclasses).
  Module-level names `CREDIT_PACKAGES`, `PLANS`, `CREDIT_PACKAGES_BY_SLUG`,
  `PLANS_BY_SLUG` keep working as lazy views; `get_credit_packages()` /
  `get_plans()` are the functional API.
- **Business milestones**: webhook handlers now emit
  `payment.completed` / `subscription.changed` comm actions (inside the
  webhook's atomic block, via the transactional outbox) and send
  `stapel_core.signals.payment_completed` / `subscription_changed` Django
  signals. `payment.completed` is emitted for package purchases,
  initial plan grants and invoice renewals; `subscription.changed` for
  checkout, `customer.subscription.updated/created/deleted`.
- **Idempotent internal debit**: `POST /billing/api/internal/debit` accepts
  an optional `idempotency_key`. It is stored on
  `Transaction.metadata["idempotency_key"]`; a duplicate call for the same
  wallet short-circuits under the wallet row lock and returns the original
  transaction (no migration needed — JSON metadata lookup).
- `py.typed` marker (PEP 561) shipped in package data.

### Changed
- **Stripe keys are read lazily at call time** through the conf layer.
  Previously `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` were frozen at
  import via `os.getenv`, so test/host overrides of the Django settings
  silently did nothing (the `stripe_disabled` fixture passed for the wrong
  reason). The fixture now clears both the settings and the env vars and
  is verified by tests.
- `services.py` checkout/portal/webhook helpers delegate to the configured
  provider; `SubscriptionCancelView` uses `services.cancel_provider_subscription`
  instead of poking the stripe module directly.
- `models.py` references the user model via `settings.AUTH_USER_MODEL`
  instead of importing the concrete `User` class (migration state is
  unchanged — the initial migration already used the swappable dependency).
  `services.py` / `views.py` resolve users via `get_user_model()`.

### Fixed
- `schemas/emits/payment.completed.json` and `subscription.changed.json`:
  `user_id` / `transaction_id` are UUID strings (were wrongly `integer`),
  `current_period_end` is nullable via `type: ["string", "null"]`, and
  `additionalProperties: true` to allow enrichment (`package`, `plan`).

# stapel-billing — contract emission + drift gate (contract-pipeline.md §2-3).
#
# This module emits its OWN contract triad (schema.json + flows.json + errors.json)
# per-module, byte-identical to the monolith aggregate's billing slice, from a
# single-module {billing + core} Django instance mounted at the canonical
# /billing/api/ prefix (see _codegen.py / _codegen_settings.py / codegen_urls.py).
#
# PYTHON must have the module + its deps importable (the workspace venv, or a CI
# venv). The authoritative CI gate is tests/test_contract.py (run under pytest);
# these targets are the dev-loop convenience.
PYTHON ?= python3

.PHONY: contract contract-check

# Emit the contract triad + capabilities.json + llms.txt (the fifth contract
# artifact, stapel_tools.llms_txt) into docs/.
#
# README.md is the SIXTH artifact (tracker #257): assembled by
# stapel_tools.readme from docs/readme.md (the human half — what this module
# is, how to think about it) plus everything emitted above. Badges, version,
# surface counts and doc links are generated, so a release cannot leave them
# behind. Edit docs/readme.md; never README.md.
# LLMS_BUDGET is raised from the 4000-token default DELIBERATELY (0.8.0): the
# module's callable surface grew by a third — credit lots, hold/capture/release
# and three scheduled workers — and the errors section (~700 tokens) is owned by
# stapel-core, so a key added upstream would otherwise turn this release red for
# reasons nothing in this repo can fix. Trim intents before raising it again.
#
# Raised again in 0.11.0, after trimming: the audit wave added twelve callable
# entries — non-provider plan grants (3), debts and partial charges (2), the
# read-only affordability check, the clawback primitive and the three refund
# webhooks that drive it, plus the grant worker. Every one of them is a
# mechanism a consumer must call instead of writing its own, which is exactly
# what this file exists to tell an agent; the intents were cut to one or two
# sentences first, and the remaining ~950 tokens are the surface itself.
#
# Raised again in 0.12.0, by the two entries the account merge adds
# (`merge_wallets`, `merge_idempotency_key`). Both are mechanisms a consumer
# must call instead of writing its own — moving credits by hand is how an
# expiring bundle silently becomes non-expiring cash — so neither belongs
# outside this file. Their intents were written short before the ceiling moved.
#
# Raised again in 0.13.0, by one entry: `reconcile_subscriptions`. It is the
# repair path for subscription rows a webhook wrote wrongly, and an agent that
# does not know it exists writes a shell loop that fixes one column — which is
# the failure this release was opened on. Its intent was cut to six lines
# before the ceiling moved.
#
# Raised again in 0.14.0, by the two failure webhooks
# (`handle_invoice_payment_failed`, `handle_charge_failed`). They are the
# registry entries whose ABSENCE was the release: `invoice.payment_failed` was
# not routed anywhere, so a declined renewal produced no fact, no log line and
# no letter. An agent that cannot see them here writes the handler again, in
# the host, where the next fleet does not get it. Both intents were cut to two
# sentences — the shortest wording that still says when to reach for them —
# before the ceiling moved by 200.
# Raised again in 0.15.0, by eight entries that are one capability between
# them: the manual grant path (`grant_credits`, `resolve_account`) and the
# internal-account policy (`internal.py`'s six). The release exists because
# neither could be found: staff could not get credits without paying, and the
# only grant affordance was an admin action nobody could locate — so an agent
# that cannot see these here will write a shell loop against the wallet table,
# which is the exact failure being closed. Every intent was cut to one or two
# sentences first; the ceiling moved by 500, less than the entries cost.
# Raised again in 0.18.0, by two entries that are one capability: the staff
# mock-purchase path (`simulate_checkout_completed`) and the query that keeps
# it out of revenue (`real_money`). The second is the reason the ceiling moves
# rather than the entries being cut: the obvious filter an agent would write,
# `exclude(metadata__simulated=True)`, ALSO drops every purchase written before
# this release, and the only symptom is a revenue number quietly too low. An
# agent that cannot see `real_money` here writes the wrong query. Both intents
# were trimmed twice first; the ceiling moved by 200.
# Raised again in 0.20.0, by eight entries that are two capabilities: comp
# periods (`extend_subscription` and the three reads around it) and the
# provider-time ordering guard (`provider_event_time`, `note_stale_event`,
# `begin_event`, `consume_stale_event`). Both exist because an agent that
# cannot see them writes the code that broke production: editing
# `current_period_end` for a comp, which the next webhook overwrites, and
# applying lifecycle payloads in DELIVERY order, which is how an `active`
# subscription was reset to `incomplete` and a paying customer was shown the
# paywall. Every intent was cut to one or two sentences first; the ceiling
# moved by 450, less than the entries cost.
# Raised again in 0.21.0, by six entries that are one capability: which plan a
# deployment is actually on. `get_plan`/`plan_slugs`/`plan_rank`/`plan_choices`
# answer plan membership and plan ORDER from the host's configured catalogue —
# the enum an agent reaches for instead (`Plan.values`) describes the ladder
# this library ships and refuses every customer of a host that sells its own —
# and `effective_plan`/`governing_comp_period` answer which plan governs when a
# paid subscription and an operator's comp window are both live. An agent that
# cannot see these writes the gate that shipped in 0.20.0 and could not comp a
# single real customer. Intents were trimmed twice first; the ceiling moved by
# 550, close to what the entries cost.
# Raised again in 0.21.1, by three entries that are one capability: replaying a
# webhook the provider will never send again (`apply_stored_event`,
# `replay_webhook_events`, `replayable_events`). The release exists because a
# real event failed on a column since widened, the provider's ~3-day retry
# window closed, and the stored row became the only copy of a payload that was
# never applied — with nothing in the module able to run it. An agent that
# cannot see these writes the repair by hand in a shell, which re-applies a
# payload without the lock, without the grant claim and without the
# provider-time guard: the two ways this module has already lost a paying
# customer's activation. Intents were trimmed twice first; the ceiling moved by
# 300, less than the entries cost.
# Raised again in 0.26.0, by reference payments: eight operations (create,
# quote, options, lists, refund, callback, mock driver) and their eighteen
# error keys — the errors section is generated from errors.py, and each key
# is a refusal a client must handle by name. One surface entry
# (`poll_payments`) was added and kept to two sentences.
# Raised again for the reference-payments minor, by one header paragraph
# (~210 tokens): the entry points, `ProviderCallInTransaction` (a refusal an
# agent meets the first time it calls them inside `atomic()`), the frozen
# `recipient_name` / `desk_ref` snapshot and the review reasons. Without it
# the file says nothing about the payment path a host is most likely to call.
# Raised again in 0.29.0, by the five route axes (one line each, summaries
# cut to a sentence first) and GET capabilities: measured 9037.
# Raised again for the duplicate-subscription safeguard (0.29.1), by four
# entries: measure_subscription (the read every subscription decision must
# use instead of reconcile_subscriptions), record_/resolve_duplicate_subscription
# (the operator's half of the review) and the settle_plan_checkouts task.
# Each intent was cut to one sentence first; measured 9237.
# Raised again for the plan checkout refusal (0.29.1), by one error key,
# error.409.plan_not_purchasable: a refusal a client must handle by name
# (its params.resolution decides what to offer). No surface entry was
# added; measured 9252.
# Raised again for stapel-core 0.108.0, by its two new error keys
# (error.400.expected_account_invalid, error.409.account_mismatch), which
# every module lists. Nothing of this module was added; measured 9281.
# Raised again for the cancellation survey, by its axis line and its four
# error keys: each is a refusal a client must handle by name. No surface
# entry was added; measured 9386.
LLMS_BUDGET ?= 9400

contract:
	$(PYTHON) -m stapel_billing._codegen --out docs
	$(PYTHON) -m stapel_billing._capabilities --out docs
	$(PYTHON) -m stapel_tools.llms_txt . --budget $(LLMS_BUDGET)
	$(PYTHON) -m stapel_tools.readme .

# Drift gate: regenerate into a temp dir and diff against the committed docs/*.json
# (mirrors the monolith's `make codegen-check` and the frontend's `gen:*:check`).
contract-check:
	@tmp=$$(mktemp -d); \
	$(PYTHON) -m stapel_billing._codegen --out "$$tmp" || { rm -rf "$$tmp"; exit 1; }; \
	$(PYTHON) -m stapel_billing._capabilities --out "$$tmp" || { rm -rf "$$tmp"; exit 1; }; \
	$(PYTHON) -m stapel_tools.llms_txt . --budget $(LLMS_BUDGET) --out "$$tmp" || { rm -rf "$$tmp"; exit 1; }; \
	rc=0; \
	for f in schema.json schema.v2.json flows.json errors.json capabilities.json llms.txt; do \
		if ! diff -q "docs/$$f" "$$tmp/$$f" >/dev/null 2>&1; then \
			echo "DRIFT: docs/$$f is stale — run 'make contract' and commit it"; \
			diff "docs/$$f" "$$tmp/$$f" | head -20; rc=1; \
		fi; \
	done; \
	rm -rf "$$tmp"; \
	$(PYTHON) -m stapel_tools.readme . --check || rc=1; \
	if [ $$rc -eq 0 ]; then echo "contract-check: docs/{schema,schema.v2,flows,errors,capabilities,llms.txt} + README.md up to date"; fi; \
	exit $$rc


.PHONY: migration-lint

# Expand/contract gate for Django migrations (release-management.md §3;
# stapel_tools.migration_lint). Requires stapel-tools importable (the
# workspace venv, or `pip install stapel-tools` once published).
migration-lint:
	$(PYTHON) -m stapel_tools.migration_lint . --strict

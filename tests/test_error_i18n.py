"""Localized error catalogs (``translations/errors.<lang>.json``) + provenance gate.

i18n-shipping.md §5 / wave 2. stapel-billing applies the *reference*
``stapel_core.i18n`` catalog contour to the ``errors`` domain — piloted in
stapel-auth (wave 1) — 1:1: the en canon lives in ``errors.py``
(``register_service_errors``), each target language ships
as a flat ``translations/errors.<lang>.json`` catalog with a shared ``translations/.state.json``
provenance sidecar, and :func:`check_translation_catalogs` gates coverage,
staleness, params and byte-stability.

Provenance of the localized values (honest, per §5):

* the bulk is **seeded** from the already-curated ``stapel-translate`` builtin
  fixtures (``origin: seed:stapel-builtin``) — requirement 5 ("clients don't
  spend tokens") met by copying the paid-for corpus, not re-running an LLM;
* the handful of keys the fixtures do not cover are **machine translations**
  recorded here per language in :data:`_MACHINE` and written with
  ``origin: llm`` (unreviewed — the gate's W-counter). In a live deployment
  ``translate_catalogs --domain errors --lang <lang> --llm`` produces these
  through the ``STAPEL_I18N["TRANSLATOR"]`` comm seam; offline they come from
  that map so the module regenerates deterministically without a live LLM.

Adding a language is a three-line change here: append the tag to
:data:`LANGUAGES`, add its ``_MACHINE_<TAG>`` table for whatever the corpus
misses, and regenerate. Everything else — the catalog, the provenance sidecar,
the reference doc, the gate — follows.

Regenerate after adding/changing an error key or a translation:

    STAPEL_REGEN_ERROR_I18N=1 python -m pytest tests/test_error_i18n.py::test_regen

then commit ``translations/errors.<lang>.json`` + ``translations/.state.json``
+ ``docs/errors.<lang>.md``. Without the env var the same module is the CI gate.
"""
import io
import os
from pathlib import Path

from django.core.management import call_command

from stapel_core.i18n import (
    check_translation_catalogs,
    source_texts,
    summarize,
    translate_catalog,
)
from stapel_core.i18n.catalogs import load_catalog_file

REPO = Path(__file__).resolve().parent.parent
TRANSLATIONS = REPO / "translations"
DOCS = REPO / "docs"
#: Languages this module ships error catalogs in. en is the canon (the
#: registry literals); every other tag needs a catalog + a docs page.
LANGUAGES = ["en", "ru", "es"]
#: The languages that need a catalog — everything but the source language.
TARGET_LANGUAGES = [lang for lang in LANGUAGES if lang != "en"]

#: stapel-translate builtin fixtures (the curated seed corpus). Overridable for
#: an out-of-tree checkout via STAPEL_TRANSLATE_FIXTURES.
_FIXTURES = Path(
    os.environ.get(
        "STAPEL_TRANSLATE_FIXTURES",
        REPO.parent / "stapel-translate" / "fixtures" / "builtin",
    )
)

#: Machine translations (origin: llm) of the billing-only error keys the
#: builtin fixtures do not cover. All param-free; edit here + regen when the
#: en changes.
_MACHINE_RU = {
    "error.400.redirect_url_not_configured":
        "redirect_url не передан в запросе, а запасной URL не настроен.",
    "error.400.redirect_url_not_allowed":
        "Origin этого URL перенаправления не входит в список разрешённых "
        "для данной установки.",
    "error.400.payment_items_invalid":
        "Платёж должен содержать от 1 до 50 различных позиций.",
    "error.400.payment_items_mixed":
        "Эти позиции относятся к разным получателям или валютам и не могут быть оплачены вместе.",
    "error.400.reference_type_unknown":
        "Этот вид позиции нельзя оплатить здесь.",
    "error.400.payment_method_unavailable":
        "Этот способ оплаты недоступен для данного получателя.",
    "error.400.idempotency_key_invalid":
        "Требуется ключ идемпотентности длиной до 255 символов.",
    "error.400.settlement_status_invalid":
        "Неизвестный статус зачёта.",
    "error.400.mock_outcome_invalid":
        "Неизвестный исход тестового платежа.",
    "error.403.payments_forbidden":
        "Вы не можете просматривать эти платежи или управлять ими.",
    "error.404.payment_not_found":
        "Платёж не найден.",
    "error.409.reference_not_payable":
        "Одну или несколько позиций сейчас нельзя оплатить.",
    "error.409.payments_unavailable":
        "Онлайн-оплата для этого получателя недоступна.",
    "error.409.payment_amount_changed":
        "Сумма к оплате изменилась; подтвердите новую сумму.",
    "error.409.idempotency_key_reused":
        "Этот ключ идемпотентности уже использован для другого запроса.",
    "error.409.payment_not_refundable":
        "Вернуть можно только успешный платёж.",
    "error.409.refund_amount_invalid":
        "Сумма возврата превышает доступную к возврату.",
    "error.409.payment_not_submitted":
        "Платёж ещё не передан платёжному провайдеру.",
    "error.502.payment_provider_unavailable":
        "Платёжный провайдер не ответил; повторите запрос с тем же ключом идемпотентности.",
    "error.503.quote_unavailable":
        "Сейчас не удалось определить сумму к оплате.",
    "error.400.payment_items_single_only":
        "Одну из этих позиций можно оплатить только отдельно.",
    "error.501.credit_purchases_disabled":
        "В этом сервисе нельзя купить кредиты.",
    "error.409.plan_not_purchasable":
        "Этот тариф сейчас нельзя купить.",
}

_MACHINE_ES = {
    "error.400.redirect_url_not_configured":
        "No se ha proporcionado la URL de redirección y no hay ninguna "
        "alternativa configurada.",
    "error.400.redirect_url_not_allowed":
        "El origen de esta URL de redirección no está en la lista de "
        "permitidos de esta instalación.",
    "error.400.payment_items_invalid":
        "El pago debe incluir entre 1 y 50 conceptos distintos.",
    "error.400.payment_items_mixed":
        "Estos conceptos pertenecen a destinatarios o monedas distintos y no pueden pagarse juntos.",
    "error.400.reference_type_unknown":
        "Este tipo de concepto no se puede pagar aquí.",
    "error.400.payment_method_unavailable":
        "Este método de pago no está disponible para este destinatario.",
    "error.400.idempotency_key_invalid":
        "Se requiere una clave de idempotencia de hasta 255 caracteres.",
    "error.400.settlement_status_invalid":
        "Estado de liquidación desconocido.",
    "error.400.mock_outcome_invalid":
        "Resultado de pago simulado desconocido.",
    "error.403.payments_forbidden":
        "No puede ver ni gestionar estos pagos.",
    "error.404.payment_not_found":
        "Pago no encontrado.",
    "error.409.reference_not_payable":
        "Uno o más conceptos no se pueden pagar en este momento.",
    "error.409.payments_unavailable":
        "El pago en línea no está disponible para este destinatario.",
    "error.409.plan_not_purchasable":
        "Este plan no se puede comprar en este momento.",
    "error.409.payment_amount_changed":
        "El importe a pagar ha cambiado; confirme el nuevo importe.",
    "error.409.idempotency_key_reused":
        "Esta clave de idempotencia ya se usó para otra solicitud.",
    "error.409.payment_not_refundable":
        "Solo se puede reembolsar un pago completado.",
    "error.409.refund_amount_invalid":
        "El importe del reembolso supera lo que aún se puede reembolsar.",
    "error.409.payment_not_submitted":
        "El pago aún no ha llegado al proveedor.",
    "error.502.payment_provider_unavailable":
        "El proveedor de pagos no respondió; reintente con la misma clave de idempotencia.",
    "error.503.quote_unavailable":
        "No se pudo determinar el importe a pagar en este momento.",
    "error.400.payment_items_single_only":
        "Uno de estos conceptos solo puede pagarse por separado.",
    "error.501.credit_purchases_disabled":
        "En este servicio no se pueden comprar créditos.",
}

#: language -> machine-translation table, consulted for the keys the
#: curated corpus does not carry. Values land as ``origin: llm``.
_MACHINE = {"ru": _MACHINE_RU, "es": _MACHINE_ES}


class _DictTranslator:
    """Offline translator seam — returns fixed machine translations by key."""

    def __init__(self, table):
        self._table = table

    def translate(self, entries, source_language, target_language):
        return {k: self._table[k] for k in entries if k in self._table}


def _seed_from_fixtures(lang: str) -> dict[str, str]:
    """Flat ``{error.*: text}`` seed from the builtin fixtures for *lang*."""
    import json

    path = _FIXTURES / f"{lang}.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        k: v for k, v in data.items()
        if isinstance(k, str) and k.startswith("error.")
        and isinstance(v, str) and v
    }


def _regen(lang: str):
    """Materialize one target-language catalog from corpus + machine map."""
    return translate_catalog(
        "errors", lang, TRANSLATIONS,
        source_texts=source_texts("errors"),
        seed=_seed_from_fixtures(lang),
        seed_label="stapel-builtin",
        llm=True,
        translator=_DictTranslator(_MACHINE.get(lang, {})),
    )


def test_regen():
    """Regenerate (env-gated) or assert every catalog is a no-op regen (drift)."""
    if os.environ.get("STAPEL_REGEN_ERROR_I18N"):
        for lang in TARGET_LANGUAGES:
            result = _regen(lang)
            assert not result.missing, f"{lang}: still missing: {result.missing}"
        for lang in LANGUAGES:
            call_command("generate_error_docs", "--lang", lang,
                         "--out", str(DOCS), "--translations", str(TRANSLATIONS),
                         stdout=io.StringIO())
        return

    # Drift gate: regenerating in place (kept, since committed hashes match) must
    # not change any committed catalog.
    for lang in TARGET_LANGUAGES:
        path = TRANSLATIONS / f"errors.{lang}.json"
        before = path.read_bytes()
        _regen(lang)
        assert path.read_bytes() == before, (
            f"errors.{lang}.json drifted — run "
            f"STAPEL_REGEN_ERROR_I18N=1 pytest tests/test_error_i18n.py::test_regen"
        )


def test_catalog_gate_green():
    """E: missing / stale / params-mismatch / not-byte-stable — all zero."""
    issues = check_translation_catalogs(
        "errors", TRANSLATIONS,
        source_texts=source_texts("errors"),
        languages=LANGUAGES,
    )
    errors, _warnings = summarize(issues)
    blocking = [i for i in issues if i.level == "error"]
    assert not blocking, "\n".join(f"[{i.code}] {i.message}" for i in blocking)
    assert errors == 0


def test_every_language_covers_every_key_this_module_owns():
    """Coverage is scoped to OWNERSHIP (stapel-core 0.22.0).

    Core ships its own catalogs now and the loader merges the owner's, so a
    module that also translated core's keys was maintaining a second, drifting
    copy of them — the gate calls that ``foreign`` and fails on it. What this
    module still answers for is every key it owns, in every target language.
    """
    from stapel_core.i18n import owned_keys, owner_of_dir, source_owners

    source = owned_keys(
        source_texts("errors"),
        source_owners("errors"),
        owner_of_dir(TRANSLATIONS),
    )
    for lang in TARGET_LANGUAGES:
        catalog = load_catalog_file(TRANSLATIONS / f"errors.{lang}.json")
        missing = [k for k in source if k not in catalog]
        assert not missing, (
            f"{lang} catalog missing {len(missing)} key(s): {missing[:8]}"
        )


def test_translations_preserve_placeholders():
    """Every localized text keeps exactly the canon's ``{param}`` slots (§3)."""
    from stapel_core.i18n.domains import params_of

    source = source_texts("errors")
    for lang in TARGET_LANGUAGES:
        catalog = load_catalog_file(TRANSLATIONS / f"errors.{lang}.json")
        for key, text in catalog.items():
            if key in source:
                assert set(params_of(text)) == set(params_of(source[key])), \
                    f"{lang}: {key}"


def test_error_reference_matches_a_fresh_regeneration(tmp_path):
    """The committed reference is what the generator produces TODAY.

    ``test_error_docs_exist_for_every_language`` reads the committed file, so a
    reference that had stopped being reproducible stayed green: dropping the
    core-owned duplicates blanked those rows to ``_(en)_`` on the next
    regeneration, and nothing said so until somebody regenerated. stapel-core
    0.23.1 taught the reader to resolve a key this module does not own from its
    owner's catalog; this compares the bytes instead of trusting the file.
    """
    for lang in LANGUAGES:
        call_command("generate_error_docs", "--lang", lang, "--out", str(tmp_path),
                     "--translations", str(TRANSLATIONS), stdout=io.StringIO())
        assert (tmp_path / f"errors.{lang}.md").read_bytes() == \
            (DOCS / f"errors.{lang}.md").read_bytes(), (
                f"docs/errors.{lang}.md is stale — run "
                f"STAPEL_REGEN_ERROR_I18N=1 pytest tests/test_error_i18n.py::test_regen"
            )


def test_error_docs_exist_for_every_language():
    for lang in LANGUAGES:
        path = DOCS / f"errors.{lang}.md"
        assert path.is_file(), f"missing {path}"
    for lang in TARGET_LANGUAGES:
        assert "_(en)_" not in (DOCS / f"errors.{lang}.md").read_text(), (
            f"{lang} error reference has en-fallback rows — "
            f"the {lang} catalog is incomplete"
        )

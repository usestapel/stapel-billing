# Errors — Русский

`84` error keys. Canonical texts live in the code (`register_service_errors`); localized texts in `translations/errors.ru.json`.

| Код | Статус | Параметры | Действие | Текст |
|---|---|---|---|---|
| `error.400.amount_invalid` | 400 | — | `fix_input` | Сумма должна быть положительным целым числом |
| `error.400.bad_request` | 400 | — | `fix_input` | Некорректный запрос |
| `error.400.cancellation_comment_too_long` | 400 | `max_length` | `fix_input` | Максимальная длина комментария в символах: {max_length} |
| `error.400.cancellation_comment_too_short` | 400 | `min_length` | `fix_input` | Минимальная длина комментария в символах: {min_length} |
| `error.400.cancellation_reason_invalid` | 400 | — | `fix_input` | Неизвестная причина отмены |
| `error.400.cancellation_survey_required` | 400 | — | `fix_input` | Выберите причину отмены |
| `error.400.captcha_invalid` | 400 | — | `retry` | Проверка капчи не пройдена. Пожалуйста, попробуйте ещё раз. |
| `error.400.captcha_required` | 400 | — | `retry` | Требуется токен капчи. |
| `error.400.expected_list` | 400 | — | `fix_input` | Ожидался список элементов |
| `error.400.field.blank` | 400 | `field` | `fix_input` | Поле «{field}» не может быть пустым |
| `error.400.field.does_not_exist` | 400 | `field` | `fix_input` | «{field}» не существует |
| `error.400.field.invalid` | 400 | `field` | `fix_input` | Поле «{field}» содержит недопустимое значение |
| `error.400.field.invalid_choice` | 400 | `field` | `fix_input` | Недопустимый вариант для поля «{field}» |
| `error.400.field.max_length` | 400 | `field`, `max_length` | `fix_input` | Поле «{field}» должно содержать не более {max_length} символов |
| `error.400.field.max_value` | 400 | `field`, `max_value` | `fix_input` | Значение поля «{field}» должно быть не больше {max_value} |
| `error.400.field.min_length` | 400 | `field`, `min_length` | `fix_input` | Поле «{field}» должно содержать не менее {min_length} символов |
| `error.400.field.min_value` | 400 | `field`, `min_value` | `fix_input` | Значение поля «{field}» должно быть не меньше {min_value} |
| `error.400.field.null` | 400 | `field` | `fix_input` | Поле «{field}» не может быть null |
| `error.400.field.required` | 400 | `field` | `fix_input` | Поле «{field}» обязательно |
| `error.400.field.unique` | 400 | `field` | `fix_input` | Значение поля «{field}» должно быть уникальным |
| `error.400.idempotency_key_invalid` | 400 | — | `bug` | Требуется ключ идемпотентности длиной до 255 символов. |
| `error.400.invalid_ad_id` | 400 | — | `fix_input` | Недопустимый идентификатор объявления |
| `error.400.invalid_package` | 400 | — | `fix_input` | Недопустимый пакет кредитов |
| `error.400.invalid_plan` | 400 | — | `fix_input` | Недопустимый план подписки |
| `error.400.invalid_stripe_signature` | 400 | — | `contact_support` | Недействительная подпись вебхука Stripe |
| `error.400.invalid_webhook_payload` | 400 | — | `contact_support` | Недопустимые данные вебхука Stripe |
| `error.400.mock_outcome_invalid` | 400 | — | `fix_input` | Неизвестный исход тестового платежа. |
| `error.400.payment_items_invalid` | 400 | — | `fix_input` | Платёж должен содержать от 1 до 50 различных позиций. |
| `error.400.payment_items_mixed` | 400 | — | `fix_input` | Эти позиции относятся к разным получателям или валютам и не могут быть оплачены вместе. |
| `error.400.payment_items_single_only` | 400 | — | `fix_input` | Одну из этих позиций можно оплатить только отдельно. |
| `error.400.payment_method_unavailable` | 400 | — | `fix_input` | Этот способ оплаты недоступен для данного получателя. |
| `error.400.redirect_url_not_allowed` | 400 | — | `contact_support` | Origin этого URL перенаправления не входит в список разрешённых для данной установки. |
| `error.400.redirect_url_not_configured` | 400 | — | `contact_support` | redirect_url не передан в запросе, а запасной URL не настроен. |
| `error.400.reference_type_unknown` | 400 | — | `bug` | Этот вид позиции нельзя оплатить здесь. |
| `error.400.settlement_status_invalid` | 400 | — | `bug` | Неизвестный статус зачёта. |
| `error.400.too_many_ids` | 400 | `requested`, `limit` | `fix_input` | Слишком много идентификаторов: запрошено {requested}, максимум {limit} за один запрос |
| `error.400.validation_error` | 400 | — | `fix_input` | Ошибка валидации |
| `error.400.verification_failed` | 400 | — | `verify` | Проверка не пройдена |
| `error.400.verification_invalid_factor` | 400 | — | `verify` | Этот способ подтверждения недоступен |
| `error.401.unauthorized` | 401 | — | `reauthenticate` | Требуется аутентификация |
| `error.402.insufficient_credits` | 402 | — | `fix_input` | Недостаточно кредитов |
| `error.402.payment_required` | 402 | — | `retry` | Требуется оплата |
| `error.403.delegation_scope` | 403 | — | `bug` | Делегированный доступ не распространяется на этот запрос |
| `error.403.forbidden` | 403 | — | `retry` | У вас нет прав для выполнения этого действия |
| `error.403.forbidden_billing` | 403 | — | `contact_support` | Доступ запрещён: нельзя управлять этим платёжным аккаунтом |
| `error.403.network_blocked` | 403 | — | `contact_support` | Запросы из этой сети не разрешены. |
| `error.403.payments_forbidden` | 403 | — | `contact_support` | Вы не можете просматривать эти платежи или управлять ими. |
| `error.403.verification_enrollment_required` | 403 | — | `verify` | Требуется регистрация фактора подтверждения. |
| `error.403.verification_required` | 403 | — | `verify` | Требуется дополнительная проверка |
| `error.404.ad_not_found` | 404 | — | `retry` | Объявление не найдено |
| `error.404.not_found` | 404 | — | `retry` | Запрошенный ресурс не найден |
| `error.404.payment_not_found` | 404 | — | `fix_input` | Платёж не найден. |
| `error.404.subscription_not_found` | 404 | — | `fix_input` | Подписка не найдена |
| `error.404.transaction_not_found` | 404 | — | `fix_input` | Транзакция не найдена |
| `error.404.verification_challenge_not_found` | 404 | — | `verify` | Запрос на подтверждение не найден или истёк |
| `error.404.wallet_not_found` | 404 | — | `fix_input` | Кошелёк не найден |
| `error.405.method_not_allowed` | 405 | — | `retry` | Метод не разрешён |
| `error.406.not_acceptable` | 406 | — | `retry` | Недопустимый формат ответа |
| `error.408.request_timeout` | 408 | — | `retry` | Время ожидания запроса истекло |
| `error.409.conflict` | 409 | — | `fix_input` | Ресурс уже существует |
| `error.409.duplicate_webhook_event` | 409 | — | `retry` | Событие Stripe уже обработано |
| `error.409.idempotency_key_reused` | 409 | — | `bug` | Этот ключ идемпотентности уже использован для другого запроса. |
| `error.409.no_billing_account` | 409 | — | `verify` | Платёжного аккаунта для управления пока нет |
| `error.409.payment_amount_changed` | 409 | — | `verify` | Сумма к оплате изменилась; подтвердите новую сумму. |
| `error.409.payment_not_refundable` | 409 | — | `verify` | Вернуть можно только успешный платёж. |
| `error.409.payment_not_submitted` | 409 | — | `wait_and_retry` | Платёж ещё не передан платёжному провайдеру. |
| `error.409.payments_unavailable` | 409 | — | `contact_support` | Онлайн-оплата для этого получателя недоступна. |
| `error.409.plan_not_purchasable` | 409 | — | `verify` | Этот тариф сейчас нельзя купить. |
| `error.409.reference_not_payable` | 409 | — | `verify` | Одну или несколько позиций сейчас нельзя оплатить. |
| `error.409.refund_amount_invalid` | 409 | — | `fix_input` | Сумма возврата превышает доступную к возврату. |
| `error.409.subscription_not_paid` | 409 | — | `verify` | Нет платной подписки, которую можно отменить |
| `error.410.gone` | 410 | — | `retry` | Ресурс был безвозвратно удалён |
| `error.413.payload_too_large` | 413 | — | `retry` | Тело запроса слишком большое |
| `error.415.unsupported_media_type` | 415 | — | `retry` | Неподдерживаемый тип данных |
| `error.422.unprocessable_entity` | 422 | — | `wait_and_retry` | Невозможно обработать данные запроса |
| `error.423.locked` | 423 | — | `wait_and_retry` | Ресурс заблокирован |
| `error.423.verification_locked` | 423 | — | `wait_and_retry` | Слишком много неудачных попыток — подтверждение заблокировано |
| `error.429.rate_limit` | 429 | `retry_after_display`, `retry_after`, `retry_after_minutes` | `wait_and_retry` | Слишком много попыток. Повторите попытку через {retry_after_display} ({retry_after} с, около {retry_after_minutes} мин). |
| `error.429.too_many_requests` | 429 | — | `wait_and_retry` | Слишком много запросов. Пожалуйста, повторите попытку позже. |
| `error.500.internal` | 500 | — | `contact_support` | Что-то пошло не так |
| `error.501.credit_purchases_disabled` | 501 | — | `contact_support` | В этом сервисе нельзя купить кредиты. |
| `error.502.payment_provider_unavailable` | 502 | — | `retry` | Платёжный провайдер не ответил; повторите запрос с тем же ключом идемпотентности. |
| `error.503.mandate_unavailable` | 503 | — | `retry` | Не удалось проверить доступ к рабочему пространству |
| `error.503.quote_unavailable` | 503 | — | `wait_and_retry` | Сейчас не удалось определить сумму к оплате. |

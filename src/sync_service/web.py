from __future__ import annotations

import gzip
import hmac
import re
import threading
from datetime import datetime, timezone
from html import escape
from json import dumps, loads
from pathlib import Path
from socketserver import ThreadingMixIn
from time import monotonic
from typing import Any
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIServer, make_server

from .category_sync import CategorySyncConfig
from .change_log import ChangeLog
from .config import Settings
from .error_log import ErrorLog
from .import_file import compare_catalogs, csv_bytes, rows_for_codes, xlsx_bytes
from .moysklad import MoySkladClient
from .novicloud import NovicloudClient
from .ozon_order_sync import PendingPostings, handle_webhook_notification
from .planfix_client import PlanFixClient
from .planfix_contact_sync import NotACompany, sync_contact
from .planfix_log import PlanFixSyncLog
from .planfix_new_goods import launch_new_product_tasks
from .review_rules import ReviewRulesStore
from .review_worker import handle_new_question
from .shift_closer import ShiftCloseLog, list_open_shifts
from .shopify_order_sync import process_new_order as process_new_shopify_order
from .shopify_order_sync import verify_webhook_signature as verify_shopify_webhook_signature
from .shopify_sync import ShopifySyncLog
from .shopify_warehouses import ShopifyWarehouseConfig, available_warehouses
from .sync_log import SyncLog
from .telegram_client import TelegramClient
from .tilda_label_sync import label_signature
from .tilda_order_sync import TildaOrderQueue, has_valid_key, is_test_request, order_id_of, parse_webhook_body, process_queued, redact_key
from .tilda_stock_sync import STOCK_JSON_PATH
from .yandex_market import YandexMarketClient
from .yandex_delivery_client import YandexDeliveryClient
from .yandex_market_order_sync import LABEL_LINK_CAMPAIGNS, handle_order_cancelled, label_link_signature, notify_courier_arrived, process_new_order, retry_label_if_missing, sync_order_delivery_state
from .yandex_market_sync import YandexMarketSyncLog
from .yandex_market_webhook import handle_notification, is_allowed_ip


def _read_json_body(environ) -> dict:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    raw = environ["wsgi.input"].read(length) if length else b""
    return loads(raw.decode("utf-8")) if raw else {}


def _read_form_body(environ) -> dict[str, str]:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    raw = environ["wsgi.input"].read(length) if length else b""
    parsed = parse_qs(raw.decode("utf-8"))
    return {key: values[0] for key, values in parsed.items() if values}


def _yandex_market_notification_response() -> bytes:
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dumps({"version": "1.0.0", "name": "Varvikas sync service", "time": now}, ensure_ascii=False).encode("utf-8")


def _client_ip(environ) -> str:
    """The real client IP, accounting for the Caddy reverse proxy in front.

    Caddy appends the peer IP it saw to X-Forwarded-For rather than trusting
    whatever a client sent, so the *last* entry is the one Caddy itself
    observed — safe to trust. A client-supplied first entry is not (that's
    exactly what an attacker would spoof), so it's never used.
    """
    forwarded = environ.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return environ.get("REMOTE_ADDR", "")


LABEL_PATH_PATTERN = re.compile(r"/labels/(\d+)/(\d+)/([0-9a-f]{32})\.pdf")


def _yandex_market_label(path, start_response):
    """The label PDF linked from a MoySklad order (see
    yandex_market_order_sync.LABEL_LINK_CAMPAIGNS), fetched from Market on
    every open rather than stored here. Only signed links for those
    campaigns are served — this route has no other auth."""
    settings = Settings.from_env()
    match = LABEL_PATH_PATTERN.fullmatch(path)
    if (
        match is None
        or match.group(1) not in LABEL_LINK_CAMPAIGNS
        or not hmac.compare_digest(match.group(3), label_link_signature(match.group(1), match.group(2), settings.yandex_market_api_key))
    ):
        start_response("404 Not Found", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Not found"]
    campaign_id, order_id = match.group(1), match.group(2)
    yandex = YandexMarketClient(base_url=settings.yandex_market_base_url, api_key=settings.yandex_market_api_key, business_id=settings.yandex_market_business_id)
    try:
        label_pdf = yandex.get_order_label(int(order_id), campaign_id=campaign_id)
    finally:
        yandex.close()
    start_response("200 OK", [("Content-Type", "application/pdf"), ("Content-Disposition", f'inline; filename="{order_id}.pdf"')])
    return [label_pdf]


SITE_LABEL_PATH_PATTERN = re.compile(r"/labels/site/([0-9A-Za-z-]+)/([0-9a-f]{32})\.pdf")


def _site_label(path, start_response):
    """Яндекс Доставка label of a protsvetnoy.com order, linked from its
    MoySklad order (see tilda_label_sync) — fetched live on every open."""
    settings = Settings.from_env()
    match = SITE_LABEL_PATH_PATTERN.fullmatch(path)
    if match is None or not settings.yandex_delivery_api_key or not hmac.compare_digest(match.group(2), label_signature(match.group(1), settings.yandex_delivery_api_key)):
        start_response("404 Not Found", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Not found"]
    delivery = YandexDeliveryClient(api_key=settings.yandex_delivery_api_key)
    try:
        label_pdf = delivery.label(match.group(1))
    finally:
        delivery.close()
    start_response("200 OK", [("Content-Type", "application/pdf"), ("Content-Disposition", f'inline; filename="{match.group(1)}.pdf"')])
    return [label_pdf]


def _yandex_market_webhook(environ, start_response):
    """Receives Yandex Market push notifications (orders, returns, chats, ...).

    No signature scheme exists for these — Yandex documents source-IP
    filtering as the only verification, so that's enforced here. Every
    notification is logged; ORDER_CREATED additionally creates the MoySklad
    order, confirms assembly, and sends the shipping label to Telegram
    (see _handle_new_order / process_new_order); ORDER_STATUS_UPDATED mirrors
    the delivery status onto the MoySklad order's state (see
    _handle_order_status_update / sync_order_delivery_state); QUESTION_CREATED
    drafts and sends that one question to the reviews approval chat right
    away instead of waiting for review_worker's next ~30-min poll tick (see
    _handle_new_question / review_worker.handle_new_question).
    """
    if not is_allowed_ip(_client_ip(environ)):
        start_response("403 Forbidden", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"IP not allowed"]
    try:
        notification = _read_json_body(environ)
        if not isinstance(notification, dict) or not notification.get("notificationType"):
            raise ValueError("missing notificationType")
    except Exception as error:
        ErrorLog().log_exception("yandex_market_webhook", error, context="Некорректное уведомление Яндекс.Маркета")
        payload = dumps({"error": {"type": "WRONG_EVENT_FORMAT", "message": str(error)}}, ensure_ascii=False).encode("utf-8")
        start_response("400 Bad Request", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    log = YandexMarketSyncLog()
    try:
        handle_notification(log, notification)
        if notification.get("notificationType") == "ORDER_CREATED":
            _handle_new_order(notification, log)
        elif notification.get("notificationType") == "ORDER_STATUS_UPDATED":
            _handle_order_status_update(notification, log)
        elif notification.get("notificationType") == "QUESTION_CREATED":
            _handle_new_question(notification)
    except Exception as error:
        ErrorLog().log_exception("yandex_market_webhook", error, context=f"Ошибка обработки уведомления {notification.get('notificationType')}")
        payload = dumps({"error": {"type": "UNKNOWN", "message": "internal error"}}, ensure_ascii=False).encode("utf-8")
        start_response("500 Internal Server Error", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
    return [_yandex_market_notification_response()]


def _handle_new_order(notification: dict, log: YandexMarketSyncLog) -> None:
    """Create the MoySklad order, confirm assembly on Yandex Market, send the
    label to Telegram. Any failure propagates to the webhook's own handler,
    which logs it and answers 500 so Market retries the notification later —
    safe because process_new_order is idempotent on the order's existence."""
    settings = Settings.from_env()
    moysklad = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
    yandex = YandexMarketClient(base_url=settings.yandex_market_base_url, api_key=settings.yandex_market_api_key, business_id=settings.yandex_market_business_id)
    telegram = TelegramClient(bot_token=settings.telegram_bot_token, proxy=settings.telegram_proxy_url) if settings.telegram_bot_token else None
    try:
        process_new_order(
            order_id=int(notification["orderId"]),
            campaign_id=int(notification["campaignId"]),
            moysklad=moysklad,
            yandex=yandex,
            telegram=telegram,
            telegram_chat_id=settings.telegram_label_chat_id,
            log=log,
            label_link_secret=settings.yandex_market_api_key,
        )
    finally:
        moysklad.close()
        yandex.close()
        if telegram is not None:
            telegram.close()


def _handle_order_status_update(notification: dict, log: YandexMarketSyncLog) -> None:
    """CANCELLED moves the MoySklad order to "Отменен" (releasing its
    reserve) and notifies Telegram (see handle_order_cancelled). Every other
    status mirrors DELIVERY/DELIVERED onto the MoySklad order's state, and
    uses the opportunity to notice — and retry — a label that never got
    confirmed sent (see retry_label_if_missing); that retry is skipped for a
    cancelled order, since sending a label for it would make no sense."""
    settings = Settings.from_env()
    order_id = int(notification["orderId"])
    campaign_id = int(notification["campaignId"])
    status = notification.get("status")
    moysklad = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
    yandex = YandexMarketClient(base_url=settings.yandex_market_base_url, api_key=settings.yandex_market_api_key, business_id=settings.yandex_market_business_id)
    telegram = TelegramClient(bot_token=settings.telegram_bot_token, proxy=settings.telegram_proxy_url) if settings.telegram_bot_token else None
    try:
        if status == "CANCELLED":
            handle_order_cancelled(
                order_id=order_id,
                campaign_id=campaign_id,
                substatus=notification.get("substatus"),
                moysklad=moysklad,
                telegram=telegram,
                telegram_chat_id=settings.telegram_label_chat_id,
                log=log,
            )
            return
        sync_order_delivery_state(
            order_id=order_id,
            status=status,
            substatus=notification.get("substatus"),
            moysklad=moysklad,
            log=log,
        )
        notify_courier_arrived(
            order_id=order_id,
            campaign_id=campaign_id,
            status=status,
            substatus=notification.get("substatus"),
            telegram=telegram,
            telegram_chat_id=settings.telegram_label_chat_id,
            log=log,
        )
        retry_label_if_missing(
            order_id=order_id,
            campaign_id=campaign_id,
            moysklad=moysklad,
            yandex=yandex,
            telegram=telegram,
            telegram_chat_id=settings.telegram_label_chat_id,
            log=log,
            label_link_secret=settings.yandex_market_api_key,
        )
    finally:
        moysklad.close()
        yandex.close()
        if telegram is not None:
            telegram.close()


def _handle_new_question(notification: dict) -> None:
    """Uses the reviews journal (data/review_sync.sqlite3), not the orders
    one this webhook otherwise logs into — review_worker's poll/reply
    workers and this fast path share that file so the same draft_sent dedup
    applies regardless of which one drafted a given question first."""
    settings = Settings.from_env()
    log = YandexMarketSyncLog("data/review_sync.sqlite3")
    handle_new_question(question_id=int(notification["questionId"]), settings=settings, log=log)


def _shopify_order_webhook(environ, start_response):
    """Receives Shopify's orders/create webhook and creates the matching
    MoySklad customerorder (see process_new_shopify_order). Authenticity is
    checked via the X-Shopify-Hmac-Sha256 signature (Shopify has no source-IP
    allowlist, unlike Yandex Market) — the raw body bytes are needed for that,
    so this reads them directly rather than through _read_json_body.
    """
    settings = Settings.from_env()
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    raw_body = environ["wsgi.input"].read(length) if length else b""
    signature = environ.get("HTTP_X_SHOPIFY_HMAC_SHA256", "")
    if not verify_shopify_webhook_signature(raw_body, signature, settings.shopify_api_secret):
        start_response("401 Unauthorized", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"invalid signature"]

    log = ShopifySyncLog()
    try:
        order = loads(raw_body.decode("utf-8")) if raw_body else {}
        if not isinstance(order, dict):
            raise ValueError("Shopify order payload is not a JSON object")
    except Exception as error:
        ErrorLog().log_exception("shopify_order_webhook", error, context="Некорректный payload заказа Shopify")
        start_response("400 Bad Request", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"bad request"]

    moysklad = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
    try:
        process_new_shopify_order(order=order, moysklad=moysklad, log=log)
    except Exception as error:
        ErrorLog().log_exception("shopify_order_webhook", error, context=f"Ошибка обработки заказа Shopify {order.get('name')}")
        start_response("500 Internal Server Error", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"internal error"]
    finally:
        moysklad.close()
    start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8")])
    return [b"ok"]


def _ozon_webhook(environ, start_response):
    """Receives OZON's push notifications (TYPE_NEW_POSTING, TYPE_PING, ...).

    OZON has no signature or IP allowlist for these (confirmed — unlike
    Yandex Market's IP check or Shopify's HMAC), so this accepts any POST;
    the worst a forged request can do is queue a bogus posting_number, which
    just fails to resolve via posting_details and gets dropped after
    MAX_ATTEMPTS — no MoySklad/OZON side effect either way.

    Must answer within 5 seconds or OZON auto-suspends all notifications, so
    this only logs "new posting seen" and returns — the actual ship/label/
    Telegram work happens in the separate ozon-order-sync-worker loop.
    """
    try:
        notification = _read_json_body(environ)
        if not isinstance(notification, dict):
            raise ValueError("OZON webhook payload is not a JSON object")
    except Exception as error:
        ErrorLog().log_exception("ozon_webhook", error, context="Некорректное уведомление OZON")
        start_response("400 Bad Request", [("Content-Type", "application/json; charset=utf-8")])
        return [dumps({"error": {"code": "ERROR_PARAMETER_VALUE_MISSED", "message": str(error)}}, ensure_ascii=False).encode("utf-8")]

    queue = PendingPostings()
    log = YandexMarketSyncLog("data/ozon_sync.sqlite3")
    try:
        response_body = handle_webhook_notification(notification, queue, log)
    except Exception as error:
        ErrorLog().log_exception("ozon_webhook", error, context=f"Ошибка обработки уведомления {notification.get('message_type')}")
        start_response("500 Internal Server Error", [("Content-Type", "application/json; charset=utf-8")])
        return [dumps({"error": {"code": "ERROR_UNKNOWN", "message": "internal error"}}, ensure_ascii=False).encode("utf-8")]
    payload = dumps(response_body, ensure_ascii=False).encode("utf-8")
    start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
    return [payload]


def _planfix_webhook(environ, start_response):
    """Receives the PlanFix "Отправить в МойСклад" task button's HTTP
    request — a company contact gets created or updated as a МойСклад
    контрагент, keyed on a MoySkladID PlanFix already stores on the contact
    (that write-back is configured on the button itself in PlanFix, not
    here — it parses this response's JSON into its own fields, so the
    response field names below are fixed by that existing configuration).

    Posted as application/x-www-form-urlencoded (not JSON) with two fields:
    ContactID and Отдел (department) — see sync_contact for the rest of the
    logic. Not signature-verified: the button itself is configured with
    "Без авторизации" and the URL isn't meant to be public knowledge; add a
    shared-secret check here later if that stops being good enough.
    """
    log = PlanFixSyncLog()
    form = _read_form_body(environ)
    contact_id = form.get("ContactID", "")
    department_raw = form.get("Отдел", "")
    if not contact_id:
        ErrorLog().log_exception("planfix_webhook", ValueError("missing ContactID"), context="Запрос PlanFix без ContactID")
        start_response("400 Bad Request", [("Content-Type", "application/json; charset=utf-8")])
        return [dumps({"error": "missing ContactID"}, ensure_ascii=False).encode("utf-8")]

    settings = Settings.from_env()
    planfix = PlanFixClient(base_url=settings.planfix_base_url, api_key=settings.planfix_api_key)
    moysklad = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
    try:
        result = sync_contact(planfix, moysklad, contact_id=contact_id, department_raw=department_raw)
    except NotACompany:
        log.add("contact_sync", "error", "Контакт не компания — пропущен", contact_id, {"department": department_raw})
        start_response("400 Bad Request", [("Content-Type", "text/plain; charset=utf-8"), ("error", "Это не компания")])
        return [b""]
    except Exception as error:
        ErrorLog().log_exception("planfix_webhook", error, context=f"Ошибка переноса контакта {contact_id} в МойСклад")
        log.add("contact_sync", "error", "Не удалось перенести контакт в МойСклад — подробности в журнале «Ошибки»", contact_id, {"department": department_raw, "error_detail": str(error)})
        start_response("500 Internal Server Error", [("Content-Type", "application/json; charset=utf-8")])
        return [dumps({"error": "internal error"}, ensure_ascii=False).encode("utf-8")]
    finally:
        planfix.close()
        moysklad.close()
    log.add("contact_sync", "success", f"Контакт перенесён в МойСклад: {result.get('CompanyName') or result.get('MoySkladID')}", contact_id, result)
    start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
    return [dumps(result, ensure_ascii=False, default=str).encode("utf-8")]


def _planfix_new_goods_webhook(environ, start_response):
    """Receives a PlanFix "Действие" (automation action — "Послать
    HTTP-запрос") configured on the Task object's "Стандартный" process,
    under "Автоматические операции" — replaces the "Запуск подзадач с
    новинками" Make.com scenario (launch_new_product_tasks does the actual
    work). Posted as application/x-www-form-urlencoded (no signature, same
    as the contact-sync button) with one field: task_id — the batch task's
    own id (PlanFix's {{Задача.Идентификатор}}). Only task_id is read; any
    other parameter the action sends (e.g. a flattened "goods" list) is
    ignored — the task's "Товары" field is re-read live via get_task
    instead, so it reflects the field's state at the moment this fires
    rather than whatever the trigger happened to template into the request.
    """
    log = PlanFixSyncLog()
    form = _read_form_body(environ)
    task_id_raw = form.get("task_id", "")
    if not task_id_raw:
        ErrorLog().log_exception("planfix_new_goods_webhook", ValueError("missing task_id"), context="Запрос PlanFix без task_id")
        start_response("400 Bad Request", [("Content-Type", "application/json; charset=utf-8")])
        return [dumps({"error": "missing task_id"}, ensure_ascii=False).encode("utf-8")]
    try:
        task_id = int(task_id_raw)
    except ValueError:
        ErrorLog().log_exception("planfix_new_goods_webhook", ValueError(f"invalid task_id: {task_id_raw!r}"), context="Некорректный task_id от PlanFix")
        start_response("400 Bad Request", [("Content-Type", "application/json; charset=utf-8")])
        return [dumps({"error": "invalid task_id"}, ensure_ascii=False).encode("utf-8")]

    settings = Settings.from_env()
    planfix = PlanFixClient(base_url=settings.planfix_base_url, api_key=settings.planfix_api_key)
    try:
        created_ids = launch_new_product_tasks(planfix, task_id=task_id, log=log)
    except Exception as error:
        ErrorLog().log_exception("planfix_new_goods_webhook", error, context=f"Ошибка запуска подзадач с новинками для задачи {task_id}")
        start_response("500 Internal Server Error", [("Content-Type", "application/json; charset=utf-8")])
        return [dumps({"error": "internal error"}, ensure_ascii=False).encode("utf-8")]
    finally:
        planfix.close()
    start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
    return [dumps({"created": created_ids}, ensure_ascii=False).encode("utf-8")]


SITE_ORIGINS = ("https://protsvetnoy.com", "https://www.protsvetnoy.com")


def _site_stock_json(environ, start_response):
    """Per-store availability for the site's own scripts (card "В наличии в
    магазинах", cart pickup options) — public, like the webhooks. Served
    from the file the tilda-sync-worker writes every 10 minutes, never from
    MoySklad per request."""
    try:
        body = Path(STOCK_JSON_PATH).read_bytes()
    except FileNotFoundError:
        start_response("503 Service Unavailable", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"stock snapshot not ready"]
    origin = environ.get("HTTP_ORIGIN", "")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Access-Control-Allow-Origin", origin if origin in SITE_ORIGINS else SITE_ORIGINS[0]),
        ("Cache-Control", "public, max-age=60"),
        ("Vary", "Origin, Accept-Encoding"),
    ]
    if "gzip" in environ.get("HTTP_ACCEPT_ENCODING", ""):
        body = gzip.compress(body)
        headers.append(("Content-Encoding", "gzip"))
    headers.append(("Content-Length", str(len(body))))
    start_response("200 OK", headers)
    return [b"" if environ.get("REQUEST_METHOD") == "HEAD" else body]


def _tilda_order_webhook(environ, start_response):
    """Tilda's "Webhook" data receiver on the cart, set to send only after a
    successful payment — so every order here is already paid and must not
    be lost: it's queued on disk before Tilda gets its 200 (Tilda wants an
    answer within 5 s) and processed in a background thread; the
    tilda-sync-worker retries whatever didn't finish (see tilda_order_sync).

    Tilda's connection test (test=test) is answered 200 without a key check
    — it has no side effects, and Tilda won't save the receiver otherwise.
    The field and header names of every request are logged (never their
    values), to record how Tilda actually passes the API key."""
    settings = Settings.from_env()
    log = YandexMarketSyncLog("data/tilda_sync.sqlite3")
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    raw_body = environ["wsgi.input"].read(length) if length else b""
    try:
        data = parse_webhook_body(raw_body, environ.get("CONTENT_TYPE", ""))
    except Exception as error:
        ErrorLog().log_exception("tilda_webhook", error, context="Некорректный запрос вебхука Tilda")
        start_response("400 Bad Request", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"bad request"]
    headers = {key: value for key, value in environ.items() if key.startswith("HTTP_")}
    shape = {"content_type": environ.get("CONTENT_TYPE", ""), "fields": sorted(data), "headers": sorted(headers)}
    key_ok = has_valid_key(data, headers, settings.tilda_webhook_secret)
    if is_test_request(data):
        log.add("webhook_test", "success", "Тестовый запрос Tilda — ответ ok" + ("" if key_ok else " (ключ API в запросе не найден)"), None, {**shape, "key_ok": key_ok})
        start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"ok"]
    order_id = order_id_of(data)
    if not key_ok:
        message = f"Заказ с сайта {order_id or '?'}: вебхук отклонён — неверный ключ API" + ("" if settings.tilda_webhook_secret else " (TILDA_WEBHOOK_SECRET не задан)")
        # The order itself is kept: if Tilda ever sends a paid order without
        # the key (a receiver misconfigured), it can still be entered by hand.
        log.add("webhook", "error", message, None, {**shape, "payload": redact_key(data, settings.tilda_webhook_secret)})
        ErrorLog().add("tilda_webhook", message)
        start_response("401 Unauthorized", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"invalid key"]
    if not order_id:
        log.add("webhook", "error", "Вебхук Tilda без payment.orderid — заказ не принят", None, {**shape, "payload": redact_key(data, settings.tilda_webhook_secret)})
        ErrorLog().add("tilda_webhook", "Вебхук Tilda без payment.orderid — подробности в журнале «Сайт»")
        start_response("400 Bad Request", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"missing payment.orderid"]
    queue = TildaOrderQueue()
    is_new = queue.enqueue(order_id, redact_key(data, settings.tilda_webhook_secret))
    log.add("webhook", "success", f"Заказ {order_id}: получен с сайта" + ("" if is_new else " повторно"), f"{order_id}" if is_new else None, shape)
    if is_new:
        threading.Thread(target=process_queued, args=(order_id, settings, queue, log, ErrorLog()), daemon=True).start()
    start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8")])
    return [b"ok"]


def _ndjson_line(payload: dict) -> bytes:
    return dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"


_catalog_cache_lock = threading.Lock()
_catalog_cache: dict[str, Any] = {"at": 0.0, "moysklad": None, "novicloud": None}
_CATALOG_CACHE_TTL_SECONDS = 1800.0


def _store_catalog_cache(moysklad_products: list[dict[str, Any]], novicloud_products: list[dict[str, Any]]) -> None:
    with _catalog_cache_lock:
        _catalog_cache["at"] = monotonic()
        _catalog_cache["moysklad"] = moysklad_products
        _catalog_cache["novicloud"] = novicloud_products


def _cached_catalogs() -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Reuse the catalogs /api/compare-stream just fetched, if still fresh.

    /generate needs the same full MoySklad/Novicloud catalogs compare-stream
    already fetches. Without this cache it repeated that same ~30-80s fetch
    on every click of "Скачать CSV", right after compare-stream had just
    finished it — on a full catalog this made the download look hung or
    simply broken.
    """
    with _catalog_cache_lock:
        if _catalog_cache["moysklad"] is None or monotonic() - _catalog_cache["at"] >= _CATALOG_CACHE_TTL_SECONDS:
            return None
        return _catalog_cache["moysklad"], _catalog_cache["novicloud"]


def _compare_stream():
    """Yield one JSON line per real comparison stage as it actually starts.

    Each stage is written to the socket before the blocking call for that
    stage runs, so the client sees the label change in step with the real
    work instead of a fake looping timer.
    """
    errors = ErrorLog()
    try:
        settings = Settings.from_env()
        novicloud = NovicloudClient(base_url=settings.novicloud_base_url, version=settings.novicloud_api_version, account=settings.novicloud_account, password=settings.novicloud_password)
        moysklad = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
    except Exception as error:
        errors.log_exception("web_compare", error, context="Не удалось подготовить клиентов для сравнения каталогов")
        yield _ndjson_line({"stage": "error", "message": str(error)})
        return
    try:
        yield _ndjson_line({"stage": "moysklad", "count": 0})
        moysklad_products: list[dict[str, Any]] = []
        for page in moysklad.products_pages():
            moysklad_products.extend(page)
            yield _ndjson_line({"stage": "moysklad", "count": len(moysklad_products)})
        yield _ndjson_line({"stage": "novicloud", "count": 0})
        novicloud_products: list[dict[str, Any]] = []
        for page in novicloud.all_products_pages():
            novicloud_products.extend(page)
            yield _ndjson_line({"stage": "novicloud", "count": len(novicloud_products)})
        _store_catalog_cache(moysklad_products, novicloud_products)
        yield _ndjson_line({"stage": "matching"})
        categories = tuple(CategorySyncConfig().load()["novicloud"])
        comparison = compare_catalogs(moysklad_products, novicloud_products, categories)
        public_rows = [{key: value for key, value in row.items() if key != "product"} for row in comparison]
        yield _ndjson_line({"stage": "done", "rows": public_rows})
    except Exception as error:
        errors.log_exception("web_compare", error, context="Ошибка при сравнении каталогов МойСклад/Novicloud")
        yield _ndjson_line({"stage": "error", "message": str(error)})
    finally:
        novicloud.close()
        moysklad.close()


def application(environ, start_response):
    """Top-level entry point: dispatch the request and log any escaped error.

    Every handler below builds its full response before calling
    start_response, so on an exception here we can still safely send a 500
    instead of leaving the connection hanging silently.
    """
    path = environ.get("PATH_INFO", "/")
    try:
        return _dispatch(path, environ, start_response)
    except Exception as error:
        ErrorLog().log_exception("web", error, context=f"{environ.get('REQUEST_METHOD', 'GET')} {path}")
        start_response("500 Internal Server Error", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Internal error, see error log"]


def _dispatch(path, environ, start_response):
    if path == "/":
        body = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/png" href="https://static.tildacdn.com/tild3935-3263-4363-a333-393162643930/__-removebg-preview.png">
<title>Varvikas | Цветной</title>
<style>
:root{color-scheme:dark;--bg:#090b12;--panel:#121622;--line:#252b3b;--text:#f6f7fb;--muted:#9aa3b8;--accent:#8b7cff;--accent2:#5eead4;--ctrl-h:44px}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%;text-size-adjust:100%}body{margin:0;min-height:100vh;background:radial-gradient(circle at 10% 0,#25204c 0,transparent 35%),var(--bg);color:var(--text);font:15px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,sans-serif}
.wrap{max-width:980px;margin:0 auto;padding:42px 22px 60px}.top{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;margin-bottom:22px}
.brand{display:flex;align-items:center;gap:12px;font-weight:700;letter-spacing:.2px;cursor:pointer;background:none;border:0;color:inherit;font:inherit;padding:0}.mark{display:grid;place-items:center;width:42px;height:42px;border-radius:12px;background:#fff;box-shadow:0 8px 24px #8b7cff44;object-fit:contain;padding:6px}
.status{color:var(--accent2);font-size:13px;background:none;border:0;font-family:inherit;cursor:pointer;padding:0}.status:before{content:"";display:inline-block;width:7px;height:7px;margin:0 7px 1px 0;border-radius:50%;background:var(--accent2);box-shadow:0 0 12px var(--accent2)}.status.has-errors{color:#f87171}.status.has-errors:before{background:#f87171;box-shadow:0 0 12px #f87171}
.tab-badge[hidden]{display:none}.tab-badge{display:inline-flex;align-items:center;justify-content:center;flex-shrink:0;margin-left:6px;min-width:18px;height:18px;padding:0 5px;border-radius:9px;background:#dc2626;color:#fff;font-size:11px;font-weight:700;line-height:1}.log-row.unread{background:#dc262614}.log-row.unread .log-time{color:#f87171}
.hero{max-width:640px;transition:.2s max-height,.2s opacity,.2s margin}.hero h1{font-size:clamp(18px,2.2vw,22px);font-weight:600;line-height:1.3;letter-spacing:-.01em;margin:0 0 6px}.hero p{color:var(--muted);font-size:14px;max-width:560px;margin:0}
.hero.compact{max-height:0;opacity:0;margin:0;overflow:hidden;pointer-events:none}
.card{background:#121622cc;border:1px solid var(--line);border-radius:18px;padding:22px;backdrop-filter:blur(12px)}.card h2{font-size:17px;margin:0 0 6px}.card p{color:var(--muted);margin:0}
.accordion+.accordion{margin-top:16px}.accordion-header{display:flex;align-items:center;justify-content:space-between;gap:15px;flex-wrap:wrap;cursor:pointer}.accordion-header>div{flex-wrap:wrap}.accordion-chevron{color:var(--muted);font-size:14px;flex-shrink:0;transition:.2s transform}.accordion.open .accordion-chevron{transform:rotate(90deg)}.accordion-body{margin-top:18px}.accordion-body[hidden]{display:none}
.help-btn{width:22px;height:22px;border-radius:50%;border:1px solid var(--line);background:#1b2130;color:var(--muted);font:700 12px inherit;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;padding:0;line-height:1}.help-btn:hover{color:var(--text);border-color:var(--accent)}
.gear-btn{width:28px;height:28px;border-radius:50%;border:1px solid var(--line);background:#1b2130;color:var(--muted);font-size:15px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;padding:0;line-height:1;transition:.2s color,.2s border-color,.2s transform}.gear-btn:hover{color:var(--text);border-color:var(--accent);transform:rotate(35deg)}
.modal{position:relative}.modal-close-x{position:absolute;top:16px;right:16px;width:28px;height:28px;border-radius:50%;border:1px solid var(--line);background:#1b2130;color:var(--muted);font-size:16px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;padding:0;line-height:1;transition:.2s color,.2s border-color}.modal-close-x:hover{color:var(--text);border-color:var(--accent)}
.modal-overlay{position:fixed;inset:0;background:#05060bcc;display:none;align-items:center;justify-content:center;padding:20px;z-index:50}.modal-overlay.open{display:flex}.modal{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:26px;max-width:520px;width:100%;max-height:80vh;overflow:auto}.modal h3{margin:0 0 14px;font-size:18px}.modal ol{margin:0;padding-left:20px;color:var(--muted);font-size:14px;line-height:1.7}.modal ol li strong{color:var(--text)}.modal-close{margin-top:20px}.actions .modal-close{margin-top:0}.log-row.clickable{cursor:pointer}.log-row.clickable:hover{background:#ffffff08}.detail-grid{display:grid;grid-template-columns:auto 1fr;gap:8px 16px;font-size:14px}.detail-grid dt{color:var(--muted)}.detail-grid dd{margin:0;color:var(--text);min-width:0;overflow-wrap:anywhere}
.actions{display:flex;gap:12px;flex-wrap:wrap}.button{box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;gap:9px;min-width:174px;height:var(--ctrl-h);padding:0 18px;border:0;border-radius:11px;color:#fff;background:linear-gradient(135deg,var(--accent),#6d5dfc);font:600 14px inherit;text-decoration:none;cursor:pointer;box-shadow:0 10px 26px #6d5dfc33;transition:.2s transform,.2s filter}.button.secondary{background:#1b2130;box-shadow:none;border:1px solid #30384d}.button:hover{filter:brightness(1.12);transform:translateY(-2px)}.button:disabled{opacity:.65;cursor:wait;transform:none}.button.compact{min-width:auto;padding:0 16px;font-size:13px}
.field{box-sizing:border-box;height:var(--ctrl-h);background:#0d111b;border:1px solid var(--line);border-radius:9px;padding:0 12px;color:var(--text);font:14px inherit}
select.field{-webkit-appearance:none;appearance:none;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6'%3E%3Cpath d='M0 0l5 6 5-6z' fill='%239aa3b8'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 12px center;padding-right:28px}
.note{border-top:1px solid var(--line);padding-top:20px;color:var(--muted);font-size:13px}.note strong{color:var(--text)}.toolbar{display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin:24px 0 14px;color:var(--muted);font-size:13px}.toolbar .field{min-width:190px}.toolbar input.field{flex:1}.table{overflow:auto;border:1px solid var(--line);border-radius:12px}.table table{border-collapse:collapse;width:100%;min-width:720px}.table th,.table td{text-align:left;padding:12px 14px;border-bottom:1px solid var(--line)}.table th{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.05em}.table td:first-child,.table th:first-child{width:55px;color:var(--muted);text-align:right}.table td span{color:var(--muted);font-size:13px}.badge{display:inline-block!important;padding:4px 8px;border-radius:7px;font-size:12px!important;color:#fff!important;background:#334155}.badge.missing{background:#2563eb}.badge.archive{background:#b45309}.badge.price{background:#7c3aed}.badge.no_price{background:#dc2626}.badge.success,.badge.sale{background:#16a34a}.badge.error{background:#dc2626}.badge.return{background:#d97706}.badge.dry-run{background:#475569}.table tr.blocked{opacity:.55}
.progress-wrap{display:flex;align-items:center;gap:10px;font-size:13px;margin-top:14px}.progress-wrap[hidden]{display:none}.progress-bar{width:170px;height:8px;border-radius:6px;background:#1b2130;overflow:hidden;position:relative;flex-shrink:0}.progress-fill{position:absolute;top:0;left:-40%;width:40%;height:100%;border-radius:6px;background:linear-gradient(90deg,var(--accent),var(--accent2));animation:progress-slide 1.1s ease-in-out infinite}@keyframes progress-slide{0%{left:-40%}50%{left:60%}100%{left:100%}}.export{margin-top:18px}.log{margin-top:20px;max-height:360px;overflow:auto;border-top:1px solid var(--line)}.log-row{display:flex;align-items:center;gap:10px;padding:11px 0;border-bottom:1px solid var(--line);font-size:13px}.log-time{color:var(--muted);min-width:150px}.log-row>span:not(.log-time){min-width:0;overflow-wrap:anywhere}.muted{color:var(--muted)}.error{color:#fca5a5;margin-top:20px}
.tabs{display:flex;gap:8px;margin:18px 0 26px;border-bottom:1px solid var(--line);flex-wrap:wrap}.tab-btn,.modal-tab-btn{flex-shrink:0;display:inline-flex;align-items:center;background:none;border:0;color:var(--muted);font:600 14px inherit;padding:12px 6px;cursor:pointer;border-bottom:2px solid transparent;transition:.15s color,.15s border-color}.tab-btn.active,.modal-tab-btn.active{color:var(--text);border-bottom-color:var(--accent)}.tab-btn:hover,.modal-tab-btn:hover{color:var(--text)}.tab-panel{display:none}.tab-panel.active{display:block}
@media(max-width:650px){.wrap{padding-top:24px}.top{margin-bottom:18px}.grid{grid-template-columns:1fr}.actions{flex-direction:column}.button{width:100%}.log-row{align-items:flex-start;flex-wrap:wrap}.log-time{min-width:130px}}
</style></head>
<body><main class="wrap">
<header class="top"><button class="brand" id="brand-home" type="button"><img class="mark" src="https://static.tildacdn.com/tild3935-3263-4363-a333-393162643930/__-removebg-preview.png" alt="Varvikas"><span>Varvikas | Цветной</span></button><div style="display:flex;align-items:center;gap:14px"><button class="status" id="status-indicator" type="button">Система готова</button><button class="gear-btn open-categories" type="button" aria-label="Категории синхронизации" title="Категории синхронизации">⚙</button></div></header>
<section class="hero compact" id="hero"><h1>Управление интеграциями</h1><p>Ассортимент, остатки и заказы — Novicloud, МойСклад, OZON, Shopify, Яндекс.Маркет и PlanFix — плюс автоответы на отзывы и вопросы на маркетплейсах.</p></section>
<nav class="tabs">
<button class="tab-btn active" data-tab="catalog" type="button">Novicloud</button>
<button class="tab-btn" data-tab="moysklad" type="button">МойСклад</button>
<button class="tab-btn" data-tab="ozon" type="button">OZON</button>
<button class="tab-btn" data-tab="shopify" type="button">Shopify</button>
<button class="tab-btn" data-tab="ym-log" type="button">Яндекс.Маркет</button>
<button class="tab-btn" data-tab="site" type="button">Сайт</button>
<button class="tab-btn" data-tab="acquiring" type="button">Эквайринг</button>
<button class="tab-btn" data-tab="planfix" type="button">PlanFix</button>
<button class="tab-btn" data-tab="reviews" type="button">Отзывы</button>
<button class="tab-btn" data-tab="errors" type="button">Ошибки<span class="tab-badge" id="errors-tab-badge" hidden></span></button>
<button class="tab-btn" data-tab="changes" type="button">Изменения</button>
</nav>
<section id="tab-catalog" class="tab-panel active">
<section class="card accordion" id="section-catalog">
<div class="accordion-header" data-section="catalog" role="button" tabindex="0">
<div style="display:flex;align-items:center;gap:8px"><h2>Синхронизация ассортимента</h2><button class="help-btn" id="catalog-help" type="button" aria-label="Как это работает" title="Как это работает">?</button></div>
<div style="display:flex;align-items:center;gap:14px"><button class="gear-btn open-categories" type="button" aria-label="Категории синхронизации" title="Категории синхронизации">⚙</button><button class="button" id="compare" type="button">↻&nbsp; Сравнить каталоги</button><button class="button secondary compact" id="download-csv" type="button" disabled title="Сначала выполните сравнение каталогов">↓&nbsp; Скачать CSV</button><span id="download-status" class="muted"></span><span class="accordion-chevron">▸</span></div>
</div>
<div class="accordion-body" id="body-catalog" hidden>
<div id="compare-progress" class="progress-wrap" hidden><div class="progress-bar"><div class="progress-fill"></div></div><span id="progress-label" class="muted"></span></div>
<div id="result"></div>
</div></section>
<section class="card accordion open" id="section-sales">
<div class="accordion-header" data-section="sales" role="button" tabindex="0">
<div><h2>Синхронизация продаж</h2><p>Боевой режим: чеки и возвраты из Novicloud создаются в МойСклад (retaildemand/retailsalesreturn) для магазинов Польши. Проверка каждые 15 минут.</p></div>
<span class="accordion-chevron">▸</span>
</div>
<div class="accordion-body" id="body-sales">
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><button class="button secondary" id="refresh-log" type="button">Обновить</button><select id="log-kind" class="field"><option value="">Все типы</option></select><input id="log-search" class="field" placeholder="Поиск по номеру документа" style="min-width:220px"></div>
<div id="sync-log" class="log"></div>
</div></section>
</section>
<section id="tab-moysklad" class="tab-panel">
<section class="card"><div>
<h2 style="margin:0 0 6px">Закрытие смен — Польша, Литва, Латвия, Эстония</h2><p style="margin:0">Каждый день в 23:50 сервис проверяет, не остались ли незакрытые смены в этих магазинах, и закрывает их с датой закрытия 23:50 того же дня. Магазины России не затрагиваются. Закрытие запускает только сам сервис по расписанию — из интерфейса его инициировать нельзя, здесь только просмотр.</p>
</div>
<h3 style="margin:20px 0 8px;font-size:14px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em">Сейчас открыты</h3>
<div id="shift-open-list" class="log"></div>
<h3 style="margin:20px 0 8px;font-size:14px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em">Журнал закрытий</h3>
<div id="shift-close-log" class="log"></div></section>
</section>
<section id="tab-ozon" class="tab-panel">
<section class="card accordion" id="section-ozon-orders">
<div class="accordion-header" data-section="ozon-orders" role="button" tabindex="0">
<div style="display:flex;align-items:center;gap:8px"><h2>Синхронизация заказов и этикеток</h2><button class="help-btn" id="ozon-orders-help" type="button" aria-label="Как это работает" title="Как это работает">?</button></div>
<span class="accordion-chevron">▸</span>
</div>
<div class="accordion-body" hidden>
<p class="muted" style="margin:0">Боевой режим: по вебхуку от OZON сервис подтверждает упаковку отправления и, как только становится доступна этикетка, отправляет её в Telegram. Подробности — кнопка «?».</p>
</div></section>
<section class="card accordion" id="section-ozon-stock">
<div class="accordion-header" data-section="ozon-stock" role="button" tabindex="0">
<div style="display:flex;align-items:center;gap:8px"><h2>Синхронизация остатков</h2><span class="muted" style="font-size:13px">— отключена</span></div>
<span class="accordion-chevron">▸</span>
</div>
<div class="accordion-body" hidden>
<p class="muted" style="margin:0">Временно отключена. Раньше — каждые 30 минут по тем же 4 складам, что и Яндекс.Маркет (ТМ Авиапарк, ТЦ Саларис, ТЦ Ривьера, ТЦ МЕГА Химки), плюс Основной склад.</p>
</div></section>
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">OZON — журнал синхронизации</h2><p style="margin:0">Заказы, этикетки и (пока отключённые) остатки OZON.</p></div><button class="button secondary" id="refresh-ozon-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="ozon-log-kind" class="field"><option value="">Все типы</option></select><input id="ozon-log-search" class="field" placeholder="Поиск по артикулу" style="min-width:220px"></div>
<div id="ozon-sync-log" class="log"></div></section>
</section>
<section id="tab-shopify" class="tab-panel">
<section class="card accordion" id="section-shopify-sync">
<div class="accordion-header" data-section="shopify-sync" role="button" tabindex="0">
<div style="display:flex;align-items:center;gap:8px"><h2>Синхронизация ассортимента и остатков</h2><button class="help-btn" id="shopify-help" type="button" aria-label="Как это работает" title="Как это работает">?</button></div>
<div style="display:flex;align-items:center;gap:14px"><button class="gear-btn open-categories" type="button" aria-label="Категории и склады синхронизации" title="Категории и склады синхронизации">⚙</button><span class="accordion-chevron">▸</span></div>
</div>
<div class="accordion-body" hidden>
<p class="muted" style="margin:0 0 6px"><strong>Ассортимент</strong> — раз в сутки, в 03:00 по Москве, по выбранным категориям МойСклад (шестерёнка → «Категории»).</p>
<p class="muted" style="margin:0"><strong>Остатки</strong> — каждые 30 минут, 09:00–22:00 по Москве, по выбранным складам (шестерёнка → «Склады»), суммируются в одно число на товар. Подробности — кнопка «?».</p>
</div></section>
<section class="card accordion" id="section-shopify-orders">
<div class="accordion-header" data-section="shopify-orders" role="button" tabindex="0">
<div style="display:flex;align-items:center;gap:8px"><h2>Синхронизация заказов</h2><button class="help-btn" id="shopify-orders-help" type="button" aria-label="Как это работает" title="Как это работает">?</button></div>
<span class="accordion-chevron">▸</span>
</div>
<div class="accordion-body" hidden>
<p class="muted" style="margin:0">Боевой режим: новый заказ Shopify по вебхуку сразу создаётся в МойСклад как заказ покупателя. Подробности — кнопка «?».</p>
</div></section>
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">Shopify — журнал синхронизации</h2><p style="margin:0">Товары, остатки и заказы, отправленные в/из Shopify.</p></div><button class="button secondary" id="refresh-shopify-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="shopify-log-kind" class="field"><option value="">Все типы</option></select><input id="shopify-log-search" class="field" placeholder="Поиск по артикулу" style="min-width:220px"></div>
<div id="shopify-sync-log" class="log"></div></section>
</section>
<section id="tab-ym-log" class="tab-panel">
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">Яндекс.Маркет — журнал синхронизации</h2><p style="margin:0">Заказы обрабатываются по вебхуку в боевом режиме: заказ создаётся в МойСклад, сборка подтверждается на Яндекс.Маркете, этикетка отправляется в Telegram. Остатки синхронизируются каждые 10 минут.</p></div><button class="button secondary" id="refresh-ym-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="ym-log-kind" class="field"><option value="">Все типы</option></select><input id="ym-log-search" class="field" placeholder="Поиск по номеру заказа" style="min-width:220px"></div>
<div id="ym-sync-log" class="log"></div></section>
</section>
<section id="tab-site" class="tab-panel">
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">Сайт protsvetnoy.com — журнал</h2><p style="margin:0">Каждые 10 минут, круглосуточно: остатки 5 складов из МойСклад → stock.json для сайта и общий остаток в Tilda (CommerceML). Оплаченные заказы приходят вебхуком Tilda и создаются в МойСклад с резервом; уведомление — в Telegram.</p></div><button class="button secondary" id="refresh-site-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="site-log-kind" class="field"><option value="">Все типы</option></select><input id="site-log-search" class="field" placeholder="Поиск по номеру заказа" style="min-width:220px"></div>
<div id="site-sync-log" class="log"></div></section>
</section>
<section id="tab-acquiring" class="tab-panel">
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">Эквайринг ТБанк — журнал</h2><p style="margin:0">Раз в час, за каждый закончившийся день: каждая оплата картой (по терминалам) и по СБП (по выписке счёта) сверяется с чеками российских точек в МойСклад — Цветной и шапки. Оплата не тем способом, оплата без чека и чек без оплаты попадают сюда и в «Ошибки». По каждой точке создаётся входящий платёж за карты и за СБП к смене дня на полную сумму, комиссия банка — отдельным исходящим платежом.</p></div><button class="button secondary" id="refresh-acquiring-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="acquiring-log-kind" class="field"><option value="">Все типы</option></select><input id="acquiring-log-search" class="field" placeholder="Поиск по точке, чеку, сумме" style="min-width:220px"></div>
<div id="acquiring-sync-log" class="log"></div></section>
</section>
<section id="tab-planfix" class="tab-panel">
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">PlanFix — журнал</h2><p style="margin:0">Два независимых сценария: кнопка «Отправить в МойСклад» на карточке компании создаёт или обновляет контрагента в МойСклад (поиск по сохранённому MoySkladID, затем по email); автоматизация «Запуск подзадач с новинками» по завершении задачи «Установить артикулы новинок» создаёт по одной подзадаче «Проработка продукта» на каждый товар из поля «Товары».</p></div><button class="button secondary" id="refresh-planfix-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="planfix-log-kind" class="field"><option value="">Все типы</option></select><input id="planfix-log-search" class="field" placeholder="Поиск" style="min-width:220px"></div>
<div id="planfix-sync-log" class="log"></div></section>
</section>
<section id="tab-reviews" class="tab-panel">
<section class="card"><div><h2 style="margin:0 0 6px">Отзывы и вопросы — автоответы</h2><p style="margin:0">Бот следит за новыми отзывами и вопросами на OZON и Я.Маркете, готовит черновик ответа (YandexGPT) и присылает его на согласование в Telegram. Там же — одобрение, правка или отклонение черновика; запоминание правок в свод правил; и просмотр/редактирование свода правил командой «правила» в чате.</p></div>
<h3 style="margin:20px 0 8px;font-size:14px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em">Свод правил</h3>
<div id="review-rules" class="log"><p class="muted">Загрузка…</p></div>
</section>
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">Журнал</h2><p style="margin:0">Черновики, публикации, отклонения и ошибки — по отзывам и вопросам OZON и Я.Маркета.</p></div><button class="button secondary" id="refresh-reviews-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="reviews-log-kind" class="field"><option value="">Все типы</option></select><input id="reviews-log-search" class="field" placeholder="Поиск по площадке/ID" style="min-width:220px"></div>
<div id="reviews-sync-log" class="log"></div></section>
</section>
<section id="tab-errors" class="tab-panel">
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">Журнал ошибок</h2><p style="margin:0">Все ошибки API и синхронизаций сервиса — МойСклад, Novicloud, Яндекс.Маркет, веб-интерфейс — с полной трассировкой. Нажмите на запись, чтобы увидеть подробности.</p></div><button class="button secondary" id="refresh-errors" type="button">Обновить</button></div><label class="muted" style="display:flex;align-items:center;gap:8px;margin-bottom:14px;font-size:13px"><input type="checkbox" id="show-info-errors"> Показывать уведомления — временные сбои сети, которые прошли сами, и сообщения о восстановлении</label><div id="error-log" class="log"></div></section>
</section>
<section id="tab-changes" class="tab-panel">
<section class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:15px;flex-wrap:wrap"><div><h2 style="margin:0 0 6px">Журнал изменений</h2><p style="margin:0">Всё, что сервис записал через API — МойСклад, Яндекс.Маркет, OZON, Shopify, Telegram — по принципу «было → стало». Хранится 6 месяцев. Нажмите на запись для подробностей.</p></div><button class="button secondary" id="refresh-changes-log" type="button">Обновить</button></div>
<div style="display:flex;justify-content:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap"><select id="changes-log-service" class="field"><option value="">Все сервисы</option></select><input id="changes-log-search" class="field" placeholder="Поиск по артикулу/заказу" style="min-width:220px"></div>
<div id="changes-log" class="log"></div></section>
</section>
<div class="modal-overlay" id="log-detail-modal"><div class="modal"><h3 id="log-detail-title">Детали записи</h3><dl class="detail-grid" id="log-detail-body"></dl><button class="button secondary modal-close" id="log-detail-close" type="button">Закрыть</button></div></div>
<div class="modal-overlay" id="catalog-help-modal"><div class="modal"><h3>Как работает синхронизация ассортимента</h3><ol>
<li><strong>Сравнение.</strong> Нажмите «Сравнить каталоги» — сервер загрузит текущий ассортимент из Novicloud и МойСклад и сопоставит товары по коду/артикулу.</li>
<li><strong>Проверка отличий.</strong> В таблице увидите позиции, которых нет в Novicloud, товары для архивации и товары с расхождением цены. Товары без цены «Цена в Польше» в МойСклад помечаются отдельно и недоступны для выгрузки — сначала задайте цену в МойСклад. Совпадающие товары можно скрыть галочкой «Только отличия», отфильтровать по категории или найти по коду/названию.</li>
<li><strong>Выбор позиций.</strong> Отметьте галочками нужные строки (по умолчанию отмечены все).</li>
<li><strong>Выгрузка файла.</strong> Нажмите «Скачать CSV» — сформируется файл только с отмеченными позициями в формате, готовом для импорта.</li>
<li><strong>Загрузка в Novicloud.</strong> Зайдите в панель управления Novicloud → раздел импорта товаров → загрузите скачанный файл, чтобы применить изменения ассортимента и цен.</li>
</ol><button class="button secondary modal-close" id="catalog-help-close" type="button">Закрыть</button></div></div>
<div class="modal-overlay" id="shopify-help-modal"><div class="modal">
<h3>Как работает синхронизация с Shopify</h3>
<p class="muted" style="margin:0 0 10px"><strong>Ассортимент.</strong> Раз в сутки, в 03:00 по Москве, сервис проходит по всем выбранным категориям МойСклад и для каждого товара:</p>
<ol class="muted" style="margin:0 0 14px;padding-left:20px;line-height:1.7">
<li>Ищет товар в Shopify по артикулу (SKU) — сначала в собственной базе соответствий, если не находит — через поиск по SKU в Shopify.</li>
<li>Если товар уже есть — сравнивает цену (тип цены «Цена ритэйл»), тип товара (категория из МойСклад), вес, штрихкод (EAN13) и картинку с тем, что отправлялось в прошлый раз, и обновляет в Shopify только если хоть что-то из этого реально изменилось. Название и бренд при обновлении никогда не трогаются — их можно свободно редактировать прямо в Shopify, не опасаясь, что ночная синхронизация перезапишет.</li>
<li>Если товара нет — создаёт новый (черновик, сразу опубликован): название («Артикул - Название»), бренд «TM Varvikas», те же поля что выше, плюс описание из МойСклад.</li>
<li>Товары без цены «Цена ритэйл» в МойСклад пропускаются и попадают в журнал как ошибка — сначала задайте цену.</li>
</ol>
<p class="muted" style="margin:0 0 14px">Остатки эта часть не трогает. Товары, которые убрали из выбранных категорий в МойСклад, из Shopify не удаляются и не архивируются автоматически. Если ни одна категория не отмечена — синхронизировать нечего.</p>
<p class="muted" style="margin:0 0 10px"><strong>Остатки.</strong> Каждые 30 минут, с 09:00 до 22:00 по Москве, сервис суммирует остатки по всем выбранным складам для каждого уже синхронизированного товара и обновляет его доступное количество в Shopify. Отправляются только значения, которые реально изменились.</p>
<p class="muted" style="margin:0">Если ни один склад не отмечен — синхронизировать нечего.</p>
<button class="button secondary modal-close" id="shopify-help-close" type="button">Закрыть</button>
</div></div>
<div class="modal-overlay" id="shopify-orders-help-modal"><div class="modal">
<h3>Как работает синхронизация заказов Shopify</h3>
<p class="muted" style="margin:0 0 10px">Срабатывает сразу по вебхуку Shopify <code>orders/create</code> (подпись запроса проверяется секретом приложения). Для каждого нового заказа:</p>
<ol class="muted" style="margin:0 0 14px;padding-left:20px;line-height:1.7">
<li>Проверяет, нет ли уже заказа с этим ID Shopify в МойСклад (по <code>externalCode</code>) — если есть, ничего не делает.</li>
<li>Определяет покупателя по стране доставки: подставляется существующий контрагент-заглушка «<b>XX</b> клиент e-shop» (EE, LT, LV, FI, PL, DE, FR и т.д. — те же, что уже используются для заказов, оформленных вручную). Если страна не входит в список — заказ не создаётся, ошибка в журнале.</li>
<li>Подбирает склад по стране доставки:
<br>· Финляндия, Эстония, Латвия, Литва — всегда основной склад (ProTsvetnoy OU), независимо от остатков;
<br>· остальная Европа — сначала Wola Park, если не хватает — любой другой активный склад Польши (проверяются остатки по каждому товару заказа; берётся первый склад в цепочке, где хватает всех позиций, иначе заказ создаётся с последнего склада в цепочке).</li>
<li>Сопоставляет товары заказа с МойСклад по артикулу (SKU). Товары без совпадения — в журнал как ошибка; если совпала хотя бы одна позиция, заказ создаётся, если ни одной — не создаётся.</li>
<li>Цена каждой позиции — полная цена Shopify без вычета скидки (для Польши — в злотых, фактическая сумма покупателя; для остальных стран — в евро). Если был применён промокод, скидка проставляется отдельным полем «Скидка» (в процентах) на позиции — считается из <code>discount_allocations</code>, не из <code>price</code>, который Shopify присылает без учёта скидки. Код промокода также добавляется в описание документа.</li>
<li>Создаёт заказ покупателя: организация «Varvikas Grupp OU», канал продаж «Shopify», номер присваивает сам МойСклад (как и всем заказам сейчас), а номер заказа Shopify (например «#7775») уходит в описание документа.</li>
</ol>
<p class="muted" style="margin:0">Отмены, возвраты и изменения уже созданных заказов синхронизация пока не обрабатывает — только создание нового заказа.</p>
<button class="button secondary modal-close" id="shopify-orders-help-close" type="button">Закрыть</button>
</div></div>
<div class="modal-overlay" id="ozon-orders-help-modal"><div class="modal">
<h3>Как работает синхронизация заказов и этикеток OZON</h3>
<p class="muted" style="margin:0 0 10px">Только для 4 магазинов rFBS (ТМ Авиапарк, ТЦ Саларис, ТЦ Ривьера, ТЦ МЕГА Химки) — отправления с Основного склада (обычный FBS) вебхук игнорирует, этикетки по ним в Telegram не уходят. OZON присылает вебхук на каждое событие по отправлению. При новом отправлении (<code>TYPE_NEW_POSTING</code>) сервис:</p>
<ol class="muted" style="margin:0 0 14px;padding-left:20px;line-height:1.7">
<li>Проверяет склад отправления — если это не один из 4 магазинов rFBS, просто подтверждает получение вебхука и ничего не делает.</li>
<li>Иначе ставит номер отправления в очередь и сразу отвечает OZON — у него всего 5 секунд на ответ, вся дальнейшая работа идёт в фоне.</li>
<li>Фоновый процесс (раз в 30 секунд) запрашивает у OZON полные данные отправления.</li>
<li>Если отправление ещё в статусе «в сборке» — подтверждает упаковку (аналог «сборка подтверждена» у Яндекс.Маркета).</li>
<li>После этого пробует получить этикетку. OZON формирует её не сразу (обычно 45–60 секунд) — если она ещё не готова, сервис просто попробует на следующем цикле, до 40 попыток.</li>
<li>Как только этикетка готова — отправляет её в тот же Telegram-чат, с той же структурой подписи, что и у Яндекс.Маркета: площадка, склад, номер заказа, список товаров (повторяющийся товар — жирным и с 🔴).</li>
</ol>
<p class="muted" style="margin:0">Отменённые отправления помечаются как обработанные без попытки получить этикетку. Синхронизация остатков сейчас отключена — эта часть работает независимо от неё.</p>
<button class="button secondary modal-close" id="ozon-orders-help-close" type="button">Закрыть</button>
</div></div>
<div class="modal-overlay" id="categories-modal"><div class="modal">
<button class="modal-close-x" id="categories-close-x" type="button" aria-label="Закрыть" title="Закрыть">×</button>
<h3>Категории и склады синхронизации</h3>
<nav class="tabs" id="modal-tabs" style="margin:0 0 14px">
<button class="modal-tab-btn active" data-modal-tab="categories" type="button">Категории</button>
<button class="modal-tab-btn" data-modal-tab="warehouses" type="button">Склады</button>
</nav>
<div class="modal-tab-panel" id="modal-tab-categories">
<p class="muted" style="margin:0 0 14px">Категории из МойСклад (группа «ProTsvetnoy OU»). Отметьте, какие синхронизировать с Novicloud, какие — с Shopify (раз в сутки ночью).</p>
<div id="categories-list" class="log"></div>
</div>
<div class="modal-tab-panel" id="modal-tab-warehouses" hidden>
<p class="muted" style="margin:0 0 14px">Склады МойСклад для остатков Shopify: Эстония, Латвия, Литва, Польша + общие склады. Проверка каждые 30 минут, 09:00–22:00 по Москве; остатки по выбранным складам суммируются в одно число на товар.</p>
<div id="shopify-warehouses" class="log"></div>
</div>
<div class="actions" style="margin-top:18px"><button class="button compact" id="save-settings" type="button">Сохранить</button><button class="button secondary compact" id="categories-close" type="button">Закрыть</button></div>
<div id="settings-diff-summary" class="muted" style="margin-top:10px;font-size:13px"></div>
</div></div>
</main><script>
const result=document.getElementById('result'), compare=document.getElementById('compare');
const progressWrap=document.getElementById('compare-progress'), progressLabel=document.getElementById('progress-label');
let rows=[];
const labels={missing:'Нет в Novicloud',archive:'Архивировать',price:'Изменить цену',same:'Совпадает',no_price:'Не задана цена в МойСклад'};
const stageLabels={moysklad:'Загружаем каталог МойСклад…',novicloud:'Загружаем каталог Novicloud…',matching:'Сопоставляем товары по артикулу и считаем статусы…'};
async function fetchCompareStream(){
const response=await fetch('/api/compare-stream');if(!response.ok)throw new Error(await response.text());
const reader=response.body.getReader(), decoder=new TextDecoder();let buffer='';
while(true){const {done,value}=await reader.read();if(done)break;buffer+=decoder.decode(value,{stream:true});let newlineAt;
while((newlineAt=buffer.indexOf('\\n'))>=0){const line=buffer.slice(0,newlineAt).trim();buffer=buffer.slice(newlineAt+1);if(!line)continue;
const event=JSON.parse(line);
if(event.stage==='error')throw new Error(event.message);
if(event.stage==='done')return event.rows;
progressLabel.textContent=(stageLabels[event.stage]||'')+(typeof event.count==='number'&&event.count>0?' ('+event.count+' товаров)':'');}}
throw new Error('Соединение прервано до получения результата');}
const downloadCsvBtn=document.getElementById('download-csv');
compare.onclick=async()=>{openAccordion('section-catalog');compare.disabled=true;downloadCsvBtn.disabled=true;result.innerHTML='';progressLabel.textContent=stageLabels.moysklad;progressWrap.hidden=false;
try{rows=await fetchCompareStream();render();downloadCsvBtn.disabled=false;}
catch(error){result.innerHTML='<p class="error">Не удалось сравнить каталоги: '+error.message+'<br><span class="muted">Novicloud иногда отвечает с временной ошибкой — сервер уже делает несколько попыток автоматически. Нажмите «Сравнить каталоги» ещё раз через минуту.</span></p>';}
progressWrap.hidden=true;compare.disabled=false;compare.textContent='↻  Обновить сравнение';};
function render(){const diff=rows.filter(r=>r.status!=='same');result.innerHTML=
'<div class="toolbar"><input id="search" class="field" placeholder="Поиск по коду или названию"><select id="category" class="field"><option value="">Все категории</option>'+[...new Set(rows.map(r=>r.category))].sort().map(c=>'<option>'+c+'</option>').join('')+'</select><label><input id="onlyDiff" type="checkbox" checked> Только отличия</label><span id="count"></span></div>'+
'<div class="table"><table><thead><tr><th>№</th><th><input id="all" type="checkbox" checked></th><th>Товар</th><th>Категория</th><th>Статус</th><th>Цена</th></tr></thead><tbody id="tbody"></tbody></table></div>';
document.getElementById('search').oninput=draw;document.getElementById('category').onchange=draw;document.getElementById('onlyDiff').onchange=draw;document.getElementById('all').onchange=e=>document.querySelectorAll('.pick').forEach(x=>x.checked=e.target.checked);
draw();}
function visible(){const q=(document.getElementById('search')?.value||'').toLowerCase(), category=document.getElementById('category')?.value, only=document.getElementById('onlyDiff')?.checked;return rows.filter(r=>(!only||r.status!=='same')&&(!category||r.category===category)&&(!q||(r.code+' '+r.name).toLowerCase().includes(q)));}
function draw(){const visibleRows=visible(), tbody=document.getElementById('tbody');tbody.innerHTML=visibleRows.map((r,index)=>{const blocked=r.status==='no_price';return '<tr'+(blocked?' class="blocked"':'')+'><td>'+String(index+1)+'</td><td>'+(blocked?'<input type="checkbox" disabled title="Сначала задайте цену в МойСклад">':'<input class="pick" type="checkbox" value="'+encodeURIComponent(r.code)+'" checked>')+'</td><td><strong>'+r.code+'</strong><br><span>'+r.name+'</span></td><td>'+r.category+'</td><td><span class="badge '+r.status+'">'+labels[r.status]+'</span></td><td>'+r.price.toFixed(2)+' PLN</td></tr>';}).join('');document.getElementById('count').textContent=visibleRows.length+' позиций';}
async function download(format){const codes=[...document.querySelectorAll('.pick:checked')].map(x=>x.value).join(',');if(!codes)return;
const status=document.getElementById('download-status');downloadCsvBtn.disabled=true;status.className='muted';status.textContent='Формируем файл…';
try{const response=await fetch('/generate?format='+format+'&codes='+codes);
if(!response.ok){status.className='error';status.textContent=await response.text();return;}
const blob=await response.blob();
const match=/filename="?([^"]+)"?/.exec(response.headers.get('Content-Disposition')||'');
const link=document.createElement('a');link.href=URL.createObjectURL(blob);link.download=match?match[1]:('novicloud-import.'+format);
document.body.appendChild(link);link.click();link.remove();URL.revokeObjectURL(link.href);status.textContent='';}
catch(error){status.className='error';status.textContent='Не удалось скачать файл: '+error.message;}
finally{downloadCsvBtn.disabled=false;}}
downloadCsvBtn.onclick=()=>download('csv');
function docNumber(entry){try{const payload=JSON.parse(entry.payload);return payload&&payload.nr_dok?String(payload.nr_dok):(entry.external_id||'');}catch(e){return entry.external_id||'';}}
function createLogSection(opts){
const target=document.getElementById(opts.target);
const kindSelect=opts.kindSelect?document.getElementById(opts.kindSelect):null;
const searchInput=opts.searchInput?document.getElementById(opts.searchInput):null;
let all=[],searchResults=null,searchTimer=null;
function render(){
const kind=kindSelect?kindSelect.value:'';
const query=(searchInput&&searchInput.value||'').trim();
const source=searchResults!==null?searchResults:all;
const filtered=source.filter(e=>!kind||e.kind===kind);
target.innerHTML=filtered.length?filtered.map((e,i)=>{
const label=(opts.kindLabels&&opts.kindLabels[e.kind])||e.kind;
const extra=opts.rowExtra?opts.rowExtra(e):'';
return '<div class="log-row clickable" data-row-index="'+i+'"><span class="log-time">'+new Date(e.created_at).toLocaleString()+'</span><b class="badge '+e.status+'">'+escapeHtml(label)+'</b><span>'+escapeHtml(e.message)+extra+entityLink(e.payload)+'</span></div>';
}).join(''):'<p class="muted">'+((kind||query)?('Ничего не найдено'+(query?' — поиск охватывает весь журнал.':'.')):opts.emptyMessage)+'</p>';
const rows=target.querySelectorAll('[data-row-index]');
rows.forEach(row=>row.onclick=()=>{const entry=filtered[Number(row.dataset.rowIndex)];showLogDetail(entry,(opts.kindLabels&&opts.kindLabels[entry.kind])||entry.kind);});
makeRowsKeyboardAccessible(rows);
}
async function load(){
try{const response=await fetch(opts.endpoint);all=await response.json();
if(kindSelect){const current=kindSelect.value, kinds=[...new Set(all.map(e=>e.kind))].sort();
kindSelect.innerHTML='<option value="">Все типы</option>'+kinds.map(k=>'<option value="'+k+'"'+(k===current?' selected':'')+'>'+escapeHtml((opts.kindLabels&&opts.kindLabels[k])||k)+'</option>').join('');}
searchResults=null;render();}
catch(error){all=[];target.innerHTML='<p class="error">Журнал недоступен: '+error.message+'</p>';}}
async function search(){
const query=(searchInput&&searchInput.value||'').trim();
if(!query){searchResults=null;render();return;}
try{const response=await fetch(opts.endpoint+'?q='+encodeURIComponent(query));searchResults=await response.json();render();}
catch(error){target.innerHTML='<p class="error">Поиск не удался: '+error.message+'</p>';}}
if(kindSelect)kindSelect.onchange=render;
if(searchInput)searchInput.oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(search,300);};
if(opts.refresh)document.getElementById(opts.refresh).onclick=load;
load();
return {load};
}
const syncLogKindLabels={sale:'Продажа',return:'Возврат',sale_error:'Ошибка продажи',return_error:'Ошибка возврата',shift:'Смена закрыта',shift_error:'Ошибка закрытия смены',run:'Проверка завершена'};
createLogSection({target:'sync-log',endpoint:'/api/sync-log',kindSelect:'log-kind',searchInput:'log-search',refresh:'refresh-log',kindLabels:syncLogKindLabels,emptyMessage:'Проверок пока не было.',rowExtra:e=>docNumber(e)?' · '+escapeHtml(docNumber(e)):''});
function fieldLabels(){return {id:'ID продажи',data:'Дата и время',nr_dok:'Номер документа',typ_dok:'Тип операции',nr_systemowy:'Системный номер',nr_fiskalny:'Фискальный номер',nr_rap_dobowego:'Номер суточного отчёта',ilosc:'Количество',cena:'Цена за ед.',cena_przed_rab:'Цена до скидки',stawka_vat:'Ставка НДС',brutto:'Сумма (брутто)',podatek:'Налог',rabat:'Скидка',orderId:'ID заказа',status:'Статус заказа',substatus:'Подстатус',createdAt:'Создан',updatedAt:'Обновлён',itemsTotal:'Сумма товаров',buyerTotal:'Сумма к оплате покупателем',name:'Номер смены',opened:'Открыта',retailStore:'Точка продаж',store:'Магазин',campaign_id:'Кампания',count:'Офферов',changes:'Изменения остатков (было → стало)',department:'Отдел',error_detail:'Техническая причина'};}
function formatValue(key,value){if(value===null||value===undefined)return '—';
if(typeof value==='object'){if(key==='towar')return 'товар #'+(value.id??'');if(key==='sklep')return 'магазин #'+(value.id??'');if(key==='kasa')return 'касса #'+(value.id??'');if(key==='kasjer')return 'кассир #'+(value.id??'');if(Array.isArray(value)){if(key==='items')return value.map(it=>(it.offerId||it.offer_id||'?')+' × '+(it.count??it.quantity??'?')).join(', ');if(key==='platnosci')return value.map(p=>(p.wplata_waluta??'?')+' '+(p.kod_waluty??'')).join(', ');if(key==='changes')return value.length?('<div class="log">'+value.map(c=>'<div class="log-row"><span><b>'+c.sku+'</b></span><span>'+(c.before??'—')+' → '+c.after+'</span></div>').join('')+'</div>'):'нет изменений';return value.length+' элемент(ов)';}return JSON.stringify(value);}
return escapeHtml(String(value));}
function showLogDetail(entry,titleLabel){if(!entry)return;const modal=document.getElementById('log-detail-modal'), body=document.getElementById('log-detail-body'), title=document.getElementById('log-detail-title');
const doc=docNumber(entry);
title.textContent=(titleLabel||'Событие')+(doc?' · '+doc:'');
let payload={};try{payload=JSON.parse(entry.payload);}catch(e){payload={};}
const labels=fieldLabels();
let rowsHtml='<dt>Сообщение</dt><dd>'+escapeHtml(entry.message)+'</dd><dt>Время проверки</dt><dd>'+new Date(entry.created_at).toLocaleString()+'</dd>';
if(payload&&typeof payload==='object'&&!Array.isArray(payload)){
rowsHtml+=Object.keys(payload).filter(k=>k!=='platnosci'||true).map(k=>'<dt>'+(labels[k]||k)+'</dt><dd>'+formatValue(k,payload[k])+'</dd>').join('');
}
body.innerHTML=rowsHtml;modal.classList.add('open');}
document.getElementById('log-detail-close').onclick=()=>document.getElementById('log-detail-modal').classList.remove('open');
document.getElementById('log-detail-modal').onclick=e=>{if(e.target.id==='log-detail-modal')e.currentTarget.classList.remove('open');};
const catalogHelpBtn=document.getElementById('catalog-help'), catalogHelpModal=document.getElementById('catalog-help-modal');
catalogHelpBtn.onclick=()=>catalogHelpModal.classList.add('open');
document.getElementById('catalog-help-close').onclick=()=>catalogHelpModal.classList.remove('open');
catalogHelpModal.onclick=e=>{if(e.target===catalogHelpModal)catalogHelpModal.classList.remove('open');};
const shopifyHelpBtn=document.getElementById('shopify-help'), shopifyHelpModal=document.getElementById('shopify-help-modal');
shopifyHelpBtn.onclick=()=>shopifyHelpModal.classList.add('open');
document.getElementById('shopify-help-close').onclick=()=>shopifyHelpModal.classList.remove('open');
shopifyHelpModal.onclick=e=>{if(e.target===shopifyHelpModal)shopifyHelpModal.classList.remove('open');};
const shopifyOrdersHelpBtn=document.getElementById('shopify-orders-help'), shopifyOrdersHelpModal=document.getElementById('shopify-orders-help-modal');
shopifyOrdersHelpBtn.onclick=()=>shopifyOrdersHelpModal.classList.add('open');
document.getElementById('shopify-orders-help-close').onclick=()=>shopifyOrdersHelpModal.classList.remove('open');
shopifyOrdersHelpModal.onclick=e=>{if(e.target===shopifyOrdersHelpModal)shopifyOrdersHelpModal.classList.remove('open');};
const ozonOrdersHelpBtn=document.getElementById('ozon-orders-help'), ozonOrdersHelpModal=document.getElementById('ozon-orders-help-modal');
ozonOrdersHelpBtn.onclick=()=>ozonOrdersHelpModal.classList.add('open');
document.getElementById('ozon-orders-help-close').onclick=()=>ozonOrdersHelpModal.classList.remove('open');
ozonOrdersHelpModal.onclick=e=>{if(e.target===ozonOrdersHelpModal)ozonOrdersHelpModal.classList.remove('open');};
const ymKindLabels={order_created:'Заказ создан',assembly_confirmed:'Сборка подтверждена',label_sent:'Этикетка отправлена',order_pipeline_error:'Ошибка заказа',order_state_updated:'Статус заказа обновлён',order_state_error:'Ошибка статуса заказа',label_retry_error:'Повтор отправки этикетки не удался',stock_sync:'Синхронизация остатков',webhook:'Уведомление Яндекс.Маркета'};
createLogSection({target:'ym-sync-log',endpoint:'/api/yandex-market-sync-log',kindSelect:'ym-log-kind',searchInput:'ym-log-search',refresh:'refresh-ym-log',kindLabels:ymKindLabels,emptyMessage:'Проверок пока не было.',rowExtra:e=>e.external_id?' · заказ '+escapeHtml(e.external_id):''});
const planfixKindLabels={webhook:'Входящий вебхук',contact_sync:'Перенос контакта',new_goods_task_created:'Подзадача создана',new_goods_run:'Запуск подзадач',new_goods_error:'Ошибка запуска подзадач'};
createLogSection({target:'planfix-sync-log',endpoint:'/api/planfix-sync-log',kindSelect:'planfix-log-kind',searchInput:'planfix-log-search',refresh:'refresh-planfix-log',kindLabels:planfixKindLabels,emptyMessage:'Уведомлений пока не было.',rowExtra:e=>e.external_id?' · '+escapeHtml(e.external_id):''});
const reviewsKindLabels={draft_sent:'Черновик отправлен',posted:'Опубликовано',declined:'Отклонено',auto_processed:'Обработано автоматически',post_error:'Ошибка публикации',draft_error:'Ошибка черновика'};
createLogSection({target:'reviews-sync-log',endpoint:'/api/review-sync-log',kindSelect:'reviews-log-kind',searchInput:'reviews-log-search',refresh:'refresh-reviews-log',kindLabels:reviewsKindLabels,emptyMessage:'Проверок пока не было.',rowExtra:e=>e.external_id?' · '+escapeHtml(e.external_id):''});
async function loadReviewRules(){const target=document.getElementById('review-rules');
try{const response=await fetch('/api/review-rules');const data=await response.json();
const block=(label,text)=>'<div style="padding:11px 0;border-bottom:1px solid var(--line)"><div class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.05em;margin-bottom:6px">'+label+'</div><div style="white-space:pre-wrap">'+(text?escapeHtml(text):'<span class="muted">Пока пусто — правил ещё не накопилось.</span>')+'</div></div>';
target.innerHTML=block('Отзывы',data.review)+block('Вопросы',data.question);}
catch(error){target.innerHTML='<p class="error">Свод правил недоступен: '+error.message+'</p>';}}
loadReviewRules();
async function loadShopifyWarehouses(){const target=document.getElementById('shopify-warehouses');
try{const response=await fetch('/api/shopify-warehouses');const data=await response.json();const available=data.available||[], selected=new Set(data.selection||[]);
settingsBaseline.warehouses=data.selection||[];
const groups={};available.forEach(w=>{(groups[w.country]=groups[w.country]||[]).push(w);});
target.innerHTML=Object.keys(groups).length?Object.entries(groups).map(([country,items])=>'<div style="margin-bottom:14px"><div class="muted" style="margin-bottom:6px;font-size:13px;text-transform:uppercase;letter-spacing:.05em">'+escapeHtml(country)+'</div>'+items.map(w=>'<label style="display:flex;align-items:center;gap:8px;padding:6px 0"><input type="checkbox" class="shopify-wh" value="'+encodeURIComponent(w.id)+'" '+(selected.has(w.id)?'checked':'')+'> '+escapeHtml(w.name)+'</label>').join('')+'</div>').join(''):'<p class="muted">Склады не найдены.</p>';}
catch(error){target.innerHTML='<p class="error">Не удалось загрузить склады: '+error.message+'</p>';}}
const shopifyKindLabels={catalog_created:'Товар создан',catalog_update:'Товар обновлён',catalog_error:'Ошибка ассортимента',stock_sync:'Остаток изменён',stock_run:'Синхронизация остатков',stock_error:'Ошибка остатков',order_created:'Заказ создан',order_error:'Ошибка заказа'};
createLogSection({target:'shopify-sync-log',endpoint:'/api/shopify-sync-log',kindSelect:'shopify-log-kind',searchInput:'shopify-log-search',refresh:'refresh-shopify-log',kindLabels:shopifyKindLabels,emptyMessage:'Проверок пока не было.'});
const ozonKindLabels={ozon_stock_sync:'Остаток изменён',ozon_stock_error:'Ошибка остатков',webhook:'Уведомление OZON',order_created:'Упаковка подтверждена',order_cancelled:'Отправление отменено',order_pipeline_error:'Ошибка заказа',order_error:'Не удалось получить этикетку',label_sent:'Этикетка отправлена'};
createLogSection({target:'ozon-sync-log',endpoint:'/api/ozon-sync-log',kindSelect:'ozon-log-kind',searchInput:'ozon-log-search',refresh:'refresh-ozon-log',kindLabels:ozonKindLabels,emptyMessage:'Проверок пока не было.'});
const siteKindLabels={stock_sync:'Остатки',stock_test:'Пробная выгрузка',webhook:'Вебхук заказа',webhook_test:'Тест вебхука',order_created:'Заказ создан',order_missing_products:'Товар не найден',order_notified:'Уведомление',order_error:'Ошибка заказа',label_sent:'Стикер',label_linked:'Ссылка на стикер',label_link_failed:'Ссылка не записана',label_failed:'Стикер не получен',order_not_received:'Заказ не дошёл'};
const acquiringKindLabels={day:'День',mismatch:'Расхождение',payment:'Входящий платёж',payment_manual:'Уже разнесено',payment_error:'Платёж не создан',fee:'Комиссия',fee_manual:'Комиссия уже есть',terminal_error:'Терминал'};
createLogSection({target:'acquiring-sync-log',endpoint:'/api/acquiring-log',kindSelect:'acquiring-log-kind',searchInput:'acquiring-log-search',refresh:'refresh-acquiring-log',kindLabels:acquiringKindLabels,emptyMessage:'Проверок ещё не было.'});
createLogSection({target:'site-sync-log',endpoint:'/api/tilda-sync-log',kindSelect:'site-log-kind',searchInput:'site-log-search',refresh:'refresh-site-log',kindLabels:siteKindLabels,emptyMessage:'Событий пока не было.',rowExtra:e=>e.external_id?' · заказ '+escapeHtml(e.external_id):''});
let allChangesLogEntries=[];
let changesSearchResults=null;
let changesSearchTimer=null;
const changeServiceLabels={moysklad:'МойСклад',yandex_market:'Яндекс.Маркет',ozon:'OZON',shopify:'Shopify',telegram:'Telegram',tilda:'Tilda'};
const changeActionLabels={create:'Создано',update:'Изменено',send:'Отправлено'};
async function loadChangesLog(){const target=document.getElementById('changes-log');try{const response=await fetch('/api/change-log');allChangesLogEntries=await response.json();
const select=document.getElementById('changes-log-service'), current=select.value, services=[...new Set(allChangesLogEntries.map(e=>e.service))].sort();
select.innerHTML='<option value="">Все сервисы</option>'+services.map(s=>'<option value="'+s+'"'+(s===current?' selected':'')+'>'+(changeServiceLabels[s]||s)+'</option>').join('');
changesSearchResults=null;renderChangesLog();}catch(error){allChangesLogEntries=[];target.innerHTML='<p class="error">Журнал недоступен: '+error.message+'</p>';}}
function renderChangesLog(){const target=document.getElementById('changes-log'), service=document.getElementById('changes-log-service')?.value||'', query=(document.getElementById('changes-log-search')?.value||'').trim();
const source=changesSearchResults!==null?changesSearchResults:allChangesLogEntries;
const filtered=source.filter(e=>!service||e.service===service);
target.innerHTML=filtered.length?filtered.map((e,i)=>{const entityRef=e.entity_id?(e.link?'<a href="'+escapeHtml(e.link)+'" target="_blank" rel="noopener" onclick="event.stopPropagation()">'+escapeHtml(e.entity_id)+'</a>':escapeHtml(e.entity_id)):'';
return '<div class="log-row clickable" data-changes-log-index="'+i+'"><span class="log-time">'+new Date(e.created_at).toLocaleString()+'</span><b class="badge">'+(changeServiceLabels[e.service]||e.service)+'</b><span><strong>'+escapeHtml(e.entity_type)+(entityRef?' · '+entityRef:'')+'</strong> — '+(changeActionLabels[e.action]||e.action)+(e.summary?': '+escapeHtml(e.summary):'')+'</span></div>';}).join(''):'<p class="muted">'+(service||query?'Ничего не найдено'+(query?' — поиск охватывает весь журнал.':'.'):'Изменений пока не было.')+'</p>';
const rows=target.querySelectorAll('[data-changes-log-index]');rows.forEach(row=>row.onclick=()=>showChangeDetail(filtered[Number(row.dataset.changesLogIndex)]));makeRowsKeyboardAccessible(rows);}
async function searchChangesLog(){const query=(document.getElementById('changes-log-search')?.value||'').trim();
if(!query){changesSearchResults=null;renderChangesLog();return;}
try{const response=await fetch('/api/change-log?q='+encodeURIComponent(query));changesSearchResults=await response.json();renderChangesLog();}
catch(error){document.getElementById('changes-log').innerHTML='<p class="error">Поиск не удался: '+error.message+'</p>';}}
function showChangeDetail(entry){if(!entry)return;const modal=document.getElementById('log-detail-modal'), body=document.getElementById('log-detail-body'), title=document.getElementById('log-detail-title');
title.textContent=(changeServiceLabels[entry.service]||entry.service)+' · '+entry.entity_type;
const entityRef=entry.entity_id?(entry.link?'<a href="'+escapeHtml(entry.link)+'" target="_blank" rel="noopener">'+escapeHtml(entry.entity_id)+'</a>':escapeHtml(entry.entity_id)):'—';
body.innerHTML='<dt>Время</dt><dd>'+new Date(entry.created_at).toLocaleString()+'</dd><dt>Сущность</dt><dd>'+entityRef+'</dd><dt>Действие</dt><dd>'+(changeActionLabels[entry.action]||entry.action)+'</dd>'+(entry.summary?'<dt>Комментарий</dt><dd>'+escapeHtml(entry.summary)+'</dd>':'')+'<dt>Было</dt><dd><pre style="white-space:pre-wrap;word-break:break-word;margin:0;font-size:12px;max-height:200px;overflow:auto">'+escapeHtml(entry.before||'—')+'</pre></dd><dt>Стало</dt><dd><pre style="white-space:pre-wrap;word-break:break-word;margin:0;font-size:12px;max-height:200px;overflow:auto">'+escapeHtml(entry.after||'—')+'</pre></dd>';
modal.classList.add('open');}
document.getElementById('changes-log-service').onchange=renderChangesLog;
document.getElementById('changes-log-search').oninput=()=>{clearTimeout(changesSearchTimer);changesSearchTimer=setTimeout(searchChangesLog,300);};
document.getElementById('refresh-changes-log').onclick=loadChangesLog;loadChangesLog();
loadShopifyWarehouses();
async function loadShiftCloseLog(){const target=document.getElementById('shift-close-log');
try{const response=await fetch('/api/shift-close-log');const data=await response.json();const entries=data.entries||[];
target.innerHTML=entries.length?entries.map((e,i)=>'<div class="log-row clickable" data-shift-log-index="'+i+'"><span class="log-time">'+new Date(e.created_at).toLocaleString()+'</span><b class="badge '+e.status+'">'+escapeHtml(e.kind)+(e.status==='error'?' · ошибка':'')+'</b><span>'+escapeHtml(e.message)+entityLink(e.payload)+'</span></div>').join(''):'<p class="muted">Проверок пока не было.</p>';
const rows=target.querySelectorAll('[data-shift-log-index]');rows.forEach(row=>row.onclick=()=>showLogDetail(entries[Number(row.dataset.shiftLogIndex)]));makeRowsKeyboardAccessible(rows);}
catch(error){target.innerHTML='<p class="error">Журнал недоступен: '+error.message+'</p>';}}
async function loadOpenShifts(){const target=document.getElementById('shift-open-list');
try{const response=await fetch('/api/shift-open');const data=await response.json();const shifts=data.shifts||[];
target.innerHTML=shifts.length?shifts.map(s=>'<div class="log-row"><span class="log-time">'+escapeHtml(s.opened||'')+'</span><b class="badge">'+escapeHtml(s.country)+'</b><span><strong>'+escapeHtml(s.store||'—')+'</strong> · смена №'+escapeHtml(s.name)+'</span></div>').join(''):'<p class="muted">Незакрытых смен нет.</p>';}
catch(error){target.innerHTML='<p class="error">Список недоступен: '+escapeHtml(error.message)+'</p>';}}
loadOpenShifts();loadShiftCloseLog();
let settingsBaseline={novicloud:[],shopify:[],warehouses:[]};
let settingsConfirmedDiff='';
function arrayDiffCounts(before,after){const b=new Set(before),a=new Set(after);let added=0,removed=0;a.forEach(x=>{if(!b.has(x))added++;});b.forEach(x=>{if(!a.has(x))removed++;});return {added,removed};}
async function loadCategories(){const target=document.getElementById('categories-list');
try{const response=await fetch('/api/categories');const data=await response.json();const cats=data.categories||[], sel=data.selection||{novicloud:[],shopify:[]};
settingsBaseline.novicloud=sel.novicloud;settingsBaseline.shopify=sel.shopify;
target.innerHTML=cats.length?cats.map(c=>'<div class="log-row"><span style="flex:1"><strong>'+escapeHtml(c)+'</strong></span><label style="display:flex;align-items:center;gap:6px;white-space:nowrap"><input type="checkbox" class="cat-novicloud" value="'+encodeURIComponent(c)+'" '+(sel.novicloud.includes(c)?'checked':'')+'> Novicloud</label><label style="display:flex;align-items:center;gap:6px;white-space:nowrap;margin-left:18px"><input type="checkbox" class="cat-shopify" value="'+encodeURIComponent(c)+'" '+(sel.shopify.includes(c)?'checked':'')+'> Shopify</label></div>').join(''):'<p class="muted">Категории не найдены.</p>';}
catch(error){target.innerHTML='<p class="error">Список категорий недоступен: '+escapeHtml(error.message)+'</p>';}}
document.getElementById('save-settings').onclick=async()=>{const btn=document.getElementById('save-settings'), summaryEl=document.getElementById('settings-diff-summary');
const novicloud=[...document.querySelectorAll('.cat-novicloud:checked')].map(x=>decodeURIComponent(x.value));
const shopify=[...document.querySelectorAll('.cat-shopify:checked')].map(x=>decodeURIComponent(x.value));
const warehouseIds=[...document.querySelectorAll('.shopify-wh:checked')].map(x=>decodeURIComponent(x.value));
const dn=arrayDiffCounts(settingsBaseline.novicloud,novicloud), ds=arrayDiffCounts(settingsBaseline.shopify,shopify), dw=arrayDiffCounts(settingsBaseline.warehouses,warehouseIds);
const parts=[];
if(dn.added||dn.removed)parts.push('Novicloud: +'+dn.added+' / −'+dn.removed);
if(ds.added||ds.removed)parts.push('Shopify: +'+ds.added+' / −'+ds.removed);
if(dw.added||dw.removed)parts.push('Склады: +'+dw.added+' / −'+dw.removed);
const diffKey=parts.join('|');
if(diffKey&&diffKey!==settingsConfirmedDiff){settingsConfirmedDiff=diffKey;summaryEl.textContent='Изменится — '+parts.join(', ')+'. Нажмите «Подтвердить сохранение», чтобы применить.';btn.textContent='Подтвердить сохранение';return;}
settingsConfirmedDiff='';summaryEl.textContent='';btn.disabled=true;btn.textContent='Сохраняем…';
try{
await Promise.all([
fetch('/api/categories',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({novicloud,shopify})}),
fetch('/api/shopify-warehouses',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(warehouseIds)}),
]);
settingsBaseline={novicloud,shopify,warehouses:warehouseIds};
btn.textContent='Сохранено ✓';
setTimeout(()=>{btn.disabled=false;btn.textContent='Сохранить';},1500);
}catch(error){
btn.disabled=false;btn.textContent='Сохранить';
}};
const categoriesModal=document.getElementById('categories-modal');
function closeCategoriesModal(){categoriesModal.classList.remove('open');}
function switchModalTab(tab){tab=tab||'categories';
document.querySelectorAll('#modal-tabs .modal-tab-btn').forEach(b=>b.classList.toggle('active',b.dataset.modalTab===tab));
document.getElementById('modal-tab-categories').hidden=tab!=='categories';
document.getElementById('modal-tab-warehouses').hidden=tab!=='warehouses';}
document.querySelectorAll('#modal-tabs .modal-tab-btn').forEach(btn=>btn.onclick=()=>switchModalTab(btn.dataset.modalTab));
function openCategoriesModal(tab){categoriesModal.classList.add('open');
document.getElementById('categories-list').innerHTML='<p class="muted">Загрузка…</p>';
document.getElementById('shopify-warehouses').innerHTML='<p class="muted">Загрузка…</p>';
settingsConfirmedDiff='';document.getElementById('settings-diff-summary').textContent='';document.getElementById('save-settings').textContent='Сохранить';
loadCategories();loadShopifyWarehouses();switchModalTab(tab);}
document.querySelectorAll('.open-categories').forEach(btn=>btn.onclick=()=>openCategoriesModal(btn.dataset.modalTab));
document.getElementById('categories-close').onclick=closeCategoriesModal;
document.getElementById('categories-close-x').onclick=closeCategoriesModal;
categoriesModal.onclick=e=>{if(e.target===categoriesModal)closeCategoriesModal();};
function escapeHtml(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function entityLink(payloadRaw){try{const p=typeof payloadRaw==='string'?JSON.parse(payloadRaw):payloadRaw;if(p&&p.moysklad_url)return ' · <a href="'+escapeHtml(p.moysklad_url)+'" target="_blank" rel="noopener" onclick="event.stopPropagation()">'+escapeHtml(p.moysklad_label||p.moysklad_url)+'</a>';}catch(error){}return '';}
function makeRowsKeyboardAccessible(rows){rows.forEach(row=>{row.setAttribute('tabindex','0');row.setAttribute('role','button');row.onkeydown=e=>{if(e.target.closest('a'))return;if(e.key==='Enter'||e.key===' '){e.preventDefault();row.onclick&&row.onclick();}};});}
// null until the first successful load, so "not loaded" is never shown as "no errors".
let lastErrors=null,errorsLoading=false,errorsLoadError='';
const showInfoErrors=document.getElementById('show-info-errors');
try{showInfoErrors.checked=localStorage.getItem('showInfoErrors')==='1';}catch(error){}
showInfoErrors.onchange=()=>{try{localStorage.setItem('showInfoErrors',showInfoErrors.checked?'1':'0');}catch(error){}renderErrors();};
function renderErrors(){const target=document.getElementById('error-log');
const notice=errorsLoading?'<p class="muted">Загрузка журнала…</p>':errorsLoadError?'<p class="error">Журнал ошибок не загрузился: '+escapeHtml(errorsLoadError)+'. Нажмите «Обновить».</p>':'';
if(lastErrors===null){target.innerHTML=notice;return;}
const shown=lastErrors.map((e,i)=>[e,i]).filter(([e])=>showInfoErrors.checked||e.level!=='info');
const hidden=lastErrors.length-shown.length;
target.innerHTML=notice+(shown.length?shown.map(([e,i])=>'<div class="log-row clickable'+(!e.read_at?' unread':'')+'" data-error-index="'+i+'"><span class="log-time">'+new Date(e.created_at).toLocaleString()+'</span><b class="badge '+(e.level==='info'?'success':'error')+'">'+escapeHtml(e.source)+(e.level==='info'?' · уведомление':'')+'</b><span>'+escapeHtml(e.message)+'</span></div>').join(''):notice?'':'<p class="muted">Ошибок не было.</p>')+(hidden?'<p class="muted" style="font-size:13px">Скрыто уведомлений: '+hidden+'.</p>':'');
const rows=target.querySelectorAll('[data-error-index]');rows.forEach(row=>row.onclick=()=>showErrorDetail(lastErrors[Number(row.dataset.errorIndex)]));makeRowsKeyboardAccessible(rows);}
function showErrorDetail(entry){if(!entry)return;const modal=document.getElementById('log-detail-modal'), body=document.getElementById('log-detail-body'), title=document.getElementById('log-detail-title');
title.textContent=(entry.level==='info'?'Уведомление · ':'Ошибка · ')+entry.source;
body.innerHTML='<dt>Время</dt><dd>'+new Date(entry.created_at).toLocaleString()+'</dd><dt>Источник</dt><dd>'+escapeHtml(entry.source)+'</dd><dt>Сообщение</dt><dd>'+escapeHtml(entry.message)+'</dd><dt>Подробности</dt><dd><pre style="white-space:pre-wrap;word-break:break-word;margin:0;font-size:12px;max-height:320px;overflow:auto">'+escapeHtml(entry.details||'')+'</pre></dd>';
modal.classList.add('open');}
function updateErrorStatus(count){const indicator=document.getElementById('status-indicator'), badge=document.getElementById('errors-tab-badge');
if(count>0){indicator.textContent='Есть ошибки ('+count+')';indicator.classList.add('has-errors');badge.textContent=String(count);badge.hidden=false;}
else{indicator.textContent='Система готова';indicator.classList.remove('has-errors');badge.hidden=true;}}
async function refreshErrorStatus(){try{const response=await fetch('/api/errors');const data=await response.json();updateErrorStatus(data.unread_count);}catch(error){}}
async function loadErrors(){const button=document.getElementById('refresh-errors');
if(errorsLoading)return false;
errorsLoading=true;button.disabled=true;renderErrors();
const timeout=new AbortController(),timer=setTimeout(()=>timeout.abort(),60000);
try{const response=await fetch('/api/errors',{signal:timeout.signal});if(!response.ok)throw new Error('сервер ответил '+response.status);
const data=await response.json();if(!Array.isArray(data.errors))throw new Error('неожиданный ответ сервера');
lastErrors=data.errors;errorsLoadError='';return true;}
catch(error){errorsLoadError=error.name==='AbortError'?'сервер не ответил за минуту':error instanceof TypeError?'нет связи с сервером':error instanceof SyntaxError?'неожиданный ответ сервера':error.message;return false;}
finally{clearTimeout(timer);errorsLoading=false;button.disabled=false;renderErrors();}}
async function openErrorsTab(){activateTab('errors');hero.classList.add('compact');updateHash('errors');
if(await loadErrors())fetch('/api/errors/read',{method:'POST'}).then(response=>{if(response.ok)updateErrorStatus(0);}).catch(()=>{});}
document.getElementById('refresh-errors').onclick=loadErrors;
document.getElementById('status-indicator').onclick=openErrorsTab;
refreshErrorStatus();setInterval(refreshErrorStatus,60000);
const hero=document.getElementById('hero');
function activateTab(name){document.querySelectorAll('.tab-btn').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));document.querySelectorAll('.tab-panel').forEach(p=>p.classList.toggle('active',p.id==='tab-'+name));}
function currentTab(){return document.querySelector('.tab-btn.active')?.dataset.tab||'catalog';}
function updateHash(tab,sectionId){history.replaceState(null,'',sectionId?('#tab='+tab+'&section='+sectionId):('#tab='+tab));}
function closeAccordions(){document.querySelectorAll('.accordion').forEach(s=>{s.classList.remove('open');s.querySelector('.accordion-body').hidden=true;});}
function openAccordion(id){closeAccordions();const section=document.getElementById(id);section.classList.add('open');section.querySelector('.accordion-body').hidden=false;hero.classList.add('compact');updateHash(currentTab(),id);}
function toggleAccordion(section){if(section.classList.contains('open')){closeAccordions();updateHash(currentTab());}else{openAccordion(section.id);}}
document.querySelectorAll('.accordion-header').forEach(header=>{
header.onclick=e=>{if(e.target.closest('button'))return;toggleAccordion(header.closest('.accordion'));};
header.onkeydown=e=>{if(e.target.closest('button'))return;if(e.key==='Enter'||e.key===' '){e.preventDefault();toggleAccordion(header.closest('.accordion'));}};
});
document.querySelectorAll('.tab-btn').forEach(btn=>{btn.onclick=btn.dataset.tab==='errors'?openErrorsTab:()=>{activateTab(btn.dataset.tab);hero.classList.add('compact');updateHash(btn.dataset.tab);};});
document.getElementById('brand-home').onclick=()=>{activateTab('catalog');hero.classList.remove('compact');closeAccordions();updateHash('catalog');};
(function restoreFromHash(){const h=location.hash.slice(1);if(!h)return;const params=new URLSearchParams(h);const tab=params.get('tab'),section=params.get('section');
if(tab==='errors'){openErrorsTab();}else if(tab&&document.querySelector('.tab-btn[data-tab="'+tab+'"]')){activateTab(tab);hero.classList.add('compact');}
if(section&&document.getElementById(section)){openAccordion(section);}
})();
let modalReturnFocus=null;
function modalFocusables(modal){return [...modal.querySelectorAll('button,a[href],input,select,textarea,[tabindex]')].filter(el=>!el.disabled&&el.tabIndex!==-1&&el.offsetParent!==null);}
new MutationObserver(muts=>{muts.forEach(m=>{const el=m.target;if(!(el instanceof Element)||!el.classList.contains('modal-overlay'))return;
if(el.classList.contains('open')){modalReturnFocus=document.activeElement;const focusables=modalFocusables(el);(focusables[0]||el).focus();}
else if(modalReturnFocus){modalReturnFocus.focus();modalReturnFocus=null;}
});}).observe(document.body,{attributes:true,attributeFilter:['class'],subtree:true});
document.addEventListener('keydown',e=>{const modal=document.querySelector('.modal-overlay.open');if(!modal)return;
if(e.key==='Escape'){modal.classList.remove('open');return;}
if(e.key!=='Tab')return;
const focusables=modalFocusables(modal);if(!focusables.length)return;
const first=focusables[0],last=focusables[focusables.length-1];
if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}
else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}
});
</script></body></html>""".encode("utf-8")
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8")])
        return [body]
    if path == "/api/compare-stream":
        start_response("200 OK", [("Content-Type", "application/x-ndjson; charset=utf-8")])
        return _compare_stream()
    if path == "/api/sync-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        entries = SyncLog().search(query) if query else SyncLog().recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/yandex-market-sync-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        entries = YandexMarketSyncLog().search(query) if query else YandexMarketSyncLog().recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path.startswith("/labels/site/"):
        return _site_label(path, start_response)
    if path.startswith("/labels/"):
        return _yandex_market_label(path, start_response)
    if path == "/api/yandex-market/webhook/notification" and environ.get("REQUEST_METHOD") == "POST":
        return _yandex_market_webhook(environ, start_response)
    if path == "/api/shopify/webhook/orders" and environ.get("REQUEST_METHOD") == "POST":
        return _shopify_order_webhook(environ, start_response)
    if path == "/api/ozon/webhook/notifications" and environ.get("REQUEST_METHOD") == "POST":
        return _ozon_webhook(environ, start_response)
    if path == "/api/planfix/webhook" and environ.get("REQUEST_METHOD") == "POST":
        return _planfix_webhook(environ, start_response)
    if path == "/api/site/stock.json" and environ.get("REQUEST_METHOD") in ("GET", "HEAD"):
        return _site_stock_json(environ, start_response)
    if path == "/api/tilda/webhook/orders" and environ.get("REQUEST_METHOD") == "POST":
        return _tilda_order_webhook(environ, start_response)
    if path == "/api/tilda-sync-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        tilda_log = YandexMarketSyncLog("data/tilda_sync.sqlite3")
        entries = tilda_log.search(query) if query else tilda_log.recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/acquiring-log":
        from .acquiring_sync import AcquiringLog
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        acquiring_log = AcquiringLog()
        entries = acquiring_log.search(query) if query else acquiring_log.recent(days=14)
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/planfix/webhook/new-goods" and environ.get("REQUEST_METHOD") == "POST":
        return _planfix_new_goods_webhook(environ, start_response)
    if path == "/api/planfix-sync-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        entries = PlanFixSyncLog().search(query) if query else PlanFixSyncLog().recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/shift-close-log":
        settings = Settings.from_env()
        payload = dumps(
            {"dry_run": settings.moysklad_shift_close_dry_run, "entries": ShiftCloseLog().recent()},
            ensure_ascii=False, default=str,
        ).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/categories" and environ.get("REQUEST_METHOD") == "POST":
        selection = CategorySyncConfig().save(_read_json_body(environ))
        payload = dumps(selection, ensure_ascii=False).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/categories":
        settings = Settings.from_env()
        client = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
        try:
            categories = [str(folder.get("name") or "") for folder in client.product_categories()]
        finally:
            client.close()
        categories = sorted(name for name in categories if name)
        payload = dumps(
            {"categories": categories, "selection": CategorySyncConfig().load()},
            ensure_ascii=False,
        ).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/shopify-warehouses" and environ.get("REQUEST_METHOD") == "POST":
        selection = ShopifyWarehouseConfig().save(_read_json_body(environ))
        payload = dumps(selection, ensure_ascii=False).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/shopify-warehouses":
        settings = Settings.from_env()
        client = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
        try:
            available = available_warehouses(client)
        finally:
            client.close()
        payload = dumps(
            {"available": available, "selection": ShopifyWarehouseConfig().load()},
            ensure_ascii=False,
        ).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/shopify-sync-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        entries = ShopifySyncLog().search(query) if query else ShopifySyncLog().recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/ozon-sync-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        ozon_log = YandexMarketSyncLog("data/ozon_sync.sqlite3")
        entries = ozon_log.search(query) if query else ozon_log.recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/review-sync-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        review_log = YandexMarketSyncLog("data/review_sync.sqlite3")
        entries = review_log.search(query) if query else review_log.recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/review-rules":
        payload = dumps(
            {"review": ReviewRulesStore().get("review"), "question": ReviewRulesStore().get("question")},
            ensure_ascii=False,
        ).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/change-log":
        query = parse_qs(environ.get("QUERY_STRING", "")).get("q", [""])[0].strip()
        change_log = ChangeLog()
        entries = change_log.search(query) if query else change_log.recent()
        payload = dumps(entries, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/shift-open":
        # Read-only: shows what's currently open. Closing only ever happens
        # from the scheduled worker at 23:50 Moscow time — there is no way
        # for a user action to trigger a real close.
        settings = Settings.from_env()
        client = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
        try:
            shifts = list_open_shifts(client)
        finally:
            client.close()
        payload = dumps({"shifts": shifts}, ensure_ascii=False, default=str).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/errors":
        error_log = ErrorLog()
        payload = dumps(
            {"unread_count": error_log.unread_count(), "errors": error_log.recent()},
            ensure_ascii=False, default=str,
        ).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [payload]
    if path == "/api/errors/read" and environ.get("REQUEST_METHOD") == "POST":
        ErrorLog().mark_all_read()
        start_response("200 OK", [("Content-Type", "application/json; charset=utf-8")])
        return [b'{"ok": true}']
    if path != "/generate":
        start_response("404 Not Found", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Not found"]
    cached = _cached_catalogs()
    if cached is None:
        # No slow fallback fetch here on purpose: the download button is only
        # ever enabled right after a successful "Сравнить каталоги" run, so a
        # missing/expired cache means that comparison is stale, not that this
        # request should silently repeat its ~30-80s full-catalog fetch (that
        # repeat fetch is what made downloads look hung before this cache
        # existed). Ask the user to re-run the comparison instead.
        message = "Сравнение устарело — нажмите «Сравнить каталоги» ещё раз."
        start_response("409 Conflict", [("Content-Type", "text/plain; charset=utf-8")])
        return [message.encode("utf-8")]
    moysklad_products, novicloud_products = cached
    params = parse_qs(environ.get("QUERY_STRING", ""))
    codes = set(params.get("codes", [""])[0].split(",")) if params.get("codes") else set()
    categories = tuple(CategorySyncConfig().load()["novicloud"])
    rows = rows_for_codes(moysklad_products, novicloud_products, codes, categories)
    format_name = params.get("format", ["xlsx"])[0]
    if format_name == "csv":
        content, content_type, filename = csv_bytes(rows), "text/csv; charset=utf-8", "novicloud-import.csv"
    else:
        content, content_type, filename = xlsx_bytes(rows), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "novicloud-import.xlsx"
    start_response("200 OK", [("Content-Type", content_type), ("Content-Disposition", f'attachment; filename="{escape(filename)}"')])
    return [content]


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    """wsgiref's default server handles one request at a time — a single
    slow handler (one that waits on several external APIs) would otherwise
    block every other incoming webhook (Yandex Market, OZON, Shopify) behind
    it for its whole duration. Kept as a general safeguard even though the
    Telegram order Q&A work that first triggered this concern no longer runs
    on this server at all — see telegram_qa_worker.py, which pulls messages
    via polling instead (Telegram can't reach this VPS on any inbound path)."""

    daemon_threads = True


def main() -> None:
    make_server("0.0.0.0", 8080, application, server_class=_ThreadingWSGIServer).serve_forever()

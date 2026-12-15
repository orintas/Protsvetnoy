from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Settings
from .error_log import ErrorLog
from .label_caption import build_caption
from .moysklad import MoySkladClient
from .telegram_client import TelegramClient
from .yandex_delivery_client import YandexDeliveryClient
from .yandex_market_order_sync import LABEL_LINK_ATTRIBUTE_ID, LABELS_BASE_URL
from .yandex_market_sync import YandexMarketSyncLog

POLL_INTERVAL_SECONDS = 120
LOOKBACK = timedelta(days=7)
# How long a paid order may take to arrive by webhook, and a label to become
# printable, before staff are told to act by hand.
GRACE = timedelta(minutes=30)


def label_signature(request_id: str, secret: str) -> str:
    """Same idea as yandex_market_order_sync.label_link_signature: the web
    interface has no auth, so only signed label links are served."""
    return hmac.new(secret.encode(), f"site:{request_id}".encode(), hashlib.sha256).hexdigest()[:32]


def label_url(request_id: str, secret: str) -> str:
    return f"{LABELS_BASE_URL}/site/{request_id}/{label_signature(request_id, secret)}.pdf"


def _link_label(*, order: dict[str, Any], order_id: str, request_id: str, moysklad: MoySkladClient, secret: str, log: YandexMarketSyncLog) -> None:
    moysklad.update_customer_order_link_attribute(str(order["id"]), LABEL_LINK_ATTRIBUTE_ID, label_url(request_id, secret))
    log.add("label_linked", "success", f"Заказ {order_id}: ссылка на стикер сохранена в МойСклад", order_id)


def _created_at(request: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(str((request.get("state") or {}).get("timestamp")).replace("Z", "+00:00"))
    except ValueError:
        return None


def _items(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"sku": item.get("article") or item.get("name"), "count": item.get("count", 1)} for item in (request.get("request") or {}).get("items") or []]


def _warn_once(kind: str, order_id: str, message: str, *, telegram: TelegramClient, chat_id: str, log: YandexMarketSyncLog, errors: ErrorLog) -> None:
    if log.has_success(kind, order_id):
        return
    telegram.send_message(chat_id=chat_id, text=f"⚠️ {message}")
    log.add(kind, "success", message, order_id)
    errors.add("tilda_label_sync", message)


def run_once(*, delivery: YandexDeliveryClient, moysklad: MoySkladClient, link_secret: str, telegram: TelegramClient, chat_id: str, log: YandexMarketSyncLog, errors: ErrorLog, now: datetime | None = None) -> None:
    """Sends the Яндекс Доставка label of each site order to the label chat and
    links it from the MoySklad order ("Ссылка на этикетку"), where the main
    warehouse prints from.

    Tilda creates the delivery request itself after payment, under the same
    number as the site order (operator_request_id), so requests are matched
    by it. A request whose order never reached MoySklad means the order
    webhook is broken (2026-12-14: it had never been connected, and two paid
    orders went unnoticed) — staff are told instead of silently waiting."""
    now = now or datetime.now(timezone.utc)
    for request in delivery.requests_created(since=now - LOOKBACK, until=now + timedelta(minutes=5)):
        order_id = str(((request.get("request") or {}).get("info") or {}).get("operator_request_id") or "")
        status = str((request.get("state") or {}).get("status") or "")
        if not order_id or status.startswith("CANCEL") or (log.has_success("label_sent", order_id) and log.has_success("label_linked", order_id)):
            continue
        created = _created_at(request)
        overdue = created is not None and now - created > GRACE
        if not log.has_success("order_created", order_id):
            if overdue:
                _warn_once("order_not_received", order_id,
                           f"Заказ с сайта (номер в Tilda {order_id}) есть в Яндекс Доставке, но не пришёл в МойСклад. Проверьте Webhook в Tilda и заведите заказ вручную.",
                           telegram=telegram, chat_id=chat_id, log=log, errors=errors)
            continue
        order = moysklad.customer_order_by_external_code(f"tilda-{order_id}")
        if order is None:  # deleted by hand
            continue
        # The only number shown in Telegram; Tilda's stays in the order's description.
        number = str(order.get("name") or order_id)
        if not log.has_success("label_linked", order_id):
            try:
                _link_label(order=order, order_id=order_id, request_id=request["request_id"], moysklad=moysklad, secret=link_secret, log=log)
            except Exception as error:  # retried on the next poll; must not hold up the Telegram label
                if overdue:
                    _warn_once("label_link_failed", order_id, f"Заказ с сайта №{number}: не удалось записать ссылку на стикер в МойСклад: {error}",
                               telegram=telegram, chat_id=chat_id, log=log, errors=errors)
        if log.has_success("label_sent", order_id):
            continue
        try:
            pdf = delivery.label(request["request_id"])
        except Exception as error:
            if overdue:
                _warn_once("label_failed", order_id,
                           f"Заказ с сайта №{number}: стикер Яндекс Доставки не удалось получить автоматически, скачайте его в кабинете Яндекс Доставки. Причина: {error}",
                           telegram=telegram, chat_id=chat_id, log=log, errors=errors)
            continue
        result = telegram.send_document(
            chat_id=chat_id, document=pdf, filename=f"{number}.pdf", parse_mode="HTML",
            caption=build_caption(marketplace="Сайт protsvetnoy.com", store_name="Яндекс Доставка — Основной склад", order_label=f"Заказ №{number}", items=_items(request)),
        )
        log.add("label_sent", "success", f"Заказ {order_id}: стикер Яндекс Доставки отправлен в Telegram", order_id,
                {"message_id": ((result or {}).get("result") or {}).get("message_id"), "request_id": request["request_id"]})


def poll(settings: Settings, log: YandexMarketSyncLog, errors: ErrorLog) -> None:
    chat_id = settings.telegram_site_delivery_chat_id or settings.telegram_label_chat_id
    if not (settings.yandex_delivery_api_key and settings.telegram_bot_token and chat_id):
        return
    delivery = YandexDeliveryClient(api_key=settings.yandex_delivery_api_key)
    telegram = TelegramClient(bot_token=settings.telegram_bot_token, proxy=settings.telegram_proxy_url)
    moysklad = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
    try:
        run_once(delivery=delivery, moysklad=moysklad, link_secret=settings.yandex_delivery_api_key, telegram=telegram, chat_id=chat_id, log=log, errors=errors)
    finally:
        delivery.close()
        moysklad.close()
        telegram.close()

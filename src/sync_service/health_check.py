from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings
from .error_log import ErrorLog
from .moysklad import MoySkladClient
from .ozon_client import OzonClient
from .shift_closer import ShiftCloseLog
from .shopify_client import ShopifyClient
from .shopify_sync import ShopifySyncLog
from .sync_log import SyncLog
from .telegram_client import TelegramClient
from .yandex_market_sync import YandexMarketSyncLog

MOSCOW = ZoneInfo("Europe/Moscow")

# How often the worker itself ticks — independent of each check's own
# staleness threshold below.
WORKER_TICK_SECONDS = 1800


class HealthState:
    """Remembers each check's last known result, so a failure is logged to
    the shared error journal once on the healthy→unhealthy transition —
    not every tick for as long as the same issue is ongoing — and a
    recovery is logged once too, so "it's fixed now" is visible without
    having to keep checking by hand."""

    def __init__(self, path: str = "data/health_check.sqlite3") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS check_state (name TEXT PRIMARY KEY, ok INTEGER NOT NULL, updated_at TEXT NOT NULL)")

    def was_ok(self, name: str) -> bool | None:
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT ok FROM check_state WHERE name=?", (name,)).fetchone()
            return bool(row[0]) if row else None

    def set_ok(self, name: str, ok: bool) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO check_state(name, ok, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET ok=excluded.ok, updated_at=excluded.updated_at",
                (name, int(ok), datetime.now(timezone.utc).isoformat()),
            )


@dataclass
class CheckResult:
    name: str
    label: str
    applicable: bool
    ok: bool
    detail: str


def _minutes_since(entries: list[dict[str, Any]], now: datetime) -> float | None:
    if not entries:
        return None
    latest = max(datetime.fromisoformat(e["created_at"]) for e in entries)
    return (now.astimezone(timezone.utc) - latest.astimezone(timezone.utc)).total_seconds() / 60


def _heartbeat_check(name: str, label: str, *, applicable: bool, entries: list[dict[str, Any]], now: datetime, max_age_minutes: float) -> CheckResult:
    if not applicable:
        return CheckResult(name, label, applicable=False, ok=True, detail="")
    age = _minutes_since(entries, now)
    if age is None:
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: проверок ещё не было")
    if age > max_age_minutes:
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: последняя проверка была {age:.0f} мин назад (ожидалось не больше {max_age_minutes:.0f})")
    return CheckResult(name, label, applicable=True, ok=True, detail="")


def check_novicloud_sales(log: SyncLog, now: datetime) -> CheckResult:
    """Heartbeat fires every ~15 min tick regardless of hour (see
    novicloud_retail_sync.run_once's unconditional "run" summary)."""
    entries = [e for e in log.recent(limit=20) if e["kind"] == "run"]
    return _heartbeat_check("novicloud_sales", "Продажи Novicloud", applicable=True, entries=entries, now=now, max_age_minutes=25)


def check_yandex_market_stock(log: YandexMarketSyncLog, now: datetime) -> CheckResult:
    """Only counts successful ticks as the heartbeat — a sync that's firing
    every 10 minutes but failing every single time (confirmed live
    2026-10-01: Yandex's own API returned 500 for this account's offer
    listing for hours) still produces fresh "stock_sync" log rows, so
    counting any status here would have reported healthy the whole time.

    The worker sleeps 10 min between ticks from whenever it was started, so
    its first run of the day can land as late as ~9:10 — until then the last
    success is legitimately last night's (confirmed live 2026-11-15: "667
    мин назад" at 9:01). Like the Shopify stock check, the staleness clock
    starts at the window opening, not overnight."""
    now_moscow = now.astimezone(MOSCOW)
    applicable = 9 <= now_moscow.hour < 22
    window_start = now_moscow.replace(hour=9, minute=0, second=0, microsecond=0)
    entries = [e for e in log.recent(limit=40) if e["kind"] == "stock_sync" and e["status"] == "success"]
    entries.append({"created_at": window_start.isoformat()})
    return _heartbeat_check("yandex_market_stock", "Остатки Яндекс.Маркет", applicable=applicable, entries=entries, now=now, max_age_minutes=18)


def check_site_stock(log: YandexMarketSyncLog, now: datetime) -> CheckResult:
    """Round the clock, like the worker itself — the site sells at night.
    Only successful runs count, for the same reason as the Yandex Market
    check above."""
    entries = [e for e in log.recent(limit=40) if e["kind"] == "stock_sync" and e["status"] == "success"]
    return _heartbeat_check("site_stock", "Остатки сайта (Tilda)", applicable=True, entries=entries, now=now, max_age_minutes=30)


def check_shopify_catalog(log: ShopifySyncLog, now: datetime) -> CheckResult:
    """Keys off the nightly "catalog_run" summary (always logged as success
    once the full pass completes, see shopify_sync.sync_catalog) rather than
    individual catalog_created/catalog_update/catalog_error rows — those can
    legitimately be zero on a quiet night (nothing changed) or, the gap this
    replaces, all failures, which used to still count as "it ran"."""
    entries = log.recent(limit=1, kind="catalog_run")
    return _heartbeat_check("shopify_catalog", "Каталог Shopify", applicable=True, entries=entries, now=now, max_age_minutes=26 * 60)


def check_shopify_stock(log: ShopifySyncLog, now: datetime) -> CheckResult:
    """The stock worker sleeps 30 min between ticks from whenever it was
    started, so its first run of the day can land as late as ~9:30 — until
    then the last run is legitimately last night's (confirmed live
    2026-10-28: "689 мин назад" at 9:18, recovered by itself at 9:48). The
    staleness clock therefore starts at the window opening, not overnight."""
    now_moscow = now.astimezone(MOSCOW)
    applicable = 9 <= now_moscow.hour < 22
    window_start = now_moscow.replace(hour=9, minute=0, second=0, microsecond=0)
    entries = log.recent(limit=1, kind="stock_run") + [{"created_at": window_start.isoformat()}]
    return _heartbeat_check("shopify_stock", "Остатки Shopify", applicable=applicable, entries=entries, now=now, max_age_minutes=40)


def check_shift_closer(log: ShiftCloseLog, now: datetime) -> CheckResult:
    name, label = "shift_closer", "Закрытие смен"
    now_moscow = now.astimezone(MOSCOW)
    last_run_date = log.last_run_date()
    if last_run_date is None:
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: проверок ещё не было")
    try:
        last_run = datetime.fromisoformat(last_run_date).date()
    except ValueError:
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: не удалось разобрать дату последнего запуска «{last_run_date}»")
    ok = last_run >= now_moscow.date() - timedelta(days=1)
    detail = "" if ok else f"{label}: последний успешный запуск был {last_run_date}, это больше суток назад"
    return CheckResult(name, label, applicable=True, ok=ok, detail=detail)


def check_shopify_webhook(client: ShopifyClient | None) -> CheckResult:
    name, label = "shopify_webhook", "Вебхук заказов Shopify"
    if client is None:
        return CheckResult(name, label, applicable=False, ok=True, detail="")
    try:
        webhooks = client.webhooks(topic="orders/create")
    except Exception as error:
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: не удалось проверить — {error}")
    alive = any("/api/shopify/webhook/orders" in (w.get("address") or "") for w in webhooks)
    detail = "" if alive else f"{label}: подписка orders/create не найдена в Shopify — заказы не будут попадать в МойСклад автоматически"
    return CheckResult(name, label, applicable=True, ok=alive, detail=detail)


def check_ozon_webhook(client: OzonClient | None) -> CheckResult:
    name, label = "ozon_webhook", "Вебхук OZON"
    if client is None:
        return CheckResult(name, label, applicable=False, ok=True, detail="")
    try:
        result = client.notification_list()
    except Exception as error:
        # OZON's per-second rate limit is shared with every other worker on
        # the same Client-Id, so this check alone kept tripping it (HTTP 429
        # still after JsonClient's retries, 13 false failure/recovery pairs
        # in 3 days, confirmed live 2026-10-28) while the webhook itself was
        # fine. Not knowing this tick isn't the same as knowing it's broken:
        # skip, keep the previous state, and try again next tick.
        if "HTTP 429" in str(error):
            return CheckResult(name, label, applicable=False, ok=True, detail="")
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: не удалось проверить — {error}")
    matching = [u for u in result.get("urls", []) if "/api/ozon/webhook/notifications" in (u.get("url") or "")]
    if not matching:
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: подписка не найдена в OZON — этикетки не будут отправляться автоматически")
    entry = matching[0]
    if not entry.get("enable"):
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: подписка отключена в OZON")
    if entry.get("availability_status") == "RED":
        return CheckResult(name, label, applicable=True, ok=False, detail=f"{label}: статус RED ({entry.get('reason_details') or 'причина не указана'})")
    return CheckResult(name, label, applicable=True, ok=True, detail="")


OZON_API_KEY = "ozon_api_key"


def check_ozon_api_key(client: Any) -> CheckResult:
    """Our own OZON key (labels, stock, reviews) — separate from the one in
    MoySklad's integration. It expired unnoticed in mid-December 2026: the
    orders check below treats any API error as "couldn't look" and skips."""
    name, label = OZON_API_KEY, "Ключ API OZON"
    if client is None:
        return CheckResult(name, label, applicable=False, ok=True, detail="")
    try:
        client.roles()
    except Exception as error:
        if not any(code in str(error) for code in ("HTTP 401", "HTTP 403")):
            return CheckResult(name, label, applicable=False, ok=True, detail="")  # a blip says nothing about the key
        reason = "истёк срок действия" if "expired" in str(error) else "OZON отклоняет ключ"
        detail = (
            f"{label}: {reason}. Этикетки, остатки и отзывы OZON не работают. "
            "Создайте новый ключ (тип Admin) в кабинете OZON ООО «Цветной мир»: Настройки → Seller API, "
            "обновите секрет OZON_API_KEY в GitHub и запустите выкладку."
        )
        return CheckResult(name, label, applicable=True, ok=False, detail=detail)
    return CheckResult(name, label, applicable=True, ok=True, detail="")


# OZON's own MoySklad integration creates the customerorder for every
# posting; it usually lands within ~5 minutes. Its OZON API key expires, and
# then it silently stops — the MoySklad overview still says «Подключено»
# (confirmed live 2026-12-08/09: 9 postings over ~1.5 days went missing
# before anyone noticed).
OZON_ORDER_MAX_DELAY_MINUTES = 60
OZON_ORDER_LOOKBACK_DAYS = 3
OZON_ORDER_IGNORED_STATUSES = {"cancelled", "not_accepted"}
OZON_ORDERS_IN_MOYSKLAD = "ozon_orders_in_moysklad"


def check_ozon_orders_in_moysklad(ozon: Any, moysklad: Any, now: datetime) -> CheckResult:
    name, label = OZON_ORDERS_IN_MOYSKLAD, "Заказы OZON в МойСклад"
    if ozon is None or moysklad is None:
        return CheckResult(name, label, applicable=False, ok=True, detail="")
    since = (now - timedelta(days=OZON_ORDER_LOOKBACK_DAYS)).astimezone(timezone.utc)
    cutoff = (now - timedelta(minutes=OZON_ORDER_MAX_DELAY_MINUTES)).astimezone(timezone.utc)
    try:
        postings = ozon.fbs_postings(since=since.strftime("%Y-%m-%dT%H:%M:%SZ"), to=cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"))
        due = [
            str(p["posting_number"]) for p in postings
            if p.get("posting_number") and p.get("status") not in OZON_ORDER_IGNORED_STATUSES
        ]
        existing = moysklad.existing_customer_order_names(due) if due else set()
    except Exception:
        # Not knowing isn't the same as knowing it's broken (OZON 429s, a
        # MoySklad blip): keep the previous state, look again next tick.
        return CheckResult(name, label, applicable=False, ok=True, detail="")
    missing = [number for number in due if number not in existing]
    if not missing:
        return CheckResult(name, label, applicable=True, ok=True, detail="")
    shown = ", ".join(missing[:10]) + (f" и ещё {len(missing) - 10}" if len(missing) > 10 else "")
    detail = (
        f"{label}: {len(missing)} отправл. OZON больше {OZON_ORDER_MAX_DELAY_MINUTES} мин без заказа в МойСклад ({shown}). "
        "Проверьте интеграцию OZON в МойСклад: Онлайн-торговля → магазин Ozon → шестерёнка. "
        "Если там «Нет подключения» — истёк API-ключ OZON, создайте новый (тип Admin) и вставьте его."
    )
    return CheckResult(name, label, applicable=True, ok=False, detail=detail)


def _record(state: HealthState, errors: ErrorLog, result: CheckResult, *, notify: Any = None) -> None:
    """notify(text): optional extra channel (Telegram) for the same
    once-per-transition messages; its failure never blocks the journal."""
    if not result.applicable:
        return
    was_ok = state.was_ok(result.name)
    message = None
    if not result.ok and was_ok is not False:
        message = result.detail or f"{result.label}: не работает"
        errors.add("health_check", message)
    elif result.ok and was_ok is False:
        message = f"{result.label}: снова работает"
        errors.add("health_check", message, level="info")
    state.set_ok(result.name, result.ok)
    if message and notify is not None:
        try:
            notify(("⚠️ " if not result.ok else "✅ ") + message)
        except Exception as error:
            errors.add("health_check", f"{result.label}: не удалось отправить уведомление в Telegram: {error}")


def run_once(settings: Settings, state: HealthState, errors: ErrorLog, *, now: datetime | None = None) -> list[CheckResult]:
    now = now or datetime.now(timezone.utc)
    results = [
        check_novicloud_sales(SyncLog(), now),
        check_yandex_market_stock(YandexMarketSyncLog(), now),
        check_site_stock(YandexMarketSyncLog("data/tilda_sync.sqlite3"), now),
        check_shopify_catalog(ShopifySyncLog(), now),
        check_shopify_stock(ShopifySyncLog(), now),
        check_shift_closer(ShiftCloseLog(), now),
    ]

    shopify_client = None
    if settings.shopify_shop_domain and settings.shopify_access_token:
        shopify_client = ShopifyClient(shop_domain=settings.shopify_shop_domain, access_token=settings.shopify_access_token, api_version=settings.shopify_api_version)
    try:
        results.append(check_shopify_webhook(shopify_client))
    finally:
        if shopify_client is not None:
            shopify_client.close()

    ozon_client = None
    if settings.ozon_client_id and settings.ozon_api_key:
        ozon_client = OzonClient(client_id=settings.ozon_client_id, api_key=settings.ozon_api_key)
    moysklad_client = None
    if ozon_client is not None and settings.moysklad_token:
        moysklad_client = MoySkladClient(base_url=settings.moysklad_base_url, token=settings.moysklad_token)
    try:
        results.append(check_ozon_api_key(ozon_client))
        results.append(check_ozon_webhook(ozon_client))
        results.append(check_ozon_orders_in_moysklad(ozon_client, moysklad_client, now))
    finally:
        if ozon_client is not None:
            ozon_client.close()
        if moysklad_client is not None:
            moysklad_client.close()

    telegram_notify = None
    if settings.telegram_bot_token and settings.telegram_label_chat_id:
        def telegram_notify(text: str) -> None:
            telegram = TelegramClient(bot_token=settings.telegram_bot_token, proxy=settings.telegram_proxy_url)
            try:
                telegram.send_message(chat_id=settings.telegram_label_chat_id, text=text)
            finally:
                telegram.close()

    for result in results:
        # Only these OZON checks go to the labels chat (the people handling
        # OZON orders); the rest stay journal-only as before.
        _record(state, errors, result, notify=telegram_notify if result.name in (OZON_API_KEY, OZON_ORDERS_IN_MOYSKLAD) else None)
    return results


def worker() -> None:
    settings = Settings.from_env()
    state = HealthState()
    errors = ErrorLog()
    while True:
        try:
            run_once(settings, state, errors)
        except Exception as error:
            errors.log_exception("health_check_worker", error, context="Ошибка воркера проверки состояния синхронизаций")
        time.sleep(WORKER_TICK_SECONDS)

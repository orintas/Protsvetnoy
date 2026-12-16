from datetime import datetime, timedelta, timezone

from sync_service.error_log import ErrorLog
from sync_service.health_check import (
    CheckResult,
    HealthState,
    _heartbeat_check,
    _record,
    check_novicloud_sales,
    check_ozon_api_key,
    check_ozon_orders_in_moysklad,
    check_ozon_webhook,
    check_shift_closer,
    check_shopify_catalog,
    check_shopify_stock,
    check_shopify_webhook,
    check_yandex_market_stock,
    run_once,
)
from sync_service.shift_closer import ShiftCloseLog
from sync_service.shopify_sync import ShopifySyncLog
from sync_service.sync_log import SyncLog
from sync_service.yandex_market_sync import YandexMarketSyncLog

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)  # 15:00 Moscow, within all business-hours windows


def _iso(dt):
    return dt.isoformat()


def test_heartbeat_check_not_applicable_skips_entirely():
    result = _heartbeat_check("x", "X", applicable=False, entries=[], now=NOW, max_age_minutes=10)
    assert result.applicable is False
    assert result.ok is True


def test_heartbeat_check_fails_when_no_entries_ever():
    result = _heartbeat_check("x", "X", applicable=True, entries=[], now=NOW, max_age_minutes=10)
    assert result.ok is False
    assert "проверок ещё не было" in result.detail


def test_heartbeat_check_fails_when_stale():
    entries = [{"created_at": _iso(NOW - timedelta(minutes=40))}]
    result = _heartbeat_check("x", "X", applicable=True, entries=entries, now=NOW, max_age_minutes=10)
    assert result.ok is False
    assert "40" in result.detail


def test_heartbeat_check_ok_when_recent():
    entries = [{"created_at": _iso(NOW - timedelta(minutes=2))}]
    result = _heartbeat_check("x", "X", applicable=True, entries=entries, now=NOW, max_age_minutes=10)
    assert result.ok is True


def test_check_novicloud_sales_uses_run_kind_only(tmp_path):
    log = SyncLog(str(tmp_path / "sync.sqlite3"))
    log.add("sale", "success", "unrelated", "ext-1")
    log.add("run", "success", "heartbeat")
    result = check_novicloud_sales(log, datetime.now(timezone.utc))  # real "now" — the entry was just inserted with a real timestamp
    assert result.ok is True


def test_check_yandex_market_stock_not_applicable_outside_hours(tmp_path):
    log = YandexMarketSyncLog(str(tmp_path / "ym.sqlite3"))
    night = datetime(2026, 9, 29, 1, 0, tzinfo=timezone.utc)  # 04:00 Moscow
    result = check_yandex_market_stock(log, night)
    assert result.applicable is False


def test_check_yandex_market_stock_fails_when_stale_during_hours(tmp_path):
    log = YandexMarketSyncLog(str(tmp_path / "ym.sqlite3"))
    result = check_yandex_market_stock(log, NOW)  # no entries at all
    assert result.applicable is True
    assert result.ok is False


def test_check_yandex_market_stock_fails_when_every_recent_attempt_errored(tmp_path):
    """The real incident this fixes: Yandex's own API returned 500 for this
    account's offer listing for hours, so every ~10-minute tick produced a
    fresh "stock_sync" row — just all status=error. The old check counted
    any status as a heartbeat and reported healthy the whole time."""
    log = YandexMarketSyncLog(str(tmp_path / "ym.sqlite3"))
    log.add("stock_sync", "error", "ТМ Авиапарк: ошибка синхронизации остатков: HTTP 500", None)
    result = check_yandex_market_stock(log, datetime.now(timezone.utc))
    assert result.ok is False


def test_check_yandex_market_stock_gives_the_first_morning_run_time_to_happen(tmp_path):
    log = YandexMarketSyncLog(str(tmp_path / "ym.sqlite3"))
    morning = datetime(2026, 11, 15, 6, 1, tzinfo=timezone.utc)  # 9:01 Moscow, last success was last night
    assert check_yandex_market_stock(log, morning).ok is True
    assert check_yandex_market_stock(log, morning + timedelta(minutes=30)).ok is False  # 9:31, still nothing


def test_check_shopify_catalog_ok_on_a_recent_run_with_no_changes(tmp_path):
    """A quiet night (nothing changed) legitimately produces zero
    catalog_created/catalog_update/catalog_error rows — only the unconditional
    per-run "catalog_run" summary, which this check now keys off instead."""
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    log.add("catalog_run", "success", "Синхронизация каталога завершена: проверено 50, изменилось 0")
    result = check_shopify_catalog(log, datetime.now(timezone.utc))
    assert result.ok is True


def test_check_shopify_catalog_fails_when_stale(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    result = check_shopify_catalog(log, NOW)  # no entries at all
    assert result.ok is False


def test_check_shift_closer_ok_when_ran_today_or_yesterday(tmp_path):
    log = ShiftCloseLog(str(tmp_path / "shift.sqlite3"))
    log.set_last_run_date("2026-09-28")  # yesterday relative to NOW (Moscow date 2026-09-29)
    result = check_shift_closer(log, NOW)
    assert result.ok is True


def test_check_shift_closer_fails_when_missed_more_than_a_day(tmp_path):
    log = ShiftCloseLog(str(tmp_path / "shift.sqlite3"))
    log.set_last_run_date("2026-09-26")
    result = check_shift_closer(log, NOW)
    assert result.ok is False
    assert "2026-09-26" in result.detail


def test_check_shift_closer_fails_when_never_run(tmp_path):
    log = ShiftCloseLog(str(tmp_path / "shift.sqlite3"))
    result = check_shift_closer(log, NOW)
    assert result.ok is False


class FakeShopifyClient:
    def __init__(self, webhooks=None, raise_error=None):
        self._webhooks = webhooks or []
        self._raise = raise_error

    def webhooks(self, *, topic=None):
        if self._raise:
            raise self._raise
        return self._webhooks


def test_check_shopify_webhook_none_client_is_not_applicable():
    result = check_shopify_webhook(None)
    assert result.applicable is False


def test_check_shopify_webhook_ok_when_registered():
    client = FakeShopifyClient(webhooks=[{"address": "https://protsvetnoy.us/api/shopify/webhook/orders", "topic": "orders/create"}])
    result = check_shopify_webhook(client)
    assert result.ok is True


def test_check_shopify_webhook_fails_when_missing():
    client = FakeShopifyClient(webhooks=[])
    result = check_shopify_webhook(client)
    assert result.ok is False
    assert "не найдена" in result.detail


def test_check_shopify_webhook_fails_on_api_error():
    client = FakeShopifyClient(raise_error=RuntimeError("boom"))
    result = check_shopify_webhook(client)
    assert result.ok is False
    assert "boom" in result.detail


class FakeOzonClient:
    def __init__(self, urls=None, raise_error=None):
        self._urls = urls or []
        self._raise = raise_error

    def notification_list(self):
        if self._raise:
            raise self._raise
        return {"urls": self._urls}


def test_check_ozon_webhook_none_client_is_not_applicable():
    assert check_ozon_webhook(None).applicable is False


def test_check_ozon_webhook_ok_when_green_and_enabled():
    client = FakeOzonClient(urls=[{"url": "https://protsvetnoy.us/api/ozon/webhook/notifications", "enable": True, "availability_status": "GREEN"}])
    result = check_ozon_webhook(client)
    assert result.ok is True


def test_check_ozon_webhook_fails_when_disabled():
    client = FakeOzonClient(urls=[{"url": "https://protsvetnoy.us/api/ozon/webhook/notifications", "enable": False, "availability_status": "GREEN"}])
    result = check_ozon_webhook(client)
    assert result.ok is False
    assert "отключена" in result.detail


def test_check_ozon_webhook_fails_when_red():
    client = FakeOzonClient(urls=[{"url": "https://protsvetnoy.us/api/ozon/webhook/notifications", "enable": True, "availability_status": "RED", "reason_details": "too many failures"}])
    result = check_ozon_webhook(client)
    assert result.ok is False
    assert "too many failures" in result.detail


def test_check_ozon_webhook_fails_when_not_registered():
    client = FakeOzonClient(urls=[])
    result = check_ozon_webhook(client)
    assert result.ok is False


def test_record_logs_once_on_transition_to_failure_not_every_tick(tmp_path):
    state = HealthState(str(tmp_path / "state.sqlite3"))
    errors = ErrorLog(str(tmp_path / "errors.sqlite3"))
    failing = CheckResult("x", "X", applicable=True, ok=False, detail="X сломан")

    _record(state, errors, failing)
    _record(state, errors, failing)  # same failure again — must not re-log
    _record(state, errors, failing)

    assert len(errors.recent()) == 1
    assert errors.recent()[0]["message"] == "X сломан"


def test_record_logs_recovery_once_when_it_comes_back(tmp_path):
    state = HealthState(str(tmp_path / "state.sqlite3"))
    errors = ErrorLog(str(tmp_path / "errors.sqlite3"))
    failing = CheckResult("x", "X", applicable=True, ok=False, detail="X сломан")
    healthy = CheckResult("x", "X", applicable=True, ok=True, detail="")

    _record(state, errors, failing)
    _record(state, errors, healthy)
    _record(state, errors, healthy)  # already healthy — must not re-log "recovered" again

    entries = errors.recent()
    assert len(entries) == 2
    assert entries[0]["message"] == "X: снова работает"  # most recent first
    assert entries[0]["level"] == "info"  # a recovery notice, not a real failure
    assert entries[1]["message"] == "X сломан"
    assert entries[1]["level"] == "error"


def test_record_skips_not_applicable_results(tmp_path):
    state = HealthState(str(tmp_path / "state.sqlite3"))
    errors = ErrorLog(str(tmp_path / "errors.sqlite3"))
    result = CheckResult("x", "X", applicable=False, ok=True, detail="")

    _record(state, errors, result)

    assert errors.recent() == []
    assert state.was_ok("x") is None  # never recorded either


def test_run_once_returns_a_result_per_check(tmp_path, monkeypatch):
    import sync_service.health_check as mod

    monkeypatch.setattr(mod, "SyncLog", lambda: SyncLog(str(tmp_path / "sync.sqlite3")))
    monkeypatch.setattr(
        mod,
        "YandexMarketSyncLog",
        lambda path=str(tmp_path / "ym.sqlite3"): YandexMarketSyncLog(path),
    )
    monkeypatch.setattr(mod, "ShopifySyncLog", lambda: ShopifySyncLog(str(tmp_path / "shopify.sqlite3")))
    monkeypatch.setattr(mod, "ShiftCloseLog", lambda: ShiftCloseLog(str(tmp_path / "shift.sqlite3")))

    class FakeSettings:
        shopify_shop_domain = ""
        shopify_access_token = ""
        shopify_api_version = "2026-07"
        ozon_client_id = ""
        ozon_api_key = ""
        moysklad_token = ""
        moysklad_base_url = ""
        telegram_bot_token = ""
        telegram_label_chat_id = ""
        telegram_proxy_url = ""

    state = HealthState(str(tmp_path / "state.sqlite3"))
    errors = ErrorLog(str(tmp_path / "errors.sqlite3"))

    results = run_once(FakeSettings(), state, errors, now=NOW)

    names = {r.name for r in results}
    assert names == {"novicloud_sales", "yandex_market_stock", "site_stock", "shopify_catalog", "shopify_stock", "shift_closer", "shopify_webhook", "ozon_api_key", "ozon_webhook", "ozon_orders_in_moysklad"}
    # no Shopify/OZON credentials configured in FakeSettings — those two checks are simply not applicable
    assert next(r for r in results if r.name == "shopify_webhook").applicable is False
    assert next(r for r in results if r.name == "ozon_webhook").applicable is False


def test_check_ozon_webhook_skips_a_tick_on_rate_limit():
    client = FakeOzonClient(raise_error=RuntimeError('POST https://api-seller.ozon.ru/v1/notification/list failed with HTTP 429: {"code":8, "message":"You have reached request rate limit per second"}'))
    result = check_ozon_webhook(client)
    assert result.applicable is False


def test_check_ozon_webhook_still_fails_on_other_api_errors():
    client = FakeOzonClient(raise_error=RuntimeError("POST /v1/notification/list failed with HTTP 403: forbidden"))
    result = check_ozon_webhook(client)
    assert result.applicable is True
    assert result.ok is False


def test_check_shopify_catalog_finds_the_run_behind_many_stock_rows(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    log.add("catalog_run", "success", "Синхронизация каталога завершена: проверено 50, изменилось 0")
    for i in range(200):
        log.add("stock_sync", "success", f"SKU{i}: остаток 1→2", f"SKU{i}")
    result = check_shopify_catalog(log, datetime.now(timezone.utc))
    assert result.ok is True


def test_check_shopify_stock_gives_the_first_morning_run_time_to_happen(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    morning = datetime(2026, 10, 28, 6, 18, tzinfo=timezone.utc)  # 9:18 Moscow, last run was last night
    assert check_shopify_stock(log, morning).ok is True
    assert check_shopify_stock(log, morning + timedelta(minutes=30)).ok is False  # 9:48, still nothing


class FakeOzonPostings:
    def __init__(self, postings=None, error=None):
        self.postings = postings or []
        self.error = error
        self.calls = []

    def fbs_postings(self, *, since, to):
        self.calls.append((since, to))
        if self.error:
            raise self.error
        return self.postings


class FakeMoySkladNames:
    def __init__(self, existing=(), error=None):
        self.existing = set(existing)
        self.error = error

    def existing_customer_order_names(self, names):
        if self.error:
            raise self.error
        return {n for n in names if n in self.existing}


def test_ozon_orders_check_passes_when_every_posting_has_an_order():
    ozon = FakeOzonPostings([{"posting_number": "A-1", "status": "awaiting_deliver"}, {"posting_number": "A-2", "status": "delivered"}])
    result = check_ozon_orders_in_moysklad(ozon, FakeMoySkladNames({"A-1", "A-2"}), NOW)
    assert result.applicable and result.ok
    # only postings at least an hour old are asked for
    assert ozon.calls == [("2026-09-26T12:00:00Z", "2026-09-29T11:00:00Z")]


def test_ozon_orders_check_names_the_missing_postings_and_ignores_cancelled():
    # 2026-12-08: the integration's OZON key expired and 9 postings never
    # reached MoySklad while its overview kept saying «Подключено».
    ozon = FakeOzonPostings([
        {"posting_number": "A-1", "status": "awaiting_deliver"},
        {"posting_number": "A-2", "status": "awaiting_packaging"},
        {"posting_number": "A-3", "status": "cancelled"},
    ])
    result = check_ozon_orders_in_moysklad(ozon, FakeMoySkladNames({"A-1"}), NOW)
    assert result.applicable and not result.ok
    assert "A-2" in result.detail and "A-3" not in result.detail
    assert "API-ключ" in result.detail


def test_ozon_orders_check_skips_a_tick_when_it_cannot_look():
    result = check_ozon_orders_in_moysklad(FakeOzonPostings(error=RuntimeError("HTTP 429")), FakeMoySkladNames(), NOW)
    assert result.applicable is False
    result = check_ozon_orders_in_moysklad(FakeOzonPostings([{"posting_number": "A-1", "status": "delivering"}]), FakeMoySkladNames(error=RuntimeError("502")), NOW)
    assert result.applicable is False


def test_record_sends_telegram_once_per_transition(tmp_path):
    state = HealthState(str(tmp_path / "state.sqlite3"))
    errors = ErrorLog(str(tmp_path / "errors.sqlite3"))
    sent = []
    broken = CheckResult("ozon_orders_in_moysklad", "Заказы OZON в МойСклад", applicable=True, ok=False, detail="2 отправл. без заказа")
    fixed = CheckResult("ozon_orders_in_moysklad", "Заказы OZON в МойСклад", applicable=True, ok=True, detail="")
    for result in (broken, broken, fixed, fixed):
        _record(state, errors, result, notify=sent.append)
    assert sent == ["⚠️ 2 отправл. без заказа", "✅ Заказы OZON в МойСклад: снова работает"]


def test_record_keeps_the_journal_when_telegram_fails(tmp_path):
    state = HealthState(str(tmp_path / "state.sqlite3"))
    errors = ErrorLog(str(tmp_path / "errors.sqlite3"))

    def failing(text):
        raise RuntimeError("telegram down")

    _record(state, errors, CheckResult("x", "X", applicable=True, ok=False, detail="X сломан"), notify=failing)
    assert state.was_ok("x") is False
    messages = [e["message"] for e in errors.recent()]
    assert "X сломан" in messages
    assert any("telegram down" in m for m in messages)


class FakeOzonRoles:
    def __init__(self, error=None):
        self.error = error

    def roles(self):
        if self.error:
            raise self.error
        return {"roles": [{"name": "Admin"}], "expires_at": "2027-03-16T12:43:43Z"}


def test_ozon_api_key_check():
    assert check_ozon_api_key(None).applicable is False
    healthy = check_ozon_api_key(FakeOzonRoles())
    assert healthy.applicable and healthy.ok

    expired = check_ozon_api_key(FakeOzonRoles(RuntimeError('POST /v1/roles failed with HTTP 403: {"code":7,"message":"Api-key has expired, generate a new one"}')))
    assert expired.applicable and not expired.ok
    assert "истёк срок действия" in expired.detail

    rejected = check_ozon_api_key(FakeOzonRoles(RuntimeError("POST /v1/roles failed with HTTP 401: invalid")))
    assert rejected.applicable and not rejected.ok
    assert "отклоняет ключ" in rejected.detail


def test_ozon_api_key_check_skips_a_tick_on_a_blip():
    for message in ("failed with HTTP 429: limit", "failed with HTTP 502", "timed out"):
        assert check_ozon_api_key(FakeOzonRoles(RuntimeError(message))).applicable is False

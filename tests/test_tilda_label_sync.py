from datetime import datetime, timedelta, timezone

import httpx
import pytest

from sync_service.error_log import ErrorLog
from sync_service.tilda_label_sync import label_url, run_once
from sync_service.tilda_order_sync import store_key_for_delivery
from sync_service.yandex_delivery_client import YandexDeliveryClient
from sync_service.yandex_market_sync import YandexMarketSyncLog

NOW = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)


class FakeDelivery:
    def __init__(self, requests, error=None):
        self.requests, self.error, self.labels = requests, error, []

    def requests_created(self, *, since, until):
        return self.requests

    def label(self, request_id):
        if self.error:
            raise self.error
        self.labels.append(request_id)
        return b"%PDF-1.4"


class FakeMoySklad:
    def __init__(self):
        self.links = []
        self.error = None

    def customer_order_by_external_code(self, code):
        return {"id": "order-1", "name": "66208821123"} if code == "tilda-1178600381" else None

    def update_customer_order_link_attribute(self, order_id, attribute_id, url):
        if self.error:
            raise self.error
        self.links.append((order_id, url))


class FakeTelegram:
    def __init__(self):
        self.documents, self.messages = [], []

    def send_document(self, **kwargs):
        self.documents.append(kwargs)
        return {"ok": True, "result": {"message_id": 7}}

    def send_message(self, **kwargs):
        self.messages.append(kwargs)


def _request(age, status="CREATED"):
    return {
        "request_id": "abc-udp",
        "request": {"info": {"operator_request_id": "1178600381"}, "items": [{"article": "MC1148", "count": 2}]},
        "state": {"status": status, "timestamp": (NOW - age).strftime("%Y-%m-%dT%H:%M:%S.000000Z")},
    }


@pytest.fixture
def env(tmp_path):
    return {"moysklad": FakeMoySklad(), "link_secret": "key", "telegram": FakeTelegram(), "chat_id": "labels", "log": YandexMarketSyncLog(str(tmp_path / "l.sqlite3")), "errors": ErrorLog(str(tmp_path / "e.sqlite3")), "now": NOW}


def test_label_is_sent_once_after_the_order_is_in_moysklad(env):
    delivery = FakeDelivery([_request(timedelta(minutes=3))])
    run_once(delivery=delivery, **env)
    assert env["telegram"].documents == [] and env["telegram"].messages == []

    env["log"].add("order_created", "success", "ok", "1178600381")
    run_once(delivery=delivery, **env)
    run_once(delivery=delivery, **env)
    assert len(env["telegram"].documents) == 1
    document = env["telegram"].documents[0]
    assert "MC1148 × 2" in document["caption"] and "Заказ №66208821123" in document["caption"]
    assert document["filename"] == "66208821123.pdf"
    assert "1178600381" not in document["caption"]
    assert env["log"].get_payload("label_sent", "1178600381")["message_id"] == 7


def test_cancelled_request_is_ignored(env):
    run_once(delivery=FakeDelivery([_request(timedelta(hours=2), "CANCELLED")]), **env)
    assert env["telegram"].documents == [] and env["telegram"].messages == []


def test_missing_order_is_reported_once(env):
    delivery = FakeDelivery([_request(timedelta(hours=2))])
    run_once(delivery=delivery, **env)
    run_once(delivery=delivery, **env)
    assert len(env["telegram"].messages) == 1
    assert "не пришёл в МойСклад" in env["telegram"].messages[0]["text"]


def test_label_failure_is_retried_then_reported_and_still_recovers(env):
    env["log"].add("order_created", "success", "ok", "1178600381")
    broken = RuntimeError("HTTP 400")
    run_once(delivery=FakeDelivery([_request(timedelta(minutes=3))], broken), **env)
    assert env["telegram"].messages == []
    run_once(delivery=FakeDelivery([_request(timedelta(hours=1))], broken), **env)
    assert len(env["telegram"].messages) == 1
    run_once(delivery=FakeDelivery([_request(timedelta(hours=1))]), **env)
    assert len(env["telegram"].documents) == 1


def test_client_rejects_a_non_pdf_label():
    client = YandexDeliveryClient(api_key="k", transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"message": "no"})))
    with pytest.raises(RuntimeError, match="no PDF"):
        client.label("abc")


def test_pickup_store_is_taken_from_the_address():
    pickup = "Самовывоз из магазина Цветной"
    assert store_key_for_delivery(pickup, "RU, 101000, Москва, Пункт выдачи заказа: Киевское шоссе, ТЦ Саларис (ТЦ Саларис, м. Саларьево)") == "salaris"
    assert store_key_for_delivery(pickup, "Химки, ТРЦ «МЕГА Химки»") == "megakhimki"
    assert store_key_for_delivery("Яндекс ПВЗ", "Москва, ТЦ Ривьера") == "main"


def test_label_link_is_written_even_when_the_label_was_already_sent(env):
    for kind in ("order_created", "label_sent"):
        env["log"].add(kind, "success", "ok", "1178600381")
    delivery = FakeDelivery([_request(timedelta(hours=2))])
    run_once(delivery=delivery, **env)
    run_once(delivery=delivery, **env)
    assert env["moysklad"].links == [("order-1", label_url("abc-udp", "key"))]
    assert env["telegram"].documents == []


def test_failed_link_does_not_hold_up_the_telegram_label(env):
    env["log"].add("order_created", "success", "ok", "1178600381")
    env["moysklad"].error = RuntimeError("HTTP 429")
    run_once(delivery=FakeDelivery([_request(timedelta(minutes=3))]), **env)
    assert len(env["telegram"].documents) == 1
    env["moysklad"].error = None
    run_once(delivery=FakeDelivery([_request(timedelta(minutes=5))]), **env)
    assert len(env["moysklad"].links) == 1 and len(env["telegram"].documents) == 1


def test_label_route_serves_only_signed_links(monkeypatch):
    import sync_service.web as web

    settings = type("Settings", (), {"yandex_delivery_api_key": "key"})()
    monkeypatch.setattr(web.Settings, "from_env", classmethod(lambda cls: settings))
    fake = FakeDelivery([])
    fake.close = lambda: None
    monkeypatch.setattr(web, "YandexDeliveryClient", lambda api_key: fake)
    statuses = []
    path = label_url("abc-udp", "key").removeprefix("https://protsvetnoy.us")
    assert web._site_label(path, lambda status, headers: statuses.append(status)) == [b"%PDF-1.4"]
    web._site_label(path.replace("abc", "abd"), lambda status, headers: statuses.append(status))
    assert statuses == ["200 OK", "404 Not Found"]
    assert fake.labels == ["abc-udp"]

import base64
import hashlib
import hmac

from sync_service.shopify_order_sync import (
    COUNTRY_AGENTS,
    CURRENCY_ID,
    GROUP_ID,
    MAIN_STORE_ID,
    NEW_STATE_ID,
    OWNER_EMPLOYEE_ID,
    PLN_CURRENCY_ID,
    POLAND_WAREHOUSE_CHAIN,
    PROJECT_EUROPE_ID,
    WOLA_PARK_STORE_ID,
    process_new_order,
    verify_webhook_signature,
)
from sync_service.shopify_sync import ShopifySyncLog


class FakeMoySklad:
    def __init__(self, products=None, existing_order=None, stock_by_store=None):
        self.products = products or {}
        self.existing_order = existing_order
        self.stock_by_store_ = stock_by_store or {}
        self.created = None

    def customer_order_by_external_code(self, external_code):
        return self.existing_order

    def product_by_code(self, code):
        return self.products.get(code)

    def stock_by_store(self, store_id):
        return self.stock_by_store_.get(store_id, [])

    def create_customer_order(self, **kwargs):
        self.created = kwargs
        return {"id": "new-order"}


def _product(code):
    return {"meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/product/{code}", "type": "product"}}


def _order(order_id=1001, name="#7775", country_code="EE", line_items=None, discount_codes=None):
    return {
        "id": order_id,
        "name": name,
        "created_at": "2026-09-16T17:48:46+03:00",
        "shipping_address": {
            "country_code": country_code,
            "name": "Jane Doe",
            "address1": "Main St 1",
            "address2": "",
            "city": "Tallinn",
            "zip": "10111",
            "country": "Estonia",
            "phone": "+3725551234",
        },
        "line_items": line_items if line_items is not None else [{"sku": "ABC", "quantity": 1, "price": "14.00"}],
        "discount_codes": discount_codes or [],
    }


def test_creates_order_from_main_warehouse_when_stock_available(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 5}]},
    )
    process_new_order(order=_order(), moysklad=moysklad, log=log)

    assert moysklad.created is not None
    assert moysklad.created["store_id"] == MAIN_STORE_ID
    assert moysklad.created["external_code"] == "1001"
    assert moysklad.created["agent_id"] == COUNTRY_AGENTS["EE"]
    assert "name" not in moysklad.created  # MoySklad auto-numbers it
    assert moysklad.created["description"] == "#7775\nАдрес доставки: Jane Doe, Main St 1, Tallinn, 10111, Estonia, +3725551234"
    assert moysklad.created["currency_id"] == CURRENCY_ID
    assert moysklad.created["state_id"] == NEW_STATE_ID
    assert moysklad.created["owner_id"] == OWNER_EMPLOYEE_ID
    assert moysklad.created["group_id"] == GROUP_ID
    assert moysklad.created["project_id"] == PROJECT_EUROPE_ID
    assert moysklad.created["positions"] == [{"quantity": 1, "reserve": 1, "price": 1400, "assortment": {"meta": _product("ABC")["meta"]}}]
    kinds = [e["kind"] for e in log.recent()]
    assert kinds == ["order_created"]


def test_baltic_orders_always_use_the_main_warehouse_even_without_stock(tmp_path):
    """No fallback store for Finland/Estonia/Latvia/Lithuania — per explicit
    request, the warehouse is always ProTsvetnoy OU regardless of stock."""
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 0}]})
    process_new_order(order=_order(country_code="LV"), moysklad=moysklad, log=log)
    assert moysklad.created["store_id"] == MAIN_STORE_ID
    assert moysklad.created["agent_id"] == COUNTRY_AGENTS["LV"]


def test_baltic_orders_use_the_main_warehouse_when_stock_is_sufficient(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 3}]})
    process_new_order(order=_order(country_code="FI"), moysklad=moysklad, log=log)
    assert moysklad.created["store_id"] == MAIN_STORE_ID


def test_poland_orders_use_pln_currency_and_presentment_price(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={WOLA_PARK_STORE_ID: [{"code": "ABC", "quantity": 2}]},
    )
    order = _order(country_code="PL", line_items=[{
        "sku": "ABC", "quantity": 1, "price": "14.00",
        "price_set": {"shop_money": {"amount": "14.00", "currency_code": "EUR"}, "presentment_money": {"amount": "61.00", "currency_code": "PLN"}},
    }])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["currency_id"] == PLN_CURRENCY_ID
    assert moysklad.created["positions"] == [{"quantity": 1, "reserve": 1, "price": 6100, "assortment": {"meta": _product("ABC")["meta"]}}]


def test_poland_order_falls_back_to_shop_price_when_no_presentment_money(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={WOLA_PARK_STORE_ID: [{"code": "ABC", "quantity": 2}]},
    )
    order = _order(country_code="PL", line_items=[{"sku": "ABC", "quantity": 1, "price": "14.00"}])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["currency_id"] == PLN_CURRENCY_ID
    assert moysklad.created["positions"] == [{"quantity": 1, "reserve": 1, "price": 1400, "assortment": {"meta": _product("ABC")["meta"]}}]


def test_non_poland_orders_still_use_eur_and_shop_price(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 5}]},
    )
    order = _order(country_code="EE", line_items=[{
        "sku": "ABC", "quantity": 1, "price": "14.00",
        "price_set": {"shop_money": {"amount": "14.00", "currency_code": "EUR"}, "presentment_money": {"amount": "61.00", "currency_code": "PLN"}},
    }])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["currency_id"] == CURRENCY_ID
    assert moysklad.created["positions"] == [{"quantity": 1, "reserve": 1, "price": 1400, "assortment": {"meta": _product("ABC")["meta"]}}]


def test_promo_code_sets_discount_percent_and_keeps_full_price(tmp_path):
    """Shapes taken from a real discounted order (code MINUS10, confirmed
    live 2026-10-06): price "18.00", discount_allocations amount "1.80" —
    10%. MoySklad gets the full price plus its own "discount" percentage
    field (per explicit request), not an already-discounted price."""
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 2}]})
    order = _order(country_code="EE", line_items=[{
        "sku": "ABC", "quantity": 1, "price": "18.00",
        "price_set": {"shop_money": {"amount": "18.00", "currency_code": "EUR"}, "presentment_money": {"amount": "18.00", "currency_code": "EUR"}},
        "discount_allocations": [{"amount": "1.80", "amount_set": {"shop_money": {"amount": "1.80", "currency_code": "EUR"}, "presentment_money": {"amount": "1.80", "currency_code": "EUR"}}, "discount_application_index": 0}],
    }])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["positions"] == [{"quantity": 1, "reserve": 1, "price": 1800, "discount": 10.0, "assortment": {"meta": _product("ABC")["meta"]}}]


def test_promo_code_discount_percent_accounts_for_line_quantity(tmp_path):
    """Shapes taken from a real order (4x the same SKU, code applied once):
    price "1.00"/unit, discount_allocations amount "0.40" for the WHOLE
    line (not per unit) — confirmed live 2026-10-06. discount_allocations'
    base is price*quantity (1.00*4=4.00), so 0.40/4.00 = 10%, same as a
    single unit would get — not 0.40/1.00 = 40%."""
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 10}]})
    order = _order(country_code="EE", line_items=[{
        "sku": "ABC", "quantity": 4, "price": "1.00",
        "discount_allocations": [{"amount": "0.40", "amount_set": {"shop_money": {"amount": "0.40", "currency_code": "EUR"}, "presentment_money": {"amount": "0.40", "currency_code": "EUR"}}, "discount_application_index": 0}],
    }])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["positions"] == [{"quantity": 4, "reserve": 4, "price": 100, "discount": 10.0, "assortment": {"meta": _product("ABC")["meta"]}}]


def test_promo_code_discount_percent_uses_presentment_amounts_for_poland(tmp_path):
    """Shapes taken from a real Polish order: shop price "34.70" EUR,
    presentment "152.00" PLN, discount_allocations "3.47" EUR /
    "15.20" PLN — the percentage must come from the PLN figures (15.20/152
    = 10%) since that's the currency the position's price itself is in,
    not the EUR ones leaking in and producing a wrong percentage."""
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={WOLA_PARK_STORE_ID: [{"code": "ABC", "quantity": 2}]})
    order = _order(country_code="PL", line_items=[{
        "sku": "ABC", "quantity": 1, "price": "34.70",
        "price_set": {"shop_money": {"amount": "34.70", "currency_code": "EUR"}, "presentment_money": {"amount": "152.00", "currency_code": "PLN"}},
        "discount_allocations": [{"amount": "3.47", "amount_set": {"shop_money": {"amount": "3.47", "currency_code": "EUR"}, "presentment_money": {"amount": "15.20", "currency_code": "PLN"}}, "discount_application_index": 0}],
    }])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["positions"] == [{"quantity": 1, "reserve": 1, "price": 15200, "discount": 10.0, "assortment": {"meta": _product("ABC")["meta"]}}]


def test_promo_code_is_added_to_the_order_description(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 2}]})
    order = _order(discount_codes=[{"code": "MINUS10", "amount": "6.00", "type": "percentage"}])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["description"] == "#7775\nАдрес доставки: Jane Doe, Main St 1, Tallinn, 10111, Estonia, +3725551234\nПромокод: MINUS10"


def test_multiple_promo_codes_are_joined_in_the_description(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 2}]})
    order = _order(discount_codes=[{"code": "MINUS10"}, {"code": "WELCOME5"}])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert "Промокод: MINUS10, WELCOME5" in moysklad.created["description"]


def test_no_promo_code_leaves_description_unchanged(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 2}]})
    process_new_order(order=_order(), moysklad=moysklad, log=log)
    assert "Промокод" not in moysklad.created["description"]


def test_no_discount_allocations_leaves_price_unchanged(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 2}]})
    order = _order(country_code="EE", line_items=[{"sku": "ABC", "quantity": 1, "price": "18.00"}])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["positions"] == [{"quantity": 1, "reserve": 1, "price": 1800, "assortment": {"meta": _product("ABC")["meta"]}}]


def test_rest_of_europe_uses_wola_park_first(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={WOLA_PARK_STORE_ID: [{"code": "ABC", "quantity": 2}]},
    )
    process_new_order(order=_order(country_code="DE"), moysklad=moysklad, log=log)
    assert moysklad.created["store_id"] == WOLA_PARK_STORE_ID
    assert moysklad.created["agent_id"] == COUNTRY_AGENTS["DE"]


def test_rest_of_europe_falls_back_to_next_poland_store(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    second_store = POLAND_WAREHOUSE_CHAIN[1]
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={
            WOLA_PARK_STORE_ID: [{"code": "ABC", "quantity": 0}],
            second_store: [{"code": "ABC", "quantity": 4}],
        },
    )
    process_new_order(order=_order(country_code="FR"), moysklad=moysklad, log=log)
    assert moysklad.created["store_id"] == second_store


def test_skips_when_order_already_exists(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(existing_order={"id": "already-there"})
    process_new_order(order=_order(), moysklad=moysklad, log=log)
    assert moysklad.created is None
    assert log.recent() == []


def test_unknown_shipping_country_logs_error_and_does_nothing(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")})
    process_new_order(order=_order(country_code="US"), moysklad=moysklad, log=log)
    assert moysklad.created is None
    entries = log.recent()
    assert len(entries) == 1
    assert entries[0]["kind"] == "order_error"
    assert "US" in entries[0]["message"]


def test_missing_sku_logged_but_other_positions_still_create_the_order(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 5}, {"code": "MISSING", "quantity": 5}]},
    )
    order = _order(line_items=[
        {"sku": "ABC", "quantity": 1, "price": "14.00"},
        {"sku": "MISSING", "quantity": 1, "price": "9.00"},
    ])
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created is not None
    assert len(moysklad.created["positions"]) == 1
    error_entries = [e for e in log.recent() if e["kind"] == "order_error"]
    assert len(error_entries) == 1
    assert "MISSING" in error_entries[0]["message"]


def test_no_matching_products_at_all_skips_order_creation(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(products={})
    process_new_order(order=_order(), moysklad=moysklad, log=log)
    assert moysklad.created is None


def test_description_falls_back_to_order_name_when_address_is_missing(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 5}]},
    )
    order = _order()
    order["shipping_address"] = {"country_code": "EE"}  # no address fields at all
    process_new_order(order=order, moysklad=moysklad, log=log)
    assert moysklad.created["description"] == "#7775"


def test_verify_webhook_signature_accepts_correct_hmac():
    secret = "shh"
    body = b'{"id": 1}'
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    signature = base64.b64encode(digest).decode()
    assert verify_webhook_signature(body, signature, secret) is True


def test_verify_webhook_signature_rejects_wrong_signature():
    assert verify_webhook_signature(b'{"id": 1}', "bogus==", "shh") is False


def test_verify_webhook_signature_rejects_empty_secret_or_signature():
    assert verify_webhook_signature(b"{}", "somesig", "") is False
    assert verify_webhook_signature(b"{}", "", "shh") is False


def test_process_new_order_is_safe_against_concurrent_duplicate_webhooks(tmp_path):
    """Shopify can (and does) deliver the same webhook more than once. If
    two deliveries for the same order run concurrently (this service's web
    server is multi-threaded) without the order_creation lock, both could
    pass the "does this order already exist" check before either creates
    it — confirmed live 2026-09-29 (two real MoySklad orders were created
    for the same Shopify order). This drives that exact race with real
    threads and asserts only one order gets created."""
    import threading
    import time

    moysklad = FakeMoySklad(
        products={"ABC": _product("ABC")},
        stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 5}]},
    )
    moysklad.created_calls = []
    real_create = moysklad.create_customer_order

    def slow_check(external_code):
        # Capture the current state immediately (what a real MoySklad read
        # would see at request time), then simulate network latency before
        # returning it — so a thread that isn't blocked by the lock gets to
        # run its own check during that window, exactly the gap the real
        # bug fell through. Without the lock, this reliably reproduces both
        # threads seeing "not created yet"; with it, the second thread
        # can't even start its check until the first has fully finished
        # (including create).
        value = moysklad.existing_order
        time.sleep(0.05)
        return value

    def create_and_persist(**kwargs):
        result = real_create(**kwargs)
        moysklad.created_calls.append(kwargs)
        moysklad.existing_order = {"id": "created"}  # simulate MoySklad now finding it
        return result

    moysklad.customer_order_by_external_code = slow_check
    moysklad.create_customer_order = create_and_persist
    log = ShopifySyncLog(str(tmp_path / "shopify.sqlite3"))
    order = _order()

    barrier = threading.Barrier(2)

    def run():
        barrier.wait()
        process_new_order(order=order, moysklad=moysklad, log=log)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(moysklad.created_calls) == 1


def test_description_shows_the_shipping_method_right_after_the_order_number(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "s.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 5}]})
    order = {**_order(), "shipping_lines": [{"title": "Unisend: 1. CUP - Upės g. 9, Vilnius", "price": "2.49"}]}
    process_new_order(order=order, moysklad=moysklad, log=log)
    lines = moysklad.created["description"].split("\n")
    assert lines[0] == "#7775"
    assert lines[1] == "Доставка: Unisend: 1. CUP - Upės g. 9, Vilnius"
    assert lines[2].startswith("Адрес доставки: ")


def test_description_has_no_shipping_line_when_the_order_has_none(tmp_path):
    log = ShopifySyncLog(str(tmp_path / "s.sqlite3"))
    moysklad = FakeMoySklad(products={"ABC": _product("ABC")}, stock_by_store={MAIN_STORE_ID: [{"code": "ABC", "quantity": 5}]})
    process_new_order(order={**_order(), "shipping_lines": []}, moysklad=moysklad, log=log)
    assert "Доставка:" not in moysklad.created["description"]

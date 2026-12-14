from sync_service.yandex_market_price_sync import PriceState, sync_prices, target_prices
from sync_service.yandex_market_stock_sync import AssortmentCache


def _product(code, ym=0, old=0, archived=False):
    return {
        "code": code,
        "archived": archived,
        "salePrices": [
            {"value": ym * 100, "priceType": {"name": "Цена на ЯМаркет"}},
            {"value": old * 100, "priceType": {"name": "Цена Ритейл +100%"}},
            {"value": 1 * 100, "priceType": {"name": "Цена на ОЗОН"}},
        ],
    }


class FakeMoySklad:
    def __init__(self, products):
        self._products = products

    def products(self):
        return self._products


class FakeYandex:
    def __init__(self):
        self.calls = []

    def update_business_prices(self, items):
        self.calls.append(items)


def test_target_prices_use_market_price_type_and_valid_strikethrough_only():
    products = [
        _product("A", ym=3530, old=6580),   # 46% off -> strikethrough kept
        _product("B", ym=3000, old=3100),   # 3% off -> too small for Market
        _product("C", ym=500, old=20000),   # 97.5% off -> too big
        _product("D", ym=0, old=6580),      # no Market price -> left alone
        _product("E", ym=900),              # not offered on Market
        _product("F", ym=900, archived=True),
    ]
    assert target_prices(products, {"A", "B", "C", "D", "F"}) == {"A": (3530.0, 6580.0), "B": (3000.0, None), "C": (500.0, None)}


def test_sync_prices_sends_only_what_changed_since_last_run(tmp_path):
    cache = AssortmentCache(str(tmp_path / "assortment.sqlite3"))
    cache.replace("149179204", ["A", "B"])
    state = PriceState(str(tmp_path / "prices.sqlite3"))
    yandex = FakeYandex()

    first = sync_prices(FakeMoySklad([_product("A", 3530, 6580), _product("B", 1000)]), yandex, cache, state)
    assert [c["sku"] for c in first] == ["A", "B"] and all(c["before"] is None for c in first)
    assert yandex.calls[0] == [
        {"offer_id": "A", "value": 3530.0, "discount_base": 6580.0},
        {"offer_id": "B", "value": 1000.0, "discount_base": None},
    ]

    second = sync_prices(FakeMoySklad([_product("A", 3530, 6580), _product("B", 1200)]), yandex, cache, state)
    assert second == [{"sku": "B", "before": 1000.0, "after": 1200.0}]
    assert yandex.calls[1] == [{"offer_id": "B", "value": 1200.0, "discount_base": None}]

    assert sync_prices(FakeMoySklad([_product("A", 3530, 6580), _product("B", 1200)]), yandex, cache, state) == []
    assert len(yandex.calls) == 2

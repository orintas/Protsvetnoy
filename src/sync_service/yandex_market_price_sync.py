from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from .change_log import record
from .moysklad import MoySkladClient
from .yandex_market import YandexMarketClient
from .yandex_market_order_sync import CAMPAIGN_STORES
from .yandex_market_stock_sync import AssortmentCache

# Market prices are kept in their own MoySklad price type, separate from
# OZON's («Цена на ОЗОН», formerly «Цена интернет», which MoySklad's own OZON
# integration reads). Until 2026-12-14 Market copied OZON's prices nightly
# through the K50-Ecom Ozon integration in the Market cabinet; its «Цены»
# box was unchecked that day and «Цена на ЯМаркет» was seeded with the
# prices Market had at that moment, so the first run changes nothing.
MARKET_PRICE_TYPE_NAME = "Цена на ЯМаркет"
# The strikethrough price — same price type OZON's old_price comes from
# (219 of the 307 Market offers with a strikethrough already matched it).
OLD_PRICE_TYPE_NAME = "Цена Ритейл +100%"
# Market rejects a strikethrough that isn't a 5–95% discount.
MIN_DISCOUNT = 0.05
MAX_DISCOUNT = 0.95
MAX_OFFERS_PER_REQUEST = 500


class PriceState:
    """Last price pushed per offer, so a run only sends what changed."""

    def __init__(self, path: str = "data/yandex_market_prices.sqlite3") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS price_state (
                offer_id TEXT PRIMARY KEY, price REAL NOT NULL, old_price REAL)"""
            )

    def last(self) -> dict[str, tuple[float, float | None]]:
        with sqlite3.connect(self.path) as db:
            return {row[0]: (row[1], row[2]) for row in db.execute("SELECT offer_id, price, old_price FROM price_state")}

    def save(self, prices: dict[str, tuple[float, float | None]]) -> None:
        with sqlite3.connect(self.path) as db:
            db.executemany(
                """INSERT INTO price_state(offer_id, price, old_price) VALUES (?,?,?)
                ON CONFLICT(offer_id) DO UPDATE SET price=excluded.price, old_price=excluded.old_price""",
                [(offer_id, price, old) for offer_id, (price, old) in prices.items()],
            )


def _sale_price(product: dict[str, Any], type_name: str) -> float:
    for entry in product.get("salePrices") or []:
        if ((entry.get("priceType") or {}).get("name")) == type_name:
            return round((entry.get("value") or 0) / 100, 2)
    return 0.0


def target_prices(products: list[dict[str, Any]], offer_ids: set[str]) -> dict[str, tuple[float, float | None]]:
    """offerId (= MoySklad code) -> (price, strikethrough or None). Offers
    without a «Цена на ЯМаркет» are left out, so Market keeps whatever price
    it has rather than getting a 0."""
    result: dict[str, tuple[float, float | None]] = {}
    for product in products:
        code = str(product.get("code") or "")
        if code not in offer_ids or product.get("archived"):
            continue
        price = _sale_price(product, MARKET_PRICE_TYPE_NAME)
        if price <= 0:
            continue
        old = _sale_price(product, OLD_PRICE_TYPE_NAME)
        discount = 1 - price / old if old > 0 else 0
        result[code] = (price, old if MIN_DISCOUNT <= discount <= MAX_DISCOUNT else None)
    return result


def known_offer_ids(cache: AssortmentCache) -> set[str]:
    """Every offer in any campaign, from the assortment the stock sync
    already keeps (refreshed daily) — no extra Market listing call."""
    offer_ids: set[str] = set()
    for campaign_id in CAMPAIGN_STORES:
        offer_ids.update(cache.offer_ids(campaign_id))
    return offer_ids


def sync_prices(moysklad: MoySkladClient, yandex: YandexMarketClient, cache: AssortmentCache, state: PriceState) -> list[dict[str, Any]]:
    """Push every offer whose MoySklad price differs from the last one sent.
    Returns the changes (sku/before/after) actually sent."""
    targets = target_prices(moysklad.products(), known_offer_ids(cache))
    last = state.last()
    changed = {offer_id: value for offer_id, value in targets.items() if last.get(offer_id) != value}
    items = [{"offer_id": offer_id, "value": price, "discount_base": old} for offer_id, (price, old) in sorted(changed.items())]
    for start in range(0, len(items), MAX_OFFERS_PER_REQUEST):
        chunk = items[start : start + MAX_OFFERS_PER_REQUEST]
        yandex.update_business_prices(chunk)
        state.save({item["offer_id"]: changed[item["offer_id"]] for item in chunk})
    changes = [
        {"sku": offer_id, "before": last[offer_id][0] if offer_id in last else None, "after": price}
        for offer_id, (price, _old) in sorted(changed.items())
    ]
    for change in changes:
        record(service="yandex_market", entity_type="offer.price", entity_id=change["sku"],
               action="update" if change["before"] is not None else "create", before=change["before"], after=change["after"])
    return changes

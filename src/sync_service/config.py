from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    novicloud_account: str
    novicloud_password: str
    novicloud_api_version: str
    novicloud_base_url: str
    moysklad_token: str
    moysklad_base_url: str
    yandex_market_api_key: str
    yandex_market_business_id: str
    yandex_market_campaign_ids: tuple[str, ...]
    yandex_market_base_url: str
    shopify_shop_domain: str
    shopify_access_token: str
    shopify_api_version: str
    shopify_api_secret: str
    ozon_client_id: str
    ozon_api_key: str
    make_api_token: str
    make_base_url: str
    telegram_bot_token: str
    telegram_label_chat_id: str
    telegram_proxy_url: str
    telegram_reviews_bot_token: str
    telegram_reviews_chat_id: str
    yandexgpt_api_key: str
    yandexgpt_folder_id: str
    yandexgpt_model: str
    planfix_api_key: str
    planfix_base_url: str
    planfix_webhook_secret: str
    tilda_cml_login: str
    tilda_cml_password: str
    tilda_cml_url: str
    tilda_stock_sync_enabled: bool
    tilda_webhook_secret: str
    yandex_delivery_api_key: str
    telegram_site_pickup_chat_id: str
    telegram_site_delivery_chat_id: str
    dry_run: bool
    moysklad_shift_close_dry_run: bool
    tbank_api_token: str = ""
    tbank_base_url: str = "https://business.tbank.ru/openapi"
    tbank_acquiring_dry_run: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        return cls(
            novicloud_account=_required("NOVICLOUD_ACCOUNT"),
            novicloud_password=_required("NOVICLOUD_PASSWORD"),
            novicloud_api_version=os.getenv("NOVICLOUD_API_VERSION", "v2"),
            novicloud_base_url=os.getenv(
                "NOVICLOUD_BASE_URL", "https://system.novicloud.pl/rest/api"
            ).rstrip("/"),
            moysklad_token=_required("MOYSKLAD_TOKEN"),
            moysklad_base_url=os.getenv(
                "MOYSKLAD_BASE_URL", "https://api.moysklad.ru/api/remap/1.2"
            ).rstrip("/"),
            yandex_market_api_key=os.getenv("YANDEX_MARKET_API_KEY", ""),
            yandex_market_business_id=os.getenv("YANDEX_MARKET_BUSINESS_ID", ""),
            yandex_market_campaign_ids=tuple(
                value.strip() for value in os.getenv("YANDEX_MARKET_CAMPAIGN_ID", "").split(",") if value.strip()
            ),
            yandex_market_base_url=os.getenv(
                "YANDEX_MARKET_BASE_URL", "https://api.partner.market.yandex.ru"
            ).rstrip("/"),
            shopify_shop_domain=os.getenv("SHOPIFY_SHOP_DOMAIN", ""),
            shopify_access_token=os.getenv("SHOPIFY_ACCESS_TOKEN", ""),
            shopify_api_version=os.getenv("SHOPIFY_API_VERSION", "2026-07"),
            shopify_api_secret=os.getenv("SHOPIFY_API_SECRET", ""),
            ozon_client_id=os.getenv("OZON_CLIENT_ID", ""),
            ozon_api_key=os.getenv("OZON_API_KEY", ""),
            make_api_token=os.getenv("MAKE_API_TOKEN", ""),
            make_base_url=os.getenv("MAKE_BASE_URL", "https://eu1.make.com/api/v2").rstrip("/"),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_label_chat_id=os.getenv("TELEGRAM_LABEL_CHAT_ID", ""),
            telegram_proxy_url=os.getenv("TELEGRAM_PROXY_URL", ""),
            telegram_reviews_bot_token=os.getenv("TELEGRAM_REVIEWS_BOT_TOKEN", ""),
            telegram_reviews_chat_id=os.getenv("TELEGRAM_REVIEWS_CHAT_ID", ""),
            yandexgpt_api_key=os.getenv("YANDEXGPT_API_KEY", ""),
            yandexgpt_folder_id=os.getenv("YANDEXGPT_FOLDER_ID", ""),
            yandexgpt_model=os.getenv("YANDEXGPT_MODEL", "yandexgpt/latest"),
            planfix_api_key=os.getenv("PLANFIX_API_KEY", ""),
            planfix_base_url=os.getenv("PLANFIX_BASE_URL", "").rstrip("/"),
            planfix_webhook_secret=os.getenv("PLANFIX_WEBHOOK_SECRET", ""),
            tilda_cml_login=os.getenv("TILDA_CML_LOGIN", ""),
            tilda_cml_password=os.getenv("TILDA_CML_PASSWORD", ""),
            tilda_cml_url=os.getenv("TILDA_CML_URL", "https://store.tilda.cc/connectors/commerceml/"),
            tilda_stock_sync_enabled=os.getenv("TILDA_STOCK_SYNC_ENABLED", "false").lower() in {"1", "true", "yes"},
            tilda_webhook_secret=os.getenv("TILDA_WEBHOOK_SECRET", ""),
            yandex_delivery_api_key=os.getenv("YANDEX_DOSTAVKA_API_KEY", ""),
            # Site orders go to the marketplace-label chat unless a chat of their own is set.
            telegram_site_pickup_chat_id=os.getenv("TELEGRAM_SITE_PICKUP_CHAT_ID") or os.getenv("TELEGRAM_LABEL_CHAT_ID", ""),
            telegram_site_delivery_chat_id=os.getenv("TELEGRAM_SITE_DELIVERY_CHAT_ID") or os.getenv("TELEGRAM_LABEL_CHAT_ID", ""),
            dry_run=os.getenv("DRY_RUN", "true").lower() in {"1", "true", "yes"},
            moysklad_shift_close_dry_run=os.getenv("MOYSKLAD_SHIFT_CLOSE_DRY_RUN", "true").lower() in {"1", "true", "yes"},
            tbank_api_token=os.getenv("TBANK_API_KEY") or os.getenv("TBANK_API_TOKEN", ""),
            tbank_base_url=os.getenv("TBANK_BASE_URL", "https://business.tbank.ru/openapi").rstrip("/"),
            tbank_acquiring_dry_run=os.getenv("TBANK_ACQUIRING_DRY_RUN", "true").lower() in {"1", "true", "yes"},
        )


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value

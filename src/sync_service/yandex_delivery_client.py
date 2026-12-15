from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import httpx

BASE_URL = "https://b2b-authproxy.taxi.yandex.net/api/b2b/platform"
MAX_RETRIES = 2
RETRY_BACKOFF_SECONDS = 1.5


class YandexDeliveryClient:
    """Яндекс Доставка "в другой день" — read-only use: the requests
    themselves are created by Tilda's own delivery module after payment."""

    def __init__(self, *, api_key: str, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            base_url=BASE_URL, timeout=30.0, transport=transport,
            headers={"Authorization": f"Bearer {api_key}", "Accept-Language": "ru"},
        )

    def _post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        # Both methods used here only read, so repeating them is safe.
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._client.post(path, json=body)
            except httpx.TransportError:
                if attempt > MAX_RETRIES:
                    raise
            else:
                if response.status_code < 500 or attempt > MAX_RETRIES:
                    break
            time.sleep(RETRY_BACKOFF_SECONDS * attempt)
        if response.is_error:
            raise RuntimeError(f"Yandex Delivery {path} failed with HTTP {response.status_code}: {response.text[:500]}")
        return response

    def requests_created(self, *, since: datetime, until: datetime) -> list[dict[str, Any]]:
        body = {"from": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": until.strftime("%Y-%m-%dT%H:%M:%SZ")}
        return self._post("/requests/info", body).json().get("requests") or []

    def label(self, request_id: str) -> bytes:
        """One 100x150 mm PDF page per parcel of the request."""
        response = self._post("/request/generate-labels", {
            "request_ids": [request_id], "generate_type": "one", "label_size_mm": "100x150", "language": "ru",
        })
        if not response.content.startswith(b"%PDF"):
            raise RuntimeError(f"Yandex Delivery returned no PDF label: {response.text[:300]}")
        return response.content

    def close(self) -> None:
        self._client.close()

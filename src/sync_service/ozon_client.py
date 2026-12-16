from __future__ import annotations

import time
from typing import Any

import httpx

from .change_log import record
from .http import ApiError, JsonClient

MAX_STOCKS_PER_REQUEST = 100  # OZON's own limit for POST /v2/products/stocks
PRODUCT_LIST_PAGE_SIZE = 1000
UNPROCESSED_REVIEW_STATUSES = ("NEW", "VIEWED")
LABEL_POLL_ATTEMPTS = 10
LABEL_POLL_SECONDS = 2.0


class OzonClient:
    """OZON Seller API client — lists the seller's offers, pushes per-warehouse
    stock, and handles the FBS posting→label flow (confirmed live against the
    real account: /v3/product/list, /v2/products/stocks, /v3/posting/fbs/get,
    /v3/posting/fbs/package-label/create, /v2/posting/fbs/package-label/get)."""

    def __init__(self, *, client_id: str, api_key: str, base_url: str = "https://api-seller.ozon.ru") -> None:
        self._client = JsonClient(base_url=base_url, headers={"Client-Id": client_id, "Api-Key": api_key})
        self._files = httpx.Client(timeout=30.0)

    def close(self) -> None:
        self._client.close()
        self._files.close()

    def product_offer_ids(self) -> list[str]:
        """Every non-archived offer_id in the seller's catalog, paginated via last_id."""
        offer_ids: list[str] = []
        last_id = ""
        while True:
            payload = self._client.post("/v3/product/list", {"filter": {}, "last_id": last_id, "limit": PRODUCT_LIST_PAGE_SIZE})
            result = payload.get("result", {})
            items = result.get("items", [])
            offer_ids.extend(str(item["offer_id"]) for item in items if isinstance(item, dict) and item.get("offer_id") and not item.get("archived"))
            last_id = result.get("last_id") or ""
            if not last_id or not items:
                return offer_ids

    def update_stocks(self, items: list[dict[str, Any]], *, warehouse_id: int) -> None:
        """items: [{"sku": offer_id, "count": int}, ...]. Chunked at 100 per
        request internally — OZON rejects a larger single request."""
        stocks = [{"offer_id": item["sku"], "stock": item["count"], "warehouse_id": warehouse_id} for item in items]
        for i in range(0, len(stocks), MAX_STOCKS_PER_REQUEST):
            self._client.post("/v2/products/stocks", {"stocks": stocks[i : i + MAX_STOCKS_PER_REQUEST]})
        for item in items:
            record(service="ozon", entity_type="offer.stock", entity_id=f"{warehouse_id}:{item['sku']}", action="update", after=item["count"])

    def fbs_postings(self, *, since: str, to: str) -> list[dict[str, Any]]:
        """Every FBS/rFBS posting taken into processing between since and to
        (ISO 8601 UTC). /v3/posting/fbs/list was switched off (404 by
        2026-12); v4 pages with a cursor instead of an offset."""
        body: dict[str, Any] = {"dir": "ASC", "filter": {"since": since, "to": to}, "limit": 100}
        postings: list[dict[str, Any]] = []
        while True:
            payload = self._client.post("/v4/posting/fbs/list", body)
            postings.extend(p for p in payload.get("postings", []) if isinstance(p, dict))
            if not payload.get("has_next") or not payload.get("cursor"):
                return postings
            body["cursor"] = payload["cursor"]

    def posting_details(self, posting_number: str) -> dict[str, Any] | None:
        """Full posting info — products (with offer_id/sku/quantity), status,
        substatus, delivery_method (including warehouse_id). Returns None if
        OZON doesn't recognize the posting_number (e.g. a stale/bad webhook)."""
        try:
            payload = self._client.post(
                "/v3/posting/fbs/get",
                {"posting_number": posting_number, "with": {"analytics_data": True, "barcodes": True}},
            )
        except ApiError:
            return None
        result = payload.get("result")
        return result if isinstance(result, dict) else None

    def ship_posting(self, posting_number: str, products: list[dict[str, Any]]) -> None:
        """Confirms packaging (moves a posting from awaiting_packaging towards
        awaiting_deliver, after which its label becomes downloadable).

        products: the posting's own `products` list from posting_details —
        each needs `sku` (OZON's numeric sku, not offer_id) and `quantity`.
        Ported from the documented request shape (community client source,
        cross-checked against the changelog) — not live-tested end-to-end,
        since doing so would actually ship a real customer order.
        """
        packages = [{"products": [{"product_id": p["sku"], "quantity": p["quantity"]} for p in products]}]
        self._client.post("/v4/posting/fbs/ship", {"posting_number": posting_number, "packages": packages})
        record(service="ozon", entity_type="posting.ship", entity_id=posting_number, action="update", after={"products": len(products)})

    def package_label(self, posting_numbers: list[str]) -> bytes:
        """Raw PDF bytes for the given postings' shipping labels, via OZON's
        task flow: create a label task, poll it, download the finished file.

        Replaces /v2/posting/fbs/package-label, switched off 2026-11-02 —
        it has answered HTTP 429 "request rate limit per second" to every
        request since, which reads like a quota problem but isn't (OZON
        support, ticket 96712558). Shapes below confirmed live 2026-11-06.

        Raises ApiError containing NO_POSTINGS_FOR_BATCH_DOWNLOAD when no
        given posting has a label yet (or any more) — callers should treat
        that as "not ready yet, retry later"; the old method's equivalent
        was "The next postings aren't ready"."""
        created = self._client.post("/v3/posting/fbs/package-label/create", {"posting_numbers": posting_numbers})
        tasks = created.get("tasks") or []
        if not tasks:
            raise ApiError(f"OZON label task for {posting_numbers} was not created: {created}")
        task_id = tasks[0]["task_id"]
        for _ in range(LABEL_POLL_ATTEMPTS):
            task = self._client.post("/v2/posting/fbs/package-label/get", {"task_id": task_id})
            if task.get("error"):
                raise ApiError(f"OZON label task {task_id} failed: {task['error']}")
            if (task.get("status") or {}).get("code") == "completed" and task.get("file_url"):
                return self._download_file(task["file_url"])
            time.sleep(LABEL_POLL_SECONDS)
        raise ApiError(f"OZON label task {task_id}: postings aren't ready after {LABEL_POLL_ATTEMPTS} checks")

    def _download_file(self, url: str) -> bytes:
        """The finished label lives on OZON's file host, not the API — a
        separate client, so Client-Id/Api-Key don't travel with the request."""
        response = self._files.get(url)
        if response.is_error:
            raise ApiError(f"GET {url} failed with HTTP {response.status_code}")
        return response.content

    def roles(self) -> dict[str, Any]:
        """What this API key may do and when it expires; HTTP 403 once it has."""
        return self._client.post("/v1/roles", {})

    def notification_list(self) -> dict[str, Any]:
        """Registered push-notification subscriptions — confirmed live shape:
        {"urls": [{"url", "enable", "availability_status" (GREEN/YELLOW/RED), ...}], "total_count", ...}."""
        return self._client.post("/v1/notification/list", {})

    def unprocessed_reviews(self, limit: int = 100) -> list[dict[str, Any]]:
        """Reviews not processed yet, newest first. /v2/review/list replaced
        v1's single UNPROCESSED status with NEW and VIEWED — the two together
        matched v1's list exactly (1847 reviews, checked live 2026-11-06) —
        and takes one status per request, so both are fetched and merged.
        Paginated via last_id/has_next. `limit` is per OZON's own page-size
        bound of [20, 100] — values outside that range are clamped rather
        than left to fail the request."""
        page_size = max(20, min(limit, 100))
        reviews: dict[str, dict[str, Any]] = {}
        for status in UNPROCESSED_REVIEW_STATUSES:
            last_id = ""
            while True:
                body: dict[str, Any] = {"filters": {"status": status}, "limit": page_size, "sort_dir": "DESC"}
                if last_id:
                    body["last_id"] = last_id
                payload = self._client.post("/v2/review/list", body)
                # By id: a review opened between the two requests moves from NEW to VIEWED.
                reviews.update({str(review.get("id")): review for review in payload.get("reviews") or []})
                last_id = payload.get("last_id") or ""
                if not payload.get("has_next") or not last_id:
                    break
        return sorted(reviews.values(), key=lambda review: review.get("published_at") or "", reverse=True)

    def product_names_by_sku(self, skus: list[int]) -> dict[int, dict[str, str]]:
        """{sku: {"offer_id", "name"}} for a batch of OZON SKUs, via
        /v3/product/info/list. The response doesn't echo the queried sku on
        the item itself — it's nested under `sources[].sku` instead (every
        source sku maps to the same offer_id/name) — confirmed live
        2026-10-14."""
        if not skus:
            return {}
        payload = self._client.post("/v3/product/info/list", {"sku": skus})
        result: dict[int, dict[str, str]] = {}
        for item in payload.get("items") or []:
            offer_id = item.get("offer_id") or ""
            name = item.get("name") or ""
            for source in item.get("sources") or []:
                sku = source.get("sku")
                if sku is not None:
                    result[sku] = {"offer_id": offer_id, "name": name}
        return result

    def create_review_comment(self, *, review_id: str, text: str, mark_review_as_processed: bool = True) -> str:
        """Posts a top-level seller reply on a review (no parent_comment_id —
        that's only for replying to an existing comment thread, which this
        service never does). Returns the new comment_id. Field names
        confirmed live 2026-10-15 — a request against a real review_id
        returned a clean semantic 400 ("cannot comment on empty review"),
        not a schema error, so the shape itself is right.

        OZON refuses this outright for a review with no text at all (just a
        star rating) — there is nothing to attach a reply to. Use
        mark_review_processed for those instead of calling this.
        """
        payload = self._client.post("/v1/review/comment/create", {
            "review_id": review_id,
            "text": text,
            "mark_review_as_processed": mark_review_as_processed,
        })
        return str(payload.get("comment_id") or "")

    def mark_review_processed(self, review_id: str) -> None:
        """Marks a review as processed without posting a comment — the only
        way to clear a text-less (rating-only) review from the unprocessed
        queue, since create_review_comment rejects those outright."""
        self._client.post("/v2/review/change-status", {"review_ids": [review_id], "status": "PROCESSED"})

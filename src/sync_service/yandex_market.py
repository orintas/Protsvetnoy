from __future__ import annotations

from datetime import datetime
from typing import Any

from .change_log import record
from .http import JsonClient


class YandexMarketClient:
    """Client for the Yandex Market Partner API (FBS orders, stocks, prices, returns)."""

    def __init__(self, *, base_url: str, api_key: str, business_id: str) -> None:
        self._client = JsonClient(
            base_url=base_url,
            headers={
                "Api-Key": api_key,
                "Content-Type": "application/json",
            },
        )
        self._business_id = business_id

    def close(self) -> None:
        self._client.close()

    def orders(
        self,
        *,
        creation_date_from: datetime | None = None,
        creation_date_to: datetime | None = None,
        update_date_from: datetime | None = None,
        update_date_to: datetime | None = None,
        statuses: list[str] | None = None,
        order_ids: list[int] | None = None,
        page_token: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Fetch orders for the configured business (POST despite the "get" semantics)."""
        body: dict[str, Any] = {"limit": limit}
        dates: dict[str, str] = {}
        if creation_date_from:
            dates["creationDateFrom"] = creation_date_from.strftime("%d-%m-%Y")
        if creation_date_to:
            dates["creationDateTo"] = creation_date_to.strftime("%d-%m-%Y")
        if update_date_from:
            dates["updateDateFrom"] = update_date_from.strftime("%d-%m-%Y %H:%M:%S")
        if update_date_to:
            dates["updateDateTo"] = update_date_to.strftime("%d-%m-%Y %H:%M:%S")
        if dates:
            body["dates"] = dates
        if statuses:
            body["statuses"] = statuses
        if order_ids:
            body["orderIds"] = order_ids
        if page_token:
            body["pageToken"] = page_token
        return self._client.post(f"/v1/businesses/{self._business_id}/orders", body)

    def order_by_id(self, order_id: int) -> dict[str, Any] | None:
        payload = self.orders(order_ids=[order_id], limit=1)
        orders = payload.get("orders", [])
        return orders[0] if orders and isinstance(orders[0], dict) else None

    def all_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        page_token = kwargs.pop("page_token", None)
        while True:
            payload = self.orders(page_token=page_token, **kwargs)
            orders = payload.get("orders", [])
            result.extend(order for order in orders if isinstance(order, dict))
            page_token = payload.get("paging", {}).get("nextPageToken")
            if not page_token:
                return result

    def update_order_status(self, order_id: int, *, campaign_id: str, status: str, substatus: str | None = None) -> dict[str, Any]:
        """PUT, not POST — POST on this path returns HTTP 405 (confirmed live)."""
        order: dict[str, Any] = {"status": status}
        if substatus:
            order["substatus"] = substatus
        result = self._client.put(
            f"/v2/campaigns/{campaign_id}/orders/{order_id}/status",
            {"order": order},
        )
        record(service="yandex_market", entity_type="order.status", entity_id=str(order_id), action="update", after=order)
        return result

    def campaign_offers(self, campaign_id: str) -> list[str]:
        """Every offerId listed in this campaign, regardless of status (including NO_STOCKS).

        Paginated via query-string `limit`/`page_token` (not the JSON body,
        unlike most other endpoints in this client) — confirmed against the
        live API, since the docs don't make this explicit.
        """
        offer_ids: list[str] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 200}
            if page_token:
                params["page_token"] = page_token
            payload = self._client.post_with_query(f"/v2/campaigns/{campaign_id}/offers", params=params, body={})
            result = payload.get("result", {})
            offer_ids.extend(str(o["offerId"]) for o in result.get("offers", []) if isinstance(o, dict) and o.get("offerId"))
            page_token = result.get("paging", {}).get("nextPageToken")
            if not page_token:
                return offer_ids

    def update_warehouse_stocks(self, items: list[dict[str, Any]], *, warehouse_id: int) -> dict[str, Any]:
        """items: [{"sku": ..., "count": int}, ...] (max 2000).

        The method Market documents for cabinets without warehouse groups,
        which this one is (5 warehouses, no groups); it replaced the
        campaign-level PUT /v2/campaigns/{id}/offers/stocks, which Market
        keeps for cabinets with groups only. `count` is the FIT value read
        back through POST /v3/businesses/{id}/offers/stocks — ТЦ Саларис ran
        on this alone for three days with every offer matching MoySklad
        (checked 2026-11-09) before the other stores followed.
        """
        sku_items = [{"sku": item["sku"], "partnerWarehouseId": warehouse_id, "count": item["count"]} for item in items]
        return self._client.post(f"/v3/businesses/{self._business_id}/offers/stocks/update", {"skuItems": sku_items})

    def update_prices(self, items: list[dict[str, Any]], *, campaign_id: str) -> dict[str, Any]:
        """items: [{"offer_id": ..., "value": float, "currency_id": "RUR", "vat": int_optional}, ...] (max 2000)."""
        offers = []
        for item in items:
            price: dict[str, Any] = {"value": item["value"], "currencyId": item.get("currency_id", "RUR")}
            if item.get("vat") is not None:
                price["vat"] = item["vat"]
            offers.append({"offerId": item["offer_id"], "price": price})
        result = self._client.post(f"/v2/campaigns/{campaign_id}/offer-prices/updates", {"offers": offers})
        record(service="yandex_market", entity_type="offer.price", entity_id=None, action="update", after={"count": len(offers)})
        return result

    def update_business_prices(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """items: [{"offer_id": ..., "value": float, "discount_base": float | None}, ...] (max 500).

        Business-level price — the one every store of the cabinet shows (the
        stores have no prices of their own). A missing discount_base drops
        the strikethrough."""
        offers = []
        for item in items:
            price: dict[str, Any] = {"value": item["value"], "currencyId": "RUR"}
            if item.get("discount_base"):
                price["discountBase"] = item["discount_base"]
            offers.append({"offerId": item["offer_id"], "price": price})
        return self._client.post(f"/v2/businesses/{self._business_id}/offer-prices/updates", {"offers": offers})

    def get_order_label(self, order_id: int, *, campaign_id: str) -> bytes:
        """PDF with the shipping label(s) for every box in the order."""
        return self._client.get_bytes(f"/v2/campaigns/{campaign_id}/orders/{order_id}/delivery/labels")

    def feedbacks_needing_reaction(self, limit: int = 50) -> list[dict[str, Any]]:
        """Product reviews still waiting for a seller reply (reactionStatus
        NEED_REACTION), paginated via paging.nextPageToken — confirmed live
        shape 2026-10-14 against /v2/businesses/{id}/goods-feedback."""
        feedbacks: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            body: dict[str, Any] = {"reactionStatus": "NEED_REACTION", "limit": limit}
            if page_token:
                body["pageToken"] = page_token
            payload = self._client.post(f"/v2/businesses/{self._business_id}/goods-feedback", body)
            result = payload.get("result") or {}
            feedbacks.extend(result.get("feedbacks") or [])
            page_token = (result.get("paging") or {}).get("nextPageToken")
            if not page_token:
                return feedbacks

    def comment_on_feedback(self, *, feedback_id: int, text: str) -> dict[str, Any]:
        """Posts a new top-level seller reply on a review (no parentId — that's
        only for replying to an existing comment, which this service never
        does). Per the official reference (updateGoodsFeedbackComment)."""
        payload = self._client.post(
            f"/v2/businesses/{self._business_id}/goods-feedback/comments/update",
            {"feedbackId": feedback_id, "comment": {"text": text}},
        )
        record(service="yandex_market", entity_type="feedback.comment", entity_id=str(feedback_id), action="create", after={"text": text})
        return payload.get("result") or {}

    def unanswered_questions(self, limit: int = 50) -> list[dict[str, Any]]:
        """Product questions with no seller answer yet, paginated via
        paging.nextPageToken — confirmed live shape 2026-10-14 against
        /v1/businesses/{id}/goods-questions. The filter field is `needAnswer`
        (per the official reference) — not `answered`, which the endpoint
        silently ignores rather than rejecting."""
        questions: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            body: dict[str, Any] = {"needAnswer": True, "limit": limit}
            if page_token:
                body["pageToken"] = page_token
            payload = self._client.post(f"/v1/businesses/{self._business_id}/goods-questions", body)
            result = payload.get("result") or {}
            questions.extend(result.get("questions") or [])
            page_token = (result.get("paging") or {}).get("nextPageToken")
            if not page_token:
                return questions

    def question_by_id(self, question_id: int) -> dict[str, Any] | None:
        """One specific question by id — used by the QUESTION_CREATED
        push-notification fast path (see review_worker.handle_new_question)
        to fetch just that question instead of pulling the whole
        needs-answer list. Per the official reference, filtering by
        `questionIds` is the documented way to resolve a webhook's bare id
        into the full question."""
        payload = self._client.post(f"/v1/businesses/{self._business_id}/goods-questions", {"questionIds": [question_id]})
        questions = (payload.get("result") or {}).get("questions") or []
        return questions[0] if questions else None

    def answer_question(self, *, question_id: int, text: str) -> dict[str, Any]:
        """Creates the seller's answer to a product question. Per the
        official reference (updateGoodsQuestionTextEntity) — that endpoint is
        flagged deprecated in the reference docs with no replacement named,
        but it's still the one the current step-by-step guide points to
        (checked 2026-10-14); revisit if Yandex ever publishes a successor."""
        payload = self._client.post(
            f"/v1/businesses/{self._business_id}/goods-questions/update",
            {"operationType": "CREATE", "parentEntityId": {"id": question_id, "type": "QUESTION"}, "text": text},
        )
        record(service="yandex_market", entity_type="question.answer", entity_id=str(question_id), action="create", after={"text": text})
        return payload.get("result") or {}

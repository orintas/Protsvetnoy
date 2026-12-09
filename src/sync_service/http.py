from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

import httpx


class ApiError(RuntimeError):
    """Raised when a remote API returns an unsuccessful response."""


class JsonClient:
    def __init__(
        self,
        *,
        base_url: str,
        headers: Mapping[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        retry_backoff: float = 1.5,
        verify: Any = True,
        retry_ambiguous_posts: bool = True,
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url,
            headers=dict(headers or {}),
            auth=auth,
            timeout=timeout,
            verify=verify,
        )
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        # A POST that timed out waiting for the answer, or got a 500/502/504,
        # may still have been carried out. For an API where POST creates a
        # document (MoySklad) retrying it makes a second one — confirmed live
        # 2026-12-08: one Yandex Market order became two MoySklad orders 10s
        # apart with the same name, and every later save of the first failed
        # on the name's uniqueness. With this off, a POST is only retried when
        # it surely never ran: the connection was never made, 429, or 503.
        self._retry_ambiguous_posts = retry_ambiguous_posts

    def _may_retry(self, method: str, *, status_code: int | None = None, error: Exception | None = None) -> bool:
        if method != "POST" or self._retry_ambiguous_posts:
            return True
        if error is not None:
            return isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
        return status_code in (429, 503)

    @property
    def base_url(self) -> str:
        return str(self._client.base_url).rstrip("/")

    def _request_with_retry(self, method: str, url_or_path: str, **kwargs: Any) -> httpx.Response:
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._client.request(method, url_or_path, **kwargs)
            except httpx.TransportError as error:
                # Network-level failure (read/connect timeout, connection reset) rather than
                # an HTTP response — retry the same way as a 5xx, since it's just as transient.
                if attempt <= self._max_retries and self._may_retry(method, error=error):
                    time.sleep(self._retry_backoff * attempt)
                    continue
                raise
            # Retry transient server-side errors (5xx) and rate limiting (429,
            # confirmed live against OZON: "request rate limit per second") —
            # both self-heal on a short backoff. Every other 4xx is final.
            if (response.status_code >= 500 or response.status_code == 429) and attempt <= self._max_retries and self._may_retry(method, status_code=response.status_code):
                time.sleep(self._retry_backoff * attempt)
                continue
            return response

    def get(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | list[tuple[str, Any]] | None = None,
    ) -> dict[str, Any]:
        response = self._request_with_retry("GET", path, params=params)
        if response.is_error:
            raise ApiError(f"GET {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ApiError(f"GET {response.url} returned a non-object JSON response")
        return payload

    def get_bytes(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | list[tuple[str, Any]] | None = None,
    ) -> bytes:
        """For endpoints returning a binary body (e.g. a PDF label) rather than JSON."""
        response = self._request_with_retry("GET", path, params=params)
        if response.is_error:
            raise ApiError(f"GET {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        return response.content

    def post_bytes(self, path: str, payload: Mapping[str, Any]) -> bytes:
        """For endpoints that take a JSON body but return a binary response
        body (e.g. a PDF label) rather than JSON."""
        response = self._request_with_retry("POST", path, json=payload)
        if response.is_error:
            raise ApiError(f"POST {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        return response.content

    def get_bytes_url(self, url: str) -> bytes:
        response = self._request_with_retry("GET", url)
        if response.is_error:
            raise ApiError(f"GET {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        return response.content

    def get_optional(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | list[tuple[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Like get(), but a 404 means "doesn't exist" rather than an error —
        returns None instead of raising. Every other error status still raises."""
        response = self._request_with_retry("GET", path, params=params)
        if response.status_code == 404:
            return None
        if response.is_error:
            raise ApiError(f"GET {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ApiError(f"GET {response.url} returned a non-object JSON response")
        return payload

    def get_array(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | list[tuple[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """For endpoints whose JSON body is a bare array rather than an
        object with a `rows` field (e.g. MoySklad's stock-by-slot report)."""
        response = self._request_with_retry("GET", path, params=params)
        if response.is_error:
            raise ApiError(f"GET {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        payload = response.json()
        if not isinstance(payload, list):
            raise ApiError(f"GET {response.url} returned a non-array JSON response")
        return payload

    def get_url(self, url: str) -> dict[str, Any]:
        response = self._request_with_retry("GET", url)
        if response.is_error:
            raise ApiError(f"GET {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ApiError(f"GET {response.url} returned a non-object JSON response")
        return payload

    def post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        response = self._request_with_retry("POST", path, json=payload)
        if response.is_error:
            raise ApiError(f"POST {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        result = response.json()
        if not isinstance(result, dict):
            raise ApiError(f"POST {response.url} returned a non-object JSON response")
        return result

    def post_array(self, path: str, payload: list[Mapping[str, Any]]) -> list[Any]:
        """Bulk create/update endpoints take and return a JSON array rather than an object."""
        response = self._request_with_retry("POST", path, json=payload)
        if response.is_error:
            raise ApiError(f"POST {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        result = response.json()
        if not isinstance(result, list):
            raise ApiError(f"POST {response.url} returned a non-array JSON response")
        return result

    def put(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        response = self._request_with_retry("PUT", path, json=payload)
        if response.is_error:
            raise ApiError(f"PUT {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        result = response.json()
        if not isinstance(result, dict):
            raise ApiError(f"PUT {response.url} returned a non-object JSON response")
        return result

    def post_with_query(self, path: str, *, params: Mapping[str, Any], body: Mapping[str, Any]) -> dict[str, Any]:
        """Some endpoints take pagination as query params but still require a JSON body."""
        response = self._request_with_retry("POST", path, params=params, json=body)
        if response.is_error:
            raise ApiError(f"POST {response.url} failed with HTTP {response.status_code}: {response.text[:500]}")
        result = response.json()
        if not isinstance(result, dict):
            raise ApiError(f"POST {response.url} returned a non-object JSON response")
        return result

    def close(self) -> None:
        self._client.close()

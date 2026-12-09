import httpx

from sync_service.http import ApiError, JsonClient


def test_get_retries_on_transient_server_error_then_succeeds():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 3:
            return httpx.Response(500, text="Internal Server Error")
        return httpx.Response(200, json={"status": 200, "dane": []})

    client = JsonClient(
        base_url="https://example.test",
        max_retries=3,
        retry_backoff=0.01,
    )
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    payload = client.get("/towary")
    assert payload == {"status": 200, "dane": []}
    assert attempts["count"] == 3


def test_post_bytes_returns_raw_response_body():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.content == b'{"posting_number":["X-1"]}'
        return httpx.Response(200, content=b"%PDF-fake", headers={"content-type": "application/pdf"})

    client = JsonClient(base_url="https://example.test")
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    assert client.post_bytes("/label", {"posting_number": ["X-1"]}) == b"%PDF-fake"


def test_post_bytes_raises_apierror_on_error_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="not ready")

    client = JsonClient(base_url="https://example.test")
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    raised = False
    try:
        client.post_bytes("/label", {})
    except ApiError:
        raised = True
    assert raised


def test_get_raises_after_exhausting_retries():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    client = JsonClient(base_url="https://example.test", max_retries=2, retry_backoff=0.01)
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    try:
        client.get("/towary")
        raised = False
    except ApiError:
        raised = True
    assert raised


def test_get_retries_on_transport_error_then_succeeds():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise httpx.ReadTimeout("The read operation timed out", request=request)
        return httpx.Response(200, json={"status": 200, "dane": []})

    client = JsonClient(base_url="https://example.test", max_retries=3, retry_backoff=0.01)
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    payload = client.get("/towary")
    assert payload == {"status": 200, "dane": []}
    assert attempts["count"] == 3


def test_get_raises_after_exhausting_retries_on_transport_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("The read operation timed out", request=request)

    client = JsonClient(base_url="https://example.test", max_retries=2, retry_backoff=0.01)
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    raised = False
    try:
        client.get("/towary")
    except httpx.ReadTimeout:
        raised = True
    assert raised


def test_get_retries_on_rate_limit_then_succeeds():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 3:
            return httpx.Response(429, json={"code": 8, "message": "You have reached request rate limit per second"})
        return httpx.Response(200, json={"status": 200, "dane": []})

    client = JsonClient(base_url="https://example.test", max_retries=3, retry_backoff=0.01)
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    payload = client.get("/towary")
    assert payload == {"status": 200, "dane": []}
    assert attempts["count"] == 3


def test_get_raises_after_exhausting_retries_on_rate_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"code": 8, "message": "rate limited"})

    client = JsonClient(base_url="https://example.test", max_retries=2, retry_backoff=0.01)
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    try:
        client.get("/towary")
        raised = False
    except ApiError:
        raised = True
    assert raised


def test_get_does_not_retry_on_client_error():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(404, text="Not Found")

    client = JsonClient(base_url="https://example.test", max_retries=3, retry_backoff=0.01)
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))

    try:
        client.get("/towary")
    except ApiError:
        pass
    assert attempts["count"] == 1


def _counting_client(handler, **kwargs):
    client = JsonClient(base_url="https://example.test", max_retries=3, retry_backoff=0.01, **kwargs)
    client._client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler))
    return client


def test_post_is_not_repeated_after_an_unanswered_request_when_retries_could_duplicate():
    # 2026-12-08: a MoySklad POST that timed out had in fact created the
    # order; the retry created a second one with the same name.
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        raise httpx.ReadTimeout("The read operation timed out", request=request)

    client = _counting_client(handler, retry_ambiguous_posts=False)
    try:
        client.post("/entity/customerorder", {"name": "1"})
        raised = False
    except httpx.ReadTimeout:
        raised = True
    assert raised and attempts["count"] == 1


def test_post_is_not_repeated_after_a_gateway_error_when_retries_could_duplicate():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(502, text="Bad Gateway")

    client = _counting_client(handler, retry_ambiguous_posts=False)
    try:
        client.post("/entity/customerorder", {})
        raised = False
    except ApiError:
        raised = True
    assert raised and attempts["count"] == 1


def test_post_is_still_repeated_when_it_surely_never_ran():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ConnectError("connection refused", request=request)
        if attempts["count"] == 2:
            return httpx.Response(503, json={"errors": [{"code": 1074}]})
        if attempts["count"] == 3:
            return httpx.Response(429, text="Too Many Requests")
        return httpx.Response(200, json={"id": "x"})

    client = _counting_client(handler, retry_ambiguous_posts=False)
    assert client.post("/entity/customerorder", {}) == {"id": "x"}
    assert attempts["count"] == 4


def test_get_is_still_repeated_after_a_timeout_when_post_retries_are_limited():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json={"rows": []})

    client = _counting_client(handler, retry_ambiguous_posts=False)
    assert client.get("/entity/customerorder") == {"rows": []}
    assert attempts["count"] == 3

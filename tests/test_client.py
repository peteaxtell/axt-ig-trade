import csv
from datetime import UTC, datetime
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr

from axt_ig_trade import ApiRateLimitError
from axt_ig_trade.client import (
    IGRestClient,
    IGStreamingClient,
    InstrumentType,
    Resolution,
    _IGHttpClient,
    _is_rate_limit_error,
)


def create_rest_client() -> IGRestClient:
    client = IGRestClient(
        api_key=SecretStr("api-key"),
        username="test-user",
        password=SecretStr("test-password"),
    )
    client._client_token = SecretStr("client-token")
    client._security_token = SecretStr("security-token")
    return client


def test_streaming_subscribe_uses_ig_price_default_fields(monkeypatch) -> None:
    client = IGStreamingClient(
        api_key=SecretStr("api-key"),
        username="test-user",
        password=SecretStr("test-password"),
        account_id="account-id",
    )
    client._client = Mock()
    client._client.getStatus.return_value = "CONNECTED:WS-STREAMING"
    subscription = Mock()
    subscription_factory = Mock(return_value=subscription)
    monkeypatch.setattr("axt_ig_trade.client.Subscription", subscription_factory)

    client.subscribe(["CS.D.GBPUSD.TODAY.IP"], Mock())

    assert subscription_factory.call_args.kwargs["fields"] == [
        "BIDPRICE1",
        "ASKPRICE1",
        "HIGH",
        "LOW",
        "NET_CHG",
        "NET_CHG_",
        "TIMESTAMP",
    ]


def test_auth_payload_and_headers() -> None:
    client = create_rest_client()

    assert client._auth_payload() == {
        "identifier": "test-user",
        "password": "test-password",
    }
    assert client._auth_headers() == {
        "X-IG-API-KEY": "api-key",
        "Version": "2",
    }


def test_create_client_fails_when_authentication_tokens_are_missing(
    monkeypatch,
) -> None:
    client = create_rest_client()
    client._client_token = None
    client._security_token = None
    monkeypatch.setattr(client, "_authenticate", lambda: None)

    with pytest.raises(ValueError, match="Authentication tokens are missing"):
        client._create_client()


def test_format_datetime_and_subtract_days() -> None:
    date = datetime(2026, 11, 28, 12, 30, 45, tzinfo=UTC)

    assert IGRestClient._format_datetime(date) == "2026-11-28T12:30:45"
    assert IGRestClient._substract_days(date, 2) == datetime(
        2026,
        11,
        26,
        12,
        30,
        45,
        tzinfo=UTC,
    )


@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (429, {"message": "rate limited"}, True),
        (403, {"errorCode": "error.public-api.exceeded-api-key-allowance"}, True),
        (403, {"errorCode": "error.public-api.exceeded-account-allowance"}, True),
        (
            403,
            {
                "errorCode": "error.public-api.exceeded-account-historical-data-allowance"
            },
            True,
        ),
        (403, {"errorCode": "error.public-api.some-other-error"}, False),
        (503, {"errorCode": "error.public-api.exceeded-api-key-allowance"}, False),
    ],
)
def test_is_rate_limit_error_for_retryable_get(
    status_code: int, payload: dict, expected: bool
) -> None:
    request = httpx.Request("GET", "https://example.test/prices")
    response = httpx.Response(
        status_code,
        json=payload,
        request=request,
    )

    assert _is_rate_limit_error(response) is expected


def test_is_rate_limit_error_ignores_post_and_success() -> None:
    post_request = httpx.Request("POST", "https://example.test/session")
    post_response = httpx.Response(
        429,
        json={"errorCode": "error.public-api.exceeded-api-key-allowance"},
        request=post_request,
    )
    get_request = httpx.Request("GET", "https://example.test/prices")
    get_response = httpx.Response(200, json={"prices": []}, request=get_request)

    assert _is_rate_limit_error(post_response) is False
    assert _is_rate_limit_error(get_response) is False


@pytest.mark.parametrize(
    ("status_code", "payload"),
    [
        (429, {"message": "rate limited"}),
        (403, {"errorCode": "error.public-api.exceeded-account-allowance"}),
        (
            403,
            {
                "errorCode": "error.public-api.exceeded-account-historical-data-allowance"
            },
        ),
    ],
)
def test_rate_limited_get_is_retried_and_logged(
    status_code: int,
    payload: dict,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    responses = [status_code, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        current_status = responses.pop(0)
        body = payload if current_status != 200 else {"ok": True}
        return httpx.Response(current_status, json=body, request=request)

    monkeypatch.setattr("axt_ig_trade.client.time.sleep", lambda _: None)
    caplog.set_level("WARNING", logger="axt_ig_trade")

    with _IGHttpClient(transport=httpx.MockTransport(handler)) as client:
        response = client.get("https://example.test/prices")

    assert response.status_code == 200
    assert "Retrying" in caplog.text


def test_rate_limited_get_raises_custom_error_when_retries_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("axt_ig_trade.client.MAX_RETRY_ATTEMPTS", 2)
    monkeypatch.setattr("axt_ig_trade.client.time.sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"message": "rate limited"}, request=request)

    with (
        _IGHttpClient(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ApiRateLimitError, match="after 2 attempts") as raised,
    ):
        client.get("https://example.test/prices")

    assert isinstance(raised.value.__cause__, httpx.HTTPStatusError)
    assert raised.value.__cause__.response.status_code == 429


def test_fetch_historic_prices_filters_params_and_exports(
    monkeypatch,
    tmp_path,
) -> None:
    client = create_rest_client()
    from_date = datetime(2026, 11, 1, tzinfo=UTC)
    to_date = datetime(2026, 11, 2, tzinfo=UTC)
    export_path = tmp_path / "prices.csv"
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["params"] = dict(request.url.params)
        seen["headers"] = request.headers
        return httpx.Response(
            200,
            json={
                "prices": [
                    {
                        "snapshotTime": "2026-11-01T00:00:00",
                        "closePrice": {"bid": 100.0, "ask": 100.5},
                    }
                ]
            },
            request=request,
        )

    transport = httpx.MockTransport(handler)

    def create_mock_client() -> httpx.Client:
        return httpx.Client(
            base_url="https://api.ig.com/gateway/deal",
            transport=transport,
        )

    monkeypatch.setattr(client, "_create_client", create_mock_client)

    prices = client.fetch_historic_prices(
        epic="CS.D.GBPUSD.TODAY.IP",
        resolution=Resolution.DAY,
        from_date=from_date,
        to_date=to_date,
        export_path=export_path,
    )

    assert prices == [
        {
            "snapshotTime": "2026-11-01T00:00:00",
            "closePrice": {"bid": 100.0, "ask": 100.5},
        }
    ]
    assert seen["params"] == {
        "resolution": "DAY",
        "from": "2026-11-01T00:00:00",
        "to": "2026-11-02T00:00:00",
        "pageSize": "0",
    }
    with export_path.open(newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 1
    assert rows[0]["snapshotTime"] == "2026-11-01T00:00:00"


def test_fetch_latest_price(monkeypatch) -> None:
    client = create_rest_client()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "snapshot": {
                    "offer": 125.75,
                    "updateTime": "2026-11-28T12:00:00",
                }
            },
            request=request,
        )

    monkeypatch.setattr(
        client,
        "_create_client",
        lambda: httpx.Client(
            base_url="https://api.ig.com/gateway/deal",
            transport=httpx.MockTransport(handler),
        ),
    )

    assert client.fetch_latest_price("CS.D.GBPUSD.TODAY.IP") == {
        "offer": 125.75,
        "updateTime": "2026-11-28T12:00:00",
    }


def test_fetch_latest_price_missing_snapshot(monkeypatch) -> None:
    client = create_rest_client()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"snapshot": {}}, request=request)

    monkeypatch.setattr(
        client,
        "_create_client",
        lambda: httpx.Client(
            base_url="https://api.ig.com/gateway/deal",
            transport=httpx.MockTransport(handler),
        ),
    )

    assert client.fetch_latest_price("UNKNOWN") == {}


def test_search_markets_filters_and_projects(monkeypatch) -> None:
    client = create_rest_client()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["searchTerm"] == "GBP"
        assert request.headers["Version"] == "1"
        return httpx.Response(
            200,
            json={
                "markets": [
                    {
                        "epic": "GBP1",
                        "instrumentName": "GBP Index",
                        "instrumentType": "INDICES",
                        "other": "ignored",
                    },
                    {
                        "epic": "GBP2",
                        "instrumentName": "GBP USD",
                        "instrumentType": "CURRENCIES",
                    },
                ]
            },
            request=request,
        )

    monkeypatch.setattr(
        client,
        "_create_client",
        lambda: httpx.Client(
            base_url="https://api.ig.com/gateway/deal",
            transport=httpx.MockTransport(handler),
        ),
    )

    assert client.search_markets(
        "GBP",
        instrument_type=InstrumentType.INDICES,
    ) == [
        {
            "epic": "GBP1",
            "instrumentName": "GBP Index",
            "instrumentType": "INDICES",
        }
    ]

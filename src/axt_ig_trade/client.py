import csv
import logging
import time
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import requests
from lightstreamer.client import (
    ClientListener,
    LightstreamerClient,
    Subscription,
    SubscriptionListener,
)
from pydantic import SecretStr
from tenacity import (
    RetryError,
    Retrying,
    before_sleep_log,
    retry_if_result,
    stop_after_attempt,
    wait_random_exponential,
)

from axt_ig_trade.config import IGBaseConfig
from axt_ig_trade.exceptions import ApiRateLimitError

logger = logging.getLogger("axt_ig_trade")

_CONNECTED_STATUS = "CONNECTED:WS-STREAMING"
MAX_RETRY_ATTEMPTS = 6
MAX_RETRY_DELAY_SECONDS = 60
_RATE_LIMIT_ERROR_CODES = {
    "error.public-api.exceeded-api-key-allowance",
    "error.public-api.exceeded-account-allowance",
    "error.public-api.exceeded-account-historical-data-allowance",
}


class InstrumentType(StrEnum):
    BONDS_RATES = "BONDS_RATES"
    COMMODITIES = "COMMODITIES"
    CRYPTOCURRENCY = "CRYPTOCURRENCY"
    EQUITIES = "EQUITIES"
    ETF = "ETF"
    FX = "FX"
    INDICES = "INDICES"
    IPOS = "IPOS"
    KNOCKOUTS = "KNOCKOUTS"
    OPTIONS = "OPTIONS"


class Resolution(StrEnum):
    DAY = "DAY"
    MINUTE = "MINUTE"
    MINUTE_15 = "MINUTE_15"
    MINUTE_30 = "MINUTE_30"


def _is_rate_limit_error(response: httpx.Response) -> bool:
    """Close retryable GET responses containing rate limit errors."""

    if response.request.method != "GET":
        return False

    if response.status_code == 429:
        response.close()
        return True

    if response.status_code != 403:
        return False

    response.read()

    try:
        data = response.json()
    except ValueError:
        return False

    if isinstance(data, dict) and data.get("errorCode") in _RATE_LIMIT_ERROR_CODES:
        response.close()
        return True
    return False


class _IGHttpClient(httpx.Client):
    """Retry GET requests on rate limit errors with incremental backoff."""

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        """Send a request and retry after backoff if rate limit error response."""
        retrying = Retrying(
            retry=retry_if_result(_is_rate_limit_error),
            wait=wait_random_exponential(min=1, max=MAX_RETRY_DELAY_SECONDS),
            stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
            before_sleep=before_sleep_log(logger, logging.WARNING),
            sleep=time.sleep,
        )
        try:
            return retrying(super().send, request, **kwargs)
        except RetryError as error:
            response = error.last_attempt.result()
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as last_error:
                raise ApiRateLimitError(
                    f"IG API rate limit persisted after {MAX_RETRY_ATTEMPTS} attempts."
                ) from last_error
            raise


class _IGBaseClient:
    """Client for interacting with the IG trading APIs."""

    def __init__(self, api_key: SecretStr, username: str, password: SecretStr) -> None:
        """Initializes the IGClient."""
        self._config = IGBaseConfig()
        self._api_key = api_key
        self._username = username
        self._password = password
        self._client_token: SecretStr | None = None
        self._security_token: SecretStr | None = None

    def _auth_payload(self) -> dict[str, str]:
        """Constructs the authentication payload."""
        return {
            "identifier": self._username,
            "password": self._password.get_secret_value(),
        }

    def _auth_headers(self) -> dict[str, str]:
        """Constructs the authentication headers."""
        return {
            "X-IG-API-KEY": self._api_key.get_secret_value(),
            "Version": "2",
        }

    def _authenticate(self) -> None:
        """Performs authentication and retrieves the necessary tokens."""

        auth_url = f"{self._config.base_url}/session"

        try:
            response = requests.post(
                auth_url,
                json=self._auth_payload(),
                headers=self._auth_headers(),
                timeout=30,
            )
            response.raise_for_status()

            if not (client_token := response.headers.get("CST")):
                raise ValueError(
                    f"Failed to authenticate to {auth_url}: CST token not found in response headers"
                )

            if not (security_token := response.headers.get("X-SECURITY-TOKEN")):
                raise ValueError(
                    f"Failed to authenticate to {auth_url}: X-SECURITY-TOKEN not found in response headers"
                )

            self._client_token = SecretStr(client_token)
            self._security_token = SecretStr(security_token)

        except requests.exceptions.HTTPError as e:
            logger.error(f"Error authenticating to {auth_url}: {e}")


class IGRestClient(_IGBaseClient):
    """Client for interacting with the IG trading REST API."""

    def __init__(
        self,
        api_key: SecretStr,
        username: str,
        password: SecretStr,
    ) -> None:
        """Initializes the IGRestClient."""
        self._client: LightstreamerClient | None = None
        super().__init__(api_key, username, password)

    def _create_client(self) -> httpx.Client:
        """Creates an authenticated http client."""
        if not self._client_token or not self._security_token:
            self._authenticate()

        if not self._client_token or not self._security_token:
            raise ValueError("Authentication tokens are missing")

        return _IGHttpClient(
            base_url=self._config.base_url,
            headers={
                "CST": self._client_token.get_secret_value(),
                "X-IG-API-KEY": self._api_key.get_secret_value(),
                "X-SECURITY-TOKEN": self._security_token.get_secret_value(),
                "Version": "3",
            },
            timeout=30,
        )

    @classmethod
    @lru_cache(maxsize=24)
    def _substract_days(cls, from_date: datetime, days: int) -> datetime:
        """Returns a date that is a specified number of days before the given date."""
        return from_date - timedelta(days=days)

    @classmethod
    @lru_cache(maxsize=24)
    def _format_datetime(cls, dt: datetime) -> str:
        """Formats a datetime object as an ISO 8601 string."""
        return dt.strftime("%Y-%m-%dT%H:%M:%S")

    def fetch_historic_prices(
        self,
        epic: str,
        resolution: Resolution,
        from_date: date | datetime | None = None,
        to_date: date | datetime | None = None,
        export_path: Path | None = None,
    ) -> list[dict]:
        """Fetches historical data for a given market and resolution.

        Args:
            epic: The epic to fetch data for.
            resolution: The resolution of the data (e.g., DAY, MINUTE).
            from_date: The start date for the data (inclusive). Defaults to 1 year ago.
            to_date: The end date for the data (inclusive). Defaults to today.
            export_path: Optional path to export the data as a CSV file.
        Returns:
            A list of dictionaries containing the historical data.
        """

        if not from_date:
            from_date = self._substract_days(datetime.now(UTC), 365)
        if not to_date:
            to_date = datetime.now(UTC)

        # if provided dates do not include timestamp, convert them to datetimes at the start and end of the day respectively
        if isinstance(from_date, date) and not isinstance(from_date, datetime):
            from_date = datetime.combine(from_date, datetime.min.time())
        if isinstance(to_date, date) and not isinstance(to_date, datetime):
            to_date = datetime.combine(to_date, datetime.max.time())

        endpoint = f"/prices/{epic}"

        params = {
            "resolution": resolution.value,
            "from": IGRestClient._format_datetime(from_date),
            "to": IGRestClient._format_datetime(to_date),
            "pageSize": 0,  # TODO handle paging as this will return all in one page,
        }

        try:
            with self._create_client() as client:
                response = client.get(endpoint, params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            logger.error(
                f"Error fetching historical data for {epic} between {from_date.strftime('%Y-%m-%d %H:%M:%S')} and {to_date.strftime('%Y-%m-%d %H:%M:%S')}: {e}"
            )
            return []

        data = response.json()

        if not (prices := data.get("prices")):
            logger.warning(
                f"No historic price data found for market {epic} between {from_date.strftime('%Y-%m-%d %H:%M:%S')} and {to_date.strftime('%Y-%m-%d %H:%M:%S')}"
            )
            return []

        if export_path:
            writer = csv.DictWriter(
                export_path.open("w", newline="\n", encoding="utf-8"),
                fieldnames=prices[0].keys(),
            )
            writer.writeheader()
            writer.writerows(prices)

        return prices

    def fetch_latest_price(
        self,
        epic: str,
    ) -> dict:
        """Fetches most recent data point for a given market and resolution.

        Args:
            epic: The epic to fetch data for.
        Returns:
            A dictionary containing `offer` and `updateTime`.
        """

        endpoint = f"/markets/{epic}"

        try:
            with self._create_client() as client:
                response = client.get(endpoint)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            logger.error(f"Error fetching latest price for {epic}: {e}")
            return {}

        data = response.json()

        if not data.get("snapshot", {}).get("offer"):
            logger.warning(f"Latest price not found for market {epic}")
            return {}

        return {
            "offer": data["snapshot"]["offer"],
            "updateTime": data["snapshot"]["updateTime"],
        }

    def search_markets(
        self,
        search_term: str,
        instrument_type: InstrumentType | None = None,
    ) -> list[dict]:
        """Searches for markets matching the given query.

        Args:
            search_term: The search term for market symbols.
            instrument_type: The type of instrument to filter markets by (optional).
        Returns:
            A list of dictionaries containing `epic`, `instrumentName`, and `instrumentType`.
        """

        endpoint = "/markets"
        params = {"searchTerm": search_term}

        try:
            with self._create_client() as client:
                response = client.get(endpoint, params=params, headers={"Version": "1"})
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            logger.error(f"Error searching markets with query '{search_term}': {e}")
            return []

        data = response.json()

        if not (markets := data.get("markets")):
            logger.warning(f"No markets found for query '{search_term}'")
            return []

        return [
            {
                k: v
                for k, v in market.items()
                if k in ("epic", "instrumentName", "instrumentType")
            }
            for market in markets
            if not instrument_type
            or market.get("instrumentType") == instrument_type.value
        ]


class IGStreamingClient(_IGBaseClient):
    """Client for interacting with the IG trading streaming API."""

    def __init__(
        self,
        api_key: SecretStr,
        username: str,
        password: SecretStr,
        account_id: str,
        client_listener: ClientListener | None = None,
    ) -> None:
        """Initializes the IGStreamingClient."""
        super().__init__(api_key, username, password)
        self._client = LightstreamerClient(
            self._config.lightstreamer_url, adapterSet="DEFAULT"
        )
        self._client_listener = client_listener
        self._account_id = account_id

    @property
    def _streaming_password(self) -> str:
        """Constructs the streaming password using the authentication tokens."""

        if not self._client_token or not self._security_token:
            raise ValueError("Authentication tokens are missing")

        return f"CST-{self._client_token.get_secret_value()}|XST-{self._security_token.get_secret_value()}"

    def _connect(self) -> None:
        """Connects to Lightstreamer."""

        if not self._client:
            raise ValueError("Client is not initialized")

        self._authenticate()

        self._client.connectionDetails.setUser(self._account_id)
        self._client.connectionDetails.setPassword(self._streaming_password)

        if self._client_listener:
            self._client.addListener(self._client_listener)

        self._client.connect()

        logging.info(f"Connected to {self._config.lightstreamer_url}")

    def disconnect(self) -> None:
        """Disconnects from Lightstreamer."""
        self._client.disconnect()
        logging.info(f"Disconnected from {self._config.lightstreamer_url}")

    def subscribe(
        self,
        epics: list[str],
        listener: SubscriptionListener,
        fields: list[str] | None = None,
    ) -> None:
        """Subscribes to prices feeds.

        Args:
            epics: List of epics to subscribe to.
            listener: Subscription listener to handle incoming data.
            fields: Optional list of fields to subscribe to.
        """

        if self._client.getStatus() == "DISCONNECTED":
            self._connect()

        fields = fields or [
            "BIDPRICE1",
            "ASKPRICE1",
            "HIGH",
            "LOW",
            "NET_CHG",
            "NET_CHG_",
            "TIMESTAMP",
        ]

        retries = 0

        while self._client.getStatus() != _CONNECTED_STATUS:
            if retries < 4:
                logging.warning(
                    f"Client not connected yet. Current status: {self._client.getStatus()}. Retrying"
                )
                time.sleep(0.5)
                retries += 1
            else:
                raise ValueError(
                    "Client is not connected, current status: "
                    + self._client.getStatus()
                )

        sub = Subscription(
            mode="MERGE",
            items=[f"PRICE:{self._account_id}:{market}" for market in epics],
            fields=fields,
        )

        sub.setDataAdapter("Pricing")
        sub.setRequestedSnapshot("yes")

        sub.addListener(listener)

        self._client.subscribe(sub)

        logging.info("Subscribed to markets: " + ", ".join(epics))

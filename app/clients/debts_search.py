"""HTTP client of ``debts-search-api`` (internal search endpoint, RF-6).

Reads ``GET /internal/v1/consultas/{protocolo}`` and parses it with the shared contract
``InternalSearchResponse``. Every call goes through the common Decorators (RNF-7), from the
outside in: retry -> log -> circuit breaker -> timeout.
"""

from typing import Final
from urllib.parse import quote

import httpx
from pydantic import ValidationError
from vehicle_debts_common.circuit_breaker import CircuitBreaker, CircuitOpenError
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.debts import InternalSearchResponse
from vehicle_debts_common.http import RETRYABLE_STATUS_CODES, build_http_client
from vehicle_debts_common.resilience import (
    CallTimeoutError,
    RetryPolicy,
    with_circuit_breaker,
    with_logging,
    with_retry,
    with_timeout,
)

INTERNAL_SEARCH_PATH: Final = "/internal/v1/consultas/{protocol_id}"
DEFAULT_TIMEOUT_SECONDS: Final = 3.0
BREAKER_NAME: Final = "debts-search-api"
LOG_OPERATION: Final = "debts_search.get_search"


class SearchNotFoundInUpstreamError(Exception):
    """``debts-search-api`` does not know the protocol (HTTP 404)."""


class DebtsSearchUnavailableError(Exception):
    """``debts-search-api`` failed or answered something invalid.

    ``retryable`` is true for network errors and 408/429/5xx; a malformed body or another 4xx
    is not retried.
    """

    def __init__(self, reason: str, *, retryable: bool) -> None:
        """Creates the error.

        Args:
            reason: Short technical reason (no payload, no PII).
            retryable: Whether the retry Decorator may repeat the call.
        """

        super().__init__(reason)
        self.retryable = retryable


class DebtsSearchClient:
    """Fetches the internal view of a search by its protocol."""

    def __init__(
        self,
        base_url: str,
        clock: Clock,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        retry_policy: RetryPolicy | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Creates the client.

        Args:
            base_url: Base URL of ``debts-search-api``.
            clock: Clock of the circuit breaker.
            timeout_seconds: Per-attempt time limit.
            retry_policy: Retry tuning; ``None`` uses the common defaults.
            transport: Custom transport (fakes in tests).
        """

        self._http = build_http_client(base_url=base_url, transport=transport)
        breaker = CircuitBreaker(BREAKER_NAME, clock)
        self._guarded_get = with_retry(retry_policy)(
            with_logging(LOG_OPERATION)(
                with_circuit_breaker(breaker, is_failure=_is_upstream_failure)(
                    with_timeout(timeout_seconds)(self._request_search)
                )
            )
        )

    async def get_search(self, protocol_id: str) -> InternalSearchResponse:
        """Returns the internal search response of the protocol.

        Raises:
            SearchNotFoundInUpstreamError: If the protocol is unknown (404).
            DebtsSearchUnavailableError: If the service failed, timed out, answered an invalid
                body or its circuit is open.
        """

        try:
            return await self._guarded_get(protocol_id)
        except CircuitOpenError as error:
            raise DebtsSearchUnavailableError(type(error).__name__, retryable=False) from error
        except CallTimeoutError as error:
            raise DebtsSearchUnavailableError(type(error).__name__, retryable=True) from error

    async def close(self) -> None:
        """Closes the HTTP client."""

        await self._http.aclose()

    async def _request_search(self, protocol_id: str) -> InternalSearchResponse:
        """Performs one request and parses the answer (no resilience here)."""

        path = INTERNAL_SEARCH_PATH.format(protocol_id=quote(protocol_id, safe=""))
        try:
            response = await self._http.get(path)
        except httpx.TransportError as error:
            raise DebtsSearchUnavailableError(type(error).__name__, retryable=True) from error

        return _parse_response(response)


def _parse_response(response: httpx.Response) -> InternalSearchResponse:
    """Maps the HTTP answer to the contract or to a typed error."""

    if response.status_code == httpx.codes.NOT_FOUND:
        raise SearchNotFoundInUpstreamError

    if response.status_code != httpx.codes.OK:
        raise DebtsSearchUnavailableError(
            f"status_{response.status_code}",
            retryable=response.status_code in RETRYABLE_STATUS_CODES,
        )

    try:
        return InternalSearchResponse.model_validate_json(response.content)
    except ValidationError as error:
        raise DebtsSearchUnavailableError("invalid_response", retryable=False) from error


def _is_upstream_failure(error: Exception) -> bool:
    """A 404 is a business answer: it must not open the circuit."""

    return not isinstance(error, SearchNotFoundInUpstreamError)

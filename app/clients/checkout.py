"""HTTP client of the ``checkout`` service (RF-12, RF-13, RF-15).

* ``GET /internal/v1/gateways/cartao?exclude=`` tells the app which card gateway to tokenize on.
* ``POST /internal/v1/checkout`` charges; ``attempt_id`` is its idempotency key.
* ``GET /internal/v1/checkout/{attempt_id}?method=&gateway=`` looks a charge up **without
  charging** (it skips the antifraud): used to resolve an attempt whose outcome is unknown.

Every call goes through the common Decorators (RNF-7). The charge is a ``POST`` with side effects,
so it is **never retried automatically**: a timeout leaves the outcome unknown and the same
``attempt_id`` is sent again only when the customer resends the request. Its time limit fits the
budget (frontend 20 s > api-gateway ~18 s > this 15 s > card gateway plus antifraud ~10-12 s).
The lookup is a safe ``GET``: it has the same time limit, plus the retry of the gateway lookup.
The card token travels in the body only: it is never logged, stored or put in an error.
"""

import uuid
from collections.abc import Sequence
from typing import Final

import httpx
from pydantic import ValidationError
from vehicle_debts_common.circuit_breaker import CircuitBreaker, CircuitOpenError
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.checkout import (
    CardGatewayResponse,
    CheckoutRequest,
    CheckoutResponse,
)
from vehicle_debts_common.contracts.enums import CheckoutStatus, PaymentForm
from vehicle_debts_common.http import RETRYABLE_STATUS_CODES, build_http_client
from vehicle_debts_common.resilience import (
    CallTimeoutError,
    RetryPolicy,
    with_circuit_breaker,
    with_logging,
    with_retry,
    with_timeout,
)

CARD_GATEWAY_PATH: Final = "/internal/v1/gateways/cartao"
CHECKOUT_PATH: Final = "/internal/v1/checkout"
EXCLUDE_PARAM: Final = "exclude"
METHOD_PARAM: Final = "method"
GATEWAY_PARAM: Final = "gateway"
CHARGE_TIMEOUT_SECONDS: Final = 15.0
LOOKUP_TIMEOUT_SECONDS: Final = 15.0
GATEWAY_TIMEOUT_SECONDS: Final = 3.0
CLIENT_TIMEOUT_MARGIN_SECONDS: Final = 1.0
BREAKER_NAME: Final = "checkout"
GATEWAY_LOG_OPERATION: Final = "checkout.card_gateway"
CHARGE_LOG_OPERATION: Final = "checkout.charge"
LOOKUP_LOG_OPERATION: Final = "checkout.lookup"


class CheckoutCallError(Exception):
    """A call to ``checkout`` failed.

    ``outcome_known`` is the key fact for a charge: ``True`` means the checkout certainly did not
    charge (circuit open, request rejected with a 4xx); ``False`` means the charge may have
    happened (timeout, network error, 5xx, malformed answer), so the attempt must stay pending.
    """

    def __init__(self, reason: str, *, outcome_known: bool) -> None:
        """Creates the error.

        Args:
            reason: Short technical reason (no payload, no token, no PII).
            outcome_known: Whether it is certain that nothing was charged.
        """

        super().__init__(reason)
        self.reason = reason
        self.outcome_known = outcome_known

    @property
    def retryable(self) -> bool:
        """Only calls with an unknown outcome are worth repeating (and only the safe ``GET``)."""

        return not self.outcome_known


class CheckoutClient:
    """Asks the checkout for the card gateway and sends charges."""

    def __init__(
        self,
        base_url: str,
        clock: Clock,
        *,
        charge_timeout_seconds: float = CHARGE_TIMEOUT_SECONDS,
        gateway_timeout_seconds: float = GATEWAY_TIMEOUT_SECONDS,
        lookup_timeout_seconds: float = LOOKUP_TIMEOUT_SECONDS,
        retry_policy: RetryPolicy | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Creates the client.

        Args:
            base_url: Base URL of ``checkout``.
            clock: Clock of the circuit breaker.
            charge_timeout_seconds: Time limit of a charge (no retry).
            gateway_timeout_seconds: Per-attempt time limit of the gateway lookup.
            lookup_timeout_seconds: Per-attempt time limit of the charge lookup.
            retry_policy: Retry tuning of the safe ``GET`` calls; ``None`` uses the common
                defaults.
            transport: Custom transport (fakes in tests).
        """

        client_timeout = max(
            charge_timeout_seconds, gateway_timeout_seconds, lookup_timeout_seconds
        )
        self._http = build_http_client(
            base_url=base_url,
            timeout=client_timeout + CLIENT_TIMEOUT_MARGIN_SECONDS,
            transport=transport,
        )
        breaker = CircuitBreaker(BREAKER_NAME, clock)
        self._guarded_gateway = with_retry(retry_policy)(
            with_logging(GATEWAY_LOG_OPERATION)(
                with_circuit_breaker(breaker, is_failure=_is_dependency_failure)(
                    with_timeout(gateway_timeout_seconds)(self._request_gateway)
                )
            )
        )
        self._guarded_charge = with_logging(CHARGE_LOG_OPERATION)(
            with_circuit_breaker(breaker, is_failure=_is_dependency_failure)(
                with_timeout(charge_timeout_seconds)(self._request_charge)
            )
        )
        self._guarded_lookup = with_retry(retry_policy)(
            with_logging(LOOKUP_LOG_OPERATION)(
                with_circuit_breaker(breaker, is_failure=_is_dependency_failure)(
                    with_timeout(lookup_timeout_seconds)(self._request_lookup)
                )
            )
        )

    async def get_card_gateway(self, exclude: Sequence[str] = ()) -> str:
        """Returns the card gateway the app must tokenize on.

        Args:
            exclude: Gateways that already failed and must not be chosen.

        Raises:
            CheckoutCallError: If the checkout failed, timed out or answered something invalid.
        """

        try:
            return await self._guarded_gateway(tuple(exclude))
        except CircuitOpenError as error:
            raise CheckoutCallError("circuit_open", outcome_known=True) from error
        except CallTimeoutError as error:
            raise CheckoutCallError("timeout", outcome_known=False) from error

    async def charge(self, request: CheckoutRequest) -> CheckoutResponse:
        """Sends one charge. ``request.attempt_id`` makes a resend safe on the checkout side.

        Raises:
            CheckoutCallError: With ``outcome_known=False`` when the charge may have happened.
        """

        try:
            return await self._guarded_charge(request)
        except CircuitOpenError as error:
            raise CheckoutCallError("circuit_open", outcome_known=True) from error
        except CallTimeoutError as error:
            raise CheckoutCallError("timeout", outcome_known=False) from error

    async def lookup(
        self, attempt_id: uuid.UUID, method: PaymentForm, gateway: str | None
    ) -> CheckoutResponse:
        """Reports the charge of ``attempt_id`` without charging (nor running the antifraud).

        Args:
            attempt_id: Idempotency key the charge was sent with.
            method: Payment method of the attempt (required by the checkout).
            gateway: Gateway of a card attempt (required for the card, ignored for PIX).

        Returns:
            ``APPROVED``, ``DECLINED`` or ``PENDING_PIX`` when the charge exists;
            ``GATEWAY_UNAVAILABLE`` with ``charge_not_found`` when it certainly does not;
            ``GATEWAY_UNAVAILABLE`` with ``payment_outcome_unknown`` when it cannot be told.

        Raises:
            CheckoutCallError: If the checkout failed, timed out or answered something invalid.
        """

        try:
            return await self._guarded_lookup(attempt_id, method, gateway)
        except CircuitOpenError as error:
            raise CheckoutCallError("circuit_open", outcome_known=True) from error
        except CallTimeoutError as error:
            raise CheckoutCallError("timeout", outcome_known=False) from error

    async def close(self) -> None:
        """Closes the HTTP client."""

        await self._http.aclose()

    async def _request_gateway(self, exclude: tuple[str, ...]) -> str:
        """Performs one gateway lookup (no resilience here)."""

        params = [(EXCLUDE_PARAM, gateway) for gateway in exclude]
        try:
            response = await self._http.get(CARD_GATEWAY_PATH, params=params)
        except httpx.TransportError as error:
            raise CheckoutCallError(type(error).__name__, outcome_known=False) from error

        _raise_for_status(response)
        try:
            return CardGatewayResponse.model_validate_json(response.content).gateway
        except ValidationError as error:
            raise CheckoutCallError("invalid_response", outcome_known=False) from error

    async def _request_charge(self, request: CheckoutRequest) -> CheckoutResponse:
        """Performs one charge (no resilience here)."""

        try:
            response = await self._http.post(CHECKOUT_PATH, json=request.to_data())
        except httpx.TransportError as error:
            raise CheckoutCallError(type(error).__name__, outcome_known=False) from error

        _raise_for_status(response)

        return _parse_charge(response)

    async def _request_lookup(
        self, attempt_id: uuid.UUID, method: PaymentForm, gateway: str | None
    ) -> CheckoutResponse:
        """Performs one charge lookup (no resilience here)."""

        params = {METHOD_PARAM: method.value}
        if method is PaymentForm.CARTAO_CREDITO and gateway is not None:
            params[GATEWAY_PARAM] = gateway

        try:
            response = await self._http.get(f"{CHECKOUT_PATH}/{attempt_id}", params=params)
        except httpx.TransportError as error:
            raise CheckoutCallError(type(error).__name__, outcome_known=False) from error

        _raise_for_status(response)

        return _parse_charge(response)


def _raise_for_status(response: httpx.Response) -> None:
    """Maps a non-success status to ``CheckoutCallError`` (never includes the body)."""

    if response.is_success:
        return

    transient = response.status_code in RETRYABLE_STATUS_CODES
    raise CheckoutCallError(f"status_{response.status_code}", outcome_known=not transient)


def _parse_charge(response: httpx.Response) -> CheckoutResponse:
    """Parses the charge answer and checks the fields each status needs."""

    try:
        parsed = CheckoutResponse.model_validate_json(response.content)
    except ValidationError as error:
        raise CheckoutCallError("invalid_response", outcome_known=False) from error

    is_incomplete_pix = parsed.status is CheckoutStatus.PENDING_PIX and (
        parsed.gateway_payment_id is None or parsed.pix_code is None
    )
    if is_incomplete_pix:
        raise CheckoutCallError("invalid_response", outcome_known=False)

    return parsed


def _is_dependency_failure(error: Exception) -> bool:
    """A 4xx is a business answer of a healthy service: it must not open the circuit."""

    return not (isinstance(error, CheckoutCallError) and error.outcome_known)

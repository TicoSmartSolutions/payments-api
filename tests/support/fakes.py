"""Fake HTTP services (httpx transports): the checkout and debts-search-api. No network is used.

Both record every request they receive and answer from what the test scripted, so a test says
what the other service does and then asserts what payments-api sent to it.
"""

import json
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import unquote

import httpx
from vehicle_debts_common.contracts.debts import InternalSearchResponse
from vehicle_debts_common.resilience import RetryPolicy

from tests.support.builders import DEFAULT_GATEWAY, json_response

CHECKOUT_URL = "http://checkout.test"
DEBTS_SEARCH_URL = "http://debts-search.test"
API_URL = "http://payments-api.test"
NO_WAIT_RETRY = RetryPolicy(
    max_attempts=2, base_delay_seconds=0, max_delay_seconds=0, jitter_seconds=0
)
"""Retry of the safe ``GET`` calls without pauses, so the tests do not sleep."""

CHECKOUT_PATH: Final = "/internal/v1/checkout"
CARD_GATEWAY_PATH: Final = "/internal/v1/gateways/cartao"
SEARCH_PATH_PREFIX: Final = "/internal/v1/consultas/"

type AsyncHandler = Callable[[httpx.Request], Awaitable[httpx.Response]]
type Scripted = httpx.Response | Exception | AsyncHandler
"""What a fake does with the next call: answer, fail with a network error, or run a handler."""


@dataclass(frozen=True, slots=True)
class RecordedCall:
    """One request received by a fake service.

    Attributes:
        method: HTTP method.
        path: Decoded URL path (without the query string).
        params: Query string pairs, in order.
        body: Parsed JSON body (``None`` without a body).
    """

    method: str
    path: str
    params: tuple[tuple[str, str], ...]
    body: dict[str, Any] | None


async def _answer(scripted: Scripted, request: httpx.Request) -> httpx.Response:
    """Plays one scripted behavior."""

    if isinstance(scripted, httpx.Response):
        return scripted

    if isinstance(scripted, Exception):
        raise scripted

    return await scripted(request)


def _record(request: httpx.Request) -> RecordedCall:
    """Copies what matters of a request."""

    body = json.loads(request.content) if request.content else None

    return RecordedCall(
        method=request.method,
        path=unquote(request.url.path),
        params=tuple(request.url.params.multi_items()),
        body=body,
    )


class FakeCheckout:
    """The checkout: card gateway choice, charge and charge lookup, each with its own script.

    A call with nothing scripted fails the test (``AssertionError``), so a charge that should not
    happen is caught by the test even without an explicit assertion.
    """

    def __init__(self) -> None:
        """Creates a checkout with empty scripts."""

        self.calls: list[RecordedCall] = []
        self._charges: deque[Scripted] = deque()
        self._lookups: deque[Scripted] = deque()
        self._gateways: deque[Scripted] = deque()
        self.transport = httpx.MockTransport(self._handle)

    def on_charge(self, *scripted: Scripted) -> None:
        """Queues the behaviors of the next charge calls."""

        self._charges.extend(scripted)

    def on_lookup(self, *scripted: Scripted) -> None:
        """Queues the behaviors of the next charge lookups."""

        self._lookups.extend(scripted)

    def on_gateway(self, *scripted: Scripted) -> None:
        """Queues the behaviors of the next card gateway calls."""

        self._gateways.extend(scripted)

    @staticmethod
    def gateway_answer(gateway: str = DEFAULT_GATEWAY) -> httpx.Response:
        """The answer of the card gateway choice."""

        return json_response({"gateway": gateway})

    @property
    def charges(self) -> list[RecordedCall]:
        """The charge calls (``POST``), in order."""

        return [call for call in self.calls if call.method == "POST"]

    @property
    def lookups(self) -> list[RecordedCall]:
        """The charge lookups (``GET /checkout/{attempt_id}``), in order."""

        return [
            call
            for call in self.calls
            if call.method == "GET" and call.path.startswith(f"{CHECKOUT_PATH}/")
        ]

    @property
    def gateway_calls(self) -> list[RecordedCall]:
        """The card gateway choices, in order."""

        return [call for call in self.calls if call.path == CARD_GATEWAY_PATH]

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        """Routes a request to its script."""

        call = _record(request)
        self.calls.append(call)
        if call.method == "POST" and call.path == CHECKOUT_PATH:
            queue, name = self._charges, "charge"
        elif call.path == CARD_GATEWAY_PATH:
            queue, name = self._gateways, "gateway"
        else:
            queue, name = self._lookups, "lookup"

        if not queue:
            raise AssertionError(f"Unexpected checkout {name} call: {call.method} {call.path}")

        return await _answer(queue.popleft(), request)


class FakeDebtsSearch:
    """The debts-search-api: serves the searches registered by the test (404 for the others)."""

    def __init__(self) -> None:
        """Creates a service with no search."""

        self.calls: list[RecordedCall] = []
        self._searches: dict[str, InternalSearchResponse] = {}
        self._script: deque[Scripted] = deque()
        self.transport = httpx.MockTransport(self._handle)

    def register(self, search: InternalSearchResponse) -> None:
        """Makes a search available under its protocol."""

        self._searches[search.protocolo] = search

    def on_next(self, *scripted: Scripted) -> None:
        """Queues behaviors that take precedence over the registered searches."""

        self._script.extend(scripted)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        """Answers a search lookup."""

        call = _record(request)
        self.calls.append(call)
        if self._script:
            return await _answer(self._script.popleft(), request)

        protocol = call.path.removeprefix(SEARCH_PATH_PREFIX)
        search = self._searches.get(protocol)
        if search is None:
            return httpx.Response(httpx.codes.NOT_FOUND)

        return json_response(search)


class FailingCheckout:
    """A checkout client whose charge and lookup always fail with the given error.

    Used to reach failures the real client only produces after many calls (open circuit). It is
    typed as a ``CheckoutClient`` where a service asks for one.
    """

    def __init__(self, error: Exception) -> None:
        """Creates the stub."""

        self._error = error
        self.calls = 0

    async def charge(self, request: object) -> object:
        """Fails."""

        self.calls += 1
        raise self._error

    async def lookup(self, attempt_id: object, method: object, gateway: object) -> object:
        """Fails."""

        self.calls += 1
        raise self._error

    async def get_card_gateway(self, exclude: object = ()) -> str:
        """Fails."""

        self.calls += 1
        raise self._error

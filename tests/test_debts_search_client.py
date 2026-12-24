"""Client of debts-search-api: search by protocol."""

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest
from app.clients.debts_search import (
    DebtsSearchClient,
    DebtsSearchUnavailableError,
    SearchNotFoundInUpstreamError,
)
from vehicle_debts_common.clock import SystemClock
from vehicle_debts_common.contracts.enums import SearchStatus

from tests.support.builders import OTHER_PROTOCOL, PROTOCOL, build_search, json_response
from tests.support.fakes import DEBTS_SEARCH_URL, NO_WAIT_RETRY, FakeDebtsSearch

SHORT_TIMEOUT_SECONDS = 0.05
SLOW_SECONDS = 5
BREAKER_THRESHOLD = 3


async def _slow(_request: httpx.Request) -> httpx.Response:
    """Answers only after the client gave up."""

    await asyncio.sleep(SLOW_SECONDS)

    return httpx.Response(httpx.codes.OK)


@pytest.fixture
async def impatient_client(
    clock: SystemClock, fake_search: FakeDebtsSearch
) -> AsyncIterator[DebtsSearchClient]:
    """Client with a tiny time limit."""

    client = DebtsSearchClient(
        DEBTS_SEARCH_URL,
        clock,
        timeout_seconds=SHORT_TIMEOUT_SECONDS,
        retry_policy=NO_WAIT_RETRY,
        transport=fake_search.transport,
    )

    yield client

    await client.close()


async def test_search_is_returned_with_its_debts(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """A consulta do protocolo volta com o status e os débitos de IPVA e multa."""
    # Arrange
    fake_search.register(build_search())

    # Act
    search = await search_client.get_search(PROTOCOL)

    # Assert
    assert search.status is SearchStatus.CONCLUIDA
    assert len(search.debts) == 2
    assert fake_search.calls[0].path.endswith(PROTOCOL)


async def test_protocol_is_escaped_in_the_address(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Um protocolo com caracteres especiais não consegue mudar o endereço consultado."""
    # Arrange
    tricky = "../admin?x=1"
    fake_search.on_next(httpx.Response(httpx.codes.NOT_FOUND))

    # Act
    with pytest.raises(SearchNotFoundInUpstreamError):
        await search_client.get_search(tricky)

    # Assert
    assert fake_search.calls[0].path == f"/internal/v1/consultas/{tricky}"
    assert fake_search.calls[0].params == ()


async def test_unknown_protocol_is_reported_without_retrying(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Protocolo que o serviço de consultas não conhece é informado como inexistente, sem insistir."""
    # Arrange
    fake_search.register(build_search())

    # Act
    with pytest.raises(SearchNotFoundInUpstreamError):
        await search_client.get_search(OTHER_PROTOCOL)

    # Assert
    assert len(fake_search.calls) == 1


async def test_transient_failure_is_retried(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Se o serviço de consultas oscila uma vez, a busca é repetida e funciona."""
    # Arrange
    fake_search.on_next(httpx.Response(httpx.codes.BAD_GATEWAY), json_response(build_search()))

    # Act
    search = await search_client.get_search(PROTOCOL)

    # Assert
    assert search.protocolo == PROTOCOL
    assert len(fake_search.calls) == 2


async def test_persistent_failure_is_reported_as_unavailable(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Se o serviço de consultas continua fora do ar, o erro de indisponibilidade é informado."""
    # Arrange
    fake_search.on_next(*[httpx.Response(httpx.codes.INTERNAL_SERVER_ERROR)] * 2)

    # Act
    with pytest.raises(DebtsSearchUnavailableError) as error:
        await search_client.get_search(PROTOCOL)

    # Assert
    assert error.value.retryable
    assert str(error.value) == "status_500"


async def test_client_error_is_not_retried(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Uma recusa definitiva do serviço de consultas não é repetida."""
    # Arrange
    fake_search.on_next(httpx.Response(httpx.codes.FORBIDDEN))

    # Act
    with pytest.raises(DebtsSearchUnavailableError) as error:
        await search_client.get_search(PROTOCOL)

    # Assert
    assert not error.value.retryable
    assert len(fake_search.calls) == 1


async def test_network_failure_is_reported_as_unavailable(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Queda de rede ao consultar os débitos é repetida e informada como indisponibilidade."""
    # Arrange
    fake_search.on_next(httpx.ConnectError("down"), httpx.ConnectError("down"))

    # Act
    with pytest.raises(DebtsSearchUnavailableError) as error:
        await search_client.get_search(PROTOCOL)

    # Assert
    assert str(error.value) == "ConnectError"
    assert error.value.retryable


async def test_malformed_answer_is_reported_without_retrying(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Resposta ilegível do serviço de consultas é informada como indisponibilidade, sem repetir."""
    # Arrange
    fake_search.on_next(httpx.Response(httpx.codes.OK, content=b"{broken"))

    # Act
    with pytest.raises(DebtsSearchUnavailableError) as error:
        await search_client.get_search(PROTOCOL)

    # Assert
    assert str(error.value) == "invalid_response"
    assert not error.value.retryable


async def test_not_found_does_not_open_the_circuit(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Consultar vários protocolos inexistentes não faz o serviço de consultas parecer fora do ar."""
    # Arrange
    attempts = BREAKER_THRESHOLD + 2
    fake_search.on_next(*[httpx.Response(httpx.codes.NOT_FOUND)] * attempts)

    # Act
    for _ in range(attempts):
        with pytest.raises(SearchNotFoundInUpstreamError):
            await search_client.get_search(PROTOCOL)

    # Assert
    assert len(fake_search.calls) == attempts


async def test_timeout_is_reported_as_unavailable(
    impatient_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Quando o serviço de consultas demora demais, o cliente é avisado de indisponibilidade."""
    # Arrange
    fake_search.on_next(_slow, _slow)

    # Act / Assert
    with pytest.raises(DebtsSearchUnavailableError):
        await impatient_client.get_search(PROTOCOL)


async def test_open_circuit_is_reported_as_unavailable(
    search_client: DebtsSearchClient, fake_search: FakeDebtsSearch
) -> None:
    """Com o serviço de consultas fora do ar por falhas seguidas, o cliente é avisado de indisponibilidade."""
    # Arrange
    fake_search.on_next(*[httpx.Response(httpx.codes.FORBIDDEN)] * BREAKER_THRESHOLD)
    for _ in range(BREAKER_THRESHOLD):
        with pytest.raises(DebtsSearchUnavailableError):
            await search_client.get_search(PROTOCOL)

    # Act / Assert
    with pytest.raises(DebtsSearchUnavailableError):
        await search_client.get_search(PROTOCOL)

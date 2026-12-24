"""Rules that decide whether a search can still be paid (RN-11)."""

from datetime import timedelta

import httpx
import pytest
from app.config import CONSULTATION_VALIDITY_SECONDS
from app.errors import (
    ApiError,
    SearchExpiredError,
    SearchFailedError,
    SearchNotFoundError,
    SearchPendingError,
    UpstreamUnavailableError,
)
from app.services.valid_search import ValidSearchLoader
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import SearchStatus
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import NOW, OTHER_PROTOCOL, PROTOCOL, build_search
from tests.support.clock import ControllableNow
from tests.support.config import set_config
from tests.support.fakes import FakeDebtsSearch

VALIDITY = timedelta(seconds=1800)


async def test_finished_recent_search_is_accepted(
    search_loader: ValidSearchLoader, fake_search: FakeDebtsSearch
) -> None:
    """Uma consulta concluída há 5 minutos ainda pode ser paga."""
    # Arrange
    fake_search.register(build_search())

    # Act
    search = await search_loader.load(PROTOCOL)

    # Assert
    assert search.protocolo == PROTOCOL


@pytest.mark.parametrize(
    ("status", "expected_error"),
    [
        (SearchStatus.PENDENTE, SearchPendingError),
        (SearchStatus.ERRO, SearchFailedError),
    ],
)
async def test_unfinished_search_is_refused(
    search_loader: ValidSearchLoader,
    fake_search: FakeDebtsSearch,
    status: SearchStatus,
    expected_error: type[ApiError],
) -> None:
    """Consulta que ainda está em andamento ou que terminou com erro não pode ser paga."""
    # Arrange
    fake_search.register(build_search(status=status))

    # Act / Assert
    with pytest.raises(expected_error) as error:
        await search_loader.load(PROTOCOL)
    assert error.value.protocol_id == PROTOCOL


async def test_search_is_valid_until_the_last_second_of_the_validity(
    search_loader: ValidSearchLoader, fake_search: FakeDebtsSearch, now: ControllableNow
) -> None:
    """Um segundo antes de completar 30 minutos da resposta do órgão, a consulta ainda vale."""
    # Arrange
    fake_search.register(build_search(provider_responded_at=NOW))
    now.value = NOW + VALIDITY - timedelta(seconds=1)

    # Act
    search = await search_loader.load(PROTOCOL)

    # Assert
    assert search.protocolo == PROTOCOL


async def test_search_expires_exactly_when_the_validity_ends(
    search_loader: ValidSearchLoader, fake_search: FakeDebtsSearch, now: ControllableNow
) -> None:
    """Ao completar 30 minutos da resposta do órgão, a consulta vence e o cliente deve consultar de novo."""
    # Arrange
    fake_search.register(build_search(provider_responded_at=NOW))
    now.value = NOW + VALIDITY

    # Act / Assert
    with pytest.raises(SearchExpiredError):
        await search_loader.load(PROTOCOL)


async def test_search_without_the_provider_answer_time_is_expired(
    search_loader: ValidSearchLoader, fake_search: FakeDebtsSearch
) -> None:
    """Consulta concluída sem a hora da resposta do órgão não prova que está atual e é tratada como vencida."""
    # Arrange
    fake_search.register(build_search(provider_responded_at=None))

    # Act / Assert
    with pytest.raises(SearchExpiredError):
        await search_loader.load(PROTOCOL)


async def test_validity_follows_the_configuration(
    search_loader: ValidSearchLoader,
    fake_search: FakeDebtsSearch,
    session_factory: SessionFactory,
    config: ConfigProxy,
) -> None:
    """Se o negócio reduz a validade para 60 segundos, uma consulta de 5 minutos já está vencida."""
    # Arrange
    fake_search.register(build_search())
    await set_config(session_factory, config, CONSULTATION_VALIDITY_SECONDS, 60)

    # Act / Assert
    with pytest.raises(SearchExpiredError):
        await search_loader.load(PROTOCOL)


async def test_unknown_protocol_is_not_found(
    search_loader: ValidSearchLoader, fake_search: FakeDebtsSearch
) -> None:
    """Um protocolo que não existe informa que a consulta não foi encontrada."""
    # Arrange
    fake_search.register(build_search())

    # Act / Assert
    with pytest.raises(SearchNotFoundError) as error:
        await search_loader.load(OTHER_PROTOCOL)
    assert error.value.protocol_id == OTHER_PROTOCOL


async def test_search_service_outage_is_reported_as_unavailable(
    search_loader: ValidSearchLoader,
    fake_search: FakeDebtsSearch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Quando o serviço de consultas está fora do ar, o cliente é avisado de que o serviço está indisponível."""
    # Arrange
    fake_search.on_next(*[httpx.Response(httpx.codes.INTERNAL_SERVER_ERROR)] * 2)

    # Act
    with pytest.raises(UpstreamUnavailableError) as error:
        await search_loader.load(PROTOCOL)

    # Assert
    assert error.value.protocol_id == PROTOCOL
    assert "debts_search_unavailable" in caplog.text

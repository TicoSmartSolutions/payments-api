"""Route that shows the payment options of a search (the customer's simulation screen)."""

from decimal import Decimal

import httpx
import pytest
from app.domain.methods import CardSimulation, Installment, PixSimulation
from app.routes.simulation import to_option_out
from app.services.simulation import SimulatedOption
from vehicle_debts_common.contracts.enums import PaymentForm, PaymentOption, SearchStatus

from tests.support.builders import (
    OTHER_PROTOCOL,
    PROTOCOL,
    build_ipva,
    build_search,
)
from tests.support.fakes import FakeDebtsSearch

SIMULATION_PATH = "/api/v1/consultas/{protocol}/pagamentos"
MAX_PROTOCOL_LENGTH = 64


async def _simulate(api: httpx.AsyncClient, protocol: str = PROTOCOL) -> httpx.Response:
    return await api.get(SIMULATION_PATH.format(protocol=protocol))


@pytest.mark.usefixtures("default_search")
async def test_simulation_shows_the_three_options_with_the_expected_numbers(
    api: httpx.AsyncClient,
) -> None:
    """O cliente vê as três opções com os valores base de R$ 2.355,93, R$ 1.800,00 e R$ 555,93."""
    # Arrange / Act
    response = await _simulate(api)

    # Assert
    assert response.status_code == httpx.codes.OK
    options = response.json()["opcoes"]
    assert [(item["tipo"], item["valor_base"]) for item in options] == [
        ("TOTAL", 2355.93),
        ("SOMENTE_IPVA", 1800.00),
        ("SOMENTE_MULTAS", 555.93),
    ]


@pytest.mark.usefixtures("default_search")
@pytest.mark.parametrize(
    ("index", "pix", "one", "six", "twelve"),
    [
        (0, 2238.13, 2414.83, 455.36, 264.04),
        (1, 1710.00, 1845.00, 347.91, 201.73),
        (2, 528.13, 569.83, 107.45, 62.31),
    ],
)
async def test_simulation_shows_pix_with_discount_and_card_up_to_twelve_times(
    api: httpx.AsyncClient, index: int, pix: float, one: float, six: float, twelve: float
) -> None:
    """Cada opção mostra o PIX com 5% de desconto e o cartão de 1 a 12 parcelas com juros."""
    # Arrange / Act
    response = await _simulate(api)

    # Assert
    option = response.json()["opcoes"][index]
    installments = option["cartao_credito"]["parcelas"]
    assert option["pix"] == {"total_com_desconto": pix}
    assert [item["quantidade"] for item in installments] == list(range(1, 13))
    assert installments[0]["valor_parcela"] == one
    assert installments[5]["valor_parcela"] == six
    assert installments[11]["valor_parcela"] == twelve


async def test_simulation_omits_the_option_without_debts(
    api: httpx.AsyncClient, fake_search: FakeDebtsSearch
) -> None:
    """Quando só existe IPVA, a opção de pagar só as multas não é mostrada."""
    # Arrange
    fake_search.register(build_search(debts=[build_ipva()]))

    # Act
    response = await _simulate(api)

    # Assert
    kinds = [item["tipo"] for item in response.json()["opcoes"]]
    assert kinds == ["TOTAL", "SOMENTE_IPVA"]


async def test_unknown_protocol_is_not_found(
    api: httpx.AsyncClient, fake_search: FakeDebtsSearch
) -> None:
    """Simular um protocolo que não existe responde que a consulta não foi encontrada."""
    # Arrange
    fake_search.register(build_search())

    # Act
    response = await _simulate(api, OTHER_PROTOCOL)

    # Assert
    body = response.json()
    assert response.status_code == httpx.codes.NOT_FOUND
    assert body["erro"]["codigo"] == "CONSULTA_NAO_ENCONTRADA"
    assert body["protocolo"] == OTHER_PROTOCOL
    assert body["trace_id"]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (SearchStatus.PENDENTE, "CONSULTA_PENDENTE"),
        (SearchStatus.ERRO, "CONSULTA_COM_ERRO"),
    ],
)
async def test_unfinished_search_cannot_be_simulated(
    api: httpx.AsyncClient, fake_search: FakeDebtsSearch, status: SearchStatus, code: str
) -> None:
    """Consulta em andamento ou com erro não pode ser simulada e o cliente é avisado."""
    # Arrange
    fake_search.register(build_search(status=status))

    # Act
    response = await _simulate(api)

    # Assert
    assert response.status_code == httpx.codes.CONFLICT
    assert response.json()["erro"]["codigo"] == code


async def test_expired_search_asks_the_customer_to_search_again(
    api: httpx.AsyncClient, fake_search: FakeDebtsSearch
) -> None:
    """Consulta de mais de 30 minutos informa que venceu e que é preciso consultar a placa de novo."""
    # Arrange
    fake_search.register(build_search(provider_responded_at=None))

    # Act
    response = await _simulate(api)

    # Assert
    assert response.status_code == httpx.codes.CONFLICT
    assert response.json()["erro"]["codigo"] == "CONSULTA_VENCIDA"
    assert "Consulte a placa novamente" in response.json()["erro"]["mensagem"]


async def test_search_service_outage_answers_service_unavailable(
    api: httpx.AsyncClient, fake_search: FakeDebtsSearch
) -> None:
    """Se o serviço de consultas está fora do ar, o cliente recebe aviso de serviço indisponível."""
    # Arrange
    fake_search.on_next(*[httpx.Response(httpx.codes.SERVICE_UNAVAILABLE)] * 2)

    # Act
    response = await _simulate(api)

    # Assert
    assert response.status_code == httpx.codes.BAD_GATEWAY
    assert response.json()["erro"]["codigo"] == "SERVICO_INDISPONIVEL"


async def test_protocol_longer_than_allowed_is_rejected_without_calling_the_search_service(
    api: httpx.AsyncClient, fake_search: FakeDebtsSearch
) -> None:
    """Um protocolo grande demais é recusado como requisição inválida, sem consultar nada."""
    # Arrange
    protocol = "P" * (MAX_PROTOCOL_LENGTH + 1)

    # Act
    response = await _simulate(api, protocol)

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY
    assert response.json()["erro"]["codigo"] == "REQUISICAO_INVALIDA"
    assert fake_search.calls == []


def test_public_format_requires_both_pix_and_card_prices() -> None:
    """Uma simulação sem o preço do cartão não pode ser entregue ao cliente no formato público."""
    # Arrange
    incomplete = SimulatedOption(
        PaymentOption.TOTAL,
        Decimal("10.00"),
        {
            PaymentForm.PIX: PixSimulation(Decimal("9.50")),
            PaymentForm.CARTAO_CREDITO: PixSimulation(Decimal("1")),
        },
    )

    # Act / Assert
    with pytest.raises(TypeError):
        to_option_out(incomplete)


def test_public_format_lists_each_installment() -> None:
    """A simulação completa vira o formato público com PIX e todas as parcelas."""
    # Arrange
    complete = SimulatedOption(
        PaymentOption.TOTAL,
        Decimal("10.00"),
        {
            PaymentForm.PIX: PixSimulation(Decimal("9.50")),
            PaymentForm.CARTAO_CREDITO: CardSimulation((Installment(1, Decimal("10.25")),)),
        },
    )

    # Act
    option = to_option_out(complete)

    # Assert
    assert option.pix.total_com_desconto == Decimal("9.50")
    assert [(item.quantidade, item.valor_parcela) for item in option.cartao_credito.parcelas] == [
        (1, Decimal("10.25"))
    ]

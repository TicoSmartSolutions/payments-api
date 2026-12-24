"""Simulation of the payment options of a search."""

from decimal import Decimal

import pytest
from app.config import PIX_DISCOUNT
from app.domain.methods import CardSimulation, PixSimulation
from app.errors import SearchNotFoundError
from app.services.simulation import SimulationFacade
from app.services.valid_search import ValidSearchLoader
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import PaymentForm, PaymentOption
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import OTHER_PROTOCOL, PROTOCOL, build_fine, build_ipva, build_search
from tests.support.config import set_config
from tests.support.fakes import FakeDebtsSearch


@pytest.fixture
def facade(search_loader: ValidSearchLoader, config: ConfigProxy) -> SimulationFacade:
    """The simulation use case."""

    return SimulationFacade(search_loader, config)


async def test_search_with_both_debts_offers_the_three_options(
    facade: SimulationFacade, fake_search: FakeDebtsSearch
) -> None:
    """Com IPVA e multa a consulta oferece pagar tudo, só o IPVA ou só as multas, nessa ordem."""
    # Arrange
    fake_search.register(build_search())

    # Act
    options = await facade.simulate(PROTOCOL)

    # Assert
    assert [(item.option, item.base_amount) for item in options] == [
        (PaymentOption.TOTAL, Decimal("2355.93")),
        (PaymentOption.SOMENTE_IPVA, Decimal("1800.00")),
        (PaymentOption.SOMENTE_MULTAS, Decimal("555.93")),
    ]


async def test_each_option_is_priced_in_pix_and_card(
    facade: SimulationFacade, fake_search: FakeDebtsSearch
) -> None:
    """Cada opção mostra o preço no PIX com desconto e as parcelas do cartão."""
    # Arrange
    fake_search.register(build_search())

    # Act
    total = (await facade.simulate(PROTOCOL))[0]

    # Assert
    pix = total.methods[PaymentForm.PIX]
    card = total.methods[PaymentForm.CARTAO_CREDITO]
    assert pix == PixSimulation(total_with_discount=Decimal("2238.13"))
    assert isinstance(card, CardSimulation)
    assert len(card.installments) == 12


@pytest.mark.parametrize(
    ("debts", "expected_options"),
    [
        ([build_ipva()], [PaymentOption.TOTAL, PaymentOption.SOMENTE_IPVA]),
        ([build_fine()], [PaymentOption.TOTAL, PaymentOption.SOMENTE_MULTAS]),
        ([], []),
    ],
)
async def test_option_without_debt_of_its_type_is_not_offered(
    facade: SimulationFacade,
    fake_search: FakeDebtsSearch,
    debts: list,  # type: ignore[type-arg]
    expected_options: list[PaymentOption],
) -> None:
    """Uma opção só aparece quando existe ao menos um débito do tipo que ela paga."""
    # Arrange
    fake_search.register(build_search(debts=debts))

    # Act
    options = await facade.simulate(PROTOCOL)

    # Assert
    assert [item.option for item in options] == expected_options


async def test_simulation_uses_the_configured_discount(
    facade: SimulationFacade,
    fake_search: FakeDebtsSearch,
    session_factory: SessionFactory,
    config: ConfigProxy,
) -> None:
    """Se o negócio muda o desconto do PIX para 10%, a simulação já mostra o novo valor."""
    # Arrange
    fake_search.register(build_search())
    await set_config(session_factory, config, PIX_DISCOUNT, Decimal("0.10"))

    # Act
    total = (await facade.simulate(PROTOCOL))[0]

    # Assert
    assert total.methods[PaymentForm.PIX] == PixSimulation(Decimal("2120.34"))


async def test_unknown_protocol_cannot_be_simulated(
    facade: SimulationFacade, fake_search: FakeDebtsSearch
) -> None:
    """Simular um protocolo que não existe informa que a consulta não foi encontrada."""
    # Arrange
    fake_search.register(build_search())

    # Act / Assert
    with pytest.raises(SearchNotFoundError):
        await facade.simulate(OTHER_PROTOCOL)

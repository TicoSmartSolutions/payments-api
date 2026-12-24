"""Reading an order and asking which gateway the card must use."""

import uuid
from typing import cast

import httpx
import pytest
from app.clients.checkout import CheckoutCallError, CheckoutClient
from app.domain.attempt_state import AttemptStatus
from app.errors import OrderNotFoundError, UpstreamUnavailableError
from app.services.get_order import CardGatewayFacade, GetOrderFacade
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.db import SessionFactory

from tests.support.fakes import FailingCheckout, FakeCheckout
from tests.support.seed import AttemptSeed, seed_order


async def test_order_comes_with_items_and_attempts_in_order(
    session_factory: SessionFactory,
) -> None:
    """O pedido vem com os débitos na ordem de pagamento e as tentativas da mais antiga para a mais nova."""
    # Arrange
    order_id = await seed_order(
        session_factory,
        attempts=[
            AttemptSeed(status=AttemptStatus.INDISPONIVEL),
            AttemptSeed(status=AttemptStatus.APROVADA),
        ],
        status=OrderStatus.EM_LIQUIDACAO,
    )

    # Act
    order = await GetOrderFacade(session_factory).get(order_id)

    # Assert
    assert [item.position for item in order.items] == [1, 2]
    assert [attempt.sequence for attempt in order.attempts] == [1, 2]
    assert order.attempts[-1].status is AttemptStatus.APROVADA


async def test_unknown_order_is_not_found(session_factory: SessionFactory) -> None:
    """Consultar um pedido que não existe informa que ele não foi encontrado."""
    # Arrange
    facade = GetOrderFacade(session_factory)

    # Act / Assert
    with pytest.raises(OrderNotFoundError):
        await facade.get(uuid.uuid4())


async def test_card_gateway_is_the_one_chosen_by_the_checkout(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """O gateway do cartão é o escolhido pelo checkout, que recebe a lista dos que já falharam."""
    # Arrange
    fake_checkout.on_gateway(fake_checkout.gateway_answer("gateway-b"))

    # Act
    gateway = await CardGatewayFacade(checkout_client).get(["gateway-a"])

    # Assert
    assert gateway == "gateway-b"
    assert fake_checkout.gateway_calls[0].params == (("exclude", "gateway-a"),)


@pytest.mark.parametrize(
    "failure", [httpx.Response(httpx.codes.BAD_GATEWAY), httpx.ReadTimeout("x")]
)
async def test_card_gateway_failure_becomes_service_unavailable(
    checkout_client: CheckoutClient,
    fake_checkout: FakeCheckout,
    failure: httpx.Response | Exception,
) -> None:
    """Se o checkout não responde, o cliente é avisado de que o serviço está indisponível."""
    # Arrange
    fake_checkout.on_gateway(failure, failure)

    # Act / Assert
    with pytest.raises(UpstreamUnavailableError):
        await CardGatewayFacade(checkout_client).get()


async def test_card_gateway_with_an_open_circuit_becomes_service_unavailable() -> None:
    """Com o circuito do checkout aberto, o cliente também é avisado de que o serviço está indisponível."""
    # Arrange
    failing = FailingCheckout(CheckoutCallError("circuit_open", outcome_known=True))
    facade = CardGatewayFacade(cast(CheckoutClient, failing))

    # Act / Assert
    with pytest.raises(UpstreamUnavailableError):
        await facade.get()

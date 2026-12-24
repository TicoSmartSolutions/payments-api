"""Read use cases of orders: ``GET /pedidos/{id}`` (RF-14) and the card gateway lookup (RF-12)."""

import uuid
from collections.abc import Sequence

from vehicle_debts_common.db import SessionFactory, session_scope

from app.clients.checkout import CheckoutCallError, CheckoutClient
from app.errors import OrderNotFoundError, UpstreamUnavailableError
from app.models import Order
from app.repository import OrderRepository


class GetOrderFacade:
    """Reads an order with its items and attempts."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Creates the facade.

        Args:
            session_factory: Factory of database sessions.
        """

        self._session_factory = session_factory

    async def get(self, order_id: uuid.UUID) -> Order:
        """Returns the order (readable after the session closes).

        Raises:
            OrderNotFoundError: If there is no such order (404).
        """

        async with session_scope(self._session_factory) as session:
            order = await OrderRepository(session).get_order(order_id)

        if order is None:
            raise OrderNotFoundError

        return order


class CardGatewayFacade:
    """Tells the app which gateway to tokenize the card on."""

    def __init__(self, checkout: CheckoutClient) -> None:
        """Creates the facade.

        Args:
            checkout: Client of ``checkout``.
        """

        self._checkout = checkout

    async def get(self, exclude: Sequence[str] = ()) -> str:
        """Returns the gateway chosen by the checkout.

        Args:
            exclude: Gateways that already failed in this payment.

        Raises:
            UpstreamUnavailableError: If the checkout is unavailable (502).
        """

        try:
            return await self._checkout.get_card_gateway(exclude)
        except CheckoutCallError as error:
            raise UpstreamUnavailableError from error

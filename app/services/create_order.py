"""Order creation use case: ``POST /pedidos`` (RF-12, RF-13, RN-9, RN-11, RN-12, RN-21).

Steps, each in its own short transaction (the checkout call is never inside one):

1. replay: the ``Idempotency-Key`` was already used -> resume that request instead of creating;
2. validate against the stored search (never trust amounts from the customer, RN-11), price the
   chosen option with the chosen method (RN-9) and store the order, its items, the first attempt,
   the delayed expiry event and the delayed reconcile event together;
3. charge through the checkout and apply the answer (an unknown outcome is resolved later by the
   reconciliation scheduled in step 2);
4. return the order as it is now.

The unique index of active debts (RN-12) decides concurrent orders for the same debt, so there is
no read-then-write check that a race could pass.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.debts import InternalDebt, InternalSearchResponse
from vehicle_debts_common.contracts.enums import (
    ItemStatus,
    OrderStatus,
    PaymentOption,
)
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.logging import log_context

from app.config import ORDER_EXPIRY_MINUTES
from app.domain.options import OPTION_REGISTRY, PaymentOptionStrategy
from app.domain.registry import StrategyRegistry
from app.errors import DebtInUseError, OptionNotAvailableError
from app.models import Order, OrderItem
from app.repository import DebtAlreadyInOrderError, DuplicateIdempotencyKeyError, OrderRepository
from app.services.attempt_factory import build_attempt, current_trace_id
from app.services.attempt_reconciliation import AttemptReconciliation
from app.services.get_order import GetOrderFacade
from app.services.idempotency import IdempotentCharges, StoredAttempt
from app.services.order_expiry import OrderExpiry
from app.services.payment_request import PaymentRequest, request_fingerprint
from app.services.pricing import PaymentPricer
from app.services.valid_search import ValidSearchLoader

logger = logging.getLogger(__name__)

CREATE_SCOPE = "create_order"
FIRST_ATTEMPT_SEQUENCE = 1


@dataclass(frozen=True, slots=True)
class CreateOrderCommand:
    """A customer request to create and pay an order.

    Attributes:
        idempotency_key: ``Idempotency-Key`` header.
        protocol_id: Protocol of the search.
        option: Chosen payment option.
        payment: How to pay.
    """

    idempotency_key: str
    protocol_id: str
    option: PaymentOption
    payment: PaymentRequest

    def fingerprint(self) -> str:
        """Returns the hash that identifies this request body."""

        return request_fingerprint(
            CREATE_SCOPE,
            protocol=self.protocol_id,
            option=self.option.value,
            payment=self.payment.fingerprint_parts(),
        )


class CreateOrderFacade:
    """Creates an order for the debts of a search and starts its payment."""

    def __init__(
        self,
        session_factory: SessionFactory,
        search_loader: ValidSearchLoader,
        charges: IdempotentCharges,
        expiry: OrderExpiry,
        reconciliation: AttemptReconciliation,
        reader: GetOrderFacade,
        pricer: PaymentPricer,
        config: ConfigProxy,
        clock: Clock,
        options: StrategyRegistry[PaymentOption, PaymentOptionStrategy] = OPTION_REGISTRY,
    ) -> None:
        """Creates the facade.

        Args:
            session_factory: Factory of database sessions.
            search_loader: Loads a valid search by protocol.
            charges: Idempotent replay and charge of attempts.
            expiry: Schedules the expiry of the order.
            reconciliation: Schedules the lookup that resolves the first attempt if it stays
                ``PENDENTE``.
            reader: Reloads the order to answer.
            pricer: Prices the option with the chosen payment method.
            config: Configuration (order expiry).
            clock: Real clock.
            options: Registry of payment options (replaceable in tests).
        """

        self._session_factory = session_factory
        self._search_loader = search_loader
        self._charges = charges
        self._expiry = expiry
        self._reconciliation = reconciliation
        self._reader = reader
        self._pricer = pricer
        self._config = config
        self._clock = clock
        self._options = options

    async def create(self, command: CreateOrderCommand) -> Order:
        """Creates the order (or resumes the one of the same key) and charges it.

        Returns:
            The order after the charge. A checkout that did not answer in time leaves it
            ``AGUARDANDO_PAGAMENTO`` with the attempt pending: send the same request again.

        Raises:
            SearchNotFoundError: Unknown protocol (404).
            SearchPendingError: Search still running (409).
            SearchFailedError: Search ended with an error (409).
            SearchExpiredError: Search older than its validity (409).
            OptionNotAvailableError: The option has no debts (422).
            InvalidPaymentError: Installments out of the allowed range (422).
            DebtInUseError: A debt is already in another active or paid order (409).
            IdempotencyKeyReusedError: The key was used with another request (422).
            UpstreamUnavailableError: ``debts-search-api`` is unavailable (502).
        """

        fingerprint = command.fingerprint()
        with log_context(protocol_id=command.protocol_id):
            stored = await self._charges.find(command.idempotency_key, fingerprint)
            if stored is None:
                stored = await self._place_order(command, fingerprint)

            await self._charges.charge_if_pending(stored, command.payment)

        return await self._reader.get(stored.order_id)

    async def _place_order(self, command: CreateOrderCommand, fingerprint: str) -> StoredAttempt:
        """Stores the order; a concurrent request with the same key resumes the stored one."""

        order = await self._build_order(command, fingerprint)
        try:
            await self._store(order)
        except DuplicateIdempotencyKeyError:
            return await self._stored_by_race(command, fingerprint)
        except DebtAlreadyInOrderError as error:
            try:
                return await self._stored_by_race(command, fingerprint)
            except LookupError:
                raise DebtInUseError(command.protocol_id) from error

        logger.info("order_created", extra={"order_id": str(order.id)})
        attempt = order.attempts[0]

        return StoredAttempt(
            order.id, order.protocol_id, attempt.id, attempt.status, attempt.amount
        )

    async def _stored_by_race(self, command: CreateOrderCommand, fingerprint: str) -> StoredAttempt:
        """Returns the attempt that a concurrent request with the same key stored.

        Raises:
            LookupError: If no attempt exists for the key.
        """

        stored = await self._charges.find(command.idempotency_key, fingerprint)
        if stored is None:
            raise LookupError(command.idempotency_key)

        return stored

    async def _store(self, order: Order) -> None:
        """Inserts the order and schedules its expiry and the reconciliation of its first attempt.

        Everything is written in one transaction, so an attempt never exists without the
        lookup that resolves it if the charge ends with an unknown outcome.
        """

        async with session_scope(self._session_factory) as session:
            await OrderRepository(session).add_order(order)
            await self._expiry.schedule(session, order.id, order.protocol_id, order.expires_at)
            await self._reconciliation.schedule(
                session, order.attempts[0].id, order.id, order.protocol_id
            )

    async def _build_order(self, command: CreateOrderCommand, fingerprint: str) -> Order:
        """Validates the request against the search and builds the order with its first attempt."""

        search = await self._search_loader.load(command.protocol_id)
        option = self._options.get(command.option)
        debts = option.select(search.debts)
        if not debts:
            raise OptionNotAvailableError(command.protocol_id)

        base_amount = option.base_amount(search.debts)
        total_amount = self._pricer.price(base_amount, command.payment, command.protocol_id)
        now = self._clock.now()
        expires_at = now + timedelta(minutes=self._config.get(ORDER_EXPIRY_MINUTES))
        order = Order(
            id=uuid.uuid4(),
            protocol_id=command.protocol_id,
            plate=search.placa,
            option=command.option,
            status=OrderStatus.AGUARDANDO_PAGAMENTO,
            base_amount=base_amount,
            total_amount=total_amount,
            provider_responded_at=search.provider_responded_at,
            expires_at=expires_at,
            trace_id=current_trace_id(),
            created_at=now,
            updated_at=now,
        )
        order.items = [
            _build_item(search, debt, position, now) for position, debt in enumerate(debts, 1)
        ]
        order.attempts = [
            build_attempt(
                order_id=order.id,
                sequence=FIRST_ATTEMPT_SEQUENCE,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
                payment=command.payment,
                amount=total_amount,
                now=now,
            )
        ]

        return order


def _build_item(
    search: InternalSearchResponse, debt: InternalDebt, position: int, now: datetime
) -> OrderItem:
    """Builds the item of a debt (settled one at a time in ``position`` order)."""

    return OrderItem(
        id=uuid.uuid4(),
        position=position,
        plate=search.placa,
        debt_type=debt.type,
        due_date=debt.due_date,
        original_amount=debt.original_amount,
        updated_amount=debt.updated_amount,
        fetcher=debt.fetcher,
        family=debt.family,
        holds_debt=True,
        status=ItemStatus.PENDENTE,
        created_at=now,
        updated_at=now,
    )

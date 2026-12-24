"""Persistence of orders, items, payment attempts and raw bill responses (ORM).

The repository never commits: the caller owns the transaction (``session_scope``) so state and
outbox events are written together (RNF-6). Uniqueness is decided by the database constraints and
translated into domain errors here.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.events import RawResponse
from vehicle_debts_common.db import insert_ignore_conflicts

from app.models import (
    ACTIVE_DEBT_INDEX_NAME,
    IDEMPOTENCY_KEY_CONSTRAINT_NAME,
    BillRawResponse,
    Order,
    OrderItem,
    PaymentAttempt,
)


class DebtAlreadyInOrderError(Exception):
    """Raised when a debt of the order is already in an active or paid order (RN-12)."""


class DuplicateIdempotencyKeyError(Exception):
    """Raised when an ``Idempotency-Key`` was already used by another attempt."""


class OrderRepository:
    """Reads and writes the aggregate of an order inside the caller's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        """Creates the repository.

        Args:
            session: Session whose transaction the caller controls.
        """

        self._session = session

    async def add_order(self, order: Order) -> None:
        """Inserts an order with its items (and attempts) and flushes.

        Raises:
            DebtAlreadyInOrderError: If any debt is held by another order (also under a race:
                the partial unique index decides).
            DuplicateIdempotencyKeyError: If an attempt reuses an ``Idempotency-Key``.
        """

        self._session.add(order)
        await self._flush_translating_conflicts()

    async def add_attempt(self, attempt: PaymentAttempt) -> None:
        """Inserts a payment attempt and flushes.

        Raises:
            DuplicateIdempotencyKeyError: If the ``Idempotency-Key`` was already used.
        """

        self._session.add(attempt)
        await self._flush_translating_conflicts()

    async def get_order(self, order_id: uuid.UUID, *, for_update: bool = False) -> Order | None:
        """Returns an order with its items and attempts, or ``None``.

        Args:
            order_id: Order id.
            for_update: Locks the order row (``FOR UPDATE``) to serialize status changes. The
                order and its collections are reloaded, so a copy read earlier in the same
                session (e.g. by ``find_order_by_gateway_payment``) cannot be stale.
        """

        statement = select(Order).where(Order.id == order_id)
        if for_update:
            statement = statement.with_for_update(of=Order).execution_options(
                populate_existing=True
            )

        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_item(self, item_id: uuid.UUID, *, for_update: bool = False) -> OrderItem | None:
        """Returns an item, or ``None``. With ``for_update`` the item row is locked."""

        statement = select(OrderItem).where(OrderItem.id == item_id)
        if for_update:
            statement = statement.with_for_update()

        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_attempt(self, attempt_id: uuid.UUID) -> PaymentAttempt | None:
        """Returns a payment attempt by its id (the checkout ``attempt_id``), or ``None``."""

        statement = select(PaymentAttempt).where(PaymentAttempt.id == attempt_id)

        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_attempt_by_idempotency_key(self, key: str) -> PaymentAttempt | None:
        """Returns the attempt created with an ``Idempotency-Key``, or ``None``."""

        statement = select(PaymentAttempt).where(PaymentAttempt.idempotency_key == key)

        return (await self._session.execute(statement)).scalar_one_or_none()

    async def find_order_by_gateway_payment(self, gateway_payment_id: str) -> Order | None:
        """Returns the order of a gateway payment id (webhook correlation), or ``None``."""

        statement = (
            select(Order)
            .join(PaymentAttempt, PaymentAttempt.order_id == Order.id)
            .where(PaymentAttempt.gateway_payment_id == gateway_payment_id)
        )

        return (await self._session.execute(statement)).scalars().first()

    async def reclaim_debts(self, order: Order) -> int:
        """Takes the debts of an expired order again (PIX paid after expiring, RN-13).

        Each item is taken in its own savepoint: if another order holds that debt, the unique
        index rejects only that item, its savepoint is rolled back and the other items (and the
        outer transaction) stay usable. A conflicting debt must not leave the others free
        (RN-12): the ones that could be taken stay blocked.

        Returns:
            How many items could not be taken because another order holds their debt (``0``
            means every debt is held again; otherwise the caller sends the order to
            ``PENDENCIA_MANUAL``).
        """

        conflicts = 0
        for item in list(order.items):
            if not await self._reclaim_item(item):
                conflicts += 1

        return conflicts

    async def _reclaim_item(self, item: OrderItem) -> bool:
        """Makes one item hold its debt; returns ``False`` if another order holds the debt."""

        try:
            async with self._session.begin_nested():
                item.holds_debt = True
                await self._session.flush()
        except IntegrityError as error:
            if not _violates(error, ACTIVE_DEBT_INDEX_NAME):
                raise

            # The savepoint rollback expired the item: reload its stored (released) state.
            await self._session.refresh(item)

            return False

        return True

    async def add_raw_responses(
        self, item: OrderItem, request_id: str, responses: Sequence[RawResponse]
    ) -> int:
        """Stores the raw bill responses of a request, ignoring the ones already stored.

        Returns:
            How many responses were inserted (redelivered ones are not counted).
        """

        inserted = 0
        for response in responses:
            values = {
                "item_id": item.id,
                "request_id": request_id,
                "fetcher": response.fetcher,
                "attempt": response.attempt,
                "received_at": response.received_at,
                "response": response.model_dump(mode="json"),
            }
            if await insert_ignore_conflicts(self._session, BillRawResponse.__table__, values):
                inserted += 1

        return inserted

    async def _flush_translating_conflicts(self) -> None:
        """Flushes in a savepoint and maps known unique violations to domain errors."""

        try:
            async with self._session.begin_nested():
                await self._session.flush()
        except IntegrityError as error:
            if _violates(error, ACTIVE_DEBT_INDEX_NAME):
                raise DebtAlreadyInOrderError from error
            if _violates(error, IDEMPOTENCY_KEY_CONSTRAINT_NAME):
                raise DuplicateIdempotencyKeyError from error

            raise


def _violates(error: IntegrityError, constraint_name: str) -> bool:
    """Returns whether the integrity error was caused by the named constraint or index."""

    driver_error = error.orig
    cause = getattr(driver_error, "__cause__", None)
    reported_name = getattr(cause, "constraint_name", None) or getattr(
        driver_error, "constraint_name", None
    )
    if reported_name is not None:
        return reported_name == constraint_name

    return constraint_name in str(driver_error)

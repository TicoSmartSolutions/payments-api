"""Applies ``settlement.completed`` to the item (RF-17, RN-16).

Like the bill answer, it is applied only for the **current** settlement attempt (``attempt``
equals the item's counter), with the item ``LIQUIDANDO`` and the order ``EM_LIQUIDACAO``.

* ``SETTLED``    -> ``LIQUIDADO`` with bank and receipt; the queue moves on;
* ``RESCHEDULE`` -> ``AGENDADO`` at ``retry_at`` (``MANUAL`` when attempts run out);
* ``MANUAL``     -> ``MANUAL`` with the reason of the worker; the queue moves on.

The settlement id is always the item id, so a repeated attempt can never pay twice, even when the
previous outcome was uncertain.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import (
    ItemStatus,
    OrderStatus,
    RetryStep,
    SettlementResult,
)
from vehicle_debts_common.contracts.events import SettlementCompletedData
from vehicle_debts_common.events_bus import StatusChanged

from app.commands.base import clear_retry
from app.commands.reschedule import ItemRescheduler
from app.domain.item_state import ItemStateMachine
from app.domain.reasons import ReasonCode
from app.models import IDENTIFIER_MAX_LENGTH, REASON_MAX_LENGTH, OrderItem
from app.services.item_context import ItemUpdate, LockedItem, fit_column, lock_item
from app.services.order_progress import OrderProgress

logger = logging.getLogger(__name__)


class SettlementResults:
    """Handler of the settlement answers."""

    def __init__(
        self, items: ItemStateMachine, rescheduler: ItemRescheduler, progress: OrderProgress
    ) -> None:
        """Creates the handler.

        Args:
            items: State machine of the item.
            rescheduler: Retry policy of the settlement step.
            progress: Queue of the items of the order (next item, order closing).
        """

        self._items = items
        self._rescheduler = rescheduler
        self._progress = progress

    async def apply(self, session: AsyncSession, data: SettlementCompletedData) -> ItemUpdate:
        """Applies one answer inside the consumer's transaction.

        Returns:
            The status changes to publish after the commit.
        """

        locked = await lock_item(session, data.item_id)
        if locked is None:
            logger.warning("settlement_result_for_unknown_item", extra={"attempt": data.attempt})
            return ItemUpdate()

        if not _is_current_attempt(locked, data):
            # A SETTLED answer that is dropped means money moved without the item knowing: say it.
            level = logging.WARNING if data.result is SettlementResult.SETTLED else logging.INFO
            logger.log(
                level,
                "settlement_result_ignored",
                extra={
                    "result": data.result.value,
                    "attempt": data.attempt,
                    "item_status": locked.item.status.value,
                    "order_status": locked.order.status.value,
                },
            )
            return ItemUpdate(locked.order.protocol_id)

        events = await self._apply_current(session, locked, data)

        return ItemUpdate(locked.order.protocol_id, events)

    async def _apply_current(
        self, session: AsyncSession, locked: LockedItem, data: SettlementCompletedData
    ) -> list[StatusChanged]:
        """Applies the answer of the current attempt by its result."""

        order, item = locked.order, locked.item
        if data.result is SettlementResult.RESCHEDULE:
            events = await self._rescheduler.reschedule(
                session,
                order,
                item,
                RetryStep.SETTLEMENT,
                fit_column(data.reason, REASON_MAX_LENGTH) or ReasonCode.SETTLEMENT_RESCHEDULED,
                data.retry_at,
            )
            # Attempts exhausted leaves the item final, so the queue must move on.
            events.extend(await self._progress.advance(session, order))

            return events

        events = self._finish(item, data)
        events.extend(await self._progress.advance(session, order))

        return events

    def _finish(self, item: OrderItem, data: SettlementCompletedData) -> list[StatusChanged]:
        """Makes the item final: ``LIQUIDADO`` (bank paid) or ``MANUAL`` (reason of the worker)."""

        clear_retry(item)
        item.bank = fit_column(data.bank, IDENTIFIER_MAX_LENGTH)
        if data.result is SettlementResult.SETTLED:
            item.receipt = fit_column(data.receipt, REASON_MAX_LENGTH)

            return [self._items.transition(item, ItemStatus.LIQUIDADO)]

        reason = fit_column(data.reason, REASON_MAX_LENGTH)

        return [self._items.transition(item, ItemStatus.MANUAL, reason)]


def _is_current_attempt(locked: LockedItem, data: SettlementCompletedData) -> bool:
    """Returns whether the answer fits the item's current settlement attempt and states."""

    return (
        locked.order.status is OrderStatus.EM_LIQUIDACAO
        and locked.item.status is ItemStatus.LIQUIDANDO
        and locked.item.settlement_attempts == data.attempt
    )

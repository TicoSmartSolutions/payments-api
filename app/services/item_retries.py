"""Applies ``payments.item.retry`` (scheduled by the reschedule policy) to the item (RF-17).

The message runs the command of its step again, but only when it is still the one the item waits
for: the order is ``EM_LIQUIDACAO``, the item is ``AGENDADO`` for the same step and ``attempt``
equals the item's counter of that step. A duplicate or an old message finds the item already
moved on and is ignored, so a retry never starts a second step of the same item.
"""

import logging
from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus, RetryStep
from vehicle_debts_common.contracts.events import ItemRetryData

from app.commands.base import ItemCommand, attempts_of
from app.services.item_context import ItemUpdate, LockedItem, lock_item

logger = logging.getLogger(__name__)


class ItemRetries:
    """Handler of the scheduled retries."""

    def __init__(self, commands: Mapping[RetryStep, ItemCommand]) -> None:
        """Creates the handler.

        Args:
            commands: The command to run again, by retry step.
        """

        self._commands = commands

    async def apply(self, session: AsyncSession, data: ItemRetryData) -> ItemUpdate:
        """Runs the step again inside the consumer's transaction.

        Returns:
            The status changes to publish after the commit.
        """

        locked = await lock_item(session, data.item_id)
        if locked is None:
            logger.warning("item_retry_for_unknown_item", extra={"step": data.step.value})
            return ItemUpdate()

        command = self._commands[data.step]
        if not _is_awaited(locked, data) or not command.is_runnable(locked.item):
            logger.info(
                "item_retry_ignored",
                extra={
                    "step": data.step.value,
                    "attempt": data.attempt,
                    "item_status": locked.item.status.value,
                    "order_status": locked.order.status.value,
                },
            )
            return ItemUpdate(locked.order.protocol_id)

        events = await command.execute(session, locked.order, locked.item)

        return ItemUpdate(locked.order.protocol_id, events)


def _is_awaited(locked: LockedItem, data: ItemRetryData) -> bool:
    """Returns whether the item is waiting for exactly this retry."""

    item = locked.item

    return (
        locked.order.status is OrderStatus.EM_LIQUIDACAO
        and item.status is ItemStatus.AGENDADO
        and item.retry_step is data.step
        and attempts_of(item, data.step) == data.attempt
    )

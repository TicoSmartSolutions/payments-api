"""Contract of an item command and the attempt counters it shares with the retry policy."""

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import RetryStep
from vehicle_debts_common.events_bus import StatusChanged

from app.models import Order, OrderItem


class ItemCommand(Protocol):
    """A step of an item that runs now or after a reschedule."""

    @property
    def step(self) -> RetryStep:
        """The retry step this command performs."""

    def is_runnable(self, item: OrderItem) -> bool:
        """Returns whether the item is in a status this command can start from."""

    async def execute(
        self, session: AsyncSession, order: Order, item: OrderItem
    ) -> list[StatusChanged]:
        """Runs the step inside the caller's transaction (never commits).

        The order is locked and ``EM_LIQUIDACAO``; the caller checked ``is_runnable``.

        Returns:
            The status changes to publish after the commit.
        """


def attempts_of(item: OrderItem, step: RetryStep) -> int:
    """Returns how many times the step has been started for the item."""

    if step is RetryStep.BILL:
        return item.bill_attempts

    return item.settlement_attempts


def clear_retry(item: OrderItem) -> None:
    """Forgets the schedule of a retry (the item left ``AGENDADO``)."""

    item.retry_step = None
    item.retry_at = None

"""Retry policy of an item step: schedule the next attempt, or give up with ``MANUAL`` (RN-16)."""

from datetime import datetime, timedelta
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.contracts.events import PAYMENTS_ITEM_RETRY, ItemRetryData
from vehicle_debts_common.events_bus import StatusChanged
from vehicle_debts_common.messaging.ports import Envelope
from vehicle_debts_common.outbox import OutboxWriter

from app.commands.base import attempts_of, clear_retry
from app.config import RETRY_DELAYS_SECONDS, RETRY_MAX_ATTEMPTS
from app.domain.item_state import ItemStateMachine
from app.domain.reasons import KEPT_WHEN_ATTEMPTS_EXHAUSTED, ReasonCode
from app.models import Order, OrderItem

EXHAUSTED_REASONS: Final = {
    RetryStep.BILL: ReasonCode.BILL_ATTEMPTS_EXHAUSTED,
    RetryStep.SETTLEMENT: ReasonCode.SETTLEMENT_ATTEMPTS_EXHAUSTED,
}
"""Why an item went to ``MANUAL`` when its attempts ran out, by step."""


class ItemRescheduler:
    """Reschedules a failed step through the outbox, or sends the item to ``MANUAL``.

    The item goes to ``AGENDADO`` (which holds the queue of the order) and a
    ``payments.item.retry`` message is written to the outbox with ``deliver_at``, in the same
    transaction. The money was already received, so running out of attempts never undoes the
    payment: the item waits in ``MANUAL`` with the reason for a person to resolve (RN-16).
    """

    def __init__(
        self,
        writer: OutboxWriter,
        items: ItemStateMachine,
        config: ConfigProxy,
        clock: Clock,
    ) -> None:
        """Creates the rescheduler.

        Args:
            writer: Outbox writer (the retry is a delayed event).
            items: State machine of the item.
            config: Configuration with the maximum attempts and the waits between them.
            clock: Real clock (the waits are counted from the real instant).
        """

        self._writer = writer
        self._items = items
        self._config = config
        self._clock = clock

    async def reschedule(
        self,
        session: AsyncSession,
        order: Order,
        item: OrderItem,
        step: RetryStep,
        reason: str,
        retry_at: datetime | None = None,
    ) -> list[StatusChanged]:
        """Schedules the next attempt of a step that just failed, or gives up.

        Args:
            session: Session of the transaction (the caller commits).
            order: The locked order that owns the item.
            item: The item in ``GERANDO_BOLETO`` or ``LIQUIDANDO``.
            step: The step that failed.
            reason: Why it must be retried (stored while the item is ``AGENDADO``).
            retry_at: When to retry, if the answer said (e.g. the bank opening time); otherwise
                the configured wait for the attempt.

        Returns:
            The status changes to publish after the commit.
        """

        attempts = attempts_of(item, step)
        if attempts >= self._config.get(RETRY_MAX_ATTEMPTS):
            return [self._give_up(item, step, reason)]

        deliver_at = self._deliver_at(attempts, retry_at)
        event = self._items.transition(item, ItemStatus.AGENDADO, reason)
        item.retry_step = step
        item.retry_at = deliver_at

        data = ItemRetryData(item_id=str(item.id), step=step, attempt=attempts)
        envelope = Envelope.create(
            PAYMENTS_ITEM_RETRY, data.to_data(), occurred_at=self._clock.now()
        )
        await self._writer.add(
            session,
            PAYMENTS_ITEM_RETRY,
            envelope,
            routing_key=order.protocol_id,
            deliver_at=deliver_at,
        )

        return [event]

    def _give_up(self, item: OrderItem, step: RetryStep, reason: str) -> StatusChanged:
        """Sends the item to ``MANUAL`` because its attempts are exhausted."""

        clear_retry(item)
        final_reason = reason if reason in KEPT_WHEN_ATTEMPTS_EXHAUSTED else EXHAUSTED_REASONS[step]

        return self._items.transition(item, ItemStatus.MANUAL, final_reason)

    def _deliver_at(self, attempts: int, retry_at: datetime | None) -> datetime:
        """Returns when to retry: the instant the answer gave (never in the past) or the wait."""

        now = self._clock.now()
        if retry_at is not None:
            return max(retry_at, now)

        delays = self._config.get(RETRY_DELAYS_SECONDS)
        wait_seconds = delays[min(attempts, len(delays)) - 1]

        return now + timedelta(seconds=wait_seconds)

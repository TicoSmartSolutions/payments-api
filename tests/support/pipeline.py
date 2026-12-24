"""The messaging path in memory: outbox rows -> in-memory bus -> consumers.

``wire_consumers`` subscribes every consumer of the order flow to its queue, and ``Pipeline``
moves what the services wrote in the outbox through the bus (as the real relay and broker do),
delivering the delayed messages whose time came. Use it for flows that cross messages.
"""

from dataclasses import dataclass
from datetime import datetime

from app.consumers.attempt_reconcile import CONSUMER_NAME as ATTEMPT_RECONCILE_QUEUE
from app.consumers.bills import CONSUMER_NAME as BILLS_QUEUE
from app.consumers.order_expiry import CONSUMER_NAME as ORDER_EXPIRY_QUEUE
from app.consumers.payment_status import CONSUMER_NAME as PAYMENT_STATUS_QUEUE
from app.consumers.settlement import CONSUMER_NAME as SETTLEMENT_QUEUE
from app.models import outbox_table
from app.wiring import OrderFlow
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.outbox import OutboxPublisher

ITEM_RETRY_QUEUE = "payments-api.payments.item.retry"


async def wire_consumers(bus: InMemoryMessageBus, flow: OrderFlow) -> None:
    """Subscribes every consumer of the flow to its queue on the in-memory bus."""

    await bus.subscribe(PAYMENT_STATUS_QUEUE, flow.payment_status_consumer.handle)
    await bus.subscribe(ORDER_EXPIRY_QUEUE, flow.order_expiry_consumer.handle)
    await bus.subscribe(ATTEMPT_RECONCILE_QUEUE, flow.attempt_reconcile_consumer.handle)
    await bus.subscribe(BILLS_QUEUE, flow.bills_consumer.handle)
    await bus.subscribe(SETTLEMENT_QUEUE, flow.settlement_consumer.handle)
    await bus.subscribe(ITEM_RETRY_QUEUE, flow.item_retry_consumer.handle)


@dataclass(frozen=True, slots=True)
class Pipeline:
    """Publishes the outbox to the bus and delivers the messages that are due."""

    bus: InMemoryMessageBus
    publisher: OutboxPublisher

    async def drain(self, now: datetime) -> int:
        """Publishes the pending outbox rows and delivers the due messages at ``now``.

        Returns:
            How many scheduled (delayed) messages were delivered.
        """

        await self.publisher.publish_pending()

        return await self.bus.deliver_due(now)


def build_pipeline(
    session_factory: SessionFactory, bus: InMemoryMessageBus, clock: Clock
) -> Pipeline:
    """Builds the relay between the outbox and the bus (the bus is also the scheduler)."""

    return Pipeline(bus, OutboxPublisher(session_factory, outbox_table, bus, clock, scheduler=bus))

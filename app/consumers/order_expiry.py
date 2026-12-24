"""Applies ``payments.order.expiry`` (scheduled by the order creation) to the order (RN-13)."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.events import OrderExpiryData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.events_bus import DomainEventPublisher, StatusChanged
from vehicle_debts_common.inbox import Inbox
from vehicle_debts_common.messaging.ports import Envelope

from app.observers import publish_status_changes
from app.services.order_expiry import OrderExpiry

CONSUMER_NAME = "payments-api.payments.order.expiry"


class OrderExpiryConsumer:
    """Consumer of ``payments-api.payments.order.expiry``."""

    def __init__(
        self,
        session_factory: SessionFactory,
        inbox: Inbox,
        expiry: OrderExpiry,
        publisher: DomainEventPublisher,
    ) -> None:
        """Creates the consumer.

        Args:
            session_factory: Factory of database sessions.
            inbox: Records processed events (idempotent consumer).
            expiry: Applies the expiry to the order.
            publisher: Publisher of the in-memory status change events (after the commit).
        """

        self._session_factory = session_factory
        self._inbox = inbox
        self._expiry = expiry
        self._publisher = publisher

    async def handle(self, envelope: Envelope) -> None:
        """Processes one event once."""

        data = OrderExpiryData.model_validate(envelope.data)
        events: list[StatusChanged] = []

        async def effect(session: AsyncSession) -> None:
            events.extend(await self._expiry.expire(session, uuid.UUID(data.order_id)))

        processed = await self._inbox.process(
            self._session_factory, CONSUMER_NAME, envelope, effect
        )
        if processed:
            publish_status_changes(self._publisher, events)

"""Locks the order of an item and hands both to the handlers of the item messages (RN-14)."""

import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.events_bus import StatusChanged

from app.models import Order, OrderItem
from app.repository import OrderRepository


@dataclass(frozen=True, slots=True)
class LockedItem:
    """An item with its order, locked (``FOR UPDATE``) until the transaction ends.

    Locking the order, not only the item, is what keeps two items of the same order from being
    in progress at once: every change of an item of the order is serialized by the order row.
    """

    order: Order
    item: OrderItem


@dataclass(frozen=True, slots=True)
class ItemUpdate:
    """What a handler of an item message did, to publish after the commit.

    Attributes:
        protocol_id: Protocol of the order, for the log context; ``None`` when nothing matched.
        events: Status changes made by the handler (empty when the message was ignored).
    """

    protocol_id: str | None = None
    events: list[StatusChanged] = field(default_factory=list)


def fit_column(text: str | None, max_length: int) -> str | None:
    """Cuts a text received from another service to the size of its column.

    A long value must not make the save fail: the message would be redelivered until the DLQ.
    """

    if text is None:
        return None

    return text[:max_length]


async def lock_item(session: AsyncSession, raw_item_id: str) -> LockedItem | None:
    """Loads an item and locks its order, with both reloaded from the database.

    Args:
        session: Session of the handler's transaction.
        raw_item_id: ``item_id`` of the message (text, so a malformed id does not crash).

    Returns:
        The locked item and order, or ``None`` when the id is malformed or matches no item.
    """

    try:
        item_id = uuid.UUID(raw_item_id)
    except ValueError:
        return None

    repository = OrderRepository(session)
    found = await repository.get_item(item_id)
    if found is None:
        return None

    order = await repository.get_order(found.order_id, for_update=True)
    if order is None:
        return None

    item = next((candidate for candidate in order.items if candidate.id == item_id), None)
    if item is None:
        return None

    return LockedItem(order=order, item=item)

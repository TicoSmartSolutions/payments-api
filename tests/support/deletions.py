"""Corridas com exclusão: o registro some do banco entre duas leituras da mesma operação.

Reproduz de forma determinística o caso em que outra transação apaga o pedido (ou o débito) logo
depois que a operação o encontrou: o método do repositório roda de verdade e, em seguida, o
registro é apagado do banco por outra sessão.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from app.models import Order, OrderItem
from app.repository import OrderRepository
from sqlalchemy import delete
from vehicle_debts_common.db import SessionFactory, session_scope

type Deletion = Callable[[], Awaitable[None]]


def order_deletion(session_factory: SessionFactory, order_id: uuid.UUID) -> Deletion:
    """The deletion of an order (its items and attempts go with it)."""

    async def run() -> None:
        async with session_scope(session_factory) as session:
            await session.execute(delete(Order).where(Order.id == order_id))

    return run


def item_deletion(session_factory: SessionFactory, item_id: uuid.UUID) -> Deletion:
    """The deletion of one item of an order."""

    async def run() -> None:
        async with session_scope(session_factory) as session:
            await session.execute(delete(OrderItem).where(OrderItem.id == item_id))

    return run


def delete_after(monkeypatch: pytest.MonkeyPatch, method_name: str, deletion: Deletion) -> None:
    """Runs the repository method for real and then the deletion, once, on its first call."""

    original = getattr(OrderRepository, method_name)
    pending = [deletion]

    async def wrapper(self: OrderRepository, *args: Any, **kwargs: Any) -> Any:
        result = await original(self, *args, **kwargs)
        if pending:
            await pending.pop()()

        return result

    monkeypatch.setattr(OrderRepository, method_name, wrapper)

"""Fila de débitos do pedido: um débito por vez, e o pedido fecha quando todos terminam."""

import uuid

import pytest
from app.domain.reasons import ReasonCode
from app.models import Order, OrderItem
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import StatusChanged

from tests.support.database import load_order, outbox_rows
from tests.support.item_parts import ItemParts
from tests.support.settlement import run_in_order, seed_settling_order

BILLS_REQUESTED = "bills.requested"
IN_PROGRESS = [
    ItemStatus.GERANDO_BOLETO,
    ItemStatus.PRONTO,
    ItemStatus.LIQUIDANDO,
    ItemStatus.AGENDADO,
]


async def _advance(
    session_factory: SessionFactory, item_parts: ItemParts, order_id: uuid.UUID
) -> list[StatusChanged]:
    async def action(session: AsyncSession, order: Order) -> list[StatusChanged]:
        return await item_parts.progress.advance(session, order)

    return await run_in_order(session_factory, order_id, action)


async def test_paid_order_starts_its_first_item(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Quando o pedido é pago, o primeiro débito (o de vencimento mais antigo) começa a gerar o boleto."""
    # Arrange
    order_id = await seed_settling_order(session_factory)

    # Act
    events = await _advance(session_factory, item_parts, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert [item.status for item in order.items] == [ItemStatus.GERANDO_BOLETO, ItemStatus.PENDENTE]
    assert [(event.entity, event.to_status) for event in events] == [
        ("ITEM", ItemStatus.GERANDO_BOLETO)
    ]
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 1


async def test_notice_of_a_paid_order_starts_the_first_item_only_once(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Se o aviso de pedido pago se repete, nenhum segundo débito começa."""
    # Arrange
    order_id = await seed_settling_order(session_factory)

    async def notify(session: AsyncSession, order: Order) -> list[StatusChanged]:
        return await item_parts.progress.on_order_paid(session, order)

    await run_in_order(session_factory, order_id, notify)

    # Act
    repeated = await run_in_order(session_factory, order_id, notify)

    # Assert
    order = await load_order(session_factory, order_id)
    assert repeated == []
    assert [item.status for item in order.items] == [ItemStatus.GERANDO_BOLETO, ItemStatus.PENDENTE]
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 1


@pytest.mark.parametrize("status", IN_PROGRESS)
async def test_next_item_waits_while_another_item_is_in_progress(
    item_parts: ItemParts, session_factory: SessionFactory, status: ItemStatus
) -> None:
    """Enquanto um débito está em andamento (gerando boleto, pronto, liquidando ou agendado), o próximo não começa."""
    # Arrange
    order_id = await seed_settling_order(session_factory, (status, ItemStatus.PENDENTE))

    # Act
    events = await _advance(session_factory, item_parts, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert events == []
    assert [item.status for item in order.items] == [status, ItemStatus.PENDENTE]
    assert await outbox_rows(session_factory, BILLS_REQUESTED) == []


@pytest.mark.parametrize("final", [ItemStatus.LIQUIDADO, ItemStatus.MANUAL])
async def test_next_item_starts_when_the_previous_one_is_final(
    item_parts: ItemParts, session_factory: SessionFactory, final: ItemStatus
) -> None:
    """Quando o débito anterior termina, liquidado ou em análise manual, o próximo débito começa."""
    # Arrange
    order_id = await seed_settling_order(session_factory, (final, ItemStatus.PENDENTE))

    # Act
    await _advance(session_factory, item_parts, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert [item.status for item in order.items] == [final, ItemStatus.GERANDO_BOLETO]


@pytest.mark.parametrize(
    "status", [OrderStatus.AGUARDANDO_PAGAMENTO, OrderStatus.EXPIRADO, OrderStatus.LIQUIDADO]
)
async def test_order_that_is_not_being_settled_does_not_start_any_item(
    item_parts: ItemParts, session_factory: SessionFactory, status: OrderStatus
) -> None:
    """Um pedido que não está em liquidação não inicia nenhum débito."""
    # Arrange
    order_id = await seed_settling_order(session_factory, order_status=status)

    # Act
    events = await _advance(session_factory, item_parts, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert events == []
    assert order.status is status
    assert [item.status for item in order.items] == [ItemStatus.PENDENTE, ItemStatus.PENDENTE]


async def test_order_closes_as_settled_when_every_item_is_settled(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Quando todos os débitos estão liquidados, o pedido fica liquidado."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory, (ItemStatus.LIQUIDADO, ItemStatus.LIQUIDADO)
    )

    # Act
    events = await _advance(session_factory, item_parts, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.LIQUIDADO
    assert order.status_reason is None
    assert [(event.entity, event.to_status) for event in events] == [
        ("ORDER", OrderStatus.LIQUIDADO)
    ]


async def test_order_closes_with_a_pending_review_when_an_item_is_manual(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Quando todos os débitos terminam e ao menos um precisa de análise manual, o pedido mostra a pendência."""
    # Arrange
    order_id = await seed_settling_order(session_factory, (ItemStatus.LIQUIDADO, ItemStatus.MANUAL))

    # Act
    await _advance(session_factory, item_parts, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.PENDENCIA_MANUAL
    assert order.status_reason == ReasonCode.ITEMS_NEED_REVIEW


async def test_order_without_items_is_left_as_it_is(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Um pedido sem nenhum débito não é fechado por engano."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    async with session_scope(session_factory) as session:
        await session.execute(delete(OrderItem).where(OrderItem.order_id == order_id))

    # Act
    events = await _advance(session_factory, item_parts, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert events == []
    assert order.status is OrderStatus.EM_LIQUIDACAO

"""Confirmation of a payment: moves the order, even when the payment arrives after it expired."""

import logging
import uuid
from datetime import timedelta

import pytest
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from app.models import Order
from app.repository import OrderRepository
from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import StatusChanged

from tests.support.builders import FINE_UPDATED, NOW, build_fine, build_ipva
from tests.support.components import Components
from tests.support.database import load_order
from tests.support.seed import AttemptSeed, seed_order

LATER = NOW + timedelta(hours=1)
PAID_ATTEMPT = AttemptSeed(status=AttemptStatus.APROVADA)
EXPIRED_PIX = AttemptSeed(status=AttemptStatus.EXPIRADA)


class _RecordingObserver:
    """An observer of the paid order that records what it saw."""

    def __init__(self) -> None:
        self.seen: list[tuple[OrderStatus, str | None]] = []

    async def on_order_paid(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        self.seen.append((order.status, order.status_reason))

        return []


async def _confirm(
    components: Components, session_factory: SessionFactory, order_id: uuid.UUID
) -> list[StatusChanged]:
    async with session_scope(session_factory) as session:
        order = await OrderRepository(session).get_order(order_id, for_update=True)
        assert order is not None

        return await components.confirmation.confirm(session, order)


async def test_payment_of_a_waiting_order_starts_the_settlement(
    components: Components, session_factory: SessionFactory
) -> None:
    """Pagamento confirmado de um pedido aguardando coloca o pedido em liquidação e registra a data do pagamento."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[PAID_ATTEMPT])
    observer = _RecordingObserver()
    components.notifier.subscribe(observer)

    # Act
    events = await _confirm(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.status_reason is None
    assert order.paid_at == NOW
    assert [event.to_status for event in events] == [OrderStatus.EM_LIQUIDACAO.value]
    assert observer.seen == [(OrderStatus.EM_LIQUIDACAO, None)]


async def test_payment_date_is_recorded_only_once(
    components: Components, session_factory: SessionFactory
) -> None:
    """A data do pagamento é a da primeira confirmação, mesmo que o pedido seja confirmado de novo depois."""
    # Arrange
    order_id = await seed_order(
        session_factory, status=OrderStatus.EXPIRADO, attempts=[EXPIRED_PIX], paid_at=LATER
    )

    # Act
    await _confirm(components, session_factory, order_id)

    # Assert
    assert (await load_order(session_factory, order_id)).paid_at == LATER


async def test_pix_paid_after_expiry_takes_the_debts_again_and_settles(
    components: Components, session_factory: SessionFactory
) -> None:
    """PIX pago depois de expirar não é ignorado: os débitos voltam ao pedido e a liquidação começa."""
    # Arrange
    order_id = await seed_order(
        session_factory, status=OrderStatus.EXPIRADO, attempts=[EXPIRED_PIX]
    )

    # Act
    await _confirm(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.status_reason == ReasonCode.PAID_AFTER_EXPIRY
    assert order.paid_at == NOW
    assert all(item.holds_debt for item in order.items)


async def test_pix_paid_after_expiry_with_one_debt_in_another_order_needs_manual_review(
    components: Components, session_factory: SessionFactory
) -> None:
    """Se um dos débitos já está em outro pedido, só ele fica solto e o caso vai para análise da equipe."""
    # Arrange
    other = await seed_order(
        session_factory,
        protocol="PROTO-OTHER",
        debts=[build_fine()],
        base_amount=FINE_UPDATED,
        attempts=[AttemptSeed.pix_waiting()],
    )
    order_id = await seed_order(
        session_factory, status=OrderStatus.EXPIRADO, attempts=[EXPIRED_PIX]
    )

    # Act
    events = await _confirm(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    holding = {item.debt_type.value: item.holds_debt for item in order.items}
    assert order.status is OrderStatus.PENDENCIA_MANUAL
    assert order.status_reason == ReasonCode.DEBT_IN_ANOTHER_ORDER
    assert order.paid_at == NOW
    assert holding == {"IPVA": True, "MULTA": False}
    assert [event.to_status for event in events] == [OrderStatus.PENDENCIA_MANUAL.value]
    assert (await load_order(session_factory, other)).status is OrderStatus.AGUARDANDO_PAGAMENTO


async def test_pix_paid_after_expiry_with_every_debt_taken_releases_all_of_them(
    components: Components, session_factory: SessionFactory
) -> None:
    """Se todos os débitos já estão em outros pedidos, nenhum fica preso ao pedido que expirou."""
    # Arrange
    await seed_order(
        session_factory,
        protocol="PROTO-OTHER",
        attempts=[AttemptSeed.pix_waiting()],
    )
    order_id = await seed_order(
        session_factory, status=OrderStatus.EXPIRADO, attempts=[EXPIRED_PIX]
    )

    # Act
    await _confirm(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.PENDENCIA_MANUAL
    assert not any(item.holds_debt for item in order.items)


@pytest.mark.parametrize(
    "status", [OrderStatus.EM_LIQUIDACAO, OrderStatus.RECUSADO, OrderStatus.PENDENCIA_MANUAL]
)
async def test_confirmation_of_an_order_in_another_status_changes_nothing(
    components: Components,
    session_factory: SessionFactory,
    status: OrderStatus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Uma confirmação repetida de um pedido que já passou dessa etapa não muda nada."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id = await seed_order(
        session_factory, status=status, attempts=[PAID_ATTEMPT], debts=[build_ipva()]
    )
    observer = _RecordingObserver()
    components.notifier.subscribe(observer)

    # Act
    events = await _confirm(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert events == []
    assert order.status is status
    assert order.paid_at is None
    assert observer.seen == []
    assert "payment_confirmation_ignored" in [record.message for record in caplog.records]

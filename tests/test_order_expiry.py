"""Expiry of unpaid orders: after 30 minutes, unless a charge may still be in progress."""

import logging
import uuid
from datetime import timedelta

import pytest
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import StatusChanged

from tests.support.builders import NOW, PROTOCOL
from tests.support.clock import ControllableNow
from tests.support.components import Components
from tests.support.database import load_order, outbox_rows
from tests.support.seed import AttemptSeed, seed_order

EXPIRY_EXCHANGE = "payments.order.expiry"
VALIDITY = timedelta(minutes=30)
RECHECK_DELAY = timedelta(seconds=60)


async def _expire(
    components: Components, session_factory: SessionFactory, order_id: uuid.UUID
) -> list[StatusChanged]:
    async with session_scope(session_factory) as session:
        return await components.expiry.expire(session, order_id)


async def test_unpaid_order_expires_and_frees_its_debts(
    components: Components, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Passados os 30 minutos sem pagamento, o pedido expira, com o motivo, e libera os débitos."""
    # Arrange
    order_id = await seed_order(
        session_factory, attempts=[AttemptSeed(status=AttemptStatus.INDISPONIVEL)]
    )
    now.advance(minutes=30)

    # Act
    events = await _expire(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EXPIRADO
    assert order.status_reason == ReasonCode.ORDER_EXPIRED
    assert not any(item.holds_debt for item in order.items)
    assert [event.to_status for event in events] == [OrderStatus.EXPIRADO.value]


async def test_waiting_pix_expires_together_with_the_order(
    components: Components, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Ao expirar o pedido, o PIX que ninguém pagou também é marcado como expirado."""
    # Arrange
    order_id = await seed_order(
        session_factory,
        attempts=[AttemptSeed(status=AttemptStatus.INDISPONIVEL), AttemptSeed.pix_waiting()],
    )
    now.advance(minutes=31)

    # Act
    events = await _expire(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert [attempt.status for attempt in order.attempts] == [
        AttemptStatus.INDISPONIVEL,
        AttemptStatus.EXPIRADA,
    ]
    assert order.attempts[1].status_reason == ReasonCode.ORDER_EXPIRED
    assert len(events) == 2


async def test_order_is_not_expired_before_its_time_and_the_expiry_is_scheduled_again(
    components: Components, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Se o aviso de expiração chega antes da hora, o pedido continua valendo e o aviso é reagendado."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[AttemptSeed.pix_waiting()])
    now.advance(minutes=29)

    # Act
    events = await _expire(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    rows = await outbox_rows(session_factory, EXPIRY_EXCHANGE)
    assert events == []
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert [(row["routing_key"], row["deliver_at"]) for row in rows] == [(PROTOCOL, NOW + VALIDITY)]


async def test_order_with_a_charge_without_answer_is_not_expired_yet(
    components: Components,
    session_factory: SessionFactory,
    now: ControllableNow,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Se uma cobrança ainda está sem resposta, o pedido não expira e a expiração é verificada de novo em 1 minuto."""
    # Arrange
    caplog.set_level(logging.WARNING)
    order_id = await seed_order(
        session_factory,
        attempts=[AttemptSeed.pix_waiting(), AttemptSeed(status=AttemptStatus.PENDENTE)],
    )
    now.advance(minutes=45)

    # Act
    events = await _expire(components, session_factory, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    rows = await outbox_rows(session_factory, EXPIRY_EXCHANGE)
    assert events == []
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert all(item.holds_debt for item in order.items)
    assert [row["deliver_at"] for row in rows] == [now.value + RECHECK_DELAY]
    assert "order_expiry_postponed" in [record.message for record in caplog.records]


@pytest.mark.parametrize(
    "status",
    [
        OrderStatus.EM_LIQUIDACAO,
        OrderStatus.RECUSADO,
        OrderStatus.EXPIRADO,
        OrderStatus.PENDENCIA_MANUAL,
    ],
)
async def test_expiry_of_an_order_that_already_left_the_waiting_state_changes_nothing(
    components: Components,
    session_factory: SessionFactory,
    now: ControllableNow,
    status: OrderStatus,
) -> None:
    """O aviso de expiração de um pedido que já foi pago, recusado ou expirado não muda nada."""
    # Arrange
    order_id = await seed_order(
        session_factory, status=status, attempts=[AttemptSeed(status=AttemptStatus.APROVADA)]
    )
    now.advance(hours=2)

    # Act
    events = await _expire(components, session_factory, order_id)

    # Assert
    assert events == []
    assert (await load_order(session_factory, order_id)).status is status
    assert await outbox_rows(session_factory) == []


async def test_expiry_of_a_missing_order_changes_nothing(
    components: Components, session_factory: SessionFactory
) -> None:
    """O aviso de expiração de um pedido que não existe é ignorado."""
    # Arrange / Act
    events = await _expire(components, session_factory, uuid.uuid4())

    # Assert
    assert events == []


async def test_scheduled_expiry_carries_the_order_and_the_protocol(
    components: Components, session_factory: SessionFactory
) -> None:
    """O aviso de expiração agendado identifica o pedido, o protocolo e a hora de vencimento."""
    # Arrange
    order_id = uuid.uuid4()

    # Act
    async with session_scope(session_factory) as session:
        await components.expiry.schedule(session, order_id, PROTOCOL, NOW + VALIDITY)

    # Assert
    [row] = await outbox_rows(session_factory, EXPIRY_EXCHANGE)
    assert row["routing_key"] == PROTOCOL
    assert row["deliver_at"] == NOW + VALIDITY
    assert row["envelope"]["data"] == {"order_id": str(order_id)}

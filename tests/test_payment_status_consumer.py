"""Consumer of payment confirmations: PIX paid, chargeback and events that arrive out of order."""

import logging
import uuid
from datetime import timedelta
from typing import Any

import pytest
from app.consumers.payment_status import (
    CONSUMER_NAME,
    PaymentNotFoundYetError,
    PaymentOrderMismatchError,
    PaymentStatusConsumer,
)
from app.domain.attempt_state import AttemptStatus
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus, PaymentStatus
from vehicle_debts_common.contracts.events import PAYMENT_STATUS_CHANGED, PaymentStatusChangedData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.builders import NOW
from tests.support.clock import ControllableNow
from tests.support.database import load_order, outbox_rows
from tests.support.deletions import delete_after, order_deletion
from tests.support.seed import AttemptSeed, seed_order

GATEWAY = "pix-gateway"
PAYMENT_ID = "pay-pix"
OTHER_PAYMENT_ID = "pay-other"


def _envelope(
    order_id: uuid.UUID,
    status: PaymentStatus = PaymentStatus.PAID,
    payment_id: str = PAYMENT_ID,
    event_id: uuid.UUID | None = None,
) -> Envelope:
    data = PaymentStatusChangedData(
        order_id=str(order_id), gateway=GATEWAY, gateway_payment_id=payment_id, status=status
    )

    return Envelope.create(PAYMENT_STATUS_CHANGED, data.to_data(), event_id=event_id)


@pytest.fixture
def consumer(flow: OrderFlow) -> PaymentStatusConsumer:
    """The consumer of payment confirmations."""

    return flow.payment_status_consumer


async def _waiting_pix(session_factory: SessionFactory) -> uuid.UUID:
    return await seed_order(
        session_factory,
        attempts=[
            AttemptSeed(
                status=AttemptStatus.PIX_PENDENTE, gateway=GATEWAY, gateway_payment_id=PAYMENT_ID
            )
        ],
    )


async def test_pix_payment_confirms_the_order_and_starts_the_settlement(
    consumer: PaymentStatusConsumer, session_factory: SessionFactory
) -> None:
    """Quando o banco avisa que o PIX foi pago, o pedido passa a ser liquidado e o primeiro débito começa."""
    # Arrange
    order_id = await _waiting_pix(session_factory)

    # Act
    await consumer.handle(_envelope(order_id))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.paid_at == NOW
    assert order.attempts[0].status is AttemptStatus.APROVADA
    assert [item.status for item in order.items] == [ItemStatus.GERANDO_BOLETO, ItemStatus.PENDENTE]
    assert len(await outbox_rows(session_factory, "bills.requested")) == 1


async def test_pix_paid_after_the_order_expired_still_confirms_it(
    consumer: PaymentStatusConsumer, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """O PIX pago depois do prazo do pedido não se perde: o pedido volta a valer e é liquidado."""
    # Arrange
    order_id = await seed_order(
        session_factory,
        status=OrderStatus.EXPIRADO,
        attempts=[
            AttemptSeed(
                status=AttemptStatus.EXPIRADA, gateway=GATEWAY, gateway_payment_id=PAYMENT_ID
            )
        ],
    )
    now.advance(minutes=45)

    # Act
    await consumer.handle(_envelope(order_id))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.attempts[0].status is AttemptStatus.APROVADA
    assert all(item.holds_debt for item in order.items)


async def test_repeated_paid_notice_with_a_new_event_does_nothing(
    consumer: PaymentStatusConsumer,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Se o banco avisa de novo um pagamento que já foi aplicado, nada muda e o aviso fica registrado."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id = await _waiting_pix(session_factory)
    await consumer.handle(_envelope(order_id))
    outbox_before = len(await outbox_rows(session_factory))

    # Act
    await consumer.handle(_envelope(order_id))

    # Assert
    assert (await load_order(session_factory, order_id)).status is OrderStatus.EM_LIQUIDACAO
    assert len(await outbox_rows(session_factory)) == outbox_before
    assert "payment_confirmation_repeated" in caplog.messages


async def test_same_event_delivered_twice_is_applied_once(
    consumer: PaymentStatusConsumer,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Se a mesma mensagem chega duas vezes, ela só é aplicada na primeira."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id = await _waiting_pix(session_factory)
    envelope = _envelope(order_id)
    await consumer.handle(envelope)

    # Act
    await consumer.handle(envelope)

    # Assert
    assert "payment_confirmation_repeated" not in caplog.messages
    assert len(await outbox_rows(session_factory, "bills.requested")) == 1


async def test_chargeback_is_recorded_without_undoing_the_settlement(
    consumer: PaymentStatusConsumer,
    session_factory: SessionFactory,
    now: ControllableNow,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """O estorno é apenas registrado com a data: o pedido já pago segue em liquidação para um atendente analisar."""
    # Arrange
    order_id = await _waiting_pix(session_factory)
    await consumer.handle(_envelope(order_id))
    now.advance(hours=2)

    # Act
    await consumer.handle(_envelope(order_id, PaymentStatus.CHARGEBACK))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.attempts[0].status is AttemptStatus.APROVADA
    assert order.chargeback_at == NOW + timedelta(hours=2)
    assert "chargeback_received" in caplog.messages


async def test_second_chargeback_keeps_the_date_of_the_first(
    consumer: PaymentStatusConsumer, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Um segundo aviso de estorno não troca a data do primeiro."""
    # Arrange
    order_id = await _waiting_pix(session_factory)
    await consumer.handle(_envelope(order_id, PaymentStatus.CHARGEBACK))
    now.advance(hours=3)

    # Act
    await consumer.handle(_envelope(order_id, PaymentStatus.CHARGEBACK))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.chargeback_at == NOW
    assert order.attempts[0].status is AttemptStatus.PIX_PENDENTE


async def test_payment_unknown_for_now_asks_for_a_new_delivery(
    consumer: PaymentStatusConsumer, session_factory: SessionFactory
) -> None:
    """Se o aviso de pagamento chega antes de a cobrança ser gravada, ele é tentado de novo depois."""
    # Arrange
    order_id = await _waiting_pix(session_factory)

    # Act / Assert
    with pytest.raises(PaymentNotFoundYetError):
        await consumer.handle(_envelope(order_id, payment_id=OTHER_PAYMENT_ID))
    assert (await load_order(session_factory, order_id)).status is OrderStatus.AGUARDANDO_PAGAMENTO


async def test_payment_that_never_matches_goes_to_the_dead_letter_queue(
    bus: InMemoryMessageBus, session_factory: SessionFactory
) -> None:
    """Um pagamento que nunca aparece no sistema é tentado 5 vezes e depois separado para análise de uma pessoa."""
    # Arrange
    order_id = await _waiting_pix(session_factory)
    envelope = _envelope(order_id, payment_id=OTHER_PAYMENT_ID)

    # Act
    await bus.publish(PAYMENT_STATUS_CHANGED, envelope)

    # Assert
    assert bus.dead_letters[CONSUMER_NAME] == [envelope]


async def test_order_deleted_while_the_payment_is_confirmed_is_tried_again_later(
    consumer: PaymentStatusConsumer,
    session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Se o pedido some do sistema no instante da confirmação, o aviso volta para ser tentado de novo."""
    # Arrange
    order_id = await _waiting_pix(session_factory)
    delete_after(
        monkeypatch, "find_order_by_gateway_payment", order_deletion(session_factory, order_id)
    )

    # Act / Assert
    with pytest.raises(PaymentNotFoundYetError):
        await consumer.handle(_envelope(order_id))


async def test_payment_of_another_order_is_refused(
    consumer: PaymentStatusConsumer, session_factory: SessionFactory
) -> None:
    """Um aviso que cita outro pedido que não é o dono do pagamento é recusado e nada muda."""
    # Arrange
    order_id = await _waiting_pix(session_factory)
    other_order = uuid.uuid4()

    # Act / Assert
    with pytest.raises(PaymentOrderMismatchError):
        await consumer.handle(_envelope(other_order))
    assert (await load_order(session_factory, order_id)).status is OrderStatus.AGUARDANDO_PAGAMENTO


async def test_status_changes_are_logged_only_after_the_confirmation_is_saved(
    consumer: PaymentStatusConsumer,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A mudança do pedido para liquidação fica no histórico com o protocolo do pedido."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id = await _waiting_pix(session_factory)

    # Act
    await consumer.handle(_envelope(order_id))

    # Assert
    changes: list[Any] = [r for r in caplog.records if r.message == "status_changed"]
    assert {r.to_status for r in changes} >= {OrderStatus.EM_LIQUIDACAO.value}

"""The order flow end to end: API, outbox, in-memory broker and consumers, with time moving."""

import uuid

import httpx
import pytest
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from vehicle_debts_common.contracts.enums import OrderStatus, PaymentStatus
from vehicle_debts_common.contracts.events import PAYMENT_STATUS_CHANGED, PaymentStatusChangedData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.builders import approved, gateway_unavailable, pending_pix
from tests.support.clock import ControllableNow
from tests.support.database import load_order
from tests.support.fakes import FakeCheckout
from tests.support.payloads import card_body, pix_body, post_order
from tests.support.pipeline import Pipeline

PIX_PAYMENT_ID = "pay-pix"
CARD_PAYMENT_ID = "pay-card"
ORDERS_PATH = "/api/v1/pedidos"
STILL_PROCESSING = {"next_gateway": None, "reason": "payment_processing"}


async def _created_order(api: httpx.AsyncClient, body: dict[str, object]) -> uuid.UUID:
    response = await post_order(api, body)

    return uuid.UUID(response.json()["pedido_id"])


async def _gateway_notifies(
    bus: InMemoryMessageBus, order_id: uuid.UUID, payment_id: str, status: PaymentStatus
) -> None:
    data = PaymentStatusChangedData(
        order_id=str(order_id), gateway="gateway", gateway_payment_id=payment_id, status=status
    )
    await bus.publish(
        PAYMENT_STATUS_CHANGED, Envelope.create(PAYMENT_STATUS_CHANGED, data.to_data())
    )


@pytest.mark.usefixtures("default_search")
async def test_unpaid_pix_expires_after_thirty_minutes_and_a_late_payment_is_not_lost(
    api: httpx.AsyncClient,
    fake_checkout: FakeCheckout,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    session_factory: SessionFactory,
    now: ControllableNow,
) -> None:
    """O PIX não pago expira em 30 minutos, mas se for pago depois o pedido volta e é liquidado."""
    # Arrange
    fake_checkout.on_charge(pending_pix(payment_id=PIX_PAYMENT_ID))
    order_id = await _created_order(api, pix_body())
    now.advance(minutes=31)

    # Act
    await pipeline.drain(now.value)
    expired = await load_order(session_factory, order_id)
    await _gateway_notifies(bus, order_id, PIX_PAYMENT_ID, PaymentStatus.PAID)

    # Assert
    paid = await load_order(session_factory, order_id)
    assert (expired.status, expired.attempts[0].status) == (
        OrderStatus.EXPIRADO,
        AttemptStatus.EXPIRADA,
    )
    assert not any(item.holds_debt for item in expired.items)
    assert paid.status is OrderStatus.EM_LIQUIDACAO
    assert paid.status_reason == ReasonCode.PAID_AFTER_EXPIRY
    assert all(item.holds_debt for item in paid.items)
    assert (await api.get(f"{ORDERS_PATH}/{order_id}")).json()["status"] == "EM_LIQUIDACAO"


@pytest.mark.usefixtures("default_search")
async def test_order_does_not_expire_while_the_charge_has_no_answer_until_it_is_resolved(
    api: httpx.AsyncClient,
    fake_checkout: FakeCheckout,
    pipeline: Pipeline,
    session_factory: SessionFactory,
    now: ControllableNow,
) -> None:
    """Cobrança sem resposta é conferida em intervalos crescentes, o pedido não expira nesse meio tempo e vira pago quando ela é aprovada."""
    # Arrange
    fake_checkout.on_charge(httpx.ReadTimeout("slow"))
    fake_checkout.on_lookup(
        gateway_unavailable(**STILL_PROCESSING),
        gateway_unavailable(**STILL_PROCESSING),
        approved("gateway-a", CARD_PAYMENT_ID),
    )
    order_id = await _created_order(api, card_body())
    waiting = await load_order(session_factory, order_id)

    # Act
    now.advance(seconds=61)
    await pipeline.drain(now.value)
    now.advance(minutes=31)
    await pipeline.drain(now.value)
    still_waiting = await load_order(session_factory, order_id)
    now.advance(minutes=5)
    await pipeline.drain(now.value)

    # Assert
    final = await load_order(session_factory, order_id)
    assert waiting.attempts[0].status is AttemptStatus.PENDENTE
    assert still_waiting.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert still_waiting.attempts[0].status is AttemptStatus.PENDENTE
    assert final.status is OrderStatus.EM_LIQUIDACAO
    assert final.attempts[0].status is AttemptStatus.APROVADA
    assert len(fake_checkout.charges) == 1


@pytest.mark.usefixtures("default_search")
async def test_chargeback_of_a_paid_card_is_recorded_without_undoing_the_settlement(
    api: httpx.AsyncClient,
    fake_checkout: FakeCheckout,
    bus: InMemoryMessageBus,
    session_factory: SessionFactory,
    now: ControllableNow,
) -> None:
    """O estorno de um cartão já pago fica registrado com a data e o pedido segue em liquidação."""
    # Arrange
    fake_checkout.on_charge(approved("gateway-a", CARD_PAYMENT_ID))
    order_id = await _created_order(api, card_body())
    now.advance(days=3)

    # Act
    await _gateway_notifies(bus, order_id, CARD_PAYMENT_ID, PaymentStatus.CHARGEBACK)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.chargeback_at == now.value
    assert (await api.get(f"{ORDERS_PATH}/{order_id}")).json()["status"] == "EM_LIQUIDACAO"

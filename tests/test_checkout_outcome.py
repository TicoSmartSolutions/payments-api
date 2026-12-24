"""Application of a checkout answer to the payment attempt and, when it decides, to the order."""

import uuid
from datetime import timedelta
from typing import Any

from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from app.models import PaymentAttempt
from app.repository import OrderRepository
from vehicle_debts_common.contracts.checkout import CheckoutResponse, CheckoutStatus
from vehicle_debts_common.contracts.enums import OrderStatus, PaymentForm
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import StatusChanged

from tests.support.builders import NEXT_GATEWAY, NOW, PIX_CODE
from tests.support.components import Components
from tests.support.database import load_order
from tests.support.seed import AttemptSeed, seed_order

ANTIFRAUD_REASON = "antifraud_denied"
GATEWAY = "gateway-a"
PAYMENT_ID = "pay-123"
PIX_EXPIRES_AT = NOW + timedelta(minutes=30)
CARD_PENDING = AttemptSeed(method=PaymentForm.CARTAO_CREDITO, installments=6, gateway=GATEWAY)


def _response(status: CheckoutStatus, **fields: Any) -> CheckoutResponse:
    return CheckoutResponse(status=status, gateway=GATEWAY, gateway_payment_id=PAYMENT_ID, **fields)


async def _apply(
    components: Components,
    session_factory: SessionFactory,
    order_id: uuid.UUID,
    response: CheckoutResponse,
) -> list[StatusChanged] | None:
    async with session_scope(session_factory) as session:
        order = await OrderRepository(session).get_order(order_id, for_update=True)
        assert order is not None

        return await components.outcomes.apply(session, order, order.attempts[0], response)


async def test_approved_charge_approves_the_attempt_and_confirms_the_order(
    components: Components, session_factory: SessionFactory
) -> None:
    """Cobrança aprovada aprova o pagamento, guarda o gateway e coloca o pedido em liquidação."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])

    # Act
    events = await _apply(components, session_factory, order_id, _response(CheckoutStatus.APPROVED))

    # Assert
    order = await load_order(session_factory, order_id)
    attempt = order.attempts[0]
    assert (attempt.status, attempt.gateway, attempt.gateway_payment_id) == (
        AttemptStatus.APROVADA,
        GATEWAY,
        PAYMENT_ID,
    )
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert events is not None
    assert [event.entity for event in events][:2] == ["PAYMENT_ATTEMPT", "ORDER"]


async def test_pending_pix_keeps_the_code_and_waits_for_the_payment(
    components: Components, session_factory: SessionFactory
) -> None:
    """PIX gerado guarda o código para o cliente pagar e o pedido continua aguardando o pagamento."""
    # Arrange
    order_id = await seed_order(session_factory)

    # Act
    await _apply(
        components,
        session_factory,
        order_id,
        _response(CheckoutStatus.PENDING_PIX, pix_code=PIX_CODE, expires_at=PIX_EXPIRES_AT),
    )

    # Assert
    order = await load_order(session_factory, order_id)
    attempt = order.attempts[0]
    assert attempt.status is AttemptStatus.PIX_PENDENTE
    assert (attempt.pix_code, attempt.pix_expires_at) == (PIX_CODE, PIX_EXPIRES_AT)
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO


async def test_declined_charge_refuses_the_order_and_frees_its_debts(
    components: Components, session_factory: SessionFactory
) -> None:
    """Cobrança recusada recusa também o pedido e libera os débitos para um novo pedido."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])

    # Act
    await _apply(
        components,
        session_factory,
        order_id,
        _response(CheckoutStatus.DECLINED, reason=ANTIFRAUD_REASON),
    )

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.attempts[0].status is AttemptStatus.RECUSADA
    assert order.attempts[0].status_reason == ANTIFRAUD_REASON
    assert order.status is OrderStatus.RECUSADO
    assert order.status_reason == ANTIFRAUD_REASON
    assert not any(item.holds_debt for item in order.items)


async def test_decline_of_an_order_already_decided_only_refuses_the_attempt(
    components: Components, session_factory: SessionFactory
) -> None:
    """Se o pedido já foi decidido por outro caminho, a recusa vale só para o pagamento e o pedido não muda."""
    # Arrange
    order_id = await seed_order(
        session_factory, status=OrderStatus.EM_LIQUIDACAO, attempts=[CARD_PENDING]
    )

    # Act
    events = await _apply(
        components,
        session_factory,
        order_id,
        _response(CheckoutStatus.DECLINED, reason=ANTIFRAUD_REASON),
    )

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.attempts[0].status is AttemptStatus.RECUSADA
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert events is not None and len(events) == 1


async def test_unavailable_gateway_lets_the_customer_try_another_gateway(
    components: Components, session_factory: SessionFactory
) -> None:
    """Gateway fora do ar deixa o pedido aguardando e indica em qual outro gateway o cliente deve tentar."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])

    # Act
    await _apply(
        components,
        session_factory,
        order_id,
        _response(
            CheckoutStatus.GATEWAY_UNAVAILABLE, next_gateway=NEXT_GATEWAY, reason="gateway_timeout"
        ),
    )

    # Assert
    order = await load_order(session_factory, order_id)
    attempt = order.attempts[0]
    assert attempt.status is AttemptStatus.INDISPONIVEL
    assert (attempt.next_gateway, attempt.status_reason) == (NEXT_GATEWAY, "gateway_timeout")
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO


async def test_unavailable_gateway_without_reason_uses_the_generic_reason(
    components: Components, session_factory: SessionFactory
) -> None:
    """Gateway fora do ar sem motivo informado recebe o motivo genérico de checkout indisponível."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])

    # Act
    await _apply(
        components,
        session_factory,
        order_id,
        _response(CheckoutStatus.GATEWAY_UNAVAILABLE),
    )

    # Assert
    attempt = (await load_order(session_factory, order_id)).attempts[0]
    assert attempt.status_reason == ReasonCode.CHECKOUT_UNAVAILABLE
    assert attempt.next_gateway is None


async def test_answer_with_an_unknown_status_changes_only_the_gateway_data(
    components: Components, session_factory: SessionFactory
) -> None:
    """Uma resposta com situação desconhecida não muda o pagamento nem o pedido, só guarda os dados do gateway."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])
    response = CheckoutResponse.model_construct(
        status="SOMETHING_NEW", gateway=GATEWAY, gateway_payment_id=PAYMENT_ID
    )

    # Act
    events = await _apply(components, session_factory, order_id, response)

    # Assert
    order = await load_order(session_factory, order_id)
    assert events is None
    assert order.attempts[0].status is AttemptStatus.PENDENTE
    assert order.attempts[0].gateway_payment_id == PAYMENT_ID
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO


def test_marking_unavailable_stores_the_next_gateway_and_the_reason(
    components: Components,
) -> None:
    """Marcar o pagamento como indisponível guarda o próximo gateway e o motivo na própria tentativa."""
    # Arrange
    attempt = PaymentAttempt(id=uuid.uuid4(), status=AttemptStatus.PENDENTE)

    # Act
    event = components.outcomes.mark_unavailable(attempt, NEXT_GATEWAY, "gateway_timeout")

    # Assert
    assert attempt.status is AttemptStatus.INDISPONIVEL
    assert (attempt.next_gateway, attempt.status_reason) == (NEXT_GATEWAY, "gateway_timeout")
    assert event.to_status == AttemptStatus.INDISPONIVEL.value

"""A liquidação do pedido de ponta a ponta: pagamento, boleto, banco, novas tentativas e fechamento."""

import uuid
from datetime import timedelta
from decimal import Decimal

import httpx
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import CUSTOMER_MESSAGES, ReasonCode, SettlementReasonCode
from app.models import OrderItem
from vehicle_debts_common.contracts.enums import (
    BillStatus,
    ItemStatus,
    OrderStatus,
    SettlementResult,
)
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus

from tests.support.clock import ControllableNow
from tests.support.database import load_order, outbox_rows
from tests.support.pipeline import Pipeline
from tests.support.seed import AttemptSeed, seed_order
from tests.support.settlement import (
    BILL_AMOUNT,
    CHANGED_AMOUNT,
    PIX_PAYMENT_ID,
    SECOND_POSITION,
    bill_issued,
    bills_completed,
    get_item,
    payment_confirmed,
    settled,
    settlement_completed,
)

ORDERS_PATH = "/api/v1/pedidos"
BILLS_REQUESTED = "bills.requested"
SETTLEMENT_REQUESTED = "settlement.requested"
PAYMENT_STATUS_CHANGED = "payment.status_changed"
BILLS_COMPLETED = "bills.completed"
SETTLEMENT_COMPLETED = "settlement.completed"
MAX_ATTEMPTS = 5
RETRY_WAIT_MINUTES = 31
RELAY_ROUNDS = 2


async def _relay(pipeline: Pipeline, now: ControllableNow) -> None:
    """Moves the outbox to the broker and delivers what is due, until the chain settles."""

    for _ in range(RELAY_ROUNDS):
        await pipeline.drain(now.value)


async def _paid_order(
    session_factory: SessionFactory,
    bus: InMemoryMessageBus,
    pipeline: Pipeline,
    now: ControllableNow,
) -> uuid.UUID:
    """An order that waits for the PIX, then receives the confirmation of the payment."""

    order_id = await seed_order(session_factory, attempts=[AttemptSeed.pix_waiting(PIX_PAYMENT_ID)])
    await bus.publish(PAYMENT_STATUS_CHANGED, payment_confirmed(order_id))
    await _relay(pipeline, now)

    return order_id


async def _request_id(session_factory: SessionFactory, order_id: uuid.UUID, position: int) -> str:
    item = await get_item(session_factory, order_id, position)
    assert item.bill_request_id is not None

    return item.bill_request_id


async def _bill_arrives(
    bus: InMemoryMessageBus,
    session_factory: SessionFactory,
    order_id: uuid.UUID,
    position: int,
    status: BillStatus = BillStatus.ISSUED,
    amount: Decimal = BILL_AMOUNT,
) -> None:
    item = await get_item(session_factory, order_id, position)
    request_id = await _request_id(session_factory, order_id, position)
    if status is BillStatus.ISSUED:
        envelope = bill_issued(item.id, request_id, amount=amount)
    else:
        changed = amount if status is BillStatus.AMOUNT_CHANGED else None
        envelope = bills_completed(item.id, request_id, status, amount=changed)

    await bus.publish(BILLS_COMPLETED, envelope)


async def _bank_pays(
    bus: InMemoryMessageBus, session_factory: SessionFactory, order_id: uuid.UUID, position: int
) -> None:
    item = await get_item(session_factory, order_id, position)
    await bus.publish(SETTLEMENT_COMPLETED, settled(item.id, item.settlement_attempts))


async def _statuses(session_factory: SessionFactory, order_id: uuid.UUID) -> list[ItemStatus]:
    order = await load_order(session_factory, order_id)

    return [item.status for item in order.items]


async def _items(session_factory: SessionFactory, order_id: uuid.UUID) -> list[OrderItem]:
    return list((await load_order(session_factory, order_id)).items)


def _requested(bus: InMemoryMessageBus, exchange: str) -> list[str]:
    return [m.envelope.data["item_id"] for m in bus.published if m.exchange == exchange]


async def test_settlement_does_not_start_before_the_payment_is_confirmed(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Enquanto o pagamento não é confirmado, nenhum boleto é pedido para os débitos do pedido."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[AttemptSeed.pix_waiting(PIX_PAYMENT_ID)])

    # Act
    await _relay(pipeline, now)

    # Assert
    assert _requested(bus, BILLS_REQUESTED) == []
    assert (await load_order(session_factory, order_id)).status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert await _statuses(session_factory, order_id) == [ItemStatus.PENDENTE] * 2


async def test_after_the_payment_only_the_first_debt_is_sent_to_be_billed(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Depois do pagamento confirmado, só o primeiro débito tem o boleto pedido; o segundo espera a vez dele."""
    # Arrange / Act
    order_id = await _paid_order(session_factory, bus, pipeline, now)

    # Assert
    first, second = await _items(session_factory, order_id)
    assert _requested(bus, BILLS_REQUESTED) == [str(first.id)]
    assert (first.status, second.status) == (ItemStatus.GERANDO_BOLETO, ItemStatus.PENDENTE)


async def test_second_debt_starts_only_after_the_first_one_is_settled(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """O segundo débito só tem o boleto pedido depois que o banco confirma o pagamento do primeiro."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    await _bill_arrives(bus, session_factory, order_id, 1)
    await _relay(pipeline, now)
    assert _requested(bus, BILLS_REQUESTED) == [str((await get_item(session_factory, order_id)).id)]

    # Act
    await _bank_pays(bus, session_factory, order_id, 1)
    await _relay(pipeline, now)

    # Assert
    second = await get_item(session_factory, order_id, SECOND_POSITION)
    assert await _statuses(session_factory, order_id) == [
        ItemStatus.LIQUIDADO,
        ItemStatus.GERANDO_BOLETO,
    ]
    assert _requested(bus, BILLS_REQUESTED)[-1] == str(second.id)


async def test_every_debt_settled_closes_the_order_and_the_customer_sees_it(
    api: httpx.AsyncClient,
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Quando o banco paga todos os débitos, o pedido fica liquidado e o cliente vê tudo liquidado."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)

    # Act
    for position in (1, 2):
        await _bill_arrives(bus, session_factory, order_id, position)
        await _relay(pipeline, now)
        await _bank_pays(bus, session_factory, order_id, position)
        await _relay(pipeline, now)

    # Assert
    response = await api.get(f"{ORDERS_PATH}/{order_id}")
    body = response.json()
    assert response.status_code == httpx.codes.OK
    assert body["status"] == OrderStatus.LIQUIDADO
    assert "motivo" not in body
    assert [item["status"] for item in body["itens"]] == [ItemStatus.LIQUIDADO] * 2


async def test_bill_with_a_changed_amount_goes_to_manual_review_and_the_next_debt_continues(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o valor do boleto mudou, o débito vai para análise da equipe sem ser pago e o próximo débito segue."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)

    # Act
    await _bill_arrives(
        bus, session_factory, order_id, 1, BillStatus.AMOUNT_CHANGED, CHANGED_AMOUNT
    )
    await _relay(pipeline, now)

    # Assert
    assert await _statuses(session_factory, order_id) == [
        ItemStatus.MANUAL,
        ItemStatus.GERANDO_BOLETO,
    ]
    assert _requested(bus, SETTLEMENT_REQUESTED) == []


async def test_bill_already_paid_goes_to_manual_review(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o boleto já estava pago, o débito vai para análise da equipe e o banco não é acionado."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)

    # Act
    await _bill_arrives(bus, session_factory, order_id, 1, BillStatus.ALREADY_PAID)
    await _relay(pipeline, now)

    # Assert
    assert (await _statuses(session_factory, order_id))[0] is ItemStatus.MANUAL
    assert _requested(bus, SETTLEMENT_REQUESTED) == []


async def test_order_with_a_manual_debt_shows_the_pending_review_to_the_customer(
    api: httpx.AsyncClient,
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Quando um débito fica para análise manual e o outro é pago, o pedido mostra a pendência em linguagem clara."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    await _bill_arrives(bus, session_factory, order_id, 1, BillStatus.ALREADY_PAID)
    await _relay(pipeline, now)
    await _bill_arrives(bus, session_factory, order_id, 2)
    await _relay(pipeline, now)

    # Act
    await _bank_pays(bus, session_factory, order_id, 2)
    await _relay(pipeline, now)

    # Assert
    body = (await api.get(f"{ORDERS_PATH}/{order_id}")).json()
    assert body["status"] == OrderStatus.PENDENCIA_MANUAL
    assert body["motivo"] == CUSTOMER_MESSAGES[ReasonCode.ITEMS_NEED_REVIEW]
    assert [item["status"] for item in body["itens"]] == [ItemStatus.MANUAL, ItemStatus.LIQUIDADO]
    assert "motivo" not in body["itens"][1]


async def test_temporary_bill_failure_is_retried_later_with_a_new_request(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o boleto falha por um problema passageiro, o débito espera e o boleto é pedido de novo mais tarde."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    first_request = await _request_id(session_factory, order_id, 1)
    await _bill_arrives(bus, session_factory, order_id, 1, BillStatus.FAILED)
    await _relay(pipeline, now)
    assert (await _statuses(session_factory, order_id))[0] is ItemStatus.AGENDADO

    # Act
    now.advance(minutes=RETRY_WAIT_MINUTES)
    await _relay(pipeline, now)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.GERANDO_BOLETO
    assert item.bill_attempts == 2
    assert item.bill_request_id != first_request
    assert len(_requested(bus, BILLS_REQUESTED)) == 2


async def test_bill_that_keeps_failing_goes_to_manual_review_without_losing_the_payment(
    api: httpx.AsyncClient,
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o boleto falha em todas as tentativas, o débito vai para análise da equipe e o pagamento do cliente continua registrado."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)

    # Act
    for attempt in range(MAX_ATTEMPTS):
        await _bill_arrives(bus, session_factory, order_id, 1, BillStatus.FAILED)
        await _relay(pipeline, now)
        if attempt < MAX_ATTEMPTS - 1:
            now.advance(minutes=RETRY_WAIT_MINUTES)
            await _relay(pipeline, now)

    # Assert
    order = await load_order(session_factory, order_id)
    assert [item.status for item in order.items] == [ItemStatus.MANUAL, ItemStatus.GERANDO_BOLETO]
    assert order.items[0].bill_attempts == MAX_ATTEMPTS
    assert order.items[0].status_reason == ReasonCode.BILL_ATTEMPTS_EXHAUSTED
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.paid_at is not None
    assert order.attempts[0].status is AttemptStatus.APROVADA
    body = (await api.get(f"{ORDERS_PATH}/{order_id}")).json()
    assert body["itens"][0]["status"] == ItemStatus.MANUAL


async def test_bank_asks_to_try_again_later_and_the_payment_is_retried_at_the_time_given(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o banco pede para tentar mais tarde, o pagamento do débito é refeito no horário combinado."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    await _bill_arrives(bus, session_factory, order_id, 1)
    await _relay(pipeline, now)
    item = await get_item(session_factory, order_id)
    retry_at = now.value + timedelta(minutes=RETRY_WAIT_MINUTES)
    await bus.publish(
        SETTLEMENT_COMPLETED,
        settlement_completed(
            item.id,
            item.settlement_attempts,
            SettlementResult.RESCHEDULE,
            retry_at=retry_at,
            reason=SettlementReasonCode.BANK_CLOSED,
        ),
    )
    await _relay(pipeline, now)
    assert (await get_item(session_factory, order_id)).status is ItemStatus.AGENDADO

    # Act
    now.advance(minutes=RETRY_WAIT_MINUTES)
    await _relay(pipeline, now)

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.LIQUIDANDO
    assert after.settlement_attempts == 2
    assert len(_requested(bus, SETTLEMENT_REQUESTED)) == 2


async def test_bank_failures_up_to_the_limit_send_the_debt_to_manual_review(
    api: httpx.AsyncClient,
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o banco falha em todas as tentativas, o débito vai para análise da equipe e o cliente é avisado com clareza."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    await _bill_arrives(bus, session_factory, order_id, 1)
    await _relay(pipeline, now)

    # Act
    for attempt in range(MAX_ATTEMPTS):
        item = await get_item(session_factory, order_id)
        await bus.publish(
            SETTLEMENT_COMPLETED,
            settlement_completed(
                item.id,
                item.settlement_attempts,
                SettlementResult.RESCHEDULE,
                retry_at=now.value,
                reason=SettlementReasonCode.BANK_UNAVAILABLE,
            ),
        )
        await _relay(pipeline, now)
        if attempt < MAX_ATTEMPTS - 1:
            now.advance(minutes=RETRY_WAIT_MINUTES)
            await _relay(pipeline, now)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.MANUAL
    assert item.status_reason == ReasonCode.SETTLEMENT_ATTEMPTS_EXHAUSTED
    body = (await api.get(f"{ORDERS_PATH}/{order_id}")).json()
    assert body["itens"][0]["motivo"] == CUSTOMER_MESSAGES[ReasonCode.SETTLEMENT_ATTEMPTS_EXHAUSTED]
    assert (await load_order(session_factory, order_id)).paid_at is not None


async def test_bill_answer_delivered_twice_asks_the_bank_only_once(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se a resposta do boleto chega duas vezes, o banco é acionado uma só vez."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    item = await get_item(session_factory, order_id)
    answer = bill_issued(item.id, await _request_id(session_factory, order_id, 1))
    await bus.publish(BILLS_COMPLETED, answer)

    # Act
    await bus.publish(BILLS_COMPLETED, answer)
    await _relay(pipeline, now)

    # Assert
    assert _requested(bus, SETTLEMENT_REQUESTED) == [str(item.id)]
    assert (await get_item(session_factory, order_id)).settlement_attempts == 1


async def test_bank_answer_delivered_twice_settles_the_debt_only_once(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o aviso de pagamento do banco chega duas vezes, o débito é liquidado uma só vez e o pedido não anda além do devido."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    await _bill_arrives(bus, session_factory, order_id, 1)
    await _relay(pipeline, now)
    item = await get_item(session_factory, order_id)
    answer = settled(item.id, item.settlement_attempts)
    await bus.publish(SETTLEMENT_COMPLETED, answer)
    await _relay(pipeline, now)

    # Act
    await bus.publish(SETTLEMENT_COMPLETED, answer)
    await _relay(pipeline, now)

    # Assert
    assert await _statuses(session_factory, order_id) == [
        ItemStatus.LIQUIDADO,
        ItemStatus.GERANDO_BOLETO,
    ]
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 2


async def test_bank_answer_before_the_bill_is_ignored(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se o aviso do banco chega antes de o boleto existir, nada muda no débito."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    item = await get_item(session_factory, order_id)

    # Act
    await bus.publish(SETTLEMENT_COMPLETED, settled(item.id, 1))
    await _relay(pipeline, now)

    # Assert
    assert await _statuses(session_factory, order_id) == [
        ItemStatus.GERANDO_BOLETO,
        ItemStatus.PENDENTE,
    ]


async def test_bill_answer_of_an_old_request_is_ignored_after_a_new_request_was_made(
    session_factory: SessionFactory,
    pipeline: Pipeline,
    bus: InMemoryMessageBus,
    now: ControllableNow,
) -> None:
    """Se a resposta de um pedido de boleto antigo chega depois de um novo pedido, ela é ignorada."""
    # Arrange
    order_id = await _paid_order(session_factory, bus, pipeline, now)
    item = await get_item(session_factory, order_id)
    old_request = await _request_id(session_factory, order_id, 1)
    await _bill_arrives(bus, session_factory, order_id, 1, BillStatus.FAILED)
    await _relay(pipeline, now)
    now.advance(minutes=RETRY_WAIT_MINUTES)
    await _relay(pipeline, now)

    # Act
    await bus.publish(BILLS_COMPLETED, bill_issued(item.id, old_request))
    await _relay(pipeline, now)

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.GERANDO_BOLETO
    assert _requested(bus, SETTLEMENT_REQUESTED) == []

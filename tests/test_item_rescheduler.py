"""Política de nova tentativa: agenda a próxima tentativa do boleto ou do pagamento, ou desiste."""

import uuid
from datetime import datetime, timedelta

import pytest
from app.config import RETRY_DELAYS_SECONDS, RETRY_MAX_ATTEMPTS
from app.domain.reasons import ReasonCode, SettlementReasonCode
from app.models import Order
from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.events_bus import StatusChanged

from tests.support.builders import NOW, PROTOCOL
from tests.support.clock import ControllableNow
from tests.support.config import set_config
from tests.support.database import outbox_rows
from tests.support.item_parts import ItemParts
from tests.support.settlement import get_item, run_in_order, seed_settling_order, update_item

ITEM_RETRY = "payments.item.retry"
DEFAULT_MAX_ATTEMPTS = 5
STEP_STATUS = {
    RetryStep.BILL: ItemStatus.GERANDO_BOLETO,
    RetryStep.SETTLEMENT: ItemStatus.LIQUIDANDO,
}
STEP_COUNTER = {RetryStep.BILL: "bill_attempts", RetryStep.SETTLEMENT: "settlement_attempts"}
EXHAUSTED_REASON = {
    RetryStep.BILL: ReasonCode.BILL_ATTEMPTS_EXHAUSTED,
    RetryStep.SETTLEMENT: ReasonCode.SETTLEMENT_ATTEMPTS_EXHAUSTED,
}
PROVIDER_DOWN = ReasonCode.BILL_PROVIDER_UNAVAILABLE


async def _in_step(session_factory: SessionFactory, step: RetryStep, attempts: int) -> uuid.UUID:
    """An order whose first item is in the step, after ``attempts`` attempts."""

    order_id = await seed_settling_order(session_factory, (STEP_STATUS[step], ItemStatus.PENDENTE))
    await update_item(session_factory, order_id, 1, **{STEP_COUNTER[step]: attempts})

    return order_id


async def _reschedule(
    session_factory: SessionFactory,
    item_parts: ItemParts,
    order_id: uuid.UUID,
    step: RetryStep,
    reason: str = PROVIDER_DOWN,
    retry_at: datetime | None = None,
) -> list[StatusChanged]:
    async def action(session: AsyncSession, order: Order) -> list[StatusChanged]:
        return await item_parts.rescheduler.reschedule(
            session, order, order.items[0], step, reason, retry_at
        )

    return await run_in_order(session_factory, order_id, action)


@pytest.mark.parametrize("step", [RetryStep.BILL, RetryStep.SETTLEMENT])
async def test_first_failure_schedules_the_next_attempt_after_the_first_wait(
    item_parts: ItemParts, session_factory: SessionFactory, step: RetryStep
) -> None:
    """Na primeira falha o débito fica agendado e a nova tentativa é marcada para daqui a 30 segundos."""
    # Arrange
    order_id = await _in_step(session_factory, step, 1)

    # Act
    events = await _reschedule(session_factory, item_parts, order_id, step)

    # Assert
    item = await get_item(session_factory, order_id)
    deliver_at = NOW + timedelta(seconds=30)
    assert item.status is ItemStatus.AGENDADO
    assert item.status_reason == PROVIDER_DOWN
    assert item.retry_step is step
    assert item.retry_at == deliver_at
    assert [(event.to_status, event.reason) for event in events] == [
        (ItemStatus.AGENDADO, PROVIDER_DOWN)
    ]
    [row] = await outbox_rows(session_factory, ITEM_RETRY)
    assert row["routing_key"] == PROTOCOL
    assert row["deliver_at"] == deliver_at
    assert row["envelope"]["data"] == {"item_id": str(item.id), "step": step.value, "attempt": 1}


@pytest.mark.parametrize(
    ("attempts", "wait_seconds"),
    [(1, 30), (2, 120), (3, 600), (4, 1800), (5, 1800), (6, 1800)],
)
async def test_waits_grow_with_the_attempts_and_the_last_wait_repeats(
    item_parts: ItemParts,
    session_factory: SessionFactory,
    config: ConfigProxy,
    attempts: int,
    wait_seconds: int,
) -> None:
    """A espera entre tentativas aumenta (30 s, 2 min, 10 min, 30 min) e a última espera se repete."""
    # Arrange
    await set_config(session_factory, config, RETRY_MAX_ATTEMPTS, 7)
    order_id = await _in_step(session_factory, RetryStep.BILL, attempts)

    # Act
    await _reschedule(session_factory, item_parts, order_id, RetryStep.BILL)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.retry_at == NOW + timedelta(seconds=wait_seconds)


async def test_waits_follow_the_configuration(
    item_parts: ItemParts, session_factory: SessionFactory, config: ConfigProxy
) -> None:
    """Se a empresa muda as esperas configuradas, a próxima tentativa segue os novos tempos."""
    # Arrange
    await set_config(session_factory, config, RETRY_DELAYS_SECONDS, (5, 7))
    order_id = await _in_step(session_factory, RetryStep.SETTLEMENT, 2)

    # Act
    await _reschedule(session_factory, item_parts, order_id, RetryStep.SETTLEMENT)

    # Assert
    assert (await get_item(session_factory, order_id)).retry_at == NOW + timedelta(seconds=7)


async def test_time_given_by_the_answer_is_used_instead_of_the_wait(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Quando o banco informa o horário da nova tentativa (ex.: abertura do expediente), é esse horário que vale."""
    # Arrange
    order_id = await _in_step(session_factory, RetryStep.SETTLEMENT, 1)
    opening = NOW + timedelta(hours=14)

    # Act
    await _reschedule(
        session_factory,
        item_parts,
        order_id,
        RetryStep.SETTLEMENT,
        SettlementReasonCode.BANK_CLOSED,
        opening,
    )

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.retry_at == opening
    assert item.status_reason == SettlementReasonCode.BANK_CLOSED
    [row] = await outbox_rows(session_factory, ITEM_RETRY)
    assert row["deliver_at"] == opening


async def test_time_in_the_past_is_replaced_by_now(
    item_parts: ItemParts, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Se o horário informado já passou, a nova tentativa é marcada para agora, nunca para o passado."""
    # Arrange
    order_id = await _in_step(session_factory, RetryStep.SETTLEMENT, 1)
    past = NOW - timedelta(minutes=5)

    # Act
    await _reschedule(session_factory, item_parts, order_id, RetryStep.SETTLEMENT, retry_at=past)

    # Assert
    assert (await get_item(session_factory, order_id)).retry_at == now.value


@pytest.mark.parametrize("step", [RetryStep.BILL, RetryStep.SETTLEMENT])
async def test_giving_up_sends_the_item_to_manual_with_the_reason_of_the_step(
    item_parts: ItemParts, session_factory: SessionFactory, step: RetryStep
) -> None:
    """Esgotadas as 5 tentativas, o débito vai para análise manual com o motivo da etapa e nada novo é agendado."""
    # Arrange
    order_id = await _in_step(session_factory, step, DEFAULT_MAX_ATTEMPTS)
    await update_item(
        session_factory, order_id, 1, retry_step=step, retry_at=NOW, status_reason="old"
    )

    # Act
    events = await _reschedule(session_factory, item_parts, order_id, step)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.MANUAL
    assert item.status_reason == EXHAUSTED_REASON[step]
    assert item.retry_step is None
    assert item.retry_at is None
    assert [(event.to_status, event.reason) for event in events] == [
        (ItemStatus.MANUAL, EXHAUSTED_REASON[step])
    ]
    assert await outbox_rows(session_factory, ITEM_RETRY) == []


async def test_giving_up_keeps_the_uncertain_payment_reason_for_a_person_to_check(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Se a última resposta foi de pagamento incerto, o motivo é mantido porque uma pessoa precisa conferir se o banco pagou."""
    # Arrange
    order_id = await _in_step(session_factory, RetryStep.SETTLEMENT, DEFAULT_MAX_ATTEMPTS)

    # Act
    await _reschedule(
        session_factory,
        item_parts,
        order_id,
        RetryStep.SETTLEMENT,
        SettlementReasonCode.OUTCOME_UNCERTAIN,
    )

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.MANUAL
    assert item.status_reason == SettlementReasonCode.OUTCOME_UNCERTAIN


async def test_maximum_attempts_follow_the_configuration(
    item_parts: ItemParts, session_factory: SessionFactory, config: ConfigProxy
) -> None:
    """Se a empresa reduz o máximo para 2 tentativas, o débito vai para análise manual na segunda falha."""
    # Arrange
    await set_config(session_factory, config, RETRY_MAX_ATTEMPTS, 2)
    order_id = await _in_step(session_factory, RetryStep.BILL, 2)

    # Act
    await _reschedule(session_factory, item_parts, order_id, RetryStep.BILL)

    # Assert
    assert (await get_item(session_factory, order_id)).status is ItemStatus.MANUAL

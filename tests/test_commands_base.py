"""Contador de tentativas e limpeza do agendamento que os passos do item compartilham."""

import pytest
from app.commands.base import attempts_of, clear_retry
from app.models import OrderItem
from vehicle_debts_common.contracts.enums import RetryStep

from tests.support.builders import NOW

BILL_ATTEMPTS = 2
SETTLEMENT_ATTEMPTS = 4


@pytest.mark.parametrize(
    ("step", "expected"),
    [(RetryStep.BILL, BILL_ATTEMPTS), (RetryStep.SETTLEMENT, SETTLEMENT_ATTEMPTS)],
)
def test_attempts_are_counted_separately_for_the_bill_and_for_the_settlement(
    step: RetryStep, expected: int
) -> None:
    """Um débito que já teve 2 tentativas de boleto e 4 de pagamento mostra cada contagem na sua etapa."""
    # Arrange
    item = OrderItem(bill_attempts=BILL_ATTEMPTS, settlement_attempts=SETTLEMENT_ATTEMPTS)

    # Act
    attempts = attempts_of(item, step)

    # Assert
    assert attempts == expected


def test_clearing_the_retry_forgets_the_step_and_the_scheduled_time() -> None:
    """Quando o débito sai da espera, o horário e a etapa agendados são esquecidos."""
    # Arrange
    item = OrderItem(retry_step=RetryStep.BILL, retry_at=NOW)

    # Act
    clear_retry(item)

    # Assert
    assert item.retry_step is None
    assert item.retry_at is None

"""State machines of the order, the item and the payment attempt."""

import uuid
from dataclasses import dataclass, field
from datetime import datetime

import pytest
from app.domain.attempt_state import AttemptStateMachine, AttemptStatus
from app.domain.item_state import (
    ItemStateMachine,
    has_item_in_progress,
    is_final_item_status,
)
from app.domain.order_state import OrderStateMachine, resolve_order_outcome
from app.domain.state_machine import InvalidTransitionError
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus

from tests.support.builders import NOW
from tests.support.clock import ControllableNow, build_clock


@dataclass
class Holder[S]:
    """Minimal status holder (a plain object, not a stand-in of the database)."""

    status: S
    status_reason: str | None = None
    updated_at: datetime = NOW
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    debts_released: bool = False

    def release_debts(self) -> None:
        """Remembers the debts were freed."""

        self.debts_released = True


LATER = ControllableNow()


@pytest.fixture
def order_machine() -> OrderStateMachine:
    """Order state machine with the fixed clock."""

    return OrderStateMachine(build_clock(LATER))


def test_attempt_moves_and_reports_the_change() -> None:
    """Uma tentativa de pagamento pendente que o gateway aprova passa a aprovada e o motivo é guardado."""
    # Arrange
    machine = AttemptStateMachine(build_clock(LATER))
    holder = Holder(AttemptStatus.PENDENTE)

    # Act
    event = machine.transition(holder, AttemptStatus.APROVADA, "ok")

    # Assert
    assert holder.status is AttemptStatus.APROVADA
    assert holder.status_reason == "ok"
    assert holder.updated_at == LATER.value
    assert (event.from_status, event.to_status, event.reason) == ("PENDENTE", "APROVADA", "ok")
    assert event.entity_id == str(holder.id)


@pytest.mark.parametrize(
    ("origin", "target"),
    [
        (AttemptStatus.PENDENTE, AttemptStatus.APROVADA),
        (AttemptStatus.PENDENTE, AttemptStatus.RECUSADA),
        (AttemptStatus.PENDENTE, AttemptStatus.PIX_PENDENTE),
        (AttemptStatus.PENDENTE, AttemptStatus.INDISPONIVEL),
        (AttemptStatus.PIX_PENDENTE, AttemptStatus.APROVADA),
        (AttemptStatus.PIX_PENDENTE, AttemptStatus.EXPIRADA),
        (AttemptStatus.EXPIRADA, AttemptStatus.APROVADA),
    ],
)
def test_attempt_allowed_transitions(origin: AttemptStatus, target: AttemptStatus) -> None:
    """A tentativa de pagamento só anda pelos caminhos previstos, inclusive o PIX pago depois de vencido."""
    # Arrange
    machine = AttemptStateMachine(build_clock(LATER))
    holder = Holder(origin)

    # Act
    machine.transition(holder, target)

    # Assert
    assert holder.status is target


@pytest.mark.parametrize(
    ("origin", "target"),
    [
        (AttemptStatus.APROVADA, AttemptStatus.RECUSADA),
        (AttemptStatus.RECUSADA, AttemptStatus.APROVADA),
        (AttemptStatus.INDISPONIVEL, AttemptStatus.APROVADA),
        (AttemptStatus.PENDENTE, AttemptStatus.EXPIRADA),
    ],
)
def test_attempt_forbidden_transitions(origin: AttemptStatus, target: AttemptStatus) -> None:
    """Uma tentativa já encerrada não pode voltar a andar nem pular etapas."""
    # Arrange
    machine = AttemptStateMachine(build_clock(LATER))
    holder = Holder(origin)

    # Act / Assert
    with pytest.raises(InvalidTransitionError) as error:
        machine.transition(holder, target)
    assert holder.status is origin
    assert error.value.from_status == origin.value
    assert error.value.to_status == target.value
    assert error.value.entity == "PAYMENT_ATTEMPT"


@pytest.mark.parametrize("target", [OrderStatus.RECUSADO, OrderStatus.EXPIRADO])
def test_order_that_stops_being_payable_frees_its_debts(
    order_machine: OrderStateMachine, target: OrderStatus
) -> None:
    """Pedido recusado ou expirado libera os débitos para um novo pedido."""
    # Arrange
    holder = Holder(OrderStatus.AGUARDANDO_PAGAMENTO)

    # Act
    order_machine.transition(holder, target)

    # Assert
    assert holder.status is target
    assert holder.debts_released is True


def test_order_going_to_settlement_keeps_its_debts(order_machine: OrderStateMachine) -> None:
    """Pedido pago passa a ser liquidado e continua dono dos seus débitos."""
    # Arrange
    holder = Holder(OrderStatus.AGUARDANDO_PAGAMENTO)

    # Act
    order_machine.transition(holder, OrderStatus.EM_LIQUIDACAO)

    # Assert
    assert holder.debts_released is False


@pytest.mark.parametrize(
    ("origin", "target"),
    [
        (OrderStatus.EXPIRADO, OrderStatus.EM_LIQUIDACAO),
        (OrderStatus.EXPIRADO, OrderStatus.PENDENCIA_MANUAL),
        (OrderStatus.EM_LIQUIDACAO, OrderStatus.LIQUIDADO),
        (OrderStatus.EM_LIQUIDACAO, OrderStatus.PENDENCIA_MANUAL),
    ],
)
def test_order_later_transitions(
    order_machine: OrderStateMachine, origin: OrderStatus, target: OrderStatus
) -> None:
    """O pedido expirado ainda pode ser pago e o pedido em liquidação termina concluído ou em análise."""
    # Arrange
    holder = Holder(origin)

    # Act
    order_machine.transition(holder, target)

    # Assert
    assert holder.status is target


@pytest.mark.parametrize(
    ("origin", "target"),
    [
        (OrderStatus.RECUSADO, OrderStatus.EM_LIQUIDACAO),
        (OrderStatus.LIQUIDADO, OrderStatus.EM_LIQUIDACAO),
        (OrderStatus.PENDENCIA_MANUAL, OrderStatus.LIQUIDADO),
        (OrderStatus.AGUARDANDO_PAGAMENTO, OrderStatus.LIQUIDADO),
    ],
)
def test_order_forbidden_transitions(
    order_machine: OrderStateMachine, origin: OrderStatus, target: OrderStatus
) -> None:
    """Pedido encerrado não volta a andar e nenhum pedido pula direto para liquidado."""
    # Arrange
    holder = Holder(origin)

    # Act / Assert
    with pytest.raises(InvalidTransitionError, match="not allowed"):
        order_machine.transition(holder, target)
    assert holder.status is origin


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], None),
        ([ItemStatus.LIQUIDADO, ItemStatus.PRONTO], None),
        ([ItemStatus.LIQUIDADO, ItemStatus.LIQUIDADO], OrderStatus.LIQUIDADO),
        ([ItemStatus.LIQUIDADO, ItemStatus.MANUAL], OrderStatus.PENDENCIA_MANUAL),
        ([ItemStatus.MANUAL], OrderStatus.PENDENCIA_MANUAL),
    ],
)
def test_order_outcome_depends_on_the_items(
    statuses: list[ItemStatus], expected: OrderStatus | None
) -> None:
    """O pedido só termina quando todos os débitos terminam: tudo pago conclui, algum manual vai para análise."""
    # Arrange / Act
    outcome = resolve_order_outcome(statuses)

    # Assert
    assert outcome is expected


@pytest.mark.parametrize(
    ("origin", "target"),
    [
        (ItemStatus.PENDENTE, ItemStatus.GERANDO_BOLETO),
        (ItemStatus.GERANDO_BOLETO, ItemStatus.PRONTO),
        (ItemStatus.PRONTO, ItemStatus.LIQUIDANDO),
        (ItemStatus.LIQUIDANDO, ItemStatus.LIQUIDADO),
        (ItemStatus.AGENDADO, ItemStatus.PRONTO),
    ],
)
def test_item_allowed_transitions(origin: ItemStatus, target: ItemStatus) -> None:
    """Cada débito do pedido anda pelas etapas previstas: boleto, pronto, liquidando e liquidado."""
    # Arrange
    machine = ItemStateMachine(build_clock(LATER))
    holder = Holder(origin)

    # Act
    machine.transition(holder, target)

    # Assert
    assert holder.status is target


def test_item_cannot_skip_steps() -> None:
    """Um débito pendente não pode ser liquidado sem antes gerar o boleto."""
    # Arrange
    machine = ItemStateMachine(build_clock(LATER))
    holder = Holder(ItemStatus.PENDENTE)

    # Act / Assert
    with pytest.raises(InvalidTransitionError):
        machine.transition(holder, ItemStatus.LIQUIDADO)


def test_final_and_in_progress_item_statuses() -> None:
    """Débito liquidado ou manual está encerrado; boleto, pronto, liquidando e agendado estão em andamento."""
    # Arrange / Act / Assert
    assert is_final_item_status(ItemStatus.LIQUIDADO)
    assert is_final_item_status(ItemStatus.MANUAL)
    assert not is_final_item_status(ItemStatus.AGENDADO)
    assert has_item_in_progress([ItemStatus.PENDENTE, ItemStatus.AGENDADO])
    assert not has_item_in_progress([ItemStatus.PENDENTE, ItemStatus.LIQUIDADO])


def test_machine_exposes_the_matrix_it_enforces() -> None:
    """A máquina de estados informa quais mudanças de situação ela permite."""
    # Arrange
    machine = ItemStateMachine(build_clock(LATER))

    # Act
    allowed = machine.matrix.next_statuses(ItemStatus.PENDENTE)

    # Assert
    assert ItemStatus.GERANDO_BOLETO in allowed
    assert ItemStatus.LIQUIDADO not in allowed

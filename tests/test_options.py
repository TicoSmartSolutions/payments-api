"""Payment options (total, only IPVA, only fines) and the debts each one covers."""

from decimal import Decimal

import pytest
from app.domain.options import OPTION_REGISTRY, DebtTypeOption, TotalOption, order_debts
from vehicle_debts_common.contracts.enums import DebtType, PaymentOption

from tests.support.builders import (
    FINE_UPDATED,
    IPVA_UPDATED,
    TOTAL_BASE,
    build_debt,
    build_fine,
    build_ipva,
)


def test_total_option_covers_every_debt() -> None:
    """A opção total junta o IPVA e a multa e soma os valores atualizados dos dois."""
    # Arrange
    debts = [build_fine(), build_ipva()]

    # Act
    selected = TotalOption().select(debts)
    base = TotalOption().base_amount(debts)

    # Assert
    assert [debt.type for debt in selected] == [DebtType.IPVA, DebtType.MULTA]
    assert base == TOTAL_BASE


@pytest.mark.parametrize(
    ("option", "debt_type", "expected_base"),
    [
        (PaymentOption.SOMENTE_IPVA, DebtType.IPVA, IPVA_UPDATED),
        (PaymentOption.SOMENTE_MULTAS, DebtType.MULTA, FINE_UPDATED),
    ],
)
def test_single_type_option_covers_only_its_type(
    option: PaymentOption, debt_type: DebtType, expected_base: Decimal
) -> None:
    """As opções só IPVA e só multas cobram apenas os débitos do seu tipo."""
    # Arrange
    strategy = DebtTypeOption(option, debt_type)

    # Act
    selected = strategy.select([build_ipva(), build_fine()])

    # Assert
    assert [debt.type for debt in selected] == [debt_type]
    assert strategy.base_amount([build_ipva(), build_fine()]) == expected_base


def test_option_without_matching_debt_is_empty() -> None:
    """Uma opção sem nenhum débito do seu tipo não cobre nada e soma zero."""
    # Arrange
    strategy = DebtTypeOption(PaymentOption.SOMENTE_MULTAS, DebtType.MULTA)

    # Act
    selected = strategy.select([build_ipva()])

    # Assert
    assert selected == []
    assert strategy.base_amount([build_ipva()]) == Decimal("0.00")


def test_debts_are_ordered_by_due_date_then_type() -> None:
    """Os débitos são liquidados do mais antigo para o mais novo e, no mesmo dia, por tipo."""
    # Arrange
    same_day_fine = build_debt(DebtType.MULTA, due_date=build_ipva().due_date)
    debts = [build_fine(), same_day_fine, build_ipva()]

    # Act
    ordered = order_debts(debts)

    # Assert
    assert [(debt.due_date, debt.type) for debt in ordered] == [
        (build_ipva().due_date, DebtType.IPVA),
        (build_ipva().due_date, DebtType.MULTA),
        (build_fine().due_date, DebtType.MULTA),
    ]


def test_registry_lists_the_options_in_display_order() -> None:
    """As opções aparecem para o cliente na ordem total, só IPVA e só multas."""
    # Arrange / Act
    options = [strategy.option for strategy in OPTION_REGISTRY]

    # Assert
    assert options == [
        PaymentOption.TOTAL,
        PaymentOption.SOMENTE_IPVA,
        PaymentOption.SOMENTE_MULTAS,
    ]

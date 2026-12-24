"""Pricing rules of the payment methods (PIX discount and card installments with interest)."""

from decimal import Decimal

import pytest
from app.domain.methods import (
    METHOD_REGISTRY,
    CardMethod,
    CardSimulation,
    Installment,
    InvalidPaymentTermsError,
    PaymentRules,
    PixMethod,
    PixSimulation,
)
from vehicle_debts_common.contracts.enums import PaymentForm

from tests.support.builders import FINE_UPDATED, IPVA_UPDATED, TOTAL_BASE

MAX_INSTALLMENTS = 12
RULES = PaymentRules(
    pix_discount=Decimal("0.05"),
    card_monthly_interest=Decimal("0.025"),
    max_installments=MAX_INSTALLMENTS,
)


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        (TOTAL_BASE, Decimal("2238.13")),
        (IPVA_UPDATED, Decimal("1710.00")),
        (FINE_UPDATED, Decimal("528.13")),
    ],
)
def test_pix_discount_is_applied_to_each_option(base: Decimal, expected: Decimal) -> None:
    """Quem paga no PIX recebe 5% de desconto sobre o valor da opção escolhida."""
    # Arrange
    method = PixMethod()

    # Act
    simulation = method.simulate(base, RULES)

    # Assert
    assert simulation == PixSimulation(total_with_discount=expected)


def test_pix_ignores_installments() -> None:
    """No PIX não existe parcelamento, então o valor cobrado é o mesmo com ou sem parcelas."""
    # Arrange
    method = PixMethod()

    # Act
    charged = method.charge_amount(TOTAL_BASE, RULES, installments=6)

    # Assert
    assert charged == Decimal("2238.13")


@pytest.mark.parametrize(
    ("base", "quantity", "expected"),
    [
        (TOTAL_BASE, 1, Decimal("2414.83")),
        (TOTAL_BASE, 6, Decimal("455.36")),
        (TOTAL_BASE, 12, Decimal("264.04")),
        (IPVA_UPDATED, 1, Decimal("1845.00")),
        (IPVA_UPDATED, 6, Decimal("347.91")),
        (IPVA_UPDATED, 12, Decimal("201.73")),
        (FINE_UPDATED, 1, Decimal("569.83")),
        (FINE_UPDATED, 6, Decimal("107.45")),
        (FINE_UPDATED, 12, Decimal("62.31")),
    ],
)
def test_card_installment_has_compound_interest(
    base: Decimal, quantity: int, expected: Decimal
) -> None:
    """No cartão cada parcela leva juros de 2,5% ao mês compostos, inclusive em uma parcela só."""
    # Arrange
    method = CardMethod()

    # Act
    simulation = method.simulate(base, RULES)

    # Assert
    assert isinstance(simulation, CardSimulation)
    assert Installment(quantity, expected) in simulation.installments


def test_card_simulation_lists_every_quantity_up_to_the_maximum() -> None:
    """A simulação do cartão oferece de 1 até 12 parcelas, na ordem."""
    # Arrange
    method = CardMethod()

    # Act
    simulation = method.simulate(TOTAL_BASE, RULES)

    # Assert
    assert [item.quantity for item in simulation.installments] == list(range(1, 13))


def test_card_charge_is_the_installment_times_the_quantity() -> None:
    """O valor cobrado no cartão é a parcela já arredondada multiplicada pela quantidade."""
    # Arrange
    method = CardMethod()

    # Act
    charged = method.charge_amount(TOTAL_BASE, RULES, installments=6)

    # Assert
    assert charged == Decimal("455.36") * 6


@pytest.mark.parametrize("installments", [None, True, "6", 6.0, 0, 13, -1])
def test_card_rejects_installments_outside_the_rules(installments: object) -> None:
    """Pagamento no cartão sem parcelas válidas (de 1 a 12) é recusado."""
    # Arrange
    method = CardMethod()

    # Act / Assert
    with pytest.raises(InvalidPaymentTermsError):
        method.charge_amount(TOTAL_BASE, RULES, installments)  # type: ignore[arg-type]


def test_registry_shows_pix_before_card() -> None:
    """As formas de pagamento aparecem para o cliente primeiro PIX e depois cartão."""
    # Arrange / Act
    forms = [method.form for method in METHOD_REGISTRY]

    # Assert
    assert forms == [PaymentForm.PIX, PaymentForm.CARTAO_CREDITO]

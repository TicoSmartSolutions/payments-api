"""Payment option strategies (RN-7): ``TOTAL``, ``SOMENTE_IPVA`` and ``SOMENTE_MULTAS``.

Each option decides which debts it covers; a new option is a new strategy plus one
registration, without touching the others. An option only exists for a search when at least
one debt matches it. The base of every option is the sum of the *updated* amounts (RN-7).
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable
from decimal import Decimal
from typing import Final

from vehicle_debts_common.contracts.debts import InternalDebt
from vehicle_debts_common.contracts.enums import DebtType, PaymentOption
from vehicle_debts_common.money import quantize_money

from app.domain.registry import StrategyRegistry


def order_debts(debts: Iterable[InternalDebt]) -> list[InternalDebt]:
    """Sorts debts by due date, then type: the order items are settled (RN-14)."""

    return sorted(debts, key=lambda debt: (debt.due_date, debt.type.value))


class PaymentOptionStrategy(ABC):
    """Which debts an option pays."""

    option: PaymentOption

    @abstractmethod
    def matches(self, debt: InternalDebt) -> bool:
        """Returns whether the debt is covered by this option."""

    def select(self, debts: Iterable[InternalDebt]) -> list[InternalDebt]:
        """Returns the covered debts in settlement order (empty when the option does not apply)."""

        return order_debts(debt for debt in debts if self.matches(debt))

    def base_amount(self, debts: Iterable[InternalDebt]) -> Decimal:
        """Returns the sum of the updated amounts of the covered debts (2 places)."""

        total = sum((debt.updated_amount for debt in self.select(debts)), Decimal(0))

        return quantize_money(total)


class TotalOption(PaymentOptionStrategy):
    """Every debt of the search."""

    option = PaymentOption.TOTAL

    def matches(self, debt: InternalDebt) -> bool:
        """Every debt is covered."""

        return True


class DebtTypeOption(PaymentOptionStrategy):
    """Base of the options that cover a single debt type."""

    def __init__(self, option: PaymentOption, debt_type: DebtType) -> None:
        """Creates the option.

        Args:
            option: The option this strategy implements.
            debt_type: The only debt type it covers.
        """

        self.option = option
        self._debt_type = debt_type

    def matches(self, debt: InternalDebt) -> bool:
        """Returns whether the debt has the option's type."""

        return debt.type is self._debt_type


OPTION_REGISTRY: Final[StrategyRegistry[PaymentOption, PaymentOptionStrategy]] = StrategyRegistry(
    "payment option"
)
"""Options in the order they are shown to the customer."""

OPTION_REGISTRY.register(PaymentOption.TOTAL, TotalOption())
OPTION_REGISTRY.register(
    PaymentOption.SOMENTE_IPVA, DebtTypeOption(PaymentOption.SOMENTE_IPVA, DebtType.IPVA)
)
OPTION_REGISTRY.register(
    PaymentOption.SOMENTE_MULTAS, DebtTypeOption(PaymentOption.SOMENTE_MULTAS, DebtType.MULTA)
)

"""Payment method strategies (RN-8, RN-9): PIX with discount and credit card with compound interest.

Each method simulates its price for a base amount and computes the amount actually charged. A
new method is a new strategy plus one registration. Money is always ``Decimal``; only the final
result of each formula is rounded (half up, 2 places).

    PIX:    total = base x (1 - discount)
    Card:   installment = base x (1 + monthly_interest)^n / n      (also for n = 1)
            charged     = installment x n
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from vehicle_debts_common.contracts.enums import PaymentForm
from vehicle_debts_common.money import quantize_money

from app.domain.registry import StrategyRegistry

MIN_INSTALLMENTS: Final = 1


class InvalidPaymentTermsError(ValueError):
    """Raised when the installments do not fit the payment method rules."""


@dataclass(frozen=True, slots=True)
class PaymentRules:
    """Payment rules read from the configuration (section 9.5).

    Attributes:
        pix_discount: PIX discount as a fraction (``0.05`` is 5%).
        card_monthly_interest: Compound monthly interest of the card (``0.025`` is 2.5%).
        max_installments: Maximum number of card installments.
    """

    pix_discount: Decimal
    card_monthly_interest: Decimal
    max_installments: int


@dataclass(frozen=True, slots=True)
class Installment:
    """One card installment option: ``quantity`` payments of ``amount`` each."""

    quantity: int
    amount: Decimal


@dataclass(frozen=True, slots=True)
class PixSimulation:
    """PIX price of an option."""

    total_with_discount: Decimal


@dataclass(frozen=True, slots=True)
class CardSimulation:
    """Card installments of an option, from 1x up to the maximum."""

    installments: tuple[Installment, ...]


type MethodSimulation = PixSimulation | CardSimulation


class PaymentMethodStrategy(ABC):
    """Pricing rules of one payment form."""

    form: PaymentForm

    @abstractmethod
    def simulate(self, base_amount: Decimal, rules: PaymentRules) -> MethodSimulation:
        """Returns the price of the method for the base amount (what the app shows)."""

    @abstractmethod
    def charge_amount(
        self, base_amount: Decimal, rules: PaymentRules, installments: int | None = None
    ) -> Decimal:
        """Returns the total amount charged to the customer.

        Raises:
            InvalidPaymentTermsError: If the installments do not fit the method.
        """


class PixMethod(PaymentMethodStrategy):
    """PIX: discount over the base amount (RN-8)."""

    form = PaymentForm.PIX

    def simulate(self, base_amount: Decimal, rules: PaymentRules) -> PixSimulation:
        """Returns the base amount with the PIX discount."""

        return PixSimulation(total_with_discount=self.charge_amount(base_amount, rules))

    def charge_amount(
        self, base_amount: Decimal, rules: PaymentRules, installments: int | None = None
    ) -> Decimal:
        """Returns the discounted total; PIX has no installments, so they are ignored."""

        return quantize_money(base_amount * (Decimal(1) - rules.pix_discount))


class CardMethod(PaymentMethodStrategy):
    """Credit card: compound monthly interest, from 1x up to the maximum (RN-9)."""

    form = PaymentForm.CARTAO_CREDITO

    def simulate(self, base_amount: Decimal, rules: PaymentRules) -> CardSimulation:
        """Returns the installment amount for every quantity from 1 to the maximum."""

        return CardSimulation(
            installments=tuple(
                Installment(quantity, self.installment_amount(base_amount, rules, quantity))
                for quantity in range(MIN_INSTALLMENTS, rules.max_installments + 1)
            )
        )

    def charge_amount(
        self, base_amount: Decimal, rules: PaymentRules, installments: int | None = None
    ) -> Decimal:
        """Returns ``installment x n``, the total charged on the card."""

        quantity = self._validated_quantity(installments, rules)

        return self.installment_amount(base_amount, rules, quantity) * quantity

    def installment_amount(
        self, base_amount: Decimal, rules: PaymentRules, quantity: int
    ) -> Decimal:
        """Returns ``base x (1 + interest)^n / n`` rounded once, at the end."""

        factor = (Decimal(1) + rules.card_monthly_interest) ** quantity

        return quantize_money(base_amount * factor / quantity)

    @staticmethod
    def _validated_quantity(installments: int | None, rules: PaymentRules) -> int:
        """Checks the installments are an integer between 1 and the maximum."""

        if isinstance(installments, bool) or not isinstance(installments, int):
            raise InvalidPaymentTermsError("Card payments require the number of installments.")

        if not MIN_INSTALLMENTS <= installments <= rules.max_installments:
            raise InvalidPaymentTermsError(
                f"Installments must be between {MIN_INSTALLMENTS} and {rules.max_installments}."
            )

        return installments


METHOD_REGISTRY: Final[StrategyRegistry[PaymentForm, PaymentMethodStrategy]] = StrategyRegistry(
    "payment method"
)
"""Methods in the order they are shown to the customer."""

METHOD_REGISTRY.register(PaymentForm.PIX, PixMethod())
METHOD_REGISTRY.register(PaymentForm.CARTAO_CREDITO, CardMethod())

"""Prices an order for the payment method the customer chose (RN-9)."""

from decimal import Decimal

from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import PaymentForm

from app.config import load_payment_rules
from app.domain.methods import METHOD_REGISTRY, InvalidPaymentTermsError, PaymentMethodStrategy
from app.domain.registry import StrategyRegistry
from app.errors import InvalidPaymentError
from app.services.payment_request import PaymentRequest


class PaymentPricer:
    """Returns what the customer pays: PIX with discount, or card installments times quantity."""

    def __init__(
        self,
        config: ConfigProxy,
        methods: StrategyRegistry[PaymentForm, PaymentMethodStrategy] = METHOD_REGISTRY,
    ) -> None:
        """Creates the pricer.

        Args:
            config: Configuration (discount, interest, maximum installments).
            methods: Registry of payment methods (replaceable in tests).
        """

        self._config = config
        self._methods = methods

    def price(self, base_amount: Decimal, payment: PaymentRequest, protocol_id: str) -> Decimal:
        """Returns the total charged with the payment method.

        Raises:
            InvalidPaymentError: If the installments do not fit the method rules (422).
        """

        rules = load_payment_rules(self._config)
        method = self._methods.get(payment.form)
        try:
            return method.charge_amount(base_amount, rules, payment.installments)
        except InvalidPaymentTermsError as error:
            raise InvalidPaymentError(protocol_id) from error

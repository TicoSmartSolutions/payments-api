"""Simulation use case (RF-11): the payment options of a search, priced by every method.

Facade over the search loader, the option strategies and the method strategies, so the route
only asks "simulate this protocol". The customer never sends amounts: they come from the
search stored by ``debts-search-api`` (RN-11).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import PaymentForm, PaymentOption

from app.config import load_payment_rules
from app.domain.methods import METHOD_REGISTRY, MethodSimulation, PaymentMethodStrategy
from app.domain.options import OPTION_REGISTRY, PaymentOptionStrategy
from app.domain.registry import StrategyRegistry
from app.services.valid_search import ValidSearchLoader


@dataclass(frozen=True, slots=True)
class SimulatedOption:
    """One payment option with its base amount and the price in every payment method."""

    option: PaymentOption
    base_amount: Decimal
    methods: Mapping[PaymentForm, MethodSimulation]


class SimulationFacade:
    """Simulates the payment options of a search."""

    def __init__(
        self,
        search_loader: ValidSearchLoader,
        config: ConfigProxy,
        options: StrategyRegistry[PaymentOption, PaymentOptionStrategy] = OPTION_REGISTRY,
        methods: StrategyRegistry[PaymentForm, PaymentMethodStrategy] = METHOD_REGISTRY,
    ) -> None:
        """Creates the facade.

        Args:
            search_loader: Loads a valid search by protocol.
            config: Configuration (PIX discount, card interest, maximum installments).
            options: Registry of payment options (replaceable in tests).
            methods: Registry of payment methods (replaceable in tests).
        """

        self._search_loader = search_loader
        self._config = config
        self._options = options
        self._methods = methods

    async def simulate(self, protocol_id: str) -> list[SimulatedOption]:
        """Returns the options of the search; an option without matching debts is omitted.

        Raises:
            SearchNotFoundError: Unknown protocol.
            SearchPendingError: The search is still running.
            SearchFailedError: The search ended with an error.
            SearchExpiredError: The search is older than its validity.
            UpstreamUnavailableError: ``debts-search-api`` is unavailable.
        """

        search = await self._search_loader.load(protocol_id)
        rules = load_payment_rules(self._config)

        simulated: list[SimulatedOption] = []
        for option in self._options:
            if not option.select(search.debts):
                continue

            base_amount = option.base_amount(search.debts)
            methods = {method.form: method.simulate(base_amount, rules) for method in self._methods}
            simulated.append(SimulatedOption(option.option, base_amount, methods))

        return simulated

"""Registry of strategies: registration order, lookup and protection against duplicates."""

import pytest
from app.domain.registry import StrategyRegistry, UnknownStrategyError
from vehicle_debts_common.contracts.enums import PaymentForm

PIX_STRATEGY = "pix-strategy"
CARD_STRATEGY = "card-strategy"


def _registry() -> StrategyRegistry[PaymentForm, str]:
    registry: StrategyRegistry[PaymentForm, str] = StrategyRegistry("payment method")
    registry.register(PaymentForm.PIX, PIX_STRATEGY)

    return registry


def test_registered_strategy_is_found_by_its_key() -> None:
    """Uma forma de pagamento cadastrada é encontrada pela sua chave."""
    # Arrange
    registry = _registry()

    # Act
    found = registry.get(PaymentForm.PIX)

    # Assert
    assert found == PIX_STRATEGY


def test_registry_keeps_the_registration_order_and_size() -> None:
    """As estratégias continuam na ordem em que foram cadastradas."""
    # Arrange
    registry = _registry()
    registry.register(PaymentForm.CARTAO_CREDITO, CARD_STRATEGY)

    # Act
    listed = list(registry)

    # Assert
    assert listed == [PIX_STRATEGY, CARD_STRATEGY]
    assert len(registry) == 2


def test_registering_the_same_key_twice_is_refused() -> None:
    """Cadastrar duas vezes a mesma forma de pagamento é recusado para não esconder um erro."""
    # Arrange
    registry = _registry()

    # Act / Assert
    with pytest.raises(ValueError, match="already registered"):
        registry.register(PaymentForm.PIX, CARD_STRATEGY)


def test_unknown_key_is_reported() -> None:
    """Pedir uma forma de pagamento que não existe avisa que ela é desconhecida."""
    # Arrange
    registry = _registry()

    # Act / Assert
    with pytest.raises(UnknownStrategyError, match="Unknown payment method"):
        registry.get(PaymentForm.CARTAO_CREDITO)

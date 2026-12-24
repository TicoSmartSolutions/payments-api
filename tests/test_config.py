"""Environment settings, configuration keys and the payment rules read from them."""

from decimal import Decimal

import pytest
from app.config import (
    CARD_MAX_INSTALLMENTS,
    CARD_MONTHLY_INTEREST,
    CONFIG_KEYS,
    CONSULTATION_VALIDITY_SECONDS,
    ORDER_EXPIRY_MINUTES,
    PIX_DISCOUNT,
    RECONCILE_DELAYS_SECONDS,
    RETRY_DELAYS_SECONDS,
    RETRY_MAX_ATTEMPTS,
    Settings,
    SettingsError,
    load_payment_rules,
)
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.db import SessionFactory

from tests.support.config import set_config

ENVIRONMENT = {
    "DATABASE_URL": "postgresql+asyncpg://user:secret-password@db/payments",
    "DEBTS_SEARCH_URL": "http://debts-search",
    "CHECKOUT_URL": "http://checkout",
}


def test_settings_are_read_from_the_environment() -> None:
    """O serviço lê o endereço do banco, da consulta de débitos e do checkout do ambiente."""
    # Arrange / Act
    settings = Settings.from_env(ENVIRONMENT)

    # Assert
    assert settings.database_url == ENVIRONMENT["DATABASE_URL"]
    assert settings.debts_search_url == "http://debts-search"
    assert settings.checkout_url == "http://checkout"


def test_settings_from_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sem um ambiente informado, o serviço usa as variáveis do próprio processo."""
    # Arrange
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)

    # Act
    settings = Settings.from_env()

    # Assert
    assert settings.checkout_url == "http://checkout"


def test_settings_do_not_show_the_database_password() -> None:
    """Ao imprimir as configurações, a senha do banco não aparece."""
    # Arrange
    settings = Settings.from_env(ENVIRONMENT)

    # Act
    shown = repr(settings)

    # Assert
    assert "secret-password" not in shown


@pytest.mark.parametrize("name", list(ENVIRONMENT))
@pytest.mark.parametrize("blank", [None, "", "   "])
def test_settings_require_every_variable(name: str, blank: str | None) -> None:
    """O serviço não sobe quando falta (ou está em branco) algum endereço obrigatório."""
    # Arrange
    environment = {key: value for key, value in ENVIRONMENT.items() if key != name}
    if blank is not None:
        environment[name] = blank

    # Act / Assert
    with pytest.raises(SettingsError, match=name):
        Settings.from_env(environment)


def test_defaults_before_loading_the_table(config: ConfigProxy) -> None:
    """Enquanto a configuração não é lida do banco, valem os valores padrão do negócio."""
    # Arrange / Act
    values = {key.name: config.get(key) for key in CONFIG_KEYS}

    # Assert
    assert values == {
        CONSULTATION_VALIDITY_SECONDS.name: 1800,
        PIX_DISCOUNT.name: Decimal("0.05"),
        CARD_MONTHLY_INTEREST.name: Decimal("0.025"),
        CARD_MAX_INSTALLMENTS.name: 12,
        ORDER_EXPIRY_MINUTES.name: 30,
        RETRY_MAX_ATTEMPTS.name: 5,
        RETRY_DELAYS_SECONDS.name: (30, 120, 600, 1800),
        RECONCILE_DELAYS_SECONDS.name: (60, 120, 300, 600),
    }


async def test_payment_rules_follow_the_stored_configuration(
    session_factory: SessionFactory, config: ConfigProxy
) -> None:
    """Quando o negócio altera o desconto do PIX, os próximos preços já usam o novo desconto."""
    # Arrange
    await set_config(session_factory, config, PIX_DISCOUNT, Decimal("0.10"))

    # Act
    rules = load_payment_rules(config)

    # Assert
    assert rules.pix_discount == Decimal("0.10")
    assert rules.card_monthly_interest == Decimal("0.025")
    assert rules.max_installments == 12

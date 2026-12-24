"""Environment settings and database-backed configuration keys of payments-api (RN-10).

Environment variables are infrastructure (URLs). Business values (validity of the search,
PIX discount, card interest, installments, order expiry and retry waits) are ``ConfigKey``
constants with the code defaults of section 9.5, stored in the PostgreSQL ``app_config`` table
and served from memory by the shared ``ConfigProxy``.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Self

from vehicle_debts_common.config_proxy import (
    ConfigKey,
    ConfigProxy,
    decimal_key,
    int_key,
    int_list_key,
)

from app.domain.methods import PaymentRules

CONSULTATION_VALIDITY_SECONDS: Final = int_key("consultation.validity_seconds", 1800, minimum=1)
PIX_DISCOUNT: Final = decimal_key(
    "pix.discount", Decimal("0.05"), minimum=Decimal(0), maximum=Decimal(1)
)
CARD_MONTHLY_INTEREST: Final = decimal_key(
    "card.monthly_interest", Decimal("0.025"), minimum=Decimal(0), maximum=Decimal(1)
)
CARD_MAX_INSTALLMENTS: Final = int_key("card.max_installments", 12, minimum=1, maximum=60)
ORDER_EXPIRY_MINUTES: Final = int_key("order.expiry_minutes", 30, minimum=1)
RETRY_MAX_ATTEMPTS: Final = int_key("retry.max_attempts", 5, minimum=1)
RETRY_DELAYS_SECONDS: Final = int_list_key("retry.delays_seconds", (30, 120, 600, 1800), minimum=1)
# The first wait must exceed the longest payments -> checkout call (~15 s); the last one repeats.
RECONCILE_DELAYS_SECONDS: Final = int_list_key(
    "reconcile.delays_seconds", (60, 120, 300, 600), minimum=1
)

CONFIG_KEYS: Final[tuple[ConfigKey, ...]] = (
    CONSULTATION_VALIDITY_SECONDS,
    PIX_DISCOUNT,
    CARD_MONTHLY_INTEREST,
    CARD_MAX_INSTALLMENTS,
    ORDER_EXPIRY_MINUTES,
    RETRY_MAX_ATTEMPTS,
    RETRY_DELAYS_SECONDS,
    RECONCILE_DELAYS_SECONDS,
)
"""Every key the service reads; seeded with its default on startup."""


class SettingsError(ValueError):
    """Raised when a required environment variable is missing."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Infrastructure settings read from the environment.

    Attributes:
        database_url: PostgreSQL URL (contains the password: never log it).
        debts_search_url: Base URL of ``debts-search-api``.
        checkout_url: Base URL of ``checkout`` (card gateway and charges).
    """

    database_url: str
    debts_search_url: str
    checkout_url: str

    def __repr__(self) -> str:
        """Hides the database URL, which carries the password."""

        return f"Settings(debts_search_url={self.debts_search_url!r})"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Self:
        """Reads the settings.

        Args:
            environ: Environment mapping. ``None`` uses ``os.environ``.

        Raises:
            SettingsError: If ``DATABASE_URL``, ``DEBTS_SEARCH_URL`` or ``CHECKOUT_URL`` is
                missing.
        """

        env = os.environ if environ is None else environ

        return cls(
            database_url=_required(env, "DATABASE_URL"),
            debts_search_url=_required(env, "DEBTS_SEARCH_URL"),
            checkout_url=_required(env, "CHECKOUT_URL"),
        )


def _required(env: Mapping[str, str], name: str) -> str:
    """Returns a required, non-blank variable."""

    value = (env.get(name) or "").strip()
    if not value:
        raise SettingsError(f"The environment variable {name} is required.")

    return value


def load_payment_rules(config: ConfigProxy) -> PaymentRules:
    """Builds a consistent snapshot of the payment rules from the in-memory configuration."""

    return PaymentRules(
        pix_discount=config.get(PIX_DISCOUNT),
        card_monthly_interest=config.get(CARD_MONTHLY_INTEREST),
        max_installments=config.get(CARD_MAX_INSTALLMENTS),
    )

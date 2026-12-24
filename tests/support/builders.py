"""Builders of the data the tests feed to the services: searches, debts and checkout answers.

The default numbers are the acceptance values of the plan (business date 2024-05-10): an IPVA of
1500.00 that becomes 1800.00 and a fine of 300.50 that becomes 555.93 (total 2355.93).
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final

import httpx
from vehicle_debts_common.contracts.checkout import CheckoutResponse
from vehicle_debts_common.contracts.debts import InternalDebt, InternalSearchResponse
from vehicle_debts_common.contracts.enums import CheckoutStatus, DebtType, SearchStatus

REFERENCE_DATE: Final = date(2024, 5, 10)
NOW: Final = datetime(2024, 5, 10, 12, 0, tzinfo=UTC)
PROTOCOL: Final = "PROTO-0001"
OTHER_PROTOCOL: Final = "PROTO-0002"
PLATE: Final = "ABC1D23"
FETCHER: Final = "fetcher-a"
FAMILY: Final = "family-a"
IPVA_DUE_DATE: Final = date(2024, 1, 31)
FINE_DUE_DATE: Final = date(2024, 3, 15)

IPVA_ORIGINAL: Final = Decimal("1500.00")
IPVA_UPDATED: Final = Decimal("1800.00")
FINE_ORIGINAL: Final = Decimal("300.50")
FINE_UPDATED: Final = Decimal("555.93")
TOTAL_BASE: Final = Decimal("2355.93")

DEFAULT_GATEWAY: Final = "gateway-a"
NEXT_GATEWAY: Final = "gateway-b"
CARD_TOKEN: Final = "tok_secret_card_token"
PIX_CODE: Final = "00020126pix-copia-e-cola"
PROVIDER_AGE: Final = timedelta(minutes=5)


def build_debt(
    debt_type: DebtType = DebtType.IPVA,
    *,
    original: Decimal = IPVA_ORIGINAL,
    updated: Decimal = IPVA_UPDATED,
    due_date: date = IPVA_DUE_DATE,
) -> InternalDebt:
    """Builds a debt of the internal search response."""

    return InternalDebt(
        type=debt_type,
        original_amount=original,
        updated_amount=updated,
        due_date=due_date,
        days_overdue=(REFERENCE_DATE - due_date).days,
        fetcher=FETCHER,
        family=FAMILY,
    )


def build_ipva() -> InternalDebt:
    """The IPVA of the acceptance numbers (1500.00 -> 1800.00)."""

    return build_debt(DebtType.IPVA)


def build_fine() -> InternalDebt:
    """The fine of the acceptance numbers (300.50 -> 555.93)."""

    return build_debt(
        DebtType.MULTA, original=FINE_ORIGINAL, updated=FINE_UPDATED, due_date=FINE_DUE_DATE
    )


def build_search(
    *,
    protocol: str = PROTOCOL,
    plate: str = PLATE,
    status: SearchStatus = SearchStatus.CONCLUIDA,
    provider_responded_at: datetime | None = NOW - PROVIDER_AGE,
    debts: list[InternalDebt] | None = None,
) -> InternalSearchResponse:
    """Builds a finished search with the IPVA and the fine, unless told otherwise."""

    return InternalSearchResponse(
        protocolo=protocol,
        placa=plate,
        status=status,
        provider_responded_at=provider_responded_at,
        debts=[build_ipva(), build_fine()] if debts is None else debts,
    )


def json_response(
    body: dict[str, object] | InternalSearchResponse | CheckoutResponse,
    status_code: int = httpx.codes.OK,
) -> httpx.Response:
    """Wraps a contract (or a dict) as a JSON HTTP response."""

    content = body if isinstance(body, dict) else body.to_data()

    return httpx.Response(status_code, json=content)


def approved(gateway: str = DEFAULT_GATEWAY, payment_id: str = "pay-approved") -> httpx.Response:
    """Checkout answer: charge approved."""

    return json_response(
        CheckoutResponse(
            status=CheckoutStatus.APPROVED, gateway=gateway, gateway_payment_id=payment_id
        )
    )


def pending_pix(
    gateway: str = "pix-gateway",
    payment_id: str = "pay-pix",
    expires_at: datetime = NOW + timedelta(minutes=30),
) -> httpx.Response:
    """Checkout answer: PIX issued, waiting for the payment."""

    return json_response(
        CheckoutResponse(
            status=CheckoutStatus.PENDING_PIX,
            gateway=gateway,
            gateway_payment_id=payment_id,
            pix_code=PIX_CODE,
            expires_at=expires_at,
        )
    )


def declined(
    reason: str = "antifraud_denied",
    gateway: str = DEFAULT_GATEWAY,
    payment_id: str | None = "pay-declined",
) -> httpx.Response:
    """Checkout answer: payment declined."""

    return json_response(
        CheckoutResponse(
            status=CheckoutStatus.DECLINED,
            gateway=gateway,
            gateway_payment_id=payment_id,
            reason=reason,
        )
    )


def gateway_unavailable(
    next_gateway: str | None = NEXT_GATEWAY,
    reason: str | None = None,
    gateway: str = DEFAULT_GATEWAY,
) -> httpx.Response:
    """Checkout answer: the card gateway is unavailable (the app may tokenize on another)."""

    return json_response(
        CheckoutResponse(
            status=CheckoutStatus.GATEWAY_UNAVAILABLE,
            gateway=gateway,
            next_gateway=next_gateway,
            reason=reason,
        )
    )

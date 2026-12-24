"""Reason codes of status changes and the messages the customer sees (``motivo``).

Reasons are stored and logged as stable ``snake_case`` codes (the checkout sends them too). The
public API never shows a code: ``customer_message`` turns it into PT-BR text, and an unknown code
(for example a new checkout reason) becomes the generic fallback of the place where it is shown,
so a technical detail never reaches the customer.
"""

from typing import Final


class ReasonCode:
    """Codes written by payments-api itself (other services' codes are plain strings)."""

    ORDER_EXPIRED: Final = "order_expired"
    PAID_AFTER_EXPIRY: Final = "paid_after_expiry"
    DEBT_IN_ANOTHER_ORDER: Final = "debt_in_another_order"
    CHECKOUT_UNAVAILABLE: Final = "checkout_unavailable"
    CHECKOUT_REJECTED: Final = "checkout_rejected"
    PAYMENT_PROCESSING: Final = "payment_processing"
    PAYMENT_OUTCOME_UNKNOWN: Final = "payment_outcome_unknown"
    """Sent by the checkout when the gateway may have charged; the attempt must stay open."""
    CHARGE_NOT_FOUND: Final = "charge_not_found"
    """Sent by the checkout lookup when no gateway has the charge: nothing was charged."""
    BILL_AMOUNT_CHANGED: Final = "bill_amount_changed"
    BILL_ALREADY_PAID: Final = "bill_already_paid"
    BILL_PROVIDER_UNAVAILABLE: Final = "bill_provider_unavailable"
    BILL_ATTEMPTS_EXHAUSTED: Final = "bill_attempts_exhausted"
    SETTLEMENT_RESCHEDULED: Final = "settlement_rescheduled"
    SETTLEMENT_ATTEMPTS_EXHAUSTED: Final = "settlement_attempts_exhausted"
    ITEMS_NEED_REVIEW: Final = "items_need_review"


class SettlementReasonCode:
    """Codes published by the settlement worker (``payment-strategies``) that this service reads."""

    BANK_CLOSED: Final = "bank_closed"
    BANK_UNAVAILABLE: Final = "bank_unavailable"
    OUTCOME_UNCERTAIN: Final = "payment_outcome_uncertain"


KEPT_WHEN_ATTEMPTS_EXHAUSTED: Final = frozenset({SettlementReasonCode.OUTCOME_UNCERTAIN})
"""Reasons that must survive an exhausted retry: a person has to check whether the bank paid."""


CUSTOMER_MESSAGES: Final[dict[str, str]] = {
    ReasonCode.ORDER_EXPIRED: "O pedido expirou porque o pagamento não foi confirmado a tempo.",
    ReasonCode.PAID_AFTER_EXPIRY: "Pagamento confirmado depois da expiração do pedido.",
    ReasonCode.DEBT_IN_ANOTHER_ORDER: (
        "O pagamento foi confirmado depois da expiração e um dos débitos já está em outro "
        "pedido. Nossa equipe vai analisar o caso."
    ),
    ReasonCode.CHECKOUT_UNAVAILABLE: (
        "O serviço de pagamento está indisponível no momento. Tente novamente."
    ),
    ReasonCode.CHECKOUT_REJECTED: "Não foi possível processar o pagamento. Tente novamente.",
    ReasonCode.PAYMENT_PROCESSING: (
        "Estamos confirmando o pagamento. Acompanhe a situação por esta tela."
    ),
    ReasonCode.CHARGE_NOT_FOUND: (
        "Não houve cobrança na tentativa anterior. Você pode pagar novamente."
    ),
    ReasonCode.BILL_AMOUNT_CHANGED: (
        "O valor deste débito mudou no órgão responsável. Nossa equipe vai analisar o caso."
    ),
    ReasonCode.BILL_ALREADY_PAID: (
        "Este débito já consta como pago no órgão responsável. Nossa equipe vai analisar o caso."
    ),
    ReasonCode.BILL_PROVIDER_UNAVAILABLE: (
        "O órgão responsável está indisponível. Vamos tentar de novo automaticamente."
    ),
    ReasonCode.BILL_ATTEMPTS_EXHAUSTED: (
        "Não conseguimos gerar o boleto deste débito. Nossa equipe vai analisar o caso."
    ),
    ReasonCode.SETTLEMENT_RESCHEDULED: "O pagamento deste débito foi reagendado.",
    ReasonCode.SETTLEMENT_ATTEMPTS_EXHAUSTED: (
        "Não conseguimos pagar este débito após várias tentativas. "
        "Nossa equipe vai analisar o caso."
    ),
    ReasonCode.ITEMS_NEED_REVIEW: "Ao menos um débito precisa da análise da nossa equipe.",
    SettlementReasonCode.BANK_CLOSED: (
        "O banco está fora do horário. O pagamento será feito no próximo horário disponível."
    ),
    SettlementReasonCode.BANK_UNAVAILABLE: (
        "O banco está indisponível. Vamos tentar de novo automaticamente."
    ),
    SettlementReasonCode.OUTCOME_UNCERTAIN: (
        "Estamos confirmando o pagamento deste débito com o banco."
    ),
    "antifraud_denied": "O pagamento não foi aprovado pela análise de segurança.",
    "antifraud_review_unresolved": "O pagamento não foi aprovado pela análise de segurança.",
    "antifraud_unavailable": (
        "A análise de segurança está indisponível no momento. Tente novamente."
    ),
}
"""Customer text by reason code. A new reason is a new entry here."""

DECLINED_FALLBACK: Final = "O pagamento não foi aprovado."
UNAVAILABLE_FALLBACK: Final = "O gateway de pagamento está indisponível. Tente novamente."
ITEM_FALLBACK: Final = "Não foi possível liquidar este débito. Nossa equipe vai analisar o caso."
ORDER_FALLBACK: Final = "O pedido precisa de análise da nossa equipe."


def customer_message(code: str | None, fallback: str) -> str | None:
    """Returns the customer text of a reason code.

    Args:
        code: Stored reason code, or ``None`` when there is no reason.
        fallback: Text shown when the code is unknown.

    Returns:
        ``None`` without a code; the mapped text for a known code; the fallback otherwise.
    """

    if not code:
        return None

    return CUSTOMER_MESSAGES.get(code, fallback)

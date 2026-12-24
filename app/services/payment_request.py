"""Payment data of a customer request and the fingerprint of its idempotent body (RF-13).

``PaymentRequest`` is what the customer sends in ``pagamento``. The card token is the only secret:
it lives in this object (``repr`` hidden), goes to the checkout and is never stored or logged
(RN-22). ``request_fingerprint`` identifies *what was asked* so the same ``Idempotency-Key`` with a
different body can be rejected; only a hash of the token takes part in it.
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Final

from vehicle_debts_common.contracts.enums import PaymentForm

FINGERPRINT_SEPARATORS: Final = (",", ":")


@dataclass(frozen=True, slots=True)
class PaymentRequest:
    """How the customer wants to pay.

    Attributes:
        form: PIX or credit card.
        installments: Card installments (``None`` for PIX).
        gateway: Card gateway the token belongs to (``None`` for PIX).
        card_token: Gateway token of the card (``None`` for PIX); never stored.
    """

    form: PaymentForm
    installments: int | None = None
    gateway: str | None = None
    card_token: str | None = field(default=None, repr=False)

    @classmethod
    def create(
        cls,
        form: PaymentForm,
        installments: int | None = None,
        gateway: str | None = None,
        card_token: str | None = None,
    ) -> "PaymentRequest":
        """Builds the request, dropping the card fields a PIX payment does not use."""

        if form is PaymentForm.PIX:
            return cls(form=form)

        return cls(form=form, installments=installments, gateway=gateway, card_token=card_token)

    def fingerprint_parts(self) -> dict[str, Any]:
        """Returns the fields that identify this payment, with the token reduced to a hash."""

        token_hash = (
            hashlib.sha256(self.card_token.encode()).hexdigest()
            if self.card_token is not None
            else None
        )

        return {
            "form": self.form.value,
            "installments": self.installments,
            "gateway": self.gateway,
            "card_token_sha256": token_hash,
        }


def request_fingerprint(scope: str, **parts: Any) -> str:
    """Returns a stable SHA-256 of a request: its scope plus its fields.

    Args:
        scope: What the key is for (e.g. ``"create_order"`` or ``"pay_order:<order id>"``), so the
            same key cannot be reused for a different operation.
        **parts: JSON-serializable fields of the body.
    """

    canonical = json.dumps(
        {"scope": scope, **parts}, sort_keys=True, separators=FINGERPRINT_SEPARATORS, default=str
    )

    return hashlib.sha256(canonical.encode()).hexdigest()

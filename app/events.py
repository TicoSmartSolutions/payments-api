"""Internal event of payments-api that is not (yet) part of the shared contracts.

``payments.attempt.reconcile`` is published and consumed only by this service (scheduled through
the outbox with ``deliver_at``), so its contract lives here instead of in the common library.
"""

from typing import Final

from pydantic import Field
from vehicle_debts_common.contracts.base import ContractModel, Identifier

PAYMENTS_ATTEMPT_RECONCILE: Final = "payments.attempt.reconcile"
"""Exchange name (internal, scheduled): looks up a charge whose outcome is still unknown."""


class AttemptReconcileData(ContractModel):
    """``payments.attempt.reconcile``: resolves a payment attempt that is still ``PENDENTE``.

    ``round`` counts the lookups already scheduled for the attempt (starting at 1) and picks the
    wait before the next one.
    """

    attempt_id: Identifier
    order_id: Identifier
    round: int = Field(default=1, ge=1)

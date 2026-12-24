"""Deterministic reproduction of lost races between two requests with the same key."""

from typing import Protocol

from app.services.idempotency import IdempotentCharges, StoredAttempt
from app.services.payment_request import PaymentRequest


class HasCharges(Protocol):
    """A facade that looks the key up through an ``IdempotentCharges`` (``_charges``)."""

    _charges: IdempotentCharges


class StaleCharges:
    """``IdempotentCharges`` whose first lookups of a key miss, as a request that read too early.

    Args:
        real: The real service every other call is delegated to.
        misses: How many lookups answer "new key" before the real answer (``None``: always).
    """

    def __init__(self, real: IdempotentCharges, misses: int | None = 1) -> None:
        """Wraps the real service."""

        self._real = real
        self._misses = misses

    async def find(self, key: str, fingerprint: str) -> StoredAttempt | None:
        """Misses while there are misses left, then asks the real service."""

        if self._misses is None:
            return None

        if self._misses > 0:
            self._misses -= 1
            return None

        return await self._real.find(key, fingerprint)

    async def charge_if_pending(self, stored: StoredAttempt, payment: PaymentRequest) -> None:
        """Delegates to the real service."""

        await self._real.charge_if_pending(stored, payment)


def make_reads_stale(facade: HasCharges, misses: int | None = 1) -> None:
    """Makes the first ``misses`` key lookups of a facade miss (all of them when ``None``)."""

    facade._charges = StaleCharges(facade._charges, misses)  # type: ignore[assignment]

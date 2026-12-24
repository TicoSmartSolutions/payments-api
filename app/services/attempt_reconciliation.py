"""Resolves payment attempts whose outcome is unknown, without any action of the customer.

A charge can end with an unknown outcome (timeout, network error, 5xx, ``payment_outcome_unknown``,
any error of a resend): the customer may have been charged, so the attempt stays ``PENDENTE`` and
no new attempt is allowed. Left alone it would never end, and the order would expire with the
money received. So **every attempt schedules its own reconciliation**
(``payments.attempt.reconcile`` in the outbox, ``deliver_at`` after the first configured wait, in
the same transaction that stores the attempt: a crash cannot lose it). When the message arrives
and the attempt is still ``PENDENTE``:

1. the checkout is asked, **outside any transaction**, about the charge of the ``attempt_id``. This
   lookup never charges and never runs the antifraud;
2. a short transaction locks the order, re-reads the attempt and, if it is still ``PENDENTE``:

   * conclusive answer (``APPROVED``, ``DECLINED``, ``PENDING_PIX``) -> applied exactly like the
     answer of the charge itself (``CheckoutOutcomeApplier``);
   * ``GATEWAY_UNAVAILABLE`` with ``charge_not_found`` -> nothing was charged: the attempt becomes
     ``INDISPONIVEL`` and the customer may pay again;
   * anything else (``payment_outcome_unknown``, another reason, a failed or invalid call, a 4xx)
     -> the lookup is scheduled again with a bounded backoff (the last wait repeats). It never
     gives up silently: every round is logged, and a stuck attempt is logged as an error.

The same lookup also serves a resend of an order that can no longer be paid: it only looks, it
never calls the charging ``POST`` (``resolve_now``).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.checkout import CheckoutResponse
from vehicle_debts_common.contracts.enums import CheckoutStatus
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import DomainEventPublisher, StatusChanged
from vehicle_debts_common.logging import log_context
from vehicle_debts_common.messaging.ports import Envelope
from vehicle_debts_common.outbox import OutboxWriter

from app.clients.checkout import CheckoutCallError, CheckoutClient
from app.config import RECONCILE_DELAYS_SECONDS
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from app.events import PAYMENTS_ATTEMPT_RECONCILE, AttemptReconcileData
from app.observers import publish_status_changes
from app.repository import OrderRepository
from app.services.checkout_outcome import CheckoutOutcomeApplier

logger = logging.getLogger(__name__)

FIRST_ROUND = 1


@dataclass(frozen=True, slots=True)
class ChargeLookup:
    """What the checkout answered about the charge of a still ``PENDENTE`` attempt.

    Attributes:
        order_id: Order of the attempt.
        protocol_id: Protocol of the search (logs and routing key).
        attempt_id: Attempt that was looked up.
        answer: The conclusive answer, or ``None`` when the lookup could not tell (the attempt
            must stay ``PENDENTE`` and the lookup be repeated).
    """

    order_id: uuid.UUID
    protocol_id: str
    attempt_id: uuid.UUID
    answer: CheckoutResponse | None


class AttemptReconciliation:
    """Schedules and runs the lookup that resolves an attempt with an unknown outcome."""

    def __init__(
        self,
        session_factory: SessionFactory,
        checkout: CheckoutClient,
        outcomes: CheckoutOutcomeApplier,
        writer: OutboxWriter,
        config: ConfigProxy,
        publisher: DomainEventPublisher,
        clock: Clock,
    ) -> None:
        """Creates the service.

        Args:
            session_factory: Factory of database sessions.
            checkout: Client of ``checkout`` (lookup only).
            outcomes: Applies a checkout answer to the attempt and the order.
            writer: Outbox writer (the reconciliation is a delayed event).
            config: Configuration (waits between lookups).
            publisher: Publisher of the in-memory status change events (after the commit).
            clock: Real clock (``deliver_at``).
        """

        self._session_factory = session_factory
        self._checkout = checkout
        self._outcomes = outcomes
        self._writer = writer
        self._config = config
        self._publisher = publisher
        self._clock = clock

    async def schedule(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        order_id: uuid.UUID,
        protocol_id: str,
        round_number: int = FIRST_ROUND,
    ) -> None:
        """Writes the delayed reconcile event in the caller's transaction.

        Args:
            session: Session of the transaction that stores the attempt (or of the previous round).
            attempt_id: Attempt to resolve.
            order_id: Order of the attempt.
            protocol_id: Protocol, used as routing key.
            round_number: Lookup round (1 for the first), which picks the wait.
        """

        data = AttemptReconcileData(
            attempt_id=str(attempt_id), order_id=str(order_id), round=round_number
        )
        envelope = Envelope.create(PAYMENTS_ATTEMPT_RECONCILE, data.to_data())
        deliver_at = self._clock.now() + timedelta(seconds=self._delay_seconds(round_number))
        await self._writer.add(
            session,
            PAYMENTS_ATTEMPT_RECONCILE,
            envelope,
            routing_key=protocol_id,
            deliver_at=deliver_at,
        )

    async def lookup(self, attempt_id: uuid.UUID) -> ChargeLookup | None:
        """Asks the checkout about the charge of an attempt, outside any transaction.

        Returns:
            ``None`` when there is nothing to resolve (unknown attempt, or it already left
            ``PENDENTE``); otherwise the lookup, whose ``answer`` is ``None`` when inconclusive.
        """

        async with session_scope(self._session_factory) as session:
            repository = OrderRepository(session)
            attempt = await repository.get_attempt(attempt_id)
            order = await repository.get_order(attempt.order_id) if attempt is not None else None
            if attempt is None or order is None:
                logger.error("reconcile_attempt_not_found", extra={"attempt_id": str(attempt_id)})
                return None

            if attempt.status is not AttemptStatus.PENDENTE:
                return None

            order_id, protocol_id = order.id, order.protocol_id
            method, gateway = attempt.method, attempt.gateway

        with log_context(protocol_id=protocol_id):
            try:
                response = await self._checkout.lookup(attempt_id, method, gateway)
            except CheckoutCallError as error:
                logger.warning("charge_lookup_failed", extra={"reason": error.reason})
                response = None

        answer = response if response is not None and _is_conclusive(response) else None

        return ChargeLookup(order_id, protocol_id, attempt_id, answer)

    async def apply(
        self, session: AsyncSession, lookup: ChargeLookup, *, next_round: int | None
    ) -> list[StatusChanged]:
        """Applies a lookup inside the caller's transaction, with the order locked.

        Args:
            session: Session of the transaction (the caller commits).
            lookup: Result of ``lookup``.
            next_round: Round of the next lookup when this one is inconclusive; ``None`` does not
                schedule another one (the caller already has its own).

        Returns:
            The status changes to publish after the commit.
        """

        order = await OrderRepository(session).get_order(lookup.order_id, for_update=True)
        attempt = order.find_attempt(lookup.attempt_id) if order is not None else None
        if order is None or attempt is None:
            logger.error(
                "reconcile_attempt_not_found", extra={"attempt_id": str(lookup.attempt_id)}
            )
            return []

        if attempt.status is not AttemptStatus.PENDENTE:
            logger.info("reconcile_dropped", extra={"attempt_status": attempt.status.value})
            return []

        if lookup.answer is None:
            await self._reschedule(session, lookup, next_round)
            return []

        return await self._outcomes.apply(session, order, attempt, lookup.answer)

    async def resolve_now(self, attempt_id: uuid.UUID) -> None:
        """Looks the charge up and applies a conclusive answer; an inconclusive one changes nothing.

        Used where the charging ``POST`` is not allowed (an order that cannot be paid anymore).
        The reconciliation already scheduled for the attempt keeps trying if this one is
        inconclusive.
        """

        lookup = await self.lookup(attempt_id)
        if lookup is None or lookup.answer is None:
            return

        async with session_scope(self._session_factory) as session:
            events = await self.apply(session, lookup, next_round=None)

        publish_status_changes(self._publisher, events, lookup.protocol_id)

    async def _reschedule(
        self, session: AsyncSession, lookup: ChargeLookup, next_round: int | None
    ) -> None:
        """Schedules the next lookup of an attempt that is still unknown, and logs it."""

        if next_round is None:
            return

        steps = len(self._config.get(RECONCILE_DELAYS_SECONDS))
        log = logger.error if next_round > steps else logger.warning
        log(
            "attempt_reconcile_rescheduled",
            extra={"attempt_id": str(lookup.attempt_id), "round": next_round},
        )
        await self.schedule(
            session, lookup.attempt_id, lookup.order_id, lookup.protocol_id, next_round
        )

    def _delay_seconds(self, round_number: int) -> int:
        """Wait before the lookup of a round; the last configured wait repeats."""

        delays = self._config.get(RECONCILE_DELAYS_SECONDS)

        return delays[min(round_number, len(delays)) - 1]


def _is_conclusive(response: CheckoutResponse) -> bool:
    """Whether the lookup tells what happened to the charge.

    ``GATEWAY_UNAVAILABLE`` is conclusive only with ``charge_not_found``: any other reason
    (``payment_outcome_unknown`` included) does not prove that nothing was charged.
    """

    if response.status is CheckoutStatus.GATEWAY_UNAVAILABLE:
        return response.reason == ReasonCode.CHARGE_NOT_FOUND

    return True

"""The inner services of the order flow, built by hand for tests that call one of them directly.

``build_order_flow`` only exposes the facades and consumers; a test that needs the processor, the
reconciliation or the expiry alone (with a fabricated order id, a failing checkout stub, a custom
observer...) builds the same collaborators here, over the real database.
"""

from dataclasses import dataclass

from app.clients.checkout import CheckoutClient
from app.domain.attempt_state import AttemptStateMachine
from app.domain.order_state import OrderStateMachine
from app.models import outbox_table
from app.observers import OrderPaidNotifier, build_domain_event_publisher
from app.services.attempt_reconciliation import AttemptReconciliation
from app.services.checkout_outcome import CheckoutOutcomeApplier
from app.services.idempotency import IdempotentCharges
from app.services.order_expiry import OrderExpiry
from app.services.payment_confirmation import PaymentConfirmation
from app.services.payment_processor import PaymentProcessor
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.events_bus import DomainEventPublisher
from vehicle_debts_common.outbox import OutboxWriter


@dataclass(frozen=True, slots=True)
class Components:
    """The services between the facades and the database."""

    orders: OrderStateMachine
    attempts: AttemptStateMachine
    notifier: OrderPaidNotifier
    events: DomainEventPublisher
    confirmation: PaymentConfirmation
    outcomes: CheckoutOutcomeApplier
    expiry: OrderExpiry
    reconciliation: AttemptReconciliation
    processor: PaymentProcessor
    charges: IdempotentCharges


def build_components(
    session_factory: SessionFactory,
    clock: Clock,
    config: ConfigProxy,
    checkout: CheckoutClient,
) -> Components:
    """Builds the services with the given checkout (a stub that fails on demand is accepted)."""

    events = build_domain_event_publisher()
    notifier = OrderPaidNotifier()
    writer = OutboxWriter(outbox_table, clock)
    orders = OrderStateMachine(clock)
    attempts = AttemptStateMachine(clock)
    confirmation = PaymentConfirmation(orders, notifier, clock)
    outcomes = CheckoutOutcomeApplier(orders, attempts, confirmation)
    expiry = OrderExpiry(writer, orders, attempts, clock)
    reconciliation = AttemptReconciliation(
        session_factory, checkout, outcomes, writer, config, events, clock
    )
    processor = PaymentProcessor(session_factory, checkout, outcomes, events)

    return Components(
        orders=orders,
        attempts=attempts,
        notifier=notifier,
        events=events,
        confirmation=confirmation,
        outcomes=outcomes,
        expiry=expiry,
        reconciliation=reconciliation,
        processor=processor,
        charges=IdempotentCharges(session_factory, processor, reconciliation, clock),
    )

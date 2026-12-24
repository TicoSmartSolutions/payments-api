"""Composition of the order flow (T-20, T-25): builds services and consumers from shared resources.

Kept out of ``main`` so the lifespan only manages resources, and so a test can build the same
flow with fakes (checkout, broker) and a real database.
"""

from dataclasses import dataclass

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import RetryStep
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.events_bus import DomainEventPublisher
from vehicle_debts_common.inbox import Inbox
from vehicle_debts_common.outbox import OutboxWriter

from app.clients.checkout import CheckoutClient
from app.commands.base import ItemCommand
from app.commands.generate_bill import GenerateBillCommand
from app.commands.reschedule import ItemRescheduler
from app.commands.settle_item import SettleItemCommand
from app.consumers.attempt_reconcile import AttemptReconcileConsumer
from app.consumers.bills import BillsCompletedConsumer
from app.consumers.item_retry import ItemRetryConsumer
from app.consumers.order_expiry import OrderExpiryConsumer
from app.consumers.payment_status import PaymentStatusConsumer
from app.consumers.settlement import SettlementCompletedConsumer
from app.domain.attempt_state import AttemptStateMachine
from app.domain.item_state import ItemStateMachine
from app.domain.order_state import OrderStateMachine
from app.models import outbox_table, processed_events_table
from app.observers import OrderPaidNotifier, build_domain_event_publisher
from app.services.attempt_reconciliation import AttemptReconciliation
from app.services.bill_results import BillResults
from app.services.checkout_outcome import CheckoutOutcomeApplier
from app.services.create_order import CreateOrderFacade
from app.services.get_order import CardGatewayFacade, GetOrderFacade
from app.services.idempotency import IdempotentCharges
from app.services.item_retries import ItemRetries
from app.services.order_expiry import OrderExpiry
from app.services.order_progress import OrderProgress
from app.services.pay_order import PayOrderFacade
from app.services.payment_confirmation import PaymentConfirmation
from app.services.payment_processor import PaymentProcessor
from app.services.pricing import PaymentPricer
from app.services.settlement_results import SettlementResults
from app.services.valid_search import ValidSearchLoader


@dataclass(frozen=True, slots=True)
class OrderFlow:
    """Everything the order routes and the message consumers use.

    Attributes:
        create_order: ``POST /pedidos``.
        pay_order: ``POST /pedidos/{id}/pagamentos``.
        get_order: ``GET /pedidos/{id}``.
        card_gateway: ``GET /pagamentos/gateway-cartao``.
        payment_status_consumer: Handles ``payment.status_changed``.
        order_expiry_consumer: Handles ``payments.order.expiry``.
        attempt_reconcile_consumer: Handles ``payments.attempt.reconcile``.
        bills_consumer: Handles ``bills.completed`` (T-25).
        settlement_consumer: Handles ``settlement.completed`` (T-25).
        item_retry_consumer: Handles ``payments.item.retry`` (T-25).
        paid_notifier: Subject of the in-transaction "order paid" reaction; the item queue
            (``OrderProgress``) is subscribed to it and starts the first item.
        events: Publisher of the in-memory status change events (after the commit).
    """

    create_order: CreateOrderFacade
    pay_order: PayOrderFacade
    get_order: GetOrderFacade
    card_gateway: CardGatewayFacade
    payment_status_consumer: PaymentStatusConsumer
    order_expiry_consumer: OrderExpiryConsumer
    attempt_reconcile_consumer: AttemptReconcileConsumer
    bills_consumer: BillsCompletedConsumer
    settlement_consumer: SettlementCompletedConsumer
    item_retry_consumer: ItemRetryConsumer
    paid_notifier: OrderPaidNotifier
    events: DomainEventPublisher


def build_order_flow(
    *,
    session_factory: SessionFactory,
    clock: Clock,
    config: ConfigProxy,
    search_loader: ValidSearchLoader,
    checkout: CheckoutClient,
) -> OrderFlow:
    """Builds the order flow with its collaborators injected."""

    events = build_domain_event_publisher()
    paid_notifier = OrderPaidNotifier()
    writer = OutboxWriter(outbox_table, clock)
    orders = OrderStateMachine(clock)
    attempts = AttemptStateMachine(clock)
    items = ItemStateMachine(clock)
    inbox = Inbox(processed_events_table, clock)
    confirmation = PaymentConfirmation(orders, paid_notifier, clock)
    outcomes = CheckoutOutcomeApplier(orders, attempts, confirmation)
    expiry = OrderExpiry(writer, orders, attempts, clock)
    reconciliation = AttemptReconciliation(
        session_factory, checkout, outcomes, writer, config, events, clock
    )
    processor = PaymentProcessor(session_factory, checkout, outcomes, events)
    charges = IdempotentCharges(session_factory, processor, reconciliation, clock)
    pricer = PaymentPricer(config)
    reader = GetOrderFacade(session_factory)

    generate_bill = GenerateBillCommand(writer, items, clock)
    settle_item = SettleItemCommand(writer, items, clock)
    progress = OrderProgress(orders, generate_bill)
    paid_notifier.subscribe(progress)
    rescheduler = ItemRescheduler(writer, items, config, clock)
    commands: dict[RetryStep, ItemCommand] = {
        generate_bill.step: generate_bill,
        settle_item.step: settle_item,
    }

    return OrderFlow(
        create_order=CreateOrderFacade(
            session_factory,
            search_loader,
            charges,
            expiry,
            reconciliation,
            reader,
            pricer,
            config,
            clock,
        ),
        pay_order=PayOrderFacade(session_factory, charges, reconciliation, pricer, reader, clock),
        get_order=reader,
        card_gateway=CardGatewayFacade(checkout),
        payment_status_consumer=PaymentStatusConsumer(
            session_factory, inbox, confirmation, attempts, events, clock
        ),
        order_expiry_consumer=OrderExpiryConsumer(session_factory, inbox, expiry, events),
        attempt_reconcile_consumer=AttemptReconcileConsumer(
            session_factory, inbox, reconciliation, events
        ),
        bills_consumer=BillsCompletedConsumer(
            session_factory,
            inbox,
            events,
            BillResults(items, settle_item, rescheduler, progress),
        ),
        settlement_consumer=SettlementCompletedConsumer(
            session_factory, inbox, events, SettlementResults(items, rescheduler, progress)
        ),
        item_retry_consumer=ItemRetryConsumer(
            session_factory, inbox, events, ItemRetries(commands)
        ),
        paid_notifier=paid_notifier,
        events=events,
    )

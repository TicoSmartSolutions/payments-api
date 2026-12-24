"""FastAPI entrypoint of payments-api: wiring, startup and ``GET /health``.

Startup builds the clock (invalid ``REFERENCE_DATE`` stops the service), creates the schema and
tables, seeds the missing configuration defaults, starts the configuration refresh loop, connects
to the broker, starts the outbox publisher and subscribes the consumers of the order flow and of
the item settlement (bills, settlement and scheduled retries) and of the attempt reconciliation.
Nothing reads the environment at import time, so the module can be imported anywhere.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from vehicle_debts_common.clock import build_clock
from vehicle_debts_common.config_proxy import ConfigProxy, ensure_config_defaults
from vehicle_debts_common.db import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from vehicle_debts_common.logging import configure_logging
from vehicle_debts_common.messaging.factory import build_message_broker
from vehicle_debts_common.outbox import OutboxPublisher
from vehicle_debts_common.tracing import TraceMiddleware

from app.clients.checkout import CheckoutClient
from app.clients.debts_search import DebtsSearchClient
from app.config import CONFIG_KEYS, Settings
from app.consumers.attempt_reconcile import CONSUMER_NAME as ATTEMPT_RECONCILE_QUEUE
from app.consumers.order_expiry import CONSUMER_NAME as ORDER_EXPIRY_QUEUE
from app.consumers.payment_status import CONSUMER_NAME as PAYMENT_STATUS_QUEUE
from app.errors import register_error_handlers
from app.models import Base, config_table, outbox_table
from app.routes import orders, simulation
from app.services.simulation import SimulationFacade
from app.services.valid_search import ValidSearchLoader
from app.wiring import build_order_flow

SERVICE_NAME = "payments-api"

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Builds the shared resources on startup and releases them on shutdown."""

    configure_logging(SERVICE_NAME)
    settings = Settings.from_env()
    clock = build_clock()

    engine = create_database_engine(settings.database_url)
    await initialize_database(engine, Base.metadata)
    session_factory = create_session_factory(engine)
    await ensure_config_defaults(session_factory, config_table, CONFIG_KEYS, clock)
    config = ConfigProxy(session_factory, config_table, CONFIG_KEYS)
    await config.refresh()

    broker = build_message_broker()
    await broker.connect()

    debts_search = DebtsSearchClient(settings.debts_search_url, clock)
    checkout = CheckoutClient(settings.checkout_url, clock)
    search_loader = ValidSearchLoader(debts_search, config, clock)
    flow = build_order_flow(
        session_factory=session_factory,
        clock=clock,
        config=config,
        search_loader=search_loader,
        checkout=checkout,
    )
    await broker.subscribe(PAYMENT_STATUS_QUEUE, flow.payment_status_consumer.handle)
    await broker.subscribe(ORDER_EXPIRY_QUEUE, flow.order_expiry_consumer.handle)
    await broker.subscribe(ATTEMPT_RECONCILE_QUEUE, flow.attempt_reconcile_consumer.handle)
    for consumer in (flow.bills_consumer, flow.settlement_consumer, flow.item_retry_consumer):
        await broker.subscribe(consumer.consumer_name, consumer.handle)

    stop_event = asyncio.Event()
    config_task = asyncio.create_task(config.run(stop_event))
    outbox_publisher = OutboxPublisher(
        session_factory, outbox_table, broker, clock, scheduler=broker
    )
    outbox_task = asyncio.create_task(outbox_publisher.run(stop_event))

    app.state.settings = settings
    app.state.clock = clock
    app.state.session_factory = session_factory
    app.state.config = config
    app.state.debts_search = debts_search
    app.state.checkout = checkout
    app.state.broker = broker
    app.state.simulation_facade = SimulationFacade(search_loader, config)
    app.state.create_order_facade = flow.create_order
    app.state.pay_order_facade = flow.pay_order
    app.state.get_order_facade = flow.get_order
    app.state.card_gateway_facade = flow.card_gateway
    app.state.order_paid_notifier = flow.paid_notifier
    logger.info("service_started")

    try:
        yield
    finally:
        stop_event.set()
        await asyncio.gather(config_task, outbox_task)
        await broker.close()
        await checkout.close()
        await debts_search.close()
        await engine.dispose()
        logger.info("service_stopped")


def create_app() -> FastAPI:
    """Creates the application with middleware, error handlers and routes."""

    application = FastAPI(title=SERVICE_NAME, lifespan=lifespan)
    application.add_middleware(TraceMiddleware)
    register_error_handlers(application)
    application.include_router(simulation.router)
    application.include_router(orders.router)

    @application.get("/health")
    async def health() -> dict[str, str]:
        """Liveness probe."""

        return {"status": "ok"}

    return application


app = create_app()

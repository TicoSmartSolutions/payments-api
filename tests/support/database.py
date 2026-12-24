"""Access to the real PostgreSQL used by the integration tests (database ``payments_test``).

The URL comes from ``PAYMENTS_TEST_DATABASE_URL``. The default points to the PostgreSQL of the
``vehicle-debts`` compose stack published on the host (see the README). The tests recreate the
``payments`` schema once per run and empty its tables before every test; they refuse any database
whose name does not end with ``_test`` so a wrong URL can never wipe real data.
"""

import os
import uuid
from typing import Any, Final

from app.models import SCHEMA_NAME, Base, Order, outbox_table
from app.repository import OrderRepository
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine
from vehicle_debts_common.db import SessionFactory, create_schema_and_tables, session_scope

DATABASE_URL_ENV: Final = "PAYMENTS_TEST_DATABASE_URL"
DEFAULT_DATABASE_URL: Final = (
    "postgresql+asyncpg://vehicle_debts:local-postgres-password-change-me"
    "@127.0.0.1:5432/payments_test"
)
TEST_DATABASE_SUFFIX: Final = "_test"


class UnsafeDatabaseError(RuntimeError):
    """Raised when the configured database is not a test database."""


def resolve_database_url() -> str:
    """Returns the test database URL, refusing a database that is not named ``*_test``."""

    url = os.environ.get(DATABASE_URL_ENV, DEFAULT_DATABASE_URL)
    database = make_url(url).database or ""
    if not database.endswith(TEST_DATABASE_SUFFIX):
        raise UnsafeDatabaseError(
            f"{DATABASE_URL_ENV} must point to a database whose name ends with "
            f"'{TEST_DATABASE_SUFFIX}'."
        )

    return url


async def recreate_schema(engine: AsyncEngine) -> None:
    """Drops and creates the ``payments`` schema with every table of the service."""

    async with engine.begin() as connection:
        await connection.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA_NAME}" CASCADE'))

    await create_schema_and_tables(engine, Base.metadata)


async def truncate_all(engine: AsyncEngine) -> None:
    """Empties every table of the schema (orders, attempts, outbox, inbox, configuration...)."""

    tables = ", ".join(
        f'"{SCHEMA_NAME}"."{table.name}"' for table in reversed(Base.metadata.sorted_tables)
    )
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


async def outbox_rows(
    session_factory: SessionFactory, exchange: str | None = None
) -> list[dict[str, Any]]:
    """Returns the outbox rows (oldest first) as dicts, optionally of one exchange."""

    statement = outbox_table.select().order_by(outbox_table.c.id)
    if exchange is not None:
        statement = statement.where(outbox_table.c.exchange == exchange)

    async with session_scope(session_factory) as session:
        result = await session.execute(statement)

        return [dict(row._mapping) for row in result]


async def load_order(session_factory: SessionFactory, order_id: uuid.UUID | str) -> Order:
    """Reads an order with its items and attempts straight from the database."""

    async with session_scope(session_factory) as session:
        order = await OrderRepository(session).get_order(uuid.UUID(str(order_id)))

    assert order is not None, f"Order {order_id} not found."

    return order

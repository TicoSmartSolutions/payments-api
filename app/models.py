"""SQLAlchemy models of the ``payments`` schema (RNF-10).

Tables: ``orders``, ``order_items``, ``payment_attempts`` and ``bill_raw_responses``, plus the
shared outbox, inbox (``processed_events``) and configuration (``app_config``) tables of the
common library, all on the same ``MetaData`` so ``create_all`` builds the whole schema.

Integrity is enforced by constraints, never by read-then-write checks:

* ``payment_attempts.idempotency_key`` is unique (same key, same attempt).
* ``uq_order_items_active_debt`` is a *partial* unique index over the debt key
  (plate, type, due date, original amount) restricted to items whose ``holds_debt`` is true
  (RN-12). ``holds_debt`` is true while the order is active or paid and becomes false when the
  order is ``RECUSADO`` or ``EXPIRADO``, which frees the debt for a new order. It is a column
  because a partial index cannot look at the status of another table.

Money is ``Numeric(12, 2)`` (``Decimal`` in Python). Timestamps are timezone-aware UTC.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from vehicle_debts_common.config_proxy import build_config_table
from vehicle_debts_common.contracts.enums import (
    DebtType,
    ItemStatus,
    OrderStatus,
    PaymentForm,
    PaymentOption,
    RetryStep,
)
from vehicle_debts_common.db import JSON_DOCUMENT, create_metadata
from vehicle_debts_common.inbox import build_processed_events_table
from vehicle_debts_common.outbox import build_outbox_table

from app.domain.attempt_state import AttemptStatus

SCHEMA_NAME: Final = "payments"
ACTIVE_DEBT_INDEX_NAME: Final = "uq_order_items_active_debt"
IDEMPOTENCY_KEY_CONSTRAINT_NAME: Final = "uq_payment_attempts_idempotency_key"

_STATUS_LENGTH = 32
_IDENTIFIER_LENGTH = 64
_REASON_LENGTH = 255
IDENTIFIER_MAX_LENGTH: Final = _IDENTIFIER_LENGTH
REASON_MAX_LENGTH: Final = _REASON_LENGTH
_MONEY = Numeric(12, 2)
_TIMESTAMP = DateTime(timezone=True)
_ID_TYPE = BigInteger().with_variant(Integer, "sqlite")


def _enum_type[E: StrEnum](enum_class: type[E]) -> Enum:
    """Stores an enum as ``VARCHAR`` holding its value (no native PostgreSQL enum type)."""

    return Enum(
        enum_class,
        native_enum=False,
        create_constraint=False,
        length=_STATUS_LENGTH,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )


class Base(DeclarativeBase):
    """Declarative base bound to the ``payments`` schema."""

    metadata = create_metadata(SCHEMA_NAME)


class Order(Base):
    """An order (pedido): the debts of one search that the customer chose to pay.

    ``base_amount`` is the sum of the updated amounts of the option; ``total_amount`` is what the
    customer pays with the method of the current attempt (PIX with discount, or card installments
    times quantity). ``provider_responded_at`` keeps the instant that started the validity of the
    search (RN-11). ``chargeback_at`` records a chargeback without changing the status.
    """

    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    protocol_id: Mapped[str] = mapped_column(String(_IDENTIFIER_LENGTH), index=True)
    plate: Mapped[str] = mapped_column(String(7))
    option: Mapped[PaymentOption] = mapped_column(_enum_type(PaymentOption))
    status: Mapped[OrderStatus] = mapped_column(_enum_type(OrderStatus), index=True)
    status_reason: Mapped[str | None] = mapped_column(String(_REASON_LENGTH))
    base_amount: Mapped[Decimal] = mapped_column(_MONEY)
    total_amount: Mapped[Decimal] = mapped_column(_MONEY)
    provider_responded_at: Mapped[datetime] = mapped_column(_TIMESTAMP)
    expires_at: Mapped[datetime] = mapped_column(_TIMESTAMP)
    paid_at: Mapped[datetime | None] = mapped_column(_TIMESTAMP)
    chargeback_at: Mapped[datetime | None] = mapped_column(_TIMESTAMP)
    trace_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMP)
    updated_at: Mapped[datetime] = mapped_column(_TIMESTAMP)

    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order",
        order_by="OrderItem.position",
        lazy="selectin",
        cascade="all, delete-orphan",
    )
    attempts: Mapped[list["PaymentAttempt"]] = relationship(
        back_populates="order",
        order_by="PaymentAttempt.sequence",
        lazy="selectin",
        cascade="all, delete-orphan",
    )

    def release_debts(self) -> None:
        """Frees the debt of every item so another order can take them (RN-12)."""

        for item in self.items:
            item.holds_debt = False

    def find_attempt(self, attempt_id: uuid.UUID) -> "PaymentAttempt | None":
        """Returns the loaded attempt with the given checkout ``attempt_id``, or ``None``."""

        return next((attempt for attempt in self.attempts if attempt.id == attempt_id), None)


class OrderItem(Base):
    """One debt of an order, settled one at a time in ``position`` order (decision 15).

    ``plate``, ``debt_type``, ``due_date`` and ``original_amount`` are the debt key (RN-12);
    ``updated_amount`` is the amount recalculated by ``debts-search-api`` and used for the price.
    ``bill_request_id`` and the attempt counters identify the current bill/settlement attempt, so
    answers of old attempts can be ignored. ``retry_step`` and ``retry_at`` describe a scheduled
    retry (``AGENDADO``).
    """

    __tablename__ = "order_items"
    __table_args__ = (
        UniqueConstraint("order_id", "position", name="uq_order_items_order_position"),
        Index(
            ACTIVE_DEBT_INDEX_NAME,
            "plate",
            "debt_type",
            "due_date",
            "original_amount",
            unique=True,
            postgresql_where=text("holds_debt"),
            sqlite_where=text("holds_debt"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer)
    plate: Mapped[str] = mapped_column(String(7))
    debt_type: Mapped[DebtType] = mapped_column(_enum_type(DebtType))
    due_date: Mapped[date]
    original_amount: Mapped[Decimal] = mapped_column(_MONEY)
    updated_amount: Mapped[Decimal] = mapped_column(_MONEY)
    fetcher: Mapped[str] = mapped_column(String(_IDENTIFIER_LENGTH))
    family: Mapped[str] = mapped_column(String(_IDENTIFIER_LENGTH))
    holds_debt: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[ItemStatus] = mapped_column(_enum_type(ItemStatus), index=True)
    status_reason: Mapped[str | None] = mapped_column(String(_REASON_LENGTH))
    bill_request_id: Mapped[str | None] = mapped_column(String(_IDENTIFIER_LENGTH))
    bill_attempts: Mapped[int] = mapped_column(Integer, default=0)
    settlement_attempts: Mapped[int] = mapped_column(Integer, default=0)
    barcode: Mapped[str | None] = mapped_column(String(_REASON_LENGTH))
    bill_amount: Mapped[Decimal | None] = mapped_column(_MONEY)
    bill_fetcher: Mapped[str | None] = mapped_column(String(_IDENTIFIER_LENGTH))
    bank: Mapped[str | None] = mapped_column(String(_IDENTIFIER_LENGTH))
    receipt: Mapped[str | None] = mapped_column(String(_REASON_LENGTH))
    retry_step: Mapped[RetryStep | None] = mapped_column(_enum_type(RetryStep))
    retry_at: Mapped[datetime | None] = mapped_column(_TIMESTAMP)
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMP)
    updated_at: Mapped[datetime] = mapped_column(_TIMESTAMP)

    order: Mapped[Order] = relationship(back_populates="items")


class PaymentAttempt(Base):
    """One charge attempt of an order.

    ``id`` is the ``attempt_id`` sent to the checkout as its idempotency key. ``idempotency_key``
    is the ``Idempotency-Key`` header of the customer request (unique) and ``request_fingerprint``
    is the hash of its body, to reject the same key with a different body. The card token is never
    stored (RN-22).
    """

    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name=IDEMPOTENCY_KEY_CONSTRAINT_NAME),
        UniqueConstraint("order_id", "sequence", name="uq_payment_attempts_order_sequence"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    method: Mapped[PaymentForm] = mapped_column(_enum_type(PaymentForm))
    installments: Mapped[int | None] = mapped_column(Integer)
    gateway: Mapped[str | None] = mapped_column(String(_IDENTIFIER_LENGTH))
    amount: Mapped[Decimal] = mapped_column(_MONEY)
    status: Mapped[AttemptStatus] = mapped_column(_enum_type(AttemptStatus))
    status_reason: Mapped[str | None] = mapped_column(String(_REASON_LENGTH))
    gateway_payment_id: Mapped[str | None] = mapped_column(String(128), index=True)
    pix_code: Mapped[str | None] = mapped_column(Text)
    pix_expires_at: Mapped[datetime | None] = mapped_column(_TIMESTAMP)
    next_gateway: Mapped[str | None] = mapped_column(String(_IDENTIFIER_LENGTH))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMP)
    updated_at: Mapped[datetime] = mapped_column(_TIMESTAMP)

    order: Mapped[Order] = relationship(back_populates="attempts")


class BillRawResponse(Base):
    """Raw provider response of a bill request, kept as JSONB for audit.

    ``response`` holds the whole ``RawResponse`` (fetcher, attempt, status code, content type,
    body and reception time). The tuple (``request_id``, ``fetcher``, ``attempt``) is unique, so
    a redelivered ``bills.completed`` never duplicates the audit trail.
    """

    __tablename__ = "bill_raw_responses"
    __table_args__ = (
        UniqueConstraint(
            "request_id", "fetcher", "attempt", name="uq_bill_raw_responses_request_attempt"
        ),
    )

    id: Mapped[int] = mapped_column(_ID_TYPE, primary_key=True, autoincrement=True)
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("order_items.id", ondelete="CASCADE"), index=True
    )
    request_id: Mapped[str] = mapped_column(String(_IDENTIFIER_LENGTH))
    fetcher: Mapped[str] = mapped_column(String(_IDENTIFIER_LENGTH))
    attempt: Mapped[int] = mapped_column(Integer)
    received_at: Mapped[datetime] = mapped_column(_TIMESTAMP)
    response: Mapped[dict] = mapped_column(JSON_DOCUMENT)


outbox_table = build_outbox_table(Base.metadata)
processed_events_table = build_processed_events_table(Base.metadata)
config_table = build_config_table(Base.metadata)

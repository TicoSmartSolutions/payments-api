"""Generic state machine driven by a transition matrix (State pattern, data instead of classes).

Each status-dependent rule of the service (order, item, payment attempt) is a matrix
``{from_status: {allowed next statuses}}``. The matrix is the single place that says which
transitions exist, so a new status or transition is a data change, not a new class.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.events_bus import StatusChanged


class InvalidTransitionError(ValueError):
    """Raised when a status change is not allowed by the transition matrix."""

    def __init__(self, entity: str, from_status: str, to_status: str) -> None:
        """Creates the error.

        Args:
            entity: Entity kind (``ORDER``, ``ITEM``...).
            from_status: Current status.
            to_status: Requested status.
        """

        super().__init__(f"{entity}: transition {from_status} -> {to_status} is not allowed.")
        self.entity = entity
        self.from_status = from_status
        self.to_status = to_status


class StatusHolder[S: StrEnum](Protocol):
    """Anything with a status that the state machine can move (an ORM entity)."""

    id: object
    status: S
    status_reason: str | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TransitionMatrix[S: StrEnum]:
    """Allowed transitions of one entity kind.

    Attributes:
        entity: Entity kind, used in logs and errors.
        allowed: Next statuses allowed from each status. A status without entry is final.
    """

    entity: str
    allowed: Mapping[S, frozenset[S]]

    def next_statuses(self, status: S) -> frozenset[S]:
        """Returns the statuses reachable from ``status`` (empty when final)."""

        return self.allowed.get(status, frozenset())

    def can_transition(self, from_status: S, to_status: S) -> bool:
        """Returns whether ``from_status -> to_status`` is allowed."""

        return to_status in self.next_statuses(from_status)

    def ensure_transition(self, from_status: S, to_status: S) -> None:
        """Raises ``InvalidTransitionError`` when the transition is not allowed."""

        if not self.can_transition(from_status, to_status):
            raise InvalidTransitionError(self.entity, str(from_status), str(to_status))


class StateMachine[S: StrEnum]:
    """Applies transitions of a ``TransitionMatrix`` to status holders."""

    def __init__(self, matrix: TransitionMatrix[S], clock: Clock) -> None:
        """Creates the state machine.

        Args:
            matrix: Allowed transitions.
            clock: Source of the real instant (``updated_at``).
        """

        self._matrix = matrix
        self._clock = clock

    @property
    def matrix(self) -> TransitionMatrix[S]:
        """The transition matrix this machine enforces."""

        return self._matrix

    def transition(
        self, holder: StatusHolder[S], to_status: S, reason: str | None = None
    ) -> StatusChanged:
        """Moves the holder to ``to_status`` and returns the event to publish.

        The caller publishes the event with ``DomainEventPublisher.publish`` **after** the
        transaction commits, so subscribers (logs) never describe a rolled back change.

        Raises:
            InvalidTransitionError: If the matrix does not allow the change.
        """

        from_status = holder.status
        self._matrix.ensure_transition(from_status, to_status)

        now = self._clock.now()
        holder.status = to_status
        holder.status_reason = reason
        holder.updated_at = now

        return StatusChanged(
            occurred_at=now,
            entity=self._matrix.entity,
            entity_id=str(holder.id),
            from_status=str(from_status),
            to_status=str(to_status),
            reason=reason,
        )

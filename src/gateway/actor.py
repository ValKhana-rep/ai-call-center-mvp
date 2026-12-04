"""Server-side actor identity for authenticated callers."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class Role(StrEnum):
    """Phase 0 service roles.

    Roles are assigned only by server-side settings, never by request input.
    """

    RECEPTIONIST_SERVICE = "receptionist_service"
    AUTOMATION_SERVICE = "automation_service"


@dataclass(frozen=True, slots=True)
class ActorContext:
    """The authenticated caller, as resolved from configured credentials."""

    actor_id: str
    roles: frozenset[Role]
    actor_type: Literal["service"] = "service"

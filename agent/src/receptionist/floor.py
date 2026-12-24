"""Floor control: who may speak into the call, enforced by the room and checked before a handover.

The floor is one of ``none``, ``ai`` or ``staff`` (see :mod:`receptionist.call_contract`). A
change of holder is a revoke of the old holder, a verified silence, and only then a grant to the
new holder. Permission changes replace the participant's whole permission object: every call
sends all of the fields, never only the one that changed.

Enforcement is the room's own: ``update_participant`` with ``can_publish=False`` unpublishes the
participant's tracks on the server. Muting is advisory (the client may ignore it) and is never
the reason a floor is granted. This module has no LiveKit import: the room is behind
:class:`FloorPorts`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

from receptionist import call_contract as cc

MICROPHONE: Final = "microphone"


class FloorError(RuntimeError):
    """A floor step could not be carried out. The message names no identity or secret."""


class Reconnected(FloorError):
    """A grant was given up because the person's connection changed while it was on its way: what
    becomes of the new one (or of the departure) is its own input, waiting behind this step."""


@dataclass(frozen=True)
class Permission:
    """A participant's full permission object (LiveKit replaces the whole of it on update)."""

    can_publish: bool
    can_publish_sources: tuple[str, ...]
    can_publish_data: bool
    can_subscribe: bool = True
    can_update_metadata: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "can_subscribe": self.can_subscribe,
            "can_publish": self.can_publish,
            "can_publish_sources": list(self.can_publish_sources),
            "can_update_metadata": self.can_update_metadata,
            "can_publish_data": self.can_publish_data,
        }


def permission_for(role: str, *, publishing: bool) -> Permission:
    """Publishing grants the microphone source only. Only the guest may publish data packets;
    staff may not."""
    return Permission(
        can_publish=publishing,
        can_publish_sources=(MICROPHONE,) if publishing else (),
        can_publish_data=role == cc.ROLE_GUEST,
    )


class FloorPorts(Protocol):
    async def set_permission(self, identity: str, permission: Permission) -> None: ...

    async def mute(self, identity: str) -> None: ...

    def staff_silent(self, identity: str) -> bool: ...

    def ai_silent(self) -> bool: ...


class FloorController:
    def __init__(
        self,
        ports: FloorPorts,
        identity_for: Callable[[str], str | None],
        may_publish: Callable[[str], bool] = lambda _identity: False,
    ) -> None:
        self._ports = ports
        self._identity_for = identity_for
        self._may_publish = may_publish

    def _identity(self, role: str) -> str:
        identity = self._identity_for(role)
        if identity is None:
            raise FloorError(f"no participant is bound to the {role} role")
        return identity

    async def revoke(self, role: str) -> None:
        """Remove the role's publish right on the server, then ask the client to mute (advisory)."""
        identity = self._identity(role)
        await self._ports.set_permission(identity, permission_for(role, publishing=False))
        await self._ports.mute(identity)

    async def restore(self, role: str) -> None:
        """Give the role its microphone back (the staff resume after a hold)."""
        await self._ports.set_permission(
            self._identity(role), permission_for(role, publishing=True)
        )

    def silent(self, role: str) -> bool:
        if role == cc.FLOOR_AI:
            return self._ports.ai_silent()
        identity = self._identity(role)
        if self._may_publish(identity):  # a mute can be undone: muted is not silent
            gone = getattr(self._ports, "microphone_gone", None)  # ports without it: no
            return gone is not None and bool(gone(identity))
        return self._ports.staff_silent(identity)

    async def verify_silent(self, role: str, timeout_ms: int) -> bool:
        """True once the role is silent; False when ``timeout_ms`` passes first. Polling only:
        the decision is the room's state, never a client's word."""

        async def wait_until_silent() -> None:
            while not self.silent(role):
                await asyncio.sleep(0.02)

        try:
            await asyncio.wait_for(wait_until_silent(), timeout_ms / 1000)
        except TimeoutError:
            return False
        return True

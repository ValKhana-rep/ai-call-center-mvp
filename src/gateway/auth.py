"""Bearer-token authentication and role checks for service callers.

The gateway stores only SHA-256 hashes of service tokens. A presented token is
hashed and compared in constant time against *every* configured hash, so the
time taken does not reveal which (if any) credential matched. Roles come only
from server-side settings. Tokens are never logged or echoed.
"""

import hashlib
import hmac
import re
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Request

from gateway.actor import ActorContext, Role
from gateway.errors import GatewayError
from gateway.settings import Settings

# RFC 6750 b64token after a case-insensitive "Bearer" scheme and one space.
_BEARER = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr] ([A-Za-z0-9._~+/-]+=*)")
_MAX_HEADER_LENGTH = 4096
_WWW_AUTHENTICATE = {"WWW-Authenticate": "Bearer"}


def _unauthenticated() -> GatewayError:
    return GatewayError(401, "unauthenticated", headers=_WWW_AUTHENTICATE)


class Authenticator:
    """Resolves a bearer token to an :class:`ActorContext`."""

    def __init__(self, settings: Settings) -> None:
        self._entries: tuple[tuple[bytes, ActorContext], ...] = tuple(
            (
                bytes.fromhex(credential.token_sha256.get_secret_value()),
                ActorContext(actor_id=service_id, roles=credential.roles),
            )
            for service_id, credential in settings.service_credentials.items()
        )

    def __repr__(self) -> str:
        return f"Authenticator(credentials={len(self._entries)})"

    def authenticate(self, token: str) -> ActorContext | None:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        matched: ActorContext | None = None
        for stored, actor in self._entries:
            # No early exit: every configured hash is compared.
            if hmac.compare_digest(digest, stored):
                matched = actor
        return matched


async def require_actor(request: Request) -> ActorContext:
    """Dependency: authenticate the caller or raise 401."""
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or len(headers[0]) > _MAX_HEADER_LENGTH:
        raise _unauthenticated()
    match = _BEARER.fullmatch(headers[0])
    if match is None:
        raise _unauthenticated()
    authenticator: Authenticator = request.app.state.authenticator
    actor = authenticator.authenticate(match.group(1))
    if actor is None:
        raise _unauthenticated()
    return actor


def require_roles(
    *roles: Role,
) -> Callable[[ActorContext], Coroutine[Any, Any, ActorContext]]:
    """Dependency factory: require an authenticated actor holding any of ``roles``.

    Raises 401 when unauthenticated and 403 when authenticated without a role.
    """
    if not roles:
        raise ValueError("require_roles needs at least one role")
    allowed = frozenset(Role(role) for role in roles)

    async def dependency(
        actor: Annotated[ActorContext, Depends(require_actor)],
    ) -> ActorContext:
        if actor.roles.isdisjoint(allowed):
            raise GatewayError(403, "forbidden")
        return actor

    return dependency

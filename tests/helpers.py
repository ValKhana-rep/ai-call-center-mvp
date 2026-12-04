"""Plain test helpers (not fixtures), imported explicitly by test modules."""

import hashlib
from dataclasses import dataclass


def sha256_hex(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Tokens:
    receptionist: str
    automation: str

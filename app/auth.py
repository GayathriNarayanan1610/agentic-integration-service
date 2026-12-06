"""Caller identity: API keys mapped to a principal and a role.

API_KEYS holds comma-separated `key=principal:role` entries, e.g.
    API_KEYS=k1=intake-service:requester,k2=ops-lead:approver
Keys are sent as `X-API-Key: <key>` (or `Authorization: Bearer <key>`).

Fails closed: with AUTH_ENABLED=true and no keys configured, every protected
endpoint returns 401. With AUTH_ENABLED=false (local experiments only) every
caller is the `anonymous` admin, and a warning is logged at startup.
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Header, HTTPException

from .config import settings
from .policy import ROLES, has_permission


@dataclass(frozen=True)
class Principal:
    name: str
    role: str


ANONYMOUS = Principal("anonymous", "admin")


def parse_api_keys(raw: str) -> dict[str, Principal]:
    keys: dict[str, Principal] = {}
    for entry in filter(None, (e.strip() for e in raw.split(","))):
        key, sep, who = entry.partition("=")
        name, sep2, role = who.partition(":")
        if not (sep and sep2 and key and name):
            raise ValueError("API_KEYS entries must look like key=principal:role")
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r} in API_KEYS (expected one of {ROLES})")
        keys[key] = Principal(name, role)
    return keys


_cache: tuple[str, dict[str, Principal]] | None = None


def _keys() -> dict[str, Principal]:
    global _cache
    if _cache is None or _cache[0] != settings.api_keys:
        _cache = (settings.api_keys, parse_api_keys(settings.api_keys))
    return _cache[1]


def authenticate(key: str | None) -> Principal | None:
    if not key:
        return None
    for known, principal in _keys().items():
        if hmac.compare_digest(known.encode(), key.encode()):
            return principal
    return None


async def current_principal(
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> Principal:
    if not settings.auth_enabled:
        return ANONYMOUS
    key = x_api_key
    if not key and authorization and authorization.lower().startswith("bearer "):
        key = authorization[7:].strip()
    principal = authenticate(key)
    if principal is None:
        raise HTTPException(status_code=401, detail="missing or invalid API key")
    return principal


def require(permission: str):
    """Dependency: the caller must hold `permission`."""
    from fastapi import Depends

    async def dep(principal: Principal = Depends(current_principal)) -> Principal:
        if not has_permission(principal.role, permission):
            raise HTTPException(status_code=403, detail=f"role {principal.role!r} lacks {permission}")
        return principal

    return dep

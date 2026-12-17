"""OIDC / JWT bearer tokens for people.

A token is accepted only if all of these hold:
  * it is signed with an allowed asymmetric algorithm (OIDC_ALGORITHMS; never
    `none`, never HMAC) by a key the issuer publishes in its JWKS
  * `iss` equals OIDC_ISSUER and `aud` contains OIDC_AUDIENCE
  * it has `exp`, `iat` and `sub`, and has not expired (OIDC_LEEWAY_SECONDS)

The principal's name is the first present claim of OIDC_PRINCIPAL_CLAIMS.
Its role comes from OIDC_ROLES_CLAIM (a string or a list), optionally renamed
through OIDC_ROLE_MAP. If several known roles are present the strongest wins
(admin > approver > requester > viewer); with none, the caller is
authenticated but has no permissions (403 everywhere).

Microsoft Entra ID example:
    OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0
    OIDC_AUDIENCE=api://<app-client-id>
    OIDC_ROLE_MAP=Agent.Requester=requester,Agent.Approver=approver,Agent.Admin=admin
(app roles defined on the app registration arrive in the `roles` claim).

Fetching keys is blocking I/O, so it runs in a thread. The issuer's key set is
cached for OIDC_JWKS_CACHE_SECONDS, and an unknown `kid` triggers a refetch (at
most once per OIDC_JWKS_REFRESH_COOLDOWN_SECONDS). A rotated-in key works at
once; a retired or revoked key stops working at the next refresh.
"""
from __future__ import annotations

import asyncio
import json
import urllib.request
from typing import Any

import jwt
from jwt import PyJWKClient

from .config import settings

ROLE_STRENGTH = ("admin", "approver", "requester", "viewer")
_ASYMMETRIC = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}


class InvalidToken(Exception):
    pass


def enabled() -> bool:
    return bool(settings.oidc_issuer and settings.oidc_audience)


def looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2


def allowed_algorithms() -> list[str]:
    algs = [a.strip() for a in settings.oidc_algorithms.split(",") if a.strip()]
    unsafe = set(algs) - _ASYMMETRIC
    if unsafe:
        raise ValueError(f"OIDC_ALGORITHMS may only list asymmetric algorithms, not {sorted(unsafe)}")
    return algs


_clients: dict[str, PyJWKClient] = {}


def _discover_jwks_url() -> str:
    url = settings.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration"
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - configured issuer
        return json.load(resp)["jwks_uri"]


def _jwks_client() -> PyJWKClient:
    url = settings.oidc_jwks_url or _discover_jwks_url()
    if url not in _clients:
        # cache_keys=False on purpose: PyJWT's per-kid cache never expires, so a
        # key the issuer retired or revoked would stay trusted until restart.
        # Only the key *set* is cached, and it is replaced on every refresh.
        _clients[url] = PyJWKClient(
            url, cache_keys=False, cache_jwk_set=True, lifespan=settings.oidc_jwks_cache_seconds,
            timeout=10, cooldown_duration=settings.oidc_jwks_refresh_cooldown_seconds,
        )
    return _clients[url]


def _decode(token: str) -> dict[str, Any]:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise InvalidToken(f"malformed token: {exc}") from exc
    algorithms = allowed_algorithms()
    if header.get("alg") not in algorithms:
        raise InvalidToken(f"algorithm {header.get('alg')!r} not allowed")
    try:
        key = _jwks_client().get_signing_key_from_jwt(token).key
        return jwt.decode(
            token,
            key,
            algorithms=algorithms,
            audience=settings.oidc_audience,
            issuer=settings.oidc_issuer,
            leeway=settings.oidc_leeway_seconds,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWKClientError as exc:
        raise InvalidToken(f"signing key not found: {exc}") from exc
    except jwt.PyJWTError as exc:
        raise InvalidToken(str(exc)) from exc


def _role_map() -> dict[str, str]:
    out = {}
    for entry in filter(None, (e.strip() for e in settings.oidc_role_map.split(","))):
        idp, _, ours = entry.partition("=")
        if ours not in ROLE_STRENGTH:
            raise ValueError(f"OIDC_ROLE_MAP maps to unknown role {ours!r}")
        out[idp.strip()] = ours
    return out


def role_from_claims(claims: dict[str, Any]) -> str | None:
    raw = claims.get(settings.oidc_roles_claim) or []
    values = [raw] if isinstance(raw, str) else list(raw)
    mapping = _role_map()
    ours = {mapping.get(v, v) if mapping else v for v in values}
    return next((role for role in ROLE_STRENGTH if role in ours), None)


def principal_from_claims(claims: dict[str, Any]) -> str:
    for claim in (c.strip() for c in settings.oidc_principal_claims.split(",")):
        value = claims.get(claim)
        if value:
            return str(value)
    return str(claims["sub"])


async def authenticate(token: str) -> tuple[str, str | None]:
    """(principal, role) for a valid token; raises InvalidToken otherwise."""
    claims = await asyncio.to_thread(_decode, token)
    return principal_from_claims(claims), role_from_claims(claims)

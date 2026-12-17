"""Phase 8: OIDC bearer tokens. Real RS256 tokens are signed with a key made
for the test; the issuer's public keys are served from a local JWKS file."""
from __future__ import annotations

import base64
import functools
import json
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import oidc
from app.config import settings

from .conftest import APPROVER
from .helpers import HIGH, LOW, events, request

ISSUER = "https://login.example.test/tenant-1/v2.0"
AUDIENCE = "api://agentic-integration-service"


@functools.lru_cache(maxsize=None)
def _cached_key(slot: int):
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _key(slot: int):
    """RSA key number `slot`; generated once per session so the suite stays fast."""
    return _cached_key(slot)


def _jwk(private_key, kid: str) -> dict:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    return {**jwk, "kid": kid, "use": "sig", "alg": "RS256"}


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class IdP:
    """A fake identity provider: signing keys, served over local HTTP."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.keys = {"k1": _key(slot=0)}
        self.publish()
        handler = functools.partial(_Quiet, directory=str(tmp_path))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def jwks_url(self) -> str:
        return f"{self.base}/jwks.json"

    def publish(self) -> None:
        jwks = {"keys": [_jwk(k, kid) for kid, k in self.keys.items()]}
        (self.dir / "jwks.json").write_text(json.dumps(jwks))

    def token(self, *, kid="k1", key=None, alg="RS256", drop=(), **claims) -> str:
        now = int(time.time())
        body = {
            "iss": ISSUER, "aud": AUDIENCE, "sub": f"user-{uuid.uuid4().hex[:6]}",
            "iat": now, "exp": now + 600, "preferred_username": "alice@corp.test",
            "roles": ["requester"], **claims,
        }
        for claim in drop:
            body.pop(claim, None)
        return jwt.encode(body, key or self.keys[kid], algorithm=alg, headers={"kid": kid})


@pytest.fixture
def idp(tmp_path, monkeypatch):
    for var in ("NO_PROXY", "no_proxy"):  # the fake IdP is local
        monkeypatch.setenv(var, "127.0.0.1,localhost")
    provider = IdP(tmp_path)
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_audience", AUDIENCE)
    monkeypatch.setattr(settings, "oidc_jwks_url", provider.jwks_url)
    monkeypatch.setattr(settings, "oidc_role_map", "")
    oidc._clients.clear()
    yield provider
    provider.close()
    oidc._clients.clear()


def bearer(token: str) -> dict:
    return {"X-API-Key": "", "Authorization": f"Bearer {token}"}


# ---- Accepted tokens -------------------------------------------------------------------
async def test_valid_token_starts_a_run_as_that_person(client, idp):
    resp = await client.post("/agent/runs", json=request(LOW), headers=bearer(idp.token()))
    assert resp.status_code == 200 and resp.json()["status"] == "completed"
    started = (await events(client, resp.json()["run_id"]))[0]
    assert started["actor"] == "alice@corp.test"
    assert started["data"]["auth"] == "oidc" and started["data"]["role"] == "requester"


async def test_person_with_approver_role_can_approve(client, idp):
    run_id = (await client.post("/agent/runs", json=request(HIGH))).json()["run_id"]  # service account
    token = idp.token(preferred_username="bob@corp.test", roles=["approver"])
    resp = await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=bearer(token))
    assert resp.status_code == 200 and resp.json()["status"] == "completed"
    resolved = [e for e in await events(client, run_id) if e["event_type"] == "approval_resolved"]
    assert resolved[0]["actor"] == "bob@corp.test"


async def test_entra_style_app_roles_are_mapped(client, idp, monkeypatch):
    monkeypatch.setattr(settings, "oidc_role_map", "Agent.Requester=requester,Agent.Approver=approver")
    token = idp.token(roles=["Agent.Approver"])
    assert (await client.get("/agent/approvals", headers=bearer(token))).status_code == 200
    assert (await client.post("/agent/runs", json=request(LOW), headers=bearer(token))).status_code == 403


def test_strongest_known_role_wins(idp):
    assert oidc.role_from_claims({"roles": ["viewer", "approver"]}) == "approver"
    assert oidc.role_from_claims({"roles": ["requester", "admin"]}) == "admin"
    assert oidc.role_from_claims({"roles": "viewer"}) == "viewer"
    assert oidc.role_from_claims({"roles": ["Finance.Reader"]}) is None
    assert oidc.role_from_claims({}) is None


def test_principal_claim_fallback(idp):
    assert oidc.principal_from_claims({"sub": "s1", "email": "e@x"}) == "e@x"
    assert oidc.principal_from_claims({"sub": "s1"}) == "s1"


async def test_no_role_means_authenticated_but_forbidden(client, idp):
    token = idp.token(roles=[])
    assert (await client.get("/agent/approvals", headers=bearer(token))).status_code == 403


async def test_nobody_approves_their_own_run_with_tokens_either(client, idp):
    token = idp.token(preferred_username="carol@corp.test", roles=["admin"])
    run_id = (await client.post("/agent/runs", json=request(HIGH), headers=bearer(token))).json()["run_id"]
    resp = await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=bearer(token))
    assert resp.status_code == 403
    assert (await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=APPROVER)).status_code == 200


# ---- Rejected tokens ---------------------------------------------------------------------
def _none_alg_token() -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    now = int(time.time())
    return f"{seg({'alg': 'none', 'kid': 'k1'})}.{seg({'iss': ISSUER, 'aud': AUDIENCE, 'sub': 'x', 'iat': now, 'exp': now + 600, 'roles': ['admin']})}."


def _hs256_with_public_key(idp) -> str:
    """Algorithm confusion: an HMAC token keyed with the issuer's *public* key."""
    pem = idp.keys["k1"].public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    import hashlib
    import hmac

    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    now = int(time.time())
    signing_input = f"{seg({'alg': 'HS256', 'kid': 'k1', 'typ': 'JWT'})}.{seg({'iss': ISSUER, 'aud': AUDIENCE, 'sub': 'x', 'iat': now, 'exp': now + 600, 'roles': ['admin']})}"
    sig = base64.urlsafe_b64encode(hmac.new(pem, signing_input.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    return f"{signing_input}.{sig}"


BAD = {
    "expired": lambda idp: idp.token(exp=int(time.time()) - 3600, iat=int(time.time()) - 7200),
    "wrong audience": lambda idp: idp.token(aud="api://some-other-app"),
    "wrong issuer": lambda idp: idp.token(iss="https://evil.example.test/"),
    "missing sub": lambda idp: idp.token(drop=("sub",)),
    "missing exp": lambda idp: idp.token(drop=("exp",)),
    "signed by another key": lambda idp: idp.token(key=_key(slot=1)),
    "unknown key id": lambda idp: idp.token(kid="k-unknown", key=_key(slot=2)),
    "alg none": lambda idp: _none_alg_token(),
    "HS256 keyed with the public key": _hs256_with_public_key,
    "garbage": lambda idp: "not.a.jwt",
}


@pytest.mark.parametrize("case", list(BAD), ids=list(BAD))
async def test_bad_tokens_are_rejected(client, idp, case):
    resp = await client.get("/agent/approvals", headers=bearer(BAD[case](idp)))
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == "Bearer"


async def test_tokens_are_not_accepted_when_oidc_is_off(client, idp, monkeypatch):
    monkeypatch.setattr(settings, "oidc_issuer", None)
    assert (await client.get("/agent/approvals", headers=bearer(idp.token()))).status_code == 401


def test_only_asymmetric_algorithms_can_be_configured(monkeypatch):
    monkeypatch.setattr(settings, "oidc_algorithms", "RS256,HS256")
    with pytest.raises(ValueError):
        oidc.allowed_algorithms()


# ---- Key handling ------------------------------------------------------------------------
async def test_issuer_key_rotation_is_picked_up(client, idp, monkeypatch):
    monkeypatch.setattr(settings, "oidc_jwks_refresh_cooldown_seconds", 0)
    oidc._clients.clear()
    assert (await client.get("/agent/approvals", headers=bearer(idp.token()))).status_code == 200
    idp.keys = {"k2": _key(slot=3)}  # the issuer rotates: k1 retired, k2 published
    idp.publish()
    assert (await client.get("/agent/approvals", headers=bearer(idp.token(kid="k2")))).status_code == 200
    # The retired key stops verifying as soon as the key set is refreshed:
    # no per-key cache keeps it alive until the next restart.
    retired = idp.token(kid="k1", key=_key(slot=0))
    assert (await client.get("/agent/approvals", headers=bearer(retired))).status_code == 401


async def test_keys_found_through_discovery(client, idp, monkeypatch, tmp_path):
    issuer = f"{idp.base}/tenant-1/v2.0"
    well_known = tmp_path / "tenant-1" / "v2.0" / ".well-known"
    well_known.mkdir(parents=True)
    (well_known / "openid-configuration").write_text(json.dumps({"issuer": issuer, "jwks_uri": idp.jwks_url}))
    monkeypatch.setattr(settings, "oidc_issuer", issuer)
    monkeypatch.setattr(settings, "oidc_jwks_url", None)
    oidc._clients.clear()
    assert (await client.get("/agent/approvals", headers=bearer(idp.token(iss=issuer)))).status_code == 200


async def test_api_keys_keep_working_alongside_oidc(client, idp):
    assert (await client.get("/agent/approvals")).status_code == 200  # default X-API-Key
    assert (await client.get("/agent/approvals", headers={"X-API-Key": "", "Authorization": "Bearer test-viewer-key"})).status_code == 200

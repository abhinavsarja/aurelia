"""Authentication tests. No live OpenAI or Keycloak — JWKS is patched."""
from __future__ import annotations

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from aurelia import auth

ISSUER = "http://localhost:8080/realms/aurelia"
AUD = "aurelia-web"
KID = "test-key"


@pytest.fixture(scope="module")
def rsa_keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key()
    jwk = RSAAlgorithm.to_jwk(public)
    if isinstance(jwk, str):
        import json
        jwk = json.loads(jwk)
    jwk["kid"] = KID
    jwk["alg"] = "RS256"
    jwk["use"] = "sig"
    return private, public, jwk


@pytest.fixture
def client(rsa_keys, monkeypatch):
    _private, _public, jwk = rsa_keys
    monkeypatch.setattr(auth, "fetch_jwks", lambda: {"keys": [jwk]})
    monkeypatch.setattr("aurelia.db.load", lambda force=False: {"products": None})
    monkeypatch.setattr(
        "aurelia.db.meta",
        lambda: {
            "skus": 0,
            "weeks": 0,
            "first_week": None,
            "latest_week": None,
            "published_loads": [],
        },
    )
    monkeypatch.setattr("aurelia.analysis.dictionary.build_context", lambda data=None: "")
    from aurelia.api import app
    with TestClient(app) as c:
        yield c


def mint(private, *, aud=AUD, iss=ISSUER, exp=None, nbf=None,
         roles=("viewer",), departments=("Bags",), sub="user-1",
         alg="RS256", kid=KID):
    now = int(time.time())
    payload = {
        "sub": sub,
        "iss": iss,
        "aud": aud,
        "exp": now + 3600 if exp is None else exp,
        "nbf": now - 30 if nbf is None else nbf,
        "iat": now,
        "name": "Test User",
        "email": "test@aurelia.local",
        "realm_access": {"roles": list(roles)},
        "departments": list(departments),
    }
    headers = {"kid": kid} if kid else {}
    return jwt.encode(payload, private, algorithm=alg, headers=headers)


def bearer(client, token):
    return {"Authorization": f"Bearer {token}"}


def test_unauthenticated_ask_401(client):
    r = client.post("/ask", json={"question": "what were bag sales last week"})
    assert r.status_code == 401


def test_unauthenticated_snapshot_401(client):
    r = client.get("/dashboard/snapshot")
    assert r.status_code == 401


def test_unauthenticated_catalog_401(client):
    r = client.get("/dashboard/catalog")
    assert r.status_code == 401


def test_health_public(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "sub" not in body
    assert "email" not in body
    assert "roles" not in body


def test_bearer_wrong_aud_401(client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private, aud="other-app")
    r = client.get("/dashboard/catalog", headers=bearer(client, token))
    assert r.status_code == 401


def test_bearer_wrong_iss_401(client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private, iss="http://evil.example/realms/aurelia")
    r = client.get("/dashboard/catalog", headers=bearer(client, token))
    assert r.status_code == 401


def test_bearer_expired_401(client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private, exp=int(time.time()) - 120)
    r = client.get("/dashboard/catalog", headers=bearer(client, token))
    assert r.status_code == 401


def test_bearer_bad_signature_401(client, rsa_keys):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = mint(other)
    r = client.get("/dashboard/catalog", headers=bearer(client, token))
    assert r.status_code == 401


def test_me_with_valid_bearer(client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private, roles=("viewer",), departments=("Bags",))
    r = client.get("/auth/me", headers=bearer(client, token))
    assert r.status_code == 200
    body = r.json()
    assert body["sub"] == "user-1"
    assert "viewer" in body["roles"]
    assert body["departments"] == ["Bags"]


def test_viewer_reload_403(client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private, roles=("viewer",))
    r = client.post("/reload", headers=bearer(client, token))
    assert r.status_code == 403


def test_admin_reload_200(client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private, roles=("viewer", "admin"))
    r = client.post("/reload", headers=bearer(client, token))
    assert r.status_code == 200
    assert r.json().get("reloaded") is True


def test_cookie_post_foreign_origin_403(client):
    user = auth.User(
        sub="bags.buyer",
        name="Bags Buyer",
        email="bags.buyer@aurelia.local",
        roles=["viewer"],
        departments=["Bags"],
    )
    sid = "cookie-sid-1"
    auth._sessions[sid] = {
        "access_token": "x",
        "refresh_token": "y",
        "id_token": "z",
        "expires_at": time.time() + 3600,
        "user": user,
    }
    client.cookies.set(auth.COOKIE_NAME, sid)
    r = client.post(
        "/ask",
        json={"question": "hello"},
        headers={"Origin": "http://evil.example"},
    )
    assert r.status_code == 403


def test_cookie_post_matching_origin_not_csrf(client, monkeypatch):
    user = auth.User(
        sub="bags.buyer",
        name="Bags Buyer",
        email="bags.buyer@aurelia.local",
        roles=["viewer"],
        departments=["Bags"],
    )
    sid = "cookie-sid-2"
    auth._sessions[sid] = {
        "access_token": "x",
        "refresh_token": "y",
        "id_token": "z",
        "expires_at": time.time() + 3600,
        "user": user,
    }
    monkeypatch.setattr(
        "aurelia.api._agent",
        type("A", (), {"ask": staticmethod(lambda q, user=None: {"question": q, "answer": "ok"})})(),
    )
    client.cookies.set(auth.COOKIE_NAME, sid)
    r = client.post(
        "/ask",
        json={"question": "hello"},
        headers={"Origin": "http://localhost:5173"},
    )
    assert r.status_code != 403
    assert r.status_code == 200

"""Authorization (departments, tools, RAG). No live OpenAI calls."""
from __future__ import annotations

import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from aurelia import auth
from aurelia.access import (
    ALL_DEPARTMENTS,
    NOT_PERMITTED,
    document_acl,
    document_visible,
)
from aurelia.agent import Agent
from aurelia.auth import User
from aurelia.tools import TOOLS

ISSUER = "http://localhost:8180/realms/aurelia"
AUD = "aurelia-web"
KID = "test-key"


def bags_buyer() -> User:
    return User(
        sub="bags.buyer",
        name="Bags Buyer",
        email="bags.buyer@aurelia.local",
        roles=["viewer"],
        departments=["Bags"],
    )


def admin_user() -> User:
    return User(
        sub="regional.head",
        name="Regional Head",
        email="regional.head@aurelia.local",
        roles=["viewer", "admin"],
        departments=list(ALL_DEPARTMENTS),
    )


@pytest.fixture(scope="module")
def rsa_keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key()
    jwk = RSAAlgorithm.to_jwk(public)
    if isinstance(jwk, str):
        jwk = json.loads(jwk)
    jwk["kid"] = KID
    jwk["alg"] = "RS256"
    jwk["use"] = "sig"
    return private, public, jwk


def mint(private, *, roles=("viewer",), departments=("Bags",), sub="bags.buyer"):
    now = int(time.time())
    payload = {
        "sub": sub,
        "iss": ISSUER,
        "aud": AUD,
        "exp": now + 3600,
        "nbf": now - 30,
        "iat": now,
        "name": sub,
        "email": f"{sub}@aurelia.local",
        "realm_access": {"roles": list(roles)},
        "departments": list(departments),
    }
    return jwt.encode(payload, private, algorithm="RS256", headers={"kid": KID})


@pytest.fixture
def live_client(rsa_keys, monkeypatch):
    _private, _public, jwk = rsa_keys
    monkeypatch.setattr(auth, "fetch_jwks", lambda: {"keys": [jwk]})
    try:
        from aurelia import db
        db.load()
    except Exception as e:
        pytest.skip(f"postgres not available: {e}")
    from aurelia.api import app
    with TestClient(app) as c:
        yield c


def test_bags_buyer_eyewear_snapshot_403(live_client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private)
    r = live_client.get(
        "/dashboard/snapshot",
        params={"department": "Eyewear"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 403


def test_bags_buyer_catalog_only_bags(live_client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private)
    r = live_client.get("/dashboard/catalog", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    names = [d["name"] for d in r.json()["departments"]]
    assert names == ["Bags"]


def test_bags_buyer_snapshot_no_department_only_bags(live_client, rsa_keys):
    private, _, _ = rsa_keys
    token = mint(private)
    r = live_client.get("/dashboard/snapshot", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    labels = r.json()["dept_variance"]["labels"]
    assert labels == ["Bags"]
    table_names = [row["name"] for row in r.json()["table"]["rows"]]
    assert table_names == ["Bags"]


def test_agent_eyewear_tool_not_executed(monkeypatch):
    executed = []

    def boom(**kwargs):
        executed.append(kwargs)
        raise AssertionError("get_sales must not run for Eyewear")

    agent = Agent(TOOLS, "dictionary")
    agent.registry["get_sales"] = boom

    class Fn:
        name = "get_sales"
        arguments = json.dumps({"department": "Eyewear"})

    class Call:
        id = "call_1"
        function = Fn()

    class Msg:
        tool_calls = [Call()]
        content = None

        def model_dump(self, exclude_none=True):
            return {"role": "assistant", "tool_calls": [{"id": "call_1"}]}

    rounds = {"n": 0}

    def fake_call(self, msgs, *, tools=False, tool_choice=None):
        rounds["n"] += 1
        if rounds["n"] == 1:
            return Msg()
        return type("Reply", (), {
            "tool_calls": None,
            "content": "I can't share Eyewear figures — that department is outside your access.",
        })()

    monkeypatch.setattr(Agent, "_call", fake_call)
    result = agent.ask("how is eyewear doing", user=bags_buyer())
    assert executed == []
    assert result["tool_results"]
    assert result["tool_results"][0]["error"] == NOT_PERMITTED
    assert "outside your access" in (result["answer"] or "").lower() or \
        "can't" in (result["answer"] or "").lower() or \
        "cannot" in (result["answer"] or "").lower() or \
        "not permitted" in json.dumps(result["tool_results"])


def test_rag_buying_committee_hidden_from_bags_buyer():
    roles, depts = document_acl(
        "data/documents/Buying_Committee_Minutes_2026-07-20.md",
        "Buying Committee Minutes",
    )
    assert roles == ["admin"]
    assert not document_visible(bags_buyer(), roles, depts)
    assert document_visible(admin_user(), roles, depts)


def test_rag_category_review_is_eyewear_only():
    roles, depts = document_acl(
        "data/documents/Eyewear_Category_Review_2026-07.md",
        "Eyewear Category Review",
    )
    assert "Eyewear" in depts
    assert document_visible(
        User(sub="e", name="e", email=None, roles=["viewer"], departments=["Eyewear"]),
        roles, depts,
    )
    assert not document_visible(bags_buyer(), roles, depts)

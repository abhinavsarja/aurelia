"""FastAPI service. Health, ask, and reload."""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from aurelia import auth, db, dashboard
from aurelia.agent import Agent
from aurelia.analysis.dictionary import build_context
from aurelia.jsonutil import jsonable
from aurelia.tools import TOOLS

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

_agent: Agent | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _agent
    data = db.load()
    _agent = Agent(TOOLS, build_context(data))
    log.info("agent ready")
    yield


app = FastAPI(title="AURELIA", version="0.1", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET") or "dev-only-sessionmiddleware-not-for-prod",
    same_site="lax",
    https_only=auth.cookie_secure(),
)


class Ask(BaseModel):
    question: str


@app.get("/health")
def health():
    return {"status": "ok", **db.meta()}


@app.get("/auth/login")
async def auth_login(request: Request):
    return await auth.login(request)


@app.get("/auth/callback")
async def auth_callback(request: Request):
    return await auth.callback(request)


@app.post("/auth/logout")
async def auth_logout(request: Request):
    auth._check_csrf(request)
    return await auth.logout(request)


@app.get("/auth/me")
def auth_me(request: Request):
    return auth.me(request)


@app.post("/ask")
def ask(body: Ask, user: auth.User = Depends(auth.viewer_user)):
    if not body.question.strip():
        raise HTTPException(400, "empty question")
    log.info("ask sub=%s departments=%s q=%r", user.sub, user.departments, body.question[:120])
    return jsonable(_agent.ask(body.question, user=user))


@app.post("/reload")
def reload(user: auth.User = Depends(auth.admin_user)):
    """Call after a weekly publish. Refresh frames and rebuild the agent dictionary."""
    global _agent
    data = db.load(force=True)
    _agent = Agent(TOOLS, build_context(data))
    return {"reloaded": True, **db.meta()}


@app.get("/dashboard/catalog")
def dashboard_catalog(user: auth.User = Depends(auth.viewer_user)):
    return dashboard.catalog(user=user)


@app.get("/dashboard/snapshot")
def dashboard_snapshot(
    week: str | None = None,
    department: str | None = None,
    model: str | None = None,
    sku: str | None = None,
    channel: str = "all",
    user: auth.User = Depends(auth.viewer_user),
):
    return dashboard.snapshot(
        week=week,
        department=department or None,
        model=model or None,
        sku=sku or None,
        channel=channel,
        user=user,
    )

"""
OIDC login (Authorization Code + PKCE) and request authentication.

The browser never holds tokens. Authlib talks to Keycloak; we keep the tokens
in a server-side session and give the browser only an HttpOnly session cookie.
API callers may instead send Authorization: Bearer <access token>.
"""
from __future__ import annotations

import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt
from authlib.integrations.starlette_client import OAuth
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from jwt.algorithms import RSAAlgorithm

log = logging.getLogger(__name__)

COOKIE_NAME = "aurelia_session"
ALG_ALLOWLIST = ("RS256",)

# Local demo only. Token store is per-process; restart logs everyone out.
_sessions: dict[str, dict[str, Any]] = {}
_jwks_cache: dict[str, Any] | None = None
_jwks_fetched_at = 0.0
_oauth: OAuth | None = None


def _issuer() -> str:
    return os.getenv("KEYCLOAK_ISSUER", "http://localhost:8180/realms/aurelia").rstrip("/")


def _client_id() -> str:
    return os.getenv("OIDC_CLIENT_ID", "aurelia-web")


def _client_secret() -> str:
    return os.getenv("OIDC_CLIENT_SECRET", "")


def _session_secret() -> str:
    secret = os.getenv("SESSION_SECRET", "")
    if not secret:
        raise RuntimeError("SESSION_SECRET is not set")
    return secret


def app_base_url() -> str:
    return os.getenv("APP_BASE_URL", "http://localhost:5173").rstrip("/")


def cookie_secure() -> bool:
    return app_base_url().startswith("https://")


@dataclass
class User:
    sub: str
    name: str
    email: str | None
    roles: list[str] = field(default_factory=list)
    departments: list[str] = field(default_factory=list)

    def has_role(self, role: str) -> bool:
        return role in self.roles

    def is_viewer(self) -> bool:
        return self.has_role("viewer") or self.has_role("admin")

    def is_admin(self) -> bool:
        return self.has_role("admin")

    def to_me(self) -> dict:
        return {
            "sub": self.sub,
            "name": self.name,
            "email": self.email,
            "roles": list(self.roles),
            "departments": list(self.departments),
        }


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple, set)):
        return [str(x) for x in value if x]
    return []


def user_from_claims(claims: dict) -> User:
    realm = claims.get("realm_access") or {}
    roles = _as_list(realm.get("roles") if isinstance(realm, dict) else None)
    roles += _as_list(claims.get("roles"))
    # drop Keycloak internals
    roles = [r for r in dict.fromkeys(roles)
             if r in ("viewer", "admin") or not r.startswith("default-roles")]
    name = (claims.get("name")
            or claims.get("preferred_username")
            or claims.get("sub")
            or "")
    return User(
        sub=str(claims.get("sub") or ""),
        name=str(name),
        email=claims.get("email"),
        roles=roles,
        departments=_as_list(claims.get("departments")),
    )


def fetch_jwks() -> dict:
    """Keycloak JWKS. Tests patch this."""
    global _jwks_cache, _jwks_fetched_at
    now = time.time()
    if _jwks_cache and now - _jwks_fetched_at < 300:
        return _jwks_cache
    url = f"{_issuer()}/protocol/openid-connect/certs"
    r = httpx.get(url, timeout=10.0)
    r.raise_for_status()
    _jwks_cache = r.json()
    _jwks_fetched_at = now
    return _jwks_cache


def _key_for_token(token: str):
    header = jwt.get_unverified_header(token)
    alg = header.get("alg")
    if alg not in ALG_ALLOWLIST:
        raise jwt.InvalidAlgorithmError(f"alg {alg} is not allowed")
    kid = header.get("kid")
    jwks = fetch_jwks()
    for jwk in jwks.get("keys") or []:
        if kid is None or jwk.get("kid") == kid:
            return RSAAlgorithm.from_jwk(jwk)
    raise jwt.InvalidTokenError("signing key not found in JWKS")


def verify_access_token(token: str) -> User:
    """
    Local JWT checks: RS256, iss, aud=aurelia-web, exp/nbf.
    Does not call the userinfo endpoint.
    """
    try:
        key = _key_for_token(token)
        claims = jwt.decode(
            token,
            key=key,
            algorithms=list(ALG_ALLOWLIST),
            issuer=_issuer(),
            audience=_client_id(),
            options={
                "require": ["exp", "iss", "aud"],
                "verify_nbf": True,
            },
        )
    except jwt.PyJWTError as e:
        raise HTTPException(401, "invalid token") from e
    user = user_from_claims(claims)
    if not user.sub:
        raise HTTPException(401, "invalid token")
    return user


def oauth() -> OAuth:
    global _oauth
    if _oauth is None:
        secret = _client_secret()
        if not secret:
            raise RuntimeError("OIDC_CLIENT_SECRET is not set")
        _oauth = OAuth()
        _oauth.register(
            name="keycloak",
            client_id=_client_id(),
            client_secret=secret,
            server_metadata_url=f"{_issuer()}/.well-known/openid-configuration",
            client_kwargs={
                "scope": "openid profile email",
                "code_challenge_method": "S256",
            },
        )
    return _oauth


def _set_session_cookie(response, sid: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        sid,
        httponly=True,
        samesite="lax",
        secure=cookie_secure(),
        path="/",
        max_age=60 * 60 * 10,
    )


def _clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def _store_tokens(token: dict, user: User) -> str:
    sid = secrets.token_urlsafe(32)
    exp = token.get("expires_at")
    if not exp:
        exp = time.time() + int(token.get("expires_in") or 300)
    _sessions[sid] = {
        "access_token": token.get("access_token"),
        "refresh_token": token.get("refresh_token"),
        "id_token": token.get("id_token"),
        "expires_at": float(exp),
        "user": user,
    }
    return sid


def _refresh_session(sess: dict) -> bool:
    refresh = sess.get("refresh_token")
    if not refresh:
        return False
    try:
        r = httpx.post(
            f"{_issuer()}/protocol/openid-connect/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": _client_id(),
                "client_secret": _client_secret(),
            },
            timeout=10.0,
        )
        if r.status_code != 200:
            log.info("token refresh failed: %s", r.status_code)
            return False
        token = r.json()
    except httpx.HTTPError as e:
        log.info("token refresh error: %s", e)
        return False
    sess["access_token"] = token.get("access_token") or sess.get("access_token")
    if token.get("refresh_token"):
        sess["refresh_token"] = token["refresh_token"]
    if token.get("id_token"):
        sess["id_token"] = token["id_token"]
    sess["expires_at"] = time.time() + int(token.get("expires_in") or 300)
    if sess.get("access_token"):
        try:
            sess["user"] = verify_access_token(sess["access_token"])
        except HTTPException:
            pass
    return True


def _user_from_session(sid: str) -> User:
    sess = _sessions.get(sid)
    if not sess:
        raise HTTPException(401, "not authenticated")
    if time.time() >= float(sess.get("expires_at") or 0) - 15:
        if not _refresh_session(sess):
            _sessions.pop(sid, None)
            raise HTTPException(401, "session expired")
    user = sess.get("user")
    if not isinstance(user, User):
        raise HTTPException(401, "not authenticated")
    return user


def _check_csrf(request: Request) -> None:
    if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
        return
    origin = request.headers.get("origin") or request.headers.get("Origin")
    if origin != app_base_url():
        raise HTTPException(403, "csrf origin mismatch")


def current_user(request: Request) -> User:
    """Cookie session or Bearer access token. Missing/invalid → 401."""
    authz = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    if authz.lower().startswith("bearer "):
        token = authz.split(" ", 1)[1].strip()
        if not token:
            raise HTTPException(401, "not authenticated")
        return verify_access_token(token)

    sid = request.cookies.get(COOKIE_NAME)
    if not sid:
        raise HTTPException(401, "not authenticated")
    _check_csrf(request)
    return _user_from_session(sid)


def require_viewer(user: User = None) -> User:
    # FastAPI will inject when used as Depends(require_viewer) via the wrapper below.
    if user is None:
        raise HTTPException(401, "not authenticated")
    if not user.is_viewer():
        raise HTTPException(403, "viewer role required")
    return user


def require_admin(user: User = None) -> User:
    if user is None:
        raise HTTPException(401, "not authenticated")
    if not user.is_admin():
        raise HTTPException(403, "admin role required")
    return user


def viewer_user(request: Request) -> User:
    return require_viewer(current_user(request))


def admin_user(request: Request) -> User:
    return require_admin(current_user(request))


async def login(request: Request):
    redirect_uri = f"{app_base_url()}/api/auth/callback"
    client = oauth().create_client("keycloak")
    await client.load_server_metadata()
    return await client.authorize_redirect(request, redirect_uri)


async def callback(request: Request):
    client = oauth().create_client("keycloak")
    await client.load_server_metadata()
    token = await client.authorize_access_token(request)
    claims = token.get("userinfo")
    if not claims and token.get("id_token"):
        claims = await client.parse_id_token(request, token)
    if not claims:
        # fall back to the access token we just received
        user = verify_access_token(token["access_token"])
    else:
        user = user_from_claims(dict(claims))
        if token.get("access_token"):
            try:
                user = verify_access_token(token["access_token"])
            except HTTPException:
                pass
    sid = _store_tokens(token, user)
    response = RedirectResponse(url=f"{app_base_url()}/", status_code=302)
    _set_session_cookie(response, sid)
    return response


async def logout(request: Request):
    sid = request.cookies.get(COOKIE_NAME)
    id_token = None
    if sid:
        sess = _sessions.pop(sid, None) or {}
        id_token = sess.get("id_token")
    end = f"{_issuer()}/protocol/openid-connect/logout"
    params = [f"client_id={_client_id()}"]
    params.append(f"post_logout_redirect_uri={app_base_url()}/")
    if id_token:
        params.append(f"id_token_hint={id_token}")
    response = RedirectResponse(url=end + "?" + "&".join(params), status_code=302)
    _clear_session_cookie(response)
    return response


def me(request: Request):
    try:
        user = current_user(request)
    except HTTPException as e:
        if e.status_code == 401:
            return JSONResponse({"detail": "not authenticated"}, status_code=401)
        raise
    return user.to_me()

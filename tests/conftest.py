"""Shared test env. Set OIDC vars before the app module reads them."""
from __future__ import annotations

import os

os.environ.setdefault("KEYCLOAK_ISSUER", "http://localhost:8080/realms/aurelia")
os.environ.setdefault("OIDC_CLIENT_ID", "aurelia-web")
os.environ.setdefault("OIDC_CLIENT_SECRET", "dev-aurelia-web-secret")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-not-for-production")
os.environ.setdefault("APP_BASE_URL", "http://localhost:5173")
# tests never call OpenAI
os.environ.setdefault("OPENAI_API_KEY", "test-not-used")

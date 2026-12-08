"""Pytest fixtures for the 谱扬 backend.

Database-backed tests use a dedicated ``wangxu_test`` database (created on the
local Postgres if DATABASE_URL points at the default). Pure engine tests do not
need a database and always run. Set ``DATABASE_URL`` to point at any Postgres
to run the API tests against it; if no server is reachable the API tests skip.
"""
from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

# Defaults must be in place before core.config is imported anywhere.
os.environ.setdefault("PROJECT_ID", "wangxu-0078")
os.environ.setdefault("JWT_SECRET", "local-demo-change-this-jwt-key-at-deployment")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:16379/0")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://wangxu:wangxu-local-only@127.0.0.1:18157/wangxu_test",
)
os.environ.setdefault("SEED_DEMO", "false")

import pytest  # noqa: E402

from core.passwords import encode_password  # noqa: E402

TEST_USERS = {
    "pytest_admin": ("admin", "pytest-admin-pw-2026"),
    "pytest_op": ("operator", "pytest-op-pw-2026"),
    "pytest_viewer": ("viewer", "pytest-viewer-pw-2026"),
}


def _ensure_database() -> None:
    url = os.environ["DATABASE_URL"]
    parsed = urlparse(url)
    target = parsed.path.lstrip("/") or "wangxu_test"
    maintenance = urlunparse((
        parsed.scheme,
        f"{parsed.username or 'postgres'}:{parsed.password or ''}"
        f"@{parsed.hostname or '127.0.0.1'}:{parsed.port or 5432}",
        "/postgres", "", "", "",
    ))
    import psycopg

    with psycopg.connect(maintenance, autocommit=True, connect_timeout=5) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (target,)).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{target}"')


@pytest.fixture(scope="session")
def db_ready():
    try:
        _ensure_database()
        from core.bootstrap import migrate
        from core.db import transaction

        migrate()
        with transaction() as conn:
            conn.execute("SELECT 1 FROM users LIMIT 1")
            for username, (role, password) in TEST_USERS.items():
                conn.execute(
                    "INSERT INTO users(username,password,role,active) VALUES (%s,%s,%s,true) "
                    "ON CONFLICT (username) DO UPDATE SET role=EXCLUDED.role, active=true",
                    (username, encode_password(password), role),
                )
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"Postgres-backed tests skipped: {exc}")
    return True


@pytest.fixture
def clean_db(db_ready):
    from core.db import transaction

    with transaction() as conn:
        tables = [
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public'"
            ).fetchall()
        ]
        targets = [t for t in tables if t not in ("users", "schema_migrations")]
        if targets:
            quoted = ", ".join(f'"{t}"' for t in targets)
            conn.execute(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE")
        for username, (role, password) in TEST_USERS.items():
            conn.execute(
                "INSERT INTO users(username,password,role,active) VALUES (%s,%s,%s,true) "
                "ON CONFLICT (username) DO NOTHING",
                (username, encode_password(password), role),
            )
    yield


@pytest.fixture
def client(clean_db):
    from fastapi.testclient import TestClient
    from main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def tokens(client):
    result = {}
    for username, (_, password) in TEST_USERS.items():
        response = client.post("/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        result[username] = response.json()["access_token"]
    return result


def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}

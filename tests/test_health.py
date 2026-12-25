import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from httpx import AsyncClient
from sqlalchemy.exc import SQLAlchemyError

from app.core.security import create_access_token
from app.db.session import get_db_session
from app.main import app


async def test_liveness_and_readiness(client: AsyncClient) -> None:
    health = await client.get("/health")
    ready = await client.get("/ready")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ready",
        "dependencies": {"database": "ok", "redis": "ok"},
    }


async def test_redis_outage_is_reported_as_degraded_but_still_ready(
    client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(app.state.link_cache, "ping", AsyncMock(return_value=False))
    response = await client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "dependencies": {"database": "ok", "redis": "unavailable"},
    }


@asynccontextmanager
async def failing_database(error: Exception) -> AsyncIterator[None]:
    class FailingSession:
        async def execute(self, *args):  # type: ignore[no-untyped-def]
            raise error

        async def scalar(self, *args):  # type: ignore[no-untyped-def]
            raise error

    async def failing_session():  # type: ignore[no-untyped-def]
        yield FailingSession()

    app.dependency_overrides[get_db_session] = failing_session
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_db_session)


# An unreachable PostgreSQL raises a plain OSError; a failed query raises SQLAlchemyError.
DATABASE_ERRORS = (
    SQLAlchemyError("sensitive database detail"),
    ConnectionRefusedError("sensitive database detail"),
)


async def test_postgres_outage_fails_readiness_but_not_liveness(client: AsyncClient) -> None:
    for error in DATABASE_ERRORS:
        async with failing_database(error):
            ready = await client.get("/ready")
            health = await client.get("/health")

        assert ready.status_code == 503
        assert ready.json() == {
            "status": "not_ready",
            "dependencies": {"database": "unavailable", "redis": "ok"},
        }
        assert health.status_code == 200


async def test_unhandled_database_error_uses_sanitized_503_response(client: AsyncClient) -> None:
    headers = {"Authorization": f"Bearer {create_access_token(str(uuid.uuid4()))}"}
    for error in DATABASE_ERRORS:
        async with failing_database(error):
            response = await client.get("/api/v1/urls", headers=headers)

        assert response.status_code == 503
        assert response.json() == {"detail": "Database operation temporarily unavailable"}
        assert "sensitive" not in response.text

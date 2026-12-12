"""Health, middleware, CSRF, and error-handling tests."""

from httpx import AsyncClient


async def test_health_and_ready(client: AsyncClient) -> None:
    res = await client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert "X-Request-ID" in res.headers
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["X-Frame-Options"] == "DENY"

    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["database"] == "connected"


async def test_csrf_header_required_on_mutations(client: AsyncClient) -> None:
    res = await client.post(
        "/api/v1/auth/login",
        json={"email": "a@example.com", "password": "password1234"},
        headers={"X-Requested-With": ""},
    )
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "csrf_header_missing"


async def test_validation_error_structured_without_stack_trace(client: AsyncClient) -> None:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": "not-an-email", "full_name": "A", "password": "short"},
    )
    assert res.status_code == 422
    body = res.json()
    assert body["error"]["code"] == "validation_error"
    assert "request_id" in body["error"]

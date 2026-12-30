from fastapi.testclient import TestClient

from episode_calendar.api.main import app


def test_application_starts_and_reports_health() -> None:
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_production_app_disables_interactive_api_documentation() -> None:
    paths = {route.path for route in app.routes if hasattr(route, "path")}
    assert "/docs" not in paths
    assert "/redoc" not in paths
    assert "/openapi.json" not in paths


def test_application_adds_security_headers() -> None:
    with TestClient(app) as client:
        response = client.get("/health", headers={"x-forwarded-proto": "https"})

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["permissions-policy"] == "camera=(), geolocation=(), microphone=()"
    assert response.headers["strict-transport-security"] == ("max-age=31536000; includeSubDomains")

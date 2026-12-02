from fastapi.testclient import TestClient
from app.config import settings
from app.main import app


def test_router_prefix(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    client = TestClient(app)
    # These shouldn't exist due to normalized paths
    assert client.get("/api/v1/logs/logs/search").status_code in (404, 405)
    # New path under normalized scheme
    # A valid query reaches authentication instead of failing input validation.
    res = client.get("/api/v1/logs/search", params={"query": "fixture"})
    assert res.status_code == 401

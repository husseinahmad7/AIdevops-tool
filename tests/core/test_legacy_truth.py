import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException


def load_legacy(monkeypatch, folder, filename, settings):
    name = "test_" + folder.replace("-", "_")
    package = types.ModuleType(name)
    package.__path__ = []
    config = types.ModuleType(name + ".config")
    config.settings = types.SimpleNamespace(**settings)
    monkeypatch.setitem(sys.modules, name, package)
    monkeypatch.setitem(sys.modules, name + ".config", config)
    path = Path(__file__).resolve().parents[2] / folder / "app" / filename
    spec = importlib.util.spec_from_file_location(name + ".module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_legacy_pipeline_does_not_fabricate_success(monkeypatch):
    module = load_legacy(
        monkeypatch, "cicd-optimization", "routes.py", {"auth_enabled": False}
    )
    app = FastAPI()
    app.include_router(module.router)

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/pipelines")).status_code == 503
            assert (await client.get("/metrics")).status_code == 503
            response = await client.post("/pipelines/example/optimize", json={})
            assert response.status_code == 501
            assert response.json()["detail"]["optimization_applied"] is False

    asyncio.run(exercise())


def test_identity_outage_does_not_accept_unrevoked_claims(monkeypatch):
    module = load_legacy(
        monkeypatch,
        "api-gateway",
        "auth.py",
        {
            "JWT_SECRET_KEY": "fixture-key-not-for-production-0123456789",
            "JWT_ALGORITHM": "HS256",
            "JWT_ACCESS_TOKEN_EXPIRE_MINUTES": 5,
            "USER_MANAGEMENT_URL": "https://identity.invalid",
        },
    )
    token = asyncio.run(
        module.create_access_token({"sub": "operator", "user_id": "1", "role": "admin"})
    )

    async def unavailable(*_, **__):
        raise httpx.ConnectError("fixture identity outage")

    monkeypatch.setattr(httpx.AsyncClient, "get", unavailable)
    with pytest.raises(HTTPException) as result:
        asyncio.run(module.get_current_user(token))
    assert result.value.status_code == 503

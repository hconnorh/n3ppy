import httpx
import pytest
from fastapi.testclient import TestClient

import app as health_app

TOKEN = "test-token-123"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("HEALTH_TOKEN", TOKEN)
    return TestClient(health_app.app)


def auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


def test_health_requires_token(client):
    assert client.get("/health").status_code == 401


def test_health_rejects_wrong_token(client):
    assert client.get("/health", headers=auth("wrong")).status_code == 401


def test_missing_server_token_fails_closed(monkeypatch):
    monkeypatch.delenv("HEALTH_TOKEN", raising=False)
    resp = TestClient(health_app.app).get("/health", headers=auth())
    assert resp.status_code == 503


def test_livez_ok(client):
    resp = client.get("/livez", headers=auth())
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_health_gateway_up(client, monkeypatch):
    async def fake_probe():
        return {"reachable": True, "status_code": 200, "latency_ms": 1.2}

    monkeypatch.setattr(health_app, "probe_gateway", fake_probe)
    resp = client.get("/health", headers=auth())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["gateway"]["reachable"] is True


def test_health_gateway_down(client, monkeypatch):
    async def fake_probe():
        return {"reachable": False, "error": "ConnectError", "latency_ms": 5000.0}

    monkeypatch.setattr(health_app, "probe_gateway", fake_probe)
    resp = client.get("/health", headers=auth())
    assert resp.status_code == 503
    assert resp.json()["status"] == "degraded"


def test_probe_gateway_reports_unreachable(monkeypatch):
    import asyncio

    monkeypatch.setattr(
        health_app, "GATEWAY_PROBE_URL", "http://127.0.0.1:1/healthz"
    )
    result = asyncio.run(health_app.probe_gateway())
    assert result["reachable"] is False
    assert "error" in result

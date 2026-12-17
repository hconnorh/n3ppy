"""n3ppy health sidecar.

Authenticated /health endpoint that probes the OpenClaw gateway's built-in
/healthz over the compose network. Bound to the Tailscale IP by compose;
auth is a static bearer token (HEALTH_TOKEN) on top of that.
"""

import os
import secrets
import time

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

GATEWAY_PROBE_URL = os.environ.get("GATEWAY_PROBE_URL", "http://n3ppy:18789/healthz")
PROBE_TIMEOUT_S = float(os.environ.get("PROBE_TIMEOUT_S", "5"))

app = FastAPI(title="n3ppy-health", docs_url=None, redoc_url=None, openapi_url=None)
_bearer = HTTPBearer(auto_error=False)


def require_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    expected = os.environ.get("HEALTH_TOKEN", "")
    if not expected:
        # Misconfiguration must never fail open
        raise HTTPException(status_code=503, detail="health token not configured")
    if credentials is None or not secrets.compare_digest(
        credentials.credentials, expected
    ):
        raise HTTPException(
            status_code=401,
            detail="invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def probe_gateway() -> dict:
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S) as client:
            resp = await client.get(GATEWAY_PROBE_URL)
        return {
            "reachable": resp.status_code == 200,
            "status_code": resp.status_code,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
        }
    except httpx.HTTPError as exc:
        return {
            "reachable": False,
            "error": type(exc).__name__,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
        }


@app.get("/livez", dependencies=[Depends(require_token)])
async def livez() -> dict:
    return {"status": "ok"}


@app.get("/health", dependencies=[Depends(require_token)])
async def health() -> JSONResponse:
    gateway = await probe_gateway()
    healthy = gateway["reachable"]
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "ok" if healthy else "degraded",
            "gateway": gateway,
        },
    )

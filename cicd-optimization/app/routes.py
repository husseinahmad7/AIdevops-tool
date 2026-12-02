"""Legacy advisory API. A disconnected provider is unavailable, never successful."""

from typing import Any, Dict, Optional

import requests
from fastapi import APIRouter, Depends, Header, HTTPException

from .config import settings

router = APIRouter()


def verify_token(authorization: Optional[str] = Header(None)):
    if not settings.auth_enabled:
        return {"id": "test-user", "role": "admin"}
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Bearer token required")
    try:
        response = requests.get(
            f"{settings.user_management_url}/api/v1/users/validate",
            headers={"Authorization": authorization},
            timeout=5,
        )
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=503, detail="Identity provider unavailable"
        ) from exc
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid token")
    return response.json()


def unavailable():
    raise HTTPException(
        status_code=503,
        detail={
            "status": "unavailable",
            "reason": "No pipeline provider connected",
            "observations": [],
        },
    )


@router.get("/pipelines")
async def get_pipelines(user: dict = Depends(verify_token)):
    unavailable()


@router.get("/pipelines/{pipeline_id}/analysis")
async def analyze_pipeline(pipeline_id: str, user: dict = Depends(verify_token)):
    unavailable()


@router.post("/pipelines/{pipeline_id}/optimize")
async def optimize_pipeline(
    pipeline_id: str,
    optimization_config: Dict[str, Any],
    user: dict = Depends(verify_token),
):
    raise HTTPException(
        status_code=501,
        detail={
            "optimization_applied": False,
            "reason": "No optimization executor is implemented in this legacy service",
        },
    )


@router.get("/metrics")
async def get_metrics(user: dict = Depends(verify_token)):
    unavailable()

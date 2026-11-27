"""Daily market API. Runnable on Python 3.8+ independently of legacy endpoints."""
from pathlib import Path
from typing import Any, Dict
import os

from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from trend_pipeline.storage import DEFAULT_DATA_DIR, INDUSTRIES, market_payload

router = APIRouter()


@router.get("/api/trend-market")
def get_market(industry: str = Query(default="cafe-dessert")) -> Dict[str, Any]:
    if industry not in INDUSTRIES:
        raise HTTPException(status_code=404, detail="지원하지 않는 업종입니다.")
    try:
        return market_payload(industry, Path(os.getenv("TREND_DATA_DIR", str(DEFAULT_DATA_DIR))))
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=503, detail="분석 결과를 읽을 수 없습니다. 잠시 후 다시 시도하세요.")


@router.get("/api/market-health")
def market_health() -> Dict[str, Any]:
    return {"status": "ok", "service": "daily-trend-market", "industries": list(INDUSTRIES)}


app = FastAPI(title="Daily Tourism Trend Market", version="3.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["GET"], allow_headers=["*"],
)
app.include_router(router)

# `npm run build` in server produces the same dashboard as the development app.
# API routes are registered first; missing builds still allow API-only startup.
frontend_dir = Path(__file__).resolve().parents[1] / "dist"
if frontend_dir.is_dir():
    app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="dashboard")

from fastapi import APIRouter, HTTPException, Request

from app.database import check_database

router = APIRouter()


@router.get("/health")
def health(request: Request):
    try:
        available = check_database(request.app.state.settings)
    except Exception:
        available = False
    if not available:
        raise HTTPException(status_code=503, detail="Database unavailable.")
    return {"status": "ok", "database": "ok"}

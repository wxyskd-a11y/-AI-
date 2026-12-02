from fastapi import APIRouter, HTTPException, Request

from app.database import check_database
from app.models.http import ErrorResponse, HealthResponse

router = APIRouter()


@router.get("/health", response_model=HealthResponse, responses={503: {"model": ErrorResponse}})
def health(request: Request) -> HealthResponse:
    try:
        available = check_database(request.app.state.settings)
    except Exception:
        available = False
    if not available:
        raise HTTPException(status_code=503, detail="Database unavailable.")
    return HealthResponse()

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from quant_research.api.health import build_health_response
from quant_research.config import get_settings
from quant_research.db.session import get_session
from quant_research.domain.operations_schemas import HealthResponse, LivenessResponse

router = APIRouter()


@router.get("/startup", response_model=LivenessResponse)
def liveness() -> LivenessResponse:
    """Report only that the migrated API process is serving requests."""

    return LivenessResponse()


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "database unavailable"}},
)
def health(session: Session = Depends(get_session)) -> HealthResponse:
    """Return 200 whenever the database answers; ``status`` summarizes what needs attention."""

    try:
        session.execute(text("SELECT 1"))
        return build_health_response(session, get_settings())
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="database_unavailable") from error

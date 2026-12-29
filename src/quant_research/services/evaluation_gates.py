from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import DetectorEvaluation
from quant_research.domain.enums import DetectorMaturity, DetectorType


def detector_maturity(session: Session, detector_type: DetectorType) -> DetectorMaturity:
    """Return the latest recorded maturity; a detector without an evaluation is experimental."""

    maturity = session.scalar(
        select(DetectorEvaluation.maturity_status)
        .where(DetectorEvaluation.detector_type == detector_type)
        .order_by(DetectorEvaluation.as_of.desc())
        .limit(1)
    )
    return maturity or DetectorMaturity.EXPERIMENTAL

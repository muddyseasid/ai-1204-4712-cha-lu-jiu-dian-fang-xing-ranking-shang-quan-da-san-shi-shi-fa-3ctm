"""Public facade for M4 temperature scaling calibration and OOD offer rejection."""

from hotel_offer_rank.calibration_head.contracts import (
    CalibratedOffer,
    CalibrationBatch,
    CalibrationConfig,
    CalibrationFitReport,
)
from hotel_offer_rank.calibration_head.service import CalibrationHeadService

__all__ = [
    "CalibratedOffer",
    "CalibrationBatch",
    "CalibrationConfig",
    "CalibrationFitReport",
    "CalibrationHeadService",
]

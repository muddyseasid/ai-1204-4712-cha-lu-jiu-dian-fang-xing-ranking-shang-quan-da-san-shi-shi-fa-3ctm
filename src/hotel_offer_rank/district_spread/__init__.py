"""Public facade for M5 sliding-window MMR district and hotel-chain diversity re-ranking."""

from hotel_offer_rank.district_spread.contracts import (
    DistrictSpreadResult,
    DiversifiedOffer,
    DiversityMetrics,
    SpreadConfig,
)
from hotel_offer_rank.district_spread.service import DistrictSpreadService

__all__ = [
    "DistrictSpreadResult",
    "DistrictSpreadService",
    "DiversifiedOffer",
    "DiversityMetrics",
    "SpreadConfig",
]

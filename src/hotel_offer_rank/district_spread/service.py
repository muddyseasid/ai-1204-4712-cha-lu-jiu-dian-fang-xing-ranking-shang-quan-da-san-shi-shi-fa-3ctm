"""Service entry point for M5 sliding-window MMR district and chain-group diversity."""

from __future__ import annotations

from hotel_offer_rank.calibration_head.contracts import CalibrationBatch
from hotel_offer_rank.district_spread.contracts import (
    DistrictSpreadResult,
    SpreadConfig,
)
from hotel_offer_rank.district_spread.mmr_shuffler import apply_sliding_window_mmr


class DistrictSpreadService:
    """Applies sliding-window MMR re-ranking across hotel chains and business districts."""

    def __init__(self, config: SpreadConfig | None = None) -> None:
        self._config = config or SpreadConfig()

    def spread(
        self,
        calibration_batch: CalibrationBatch,
        max_items: int | None = None,
        config_override: SpreadConfig | None = None,
    ) -> DistrictSpreadResult:
        active_cfg = config_override or self._config
        ranked, metrics = apply_sliding_window_mmr(
            eligible_offers=calibration_batch.eligible_offers,
            config=active_cfg,
            max_items=max_items,
        )
        return DistrictSpreadResult(
            request_id=calibration_batch.request_id,
            ranked_offers=tuple(ranked),
            metrics=metrics,
        )

    def summarize_diversity(self, result: DistrictSpreadResult) -> dict[str, object]:
        m = result.metrics
        return {
            "request_id": result.request_id,
            "total_ranked": m.total_ranked,
            "distinct_chains": m.distinct_chains,
            "distinct_districts": m.distinct_districts,
            "chain_coverage_ratio": m.chain_coverage_ratio,
            "district_entropy": m.district_entropy,
            "max_consecutive_chain": m.max_consecutive_chain,
            "relaxed_slots": m.relaxed_slots,
        }

"""Frozen shared schemas and protocol interfaces for poe2-floorwatch."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class TierThresholds(BaseModel):
    """Overridable tier gate thresholds for deal alerts."""

    t3_discount_pct: float = 0.45
    t3_abs_savings_exalt: float = 60.0
    t3_roll_top_pct: float = 1.0
    t3_roll_discount_pct: float = 0.25
    t3_roll_abs_savings_exalt: float = 30.0

    t2_discount_pct: float = 0.30
    t2_abs_savings_exalt: float = 30.0
    t2_roll_top_pct: float = 5.0
    t2_roll_discount_pct: float = 0.15
    t2_roll_abs_savings_exalt: float = 15.0

    t1_discount_pct: float = 0.20
    t1_abs_savings_exalt: float = 10.0


class WatchlistConfig(BaseModel):
    """Per-watchlist scoring configuration persisted in watchlists.config_json."""

    tiers: TierThresholds = Field(default_factory=TierThresholds)
    polarity_overrides: dict[str, Literal["higher", "lower"]] = Field(default_factory=dict)
    min_savings_exalt: float = 10.0
    alert_on_passive: bool = False
    min_snr_sigma: float = 1.5


class ExtractedItem(BaseModel):
    """Structured item and listing payload produced by PoE2FeatureExtractor."""

    listing_id: str
    item_name: str
    base_type: str
    rarity: str
    indexed_at: str
    age_hours: float
    price_amount: float | None = None
    price_currency: str | None = None
    has_buyout_fee: bool = False
    corrupted: bool = False
    socket_count: int = 0
    quality: int = 0
    ilvl: int = 0
    granted_skill_level: int = 0
    enchant_hashes: list[str] = Field(default_factory=list)
    special_mod_counts: dict[str, int] = Field(default_factory=dict)
    mod_values: dict[str, float] = Field(default_factory=dict)
    mod_bounds: dict[str, tuple[float, float]] = Field(default_factory=dict)
    mod_labels: dict[str, str] = Field(default_factory=dict)
    explicit_stat_hashes: list[str] = Field(default_factory=list)


class ModRollSummary(BaseModel):
    """Display summary for a single mod roll inside ScoredHit."""

    label: str
    value: float
    range: list[float] | None = None
    top_pct: float | None = None
    stat_hash: str | None = None


class ScoredHit(BaseModel):
    """Canonical scoring output returned by API, persisted in live_events, and pushed over SSE."""

    listing_id: str
    search_id: str
    item_name: str
    base_type: str
    listed_raw: str
    listed_exalt: float | None = None
    pareto_floor_exalt: float | None = None
    model_floor_exalt: float | None = None
    model_median_exalt: float | None = None
    spread_ratio: float | None = None
    effective_floor_exalt: float | None = None
    discount_pct: float | None = None
    abs_savings_exalt: float | None = None
    roll_top_pct: float | None = None
    tier: int = 0
    mode: Literal["dual", "pareto_only"] = "pareto_only"
    bucket_key: str
    bucket_fallback: bool = False
    pareto_soft: bool = False
    pareto_outlier_trimmed: bool = False
    snr_sigma: float | None = None
    source: Literal["live", "passive", "bootstrap"] = "live"
    mod_summary: list[ModRollSummary] = Field(default_factory=list)
    received_at: str
    new_market_high_roll: bool = False
    comparable_ids: list[str] = Field(default_factory=list)
    fx_status: str = "ok"
    alert_dispatched: bool = False


class ModelDiagnostics(BaseModel):
    """Model training summary persisted in model_snapshots."""

    sample_count: int
    mode: Literal["dual", "pareto_only"]
    cv_pinball_loss: float | None = None
    cv_mdape: float | None = None
    cv_coverage: float | None = None
    cv_skill_score: float | None = None
    oof_sigma: float | None = None
    cal_shift_log: float | None = None
    feature_schema: dict[str, Any] = Field(default_factory=dict)
    artifact_path: str | None = None
    trained_at: str


class HealthResponse(BaseModel):
    status: str = "ok"
    fx_stale: bool = False
    watchlists: int = 0


class BootstrapRequest(BaseModel):
    search_id: str
    label: str
    league: str
    search_url: str
    instant_buyout_only: bool = True
    items: list[dict[str, Any]]


class BootstrapResponse(BaseModel):
    search_id: str
    ingested: int
    quarantined: int
    model_mode: Literal["dual", "pareto_only"]
    cv_mdape: float | None = None


class LiveHitRequest(BaseModel):
    league: str
    search_url: str
    source: Literal["live", "passive"] = "live"
    items: list[dict[str, Any]]


class LiveHitResponse(BaseModel):
    results: list[ScoredHit]


class WatchlistConfigPatch(BaseModel):
    label: str | None = None
    instant_buyout_only: bool | None = None
    tiers: TierThresholds | None = None
    polarity_overrides: dict[str, Literal["higher", "lower"]] | None = None
    min_savings_exalt: float | None = None
    alert_on_passive: bool | None = None
    min_snr_sigma: float | None = None


class WatchlistSummary(BaseModel):
    search_id: str
    label: str
    league: str
    search_url: str
    instant_buyout_only: bool = True
    config: WatchlistConfig = Field(default_factory=WatchlistConfig)
    created_at: str
    last_bootstrapped_at: str | None = None
    listing_count: int = 0
    model_mode: Literal["dual", "pareto_only"] | None = None
    cv_pinball_loss: float | None = None
    cv_mdape: float | None = None
    cv_coverage: float | None = None
    cv_skill_score: float | None = None
    oof_sigma: float | None = None
    model_sample_count: int | None = None
    model_trained_at: str | None = None


class FXSnapshot(BaseModel):
    league: str
    fetched_at: str | None = None
    stale: bool = False
    provider: str | None = None
    rates: dict[str, float] = Field(default_factory=dict)
    volumes: dict[str, float] = Field(default_factory=dict)


class FXRefreshRequest(BaseModel):
    league: str | None = None


class AlertTestRequest(BaseModel):
    tier: Literal[1, 2, 3] = 1


class AlertTestResponse(BaseModel):
    dispatched: bool
    sound: str


class MuteRequest(BaseModel):
    muted: bool


class MuteResponse(BaseModel):
    muted: bool


@runtime_checkable
class ExtractorProtocol(Protocol):
    def extract(self, entry: dict[str, Any], now: datetime | None = None) -> ExtractedItem: ...


@runtime_checkable
class ScorerProtocol(Protocol):
    def train(
        self,
        search_id: str,
        listings: list[dict[str, Any]],
        config: WatchlistConfig,
        instant_buyout_only: bool = True,
    ) -> ModelDiagnostics: ...

    def score(
        self,
        search_id: str,
        extracted: ExtractedItem,
        listed_exalt: float | None,
        listed_raw: str,
        fx_status: str,
        config: WatchlistConfig,
        active_listings: list[dict[str, Any]],
        instant_buyout_only: bool = True,
    ) -> ScoredHit: ...


@runtime_checkable
class AlertDispatcherProtocol(Protocol):
    async def dispatch(self, hit: ScoredHit, search_url: str | None = None) -> bool: ...

    async def test_alert(self, tier: int) -> AlertTestResponse: ...

    def set_muted(self, muted: bool) -> None: ...

    def is_muted(self) -> bool: ...

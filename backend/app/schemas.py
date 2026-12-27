"""Frozen shared schemas and protocol interfaces for poe2-floorwatch."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from app.schemas_v2 import (
    AlertTestRequest,
    AlertTestResponse,
    DecodedSearchQuery,
    DeleteWatchlistResponse,
    DesiredPref,
    FloorAttribution,
    FloorAttributionEntry,
    FXRefreshRequest,
    FXSnapshot,
    ListingImportRequest,
    ListingImportResponse,
    LogBatchRequest,
    LogEntry,
    LogsResponse,
    MarketPriorSummary,
    MarketStatusResponse,
    MuteRequest,
    MuteResponse,
    NormalizedImportItem,
    RetrainResponse,
    RuneValuationResponse,
    SuggestionActionResponse,
    WatchlistSuggestion,
)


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
    muted: bool = False
    alert_cooldown_sec: int = 0
    desired_prefs: list[DesiredPref] = Field(default_factory=list)
    alert_gate_mode: Literal["market_only", "fit_and_deal", "require_desired_mins"] = "market_only"
    min_fit_score: float = 0.0
    focus_training_on_desired: bool = False
    focus_mode: Literal["normal", "only_desired"] = "normal"
    focus_only_targets: list[str] = Field(default_factory=list)
    min_confidence_score: float = Field(default=0.0, ge=0.0, le=100.0)
    use_net_rune_price: bool = False
    pool_rare_by_slot: bool = False
    min_exalt_per_10k_gold: float = Field(default=0.0, ge=0.0)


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
    identified: bool = True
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
    account_name: str | None = None
    fee_gold: int | None = None
    socketed_rune_count: int = 0
    rune_mod_hashes: list[str] = Field(default_factory=list)
    rune_mod_labels: list[str] = Field(default_factory=list)
    empty_socket_count: int = 0
    filled_socket_count: int = 0
    socketed_rune_names: list[str] = Field(default_factory=list)
    socketed_gem_details: list[dict[str, Any]] = Field(default_factory=list)
    socketed_value_exalt: float | None = None
    net_price_exalt: float | None = None
    local_stats: dict[str, float] = Field(default_factory=dict)
    affix_counts: dict[str, int] = Field(default_factory=dict)
    pseudo_stats: dict[str, float] = Field(default_factory=dict)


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
    weighted_roll_top_pct: float | None = None
    fee_gold: int | None = None
    expected_profit_exalt: float | None = None
    exalt_per_10k_gold: float | None = None
    deal_score: float | None = None
    bucket_sigma: float | None = None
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
    indexed_at: str | None = None
    listing_age_hours: float | None = None
    identified: bool = True
    corrupted: bool = False
    socket_count: int = 0
    quality: int = 0
    ilvl: int = 0
    granted_skill_level: int = 0
    rune_mods: list[str] = Field(default_factory=list)
    account_name: str | None = None
    direct_trade_url: str | None = None
    broad_seller_url: str | None = None
    empty_socket_count: int = 0
    filled_socket_count: int = 0
    socketed_rune_names: list[str] = Field(default_factory=list)
    socketed_gem_details: list[dict[str, Any]] = Field(default_factory=list)
    socketed_value_exalt: float | None = None
    net_price_exalt: float | None = None
    player_fit_score: float | None = None
    desired_roll_top_pct: float | None = None
    meets_desired_mins: bool | None = None
    confidence_score: float | None = None
    confidence_band: Literal["high", "medium", "low"] | None = None
    confidence_reasons: list[str] = Field(default_factory=list)
    focus_mode_active: bool = False
    floor_attribution: FloorAttribution | None = None
    price_drops_count: int = 0
    price_cut_pct: float | None = None
    initial_price_exalt: float | None = None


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
    all_result_ids: list[str] | None = None
    result_total: int | None = None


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


class PassiveIngestRequest(BaseModel):
    search_id: str
    league: str
    search_url: str
    items: list[dict[str, Any]]


class PassiveIngestResponse(BaseModel):
    harvested: int
    item_name: str | None = None
    item_group: str | None = None
    pool_listing_count: int = 0
    auto_trained: bool = False
    model_mode: Literal["dual", "pareto_only"] | None = None


class RefreshIdsRequest(BaseModel):
    all_result_ids: list[str]
    result_total: int | None = None


class RefreshIdsResponse(BaseModel):
    search_id: str
    marked_gone: int
    estimated_sold: int


class VerifyCandidate(BaseModel):
    listing_id: str
    search_id: str
    query_id: str
    lifecycle_status: str = "active"
    price_exalt: float | None = None
    indexed_at: str | None = None


class VerifyCandidatesResponse(BaseModel):
    search_id: str
    candidates: list[VerifyCandidate] = Field(default_factory=list)


class VerifySoldItem(BaseModel):
    listing_id: str
    status: Literal["present", "gone"]
    price_amount: float | None = None
    price_currency: str | None = None


class VerifySoldRequest(BaseModel):
    results: list[VerifySoldItem] = Field(default_factory=list, max_length=200)


class VerifySoldResponse(BaseModel):
    search_id: str
    verified_present: int
    verified_gone: int
    high_confidence_sold: int
    repriced: int = 0


class WatchlistConfigPatch(BaseModel):
    label: str | None = None
    instant_buyout_only: bool | None = None
    tiers: TierThresholds | None = None
    polarity_overrides: dict[str, Literal["higher", "lower"]] | None = None
    min_savings_exalt: float | None = None
    alert_on_passive: bool | None = None
    min_snr_sigma: float | None = None
    muted: bool | None = None
    alert_cooldown_sec: int | None = None
    desired_prefs: list[DesiredPref] | None = None
    alert_gate_mode: Literal["market_only", "fit_and_deal", "require_desired_mins"] | None = None
    min_fit_score: float | None = None
    focus_training_on_desired: bool | None = None
    focus_mode: Literal["normal", "only_desired"] | None = None
    focus_only_targets: list[str] | None = None
    min_confidence_score: float | None = Field(default=None, ge=0.0, le=100.0)
    use_net_rune_price: bool | None = None
    pool_rare_by_slot: bool | None = None
    min_exalt_per_10k_gold: float | None = Field(default=None, ge=0.0)


class BucketDiagnostic(BaseModel):
    """Per-structural-bucket diagnostics surfaced on WatchlistSummary."""

    bucket_key: str
    sample_count: int
    p20_exalt: float
    p50_exalt: float
    oof_sigma: float
    sold_24h: int = 0
    verified_gone_24h: int = 0
    removed_fast_24h: int = 0
    median_time_to_sell_hours: float | None = None
    median_clearing_exalt: float | None = None
    confidence_score: float | None = None
    confidence_band: Literal["high", "medium", "low"] | None = None


class DriftStatus(BaseModel):
    """Rolling live-hit coverage drift check against the P20 floor."""

    sample_count: int = 0
    below_p20_rate: float | None = None
    drifted: bool = False
    reason: str | None = None


class SimulateRequest(BaseModel):
    """Threshold what-if simulation request over stored live_events."""

    tiers: TierThresholds | None = None
    min_savings_exalt: float | None = None
    min_snr_sigma: float | None = None
    limit: int = Field(default=500, ge=1, le=2000)


class SimulateResponse(BaseModel):
    evaluated: int
    would_alert_total: int
    tier_counts: dict[str, int]
    sample_hits: list[ScoredHit] = Field(default_factory=list)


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
    item_name: str | None = None
    item_group: str | None = None
    pool_listing_count: int | None = None
    model_mode: Literal["dual", "pareto_only"] | None = None
    cv_pinball_loss: float | None = None
    cv_mdape: float | None = None
    cv_coverage: float | None = None
    cv_skill_score: float | None = None
    oof_sigma: float | None = None
    model_sample_count: int | None = None
    model_trained_at: str | None = None
    buckets: list[BucketDiagnostic] = Field(default_factory=list)
    drift: DriftStatus | None = None
    negative_mod_warnings: list[str] = Field(default_factory=list)
    market_prior: MarketPriorSummary | None = None
    search_query: DecodedSearchQuery | None = None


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

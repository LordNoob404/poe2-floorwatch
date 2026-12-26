"""V2 Pydantic schemas (logs, desired preferences, suggestions, market priors, imports)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class DesiredPref(BaseModel):
    """Player-desired mod hash or equipment property priority (Layer B preference)."""

    target: str
    weight: float = Field(default=2.0, ge=0.5, le=5.0)
    min_value: float | None = None
    required: bool = False
    polarity: Literal["higher", "lower"] = "higher"
    label: str | None = None
    prefer_over_roll: bool = False
    require_over_roll: bool = False


class LogEntry(BaseModel):
    id: int | None = None
    ts: str
    level: Literal["debug", "info", "warn", "warning", "error"] = "info"
    scope: str = "general"
    search_id: str | None = None
    message: str
    meta: dict[str, Any] = Field(default_factory=dict)


class LogBatchRequest(BaseModel):
    entries: list[LogEntry] = Field(default_factory=list, max_length=100)


class LogsResponse(BaseModel):
    entries: list[LogEntry] = Field(default_factory=list)
    total: int = 0
    sse_subscribers: int = 0


class MarketPriorSummary(BaseModel):
    league: str
    source: str
    category: str
    item_key: str
    primary_exalt: float | None = None
    volume_exalt: float | None = None
    listing_count: int | None = None
    trend_7d_pct: float | None = None
    sparkline: list[float] = Field(default_factory=list)
    fetched_at: str | None = None
    discrepancy_pct: float | None = None


class WatchlistSuggestion(BaseModel):
    id: int | None = None
    suggestion_key: str
    league: str
    item_group: str
    item_name: str
    source_search_id: str | None = None
    bucket_key: str = "__pool__"
    sample_count: int
    status: Literal["pending", "applied", "dismissed"] = "pending"
    suggested_tiers: dict[str, float] = Field(default_factory=dict)
    suggested_min_savings_exalt: float = 10.0
    top_drivers: list[dict[str, Any]] = Field(default_factory=list)
    price_max_exalt: float | None = None
    p20_exalt: float | None = None
    p50_exalt: float | None = None
    oof_sigma: float | None = None
    trade_url: str | None = None
    diff_summary: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = None
    updated_at: str | None = None


class SuggestionActionResponse(BaseModel):
    ok: bool
    suggestion_key: str
    status: Literal["applied", "dismissed"]
    updated_search_ids: list[str] = Field(default_factory=list)


class NormalizedImportItem(BaseModel):
    listing_id: str | None = None
    item_name: str
    base_type: str = ""
    rarity: str = "unique"
    price_amount: float
    price_currency: str
    indexed_at: str | None = None
    corrupted: bool = False
    identified: bool = True
    socket_count: int = 0
    quality: int = 0
    ilvl: int = 0
    granted_skill_level: int = 0
    has_buyout_fee: bool = True
    account_name: str | None = None
    mods: dict[str, float] = Field(default_factory=dict)


class ListingImportRequest(BaseModel):
    search_id: str
    label: str | None = None
    league: str
    search_url: str = ""
    format: Literal["auto", "raw_fetch", "normalized", "csv"] = "auto"
    raw_items: list[dict[str, Any]] = Field(default_factory=list)
    normalized_items: list[NormalizedImportItem] = Field(default_factory=list)
    csv_text: str | None = None
    retrain: bool = True


class ListingImportResponse(BaseModel):
    search_id: str
    imported: int
    skipped: int
    quarantined: int
    retrained: bool = False
    model_mode: Literal["dual", "pareto_only"] | None = None


class MarketStatusResponse(BaseModel):
    league: str
    ninja_items_count: int = 0
    ninja_runes_count: int = 0
    poe2scout_priors_count: int = 0
    static_stats_cached: bool = False
    static_filters_cached: bool = False
    last_refresh_at: str | None = None


class RuneValuationResponse(BaseModel):
    league: str
    rune_name: str
    exalt_value: float | None = None
    source: str | None = None


class DecodedStatFilter(BaseModel):
    """Single decoded stat filter constraint from a gzipped PoE2 search query."""

    stat_id: str
    min: float | None = None
    max: float | None = None


class DecodedSearchQuery(BaseModel):
    """Normalized summary of a decoded PoE2 trade search query."""

    item_name: str | None = None
    base_type: str | None = None
    status_option: str | None = None
    price_min: float | None = None
    price_max: float | None = None
    price_currency: str | None = None
    corrupted: bool | None = None
    identified: bool | None = None
    socket_min: int | None = None
    socket_max: int | None = None
    ilvl_min: int | None = None
    ilvl_max: int | None = None
    stat_filters: list[DecodedStatFilter] = Field(default_factory=list)
    is_filtered: bool = False
    summary_text: str = "Unfiltered item search"


class FloorAttributionEntry(BaseModel):
    """Single mod contribution to a predicted model floor (P2 #16)."""

    label: str
    stat_hash: str | None = None
    value: float | None = None
    delta_exalt: float


class FloorAttribution(BaseModel):
    """Bucket baseline + per-mod Exalt attribution breakdown (P2 #16)."""

    bucket_base_exalt: float
    predicted_floor_exalt: float
    entries: list[FloorAttributionEntry] = Field(default_factory=list)


class RetrainResponse(BaseModel):
    search_id: str
    sample_count: int
    model_mode: Literal["dual", "pareto_only"]
    cv_mdape: float | None = None
    cv_coverage: float | None = None
    cv_skill_score: float | None = None
    promoted: bool = True
    promotion_reason: str | None = None


class DeleteWatchlistResponse(BaseModel):
    deleted: bool
    search_id: str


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

"""Thin SQLite repository facade composing domain mixins."""

from __future__ import annotations

from app.db.database import DEFAULT_DB_PATH
from app.db.events_repo import EventsRepoMixin
from app.db.listings_repo import ListingsRepoMixin
from app.db.market_repo import MarketRepoMixin
from app.db.price_history_repo import PriceHistoryRepoMixin
from app.db.repo_base import RepositoryBase
from app.db.settings_repo import SettingsRepoMixin
from app.db.sold_repo import SoldLifecycleMixin
from app.db.suggestions_repo import SuggestionsRepoMixin
from app.db.watchlists_repo import WatchlistsRepoMixin


class Repository(
    WatchlistsRepoMixin,
    ListingsRepoMixin,
    PriceHistoryRepoMixin,
    SoldLifecycleMixin,
    EventsRepoMixin,
    MarketRepoMixin,
    SuggestionsRepoMixin,
    SettingsRepoMixin,
    RepositoryBase,
):
    """Thread-safe SQLite repository encapsulating all persistence operations."""


__all__ = ["DEFAULT_DB_PATH", "Repository"]

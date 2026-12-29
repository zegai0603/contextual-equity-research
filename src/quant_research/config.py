from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    source_revision: str = "unknown"
    database_url: str = "sqlite:///./quant_research.db"
    object_store_endpoint: str = "http://localhost:9000"
    object_store_access_key: str = "minio"
    object_store_secret_key: str = "miniosecret"
    object_store_bucket: str = "research-raw"
    object_store_region: str = "us-east-1"
    sec_user_agent: str | None = None
    sec_requests_per_second: int = Field(default=8, ge=1, le=10)
    hourly_ingestion_degraded_after_seconds: int = Field(default=3300, ge=60, le=21600)
    dagster_scheduler_heartbeat_max_age_seconds: int = Field(default=180, ge=30, le=3600)
    stale_workflow_reconciliation_hours: int = Field(default=6, ge=1, le=48)
    # The research recovery sensor waits while this host cannot be resolved (a sleeping laptop
    # or dropped network), instead of launching passes that dead-letter every issuer they touch.
    # Empty disables the check.
    network_preflight_host: str = "www.sec.gov"
    alpha_vantage_api_key: str | None = None
    alpaca_api_key: str | None = None
    alpaca_api_secret: str | None = None
    # Read prices only (`market_data_keys`): any paper account's keys read the same data, so
    # these hold the mix account's and prices do not depend on the research account. No order
    # client is ever built from them.
    alpaca_data_api_key: str | None = None
    alpaca_data_api_secret: str | None = None
    # The mix account: the calm-uptrend overlay (services/overlay_layer.py) on half and new
    # drift positions on the rest. Without it the overlay only reports what it would hold and
    # new drift positions are filled from daily bars, with no orders.
    alpaca_overlay_api_key: str | None = None
    alpaca_overlay_api_secret: str | None = None
    # The IPO lock-up short's own paper account (trials/ipo_lockup_expiry_short/paper.py): pairs
    # of a short stock and long SPY. It must never share a key with the accounts above.
    alpaca_lockup_api_key: str | None = None
    alpaca_lockup_api_secret: str | None = None
    # On the strategy server: the eligible list the Mac pushes (`cli strategy-universe`), read
    # instead of the research database's securities, which the server does not have.
    strategy_universe_path: Path | None = None
    # The research account's return and drawdown count from this session (its YELP buy, the
    # first order after the execution fixes); earlier equity reflects the bugs. None counts all.
    research_account_metrics_start: date | None = date(2026, 10, 12)
    # The strategy account's return and drawdown count from this session, the first whose equity
    # is the mix account's; earlier rows are the old strategy account's. None counts all.
    strategy_account_metrics_start: date | None = date(2026, 11, 11)
    paper_execution_enabled: bool = False
    autonomous_paper_enabled: bool = False
    autonomous_paper_max_entries_per_cycle: int = Field(default=1, ge=0, le=5)
    autonomous_paper_entry_priority_mode: Literal["realization_velocity", "fifo"] = (
        "realization_velocity"
    )
    autonomous_paper_priority_volatility_lookback: int = Field(default=20, ge=2, le=120)
    autonomous_paper_priority_min_net_return: float = Field(default=0.02, ge=0, le=1)
    autonomous_paper_exit_collar_fraction: float = Field(default=0.02, ge=0, le=0.10)
    # Paper-profit gate and kill rule, evaluated per entry path (detector). Capital
    # fractions are against the path's peak concurrent invested notional.
    paper_path_gate_min_lots: int = Field(default=40, ge=1)
    paper_path_gate_max_drawdown: float = Field(default=0.25, gt=0, le=1)
    paper_path_kill_min_lots: int = Field(default=20, ge=1)
    # None switches the net-excess floor off, as the strategy layers do.
    paper_path_kill_excess_floor: float | None = Field(default=-0.05, ge=-1, lt=0)
    paper_path_kill_max_drawdown: float = Field(default=0.30, gt=0, le=1)
    # The strategy layers' drawdown limit (services/strategy_layers.layer_kill_settings).
    strategy_layer_kill_max_drawdown: float = Field(default=0.40, gt=0, le=1)
    # The overlay's stop (2026-11-14): the mix account's equity this far below its peak since
    # strategy_account_metrics_start moves the overlay to SPY for good. Past the 50% worst drop
    # of its 2005-2015 histories: the levels that fired there (35-48%, in 30 or more of the 40)
    # ended behind the unstopped mix every time, at a median +119% to +123% against +191%.
    overlay_kill_max_drawdown: float = Field(default=0.55, gt=0, le=1)
    # No autonomous entry within this many sessions of a scheduled earnings report; 0 disables.
    # Without a recent calendar capture, every entry is blocked.
    paper_entry_earnings_block_sessions: int = Field(default=3, ge=0, le=10)
    paper_quote_max_age_seconds: int = Field(default=120, ge=15, le=300)
    # A stale IEX trade may fall back to a fresh IEX quote only within this spread/midpoint.
    paper_quote_max_spread_fraction: float = Field(default=0.02, gt=0, le=0.10)
    daily_queue_limit: int = 5
    feature_store_path: str = "./data"
    backtest_round_trip_cost_bps: float = Field(default=20.0, ge=0, le=500)
    sources_config_path: Path = Path("config/sources.yaml")
    workflow_run_retention_days: int = Field(default=30, ge=7)
    failed_workflow_run_retention_days: int = Field(default=90, ge=30)
    resolved_dead_letter_retention_days: int = Field(default=30, ge=7)
    dagster_run_retention_days: int = Field(default=30, ge=7)
    retention_batch_size: int = Field(default=5_000, ge=100, le=50_000)
    object_compression_min_bytes: int = Field(default=4096, ge=512)

    @property
    def market_data_keys(self) -> tuple[str, str] | None:
        """The keys every price read uses: the data pair, or the research account's without it."""

        for key, secret in (
            (self.alpaca_data_api_key, self.alpaca_data_api_secret),
            (self.alpaca_api_key, self.alpaca_api_secret),
        ):
            if key and secret:
                return key, secret
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()

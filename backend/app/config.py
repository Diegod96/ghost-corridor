"""Detection thresholds and env-driven runtime settings. Stdlib only."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class DetectionConfig:
    timezone: str = "America/New_York"
    feed_timeout_s: float = 10.0
    septa_freshness_s: int = 180
    indego_freshness_s: int = 300
    degraded_reset_s: int = 300
    min_static_match_rate: float = 0.80
    route_coverage_min_trips: int = 3
    route_coverage_min_ratio: float = 0.40
    route_type_bus: int = 3
    extra_bus_route_names: tuple[str, ...] = ("G1",)
    ghost_start_grace_s: int = 300
    ghost_end_grace_s: int = 180
    ghost_consecutive_polls: int = 4
    late_threshold_s: int = 600
    stalled_displacement_m: float = 50.0
    stalled_consecutive_polls: int = 3
    terminal_exclusion_m: float = 150.0
    bunching_max_scheduled_headway_s: int = 900
    bunching_min_gap_s: int = 120
    bunching_headway_ratio: float = 0.25
    indego_window_s: int = 900
    indego_forecast_horizon_s: int = 900
    indego_min_reports: int = 5
    indego_min_delta: int = 2
    indego_rebalance_jump: int = 5
    adjacency_radius_m: float = 300.0
    linkage_min_lag_s: int = 300
    linkage_max_lag_s: int = 1200
    bus_gap_lookback_s: int = 600
    core_warmup_s: int = 900
    linkage_warmup_s: int = 1800
    pre_roll_s: int = 1800
    selectable_window_s: int = 1800
    float_precision: int = 4
    fixture_max_bytes: int = 3_000_000


DETECTION_CONFIG = DetectionConfig()

Mode = Literal["replay", "live"]
_TRUE = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    mode: Mode = "replay"
    septa_vehicles_url: str = (
        "https://www3.septa.org/gtfsrt/septa-pa-us/Vehicle/rtVehiclePosition.pb"
    )
    septa_trip_updates_url: str = "https://www3.septa.org/gtfsrt/septa-pa-us/Trip/rtTripUpdates.pb"
    septa_service_alerts_url: str = (
        "https://www3.septa.org/gtfsrt/septa-pa-us/Service/rtServiceAlerts.pb"
    )
    septa_static_gtfs_url: str = "https://www3.septa.org/developer/gtfs_public.zip"
    indego_station_status_url: str = "https://gbfs.bcycle.com/2/bcycle_indego/station_status.json"
    indego_station_info_url: str = (
        "https://gbfs.bcycle.com/2/bcycle_indego/station_information.json"
    )
    fixtures_dir: Path = field(
        default_factory=lambda: Path(__file__).resolve().parents[2] / "fixtures"
    )
    default_recording_id: str = "rush-hour-phl"
    feed_timeout_s: float = 10.0
    poll_interval_s: int = 60
    duckdb_memory_limit: str = "384MB"
    duckdb_live_threads: int = 2
    duckdb_replay_threads: int = 1
    duckdb_async_threads: int = 2
    allow_replay_ai: bool = False
    live_ring_buffer_size: int = 10
    live_history_retention_s: int = 5400
    septa_static_gtfs_fallback_url: str = (
        "https://github.com/septadev/GTFS/releases/latest/download/gtfs_public.zip"
    )
    llm_provider: str = ""
    llm_model: str = ""
    llm_base_url: str | None = None
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    llm_timeout_s: float = 15.0
    brief_rate_limit_per_ip: int = 10
    brief_rate_window_s: int = 60
    brief_daily_cap: int = 100
    brief_prompt_version: str = "v1"


def load_settings() -> Settings:
    """Build Settings from env vars; unset vars keep the dataclass defaults."""
    d = Settings()

    def env(name: str, default: str) -> str:
        return os.getenv(name) or default

    def opt(name: str) -> str | None:
        return os.getenv(name) or None

    mode = env("MODE", d.mode).strip().lower()
    return Settings(
        mode="live" if mode == "live" else "replay",
        septa_vehicles_url=env("SEPTA_VEHICLES_URL", d.septa_vehicles_url),
        septa_trip_updates_url=env("SEPTA_TRIP_UPDATES_URL", d.septa_trip_updates_url),
        septa_service_alerts_url=env(
            "SEPTA_SERVICE_ALERTS_URL", d.septa_service_alerts_url
        ),
        septa_static_gtfs_url=env("SEPTA_STATIC_GTFS_URL", d.septa_static_gtfs_url),
        indego_station_status_url=env("INDEGO_STATION_STATUS_URL", d.indego_station_status_url),
        indego_station_info_url=env("INDEGO_STATION_INFO_URL", d.indego_station_info_url),
        fixtures_dir=Path(env("FIXTURES_DIR", str(d.fixtures_dir))),
        default_recording_id=env("DEFAULT_RECORDING_ID", d.default_recording_id),
        feed_timeout_s=float(env("FEED_TIMEOUT_S", str(d.feed_timeout_s))),
        poll_interval_s=int(env("POLL_INTERVAL_S", str(d.poll_interval_s))),
        duckdb_memory_limit=env("DUCKDB_MEMORY_LIMIT", d.duckdb_memory_limit),
        duckdb_live_threads=int(env("DUCKDB_LIVE_THREADS", str(d.duckdb_live_threads))),
        duckdb_replay_threads=int(env("DUCKDB_REPLAY_THREADS", str(d.duckdb_replay_threads))),
        duckdb_async_threads=int(env("DUCKDB_ASYNC_THREADS", str(d.duckdb_async_threads))),
        allow_replay_ai=env("ALLOW_REPLAY_AI", "").strip().lower() in _TRUE,
        live_ring_buffer_size=int(env("LIVE_RING_BUFFER_SIZE", str(d.live_ring_buffer_size))),
        live_history_retention_s=int(
            env("LIVE_HISTORY_RETENTION_S", str(d.live_history_retention_s))
        ),
        septa_static_gtfs_fallback_url=env(
            "SEPTA_STATIC_GTFS_FALLBACK_URL", d.septa_static_gtfs_fallback_url
        ),
        llm_provider=env("LLM_PROVIDER", d.llm_provider).strip().lower(),
        llm_model=env("LLM_MODEL", d.llm_model).strip(),
        llm_base_url=opt("LLM_BASE_URL"),
        anthropic_api_key=opt("ANTHROPIC_API_KEY"),
        openai_api_key=opt("OPENAI_API_KEY"),
        llm_timeout_s=float(env("LLM_TIMEOUT_S", str(d.llm_timeout_s))),
        brief_rate_limit_per_ip=int(env("BRIEF_RATE_LIMIT_PER_IP", str(d.brief_rate_limit_per_ip))),
        brief_rate_window_s=int(env("BRIEF_RATE_WINDOW_S", str(d.brief_rate_window_s))),
        brief_daily_cap=int(env("BRIEF_DAILY_CAP", str(d.brief_daily_cap))),
        brief_prompt_version=env("BRIEF_PROMPT_VERSION", d.brief_prompt_version),
    )

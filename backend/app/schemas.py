"""API and fixture schemas. Floats round to DETECTION_CONFIG.float_precision on validation."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

from app.config import DETECTION_CONFIG


def _round4(v: float) -> float:
    return round(float(v), DETECTION_CONFIG.float_precision)


RoundedFloat = Annotated[float, AfterValidator(_round4)]

FeedName = Literal["vehicles", "trip_updates", "station_status", "service_alerts"]

EvidenceKind = Literal[
    "suspected_ghost",
    "prediction_available_gps_missing",
    "canceled",
    "late_block_start",
    "late",
    "stalled",
    "bunching",
    "dock_starvation",
    "dock_overflow",
    "coincident_pressure",
]


class FeedHealthStatus(BaseModel):
    status: Literal["healthy", "degraded", "unknown"] = "unknown"
    ok: bool = False
    last_completed_at: int | None = None
    last_header_ts: int | None = None
    age_s: int | None = None
    error_code: str | None = None


class LiveHealth(BaseModel):
    poller_status: Literal["starting", "healthy", "stalled", "failing", "stopped"]
    frame_status: Literal["waiting", "fresh", "stale"]
    ready: bool = Field(description="The poller is healthy and a fresh frame is available.")
    frame_as_of: int | None
    frame_age_s: int | None
    stale_after_s: float
    last_attempt_at: int | None
    last_success_at: int | None
    consecutive_failures: int


class HealthResponse(BaseModel):
    status: str = "ok"
    mode: str
    duckdb_version: str
    feeds: dict[str, FeedHealthStatus] = Field(
        default_factory=dict,
        description=(
            "Core feeds as of the latest frame, plus service_alerts, which is informational and "
            "aged at request time from its last good header."
        ),
    )
    static_match_rate: RoundedFloat | None = None
    schedule_mismatch: bool = False
    duckdb_memory_mb: RoundedFloat | None = None
    core_ready: bool = False
    linkage_ready: bool = False
    ring_buffer_size: int = 0
    live: LiveHealth | None = Field(
        default=None, description="Live poller and frame readiness. Null in replay mode."
    )


class TickRecord(BaseModel):
    tick_id: str
    tick_closed_at: int


class PollRecord(BaseModel):
    poll_id: str
    tick_id: str
    feed: FeedName
    started_at: int
    completed_at: int
    header_ts: int | None = None
    max_entity_ts: int | None = None
    http_status: int | None = None
    ok: bool
    error_code: str | None = None
    entity_count: int = 0


class CuratedCorridorDef(BaseModel):
    corridor_id: str
    name: str
    description: str
    route_ids: tuple[str, ...]
    stop_ids: tuple[str, ...]


class StaticStop(BaseModel):
    stop_id: str
    stop_name: str
    lat: RoundedFloat
    lon: RoundedFloat
    corridor_ids: list[str] = Field(default_factory=list)
    route_ids: list[str] = Field(default_factory=list)


class StaticStation(BaseModel):
    station_id: str
    name: str
    lat: RoundedFloat
    lon: RoundedFloat
    capacity: int
    corridor_ids: list[str] = Field(default_factory=list)


class StaticCorridorGeometry(BaseModel):
    corridor_id: str
    name: str
    route_ids: list[str]
    stop_ids: list[str]
    station_ids: list[str]
    coordinates: list[list[RoundedFloat]]


class StaticPayload(BaseModel):
    city: str = "Philadelphia"
    bbox: tuple[RoundedFloat, RoundedFloat, RoundedFloat, RoundedFloat]
    corridors: list[StaticCorridorGeometry]
    stops: list[StaticStop]
    stations: list[StaticStation]


class ManifestTick(BaseModel):
    tick_closed_at: int
    frame_id: str
    frame_url: str | None = None
    brief_urls: dict[str, str] = Field(default_factory=dict)


class RecordingManifest(BaseModel):
    recording_id: str
    label: str
    created_at: int
    static_url: str | None = None
    first_selectable_as_of: int
    last_selectable_as_of: int
    pre_roll_start_as_of: int
    tick_count: int
    selectable_tick_count: int
    ticks: list[ManifestTick]
    gtfs_source: str = ""
    indego_source: str = ""
    notes: str = ""


class RecordingSummary(BaseModel):
    recording_id: str
    label: str
    manifest_url: str


class RecordingsIndex(BaseModel):
    default_recording_id: str
    recordings: list[RecordingSummary]


class EvidenceRecord(BaseModel):
    evidence_id: str
    kind: EvidenceKind
    severity: Literal["low", "medium", "high"]
    corridor_id: str
    summary: str
    route_id: str | None = None
    trip_id: str | None = None
    stop_id: str | None = None
    station_id: str | None = None
    lat: RoundedFloat | None = None
    lon: RoundedFloat | None = None
    metric_value: RoundedFloat | None = None
    metric_unit: str | None = None
    relationship: Literal["associated_with"] | None = None


AlertSeverity = Literal["info", "warning", "severe"]


class ServiceAlert(BaseModel):
    alert_id: str
    corridor_ids: list[str] = Field(default_factory=list)
    route_ids: list[str] = Field(default_factory=list)
    effect: str
    cause: str | None = None
    severity: AlertSeverity = "warning"
    header: str
    description: str | None = None
    url: str | None = None
    starts_at: int | None = None
    ends_at: int | None = None


class ServiceAlertsPayload(BaseModel):
    as_of: int | None = None
    alerts: list[ServiceAlert] = Field(default_factory=list)


class CorridorFrame(BaseModel):
    frame_id: str
    recording_id: str
    as_of: int
    core_ready: bool
    linkage_ready: bool
    feed_health: dict[str, FeedHealthStatus] = Field(default_factory=dict)
    gate_status: dict[str, str] = Field(default_factory=dict)
    corridor_ids: list[str] = Field(default_factory=list)
    evidence: list[EvidenceRecord] = Field(default_factory=list)
    service_alerts: list[ServiceAlert] = Field(default_factory=list)


# The part of a brief a model may write. A docstring here would leak into the model's tool schema.
class BriefDraft(BaseModel):
    frame_id: str
    corridor_id: str
    as_of: int
    source: Literal["template", "llm"]
    headline: str
    summary: str
    actions: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None


class ShiftBrief(BriefDraft):
    service_alerts: list[ServiceAlert] = Field(
        default_factory=list,
        exclude_if=lambda alerts: not alerts,
        description=(
            "SEPTA-reported alerts active on this corridor at as_of, copied verbatim from the "
            "feed. They are not detector evidence. Omitted when there are none."
        ),
    )


class BriefRequest(BaseModel):
    mode: Literal["replay", "live"]
    frame_id: str
    corridor_id: str
    recording_id: str | None = None

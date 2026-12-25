"""Shift-handoff copilot: a deterministic template brief plus an optional, grounded LLM brief.

Every metric in a brief comes from the frame's EvidenceRecords. LLM output is checked by
`validate_brief_grounding` (unknown evidence ids, causal wording, unverified numerals), and any
provider error, timeout, cap or missing configuration falls back to `build_template_brief`.

SEPTA-reported service alerts are copied from the frame into their own brief field. The model
never sees or writes them, so alert text cannot become evidence, a citation or a causal claim.
"""

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal
from zoneinfo import ZoneInfo

from httpx2 import AsyncClient
from pydantic_ai import Agent, ModelRetry, RunContext, models
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings

from app.config import DETECTION_CONFIG, Settings
from app.corridors import CURATED_CORRIDORS, CURATED_CORRIDORS_BY_ID
from app.schemas import BriefDraft, CorridorFrame, EvidenceRecord, ServiceAlert, ShiftBrief

logger = logging.getLogger(__name__)

FrameOrigin = Literal["replay", "live"]
PolicyDecision = Literal["template", "llm_replay", "llm_live"]

ALL_CORRIDORS = "all"
MAX_ACTIONS = 5
MAX_SUMMARY_ITEMS = 3
REPLAY_CACHE_SIZE = 256
_MAX_TRACKED_IPS = 10_000

_CAUSAL_RE = re.compile(
    r"caused_by|\bcaus(?:e|ed|es|ing|al)\b|\bbecause\b", re.IGNORECASE
)
_NUMERAL_RE = re.compile(r"\d+(?:\.\d+)?")
_TZ = ZoneInfo(DETECTION_CONFIG.timezone)


class LiveModeDisabledError(Exception):
    """A live brief was requested from a server running in replay mode."""


# ---------------------------------------------------------------- grounding helpers


def allowed_evidence(frame: CorridorFrame, corridor_id: str) -> list[EvidenceRecord]:
    """Evidence a brief for corridor_id may cite, in the frame's severity order."""
    if corridor_id == ALL_CORRIDORS:
        return list(frame.evidence)
    return [e for e in frame.evidence if e.corridor_id == corridor_id]


def corridor_alerts(frame: CorridorFrame, corridor_id: str) -> list[ServiceAlert]:
    """SEPTA-reported alerts active on corridor_id at as_of, in the frame's order."""
    return [
        a
        for a in frame.service_alerts
        if corridor_id == ALL_CORRIDORS or corridor_id in a.corridor_ids
    ]


def _et_hhmm(as_of: int) -> str:
    return datetime.fromtimestamp(as_of, _TZ).strftime("%H:%M")


def _normalize(token: str | Decimal) -> str | None:
    try:
        d = token if isinstance(token, Decimal) else Decimal(token)
        return format(d.normalize(), "f")
    except InvalidOperation:
        return None


def _numerals(text: str | None) -> set[str]:
    if not text:
        return set()
    return {n for tok in _NUMERAL_RE.findall(text) if (n := _normalize(tok)) is not None}


def _corridor_route_ids(corridor_id: str) -> Iterable[str]:
    if corridor_id == ALL_CORRIDORS:
        return [r for c in CURATED_CORRIDORS for r in c.route_ids]
    corridor = CURATED_CORRIDORS_BY_ID.get(corridor_id)
    return corridor.route_ids if corridor else ()


def verified_numerals(frame: CorridorFrame, corridor_id: str) -> set[str]:
    """Every normalized numeral a brief for (frame, corridor_id) may state."""
    allowed = allowed_evidence(frame, corridor_id)
    out: set[str] = set()
    for e in allowed:
        for text in (e.evidence_id, e.summary, e.route_id, e.trip_id, e.stop_id, e.station_id):
            out |= _numerals(text)
        if e.metric_value is not None and (n := _normalize(Decimal(str(e.metric_value)))):
            out.add(n)
    out |= _numerals(str(len(allowed)))
    out |= _numerals(_et_hhmm(frame.as_of))
    for route_id in _corridor_route_ids(corridor_id):
        out |= _numerals(route_id)
    return out


def validate_brief_grounding(
    brief: BriefDraft, frame: CorridorFrame, corridor_id: str
) -> BriefDraft:
    """Raise ModelRetry unless the brief cites only allowed evidence, avoids causal wording,
    and states only numerals found in that evidence (or the frame's ET time / route ids)."""
    allowed = allowed_evidence(frame, corridor_id)
    allowed_ids = {e.evidence_id for e in allowed}
    unknown = [eid for eid in brief.evidence_ids if eid not in allowed_ids]
    if unknown:
        raise ModelRetry(f"evidence_ids not in this frame/corridor: {', '.join(unknown)}")
    if allowed and not brief.evidence_ids:
        raise ModelRetry("cite at least one evidence_id from the provided evidence")

    texts = [brief.headline, brief.summary, *brief.actions]
    for text in texts:
        if m := _CAUSAL_RE.search(text):
            raise ModelRetry(
                f"causal wording {m.group(0)!r} is not allowed; describe co-occurrence only "
                "(for example 'associated with')"
            )

    verified = verified_numerals(frame, corridor_id)
    unverified = sorted({n for text in texts for n in _numerals(text)} - verified)
    if unverified:
        raise ModelRetry(
            f"numbers not found in the evidence: {', '.join(unverified)}; "
            "only state numbers that appear in the provided evidence"
        )
    return brief


# ---------------------------------------------------------------- template brief


def _label(corridor_id: str) -> str:
    return "all corridors" if corridor_id == ALL_CORRIDORS else corridor_id


def _route(e: EvidenceRecord) -> str:
    return f"Route {e.route_id}" if e.route_id else "the route"


def _trip(e: EvidenceRecord) -> str:
    return f"{_route(e)} trip {e.trip_id}" if e.trip_id else _route(e)


def _station(e: EvidenceRecord) -> str:
    return f"station {e.station_id}" if e.station_id else "the nearby station"


def _stop(e: EvidenceRecord) -> str:
    return f"stop {e.stop_id}" if e.stop_id else "its next corridor stop"


def _action(e: EvidenceRecord) -> str:
    match e.kind:
        case "suspected_ghost" | "prediction_available_gps_missing":
            return f"Confirm with dispatch whether {_trip(e)} is in service."
        case "canceled":
            return f"Check for a replacement or short-turn to cover canceled {_trip(e)}."
        case "late_block_start" | "late":
            return f"Consider a short-turn or holding plan for late {_trip(e)}."
        case "stalled":
            return f"Contact the operator of {_trip(e)} near {_stop(e)} about the stalled vehicle."
        case "bunching":
            return f"Hold the trailing {_route(e)} bus at {_stop(e)} to even out headways."
        case "dock_starvation":
            return f"Queue a bike drop-off rebalance at {_station(e)}."
        case "dock_overflow":
            return f"Queue a bike pickup at {_station(e)} to free docks."
        case "coincident_pressure":
            return (
                f"Prioritize rebalancing at {_station(e)}; its availability drop is associated "
                f"with the {_route(e)} service gap."
            )
        case _:
            return f"Review evidence {e.evidence_id}."


def _gate_notes(frame: CorridorFrame) -> list[str]:
    notes = []
    if not frame.core_ready:
        notes.append("Detectors are still warming up, so some signals may be missing.")
    if frame.gate_status.get("static_match") == "schedule_mismatch":
        notes.append("The static schedule does not match the realtime feed; ghost flags are held.")
    return notes


def build_template_brief(frame: CorridorFrame, corridor_id: str) -> ShiftBrief:
    """Deterministic brief whose every metric is copied from the frame's evidence."""
    allowed = allowed_evidence(frame, corridor_id)
    label, hhmm = _label(corridor_id), _et_hhmm(frame.as_of)
    notes = _gate_notes(frame)
    alerts = corridor_alerts(frame, corridor_id)
    if allowed:
        n = len(allowed)
        noun = "item" if n == 1 else "items"
        headline = f"{label}: {n} active evidence {noun} at {hhmm} ET"
        summary = " ".join(
            [f"{n} evidence {noun} active on {label} at {hhmm} ET."]
            + [e.summary for e in allowed[:MAX_SUMMARY_ITEMS]]
            + notes
        )
        actions = list(dict.fromkeys(_action(e) for e in allowed))[:MAX_ACTIONS]
    else:
        headline = f"{label}: monitoring, no active evidence at {hhmm} ET"
        summary = " ".join(
            [
                (
                    f"No ghost, lateness, bunching or dock-pressure evidence is active on "
                    f"{label} at {hhmm} ET."
                )
            ]
            + notes
        )
        actions = [
            f"Review the SEPTA-reported service alerts for {label}; "
            "detectors show no active evidence."
            if alerts
            else "Keep monitoring; the current feeds indicate no intervention."
        ]
    return ShiftBrief(
        frame_id=frame.frame_id,
        corridor_id=corridor_id,
        as_of=frame.as_of,
        source="template",
        headline=headline,
        summary=summary,
        actions=actions,
        evidence_ids=[e.evidence_id for e in allowed],
        provider=None,
        model=None,
        service_alerts=alerts,
    )


# ---------------------------------------------------------------- model guard + providers


def apply_startup_model_guard(settings: Settings) -> None:
    """Replay without ALLOW_REPLAY_AI: block real provider requests process-wide, once.

    Never flips the flag back to True; the per-request policy is the primary guard.
    """
    if settings.mode == "replay" and not settings.allow_replay_ai:
        models.ALLOW_MODEL_REQUESTS = False


@dataclass(frozen=True)
class ResolvedModel:
    model: Model
    provider: str
    model_name: str


def build_model(
    settings: Settings,
    *,
    http_client: AsyncClient | None = None,
    model_settings: ModelSettings | None = None,
) -> ResolvedModel | None:
    """The configured provider model, or None when LLM_PROVIDER/LLM_MODEL/key are unset."""
    provider, name = settings.llm_provider, settings.llm_model
    if not provider or not name:
        return None
    try:
        if provider == "anthropic":
            if not settings.anthropic_api_key:
                return None
            from pydantic_ai.models.anthropic import AnthropicModel
            from pydantic_ai.providers.anthropic import AnthropicProvider

            return ResolvedModel(
                AnthropicModel(
                    name,
                    settings=model_settings,
                    provider=AnthropicProvider(
                        api_key=settings.anthropic_api_key,
                        base_url=settings.llm_base_url,
                        http_client=http_client,
                    ),
                ),
                provider,
                name,
            )
        if provider == "openai":
            if not settings.openai_api_key:
                return None
            from pydantic_ai.models.openai import OpenAIChatModel
            from pydantic_ai.providers.openai import OpenAIProvider

            return ResolvedModel(
                OpenAIChatModel(
                    name,
                    settings=model_settings,
                    provider=OpenAIProvider(
                        base_url=settings.llm_base_url,
                        api_key=settings.openai_api_key,
                        http_client=http_client,
                    ),
                ),
                provider,
                name,
            )
    except Exception:  # a bad provider config means template briefs only
        logger.exception("could not build LLM provider %r", provider)
        return None
    logger.warning("unknown LLM_PROVIDER %r; using template briefs", provider)
    return None


# ---------------------------------------------------------------- agent

SYSTEM_PROMPT = """\
You write shift-handoff briefs for Philadelphia transit and bike-share operations staff.
Use ONLY the evidence records you are given. Rules:
- Cite the evidence you rely on by its exact evidence_id in evidence_ids (at least one when \
evidence exists). Never invent ids.
- Only state numbers (times, counts, route, trip, stop or station numbers, minutes, seconds, \
bikes, docks) that appear verbatim in the evidence or the provided as-of time.
- Describe bus-service and bike-dock signals that occur together as "associated with" or \
"during the same service gap". Never claim one causes the other.
- headline: one short line. summary: two to four sentences. actions: up to five concrete, \
short operational suggestions (short-turns, holds, dispatch checks, rebalancing).
- Copy frame_id, corridor_id and as_of from the request."""


@dataclass(frozen=True)
class _BriefDeps:
    frame: CorridorFrame
    corridor_id: str
    provider: str
    model_name: str


def _build_agent(model: Model) -> Agent[_BriefDeps, BriefDraft]:
    agent = Agent(
        model,
        deps_type=_BriefDeps,
        output_type=BriefDraft,
        retries={"output": 1},
        system_prompt=SYSTEM_PROMPT,
    )

    @agent.output_validator
    def _grounded(ctx: RunContext[_BriefDeps], brief: BriefDraft) -> BriefDraft:
        d = ctx.deps
        validate_brief_grounding(brief, d.frame, d.corridor_id)
        return brief.model_copy(
            update={
                "frame_id": d.frame.frame_id,
                "corridor_id": d.corridor_id,
                "as_of": d.frame.as_of,
                "source": "llm",
                "provider": d.provider,
                "model": d.model_name,
            }
        )

    return agent


def build_prompt(frame: CorridorFrame, corridor_id: str) -> str:
    evidence = [
        e.model_dump(mode="json", exclude_none=True) for e in allowed_evidence(frame, corridor_id)
    ]
    request = {
        "frame_id": frame.frame_id,
        "corridor_id": corridor_id,
        "as_of": frame.as_of,
        "as_of_et": _et_hhmm(frame.as_of),
        "core_ready": frame.core_ready,
        "linkage_ready": frame.linkage_ready,
        "evidence": evidence,
    }
    return "Write the shift brief for this frame.\n" + json.dumps(request, indent=2, sort_keys=True)


# ---------------------------------------------------------------- service


class CopilotService:
    def __init__(
        self,
        settings: Settings,
        *,
        model_override: Model | None = None,
        provider_override: str | None = None,
        model_name_override: str | None = None,
        clock: Callable[[], float] = time.time,
        cache_size: int = REPLAY_CACHE_SIZE,
    ) -> None:
        self.settings = settings
        self.clock = clock
        if model_override is not None:
            self.resolved: ResolvedModel | None = ResolvedModel(
                model_override,
                provider_override or "custom",
                model_name_override or model_override.model_name,
            )
        else:
            self.resolved = build_model(settings)
        self._agent = _build_agent(self.resolved.model) if self.resolved else None
        self._cache: OrderedDict[tuple[str, str, str, str, str], ShiftBrief] = OrderedDict()
        self._cache_size = cache_size
        self._ip_hits: dict[str, deque[float]] = {}
        self._day: str | None = None
        self._day_count = 0
        self.provider_calls = 0

    @property
    def llm_configured(self) -> bool:
        return self._agent is not None

    @staticmethod
    def evaluate_policy(
        server_mode: str, request_mode: str, frame_origin: FrameOrigin, allow_replay_ai: bool
    ) -> PolicyDecision:
        """The per-request truth table; raises LiveModeDisabledError for live-in-replay."""
        if server_mode == "replay" and (request_mode == "live" or frame_origin == "live"):
            raise LiveModeDisabledError("live briefs are disabled when MODE=replay")
        if frame_origin == "replay":
            return "llm_replay" if allow_replay_ai else "template"
        return "llm_live"

    async def generate_brief(
        self,
        frame: CorridorFrame,
        corridor_id: str,
        *,
        request_mode: str,
        frame_origin: FrameOrigin | None = None,
        client_ip: str = "unknown",
    ) -> ShiftBrief:
        origin: FrameOrigin = frame_origin or ("live" if frame.recording_id == "live" else "replay")
        decision = self.evaluate_policy(
            self.settings.mode, request_mode, origin, self.settings.allow_replay_ai
        )
        if decision == "template" or self._agent is None or self.resolved is None:
            return build_template_brief(frame, corridor_id)
        if corridor_alerts(frame, corridor_id) and not allowed_evidence(frame, corridor_id):
            # The model cannot see alerts, so it could call this corridor quiet above a severe one.
            return build_template_brief(frame, corridor_id)

        if decision == "llm_replay":
            key = (
                frame.frame_id,
                corridor_id,
                self.resolved.provider,
                self.resolved.model_name,
                self.settings.brief_prompt_version,
            )
            if (cached := self._cache.get(key)) is not None:
                self._cache.move_to_end(key)
                return cached
            brief = await self._run_llm(frame, corridor_id)
            if brief is None:
                return build_template_brief(frame, corridor_id)
            self._cache[key] = brief
            if len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
            return brief

        if not self._admit_live(client_ip):
            return build_template_brief(frame, corridor_id)
        return await self._run_llm(frame, corridor_id) or build_template_brief(frame, corridor_id)

    def _admit_live(self, client_ip: str) -> bool:
        """Per-IP sliding window plus a global UTC-day cap; records the attempt if admitted."""
        now = self.clock()
        day = datetime.fromtimestamp(now, UTC).date().isoformat()
        if day != self._day:
            self._day, self._day_count = day, 0
        if self._day_count >= self.settings.brief_daily_cap:
            return False
        cutoff = now - self.settings.brief_rate_window_s
        if len(self._ip_hits) > _MAX_TRACKED_IPS:
            for ip in [ip for ip, hits in self._ip_hits.items() if not hits or hits[-1] <= cutoff]:
                del self._ip_hits[ip]
        hits = self._ip_hits.setdefault(client_ip, deque())
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= self.settings.brief_rate_limit_per_ip:
            return False
        hits.append(now)
        self._day_count += 1
        return True

    async def _run_llm(self, frame: CorridorFrame, corridor_id: str) -> ShiftBrief | None:
        assert self._agent is not None and self.resolved is not None
        deps = _BriefDeps(frame, corridor_id, self.resolved.provider, self.resolved.model_name)
        self.provider_calls += 1
        try:
            result = await asyncio.wait_for(
                self._agent.run(build_prompt(frame, corridor_id), deps=deps),
                timeout=self.settings.llm_timeout_s,
            )
        except (ModelAPIError, UnexpectedModelBehavior, TimeoutError, RuntimeError) as exc:
            # RuntimeError also covers ALLOW_MODEL_REQUESTS=False blocking a real provider.
            logger.warning("LLM brief failed (%s); using template", type(exc).__name__)
            return None
        return ShiftBrief(
            **result.output.model_dump(), service_alerts=corridor_alerts(frame, corridor_id)
        )

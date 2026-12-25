import { useCallback, useEffect, useMemo, useRef, useState, type ComponentType } from "react";
import { getRouteApi } from "@tanstack/react-router";
import {
  ApiError,
  BriefFrameMismatchError,
  IS_STATIC_DEMO,
  StaleRecordingError,
  fetchBrief,
  fetchHealth,
  fetchLiveState,
  fetchLiveStaticPayload,
  fetchRecordingManifest,
  fetchRecordingsIndex,
  fetchReplayFrame,
  fetchServiceAlerts,
  fetchStaticPayload,
  isAbortError,
  type AppMode,
  type CorridorFrame,
  type HealthResponse,
  type EvidenceKind,
  type ManifestTick,
  type RecordingManifest,
  type RecordingSummary,
  type ServiceAlertsPayload,
  type ShiftBrief,
  type StaticPayload,
} from "./api/client";
import { CopilotDrawer } from "./components/CopilotDrawer";
import { IncidentFeed } from "./components/IncidentFeed";
import { OpsHeader } from "./components/OpsHeader";
import { ReplayScrubber } from "./components/ReplayScrubber";
import { ServiceAlertsPanel } from "./components/ServiceAlertsPanel";
import { formatEtWithZone } from "./lib/time";
import type { CorridorMapProps } from "./map/CorridorMap";
import type { AppSearch } from "./router";

const route = getRouteApi("/");

const LIVE_POLL_MS = 15_000;
const LIVE_REQUEST_TIMEOUT_MS = 10_000;
const PLAYBACK_STEP_MS = 1_500;
const FALLBACK_CORRIDOR = "market-chestnut";

type LoadError = { kind: "stale-recording"; recordingId: string; message: string } | { kind: "error"; message: string };
type FrameError = { kind: "not-found"; asOf: number; message: string } | { kind: "error"; message: string };
type LiveError = { kind: "no-live-frame"; message: string } | { kind: "error"; message: string };

function CorridorMapPane(props: CorridorMapProps) {
  const [MapComponent, setMapComponent] = useState<ComponentType<CorridorMapProps> | "failed" | null>(null);

  // Let the dashboard render and start fetching its data while MapLibre loads.
  useEffect(() => {
    let active = true;
    void import("./map/CorridorMap").then(
      ({ CorridorMap }) => {
        if (active) setMapComponent(() => CorridorMap);
      },
      (error: unknown) => {
        if (!active) return;
        console.error("Could not load the corridor map", error);
        setMapComponent("failed");
      },
    );
    return () => {
      active = false;
    };
  }, []);

  if (MapComponent === "failed") {
    return <p className="map-message" role="alert">Could not load the corridor map. Reload the page to try again.</p>;
  }
  return MapComponent ? <MapComponent {...props} /> : <p className="map-message" role="status">Loading corridor map…</p>;
}

function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return `${err.message} (${err.code})`;
  if (err instanceof BriefFrameMismatchError) return `${err.message} (frame_id mismatch)`;
  return err instanceof Error ? err.message : String(err);
}

/** A 404, or a static host's SPA fallback answering with HTML / non-JSON for a missing file. */
function isNotFound(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 404 || err.code === "unexpected_html" || err.code === "invalid_json");
}

function toLoadError(err: unknown): LoadError {
  if (err instanceof StaleRecordingError) {
    return { kind: "stale-recording", recordingId: err.recordingId, message: err.message };
  }
  return { kind: "error", message: errorMessage(err) };
}

/** Ticks inside the selectable window (every tick if none fall inside), oldest first. */
function selectableTicksOf(manifest: RecordingManifest | null): ManifestTick[] {
  if (!manifest) return [];
  const inWindow = manifest.ticks.filter(
    (t) => t.tick_closed_at >= manifest.first_selectable_as_of && t.tick_closed_at <= manifest.last_selectable_as_of,
  );
  return [...(inWindow.length > 0 ? inWindow : manifest.ticks)].sort((a, b) => a.tick_closed_at - b.tick_closed_at);
}

export function App() {
  const search = route.useSearch();
  const navigate = route.useNavigate();

  const effectiveMode: AppMode = IS_STATIC_DEMO ? "replay" : search.mode;
  const isReplay = effectiveMode === "replay";

  // --- Data state ----------------------------------------------------------
  const [recordings, setRecordings] = useState<RecordingSummary[]>([]);
  const [kind, setKind] = useState<EvidenceKind | "">("");
  const pendingCitation = useRef<string | null>(null);
  const [manifest, setManifest] = useState<RecordingManifest | null>(null);
  const [manifestError, setManifestError] = useState<LoadError | null>(null);
  const [manifestReload, setManifestReload] = useState(0);
  const [geometry, setGeometry] = useState<{ scope: string; payload: StaticPayload } | null>(null);
  const [staticError, setStaticError] = useState<LoadError | null>(null);
  const [frame, setFrame] = useState<CorridorFrame | null>(null);
  const [frameLoading, setFrameLoading] = useState(false);
  const [frameError, setFrameError] = useState<FrameError | null>(null);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [liveHealthUnavailable, setLiveHealthUnavailable] = useState(false);
  const [liveAlerts, setLiveAlerts] = useState<ServiceAlertsPayload | null>(null);
  const [liveError, setLiveError] = useState<LiveError | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);

  // --- Brief state ---------------------------------------------------------
  const [briefOpen, setBriefOpen] = useState(false);
  const [briefFrame, setBriefFrame] = useState<CorridorFrame | null>(null);
  const [brief, setBrief] = useState<ShiftBrief | null>(null);
  const [briefAlertsUnconfirmed, setBriefAlertsUnconfirmed] = useState(false);
  const [briefLoading, setBriefLoading] = useState(false);
  const [briefError, setBriefError] = useState<string | null>(null);
  const [briefCorridorChoice, setBriefCorridorChoice] = useState<string | null>(null);
  const briefCtrlRef = useRef<AbortController | null>(null);

  const manifestRef = useRef<RecordingManifest | null>(null);
  manifestRef.current = manifest;

  const clearBrief = useCallback(() => {
    briefCtrlRef.current?.abort();
    briefCtrlRef.current = null;
    pendingCitation.current = null;
    setBrief(null);
    setBriefFrame(null);
    setBriefOpen(false);
    setBriefCorridorChoice(null);
    setBriefLoading(false);
    setBriefError(null);
  }, []);

  // --- Derived replay state ------------------------------------------------
  const selectableTicks = useMemo(() => selectableTicksOf(manifest), [manifest]);
  const firstSelectableAsOf = selectableTicks[0]?.tick_closed_at ?? manifest?.first_selectable_as_of ?? null;
  const lastSelectableAsOf = selectableTicks[selectableTicks.length - 1]?.tick_closed_at ?? null;
  const activeAsOf: number | null = isReplay && manifest ? (search.asOf ?? firstSelectableAsOf) : null;
  const matchedTick = useMemo(
    () => (manifest && activeAsOf !== null ? manifest.ticks.find((t) => t.tick_closed_at === activeAsOf) : undefined),
    [manifest, activeAsOf],
  );
  const recordingId = manifest?.recording_id ?? null;
  const staticUrl = manifest?.static_url ?? null;
  const frameUrl = matchedTick?.frame_url ?? null;

  // --- Mode / recording scope: reset transient state ------------------------
  useEffect(() => {
    setFrame(null);
    setFrameError(null);
    setFrameLoading(false);
    setLiveError(null);
    setHealth(null);
    setLiveHealthUnavailable(false);
    setLiveAlerts(null);
    setIsPlaying(false);
  }, [effectiveMode]);

  // Clear the pinned brief only when the mode or the resolved recording changes (never on scrub).
  const scopeKey = effectiveMode === "live" ? "live" : recordingId ? `replay:${recordingId}` : null;
  const geometryScope = isReplay && search.recording && search.recording !== recordingId ? null : scopeKey;
  const staticPayload = geometry?.scope === geometryScope ? geometry.payload : null;
  const lastScopeRef = useRef<string | null>(null);
  useEffect(() => {
    if (scopeKey === null || scopeKey === lastScopeRef.current) return;
    if (lastScopeRef.current !== null) {
      clearBrief();
      setIsPlaying(false);
    }
    lastScopeRef.current = scopeKey;
  }, [scopeKey, clearBrief]);

  // --- Replay: resolve manifest (deep links are immutable) -----------------
  useEffect(() => {
    if (effectiveMode !== "replay") return;
    const requested = search.recording;
    // The URL just caught up with the recording already loaded (e.g. first scrub pins it): nothing to do.
    if (requested && manifestRef.current?.recording_id === requested) return;

    const ctrl = new AbortController();
    setManifest(null);
    setStaticError(null);
    setIsPlaying(false);
    setKind("");
    if (requested) clearBrief();
    setManifestError(null);
    setFrame(null);
    setFrameError(null);
    setFrameLoading(false);

    (async () => {
      try {
        let id = requested;
        if (!id) {
          const index = await fetchRecordingsIndex(ctrl.signal);
          if (ctrl.signal.aborted) return;
          setRecordings(index.recordings);
          id = index.default_recording_id;
        }
        const loaded = await fetchRecordingManifest(id, ctrl.signal);
        if (!ctrl.signal.aborted) setManifest(loaded);
      } catch (err) {
        if (isAbortError(err) || ctrl.signal.aborted) return;
        setManifestError(toLoadError(err));
      }
    })();

    return () => ctrl.abort();
  }, [effectiveMode, search.recording, manifestReload, clearBrief]);

  // --- Replay geometry: scope it to the selected recording -----------------
  useEffect(() => {
    if (!isReplay || !geometryScope || !recordingId) return;
    const ctrl = new AbortController();
    setStaticError(null);
    fetchStaticPayload({ staticUrl, recordingId, signal: ctrl.signal })
      .then((payload) => {
        if (!ctrl.signal.aborted) setGeometry({ scope: geometryScope, payload });
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || ctrl.signal.aborted) return;
        setStaticError(toLoadError(err));
      });
    return () => ctrl.abort();
  }, [isReplay, geometryScope, recordingId, staticUrl]);

  // --- Live geometry: revalidate independently of the current frame ---------
  useEffect(() => {
    if (isReplay) return;
    const ctrl = new AbortController();
    let etag: string | null = null;
    let loading = false;
    let loaded = false;
    setStaticError(null);

    const poll = async () => {
      if (loading) return;
      loading = true;
      try {
        const result = await fetchLiveStaticPayload({ etag, signal: ctrl.signal });
        if (ctrl.signal.aborted) return;
        etag = result.etag;
        if (result.payload) {
          setGeometry({ scope: "live", payload: result.payload });
          setStaticError(null);
          loaded = true;
        }
      } catch (err) {
        if (!loaded && !isAbortError(err) && !ctrl.signal.aborted) setStaticError(toLoadError(err));
      } finally {
        loading = false;
      }
    };

    void poll();
    const timer = window.setInterval(() => void poll(), LIVE_POLL_MS);
    return () => {
      window.clearInterval(timer);
      ctrl.abort();
    };
  }, [isReplay]);

  // --- Replay frame: one AbortController per scrub --------------------------
  const frameCtrlRef = useRef<AbortController | null>(null);
  useEffect(() => {
    if (effectiveMode !== "replay" || !recordingId || activeAsOf === null) return;
    frameCtrlRef.current?.abort();
    const ctrl = new AbortController();
    frameCtrlRef.current = ctrl;
    setFrameLoading(true);

    fetchReplayFrame({ recordingId, asOf: activeAsOf, frameUrl, signal: ctrl.signal })
      .then((loaded) => {
        if (ctrl.signal.aborted) return;
        setFrame(loaded);
        setFrameError(null);
        setFrameLoading(false);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || ctrl.signal.aborted) return;
        setFrame(null);
        setFrameLoading(false);
        setIsPlaying(false);
        setFrameError(
          isNotFound(err)
            ? { kind: "not-found", asOf: activeAsOf, message: errorMessage(err) }
            : { kind: "error", message: errorMessage(err) },
        );
      });

    return () => {
      ctrl.abort();
      if (frameCtrlRef.current === ctrl) frameCtrlRef.current = null;
    };
  }, [effectiveMode, recordingId, activeAsOf, frameUrl]);

  // --- Live: poll /api/state (ETag aware) + /api/health every 15s -----------
  useEffect(() => {
    if (IS_STATIC_DEMO || effectiveMode !== "live") return;
    let etag: string | null = null;
    let disposed = false;
    let inflight: AbortController | null = null;

    const poll = () => {
      if (inflight) return;
      const ctrl = (inflight = new AbortController());
      const deadline = window.setTimeout(() => ctrl.abort(), LIVE_REQUEST_TIMEOUT_MS);

      const stateRequest = fetchLiveState({ etag, signal: ctrl.signal })
        .then((result) => {
          if (disposed || ctrl.signal.aborted) return;
          etag = result.etag;
          setLiveError(null);
          if (!result.notModified) setFrame(result.frame);
        })
        .catch((err: unknown) => {
          if (disposed) return;
          if (err instanceof ApiError && err.code === "no_live_frame") {
            etag = null;
            setFrame(null);
            setLiveError({ kind: "no-live-frame", message: errorMessage(err) });
          } else {
            setLiveError({ kind: "error", message: ctrl.signal.aborted ? "Request timed out" : errorMessage(err) });
          }
        });

      const healthRequest = fetchHealth(ctrl.signal)
        .then((h) => {
          if (disposed || ctrl.signal.aborted) return;
          setHealth(h);
          setLiveHealthUnavailable(false);
        })
        .catch(() => {
          if (!disposed) setLiveHealthUnavailable(true);
        });

      const alertsRequest = fetchServiceAlerts(ctrl.signal)
        .then((payload) => {
          if (disposed || ctrl.signal.aborted) return;
          setLiveAlerts(payload);
        })
        .catch(() => {
          // Alert outages never block live incident updates; keep the last snapshot.
        });

      void Promise.allSettled([stateRequest, healthRequest, alertsRequest]).then(() => {
        window.clearTimeout(deadline);
        inflight = null;
      });
    };

    poll();
    const timer = window.setInterval(poll, LIVE_POLL_MS);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      inflight?.abort();
    };
  }, [effectiveMode]);

  // --- Navigation ----------------------------------------------------------
  const handleScrub = useCallback(
    (asOf: number) => {
      const id = manifestRef.current?.recording_id;
      if (!id) return;
      void navigate({
        to: "/",
        search: (prev: AppSearch) => ({ ...prev, mode: "replay" as const, recording: id, asOf }),
        replace: true,
      });
    },
    [navigate],
  );

  /** Pin the resolved recording/tick into pushed history entries so they stay reproducible. */
  const pinnedReplay = (prev: AppSearch): Partial<AppSearch> =>
    isReplay ? { recording: recordingId ?? prev.recording, asOf: activeAsOf ?? prev.asOf } : {};

  const handleCorridorChange = (corridorId: string | null) => {
    setBriefCorridorChoice(null);
    setKind("");
    setBriefOpen(false);
    void navigate({
      to: "/",
      search: (prev: AppSearch) => ({
        ...prev,
        ...pinnedReplay(prev),
        corridor: corridorId ?? undefined,
        selected: corridorId ? undefined : prev.selected,
      }),
      replace: false,
    });
  };

  const handleSelectEvidence = (evidenceId: string | null, asOfOverride?: number) => {
    const jumping = isReplay && asOfOverride !== undefined && asOfOverride !== activeAsOf;
    setBriefOpen(false);
    const target = (jumping ? briefFrame : frame)?.evidence?.find((ev) => ev.evidence_id === evidenceId);
    if (evidenceId) {
      setIsPlaying(false);
      setBriefCorridorChoice(null);
      if (target?.kind !== kind) setKind("");
    }
    const clearCorridor = !!search.corridor && !!target && target.corridor_id !== search.corridor;
    if ((search.selected ?? null) === evidenceId && !jumping && !clearCorridor) return;
    void navigate({
      to: "/",
      search: (prev: AppSearch) => ({
        ...prev,
        ...pinnedReplay(prev),
        ...(isReplay && asOfOverride !== undefined ? { asOf: asOfOverride } : {}),
        ...(clearCorridor ? { corridor: undefined } : {}),
        selected: evidenceId ?? undefined,
      }),
      replace: false,
    });
  };

  const handleRecordingChange = (id: string) => {
    if (id === recordingId) return;
    frameCtrlRef.current?.abort();
    setIsPlaying(false);
    void navigate({ to: "/", search: { mode: "replay", recording: id } });
  };

  const handleModeChange = (next: AppMode) => {
    if (IS_STATIC_DEMO && next === "live") return;
    if (next === effectiveMode) return;
    setKind("");
    frameCtrlRef.current?.abort();
    clearBrief();
    setIsPlaying(false);
    setFrameError(null);
    setLiveError(null);
    setManifestError(null);
    setStaticError(null);
    void navigate({
      to: "/",
      search: {
        mode: next,
        recording: next === "replay" ? recordingId ?? undefined : undefined,
        asOf: next === "replay" ? (activeAsOf ?? undefined) : undefined,
        corridor: search.corridor,
        selected: undefined,
      },
      replace: false,
    });
  };

  const loadDefaultRecording = () => {
    setIsPlaying(false);
    if (search.recording === undefined) {
      // Already on the default: the default itself is gone, so just retry.
      setManifestReload((n) => n + 1);
      return;
    }
    void navigate({
      to: "/",
      search: { mode: "replay", recording: undefined, asOf: undefined, corridor: search.corridor, selected: undefined },
      replace: false,
    });
  };

  // --- Playback ------------------------------------------------------------
  const playbackRef = useRef({ activeAsOf, selectableTicks, handleScrub });
  playbackRef.current = { activeAsOf, selectableTicks, handleScrub };

  useEffect(() => {
    if (!isPlaying || !isReplay) return;
    const timer = window.setInterval(() => {
      const { activeAsOf: current, selectableTicks: ticks, handleScrub: scrub } = playbackRef.current;
      const next = ticks.find((t) => current === null || t.tick_closed_at > current);
      if (!next) {
        setIsPlaying(false);
        return;
      }
      scrub(next.tick_closed_at);
      if (next === ticks[ticks.length - 1]) setIsPlaying(false);
    }, PLAYBACK_STEP_MS);
    return () => window.clearInterval(timer);
  }, [isPlaying, isReplay]);

  useEffect(() => {
    if (manifestError || staticError || frameError) setIsPlaying(false);
  }, [manifestError, staticError, frameError]);

  const handleTogglePlay = () => {
    if (isPlaying) {
      setIsPlaying(false);
      return;
    }
    if (lastSelectableAsOf !== null && activeAsOf !== null && activeAsOf >= lastSelectableAsOf && firstSelectableAsOf !== null) {
      handleScrub(firstSelectableAsOf);
    }
    setIsPlaying(true);
  };

  const handleJumpToFrame = (asOf: number) => {
    setIsPlaying(false);
    handleScrub(asOf);
  };

  // --- Brief ---------------------------------------------------------------
  const corridors = useMemo(() => staticPayload?.corridors ?? [], [staticPayload]);
  const corridorNames = useMemo(() => Object.fromEntries(corridors.map((c) => [c.corridor_id, c.name])), [corridors]);
  const activeCorridor = search.corridor ?? null;
  const selectedId = search.selected ?? null;
  const serviceAlerts = isReplay
    ? (frame?.service_alerts ?? [])
    : (liveAlerts?.alerts ?? []);
  const serviceAlertsReferenceTime = frame?.as_of ?? (isReplay ? null : liveAlerts?.as_of ?? null);
  const liveAlertsAsOf = isReplay ? null : liveAlerts?.as_of ?? null;

  const defaultBriefCorridor = useMemo(() => {
    if (activeCorridor) return activeCorridor;
    const evidence = frame?.evidence ?? [];
    const selectedEv = selectedId ? evidence.find((ev) => ev.evidence_id === selectedId) : undefined;
    const frameCorridors = frame?.corridor_ids ?? [];
    if (selectedEv && frameCorridors.includes(selectedEv.corridor_id)) return selectedEv.corridor_id;
    const withEvidence = frameCorridors.find((id) => evidence.some((ev) => ev.corridor_id === id));
    return withEvidence ?? frameCorridors[0] ?? staticPayload?.corridors[0]?.corridor_id ?? FALLBACK_CORRIDOR;
  }, [activeCorridor, selectedId, frame, staticPayload]);
  const briefCorridorId = briefCorridorChoice ?? defaultBriefCorridor;

  const requestBrief = () => {
    if (!frame || frameLoading) return;
    setBriefOpen(true);
    setIsPlaying(false);
    briefCtrlRef.current?.abort();
    const ctrl = new AbortController();
    briefCtrlRef.current = ctrl;
    setBriefLoading(true);
    setBriefError(null);

    const tick = isReplay
      ? (manifest?.ticks.find((t) => t.frame_id === frame.frame_id) ??
        manifest?.ticks.find((t) => t.tick_closed_at === frame.as_of))
      : undefined;

    const alertsUnconfirmed = !isReplay && (liveHealthUnavailable || health?.feeds?.service_alerts?.status !== "healthy");

    fetchBrief({
      mode: effectiveMode,
      frameId: frame.frame_id,
      corridorId: briefCorridorId,
      recordingId: isReplay ? recordingId : null,
      tickClosedAt: isReplay ? (tick?.tick_closed_at ?? frame.as_of) : null,
      briefUrl: tick?.brief_urls?.[briefCorridorId] ?? null,
      signal: ctrl.signal,
    })
      .then((result) => {
        if (ctrl.signal.aborted) return;
        setBrief(result);
        setBriefFrame(frame);
        setBriefAlertsUnconfirmed(alertsUnconfirmed);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || ctrl.signal.aborted) return;
        setBriefError(errorMessage(err));
      })
      .finally(() => {
        if (briefCtrlRef.current === ctrl) {
          briefCtrlRef.current = null;
          setBriefLoading(false);
        }
      });
  };

  // --- Share URL -----------------------------------------------------------
  const shareUrl = useMemo(() => {
    const params = new URLSearchParams();
    params.set("mode", effectiveMode);
    if (effectiveMode === "replay") {
      const rec = recordingId ?? search.recording;
      if (rec) params.set("recording", rec);
      if (activeAsOf !== null) params.set("asOf", String(activeAsOf));
      else if (search.asOf !== undefined) params.set("asOf", String(search.asOf));
    }
    if (activeCorridor) params.set("corridor", activeCorridor);
    if (selectedId) params.set("selected", selectedId);
    return `${window.location.origin}${window.location.pathname}?${params.toString()}`;
  }, [effectiveMode, recordingId, search.recording, search.asOf, activeAsOf, activeCorridor, selectedId]);

  // --- Render --------------------------------------------------------------
  const staleRecording =
    manifestError?.kind === "stale-recording"
      ? manifestError
      : staticError?.kind === "stale-recording"
        ? staticError
        : null;

  return (
    <div className="app" data-mode={effectiveMode}>
      <nav className="skip-controls" aria-label="Dashboard shortcuts">
        {!briefOpen && <button onClick={() => document.getElementById("incident-filter")?.focus()}>Skip to incidents</button>}
        <button onClick={() => document.getElementById("brief-corridor")?.focus()}>Skip to handoff brief</button>
        {isReplay && manifest && (
          <button onClick={() => document.getElementById("replay-position")?.focus()}>Skip to replay position</button>
        )}
      </nav>
      <OpsHeader
        mode={effectiveMode}
        isStaticDemo={IS_STATIC_DEMO}
        frame={frame}
        health={isReplay ? null : health}
        liveHealthUnavailable={liveHealthUnavailable}
        shareUrl={shareUrl}
        recordings={recordings}
        manifest={manifest}
        onModeChange={handleModeChange}
        onRecordingChange={handleRecordingChange}
      />

      <div className="app-banners">
        {staleRecording ? (
          <section className="app-panel app-panel--error stale-recording" role="alert" data-error-kind="stale-recording">
            <h2>Stale Recording Link</h2>
            <p>
              Recording <code>{staleRecording.recordingId}</code> is no longer available (HTTP 404). This link points to
              a replay that has been removed or replaced.
            </p>
            <div className="app-panel-actions">
              <button type="button" className="app-button app-button--primary" onClick={loadDefaultRecording}>
                Load default recording
              </button>
            </div>
          </section>
        ) : null}

        {manifestError?.kind === "error" ? (
          <section className="app-panel app-panel--error" role="alert" data-error-kind="manifest">
            <h2>Replay unavailable</h2>
            <p>Could not load the replay recording: {manifestError.message}</p>
            <div className="app-panel-actions">
              <button type="button" className="app-button" onClick={() => setManifestReload((n) => n + 1)}>
                Retry
              </button>
            </div>
          </section>
        ) : null}

        {staticError?.kind === "error" ? (
          <div className="app-banner app-banner--warning" role="alert" data-error-kind="static">
            Corridor geometry unavailable: {staticError.message}
          </div>
        ) : null}

        {isReplay && frameError?.kind === "not-found" ? (
          <div className="app-banner app-banner--warning" role="alert" data-error-kind="frame-not-found">
            <span>
              No replay frame at {formatEtWithZone(frameError.asOf)} (<code>asOf={frameError.asOf}</code>) in this
              recording.
            </span>
            {firstSelectableAsOf !== null ? (
              <button type="button" className="app-button" onClick={() => handleJumpToFrame(firstSelectableAsOf)}>
                Jump to first selectable tick ({formatEtWithZone(firstSelectableAsOf)})
              </button>
            ) : null}
          </div>
        ) : null}

        {isReplay && frameError?.kind === "error" ? (
          <div className="app-banner app-banner--warning" role="alert" data-error-kind="frame">
            Frame failed to load: {frameError.message}
          </div>
        ) : null}

        {!isReplay && liveError?.kind === "no-live-frame" ? (
          <section className="app-panel app-panel--info" role="status" data-error-kind="no-live-frame">
            <h2>{health?.mode === "replay" ? "Server is in replay mode" : "Awaiting first live tick"}</h2>
            <p>
              {health?.mode === "replay"
                ? "This server was started with MODE=replay, so there is no live feed to show."
                : "The live poller has not closed its first tick yet. This view refreshes every 15 seconds."}
            </p>
            <div className="app-panel-actions">
              <button type="button" className="app-button app-button--primary" onClick={() => handleModeChange("replay")}>
                Switch to Replay
              </button>
            </div>
          </section>
        ) : null}

        {!isReplay && liveError?.kind === "error" ? (
          <div className="app-banner app-banner--warning" role="alert" data-error-kind="live">
            Live feed error: {liveError.message}. Retrying every 15 seconds.
          </div>
        ) : null}
      </div>

      <main className="app-main" data-brief-open={briefOpen}>
        <section className="app-map" aria-label="Corridor map">
          <select className="ops-corridor-filter" aria-label="Filter by corridor" value={activeCorridor ?? ""}
            onChange={(e) => handleCorridorChange(e.target.value || null)}>
            <option value="">All corridors</option>
            {corridors.map((c) => (
              <option key={c.corridor_id} value={c.corridor_id}>{c.name} ({c.route_ids.join(", ")})</option>
            ))}
          </select>
          <CorridorMapPane
            mode={effectiveMode}
            staticPayload={staticPayload}
            frame={frame}
            corridor={activeCorridor}
            selectedId={selectedId}
            onSelectEvidence={handleSelectEvidence}
          />
        </section>

        <div className="ops-panel">
          {!briefOpen && (
            <ServiceAlertsPanel
              alerts={serviceAlerts}
              activeCorridor={activeCorridor}
              corridorNames={corridorNames}
              referenceTime={serviceAlertsReferenceTime}
              alertsAsOf={liveAlertsAsOf}
            />
          )}
          <IncidentFeed
            pendingCitation={pendingCitation}
            hidden={briefOpen}
            kind={kind}
            onKindChange={(next) => {
              setKind(next);
              if (next && selectedId) handleSelectEvidence(null);
            }}
            frame={frame}
            activeCorridor={activeCorridor}
            selectedId={selectedId}
            corridorNames={corridorNames}
            onSelectEvidence={handleSelectEvidence}
            onSelectCorridor={handleCorridorChange}
          />
          <CopilotDrawer
            open={briefOpen}
            onOpenChange={setBriefOpen}
            briefFrame={briefFrame}
            frameLoading={frameLoading}
            mode={effectiveMode}
            frame={frame}
            corridors={corridors}
            activeCorridor={activeCorridor}
            selectedEvidenceId={selectedId}
            brief={brief}
            alertsUnconfirmed={briefAlertsUnconfirmed}
            briefLoading={briefLoading}
            briefError={briefError}
            briefCorridorId={briefCorridorId}
            onBriefCorridorChange={setBriefCorridorChoice}
            onRequestBrief={requestBrief}
            onSelectEvidence={(id, asOf) => {
              pendingCitation.current = id;
              handleSelectEvidence(id, asOf);
            }}
            onJumpToFrame={isReplay ? handleJumpToFrame : undefined}
          />
        </div>
      </main>

      {isReplay && manifest && activeAsOf !== null ? (
        <footer className="app-scrubber">
          <ReplayScrubber
            ticks={selectableTicks}
            currentAsOf={activeAsOf}
            isPlaying={isPlaying}
            isLoadingFrame={frameLoading}
            onScrub={handleJumpToFrame}
            onTogglePlay={handleTogglePlay}
          />
        </footer>
      ) : null}
    </div>
  );
}

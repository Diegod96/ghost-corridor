import type { components } from "./schema";

type Schemas = components["schemas"];

export type BriefRequest = Schemas["BriefRequest"];
export type CorridorFrame = Schemas["CorridorFrame"];
export type EvidenceRecord = Schemas["EvidenceRecord"];
export type EvidenceKind = EvidenceRecord["kind"];
export type FeedHealthStatus = Schemas["FeedHealthStatus"];
export type HealthResponse = Schemas["HealthResponse"];
export type ManifestTick = Schemas["ManifestTick"];
export type RecordingManifest = Schemas["RecordingManifest"];
export type RecordingSummary = Schemas["RecordingSummary"];
export type RecordingsIndex = Schemas["RecordingsIndex"];
export type ServiceAlert = Schemas["ServiceAlert"];
export type ServiceAlertsPayload = Schemas["ServiceAlertsPayload"];
export type ShiftBrief = Schemas["ShiftBrief"];
export type StaticCorridorGeometry = Schemas["StaticCorridorGeometry"];
export type StaticPayload = Schemas["StaticPayload"];
export type StaticStation = Schemas["StaticStation"];
export type StaticStop = Schemas["StaticStop"];
export type AppMode = "replay" | "live";

/** True in the Cloudflare static replay build: everything is read from /demo/*.json. */
export const IS_STATIC_DEMO = import.meta.env.VITE_STATIC_DEMO === "true";

const LIVE_DISABLED_MESSAGE = "Live feed unavailable in static replay demo";

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly detail?: unknown;

  constructor(status: number, code: string, message: string, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

/** The requested recording manifest is unavailable. */
export class StaleRecordingError extends ApiError {
  readonly recordingId: string;

  constructor(recordingId: string, message = `Recording "${recordingId}" is no longer available`) {
    super(404, "stale_recording", message);
    this.name = "StaleRecordingError";
    this.recordingId = recordingId;
  }
}

/** The frame a brief was requested for is gone (rolled out of the ring buffer, or never exported). */
export class FrameExpiredError extends ApiError {
  readonly frameId: string;

  constructor(frameId: string, message = `Frame "${frameId}" has expired`) {
    super(410, "frame_expired", message);
    this.name = "FrameExpiredError";
    this.frameId = frameId;
  }
}

export class LiveModeDisabledError extends ApiError {
  constructor(message = LIVE_DISABLED_MESSAGE) {
    super(400, "live_mode_disabled", message);
    this.name = "LiveModeDisabledError";
  }
}

/** A brief came back for a different frame than the one requested; never show it. */
export class BriefFrameMismatchError extends Error {
  readonly requestedFrameId: string;
  readonly returnedFrameId: string;

  constructor(requestedFrameId: string, returnedFrameId: string) {
    super(`Brief frame mismatch: requested ${requestedFrameId}, received ${returnedFrameId}`);
    this.name = "BriefFrameMismatchError";
    this.requestedFrameId = requestedFrameId;
    this.returnedFrameId = returnedFrameId;
  }
}

export function isAbortError(err: unknown): boolean {
  return (
    (typeof DOMException !== "undefined" && err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

/** Codes for a 2xx response whose body was not JSON (e.g. a static host's SPA index.html fallback). */
const NON_JSON_CODES = new Set(["unexpected_html", "invalid_json"]);

function isNotFound(err: unknown): err is ApiError {
  return err instanceof ApiError && (err.status === 404 || NON_JSON_CODES.has(err.code));
}

// ---------------------------------------------------------------------------
// Fetch helpers
// ---------------------------------------------------------------------------

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseJson(text: string): { ok: true; value: unknown } | { ok: false } {
  try {
    return { ok: true, value: JSON.parse(text) as unknown };
  } catch {
    return { ok: false };
  }
}

async function doFetch(url: string, init?: RequestInit): Promise<Response> {
  const headers = new Headers(init?.headers);
  if (!headers.has("Accept")) headers.set("Accept", "application/json");
  try {
    return await fetch(url, { ...init, headers });
  } catch (err) {
    if (isAbortError(err)) throw err;
    const message = err instanceof Error ? err.message : String(err);
    throw new ApiError(0, "network_error", `Network error fetching ${url}: ${message}`, err);
  }
}

async function readText(res: Response): Promise<string> {
  try {
    return await res.text();
  } catch (err) {
    if (isAbortError(err)) throw err;
    throw new ApiError(res.status, "read_failed", `Could not read response from ${res.url}`, err);
  }
}

async function toApiError(res: Response, fallbackCode?: string): Promise<ApiError> {
  const text = await readText(res);
  const parsed = parseJson(text);
  const body = parsed.ok ? parsed.value : undefined;
  const detail = isRecord(body) ? body.detail : undefined;

  let code = fallbackCode ?? `http_${res.status}`;
  let message = `${res.status} ${res.statusText || "request failed"}`.trim();

  if (typeof detail === "string") {
    message = detail;
  } else if (isRecord(detail)) {
    if (typeof detail.code === "string") code = detail.code;
    if (typeof detail.message === "string") message = detail.message;
  }
  return new ApiError(res.status, code, message, body ?? (text || undefined));
}

/** Parse a response as JSON, throwing ApiError on non-2xx or non-JSON bodies. */
async function readJson<T>(res: Response, fallbackErrorCode?: string): Promise<T> {
  if (!res.ok) throw await toApiError(res, fallbackErrorCode);

  const contentType = res.headers.get("content-type") ?? "";
  if (contentType.includes("text/html")) {
    throw new ApiError(res.status, "unexpected_html", `Expected JSON from ${res.url || "server"} but received HTML`);
  }
  const text = await readText(res);
  const parsed = parseJson(text);
  if (!parsed.ok) {
    throw new ApiError(res.status, "invalid_json", `Response from ${res.url || "server"} was not valid JSON`, text);
  }
  return parsed.value as T;
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  return readJson<T>(await doFetch(url, init));
}

const enc = encodeURIComponent;

// ---------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------

export async function fetchRecordingsIndex(signal?: AbortSignal): Promise<RecordingsIndex> {
  const index = await fetchJson<RecordingsIndex>(IS_STATIC_DEMO ? "/demo/index.json" : "/api/recordings", { signal });
  if (!index?.default_recording_id || !Array.isArray(index.recordings)) {
    throw new ApiError(200, "invalid_index", "No default recording is available");
  }
  return index;
}

/**
 * Resolve a recording's manifest straight from its id. Deep links are immutable:
 * this never consults the index and never falls back to another recording.
 */
export async function fetchRecordingManifest(recordingId: string, signal?: AbortSignal): Promise<RecordingManifest> {
  const url = IS_STATIC_DEMO ? `/demo/${enc(recordingId)}/manifest.json` : `/api/replay/${enc(recordingId)}/manifest`;
  try {
    const manifest = await fetchJson<RecordingManifest>(url, { signal });
    if (manifest?.recording_id !== recordingId || !Array.isArray(manifest.ticks) ||
        manifest.ticks.some((tick) => !Number.isSafeInteger(tick?.tick_closed_at) ||
          tick.tick_closed_at <= 0 || tick.tick_closed_at > 9_999_999_999 || !tick.frame_id)) {
      throw new ApiError(200, "invalid_manifest", "Invalid recording manifest");
    }
    return manifest;
  } catch (err) {
    if (isNotFound(err) && (err.status === 404 || IS_STATIC_DEMO)) {
      throw new StaleRecordingError(recordingId, err.status === 404 ? err.message : undefined);
    }
    throw err;
  }
}

export async function fetchStaticPayload(opts?: {
  staticUrl?: string | null;
  recordingId?: string | null;
  signal?: AbortSignal;
}): Promise<StaticPayload> {
  const recordingId = opts?.recordingId ?? null;
  let url: string;
  if (opts?.staticUrl) {
    url = opts.staticUrl;
  } else if (IS_STATIC_DEMO) {
    if (!recordingId) throw new ApiError(400, "recording_required", "A recording id is required to load static geometry");
    url = `/demo/${enc(recordingId)}/static.json`;
  } else {
    url = recordingId ? `/api/replay/${enc(recordingId)}/static` : "/api/static";
  }

  const payload = await fetchJson<StaticPayload>(url, { signal: opts?.signal });
  if (!Array.isArray(payload?.corridors) || !Array.isArray(payload.stations) || !Array.isArray(payload.stops) ||
      payload.corridors.some((c) => !c?.corridor_id || !Array.isArray(c.route_ids) || !Array.isArray(c.coordinates))) {
    throw new ApiError(200, "invalid_geometry", "Invalid corridor geometry");
  }
  return payload;
}

export async function fetchLiveStaticPayload(opts: {
  etag: string | null;
  signal: AbortSignal;
}): Promise<{ payload: StaticPayload | null; etag: string | null }> {
  const headers = new Headers();
  if (opts.etag) headers.set("If-None-Match", opts.etag);
  const res = await doFetch("/api/static", { headers, signal: opts.signal, cache: "no-store" });

  if (res.status === 304) {
    return { payload: null, etag: res.headers.get("ETag") ?? opts.etag };
  }
  return { payload: await readJson<StaticPayload>(res), etag: res.headers.get("ETag") };
}

export async function fetchReplayFrame(opts: {
  recordingId: string;
  asOf: number;
  frameUrl?: string | null;
  frameId?: string;
  signal?: AbortSignal;
}): Promise<CorridorFrame> {
  const url =
    opts.frameUrl ||
    (IS_STATIC_DEMO
      ? `/demo/${enc(opts.recordingId)}/frames/${opts.asOf}.json`
      : `/api/replay/${enc(opts.recordingId)}/state?asOf=${enc(String(opts.asOf))}`);
  const frame = await fetchJson<CorridorFrame>(url, { signal: opts.signal });
  if (frame?.recording_id !== opts.recordingId || frame.as_of !== opts.asOf || !frame.frame_id ||
      (opts.frameId && frame.frame_id !== opts.frameId) ||
      !Array.isArray(frame.evidence ?? []) || !Array.isArray(frame.service_alerts ?? [])) {
    throw new ApiError(200, "invalid_frame", "The response does not match this replay frame");
  }
  return frame;
}

export type LiveStateResult =
  | { notModified: true; etag: string | null }
  | { notModified: false; frame: CorridorFrame; etag: string | null };

export async function fetchLiveState(opts?: { etag?: string | null; signal?: AbortSignal }): Promise<LiveStateResult> {
  if (IS_STATIC_DEMO) throw new LiveModeDisabledError(LIVE_DISABLED_MESSAGE);

  const headers = new Headers();
  if (opts?.etag) headers.set("If-None-Match", opts.etag);
  // no-store: the browser cache must not answer for us, so a 304 reaches this code as-is.
  const res = await doFetch("/api/state", { headers, signal: opts?.signal, cache: "no-store" });

  if (res.status === 304) {
    return { notModified: true, etag: res.headers.get("ETag") ?? opts?.etag ?? null };
  }
  const frame = await readJson<CorridorFrame>(res, res.status === 404 ? "no_live_frame" : undefined);
  return { notModified: false, frame, etag: res.headers.get("ETag") };
}

export async function fetchBrief(opts: {
  mode: AppMode;
  frameId: string;
  corridorId: string;
  recordingId?: string | null;
  tickClosedAt?: number | null;
  briefUrl?: string | null;
  signal?: AbortSignal;
}): Promise<ShiftBrief> {
  let brief: ShiftBrief;

  if (IS_STATIC_DEMO) {
    if (opts.mode === "live") throw new LiveModeDisabledError(LIVE_DISABLED_MESSAGE);

    let url = opts.briefUrl ?? null;
    if (!url) {
      if (!opts.recordingId || opts.tickClosedAt == null) {
        throw new ApiError(400, "brief_context_missing", "A recording id and tick are required to load a replay brief");
      }
      url = `/demo/${enc(opts.recordingId)}/briefs/${opts.tickClosedAt}/${enc(opts.corridorId)}.json`;
    }
    try {
      brief = await fetchJson<ShiftBrief>(url, { signal: opts.signal });
    } catch (err) {
      if (isNotFound(err)) throw new FrameExpiredError(opts.frameId, "Handoff brief unavailable for this frame/corridor");
      throw err;
    }
  } else {
    const body: BriefRequest = {
      mode: opts.mode,
      frame_id: opts.frameId,
      corridor_id: opts.corridorId,
      recording_id: opts.recordingId ?? null,
    };
    try {
      brief = await fetchJson<ShiftBrief>("/api/brief", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: opts.signal,
      });
    } catch (err) {
      if (err instanceof ApiError && err.status === 410) throw new FrameExpiredError(opts.frameId, err.message);
      if (err instanceof ApiError && err.status === 400 && err.code === "live_mode_disabled") {
        throw new LiveModeDisabledError(err.message);
      }
      throw err;
    }
  }

  if (brief.frame_id !== opts.frameId) throw new BriefFrameMismatchError(opts.frameId, brief.frame_id);
  return brief;
}

export function fetchHealth(signal?: AbortSignal): Promise<HealthResponse> {
  if (IS_STATIC_DEMO) {
    return Promise.reject(new LiveModeDisabledError("Health endpoint unavailable in static replay demo"));
  }
  return fetchJson<HealthResponse>("/api/health", { signal, cache: "no-store" });
}

export function fetchServiceAlerts(signal?: AbortSignal): Promise<ServiceAlertsPayload> {
  if (IS_STATIC_DEMO) {
    return Promise.reject(new LiveModeDisabledError("Service alerts endpoint unavailable in static replay demo"));
  }
  return fetchJson<ServiceAlertsPayload>("/api/service-alerts", { signal, cache: "no-store" });
}

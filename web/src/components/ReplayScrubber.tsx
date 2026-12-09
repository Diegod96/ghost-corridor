import { useMemo } from "react";
import type { components } from "../api/schema";
import { formatEtTime, formatEtWithZone } from "../lib/time";

type RecordingManifest = components["schemas"]["RecordingManifest"];
type ManifestTick = components["schemas"]["ManifestTick"];

export interface ReplayScrubberProps {
  manifest: RecordingManifest;
  currentAsOf: number;
  isPlaying: boolean;
  isLoadingFrame?: boolean;
  onScrub: (asOf: number) => void;
  onTogglePlay: () => void;
}

/** Ticks inside the selectable window; falls back to every tick if the manifest lists none inside it. */
function selectableTicks(manifest: RecordingManifest): ManifestTick[] {
  const inWindow = manifest.ticks.filter(
    (t) => t.tick_closed_at >= manifest.first_selectable_as_of && t.tick_closed_at <= manifest.last_selectable_as_of,
  );
  const ticks = inWindow.length > 0 ? inWindow : manifest.ticks;
  return [...ticks].sort((a, b) => a.tick_closed_at - b.tick_closed_at);
}

/** Index of the latest tick at or before asOf (clamped to the first tick). */
function indexForAsOf(ticks: ManifestTick[], asOf: number): number {
  let index = 0;
  for (let i = 0; i < ticks.length; i += 1) {
    if (ticks[i].tick_closed_at <= asOf) index = i;
    else break;
  }
  return index;
}

const pct = (value: number) => `${(value * 100).toFixed(3)}%`;

export function ReplayScrubber({
  manifest,
  currentAsOf,
  isPlaying,
  isLoadingFrame = false,
  onScrub,
  onTogglePlay,
}: ReplayScrubberProps) {
  const ticks = useMemo(() => selectableTicks(manifest), [manifest]);
  const currentIndex = indexForAsOf(ticks, currentAsOf);
  const lastIndex = Math.max(0, ticks.length - 1);
  const atStart = currentIndex <= 0;
  const atEnd = currentIndex >= lastIndex;

  const preRollStart = manifest.pre_roll_start_as_of;
  const firstSelectable = manifest.first_selectable_as_of;
  const lastSelectable = manifest.last_selectable_as_of;
  const totalSpan = Math.max(1, lastSelectable - preRollStart);
  const preRollFraction = Math.min(1, Math.max(0, (firstSelectable - preRollStart) / totalSpan));
  const selectableSpan = Math.max(1, lastSelectable - firstSelectable);
  const hasPreRoll = firstSelectable > preRollStart;

  const scrubToIndex = (index: number) => {
    const tick = ticks[Math.min(lastIndex, Math.max(0, index))];
    if (tick) onScrub(tick.tick_closed_at);
  };

  const preRollLabel = `Pre-roll ${formatEtTime(preRollStart)}–${formatEtTime(firstSelectable)} ET`;
  const windowLabel = `${formatEtTime(firstSelectable)}–${formatEtTime(lastSelectable)} ET`;
  const currentTick = ticks[currentIndex];

  return (
    <div className="replay-scrubber" aria-busy={isLoadingFrame}>
      <div className="replay-transport" role="group" aria-label="Replay controls">
        <button type="button" aria-label="Jump to start" disabled={atStart} onClick={() => scrubToIndex(0)}>
          |&lt;
        </button>
        <button type="button" aria-label="Previous tick" disabled={atStart} onClick={() => scrubToIndex(currentIndex - 1)}>
          &lt;
        </button>
        <button type="button" aria-label={isPlaying ? "Pause replay" : "Play replay"} aria-pressed={isPlaying} onClick={onTogglePlay}>
          {isPlaying ? "Pause" : "Play"}
        </button>
        <button type="button" aria-label="Next tick" disabled={atEnd} onClick={() => scrubToIndex(currentIndex + 1)}>
          &gt;
        </button>
        <button type="button" aria-label="Jump to end" disabled={atEnd} onClick={() => scrubToIndex(lastIndex)}>
          &gt;|
        </button>
      </div>

      <div className="replay-timeline" style={{ position: "relative", display: "flex", flex: 1, minWidth: 0 }}>
        {hasPreRoll ? (
          <div
            className="replay-preroll"
            aria-hidden="true"
            title={preRollLabel}
            style={{
              flex: `0 0 ${pct(preRollFraction)}`,
              pointerEvents: "none",
              backgroundImage:
                "repeating-linear-gradient(135deg, transparent 0 4px, color-mix(in srgb, currentColor 18%, transparent) 4px 6px)",
              opacity: 0.7,
            }}
          >
            <span className="replay-preroll-label">{preRollLabel}</span>
          </div>
        ) : null}

        <div className="replay-window" style={{ position: "relative", flex: 1, minWidth: 0 }}>
          <div className="replay-ticks" style={{ position: "relative", height: "100%" }}>
            {ticks.map((tick, index) => {
              const position = ticks.length === 1 ? 0 : (tick.tick_closed_at - firstSelectable) / selectableSpan;
              const isActive = index === currentIndex;
              const label = formatEtWithZone(tick.tick_closed_at);
              return (
                <button
                  key={tick.frame_id}
                  type="button"
                  className="replay-tick"
                  data-active={isActive || undefined}
                  aria-label={`Jump to ${label}`}
                  aria-current={isActive ? "true" : undefined}
                  title={label}
                  tabIndex={-1}
                  onClick={() => scrubToIndex(index)}
                  style={{
                    position: "absolute",
                    left: pct(Math.min(1, Math.max(0, position))),
                    transform: "translateX(-50%)",
                    zIndex: 2,
                  }}
                />
              );
            })}
          </div>
          <input
            className="replay-range"
            type="range"
            min={0}
            max={lastIndex}
            step={1}
            value={currentIndex}
            disabled={ticks.length === 0}
            aria-label="Replay position"
            aria-valuetext={currentTick ? formatEtWithZone(currentTick.tick_closed_at) : undefined}
            onChange={(event) => scrubToIndex(Number(event.target.value))}
            style={{ position: "absolute", inset: 0, width: "100%", margin: 0, zIndex: 1 }}
          />
        </div>
      </div>

      <div className="replay-readout">
        <span className="replay-tick-count">
          Tick {ticks.length === 0 ? 0 : currentIndex + 1} / {ticks.length}
        </span>
        <span className="replay-window-label">{windowLabel}</span>
        {isLoadingFrame ? <span className="replay-loading">Loading…</span> : null}
      </div>
    </div>
  );
}

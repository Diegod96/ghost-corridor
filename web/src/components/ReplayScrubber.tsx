import type { ManifestTick } from "../api/client";
import { formatEtTime, formatEtWithZone } from "../lib/time";
import { Icon } from "./Icon";

interface ReplayScrubberProps {
  ticks: ManifestTick[];
  currentAsOf: number;
  displayedAsOf: number | null;
  failed: boolean;
  isPlaying: boolean;
  isLoadingFrame: boolean;
  onScrub: (asOf: number) => void;
  onTogglePlay: () => void;
}

export function ReplayScrubber({ ticks, currentAsOf, displayedAsOf, failed, isPlaying, isLoadingFrame, onScrub, onTogglePlay }: ReplayScrubberProps) {
  const exactIndex = ticks.findIndex((tick) => tick.tick_closed_at === currentAsOf);
  const index = exactIndex < 0 ? 0 : exactIndex;
  const displayedIndex = ticks.findIndex((tick) => tick.tick_closed_at === displayedAsOf);
  const last = ticks.length - 1;
  const jump = (i: number) => onScrub(ticks[i].tick_closed_at);
  if (!ticks.length) return <p role="status">No frames available</p>;

  return (
    <div className="replay-scrubber" aria-busy={isLoadingFrame}>
      <div className="replay-readout" aria-live={isPlaying ? "off" : "polite"}>
        <strong>{displayedAsOf === null ? "—" : formatEtWithZone(displayedAsOf)}</strong>
        <span>{failed ? "Unavailable" : isLoadingFrame ? `Loading ${formatEtTime(currentAsOf)}`
          : displayedIndex < 0 ? "Outside range" : `Frame ${displayedIndex + 1} of ${ticks.length}`}</span>
      </div>
      <div className="replay-transport" role="group" aria-label="Replay controls">
        <button aria-label="Jump to start" disabled={index === 0} onClick={() => jump(0)}><Icon name="start" /></button>
        <button aria-label="Previous tick" disabled={index === 0} onClick={() => jump(index - 1)}><Icon name="previous" /></button>
        <button className="play" aria-label={isPlaying ? "Pause replay" : "Play replay"} aria-pressed={isPlaying}
          disabled={last === 0 || (!isPlaying && (isLoadingFrame || failed))} onClick={onTogglePlay}><Icon name={isPlaying ? "pause" : "play"} size={21} /></button>
        <button aria-label="Next tick" disabled={index === last} onClick={() => jump(index + 1)}><Icon name="next" /></button>
        <button aria-label="Jump to end" disabled={index === last} onClick={() => jump(last)}><Icon name="end" /></button>
      </div>
      <div className="replay-timeline">
        <div className="replay-ticks" aria-hidden="true">
          {ticks.map(({ frame_id }, i) => <i key={frame_id} data-played={i <= displayedIndex} />)}
        </div>
        <input id="replay-position" type="range" min={0} max={last} step={1} value={index} disabled={last === 0}
          aria-label="Replay position" aria-valuetext={`${failed ? "Unavailable " : isLoadingFrame ? "Loading " : ""}${formatEtWithZone(currentAsOf)}`}
          onChange={(event) => jump(Number(event.target.value))} />
        <span>{formatEtTime(ticks[0].tick_closed_at)}</span>
        <span>{formatEtTime(ticks[last].tick_closed_at)}</span>
      </div>
    </div>
  );
}

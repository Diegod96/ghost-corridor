"""Precompute replay recordings for the server image or the static demo.

`python -m app.replay_export --out ../web/dist/demo [--fixtures-dir DIR] [--default-recording-id ID]`
`python -m app.replay_export --startup-bundle .cache/replay-startup.json`
"""

import argparse
import hashlib
import json
import logging
from dataclasses import dataclass, replace
from pathlib import Path

from pydantic import BaseModel, ValidationError

from app.config import load_settings
from app.copilot import build_template_brief
from app.db import SCHEMA_TABLES, load_tables_from_parquet, open_connection
from app.detector import compute_frame
from app.gtfs_etl import build_static_payload
from app.schemas import (
    CorridorFrame,
    ManifestTick,
    RecordingManifest,
    RecordingsIndex,
    RecordingSummary,
    StaticPayload,
)
from app.service_alerts import alerts_for_frame

logger = logging.getLogger(__name__)
BACKEND_DIR = Path(__file__).resolve().parents[1]
STARTUP_BUNDLE_PATH = BACKEND_DIR / ".cache" / "replay-startup.json"


@dataclass(frozen=True)
class ReplayRecording:
    manifest: RecordingManifest
    static_payload: StaticPayload
    frames: tuple[CorridorFrame, ...]  # one per manifest tick, in manifest order
    fixture_dir: Path


def find_recording_dirs(fixtures_dir: Path) -> list[Path]:
    if not fixtures_dir.is_dir():
        return []
    return sorted(p for p in fixtures_dir.iterdir() if (p / "manifest.json").is_file())


def load_replay_recordings(
    fixtures_dir: Path,
    *,
    threads: int = 1,
    memory_limit: str = "384MB",
    async_threads: int = 2,
) -> list[ReplayRecording]:
    """Compute every recording's static payload and frames on one throwaway DuckDB."""
    recordings: list[ReplayRecording] = []
    con = open_connection(
        threads=threads, memory_limit=memory_limit, async_threads=async_threads
    )
    try:
        for rec_dir in find_recording_dirs(fixtures_dir):
            manifest = RecordingManifest.model_validate_json(
                (rec_dir / "manifest.json").read_text()
            )
            load_tables_from_parquet(con, rec_dir)
            static_payload = build_static_payload(con)
            frames = tuple(
                compute_frame(con, t.tick_closed_at, recording_id=manifest.recording_id).model_copy(
                    update={"service_alerts": alerts_for_frame(con, t.tick_closed_at)}
                )
                for t in manifest.ticks
            )
            recordings.append(ReplayRecording(manifest, static_payload, frames, rec_dir))
    finally:
        con.close()
    return sorted(recordings, key=lambda r: r.manifest.recording_id)


class ReplayStartupBundle(BaseModel):
    inputs_digest: str
    recordings: tuple[ReplayRecording, ...]


def _replay_inputs_digest(fixtures_dir: Path) -> str:
    """Cover every replay input, including code and locked dependencies."""
    digest = hashlib.sha256()
    fixture_names = ("manifest.json", *(f"{table}.parquet" for table in SCHEMA_TABLES))
    fixture_files = [
        path / name
        for path in find_recording_dirs(fixtures_dir)
        for name in fixture_names
        if (path / name).is_file()
    ]
    backend_files = [BACKEND_DIR / "uv.lock", *sorted((BACKEND_DIR / "app").glob("*.py"))]
    for root, paths in ((BACKEND_DIR, backend_files), (fixtures_dir, fixture_files)):
        for path in paths:
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(b"\0")
            with path.open("rb") as source:
                digest.update(hashlib.file_digest(source, "sha256").digest())
    return digest.hexdigest()


def export_startup_bundle(fixtures_dir: Path, out_path: Path) -> None:
    inputs_digest = _replay_inputs_digest(fixtures_dir)
    recordings = tuple(
        replace(rec, fixture_dir=rec.fixture_dir.relative_to(fixtures_dir))
        for rec in load_replay_recordings(fixtures_dir, threads=1)
    )
    bundle = ReplayStartupBundle(inputs_digest=inputs_digest, recordings=recordings)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(bundle.model_dump_json() + "\n", encoding="utf-8")


def load_startup_bundle(fixtures_dir: Path) -> tuple[ReplayRecording, ...] | None:
    try:
        if not STARTUP_BUNDLE_PATH.is_file():
            return None
        bundle = ReplayStartupBundle.model_validate_json(STARTUP_BUNDLE_PATH.read_bytes())
        if bundle.inputs_digest == _replay_inputs_digest(fixtures_dir):
            return tuple(
                replace(rec, fixture_dir=fixtures_dir / rec.fixture_dir) for rec in bundle.recordings
            )
        logger.warning("replay startup bundle inputs changed; computing replay from fixtures")
    except (OSError, ValidationError) as exc:
        logger.warning(
            "could not load replay startup bundle (%s); computing replay from fixtures",
            type(exc).__name__,
        )
    return None


def resolve_default_recording_id(recording_ids: list[str], preferred: str | None) -> str:
    if preferred and preferred in recording_ids:
        return preferred
    return recording_ids[0] if recording_ids else (preferred or "")


def canonical_json(model: BaseModel) -> str:
    return json.dumps(model.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


def _check_no_colon(*values: str) -> None:
    for v in values:
        if ":" in v:
            raise ValueError(f"exported path or URL contains a colon: {v!r}")


def export_replay_bundle(
    fixtures_dir: Path, out_dir: Path, *, default_recording_id: str | None = None
) -> RecordingsIndex:
    """Write index.json plus per-recording manifest, static, frames and template briefs."""
    recordings = load_replay_recordings(fixtures_dir, threads=1)
    files: dict[str, str] = {}

    for rec in recordings:
        rid = rec.manifest.recording_id
        ticks: list[ManifestTick] = []
        for tick, frame in zip(rec.manifest.ticks, rec.frames, strict=True):
            t = tick.tick_closed_at
            brief_urls: dict[str, str] = {}
            for cid in frame.corridor_ids:
                rel = f"{rid}/briefs/{t}/{cid}.json"
                brief_urls[cid] = f"/demo/{rel}"
                files[rel] = canonical_json(build_template_brief(frame, cid))
            frame_rel = f"{rid}/frames/{t}.json"
            files[frame_rel] = canonical_json(frame)
            ticks.append(
                ManifestTick(
                    tick_closed_at=t,
                    frame_id=frame.frame_id,
                    frame_url=f"/demo/{frame_rel}",
                    brief_urls=brief_urls,
                )
            )
        manifest = rec.manifest.model_copy(
            update={"static_url": f"/demo/{rid}/static.json", "ticks": ticks}
        )
        files[f"{rid}/static.json"] = canonical_json(rec.static_payload)
        files[f"{rid}/manifest.json"] = canonical_json(manifest)
        _check_no_colon(
            manifest.static_url or "",
            *(tk.frame_url or "" for tk in ticks),
            *(u for tk in ticks for u in tk.brief_urls.values()),
        )

    ids = [r.manifest.recording_id for r in recordings]
    index = RecordingsIndex(
        default_recording_id=resolve_default_recording_id(ids, default_recording_id),
        recordings=[
            RecordingSummary(
                recording_id=r.manifest.recording_id,
                label=r.manifest.label,
                manifest_url=f"/demo/{r.manifest.recording_id}/manifest.json",
            )
            for r in recordings
        ],
    )
    files["index.json"] = canonical_json(index)
    _check_no_colon(*files, *(s.manifest_url for s in index.recordings))

    for rel, text in sorted(files.items()):
        path = out_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return index


def main() -> None:
    settings = load_settings()
    parser = argparse.ArgumentParser(description="Export the static replay demo bundle.")
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--out", type=Path, help="static demo output dir, e.g. web/dist/demo")
    output.add_argument("--startup-bundle", type=Path, help="server startup bundle file")
    parser.add_argument("--fixtures-dir", type=Path, default=settings.fixtures_dir)
    parser.add_argument("--default-recording-id", default=settings.default_recording_id)
    args = parser.parse_args()
    if args.startup_bundle is not None:
        export_startup_bundle(args.fixtures_dir, args.startup_bundle)
        return
    index = export_replay_bundle(
        args.fixtures_dir, args.out, default_recording_id=args.default_recording_id
    )
    print(f"exported {len(index.recordings)} recording(s) to {args.out}")


if __name__ == "__main__":
    main()

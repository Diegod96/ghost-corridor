from argparse import Namespace
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.config import DETECTION_CONFIG, Settings
from app.db import load_tables_from_parquet, open_connection
from app.detector import compute_frame
from app.schemas import PollRecord, RecordingManifest
from app.tick import FEED_ORDER
from scripts import record_fixture as recorder
from scripts.eval_forecast import evaluate_fixture_dir

OBSERVED_FIXTURE = recorder.REPO_ROOT / "fixtures" / "observed-phl-2026-12-11-pm"


def _options(**overrides: Any) -> Namespace:
    args = {
        "mode": "live",
        "recording_id": None,
        "out": None,
        "ticks": 60,
        "interval": 60,
        "pre_roll_minutes": 30,
    }
    return Namespace(**(args | overrides))


def test_recording_defaults_protect_the_schedule_seeded_demo():
    rec_id, out = recorder._recording_destination(_options())
    assert rec_id.startswith("observed-phl-")
    assert out == recorder.REPO_ROOT / "tmp" / rec_id
    assert recorder._recording_destination(_options(mode="seed-rush-hour")) == (
        "rush-hour-phl",
        recorder.REPO_ROOT / "fixtures" / "rush-hour-phl",
    )
    with pytest.raises(SystemExit, match="distinct recording ID"):
        recorder._recording_destination(_options(recording_id="rush-hour-phl"))
    with pytest.raises(SystemExit, match="distinct recording ID"):
        recorder._recording_destination(_options(out=Path("fixtures/rush-hour-phl")))
    with pytest.raises(SystemExit, match="allow a tick after warmup"):
        recorder._recording_destination(_options(interval=20))


def test_selectable_ticks_use_elapsed_time_instead_of_poll_count():
    assert recorder._selectable_ticks([100, 159, 218, 280, 339], 2) == [280, 339]
    with pytest.raises(SystemExit, match="warmup elapsed"):
        recorder._selectable_ticks([100, 159, 218], 2)
    with pytest.raises(SystemExit, match="timestamps must increase"):
        recorder._selectable_ticks([100, 162, 162], 1)


def _polls() -> list[PollRecord]:
    return [
        PollRecord(
            poll_id=f"{ts}:{feed}",
            tick_id=str(ts),
            feed=feed,
            started_at=ts - 1,
            completed_at=ts,
            header_ts=ts - 5,
            max_entity_ts=ts - 2,
            http_status=200,
            ok=True,
            entity_count=42,
        )
        for ts in (500, 560, 620)
        for feed in FEED_ORDER
    ]


def test_live_metadata_records_provenance_and_counts_stale_polls():
    stale = ("station_status", 620)
    polls = [
        p.model_copy(update={"header_ts": 100}) if (p.feed, p.completed_at) == stale else p
        for p in _polls()
    ]
    settings = Settings()
    label, notes = recorder._live_manifest_text([500, 560, 620], polls, 60, settings)
    assert label == "Philadelphia 1969-12-31 19:08 EST (Observed)"
    assert settings.septa_vehicles_url in notes
    assert settings.septa_trip_updates_url in notes
    assert "through 1969-12-31T19:10:20-05:00 (warmup included)" in notes
    assert "vehicles decoded 3/3 polls, 3 fresh and nonempty, 3 distinct source timestamps" in notes
    assert "station_status decoded 3/3 polls, 2 fresh and nonempty, 2 distinct source timestamps" in notes


@pytest.mark.parametrize(
    ("feed", "update"),
    [
        ("vehicles", {"header_ts": 100}),
        ("trip_updates", {"header_ts": 620}),
        ("trip_updates", {"entity_count": 0}),
        ("station_status", {"max_entity_ts": 498}),
    ],
)
def test_live_quality_rejects_a_feed_without_progressing_fresh_observations(
    feed: str, update: dict[str, int]
):
    polls = [p.model_copy(update=update) if p.feed == feed else p for p in _polls()]
    with pytest.raises(SystemExit, match=f"{feed}: need at least two distinct fresh observations"):
        recorder._live_quality(polls)


def test_oversize_live_capture_is_kept_outside_the_replay_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(recorder, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        recorder, "DETECTION_CONFIG", replace(recorder.DETECTION_CONFIG, fixture_max_bytes=1)
    )
    staging = tmp_path / "fixtures" / ".observed.staging"
    staging.mkdir(parents=True)
    (staging / "manifest.json").write_text("{}")
    (staging / "ticks.parquet").write_bytes(b"observed")

    with pytest.raises(SystemExit, match="Unpublished capture saved"):
        recorder._check_size(staging, "observed", live=True)

    assert not list((tmp_path / "fixtures").iterdir())
    [saved] = list((tmp_path / "tmp").glob("oversize-*/observed"))
    assert (saved / "ticks.parquet").read_bytes() == b"observed"


def test_observed_fixture_preserves_capture_window_and_poll_provenance():
    manifest = RecordingManifest.model_validate_json((OBSERVED_FIXTURE / "manifest.json").read_text())
    assert manifest.recording_id == OBSERVED_FIXTURE.name
    assert "(Observed)" in manifest.label
    assert datetime.fromtimestamp(manifest.pre_roll_start_as_of, recorder.TZ).date() == date(
        2026, 12, 11
    )
    size = sum(path.stat().st_size for path in OBSERVED_FIXTURE.rglob("*") if path.is_file())
    assert size < DETECTION_CONFIG.fixture_max_bytes

    with closing(open_connection()) as con:
        counts = load_tables_from_parquet(con, OBSERVED_FIXTURE)
        assert counts["ticks"] == manifest.tick_count == 60
        assert counts["polls"] == len(FEED_ORDER) * counts["ticks"]
        cursor = con.execute("SELECT * FROM polls ORDER BY started_at, poll_id")
        columns = [col[0] for col in cursor.description]
        polls = [
            PollRecord.model_validate(dict(zip(columns, values, strict=True)))
            for values in cursor.fetchall()
        ]
        tick_ts = [ts for (ts,) in con.execute("SELECT tick_closed_at FROM ticks ORDER BY 1").fetchall()]

    assert tick_ts[0] == manifest.pre_roll_start_as_of
    assert tick_ts[-1] == manifest.last_selectable_as_of
    assert 58 * 60 <= tick_ts[-1] - tick_ts[0] <= 60 * 60
    selectable = recorder._selectable_ticks(tick_ts, 30)
    assert selectable[0] == manifest.first_selectable_as_of
    assert len(selectable) == manifest.selectable_tick_count
    assert selectable == [tick.tick_closed_at for tick in manifest.ticks]
    assert recorder._live_quality(polls) in manifest.notes


def test_forecast_evaluator_recognizes_the_observed_recording():
    report = evaluate_fixture_dir(OBSERVED_FIXTURE)
    assert report.source == "observed"
    assert list(report.days) == ["2026-12-11"]
    assert report.bikes.forecast_samples > 0 and report.docks.forecast_samples > 0


def test_observed_detector_evidence_at_the_first_selectable_tick():
    manifest = RecordingManifest.model_validate_json((OBSERVED_FIXTURE / "manifest.json").read_text())
    with closing(open_connection()) as con:
        load_tables_from_parquet(con, OBSERVED_FIXTURE)
        frame = compute_frame(
            con, manifest.first_selectable_as_of, recording_id=manifest.recording_id
        )

    assert frame.frame_id == manifest.ticks[0].frame_id
    assert frame.core_ready and frame.linkage_ready
    assert frame.gate_status["static_match_rate"] == "1.0000"
    assert {feed: health.status for feed, health in frame.feed_health.items()} == dict.fromkeys(
        FEED_ORDER, "healthy"
    )
    assert Counter(record.kind for record in frame.evidence) == {
        "bunching": 4,
        "canceled": 62,
        "coincident_pressure": 4,
        "dock_overflow": 3,
        "dock_starvation": 5,
        "late": 7,
        "late_block_start": 6,
        "prediction_available_gps_missing": 2,
        "stalled": 2,
        "suspected_ghost": 30,
    }

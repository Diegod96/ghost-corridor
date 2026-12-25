"""Expensive full replays of the shipped recordings, shared read-only across test modules."""

import multiprocessing
from collections.abc import Iterator, Mapping
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

import pytest
from fastapi.testclient import TestClient
from pydantic_ai import models

from app import replay_export
from app.config import Settings
from app.db import load_tables_from_parquet, open_connection
from app.detector import compute_frame
from app.main import create_app
from app.schemas import CorridorFrame, RecordingManifest, RecordingsIndex

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"
RUSH_HOUR = FIXTURES_DIR / "rush-hour-phl"

# `make verify` runs pytest-xdist; keep these fixtures' users on one worker so each replays once.
FULL_REPLAY_FIXTURES = {"rush_hour_frames", "replay_builds"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if FULL_REPLAY_FIXTURES.intersection(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.xdist_group("full-replay"))


@pytest.fixture(scope="session")
def rush_hour_frames() -> Mapping[int, CorridorFrame]:
    """Detector output computed directly, independent of the exporter and the server."""
    manifest = RecordingManifest.model_validate_json((RUSH_HOUR / "manifest.json").read_text())
    con = open_connection(threads=1)
    try:
        load_tables_from_parquet(con, RUSH_HOUR)
        return MappingProxyType(
            {
                t.tick_closed_at: compute_frame(
                    con, t.tick_closed_at, recording_id=manifest.recording_id
                )
                for t in manifest.ticks
            }
        )
    finally:
        con.close()


class ReplayBuilds(NamedTuple):
    export_dir: Path
    export: Future[RecordingsIndex]
    startup_path: Path
    startup: Future[None]


@pytest.fixture(scope="session")
def replay_builds(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ReplayBuilds]:
    """Static export and server bundle, each replaying both recordings in its own process."""
    export_dir = tmp_path_factory.mktemp("export") / "demo"
    startup_path = tmp_path_factory.mktemp("startup") / "replay.json"
    spawn = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=2, mp_context=spawn) as pool:
        yield ReplayBuilds(
            export_dir,
            pool.submit(
                replay_export.export_replay_bundle,
                FIXTURES_DIR,
                export_dir,
                default_recording_id=RUSH_HOUR.name,
            ),
            startup_path,
            pool.submit(replay_export.export_startup_bundle, FIXTURES_DIR, startup_path),
        )


@pytest.fixture(scope="session")
def exported(replay_builds: ReplayBuilds) -> tuple[Path, RecordingsIndex]:
    return replay_builds.export_dir, replay_builds.export.result()


@pytest.fixture(scope="session")
def real_replay_client(replay_builds: ReplayBuilds) -> Iterator[TestClient]:
    """The replay server on both recordings, booted from its own freshly computed bundle."""
    replay_builds.startup.result()
    app = create_app(Settings(mode="replay", fixtures_dir=FIXTURES_DIR))
    with ExitStack() as stack:
        # Patch these globals only while the server starts, so later tests see the originals.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(models, "ALLOW_MODEL_REQUESTS", models.ALLOW_MODEL_REQUESTS)
            mp.setattr(replay_export, "STARTUP_BUNDLE_PATH", replay_builds.startup_path)
            mp.setattr(
                replay_export,
                "open_connection",
                lambda **_: pytest.fail("the server replayed instead of loading its bundle"),
            )
            client = stack.enter_context(TestClient(app))
        yield client

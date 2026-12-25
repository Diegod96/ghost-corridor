"""Offline tests for the post-deploy check of the public static demo."""

import json
from pathlib import Path

import httpx
import pytest

from scripts.check_demo_deploy import check_deploy

INDEX = "/demo/index.json"
SEEDED = "/demo/seeded/manifest.json"
OBSERVED = "/demo/observed/manifest.json"
SEEDED_ENTRY = {"recording_id": "seeded", "manifest_url": SEEDED}
OBSERVED_ENTRY = {"recording_id": "observed", "manifest_url": OBSERVED}
BUILD = {
    INDEX: {"recordings": [OBSERVED_ENTRY, SEEDED_ENTRY]},
    SEEDED: {"recording_id": "seeded", "ticks": [1, 2]},
    OBSERVED: {"recording_id": "observed", "ticks": [3, 4]},
}
MISSING_RECORDING = {INDEX: {"recordings": [SEEDED_ENTRY]}, SEEDED: BUILD[SEEDED]}
STALE_MANIFEST = {**BUILD, SEEDED: {"recording_id": "seeded", "ticks": [1]}}


@pytest.fixture
def build_dir(tmp_path: Path) -> Path:
    for url, payload in BUILD.items():
        path = tmp_path / url.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload))
    return tmp_path


def run_check(build_dir: Path, *served: dict) -> tuple[bool, int]:
    """Serve one snapshot per attempt, repeating the last one. Returns the result and attempts."""
    index_requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index_requests
        path = request.url.path
        index_requests += path == INDEX
        site = served[min(index_requests, len(served)) - 1]
        return httpx.Response(200, json=site[path]) if path in site else httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, base_url="https://demo.test") as client:
        return check_deploy(client, build_dir, attempts=3, delay=0), index_requests


def test_matching_demo_passes_on_first_attempt(build_dir: Path) -> None:
    assert run_check(build_dir, BUILD) == (True, 1)


def test_missing_recording_fails_after_bounded_retries(
    build_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_check(build_dir, MISSING_RECORDING) == (False, 3)
    err = capsys.readouterr().err
    assert f"{INDEX}: does not match the build" in err
    assert f"{OBSERVED}: HTTP 404" in err


def test_stale_manifest_fails(build_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_check(build_dir, STALE_MANIFEST) == (False, 3)
    err = capsys.readouterr().err
    assert f"{SEEDED}: does not match the build" in err
    assert INDEX not in err


def test_retry_passes_once_the_new_deploy_is_served(build_dir: Path) -> None:
    assert run_check(build_dir, MISSING_RECORDING, BUILD) == (True, 2)


def test_empty_build_is_rejected(build_dir: Path) -> None:
    empty = {INDEX: {"recordings": []}}
    (build_dir / INDEX.lstrip("/")).write_text(json.dumps(empty[INDEX]))
    with pytest.raises(ValueError, match="no recordings"):
        run_check(build_dir, empty)

"""Check that the public static demo serves the recordings in a local demo build. Read-only.

Usage: uv run --directory backend python scripts/check_demo_deploy.py [--build-dir DIR] [--url URL]
"""

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

DEMO_URL = "https://ghost-corridor-demo.clutch-court.workers.dev"
BUILD_DIR = Path(__file__).resolve().parents[2] / "web" / "dist"


def find_mismatches(client: httpx.Client, build_dir: Path) -> list[str]:
    """Compare the public index and every manifest in the build with the local files."""
    index_url = "/demo/index.json"
    index = json.loads((build_dir / index_url.lstrip("/")).read_text())
    problems: list[str] = []
    for url in (index_url, *(r["manifest_url"] for r in index["recordings"])):
        expected = json.loads((build_dir / url.lstrip("/")).read_text())
        try:
            actual = client.get(url).raise_for_status().json()
        except httpx.HTTPStatusError as exc:
            problems.append(f"{url}: HTTP {exc.response.status_code}")
        except (httpx.HTTPError, ValueError) as exc:
            problems.append(f"{url}: {type(exc).__name__}")
        else:
            if actual != expected:
                problems.append(f"{url}: does not match the build")
    return problems


def check_deploy(client: httpx.Client, build_dir: Path, *, attempts: int, delay: float) -> bool:
    for attempt in range(1, attempts + 1):
        problems = find_mismatches(client, build_dir)
        if not problems:
            print("Public demo matches the build.")
            return True
        print(f"Attempt {attempt}/{attempts}:", *problems, sep="\n  ", file=sys.stderr)
        if attempt < attempts:
            time.sleep(delay)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, default=BUILD_DIR, help="built web/dist")
    parser.add_argument("--url", default=DEMO_URL)
    args = parser.parse_args()
    with httpx.Client(base_url=args.url, timeout=10) as client:
        return 0 if check_deploy(client, args.build_dir, attempts=6, delay=10) else 1


if __name__ == "__main__":
    sys.exit(main())

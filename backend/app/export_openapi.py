"""Print the OpenAPI schema offline: `python -m app.export_openapi [--out PATH]`."""

import argparse
import json
from pathlib import Path

from app.main import app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="write to this file instead of stdout")
    args = parser.parse_args()
    text = json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()

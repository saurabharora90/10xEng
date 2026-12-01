"""Generate build identity before packaging so tested and published bytes match."""

import argparse
import json
import re
from pathlib import Path

from scripts import release_version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.version != "development":
        release_version.version(args.version)
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", args.commit):
        parser.error("Provide the full Git commit")
    args.output.write_text(json.dumps({"version": args.version, "commit": args.commit}) + "\n")


if __name__ == "__main__":
    main()

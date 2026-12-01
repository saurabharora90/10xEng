"""Choose a release version from an explicit tag or published stable releases."""

import argparse
import json
import re
import sys

TAG = re.compile(
    r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?"
)


def version(tag):
    """Validate a Docker-compatible release tag; return its numeric version."""
    match = TAG.fullmatch(tag)
    if not match or len(tag) > 128:
        raise ValueError("Use vMAJOR.MINOR.PATCH, optionally followed by a prerelease suffix")
    return tuple(int(match[i]) for i in (1, 2, 3))


def next_tag(releases, bump):
    """Bump the highest published stable version; start at v0.1.0."""
    versions = []
    for release in releases:
        tag = release["tagName"]
        match = TAG.fullmatch(tag)
        if match and not match[4]:
            versions.append(version(tag))
    if not versions:
        return "v0.1.0"
    values = list(max(versions))
    index = ("major", "minor", "patch").index(bump)
    values[index] += 1
    values[index + 1 :] = [0] * (2 - index)
    return "v" + ".".join(str(value) for value in values)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--tag")
    choice.add_argument("--bump", choices=("patch", "minor", "major"))
    args = parser.parse_args()
    if args.tag:
        version(args.tag)
        print(args.tag)
    else:
        print(next_tag(json.load(sys.stdin), args.bump))


if __name__ == "__main__":
    main()

"""Release identity embedded in coordinator images and installed worker archives."""

import json
import re
from pathlib import Path

VERSION_PATTERN = r"[A-Za-z0-9][A-Za-z0-9.+-]{0,127}"
COMMIT_PATTERN = r"(?:[a-f0-9]{40}|[a-f0-9]{64})?"


def validate(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "commit"}
        or not isinstance(value["version"], str)
        or not re.fullmatch(VERSION_PATTERN, value["version"])
        or not isinstance(value["commit"], str)
        or not re.fullmatch(COMMIT_PATTERN, value["commit"])
    ):
        raise ValueError("Invalid embedded build identity")
    return value


def current(path=None):
    """Older installations have no metadata; never invent a release version for them."""
    path = path or Path(__file__).with_name("build-info.json")
    try:
        return validate(json.loads(path.read_text()))
    except FileNotFoundError:
        return {"version": "unknown", "commit": ""}

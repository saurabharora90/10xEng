"""Distribution versions come from Git tags and published releases."""

import pytest

from scripts import release_version


@pytest.mark.parametrize(
    ("bump", "expected"), [("patch", "v1.4.10"), ("minor", "v1.5.0"), ("major", "v2.0.0")]
)
def test_next_version_uses_numeric_order_and_ignores_prereleases(bump, expected):
    releases = [{"tagName": tag} for tag in ("v1.4.9", "v1.4.2", "v2.0.0-rc.1", "old-name")]
    assert release_version.next_tag(releases, bump) == expected


@pytest.mark.parametrize("bump", ["patch", "minor", "major"])
def test_first_release(bump):
    assert release_version.next_tag([], bump) == "v0.1.0"


@pytest.mark.parametrize("tag", ["v0.1.0", "v2.3.4-rc.1", "v1.0.0-beta-2"])
def test_explicit_release_tags(tag):
    assert release_version.version(tag) == tuple(
        int(part) for part in tag[1:].split("-")[0].split(".")
    )


@pytest.mark.parametrize(
    "tag",
    [
        "main",
        "1.2.3",
        "v01.2.3",
        "v1.2",
        "v1.2.3+build",
        "v1.2.3;id",
        "v1.2.3-",
        "v1.2.3-" + "x" * 128,
    ],
)
def test_invalid_versions_are_rejected(tag):
    with pytest.raises(ValueError):
        release_version.version(tag)

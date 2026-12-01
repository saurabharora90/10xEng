"""Exercise publication ordering and failure boundaries without external writes."""

import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40
IMAGE_ID = "sha256:" + "b" * 64
IMAGE_DIGEST = "ghcr.io/example/10xeng@sha256:" + "c" * 64


@pytest.fixture
def publication(tmp_path):
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    for name in ("publish-release.sh", "release_version.py", "resolve-release.sh"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    output = project / "dist"
    output.mkdir()
    (output / "build-info.json").write_text(json.dumps({"version": "v0.2.0", "commit": COMMIT}))
    (output / "coordinator-image-id.txt").write_text(IMAGE_ID + "\n")
    (output / "coordinator-image.tar.gz").write_bytes(gzip.compress(b"synthetic image"))
    for name in ("worker", "setup"):
        (output / f"10xeng-{name}.tar.gz").write_bytes(b"synthetic archive")
    commands = tmp_path / "commands"
    commands.mkdir()
    stub = (
        f"#!{sys.executable}\n"
        + """import json,os,pathlib,subprocess,sys
name=pathlib.Path(sys.argv[0]).name
args=sys.argv[1:]
with open(os.environ["CALLS"],"a") as log:
 log.write(json.dumps([name,*args])+"\\n")
if os.environ.get("FAIL_COMMAND")==" ".join([name,*args[:2]]):
 raise SystemExit(1)
if name=="uv":
 raise SystemExit(subprocess.run([sys.executable,*args[3:]]).returncode)
elif name=="git":
 if args[0]=="rev-parse": print(os.environ["GITHUB_SHA"])
elif name=="gh":
 if args[:2]==["release","list"]: print('[{"tagName":"v0.1.2"}]')
elif name=="docker":
 if args[:2]==["image","load"] or args[0]=="login": sys.stdin.buffer.read()
 if args[:2]==["image","inspect"]:
  print(os.environ["IMAGE_ID"] if args[2]=="tenxeng:ci" else os.environ["IMAGE_DIGEST"])
"""
    )
    for name in ("uv", "git", "gh", "docker"):
        executable = commands / name
        executable.write_text(stub)
        executable.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    environment = dict(
        os.environ,
        PATH=str(commands) + os.pathsep + os.environ["PATH"],
        CALLS=str(calls),
        GITHUB_REPOSITORY="Example/10xEng",
        GITHUB_SHA=COMMIT,
        GH_TOKEN="synthetic-test-only",
        RELEASE_EVENT="push",
        RELEASE_REF="refs/tags/v0.2.0",
        RELEASE_BUMP="patch",
        RELEASE_VERSION="v0.2.0",
        IMAGE_ID=IMAGE_ID,
        IMAGE_DIGEST=IMAGE_DIGEST,
    )

    def run(resolve=False, **changes):
        if "RELEASE_VERSION" in changes:
            metadata = json.loads((output / "build-info.json").read_text())
            metadata["version"] = changes["RELEASE_VERSION"]
            (output / "build-info.json").write_text(json.dumps(metadata))
        result = subprocess.run(
            [
                "bash",
                str(scripts / ("resolve-release.sh" if resolve else "publish-release.sh")),
                str(output),
            ],
            env=environment | changes,
            capture_output=True,
            text=True,
            timeout=30,
        )
        recorded = (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )
        return result, recorded

    return output, run


@pytest.mark.parametrize("manual", [False, True])
def test_publish_uses_tested_image_and_publishes_only_after_all_uploads(publication, manual):
    output, run = publication
    changes = (
        {
            "RELEASE_EVENT": "workflow_dispatch",
            "RELEASE_REF": "refs/heads/main",
            "RELEASE_VERSION": "v0.1.3",
        }
        if manual
        else {}
    )
    result, calls = run(**changes)
    assert result.returncode == 0, result.stderr
    tag = "v0.1.3" if manual else "v0.2.0"
    metadata = json.loads((output / "release.json").read_text())
    assert metadata["version"] == tag and metadata["commit"] == COMMIT
    assert metadata["coordinator_image"] == IMAGE_DIGEST
    release_calls = [call for call in calls if call[0] == "gh"]
    create = next(call for call in release_calls if call[1:3] == ["release", "create"])
    assert "--draft" in create
    assert ("--verify-tag" in create) != manual
    assert release_calls[-1][1:3] == ["release", "edit"]
    assert "--draft=false" in release_calls[-1]
    assert release_calls[-2][1:3] == ["release", "upload"]
    assert not any(call[1:3] == ["image", "build"] for call in calls)
    assert (output / f"10xeng-worker-{tag}.tar.gz").exists()
    assert create[create.index("--notes") + 1] == ""
    assert "--notes-file" not in create and "--generate-notes" not in create
    assert not (output / "SHA256SUMS").exists()
    assert not any("SHA256SUMS" in argument for call in release_calls for argument in call)


@pytest.mark.parametrize("failure", ["gh release create", "docker image push", "gh release upload"])
def test_partial_publication_never_publishes_the_release(publication, failure):
    _output, run = publication
    result, calls = run(FAIL_COMMAND=failure)
    assert result.returncode != 0
    assert not any(call[:3] == ["gh", "release", "edit"] for call in calls)


def test_mismatched_artifact_commit_prevents_external_publication(publication):
    output, run = publication
    (output / "build-info.json").write_text(
        json.dumps({"version": "v0.2.0", "commit": "different"})
    )
    result, calls = run()
    assert result.returncode != 0
    assert not any(call[0] in ("gh", "docker") for call in calls)


def test_prerelease_does_not_become_latest(publication):
    _output, run = publication
    result, calls = run(RELEASE_REF="refs/tags/v0.2.0-rc.1", RELEASE_VERSION="v0.2.0-rc.1")
    assert result.returncode == 0, result.stderr
    create = next(call for call in calls if call[:3] == ["gh", "release", "create"])
    assert "--prerelease" in create and "--latest=false" in create


def test_manual_release_from_another_branch_is_rejected(publication):
    _output, run = publication
    result, calls = run(RELEASE_EVENT="workflow_dispatch", RELEASE_REF="refs/heads/feature")
    assert result.returncode != 0
    assert not any(call[0] in ("gh", "docker") for call in calls)


@pytest.mark.parametrize("manual,expected", [(False, "v0.2.0"), (True, "v0.1.3")])
def test_resolve_version_before_build(publication, manual, expected):
    _output, run = publication
    changes = (
        {"RELEASE_EVENT": "workflow_dispatch", "RELEASE_REF": "refs/heads/main"} if manual else {}
    )
    result, calls = run(resolve=True, **changes)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected
    assert not any(call[0] == "docker" or call[:3] == ["gh", "release", "create"] for call in calls)


def test_artifact_version_mismatch_prevents_publication(publication):
    output, run = publication
    (output / "build-info.json").write_text(json.dumps({"version": "v0.1.0", "commit": COMMIT}))
    result, calls = run()
    assert result.returncode != 0
    assert not any(call[0] in ("gh", "docker") for call in calls)

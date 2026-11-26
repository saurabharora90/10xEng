"""Repository configuration drives credential scope and draft identity checks."""

import dataclasses
import json
import os
import tarfile
from types import SimpleNamespace

import pytest
import render_support

from mobile_dev import bootstrap, github_app, github_repository, repository_config


def alternate():
    return repository_config.RepositoryConfig(
        "example-team/mobile.app",
        "release/next",
        "mobile-builder[bot]",
        "Mobile Builder",
        "builder@example.com",
    )


def test_checkout_path_uses_configured_owner_and_repository(tmp_path):
    config = alternate()
    assert config.checkout_path(tmp_path) == tmp_path / "example-team/mobile.app"
    assert repository_config.load().checkout_path(tmp_path) == tmp_path / "example/mobile-app"


def test_runtime_config_override_and_explicit_path_precedence(tmp_path, monkeypatch):
    path = tmp_path / "deployment.json"
    config = alternate()
    path.write_text(json.dumps(dataclasses.asdict(config)))
    monkeypatch.setenv("MOBILE_DEV_REPOSITORY_CONFIG", str(path))
    assert repository_config.load() == config
    default = bootstrap.SOURCE / "repository-config.json"
    assert repository_config.load(default).repository == "example/mobile-app"
    path.unlink()
    with pytest.raises(RuntimeError, match="valid repository-config.json"):
        repository_config.load()


def test_worker_archive_embeds_explicit_deployment_config(tmp_path):
    path = tmp_path / "deployment.json"
    config = alternate()
    path.write_text(json.dumps(dataclasses.asdict(config)))
    archive = tmp_path / "worker.tar.gz"
    original = (bootstrap.SOURCE / "repository-config.json").read_bytes()
    bootstrap.make_package(bootstrap.SOURCE, archive, repository=path)
    with tarfile.open(archive) as bundle:
        assert bundle.getnames().count("repository-config.json") == 1
        embedded = bundle.extractfile("repository-config.json")
        assert embedded is not None
        assert json.loads(embedded.read()) == dataclasses.asdict(config)
    assert (bootstrap.SOURCE / "repository-config.json").read_bytes() == original


@pytest.mark.parametrize(
    "update",
    [
        {"repository": "https://github.com/example/repo"},
        {"repository": "example/repo?token=x"},
        {"repository": "example/repo/other"},
        {"base_branch": "--upload-pack=bad"},
        {"base_branch": "release/../main"},
        {"base_branch": "release/.hidden"},
        {"base_branch": "release//next"},
        {"base_branch": "release/next.lock"},
        {"base_branch": "main\nother"},
        {"bot_login": "someone\nelse"},
        {"commit_name": "name\nuser.email=other"},
        {"commit_email": "email\nother@example.com"},
        {"base_branch": None},
        {"unknown": "setting"},
    ],
)
def test_invalid_deployment_file_is_rejected_without_echoing_values(tmp_path, update):
    path = tmp_path / "repository-config.json"
    path.write_text(json.dumps(dataclasses.asdict(alternate()) | update))
    with pytest.raises(RuntimeError, match="valid repository-config.json") as error:
        repository_config.load(path)
    assert "token=x" not in str(error.value)


def test_configuration_file_controls_bootstrap_base_and_release_identity(tmp_path, monkeypatch):
    config = alternate()
    path = tmp_path / "repository-config.json"
    path.write_text(json.dumps(dataclasses.asdict(config)))
    assert repository_config.load(path) == config
    monkeypatch.setattr(repository_config, "load", lambda: config)
    profile_path = tmp_path / "profile.json"
    values = dict(
        worker="mac-1",
        server="https://coordinator.example",
        developer_dir="/Applications/Xcode.app/Contents/Developer",
        xcode_version="26.6",
        runtime="com.apple.CoreSimulator.SimRuntime.iOS-26-5",
        simulator_version="26.5",
        worker_token_file=os.environ["MOBILE_DEV_WORKER_TOKEN_FILE"],
        render_admission=render_support.settings(),
    )
    profile_path.write_text(json.dumps(values))
    assert bootstrap.load_profile(profile_path, tmp_path)["source_ref"] == "origin/release/next"
    profile_path.write_text(json.dumps(values | {"source_ref": "origin/main"}))
    with pytest.raises(RuntimeError, match="configured repository base"):
        bootstrap.load_profile(profile_path, tmp_path)
    # The actual package input participates in release identity, not just the profile.
    copied = tmp_path / "package"
    copied.mkdir()
    monkeypatch.setattr(bootstrap, "PACKAGE_PATHS", ("repository-config.json",))
    (copied / "repository-config.json").write_text(json.dumps(dataclasses.asdict(config)))
    one = bootstrap.release_id(copied, values)
    (copied / "repository-config.json").write_text(
        json.dumps(dataclasses.asdict(dataclasses.replace(config, base_branch="stable")))
    )
    assert one != bootstrap.release_id(copied, values)


def test_alternate_repository_draft_and_token_scope(tmp_path):
    config = alternate()
    session = "a" * 32
    branch = "codex/mobile-dev/" + session
    pr = dict(
        number=1,
        html_url=f"https://github.com/{config.repository}/pull/1",
        head={"ref": branch, "repo": {"full_name": config.repository}},
        base={"ref": config.base_branch, "repo": {"full_name": config.repository}},
        user={"login": config.bot_login},
        draft=True,
        state="open",
    )
    requested = []

    def call(operation, **parameters):
        requested.append((operation, parameters))
        assert parameters["config"]["repo"] == "mobile.app"
        assert parameters["config"]["owner"] == "example-team"
        assert parameters["config"]["baseBranch"] == "release/next"
        if operation == "github.read_token":
            return {"token": "ghs_alternate", "expiresAt": "expiry"}
        assert operation == "github.branch_pull_requests"
        assert parameters["branch"] == branch
        return [pr]

    app = github_app.GitHubApp(
        github_app.Credentials("1", "2", tmp_path / "unused-key"),
        None,
        SimpleNamespace(call=call),
        config=config,
    )
    assert app.read_token().payload()["repository"] == config.repository
    assert app.pull_request(session, branch=branch) == {
        key: pr[key] for key in ("number", "html_url", "state", "draft")
    }
    for change in (
        {"user": {"login": "10xEng[bot]"}},
        {"base": {"ref": "main", "repo": {"full_name": config.repository}}},
        {"html_url": "https://github.com/example-team/mobileXapp/pull/1"},
    ):
        with pytest.raises(github_repository.GitHubAppError, match="does not match"):
            app.validate_pr(pr | change, branch)
    assert [op for op, _ in requested] == ["github.read_token", "github.branch_pull_requests"]

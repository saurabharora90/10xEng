"""Source bootstrap uses short-lived credentials without saving or leaking them."""

import datetime
import subprocess
from pathlib import Path

import device_test_support
import httpx
import pytest

from mobile_dev import git_access, repository_config


@pytest.fixture(autouse=True)
def process_fence(monkeypatch):
    monkeypatch.setenv("MOBILE_DEV_WORKER_RUN", "b" * 32)
    monkeypatch.setenv("MOBILE_DEV_WORKER_EPOCH", "1")


def credential_transport():
    def respond(request):
        assert request.url == "https://coordinator.test/worker/github-token"
        assert request.headers["Authorization"] == "Bearer " + device_test_support.token()
        return httpx.Response(
            200,
            json={
                "token": "ghs_example.a-b.c",
                "expires_at": (
                    datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
                ).isoformat(),
                "repository": repository_config.load().repository,
            },
        )

    return httpx.MockTransport(respond)


def test_clone_fetch_and_exact_host_askpass(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    calls = []
    real_run = subprocess.run
    monkeypatch.setenv("GIT_TRACE_CURL", "1")
    monkeypatch.setenv("MOBILE_DEV_UI_TOKEN", "not-for-git")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "not-for-git")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-for-git")

    def run(argv, **kwargs):
        calls.append(argv)
        assert "ghs_example" not in repr(argv)
        env = kwargs["env"]
        assert "GIT_TRACE_CURL" not in env and "MOBILE_DEV_UI_TOKEN" not in env
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env
        helper = env["GIT_ASKPASS"]
        assert Path(env["HOME"]) == Path(helper).parent
        for prompt, expected in [
            ("Username for 'https://github.com': ", "x-access-token"),
            ("Password for 'https://x-access-token@github.com': ", env["MOBILE_DEV_GIT_TOKEN"]),
        ]:
            result = real_run([helper, prompt], env=env, capture_output=True, text=True)
            assert result.returncode == 0 and result.stdout.strip() == expected
        refused = real_run(
            [helper, "Password for 'https://evil.test': "], env=env, capture_output=True
        )
        assert refused.returncode == 1 and not refused.stdout
        assert Path(helper).stat().st_mode & 0o777 == 0o700
        if "clone" in argv:
            (Path(argv[-1]) / ".git/objects").mkdir(parents=True)
        stdout = ""
        if "get-url" in argv:
            stdout = repository_config.load().remote
        elif "--show-object-format" in argv:
            stdout = "sha1"
        elif "--git-common-dir" in argv:
            stdout = str(repo / ".git")
        elif "--verify" in argv:
            stdout = "a" * 40
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert git_access.sync_repository(
        repo, "https://coordinator.test", transport=credential_transport()
    )["ready"]
    (repo / "unfinished.txt").write_text("keep edits")
    git_access.sync_repository(repo, "https://coordinator.test", transport=credential_transport())
    assert (repo / "unfinished.txt").read_text() == "keep edits"
    assert any(call[-1] == "+refs/heads/main:refs/remotes/origin/main" for call in calls)
    assert calls[-1][-2:] == ["refs/remotes/origin/main", "a" * 40]
    assert not list(tmp_path.glob(".mobile-dev-clone-*"))


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.test",
        "https://user:pass@remote.test",
        "https://remote.test/path",
        "https://remote.test?token=secret",
        "https://remote.test/#fragment",
    ],
)
def test_refuses_unsafe_coordinator_urls(url):
    with pytest.raises(git_access.GitAccessError):
        git_access.validate_server(url)


def test_preserves_existing_directory_and_cleans_failed_clone(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "important.txt").write_text("keep")
    with pytest.raises(git_access.GitAccessError, match="not a standalone Git clone"):
        git_access.sync_repository(
            repo, "https://coordinator.test", transport=credential_transport()
        )
    assert (repo / "important.txt").read_text() == "keep"

    def fail(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "secret token in upstream output")

    monkeypatch.setattr(subprocess, "run", fail)
    destination = tmp_path / "new"
    with pytest.raises(git_access.GitAccessError) as error:
        git_access.sync_repository(
            destination,
            "https://coordinator.test",
            transport=credential_transport(),
        )
    assert "secret" not in str(error.value)
    assert not destination.exists() and not list(tmp_path.glob(".mobile-dev-clone-*"))


def test_existing_origin_must_match(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "https://evil.test/repo", ""),
    )
    with pytest.raises(git_access.GitAccessError, match="origin does not match"):
        git_access.sync_repository(
            repo, "https://coordinator.test", transport=credential_transport()
        )


def fixture_git(*args):
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *map(str, args)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize("full_history", [False, True])
@pytest.mark.parametrize("alternate_repository", [False, True])
def test_isolated_fetch_preserves_shallow_history_and_worktree_edits(
    tmp_path, monkeypatch, full_history, alternate_repository
):
    config = repository_config.load()
    if alternate_repository:
        config = repository_config.RepositoryConfig(
            "example-team/mobile.app",
            "release/next",
            "mobile-builder[bot]",
            "Mobile Builder",
            "builder@example.com",
        )
        monkeypatch.setattr(repository_config, "load", lambda: config)

    seed, remote, repo, worktree = [
        tmp_path / name for name in ("seed", "remote.git", "clone", "session")
    ]
    fixture_git("init", "-q", "-b", config.base_branch, seed)
    for name in ("older", "base"):
        (seed / "file.txt").write_text(name)
        fixture_git("-C", seed, "add", "file.txt")
        fixture_git(
            "-C",
            seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "commit",
            "-qm",
            name,
        )
    base = fixture_git("-C", seed, "rev-parse", "HEAD")
    fixture_git("clone", "--bare", seed, remote)
    real_run = subprocess.run
    networks = []

    def transport(argv, **options):
        network = False
        if repository_config.load().remote in argv and any(
            command in argv for command in ("clone", "fetch", "push")
        ):
            network = True
            networks.append((argv.copy(), options["env"].copy()))
            if "fetch" in argv:
                assert "--no-auto-gc" in argv
                isolated = argv[argv.index("--git-dir") + 1]
                tip = real_run(
                    [
                        "git",
                        "--git-dir",
                        str(isolated),
                        "rev-parse",
                        "--verify",
                        f"refs/remotes/{config.tracking_ref}",
                    ],
                    env=options["env"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                assert tip == fixture_git("-C", repo, "rev-parse", config.tracking_ref)
            argv = [
                arg if arg != repository_config.load().remote else remote.as_uri() for arg in argv
            ]
            argv[1:1] = ["-c", "protocol.file.allow=always"]
        completed = real_run(argv, **options)
        if network:
            assert completed.returncode == 0, completed.stderr
        return completed

    monkeypatch.setattr(subprocess, "run", transport)
    git_access.sync_repository(repo, "https://coordinator.test", transport=credential_transport())
    fixture_git("-C", repo, "config", "remote.origin.url", repository_config.load().remote)
    assert (repo / ".git/shallow").exists()
    if full_history:
        fixture_git("-C", repo, "fetch", "--unshallow", remote, config.base_branch)
        # Git treats an empty shallow file as a normal full-history repository.
        (repo / ".git/shallow").write_bytes(b"")
    shallow = (repo / ".git/shallow").read_bytes()
    branch = "codex/mobile-dev/" + "a" * 32
    fixture_git("-C", repo, "worktree", "add", "-b", branch, worktree)
    (worktree / "feature.txt").write_text("feature")
    fixture_git("-C", worktree, "add", "feature.txt")
    fixture_git(
        "-C",
        worktree,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "-qm",
        "feature",
    )
    head = fixture_git("-C", worktree, "rev-parse", "HEAD")
    (worktree / "unfinished.txt").write_text("preserve unfinished edits")
    (seed / "file.txt").write_text("new main")
    fixture_git(
        "-C",
        seed,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "-am",
        "advance",
    )
    fixture_git("-C", seed, "push", remote, config.base_branch)
    main = fixture_git("-C", seed, "rev-parse", "HEAD")
    before = (repo / ".git/config").read_bytes()
    git_access.sync_repository(repo, "https://coordinator.test", transport=credential_transport())
    assert fixture_git("-C", repo, "rev-parse", config.tracking_ref) == main
    assert fixture_git("-C", repo, "rev-parse", "HEAD") == base
    assert fixture_git("-C", worktree, "rev-parse", "HEAD") == head
    assert (worktree / "unfinished.txt").read_text() == "preserve unfinished edits"
    assert (repo / ".git/config").read_bytes() == before
    assert (repo / ".git/shallow").read_bytes() == shallow
    assert len(networks) == 2
    assert all("-C" not in argv for argv, _env in networks)
    assert all(
        "core.hooksPath=/dev/null" in argv and "gc.auto=0" in argv for argv, _env in networks
    )

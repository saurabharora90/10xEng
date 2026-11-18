"""Explicit GitHub ownership, durable assignments and branch-independent routing."""

import asyncio
import copy
import dataclasses
import subprocess

import github_sdk_support
import httpx
import pytest
from job_support import start_job
from test_worker import make_worker

from mobile_dev import (
    failures,
    github_repository,
    github_sessions,
    repository_config,
    session_lifecycle,
    store,
)


def submit(db, key="one"):
    return db.submit("Task", "owner", key, "fix", "agent", key)


def test_session_and_branch_assignment_commit_or_rollback_together():
    db = store.Store()
    with pytest.raises(RuntimeError, match="rollback"), db.connect() as connection:
        db.submit_in_transaction(connection, "T", "O", "S", "fix", "agent", "rollback")
        raise RuntimeError("rollback")
    with db.read() as connection:
        assert connection.execute("SELECT * FROM github_sessions").fetchall() == []
    job = submit(db)
    assigned = github_sessions.assignment(db, job["session"], db.repository_config.repository)
    assert assigned == dict(
        session=job["session"],
        repository=db.repository_config.repository,
        branch=db.repository_config.bot_login.removesuffix("[bot]") + "/" + job["session"],
        pr=None,
    )
    assert start_job(db, "mac", "test")["branch"] == assigned["branch"]


def test_missing_and_conflicting_associations_never_guess_or_overwrite():
    db = store.Store()
    first, second = submit(db), submit(db, "second")
    config = db.repository_config
    with pytest.raises(failures.InvariantViolation, match="no explicit"):
        with db.read() as connection:
            github_sessions.resolve(connection, config.repository, 42)
    with db.connect() as connection:
        original = github_sessions.associate(
            connection, first["session"], config.repository, config.branch(first["session"]), 42
        )
    for session, repository, branch, number in (
        (first["session"], config.repository, "other/branch", 42),
        (first["session"], "other/repo", config.branch(first["session"]), 42),
        (first["session"], config.repository, config.branch(first["session"]), 43),
        (second["session"], config.repository, config.branch(second["session"]), 42),
    ):
        with pytest.raises(failures.InvariantViolation), db.connect() as connection:
            github_sessions.associate(connection, session, repository, branch, number)
    assert github_sessions.assignment(db, first["session"], config.repository) == original
    assert github_sessions.assignment(db, second["session"], config.repository)["pr"] is None


def test_worker_preserves_an_existing_assigned_branch_and_rejects_a_different_one(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        try:
            source = await instance.prepare(session)
            branch = "existing/original-name"
            subprocess.run(["git", "branch", "-m", branch], cwd=source, check=True)
            metadata = instance.read_metadata(session)
            del metadata["branch"]
            instance.save_metadata(session, metadata)
            instance.job = dict(
                id="b" * 32,
                session=session,
                repository=instance.repository_config.repository,
                branch=branch,
            )
            assert await instance.prepare(session) == source
            assert instance.read_metadata(session)["branch"] == branch
            instance.job["branch"] = "different/branch"
            with pytest.raises(failures.InvariantViolation):
                await instance.prepare(session)
            current = subprocess.check_output(
                ["git", "symbolic-ref", "--short", "HEAD"], cwd=source, text=True
            ).strip()
            assert current == branch
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_new_branch_uses_configured_git_safe_bot_name():
    config = dataclasses.replace(repository_config.load(), bot_login="Different-Bot[bot]")
    branch = config.branch("a" * 32)
    assert branch == "Different-Bot/" + "a" * 32
    subprocess.run(["git", "check-ref-format", "--branch", branch], check=True, capture_output=True)


@pytest.mark.parametrize("operation", ["prepare", "cleanup"])
@pytest.mark.parametrize("mismatch", ["origin", "worktree"])
def test_worker_rejects_wrong_repository_before_execution_or_cleanup(tmp_path, operation, mismatch):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        branch = instance.repository_config.branch(session)
        instance.job = dict(
            id="b" * 32,
            session=session,
            repository=instance.repository_config.repository,
            branch=branch,
        )
        try:
            source = await instance.prepare(session)
            if mismatch == "origin":
                subprocess.run(
                    [
                        "git",
                        "-C",
                        instance.repo,
                        "remote",
                        "set-url",
                        "origin",
                        "https://github.com/other/repo.git",
                    ],
                    check=True,
                )
            else:
                subprocess.run(
                    ["git", "-C", instance.repo, "worktree", "move", source, tmp_path / "retained"],
                    check=True,
                )
                subprocess.run(["git", "clone", "-q", instance.repo, source], check=True)
                subprocess.run(["git", "-C", source, "checkout", "-qb", branch], check=True)
                subprocess.run(
                    [
                        "git",
                        "-C",
                        source,
                        "remote",
                        "set-url",
                        "origin",
                        instance.repository_config.remote,
                    ],
                    check=True,
                )
            evidence = source / "retained-evidence.txt"
            evidence.write_text("Keep this repository intact")
            with pytest.raises(failures.InvariantViolation, match="repository"):
                if operation == "prepare":
                    await instance.prepare(session)
                else:
                    instance.job = None
                    await instance.expire_local_session(
                        session,
                        assignment=dict(
                            id=session,
                            repository=instance.repository_config.repository,
                            branch=branch,
                        ),
                    )
            assert evidence.read_text() == "Keep this repository intact"
            assert instance.read_metadata(session)["branch"] == branch
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "branch",
    [
        "bot/task_1+fix",
        "existing/@tag",
        "custom/Café",
        "codex/mobile-dev/" + "a" * 32,
        "-bad",
        "bad..name",
        ".hidden/task",
        "task.lock/next",
        "@",
        "HEAD",
        "a\\b",
        "bad name",
        "task@{revision",
    ],
)
def test_branch_validation_agrees_with_git(branch):
    accepted_by_git = (
        subprocess.run(
            ["git", "check-ref-format", "--branch", branch],
            capture_output=True,
        ).returncode
        == 0
    )
    if accepted_by_git:
        assert repository_config.validate_branch(branch) == branch
    else:
        with pytest.raises(ValueError):
            repository_config.validate_branch(branch)


def test_cleanup_uses_persisted_assignment_without_a_local_branch_field(tmp_path):
    async def run():
        db = store.Store()
        job = submit(db)
        claimed = start_job(db, "mac", "test")
        db.finish(job["id"], "mac", claimed["lease"], "succeeded", "done")
        instance = make_worker(tmp_path)
        instance.args.worker = "mac"
        session = job["session"]
        try:
            source = await instance.prepare(session)
            branch = "codex/mobile-dev/" + session
            subprocess.run(["git", "branch", "-m", branch], cwd=source, check=True)
            metadata = instance.read_metadata(session)
            del metadata["branch"]
            instance.save_metadata(session, metadata)
            # Model the operator's explicit registration for the current deployment.
            with db.connect() as connection:
                connection.execute("DELETE FROM github_sessions WHERE session=%s", (session,))
                github_sessions.associate(
                    connection, session, db.repository_config.repository, branch
                )
            with db.connect() as connection:
                connection.execute(
                    "UPDATE session_lifecycle SET touched=0 WHERE session=%s", (session,)
                )
            assignment = session_lifecycle.expiry_candidates(db, "mac")[0]
            assert (
                assignment["branch"] == branch
                and assignment["repository"] == db.repository_config.repository
            )
            reported = []

            async def post(path, body):
                reported.append(body)
                return {"ok": True}

            instance.post = post
            assert await instance.expire_local_session(session, assignment=assignment)
            assert not source.exists()
            remaining = subprocess.check_output(
                ["git", "for-each-ref", "--format=%(refname)", "refs/heads"],
                cwd=instance.repo,
                text=True,
            )
            assert "refs/heads/" + branch not in remaining.splitlines()
            assert reported[-1]["state"] == "cleaned"
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "payload", [{}, {"number": None}, {"number": False}, {"number": 0}, {"number": "42"}, []]
)
def test_incomplete_associated_pr_identity_remains_recoverable(payload):
    config = repository_config.load()
    session = "a" * 32
    branch = config.branch(session)
    responses = [
        payload,
        {
            "number": 42,
            "html_url": config.pull_url_prefix + "42",
            "state": "open",
            "draft": False,
            "head": {"ref": branch, "repo": {"full_name": config.repository}},
            "base": {"ref": config.base_branch, "repo": {"full_name": config.repository}},
            "user": {"login": config.bot_login},
        },
    ]

    def respond(request):
        assert request.url.path.endswith("/pulls/42")
        return httpx.Response(200, json=responses.pop(0))

    repository = github_sdk_support.app(respond, config=config)
    with pytest.raises(github_repository.GitHubUnavailable, match="did not confirm"):
        repository.pull_request(session, branch=branch, number=42)
    assert repository.pull_request(session, branch=branch, number=42)["number"] == 42
    assert responses == []


@pytest.mark.parametrize(
    "field",
    [
        ("head", "ref"),
        ("head", "repo", "full_name"),
        ("base", "ref"),
        ("base", "repo", "full_name"),
        ("user", "login"),
        ("html_url",),
        ("state",),
        ("draft",),
    ],
)
def test_incomplete_associated_pr_metadata_does_not_claim_a_confirmed_conflict(field):
    config = repository_config.load()
    session = "b" * 32
    branch = config.branch(session)
    complete = {
        "number": 42,
        "html_url": config.pull_url_prefix + "42",
        "state": "open",
        "draft": False,
        "head": {"ref": branch, "repo": {"full_name": config.repository}},
        "base": {"ref": config.base_branch, "repo": {"full_name": config.repository}},
        "user": {"login": config.bot_login},
    }
    incomplete = copy.deepcopy(complete)
    parent = incomplete
    for key in field[:-1]:
        parent = parent[key]
    parent[field[-1]] = None
    responses = [incomplete, complete]
    repository = github_sdk_support.app(
        lambda request: httpx.Response(200, json=responses.pop(0)), config=config
    )
    with pytest.raises(github_repository.GitHubUnavailable, match="incomplete PR metadata"):
        repository.pull_request(session, branch=branch, number=42)
    assert repository.pull_request(session, branch=branch, number=42)["number"] == 42

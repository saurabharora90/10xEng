"""Arrange pre-launch evidence for tests focused on execution or completion."""

from mobile_dev import execution_journal


def begin_execution(instance, job):
    job.setdefault("worker", instance.args.worker)
    job.setdefault("repository", instance.repository_config.repository)
    job.setdefault("branch", instance.repository_config.branch(job["session"]))
    record = instance.executions.read(job["id"])
    if record is not None:
        assert record["phase"] == "executing"
        assert record["job"] == {key: job[key] for key in execution_journal.IDENTITY}
        return
    instance.executions.prepare(dict(job, state="assigned"), instance.run_id)
    instance.executions.transition(job, "executing")

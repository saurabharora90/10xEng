"""Local evidence separating retryable start confirmation from execution replay."""

import json
import re

from mobile_dev import failures, private_files

IDENTITY = ("id", "session", "worker", "lease", "repository", "branch")


class Journal:
    def __init__(self, root):
        self.directory = root / "executions"

    def path(self, job):
        if not isinstance(job, str) or not re.fullmatch(r"[a-f0-9]{32}", job):
            raise failures.InvariantViolation("Invalid execution journal job")
        return self.directory / (job + ".json")

    def read(self, job):
        path = self.path(job)
        if not path.exists():
            return None
        try:
            record = json.loads(private_files.read_private(path))
            if (
                record["job"]["id"] != job
                or record["phase"] not in ("prepared", "executing", "confirmed")
                or any(not isinstance(record["job"][key], str) for key in IDENTITY)
                or not re.fullmatch(r"[a-f0-9]{32}", record["run"])
            ):
                raise ValueError()
            return record
        except (ValueError, KeyError, TypeError):
            raise failures.InvariantViolation("Invalid execution journal") from None

    def save(self, record):
        private_files.save_private(self.path(record["job"]["id"]), json.dumps(record), replace=True)

    def prepare(self, job, run):
        identity = {key: job[key] for key in IDENTITY}
        record = self.read(job["id"])
        if record is not None:
            if record["job"] != identity or record["phase"] != "prepared":
                raise failures.InvariantViolation(
                    "Assignment conflicts with local execution evidence"
                )
            if record["run"] != run and job["state"] != "assigned":
                raise failures.InvariantViolation("An older execution requires recovery")
        elif job["state"] != "assigned":
            raise failures.InvariantViolation("Started assignment has no local pre-launch evidence")
        self.save({"job": identity, "run": run, "phase": "prepared"})

    def transition(self, job, phase):
        record = self.read(job["id"])
        if record is None or record["job"] != {key: job[key] for key in IDENTITY}:
            raise failures.InvariantViolation("Execution has no matching local journal")
        if phase == "executing" and record["phase"] != "prepared":
            raise failures.InvariantViolation("Execution must never be launched twice")
        if phase not in ("executing", "confirmed"):
            raise failures.InvariantViolation("Invalid execution journal transition")
        self.save(dict(record, phase=phase))

    def remove_confirmed(self, job):
        record = self.read(job)
        if record is None or record["phase"] != "confirmed":
            raise failures.InvariantViolation("Unconfirmed execution evidence must be preserved")
        self.path(job).unlink()

    def records(self):
        records = []
        for path in self.directory.glob("*.json"):
            record = self.read(path.stem)
            if record is None:
                raise failures.InvariantViolation("Execution evidence disappeared during recovery")
            records.append(record)
        return records

    def protected_sessions(self):
        return {record["job"]["session"] for record in self.records()}

"""Shared execution outcomes used by worker commands and optional tool probes."""


class Aborted(Exception):
    """Execution was cancelled, timed out, or lost its lease."""


class CommandTimeout(Aborted):
    """A bounded command timed out without cancelling its worker or job."""

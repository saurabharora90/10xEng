"""Coordinator-owned job notification resources."""

import dataclasses
import os
import re


def valid_resource(name):
    return (
        isinstance(name, str)
        and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9._~+%-]{2,254}", name))
        and not name.lower().startswith("goog")
    )


@dataclasses.dataclass(frozen=True)
class Config:
    project: str
    topic: str
    subscription: str
    region: str

    def __post_init__(self):
        if (
            not isinstance(self.project, str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.project)
            or not isinstance(self.region, str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", self.region)
            or not all(valid_resource(name) for name in (self.topic, self.subscription))
        ):
            raise ValueError("Configure valid Pub/Sub job resources")

    @classmethod
    def from_env(cls):
        if os.environ.get("PUBSUB_EMULATOR_HOST") and os.environ.get("K_SERVICE"):
            raise RuntimeError("The Pub/Sub emulator is not permitted on Cloud Run")
        values = {
            field.name: os.environ.get("MOBILE_DEV_PUBSUB_" + field.name.upper(), "")
            for field in dataclasses.fields(cls)
        }
        if not any(values.values()) and not os.environ.get("K_SERVICE"):
            return None
        return cls(**values)

    def environment(self):
        return {
            "MOBILE_DEV_PUBSUB_" + key.upper(): value
            for key, value in dataclasses.asdict(self).items()
        }

"""Deployment-owned repository identity, separate from Git and GitHub mechanics."""

import dataclasses
import json
import os
import re
from pathlib import Path

LOGIN_PATTERN = r"[A-Za-z0-9][A-Za-z0-9-]{0,99}(?:\[bot\])?"


@dataclasses.dataclass(frozen=True)
class RepositoryConfig:
    repository: str
    base_branch: str
    bot_login: str
    commit_name: str
    commit_email: str

    def __post_init__(self):
        if not all(isinstance(value, str) for value in dataclasses.asdict(self).values()):
            raise ValueError("Repository settings must be strings")
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}",
            self.repository,
        ):
            raise ValueError("Repository must be a GitHub owner/name")
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", self.base_branch)
            or ".." in self.base_branch
            or any(
                not part or part.startswith(".") or part.endswith((".", ".lock"))
                for part in self.base_branch.split("/")
            )
        ):
            raise ValueError("Invalid repository base branch")
        if not re.fullmatch(LOGIN_PATTERN, self.bot_login):
            raise ValueError("Invalid publishing bot login")
        if (
            not self.commit_name.strip()
            or len(self.commit_name) > 120
            or any(ord(char) < 32 or ord(char) == 127 for char in self.commit_name)
            or not re.fullmatch(r"[A-Za-z0-9._+\[\]-]+@[A-Za-z0-9.-]+", self.commit_email)
        ):
            raise ValueError("Invalid publishing commit identity")

    def checkout_path(self, root):
        """Place the configured target checkout under its GitHub owner and name."""
        return Path(root) / self.owner / self.name

    def branch(self, session):
        if not isinstance(session, str) or not re.fullmatch(r"[a-f0-9]{32}", session):
            raise ValueError("Invalid session")
        return self.bot_login.removesuffix("[bot]") + "/" + session

    @property
    def owner(self):
        return self.repository.split("/", 1)[0]

    @property
    def name(self):
        return self.repository.split("/", 1)[1]

    @property
    def remote(self):
        return f"https://github.com/{self.repository}.git"

    @property
    def tracking_ref(self):
        return "origin/" + self.base_branch

    @property
    def pull_url_prefix(self):
        return f"https://github.com/{self.repository}/pull/"

    @property
    def pull_url_pattern(self):
        return re.escape(self.pull_url_prefix) + r"[0-9]+\b"


def load(path=None):
    path = Path(
        path
        or os.environ.get("MOBILE_DEV_REPOSITORY_CONFIG")
        or Path(__file__).parents[1] / "repository-config.json"
    )
    try:
        values = json.loads(path.read_text())
        return RepositoryConfig(**values)
    except (OSError, ValueError, TypeError):
        raise RuntimeError("Configure a valid repository-config.json deployment file") from None


def validate_branch(branch):
    """Validate a Git branch without requiring Git on the coordinator image."""
    if (
        not isinstance(branch, str)
        or not branch
        or len(branch) > 1024
        or branch == "HEAD"
        or branch.startswith(("-", "/"))
        or branch.endswith(("/", "."))
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in branch)
        or any(part in branch for part in ("..", "@{", "//", "~", "^", ":", "?", "*", "[", "\\"))
        or any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
    ):
        raise ValueError("Invalid assigned Git branch")
    return branch

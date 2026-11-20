"""Repository identity invariants and credential types shared with native workers."""

import dataclasses
import re


class GitHubAppError(Exception):
    """Safe-to-display failure without GitHub response bodies or credentials."""


class GitHubUnavailable(GitHubAppError):
    """A transient provider failure; notification retries may create duplicates."""


class GitHubNotFound(GitHubAppError):
    """GitHub did not expose the requested destination or comment."""


class GitHubContentRejected(GitHubAppError):
    """GitHub explicitly rejected an oversized comment body."""


class GitHubSuperseded(GitHubAppError):
    """The SDK has not sent a write whose delivery authorization has expired."""


class GitHubRateLimited(GitHubUnavailable):
    """A provider-imposed pause, preserving its absolute next request time."""

    def __init__(self, retry_at):
        super().__init__("GitHub rate limited; waiting for quota recovery")
        self.retry_at = retry_at


@dataclasses.dataclass(frozen=True)
class ReadToken:
    token: str = dataclasses.field(repr=False)
    expires_at: str
    repository: str

    def payload(self):
        return dataclasses.asdict(self)


def recording_section(session, url, *, recording=True):
    if not re.fullmatch(r"[a-f0-9]{32}", session) or not re.fullmatch(
        r"https?://[^\s()<>]+/recordings/session/" + session, url
    ):
        raise GitHubAppError("Invalid session recording URL")
    public_url = url.removesuffix("/recordings/session/" + session)
    links = f"[View session]({public_url}/#session={session})"
    if recording:
        links += f" · [View recording]({url})"
    return (
        f"<!-- mobile-dev-recording:{session}:start -->\n"
        f"{links}\n"
        f"<!-- mobile-dev-recording:{session}:end -->"
    )


def validate_pr(config, pr, branch=None):
    try:
        number = pr["number"]
        identity = (
            pr["head"]["ref"],
            pr["head"]["repo"]["full_name"],
            pr["base"]["ref"],
            pr["base"]["repo"]["full_name"],
            pr["user"]["login"],
            pr["html_url"],
        )
        if (
            type(number) is not int
            or number <= 0
            or any(not isinstance(value, str) or not value for value in identity)
            or pr["state"] not in ("open", "closed")
            or type(pr["draft"]) is not bool
        ):
            raise GitHubUnavailable("GitHub returned incomplete PR metadata")
    except (KeyError, TypeError):
        raise GitHubUnavailable("GitHub returned incomplete PR metadata") from None
    if not (
        (branch is None or pr["head"]["ref"] == branch)
        and pr["head"]["repo"]["full_name"] == config.repository
        and pr["base"]["ref"] == config.base_branch
        and pr["base"]["repo"]["full_name"] == config.repository
        and pr["user"]["login"] == config.bot_login
        and pr["state"] in ("open", "closed")
        and pr["html_url"] == f"https://github.com/{config.repository}/pull/{number}"
    ):
        raise GitHubAppError("Pull request does not match the configured repository, bot or branch")

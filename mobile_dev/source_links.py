"""Resolve stored provider identities to their real source URLs when opened."""

import re
from urllib.parse import urlsplit

from mobile_dev import linear, linear_client, slack, slack_context, slack_replies


class Unavailable(Exception):
    """The provider cannot currently resolve this source."""


def resolve(source, client, sdk):
    parts = source.split(":")
    if len(parts) != 4:
        raise Unavailable("This session has no provider source link.")
    provider, organization, resource, item = parts
    if provider == "slack":
        config = slack_replies.Config.from_env()
        if (
            organization != config.team
            or not re.fullmatch(slack.ID, resource)
            or not re.fullmatch(slack.TIMESTAMP, item)
        ):
            raise Unavailable("Slack source does not match this installation.")
        url = (
            slack_context.Reader(config, client)
            .api("chat.getPermalink", channel=resource, message_ts=item)
            .get("permalink")
        )
    elif provider == "linear":
        config = linear_client.Config.from_env()
        if (
            config is None
            or organization != config.organization
            or resource != config.client_id
            or not linear.identifier(item)
        ):
            raise Unavailable("Linear source does not match this installation.")
        issue = linear_client.Client(config, client, sdk).issue(item)
        url = issue.get("url") if isinstance(issue, dict) else None
    else:
        raise Unavailable("This session has no provider source link.")
    if not isinstance(url, str):
        raise Unavailable("The provider did not return a source link.")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or not parsed.hostname
        or not (
            parsed.hostname == "linear.app"
            if provider == "linear"
            else parsed.hostname == "slack.com" or parsed.hostname.endswith(".slack.com")
        )
    ):
        raise Unavailable("The provider did not return a source link.")
    return url

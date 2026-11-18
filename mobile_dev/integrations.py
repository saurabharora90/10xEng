"""Composition point for installed provider adapters; no scheduler or worker policy."""

from mobile_dev import github_mentions, linear, provider, slack

ADAPTERS: tuple[type[provider.Adapter], ...] = (slack.Slack, linear.Linear, github_mentions.GitHub)


def valid_actor(alias):
    """Recognize provider identities without initializing webhook credentials."""
    return isinstance(alias, str) and any(
        alias.startswith(adapter.name + ":") and adapter.valid_actor(alias) for adapter in ADAPTERS
    )

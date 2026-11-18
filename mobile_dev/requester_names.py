"""Best-effort provider profile names, separate from dashboard state and authorization."""

import asyncio
import collections
import time

import httpx

from mobile_dev import (
    github_mentions,
    github_repository,
    linear,
    linear_client,
    slack,
    slack_api,
    slack_replies,
)


class Names:
    def __init__(self, sdk, *, github=None):
        self.sdk = sdk
        self.github = github
        self.cache = collections.OrderedDict()
        self.pending = {}
        self.slots = asyncio.Semaphore(4)

    async def get(self, alias):
        if not alias:
            return None
        cached = self.cache.get(alias)
        if cached and cached[0] > time.monotonic():
            self.cache.move_to_end(alias)
            return cached[1]
        if alias not in self.pending:
            self.pending[alias] = asyncio.create_task(self.resolve(alias))
        return await asyncio.shield(self.pending[alias])

    async def resolve(self, alias):
        try:
            try:
                async with self.slots:
                    name = await asyncio.to_thread(self.lookup, alias)
            except (
                slack_api.Unavailable,
                linear_client.APIError,
                github_repository.GitHubAppError,
                RuntimeError,
            ):
                name = None
            if not isinstance(name, str) or not name.strip():
                name = None
            else:
                name = name.strip()[:200]
            self.cache[alias] = (time.monotonic() + (3600 if name else 60), name)
            self.cache.move_to_end(alias)
            while len(self.cache) > 4096:
                self.cache.popitem(last=False)
            return name
        finally:
            self.pending.pop(alias, None)

    async def close(self):
        await asyncio.gather(*list(self.pending.values()), return_exceptions=True)

    def lookup(self, alias):
        parts = alias.split(":")
        if github_mentions.GitHub.valid_actor(alias) and self.github is not None:
            user = self.github.request("user", id=int(parts[1]))
            if not isinstance(user, dict) or user.get("id") != int(parts[1]):
                return None
            return user.get("name") or user.get("login")
        if slack.Slack.valid_actor(alias):
            config = slack_replies.Config.from_env()
            if config is None or parts[1] != config.team:
                return None
            result = slack_api.Client(config).call("users.info", user=parts[2])
            user = result.get("user", {})
            if not isinstance(user, dict) or user.get("id") != parts[2]:
                return None
            profile = user.get("profile", {})
            if not isinstance(profile, dict):
                return None
            return profile.get("display_name") or profile.get("real_name") or user.get("real_name")
        if linear.Linear.valid_actor(alias):
            config = linear_client.Config.from_env()
            if config is None or parts[1] != config.organization:
                return None
            with httpx.Client(timeout=30) as http:
                user = linear_client.Client(config, http, self.sdk).user(parts[2])
            if not isinstance(user, dict) or user.get("id") != parts[2]:
                return None
            return user.get("displayName") or user.get("name")
        return None

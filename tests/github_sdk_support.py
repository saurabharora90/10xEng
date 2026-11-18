"""Mock named SDK operations using readable PR HTTP transcripts in domain tests."""

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx

from mobile_dev import github_app, provider_sdk, repository_config


def app(respond, *, config=None, db=None):
    config = config or repository_config.load()

    def call(operation, **parameters):
        operation = operation.removeprefix("github.")
        root = f"https://api.github.com/repos/{config.repository}"
        method, body = "GET", None
        if operation == "branch_pull_requests":
            url = (
                root
                + "/pulls?"
                + urlencode(
                    {
                        "head": config.owner + ":" + parameters["branch"],
                        "base": config.base_branch,
                        "state": "all",
                        "per_page": 2,
                    }
                )
            )
        elif operation in ("pull_request", "update_description"):
            url = root + "/pulls/" + str(parameters["number"])
            if operation == "update_description":
                method, body = "PATCH", {"body": parameters["body"]}
        else:
            raise AssertionError("Unexpected SDK operation: " + operation)
        request = httpx.Request(method, url, json=body)
        try:
            response = respond(request)
        except httpx.HTTPError:
            raise provider_sdk.APIError("github", "unavailable", 0, 0) from None
        if response.status_code >= 400:
            kind = (
                "not_found"
                if response.status_code == 404
                else "unavailable"
                if response.status_code >= 500
                else "rejected"
            )
            raise provider_sdk.APIError("github", kind, response.status_code, 0)
        try:
            return json.loads(response.content)
        except ValueError:
            raise provider_sdk.APIError(
                "github", "invalid_response", response.status_code, 0
            ) from None

    return github_app.GitHubApp(
        github_app.Credentials("1", "2", Path("unused-test-key")),
        db,
        SimpleNamespace(call=call),
        config=config,
    )


def pull_request(branch, *, body="", config=None, **fields):
    config = config or repository_config.load()
    return {
        "number": 42,
        "html_url": config.pull_url_prefix + "42",
        "state": "open",
        "draft": False,
        "user": {"login": config.bot_login},
        "body": body,
        "head": {"ref": branch, "repo": {"full_name": config.repository}},
        "base": {"ref": config.base_branch, "repo": {"full_name": config.repository}},
        **fields,
    }

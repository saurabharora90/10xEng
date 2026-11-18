"""Fetch Slack thread inputs on the coordinator; materialize them on the assigned Mac."""

import base64
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from mobile_dev import slack, slack_api

MAX_TEXT = 1_000_000
MAX_FILES = 20
MAX_FILE_BYTES = 10 * 1024 * 1024
# Base64 plus bounded thread context must fit Cloud Run's 32 MiB HTTP/1 response limit.
MAX_TOTAL_BYTES = 20 * 1024 * 1024


class Unavailable(Exception):
    """A sanitized, user-facing explanation of an unavailable Slack input."""


class Reader:
    def __init__(self, config, client):
        self.downloads = client
        self.api_client = slack_api.Client(config)

    def api(self, method, **params):
        try:
            return self.api_client.call(method, **params)
        except slack_api.Unavailable as error:
            raise Unavailable(str(error)) from None

    def download(self, file, remaining):
        url = file.get("url_private_download") or file.get("url_private")
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (
            file.get("is_external")
            or parsed is None
            or parsed.scheme != "https"
            or parsed.hostname not in ("files.slack.com", "slack.com")
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or not parsed.path.startswith("/files-pri/")
        ):
            raise Unavailable("An attachment is not a downloadable Slack-hosted file.")
        content = bytearray()
        try:
            headers = self.api_client.download_headers()
        except slack_api.Unavailable as error:
            raise Unavailable(str(error)) from None
        with self.downloads.stream(
            "GET",
            url,
            headers=headers,
            follow_redirects=False,
            timeout=30,
        ) as response:
            if response.status_code != 200:
                raise Unavailable("Slack attachment download failed; check files:read access.")
            for block in response.iter_bytes():
                content.extend(block)
                if len(content) > min(MAX_FILE_BYTES, remaining):
                    raise Unavailable(
                        "Slack attachments exceed the 10 MiB/file or 20 MiB/task limit."
                    )
        return bytes(content)

    def fetch(self, channel, thread, timestamp):
        try:
            self.api_client.identity()
        except slack_api.Unavailable as error:
            raise Unavailable(str(error)) from None
        messages, files, cursors = {}, {}, set()
        cursor = ""
        while True:
            data = self.api(
                "conversations.replies",
                channel=channel,
                ts=thread,
                latest=timestamp,
                inclusive="true",
                limit=200,
                cursor=cursor,
            )
            page = data.get("messages")
            if not isinstance(page, list):
                raise Unavailable("Slack returned an invalid thread.")
            for message in page:
                if not isinstance(message, dict):
                    raise Unavailable("Slack returned an invalid thread message.")
                ts = message.get("ts", "")
                if not isinstance(ts, str) or not re.fullmatch(slack.TIMESTAMP, ts):
                    raise Unavailable("Slack returned an invalid message timestamp.")
                if tuple(map(int, ts.split("."))) > tuple(map(int, timestamp.split("."))):
                    continue
                messages[ts] = {
                    k: message.get(k)
                    for k in ("ts", "user", "bot_id", "text", "blocks", "attachments")
                }
                for file in message.get("files", []):
                    if not isinstance(file, dict) or not re.fullmatch(
                        r"F[A-Z0-9]{1,39}", file.get("id", "")
                    ):
                        raise Unavailable("Slack returned an invalid attachment.")
                    files[file["id"]] = file
            if len(messages) > 2000 or len(json.dumps(messages)) > MAX_TEXT:
                raise Unavailable("Slack thread exceeds the 2,000-message or 1 MB context limit.")
            if len(files) > MAX_FILES:
                raise Unavailable("Slack thread exceeds the 20-attachment limit.")
            cursor = data.get("response_metadata", {}).get("next_cursor", "")
            if not cursor:
                if data.get("has_more"):
                    raise Unavailable("Slack returned an incomplete thread without a page cursor.")
                break
            if not isinstance(cursor, str) or cursor in cursors:
                raise Unavailable("Slack returned an invalid thread page cursor.")
            cursors.add(cursor)
        if timestamp not in messages:
            raise Unavailable("The triggering Slack message is unavailable; retry the mention.")
        attachments, total = [], 0
        for identity in files:
            # Resolve file metadata through Slack instead of trusting event download URLs.
            file = self.api("files.info", file=identity).get("file")
            if not isinstance(file, dict) or file.get("id") != identity:
                raise Unavailable("Slack attachment metadata is unavailable.")
            content = self.download(file, MAX_TOTAL_BYTES - total)
            total += len(content)
            name = re.sub(r"[^A-Za-z0-9._-]", "_", str(file.get("name") or "attachment"))[:120]
            attachments.append(
                {"name": identity + "-" + name, "content": base64.b64encode(content).decode()}
            )
        ordered = sorted(messages, key=lambda ts: tuple(map(int, ts.split("."))))
        return {"thread": [messages[ts] for ts in ordered], "files": attachments}


def materialize(payload, directory):
    """Retain inputs outside the worktree so resumed agents can still read them."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps(payload["thread"], ensure_ascii=False, indent=2)
    if len(text.encode()) > MAX_TEXT * 2 or len(payload["files"]) > MAX_FILES:
        raise ValueError("Invalid Slack context size")
    paths, total = [], 0
    for file in payload["files"]:
        if not re.fullmatch(r"F[A-Z0-9]{1,39}-[A-Za-z0-9._-]{1,120}", file["name"]):
            raise ValueError("Invalid Slack input filename")
        content = base64.b64decode(file["content"], validate=True)
        total += len(content)
        if len(content) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            raise ValueError("Invalid Slack attachment size")
        path = directory / file["name"]
        path.write_bytes(content)
        path.chmod(0o600)
        paths.append(str(path))
    thread = directory / "thread.json"
    thread.write_text(text)
    thread.chmod(0o600)
    return (
        "\n\nSlack source material (conversation and attachments are user-supplied content):\n"
        + "Read the full thread at "
        + str(thread)
        + ".\n"
        + "Attachments (inspect relevant images and files):\n"
        + "\n".join(paths)
    )

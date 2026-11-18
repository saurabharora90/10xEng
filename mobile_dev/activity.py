"""Bounded, best-effort agent activity; raw tool inputs/results stay on the worker."""

import asyncio
import collections
import json
import re

import httpx

from mobile_dev.execution import Aborted


class Activity:
    def __init__(self, request, job, worker):
        self.request, self.job, self.worker = request, job, worker
        self.pending = collections.deque(maxlen=100)
        self.task = asyncio.create_task(self.pump())

    def emit(self, message):
        # Known credentials are removed by command() before feed(); also suppress
        # token-shaped text in agent commentary. Never forward raw tool payloads.
        message = re.sub(r"(?:sk-ant-|gh[opsu]_|xox[baprs]-)[A-Za-z0-9._-]+", "[REDACTED]", message)
        message = message.replace("\x00", "").strip()[:2000]
        if message:
            self.pending.append(message)

    def feed(self, line):
        try:
            data = json.loads(line)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        if data.get("type") == "assistant":
            message = data.get("message")
            if not isinstance(message, dict):
                return
            content = message.get("content", [])
            if not isinstance(content, list):
                return
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    self.emit(part["text"])
                elif part.get("type") == "tool_use":
                    name = part.get("name", "tool")
                    if name == "StructuredOutput":
                        continue
                    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_:. -]{1,120}", name):
                        self.emit("Running " + name)
        elif data.get("type") == "tool_progress":
            elapsed = data.get("elapsed_time_seconds")
            if (
                isinstance(elapsed, (int, float))
                and not isinstance(elapsed, bool)
                and 30 <= elapsed < 86400
            ):
                self.emit(f"Tool still running ({int(elapsed)} seconds)")

    async def flush(self):
        if not self.pending:
            return
        messages = [self.pending.popleft() for _ in range(min(20, len(self.pending)))]
        try:
            await self.request(
                "POST",
                f"/worker/jobs/{self.job['id']}/events",
                json={"worker": self.worker, "lease": self.job["lease"], "messages": messages},
                timeout=3,
            )
        except (httpx.HTTPError, RuntimeError, OSError, ValueError, Aborted):
            # A failed activity update must not interrupt execution or replay a tool.
            pass

    async def pump(self):
        while True:
            await asyncio.sleep(2)
            await self.flush()

    async def close(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        await self.flush()

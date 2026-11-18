"""Credential-safe worker administration requests to the coordinator."""

import httpx

from mobile_dev.git_access import validate_server


class CoordinatorClient:
    def __init__(self, server, *, auth, transport=None):
        self.server = validate_server(server)
        self.auth, self.transport = auth, transport

    def request(self, path, *, body=None):
        with httpx.Client(
            base_url=self.server,
            transport=self.transport,
            trust_env=False,
            timeout=30,
            auth=self.auth,
        ) as client:
            response = client.get(path) if body is None else client.post(path, json=body)
            if response.status_code != 200:
                raise RuntimeError(f"Coordinator rejected operation (HTTP {response.status_code})")
            return response.json()

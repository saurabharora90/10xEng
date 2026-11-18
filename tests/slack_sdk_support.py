"""SDK dependency fake; HTTP-shaped fixtures remain readable provider transcripts."""

import httpx
from slack_sdk import WebClient
from slack_sdk.web.slack_response import SlackResponse


class Web(WebClient):
    def __init__(self, http):
        super().__init__()
        self.http = http

    def api_call(self, method, *, http_verb="POST", params=None, json=None, data=None, **kwargs):
        url = "https://slack.com/api/" + method
        try:
            response = self.http.request(
                http_verb,
                url,
                params={key: value for key, value in (params or {}).items() if value is not None},
                json=json,
                data=data,
                headers={"Authorization": "Bearer " + (self.token or "")},
            )
        except httpx.HTTPError:
            raise OSError("Simulated SDK transport failure") from None
        return SlackResponse(
            client=self,
            http_verb=http_verb,
            api_url=url,
            req_args={},
            data=response.json(),
            headers=dict(response.headers),
            status_code=response.status_code,
        ).validate()

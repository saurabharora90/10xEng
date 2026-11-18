"""Exercise Google REST boundaries with synthetic credentials and HTTP responses."""

import base64
import json

import google.auth.exceptions
import httpx
import pytest

from mobile_dev import cloud_read, cloud_reads

URI = "gs://approved-artifacts/ExampleFramework/" + "a" * 64 + ".tar.gz"


def policy():
    return cloud_reads.Policy(
        {
            "objects": [
                {
                    "uri_prefix": "gs://approved-artifacts/ExampleFramework/",
                    "name_pattern": r"[a-f0-9]{64}\.tar\.gz",
                    "max_bytes": 8 * cloud_reads.CHUNK_BYTES,
                    "bootstrap": True,
                }
            ],
        }
    )


class Credentials:
    calls = 0

    def before_request(self, _transport, _method, _url, headers):
        self.calls += 1
        headers["authorization"] = f"Bearer synthetic-google-{self.calls}"


def response(status, data, **headers):
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(data))


def reader(handler, rules=None):
    return cloud_reads.Reader(
        rules or policy(), credentials=Credentials(), transport=httpx.MockTransport(handler)
    )


def test_multichunk_download_pins_generation_and_atomically_replaces_file(tmp_path):
    content = b"a" * cloud_reads.CHUNK_BYTES + b"last chunk"
    seen = []

    def google(request):
        seen.append(request)
        assert request.url.host == "storage.googleapis.com"
        assert request.url.path.endswith("/ExampleFramework/" + "a" * 64 + ".tar.gz")
        assert request.url.params["alt"] == "media"
        start, end = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        end = min(end, len(content) - 1)
        if start:
            assert request.url.params["generation"] == "123"
        return response(
            206,
            content[start : end + 1],
            **{"content-range": f"bytes {start}-{end}/{len(content)}", "x-goog-generation": "123"},
        )

    broker = reader(google)
    target = tmp_path / "artifact"
    target.write_bytes(b"previous")
    result = cloud_read.object_read(URI, target, request=lambda body: broker.object(**body))
    assert target.read_bytes() == content
    assert result == {"total": len(content), "generation": "123"}
    assert len(seen) == 2 and broker.credentials.calls == 2
    assert "synthetic-google" not in json.dumps(result)
    assert list(tmp_path.iterdir()) == [target]


def test_failed_download_preserves_existing_file_and_removes_partial_output(tmp_path):
    calls = []

    def fetch(body):
        calls.append(body)
        if len(calls) > 1:
            raise RuntimeError("outage")
        return {
            "data": base64.b64encode(b"a" * cloud_reads.CHUNK_BYTES).decode(),
            "total": cloud_reads.CHUNK_BYTES + 1,
            "generation": "1",
        }

    target = tmp_path / "artifact"
    target.write_bytes(b"previous")
    with pytest.raises(RuntimeError, match="outage"):
        cloud_read.object_read(URI, target, request=fetch)
    assert target.read_bytes() == b"previous" and list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize(
    "uri",
    [
        "https://example.com/private",
        "gs://other/ExampleFramework/a",
        URI + "?alt=media",
        URI.replace("ExampleFramework/", "ExampleFramework/../"),
        URI.replace("ExampleFramework/", "ExampleFramework/%2e%2e/"),
        URI.replace("a.tar.gz", "a.mov"),
    ],
)
def test_unapproved_objects_never_contact_google(uri):
    broker = reader(lambda _request: pytest.fail("Unexpected Google request"))
    with pytest.raises(cloud_reads.Rejected):
        broker.object(uri, 0, 1)


@pytest.mark.parametrize(
    "change",
    [
        {"uri_prefix": "gs://bucket/../"},
        {"bootstrap": "yes"},
        {"max_bytes": True},
        {"name_pattern": "["},
    ],
)
def test_policy_rejects_invalid_resource_rules(change):
    value = {
        "objects": [
            {
                "uri_prefix": "gs://bucket/ExampleFramework/",
                "name_pattern": ".+",
                "max_bytes": 1024,
                "bootstrap": True,
            }
            | change
        ],
    }
    with pytest.raises(RuntimeError, match="configuration"):
        cloud_reads.Policy(value)


@pytest.mark.parametrize(
    "status,headers,data",
    [
        (302, {"location": "https://untrusted.example"}, b""),
        (403, {}, b"private Google response"),
        (206, {"content-range": "bytes 1-1/2", "x-goog-generation": "1"}, b"a"),
        (206, {"content-range": "bytes 0-0/2"}, b"a"),
        (206, {"content-range": "bytes 0-0/999999999", "x-goog-generation": "1"}, b"a"),
        (200, {"x-goog-generation": "1", "content-length": "2"}, b"ab"),
    ],
)
def test_google_failures_ranges_and_size_limits_are_sanitized(status, headers, data):
    broker = reader(lambda _request: response(status, data, **headers))
    with pytest.raises(cloud_reads.Rejected) as caught:
        broker.object(URI, 0, 1)
    assert "private Google" not in str(caught.value)


def test_verify_access_reads_exactly_one_byte_without_output(tmp_path):
    seen = []

    def fetch(body):
        seen.append(body)
        return {"data": "YQ==", "total": 123, "generation": "2"}

    assert cloud_read.object_read(URI, verify=True, request=fetch)["total"] == 123
    assert seen == [{"uri": URI, "offset": 0, "length": 1, "generation": None}]
    assert not list(tmp_path.iterdir())


def test_generation_changes_and_unversioned_followup_ranges_are_rejected():
    broker = reader(
        lambda _request: response(
            206, b"a", **{"content-range": "bytes 1-1/2", "x-goog-generation": "2"}
        )
    )
    with pytest.raises(cloud_reads.Rejected, match="original object generation"):
        broker.object(URI, 1, 1)
    with pytest.raises(cloud_reads.Rejected, match="generation was not confirmed"):
        broker.object(URI, 1, 1, "1")


def test_google_credentials_are_lazy_and_refresh_failures_do_not_leak_details(monkeypatch):
    def default(**_options):
        raise google.auth.exceptions.DefaultCredentialsError("private credential details")

    monkeypatch.setattr(cloud_reads.google.auth, "default", default)
    broker = cloud_reads.Reader(policy())
    with pytest.raises(cloud_reads.Rejected, match="authentication is unavailable") as caught:
        broker.object(URI, 0, 1)
    assert "private" not in str(caught.value)

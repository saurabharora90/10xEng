"""Private per-device credential reads, rotation, and non-replaying HTTP auth."""

import asyncio

import httpx
import pytest

from mobile_dev import device_credentials, private_files, worker_credentials


def credential(tmp_path):
    path = tmp_path / "credentials" / "worker.token"
    token = device_credentials.new_token()
    private_files.save_private(path, token)
    return path, token


def test_requests_reload_atomic_rotations_without_replaying_application_operations(tmp_path):
    path, token = credential(tmp_path)
    auth = worker_credentials.DeviceToken(path)
    seen = []

    def send(request):
        assert "x-serverless-authorization" not in request.headers
        seen.append(request.headers["authorization"])
        return httpx.Response(503)

    with httpx.Client(auth=auth, transport=httpx.MockTransport(send)) as client:
        assert client.post("https://coordinator.example/job").status_code == 503
        replacement = device_credentials.new_token()
        private_files.save_private(path, replacement, replace=True)
        assert client.post("https://coordinator.example/job").status_code == 503
    assert seen == ["Bearer " + token, "Bearer " + replacement]


def test_async_http_and_preview_headers_use_the_same_protected_file(tmp_path):
    path, token = credential(tmp_path)
    auth = worker_credentials.DeviceToken(path)

    async def request():
        def send(message):
            assert (
                message.headers["authorization"]
                == auth.headers()["Authorization"]
                == "Bearer " + token
            )
            return httpx.Response(200)

        async with httpx.AsyncClient(auth=auth, transport=httpx.MockTransport(send)) as client:
            assert (await client.get("https://coordinator.example/identity")).status_code == 200

    asyncio.run(request())


@pytest.mark.parametrize("invalid", ["missing", "public", "symlink", "malformed", "oversize"])
def test_invalid_files_never_send_a_request_or_echo_credentials(tmp_path, invalid):
    path, token = credential(tmp_path)
    if invalid == "missing":
        path.unlink()
    elif invalid == "public":
        path.chmod(0o644)
    elif invalid == "symlink":
        original = path.with_suffix(".original")
        path.rename(original)
        path.symlink_to(original)
    elif invalid == "malformed":
        path.write_text(token + "extra")
    else:
        path.write_text(token * 100)

    def unexpected(_request):
        pytest.fail("Invalid credentials reached HTTP transport")

    auth = worker_credentials.DeviceToken(path)
    with httpx.Client(auth=auth, transport=httpx.MockTransport(unexpected)) as client:
        with pytest.raises(httpx.RequestError) as rejected:
            client.get("https://coordinator.example/identity")
    assert token not in str(rejected.value) and str(path) not in str(rejected.value)


def test_credential_configuration_exports_no_google_key_or_inline_secret(tmp_path, monkeypatch):
    path, token = credential(tmp_path)
    monkeypatch.setenv("MOBILE_DEV_WORKER_TOKEN_FILE", str(path))
    monkeypatch.setenv("MOBILE_DEV_WORKER_NAME", "my-mac")
    assert worker_credentials.from_env().headers() == {"Authorization": "Bearer " + token}
    assert worker_credentials.environment() == {
        "MOBILE_DEV_WORKER_TOKEN_FILE": str(path),
        "MOBILE_DEV_WORKER_NAME": "my-mac",
    }
    with pytest.raises(worker_credentials.CredentialError):
        worker_credentials.DeviceToken("relative.token")

"""Keep gcloud's short-lived token file current only during an agent turn."""

import asyncio
import contextlib
import datetime
import time

from mobile_dev import google_tokens, private_files


@contextlib.asynccontextmanager
async def credentials(worker, directory, redactions):
    job = worker.job
    assert job is not None
    token_file = directory / "access-token"

    async def renew():
        value = await worker.post(
            f"/worker/jobs/{job['id']}/google-token",
            {"worker": worker.args.worker, "lease": job["lease"]},
        )
        if value.get("enabled") is False:
            return None
        value = google_tokens.validate(value)
        redactions.append(value["token"])
        private_files.save_private(token_file, value["token"], replace=True)
        return datetime.datetime.fromisoformat(
            value["expires_at"].replace("Z", "+00:00")
        ).timestamp()

    async def refresh(expires):
        while True:
            await asyncio.sleep(max(1, expires - time.time() - 120))
            try:
                renewed = await renew()
                if renewed is None:
                    token_file.unlink(missing_ok=True)
                    return
                expires = renewed
            except Exception as error:
                worker.log(
                    "google_credential_refresh_failed",
                    severity="WARNING",
                    error_type=type(error).__name__,
                )
                if expires <= time.time():
                    token_file.unlink(missing_ok=True)
                await asyncio.sleep(15)

    refresher = None
    try:
        try:
            expires = await renew()
        except Exception as error:
            worker.log(
                "google_credential_unavailable", severity="WARNING", error_type=type(error).__name__
            )
            expires = None
        if expires is None:
            yield {}
        else:
            refresher = asyncio.create_task(refresh(expires))
            yield {
                "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE": str(token_file),
                "CLOUDSDK_CONFIG": str(directory),
                "CLOUDSDK_CORE_DISABLE_PROMPTS": "true",
            }
    finally:
        if refresher:
            refresher.cancel()
            await asyncio.gather(refresher, return_exceptions=True)
        token_file.unlink(missing_ok=True)

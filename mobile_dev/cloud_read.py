"""Host-only repository artifact download through the coordinator."""

import argparse
import base64
import binascii
import os
import tempfile
from pathlib import Path

import httpx

from mobile_dev import cloud_reads, git_access, worker_credentials


def bootstrap_request(payload):
    server = git_access.validate_server(os.environ.get("MOBILE_DEV_COORDINATOR_URL", ""))
    worker = os.environ.get("MOBILE_DEV_WORKER_NAME", "")
    with httpx.Client(
        base_url=server,
        auth=worker_credentials.from_env(),
        trust_env=False,
        timeout=90,
        follow_redirects=False,
    ) as client:
        response = client.post("/worker/cloud/bootstrap-object", json={"worker": worker, **payload})
        if response.status_code != 200:
            raise RuntimeError(f"Coordinator rejected cloud read (HTTP {response.status_code})")
        return response.json()


def object_read(uri, output=None, *, verify=False, request=None):
    """Pin one object generation and publish only a complete, validated download."""
    if request is None:
        request = bootstrap_request
    offset, total, generation = 0, None, None
    destination = Path(output) if output is not None else None
    if not verify and (destination is None or destination.is_symlink()):
        raise RuntimeError("Choose a regular output path for cloud download")
    temporary = None
    try:
        if verify:
            output_stream = tempfile.TemporaryFile()
        else:
            assert destination is not None
            output_stream = tempfile.NamedTemporaryFile(
                dir=destination.parent, prefix=".cloud-download-", delete=False
            )
        with output_stream as stream:
            if not verify:
                temporary = Path(stream.name)
            while total is None or offset < total:
                length = 1 if verify else cloud_reads.CHUNK_BYTES
                result = request(
                    {"uri": uri, "offset": offset, "length": length, "generation": generation}
                )
                try:
                    data = base64.b64decode(result["data"], validate=True)
                    size, version = result["total"], result["generation"]
                    if (
                        type(size) is not int
                        or not 0 < size <= 2**32
                        or not isinstance(version, str)
                        or not version.isdecimal()
                        or not data
                        or len(data) != min(length, size - offset)
                        or total is not None
                        and (size != total or version != generation)
                    ):
                        raise ValueError()
                except (ValueError, TypeError, KeyError, binascii.Error):
                    raise RuntimeError("Invalid cloud object chunk") from None
                total, generation = size, version
                stream.write(data)
                offset += len(data)
                if verify:
                    return {"total": total, "generation": generation}
            stream.flush()
            os.fsync(stream.fileno())
        assert temporary is not None and destination is not None
        temporary.replace(destination)
        temporary = None
        return {"total": total, "generation": generation}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="Host-only repository artifact download")
    parser.add_argument("uri")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    object_read(args.uri, args.output)


if __name__ == "__main__":
    main()

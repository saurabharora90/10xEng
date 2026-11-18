"""Protected, retryable device enrollment without a Mac Google identity."""

import argparse
import json
import re
from pathlib import Path

import httpx

from mobile_dev import device_credentials, git_access, private_files, worker_credentials


def enroll(server, worker, ticket_file, token_file, *, transport=None):
    """Persist the candidate before exchange; retry the same paths after an outage.

    Rotation uses a new candidate path; installing it over the worker's active
    credential is a separate stopped-worker bootstrap operation.
    """
    server = git_access.validate_server(server)
    if not isinstance(worker, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", worker):
        raise ValueError("Invalid worker name")
    ticket = private_files.read_private(Path(ticket_file))
    if not re.fullmatch(r"mde_[A-Za-z0-9_-]{43}", ticket):
        raise RuntimeError("Invalid enrollment ticket file")
    token_file = Path(token_file)
    try:
        private_files.save_private(token_file, device_credentials.new_token())
    except FileExistsError:
        pass  # Retry an interrupted exchange with exactly the same candidate.
    token = private_files.read_private(token_file)
    if not re.fullmatch(r"mdw_[A-Za-z0-9_-]{43}", token):
        raise RuntimeError("Invalid candidate credential file")
    try:
        with httpx.Client(
            transport=transport, trust_env=False, timeout=20, follow_redirects=False
        ) as client:
            response = client.post(
                server + "/bootstrap/enroll",
                json={"worker": worker, "ticket": ticket, "token": token},
            )
        if response.status_code != 200:
            raise RuntimeError("Coordinator rejected enrollment; candidate retained for retry")
        result = response.json()
        if (
            not isinstance(result, dict)
            or result.get("worker") != worker
            or type(result.get("generation")) is not int
            or result["generation"] < 1
        ):
            raise ValueError()
    except (httpx.HTTPError, ValueError):
        raise RuntimeError("Enrollment not confirmed; candidate retained for retry") from None
    return {"worker": worker, "generation": result["generation"]}


def replace_credential(server, worker, ticket_file, candidate_file, token_file, *, transport=None):
    """Confirm a separate candidate, then atomically replace the stable token path.

    Keep the candidate until identity and restart verification completes, so a
    lost command response can retry the same exchange. Release profiles and
    rollback continue to reference the stable path, never a retired credential.
    """
    candidate_file, token_file = Path(candidate_file), Path(token_file)
    if candidate_file.resolve() == token_file.resolve():
        raise ValueError("Use a separate candidate file for credential replacement")
    installed = worker_credentials.DeviceToken(token_file)
    if token_file.exists():
        installed.headers()
    result = enroll(server, worker, ticket_file, candidate_file, transport=transport)
    private_files.save_private(token_file, private_files.read_private(candidate_file), replace=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--enrollment-file", type=Path, required=True)
    parser.add_argument("--candidate-file", type=Path, required=True)
    parser.add_argument("--replace-file", type=Path)
    args = parser.parse_args()
    try:
        if args.replace_file is None:
            result = enroll(args.server, args.worker, args.enrollment_file, args.candidate_file)
        else:
            result = replace_credential(
                args.server,
                args.worker,
                args.enrollment_file,
                args.candidate_file,
                args.replace_file,
            )
    except (RuntimeError, OSError, ValueError, git_access.GitAccessError) as error:
        parser.exit(1, str(error) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()

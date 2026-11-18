"""Expected transport failures are retryable; invalid internal state is not."""

from concurrent.futures import TimeoutError as FutureTimeout

from google.api_core import exceptions as google_errors
from google.auth import exceptions as auth_errors


class InvariantViolation(Exception):
    """A required relationship is invalid; preserve evidence and reject the operation."""


class PublicationUnavailable(RuntimeError):
    """An external publication attempt failed transiently and remains pending."""


class PublicationRejected(RuntimeError):
    """Publication configuration or permissions require operator intervention."""


TRANSIENT_PUBLICATION_ERRORS = (
    google_errors.ServerError,
    google_errors.TooManyRequests,
    google_errors.Aborted,
    google_errors.RetryError,
    auth_errors.TransportError,
    FutureTimeout,
    OSError,
)
REJECTED_PUBLICATION_ERRORS = (google_errors.GoogleAPICallError, auth_errors.RefreshError)

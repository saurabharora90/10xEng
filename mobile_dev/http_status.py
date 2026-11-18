"""HTTP availability failures; other responses require operation-specific handling."""


def retryable(status):
    return status in (408, 429) or 500 <= status < 600

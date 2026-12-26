class ProcessingError(Exception):
    """A failure with a stable machine-readable code. `retryable` = transient (worth retrying)."""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

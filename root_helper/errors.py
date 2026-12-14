class HubError(Exception):
    """Domain or validation error with CLI exit code & HTTP status hint."""

    def __init__(self, message: str, *, code: int = 1, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status

from app.contracts import ErrorDetail


class GatewayError(Exception):
    """Only these sanitized messages are exposed to API consumers."""

    def __init__(
        self, code: str, message: str, status_code: int = 502, retryable: bool = False
    ) -> None:
        super().__init__(message)
        self.detail = ErrorDetail(code=code, message=message, retryable=retryable)
        self.status_code = status_code

"""Framework-independent domain exception hierarchy."""


class DomainError(Exception):
    """Base error carrying a stable machine-readable code and safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AuthenticationError(DomainError):
    """Raised when caller credentials are missing, malformed, expired or revoked."""

    def __init__(
        self,
        code: str = "unauthenticated",
        message: str = "Authentication required.",
    ) -> None:
        super().__init__(code, message)


class PermissionDeniedError(DomainError):
    """Raised when an authenticated principal lacks required privileges."""

    def __init__(
        self,
        code: str = "forbidden",
        message: str = "Insufficient permissions for this operation.",
    ) -> None:
        super().__init__(code, message)


class NotFoundError(DomainError):
    """Raised when a requested resource does not exist or is not visible."""

    def __init__(
        self,
        code: str = "not_found",
        message: str = "Resource not found.",
    ) -> None:
        super().__init__(code, message)


class ConflictError(DomainError):
    """Raised when an operation violates a uniqueness or state invariant."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message)


class ValidationDomainError(DomainError):
    """Raised when domain-level input validation fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message)

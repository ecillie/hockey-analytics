"""Typed API failures preserving the public error envelope."""


class ApiProblem(Exception):
    def __init__(
        self,
        *,
        status: int,
        code: str,
        message: str,
        details: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class DatabaseUnavailable(ApiProblem):
    def __init__(self) -> None:
        super().__init__(
            status=503,
            code="DATABASE_UNAVAILABLE",
            message="The data service is temporarily unavailable.",
        )

"""Typed API failures preserving the public error envelope."""

from app.api.errors.common import ApiProblem


class PlayerNotFound(ApiProblem):
    def __init__(self, *, player_id: int) -> None:
        self.player_id = player_id
        super().__init__(
            status=404, code="PLAYER_NOT_FOUND", message="Player not found."
        )


class InvalidComparisonIds(ApiProblem):
    def __init__(self) -> None:
        super().__init__(
            status=400,
            code="INVALID_COMPARISON",
            message="Player IDs must be integers.",
            details={"ids": ["Use comma-separated integer IDs."]},
        )


class InvalidComparisonSelection(ApiProblem):
    def __init__(self) -> None:
        super().__init__(
            status=400,
            code="INVALID_COMPARISON",
            message="Select between 2 and 4 distinct players.",
            details={"ids": ["Use 2 to 4 distinct positive IDs."]},
        )

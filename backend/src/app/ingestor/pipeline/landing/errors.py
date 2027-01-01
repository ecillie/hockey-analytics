"""Raw landing failures."""

from collections.abc import Mapping


class RawLandingError(RuntimeError):
    def __init__(self, *, source: str) -> None:
        super().__init__(f"{source}: cannot write a raw payload to storage")
        self.source = source


class RawLandingIncomplete(RuntimeError):
    def __init__(self, *, results: dict[str, Mapping[str, object]]) -> None:
        super().__init__("raw landing failed; the other sources were refreshed")
        self.results = results

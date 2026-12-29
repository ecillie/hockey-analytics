"""Raw landing failures."""


class RawLandingError(RuntimeError):
    def __init__(self, *, source: str) -> None:
        super().__init__(f"{source}: cannot write a raw payload to storage")
        self.source = source

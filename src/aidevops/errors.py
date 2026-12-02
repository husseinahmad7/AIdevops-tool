class OpsError(Exception):
    """An actionable, safe-to-display failure without subprocess output or secrets."""

    def __init__(self, code: str, message: str):
        super().__init__(code, message)
        self.code, self.message = code, message

    def __str__(self):
        return self.message


def require(condition: bool, code: str, message: str) -> None:
    if not condition:
        raise OpsError(code, message)

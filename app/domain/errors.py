class SettingsError(Exception):
    """Raised when configuration values cannot be used."""


class PublicBindError(SettingsError):
    """Raised when the server would listen on every interface without opt-in."""


class ValidationError(Exception):
    """Raised when a domain record breaks an invariant."""

    def __init__(self, translation_key: str, message: str) -> None:
        self.translation_key = translation_key
        self.message = message
        super().__init__(message)


class UnknownDriverError(SettingsError):
    """Raised when BROADLINK_DRIVER is not fake or real."""

    def __init__(self, driver: str) -> None:
        self.driver = driver
        super().__init__(f"Unknown BroadLink driver: {driver}")

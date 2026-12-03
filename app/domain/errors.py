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


class AppError(Exception):
    """A failure the API can show to the user."""

    status_code = 400
    code = "error"
    translation_key = "errors.unknown"

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)

    def body(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "translation_key": self.translation_key,
        }


class Unauthorized(AppError):
    status_code = 401
    code = "unauthorized"
    translation_key = "errors.unauthorized"

    def __init__(self) -> None:
        super().__init__("The request is missing a valid access token.")


class DeviceUnreachable(AppError):
    status_code = 504
    code = "device_unreachable"
    translation_key = "errors.device.unreachable"

    def __init__(self) -> None:
        super().__init__("The BroadLink device did not respond.")


class DeviceLocked(AppError):
    status_code = 409
    code = "device_locked"
    translation_key = "errors.device.locked"

    def __init__(self) -> None:
        super().__init__("Sblocca il dispositivo nell'app BroadLink e riprova.")


class DeviceUnsupported(AppError):
    status_code = 422
    code = "device_unsupported"
    translation_key = "errors.device.unsupported"

    def __init__(self) -> None:
        super().__init__("Only RM3 mini and RM4 mini devices can be managed.")


class DeviceNotFound(AppError):
    status_code = 404
    code = "device_not_found"
    translation_key = "errors.device.not_found"

    def __init__(self) -> None:
        super().__init__("The device does not exist.")


class DeviceAlreadyExists(AppError):
    status_code = 409
    code = "device_exists"
    translation_key = "errors.device.exists"

    def __init__(self) -> None:
        super().__init__("This device is already saved.")


class WifiProvisioningDisabled(AppError):
    status_code = 403
    code = "wifi_disabled"
    translation_key = "errors.wifi.disabled"

    def __init__(self) -> None:
        super().__init__("Wi-Fi provisioning is disabled.")


class LearnTimeout(AppError):
    status_code = 408
    code = "learn_timeout"
    translation_key = "errors.learn.timeout"

    def __init__(self) -> None:
        super().__init__("No infrared signal arrived before the timeout.")


class LearnCancelled(AppError):
    status_code = 409
    code = "learn_cancelled"
    translation_key = "errors.learn.cancelled"

    def __init__(self) -> None:
        super().__init__("Learning was cancelled.")


class DeviceBusy(AppError):
    status_code = 409
    code = "device_busy"
    translation_key = "errors.device.busy"

    def __init__(self) -> None:
        super().__init__("The device is already sending or learning.")


class RemoteNotFound(AppError):
    status_code = 404
    code = "remote_not_found"
    translation_key = "errors.remote.not_found"

    def __init__(self) -> None:
        super().__init__("The remote does not exist.")


class CodeNotFound(AppError):
    status_code = 404
    code = "code_not_found"
    translation_key = "errors.code.not_found"

    def __init__(self) -> None:
        super().__init__("The code does not exist.")


class FollowMeConflict(AppError):
    status_code = 409
    code = "follow_me_conflict"
    translation_key = "errors.follow_me.conflict"

    def __init__(self) -> None:
        super().__init__("This device already has an active Follow Me profile.")


class RoutineNotFound(AppError):
    status_code = 404
    code = "routine_not_found"
    translation_key = "errors.routine.not_found"

    def __init__(self) -> None:
        super().__init__("The routine does not exist.")


class SensorNotFound(AppError):
    status_code = 404
    code = "sensor_not_found"
    translation_key = "errors.sensor.not_found"

    def __init__(self) -> None:
        super().__init__("The sensor does not exist.")


class SensorInUse(AppError):
    status_code = 409
    code = "sensor_in_use"
    translation_key = "errors.sensor.in_use"

    def __init__(self) -> None:
        super().__init__("Remove the Follow Me profile that uses this sensor first.")


class SensorAdapterUnavailable(AppError):
    status_code = 501
    code = "sensor_unavailable"
    translation_key = "errors.sensor.ble"

    def __init__(self) -> None:
        super().__init__("Bluetooth sensors are not implemented. Send readings with HTTP push.")


class SensorPollFailed(AppError):
    status_code = 502
    code = "sensor_poll_failed"
    translation_key = "errors.sensor.poll"

    def __init__(self) -> None:
        super().__init__("The sensor did not return a reading.")


class ImportTooLarge(AppError):
    status_code = 413
    code = "import_too_large"
    translation_key = "errors.import.too_large"

    def __init__(self) -> None:
        super().__init__("The import has too many codes.")

import json
import urllib.error
import urllib.request
from collections.abc import Mapping

from app.domain.errors import SensorPollFailed


class UrllibJsonClient:
    """Reads a JSON document from an HTTP sensor. The URL is not logged."""

    def __init__(self, timeout: float = 5) -> None:
        self._timeout = timeout

    def get_json(self, url: str, headers: Mapping[str, str]) -> Mapping[str, object]:
        request = urllib.request.Request(url, headers=dict(headers))
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                payload = json.loads(response.read().decode())
        except (OSError, json.JSONDecodeError, urllib.error.URLError) as exc:
            raise SensorPollFailed() from exc
        if not isinstance(payload, dict):
            raise SensorPollFailed()
        return payload

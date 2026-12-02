import os
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values

from app.domain.settings import Settings, settings_from_mapping


def load_settings(values: Mapping[str, str] | None = None) -> Settings:
    """Read configuration from an explicit mapping, or from .env and the process."""
    if values is not None:
        return settings_from_mapping(values)

    merged: dict[str, str] = {}
    dotenv_path = Path.cwd() / ".env"
    if dotenv_path.is_file():
        for key, raw in dotenv_values(dotenv_path).items():
            if key and raw is not None:
                merged[key] = raw
    merged.update(os.environ)
    return settings_from_mapping(merged)

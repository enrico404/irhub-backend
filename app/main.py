import logging

import uvicorn
from fastapi import FastAPI

from app.api.health import router as health_router
from app.config import load_settings
from app.domain.settings import Settings
from app.services.drivers import create_driver

logger = logging.getLogger("irhub")


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings if settings is not None else load_settings()
    if resolved.access_token is None:
        logger.warning(
            "ACCESS_TOKEN is not set. The API is open to anyone who can reach it. "
            "Set ACCESS_TOKEN before using the app on a shared network."
        )
    driver = create_driver(resolved.broadlink_driver)
    app = FastAPI(title="IRHub", version="0.1.0")
    app.state.driver = driver
    app.include_router(health_router, prefix="/api")
    return app


def serve(settings: Settings | None = None) -> None:
    resolved = settings if settings is not None else load_settings()
    uvicorn.run(
        create_app(resolved),
        host=resolved.host,
        port=resolved.port,
        log_level=resolved.log_level.lower(),
    )

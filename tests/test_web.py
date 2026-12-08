from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.api.health import router as health_router
from app.web import attach_frontend, browser_urls, frontend_file


def test_phone_on_the_same_wifi_gets_the_lan_page() -> None:
    assert browser_urls("0.0.0.0", 8000, ["192.168.1.20"]) == ["http://192.168.1.20:8000"]


def test_loopback_stays_on_this_computer() -> None:
    assert browser_urls("127.0.0.1", 8000, ["192.168.1.20"]) == ["http://127.0.0.1:8000"]


def test_a_chosen_address_is_shown_as_is() -> None:
    assert browser_urls("192.168.1.8", 8000, []) == ["http://192.168.1.8:8000"]


async def test_frontend_pages_and_assets_are_served(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<p>IRHub telefono</p>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("asset-ok", encoding="utf-8")
    (tmp_path / "favicon.svg").write_text("<svg></svg>", encoding="utf-8")
    (tmp_path / "manifest.webmanifest").write_text("{}", encoding="utf-8")
    (tmp_path / "sw.js").write_text("self.addEventListener('fetch', () => {})", encoding="utf-8")
    app = FastAPI()
    assert attach_frontend(app, tmp_path) is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        home = await client.get("/")
        devices = await client.get("/devices")
        script = await client.get("/assets/app.js")
        icon = await client.get("/favicon.svg")
        manifest = await client.get("/manifest.webmanifest")
        worker = await client.get("/sw.js")

    assert home.status_code == 200
    assert home.headers["cache-control"] == "no-store"
    assert "IRHub telefono" in home.text
    assert devices.status_code == 200
    assert "IRHub telefono" in devices.text
    assert script.text == "asset-ok"
    assert "<svg" in icon.text
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert manifest.text == "{}"
    assert worker.headers["content-type"].startswith("text/javascript")
    assert worker.headers["cache-control"] == "no-store"


async def test_the_installed_app_reads_a_fresh_version(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("pagina", encoding="utf-8")
    (tmp_path / "version.json").write_text('{"version": "1.0.2"}\n', encoding="utf-8")
    app = FastAPI()
    assert attach_frontend(app, tmp_path) is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        version = await client.get("/api/version")

    assert version.status_code == 200
    assert version.json() == {"version": "1.0.2"}
    assert version.headers["cache-control"] == "no-store"


async def test_a_missing_version_does_not_break_the_page(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("pagina", encoding="utf-8")
    (tmp_path / "version.json").write_text("{", encoding="utf-8")
    app = FastAPI()
    assert attach_frontend(app, tmp_path) is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        version = await client.get("/api/version")

    assert version.status_code == 200
    assert version.json() == {"version": ""}


async def test_frontend_does_not_hide_the_api(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("pagina", encoding="utf-8")
    app = FastAPI()
    app.include_router(health_router, prefix="/api")
    assert attach_frontend(app, tmp_path) is True
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        health = await client.get("/api/health")
        missing = await client.get("/devices")

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert "pagina" in missing.text


def test_a_path_outside_the_frontend_returns_the_page(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text("pagina", encoding="utf-8")

    assert frontend_file(tmp_path, "../pyproject.toml") == index
    assert frontend_file(tmp_path, "manca") == index


async def test_a_missing_static_file_is_a_404_not_the_page(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("pagina", encoding="utf-8")
    icons = tmp_path / "icons"
    icons.mkdir()
    (icons / "icon-192.22471d62.png").write_bytes(b"\x89PNG")
    app = FastAPI()
    assert attach_frontend(app, tmp_path) is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        missing_icon = await client.get("/icons/icon-192.png")
        missing_asset = await client.get("/assets/index-vecchio.js")
        page = await client.get("/devices")

    assert missing_icon.status_code == 404
    assert missing_asset.status_code == 404
    assert page.status_code == 200
    assert "pagina" in page.text


def test_missing_frontend_is_skipped(tmp_path: Path) -> None:
    app = FastAPI()

    assert attach_frontend(app, tmp_path) is False


async def test_a_digested_icon_is_cached_for_good(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("pagina", encoding="utf-8")
    (tmp_path / "manifest.webmanifest").write_text("{}", encoding="utf-8")
    icons = tmp_path / "icons"
    icons.mkdir()
    (icons / "icon-192.22471d62.png").write_bytes(b"\x89PNG")
    app = FastAPI()
    assert attach_frontend(app, tmp_path) is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        icon = await client.get("/icons/icon-192.22471d62.png")
        manifest = await client.get("/manifest.webmanifest")

    assert icon.status_code == 200
    assert "immutable" in icon.headers["cache-control"]
    assert manifest.headers["cache-control"] == "no-store"


async def test_an_unversioned_file_keeps_the_plain_response(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("pagina", encoding="utf-8")
    (tmp_path / "favicon.svg").write_text("<svg></svg>", encoding="utf-8")
    app = FastAPI()
    assert attach_frontend(app, tmp_path) is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        icon = await client.get("/favicon.svg")

    assert "cache-control" not in icon.headers


@pytest.mark.parametrize("full_path", ["", "../secret", "/etc/passwd"])
def test_unsafe_frontend_paths_stay_on_the_page(tmp_path: Path, full_path: str) -> None:
    index = tmp_path / "index.html"
    index.write_text("pagina", encoding="utf-8")

    assert frontend_file(tmp_path, full_path) == index

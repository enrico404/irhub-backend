import json
import re
import socket
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.domain.settings import Settings

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]"})
_MEDIA_TYPES = {
    ".webmanifest": "application/manifest+json",
    ".js": "text/javascript",
}
# The installed phone app keeps the last page it opened. no-store stops the
# next copy from being saved; a new address is what drops the copy already saved.
_NO_STORE = {"Cache-Control": "no-store"}
# A name carrying its own content digest can be cached for good: a redrawn icon
# is published under a new name, never under the old one.
_IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}
_DIGESTED = re.compile(r"\.[0-9a-f]{8}\.(?:png|svg|ico)$")
# A client asks for these to render the page, never to navigate it, so a miss
# must stay a miss: handing back index.html would be HTML where a PNG belongs.
_STATIC = frozenset({".png", ".svg", ".ico", ".css", ".js", ".webmanifest", ".json", ".woff2"})


def default_frontend_dist() -> Path:
    return Path(__file__).resolve().parents[2] / "frontend" / "dist"


def attach_frontend(app: FastAPI, directory: Path | None = None) -> bool:
    root = (directory if directory is not None else default_frontend_dist()).resolve()
    index = root / "index.html"
    if not index.is_file():
        return False
    assets = root / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="frontend-assets")

    @app.get("/api/version", include_in_schema=False)
    def frontend_version() -> JSONResponse:
        return JSONResponse({"version": app_version(root)}, headers=_NO_STORE)

    @app.get("/", include_in_schema=False)
    def frontend_index() -> FileResponse:
        return frontend_response(index)

    @app.get("/{full_path:path}", include_in_schema=False)
    def frontend_page(full_path: str) -> FileResponse:
        path = frontend_file(root, full_path)
        if path == index and static_missing(full_path):
            raise HTTPException(status_code=404)
        return frontend_response(path)

    return True


def app_version(root: Path) -> str:
    """The version baked into this frontend build, or nothing when it is absent."""
    file = root / "version.json"
    if not file.is_file():
        return ""
    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return ""
    version = payload.get("version") if isinstance(payload, dict) else None
    if not isinstance(version, str):
        return ""
    return version.strip()


def static_missing(full_path: str) -> bool:
    """True when the request names a file the page embeds, not a page route."""
    return Path(full_path).suffix.lower() in _STATIC


def frontend_response(path: Path) -> FileResponse:
    media_type = _MEDIA_TYPES.get(path.suffix.lower())
    headers = None
    if path.name in {"index.html", "sw.js", "manifest.webmanifest", "version.json"}:
        headers = _NO_STORE
    elif _DIGESTED.search(path.name):
        headers = _IMMUTABLE
    if media_type is None and headers is None:
        return FileResponse(path)
    return FileResponse(path, media_type=media_type, headers=headers)


def frontend_file(root: Path, full_path: str) -> Path:
    index = root / "index.html"
    relative = Path(full_path)
    if not full_path or relative.is_absolute() or ".." in relative.parts:
        return index
    candidate = (root / relative).resolve()
    if candidate.is_file() and (candidate == root or root in candidate.parents):
        return candidate
    return index


def lan_addresses() -> list[str]:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.2)
        sock.connect(("192.0.2.1", 9))
        address = str(sock.getsockname()[0])
        sock.close()
    except OSError:
        return []
    if address.startswith("127."):
        return []
    return [address]


def browser_urls(host: str, port: int, detected: list[str] | None = None) -> list[str]:
    if host in _LOOPBACK_HOSTS:
        return [f"http://127.0.0.1:{port}"]
    if host not in _WILDCARD_HOSTS:
        return [f"http://{host}:{port}"]
    found = lan_addresses() if detected is None else detected
    if not found:
        return [f"http://127.0.0.1:{port}"]
    return [f"http://{item}:{port}" for item in found]


def announce(settings: Settings, *, frontend_ready: bool) -> None:
    urls = browser_urls(settings.host, settings.port)
    if not frontend_ready:
        print("Pagina non pronta. Dalla cartella frontend esegui: npm run build", flush=True)
        return
    if settings.host in _LOOPBACK_HOSTS:
        print(f"Solo questo computer: {urls[0]}", flush=True)
        print("Per aprire dal telefono, avvia senza HOST=127.0.0.1.", flush=True)
        return
    for url in urls:
        print(f"Dal telefono, stessa rete Wi-Fi: {url}", flush=True)

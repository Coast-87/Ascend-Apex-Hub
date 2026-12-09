from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

WEB_ROOT = Path(__file__).parent


def mount_dashboard(app: FastAPI) -> None:
    app.mount(
        "/manage/assets",
        StaticFiles(directory=WEB_ROOT / "assets"),
        name="manage-assets",
    )

    headers = {
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }

    @app.get("/", include_in_schema=False)
    def home() -> FileResponse:
        return FileResponse(WEB_ROOT / "home.html", headers=headers)

    @app.get("/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return FileResponse(WEB_ROOT / "login.html", headers=headers)

    @app.get("/manage", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(WEB_ROOT / "index.html", headers=headers)

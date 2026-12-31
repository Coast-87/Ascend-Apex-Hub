from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.auth import SESSION_COOKIE_NAME

WEB_ROOT = Path(__file__).parent

STRICT_CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def _security_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": STRICT_CSP,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


def mount_dashboard(app: FastAPI) -> None:
    app.mount(
        "/manage/assets",
        StaticFiles(directory=WEB_ROOT / "assets"),
        name="manage-assets",
    )

    headers = _security_headers()

    @app.get("/", include_in_schema=False)
    def root_redirect(request: Request) -> RedirectResponse:
        raw_session = request.cookies.get(SESSION_COOKIE_NAME, "")
        target = "/manage" if raw_session.startswith("aps_") else "/login"
        return RedirectResponse(url=target, status_code=302, headers=headers)

    @app.get("/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return FileResponse(WEB_ROOT / "login.html", headers=headers)

    @app.get("/join/{code}", include_in_schema=False)
    def join_page(code: str) -> FileResponse:
        _ = code
        return FileResponse(WEB_ROOT / "join.html", headers=headers)

    @app.get("/manage", include_in_schema=False)
    def dashboard() -> FileResponse:
        # Only the authenticated workspace needs the local CLI confirmation endpoint.
        page_headers = {
            **headers,
            "Content-Security-Policy": STRICT_CSP.replace(
                "connect-src 'self';",
                "connect-src 'self' http://127.0.0.1:17861/submit;",
            ),
        }
        return FileResponse(WEB_ROOT / "index.html", headers=page_headers)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(
            WEB_ROOT / "assets" / "favicon.ico",
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )

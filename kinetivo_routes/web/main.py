"""ASGI application factory."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from ..config import Settings
from ..security import ProxyHeadersMiddleware
from ..services import Context
from . import admin, api
from .common import LoginRequired, render

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")

API_DESCRIPTION = """
Download API for Kinetivo. Lists published Incyclist video routes and serves
their files (GPX, original Incyclist XML, Ogg Theora video, thumbnail,
elevation profile).

**Authentication:** every request needs `Authorization: Bearer <token>`.
Tokens are created per device in the admin UI.

**Downloading a route:** fetch `/api/v1/routes/{id}/package`, then download
every entry in `files` from its `url`. Downloads support `Range` (single
range), `If-Range` and `ETag` (= quoted SHA-256 of the file), so interrupted
downloads can resume. Verify each file against `sha256` and `size`. When a
route's `revision` grows, its files changed and should be fetched again.
"""


class SecurityHeaders(BaseHTTPMiddleware):
    def __init__(self, app, settings: Settings):
        super().__init__(app)
        self.settings = settings

    async def dispatch(self, request: Request, call_next):
        # Same-origin check for state-changing admin requests (in addition to
        # CSRF tokens and SameSite=Strict cookies).
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/admin"):
            origin = request.headers.get("origin")
            if origin and origin != "null":
                expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
                if origin.rstrip("/") != expected:
                    return PlainTextResponse("Cross-origin request rejected.", status_code=403)
        response = await call_next(request)
        h = response.headers
        h.setdefault("Content-Security-Policy", CSP)
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "DENY"
        h["Referrer-Policy"] = "no-referrer"
        h["Cross-Origin-Opener-Policy"] = "same-origin"
        h["Cross-Origin-Resource-Policy"] = "same-origin"
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        if request.url.scheme == "https" and self.settings.hsts_seconds > 0:
            h["Strict-Transport-Security"] = f"max-age={self.settings.hsts_seconds}; includeSubDomains"
        if request.url.path.startswith(("/admin", "/api")):
            h.setdefault("Cache-Control", "no-store")
        return response


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    ctx = Context.create(settings)
    app = FastAPI(
        title="Kinetivo Routes API", version="1.0.0", description=API_DESCRIPTION,
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    app.state.ctx = ctx

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if request.method == "GET" and "application/json" not in request.headers.get("accept", ""):
            return RedirectResponse("/admin/login", status_code=303)
        return JSONResponse({"error": "Nicht angemeldet."}, status_code=401)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        msg = exc.detail if isinstance(exc.detail, str) else "Fehler"
        if exc.status_code == 404 and msg == "Not Found":
            msg = "Seite nicht gefunden."
        return render(request, "error.html", exc.status_code, message=msg)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Invalid request."}, status_code=422)
        return render(request, "error.html", 422, message="Ungültige Eingabe.")

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    app.include_router(api.router)
    app.include_router(admin.router)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent.parent / "static")),
              name="static")
    app.add_middleware(SecurityHeaders, settings=settings)
    app.add_middleware(ProxyHeadersMiddleware, trusted=settings.trusted_proxies)
    return app

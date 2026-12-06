"""Shared web helpers: templates, admin session dependency, CSRF."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates

from .. import security
from ..services import STATUS_LABELS, Context

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _fmt_km(m) -> str:
    return "–" if m is None else f"{m / 1000:.1f}".replace(".", ",") + " km"


def _fmt_m(m) -> str:
    return "–" if m is None else f"{m:.0f} m"


def _fmt_dur(s) -> str:
    if not s:
        return "–"
    s = int(round(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _fmt_bytes(n) -> str:
    if n is None:
        return "–"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return (f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}").replace(".", ",")
        n /= 1024
    return str(n)


def _fmt_time(ts) -> str:
    if not ts:
        return "–"
    return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")


TEMPLATES.env.filters.update(km=_fmt_km, m=_fmt_m, dur=_fmt_dur, bytes=_fmt_bytes, time=_fmt_time)
TEMPLATES.env.globals["status_labels"] = STATUS_LABELS


class LoginRequired(Exception):
    pass


def ctx_of(request: Request) -> Context:
    return request.app.state.ctx


def is_secure(request: Request) -> bool:
    return request.app.state.ctx.settings.cookie_secure


def session_cookie_name(request: Request) -> str:
    return "__Host-kr_session" if is_secure(request) else "kr_session"


def login_cookie_name(request: Request) -> str:
    return "__Host-kr_login" if is_secure(request) else "kr_login"


def set_cookie(request: Request, response, name: str, value: str, max_age: int | None) -> None:
    response.set_cookie(name, value, max_age=max_age, path="/", secure=is_secure(request),
                        httponly=True, samesite="strict")


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def current_session(request: Request):
    ctx = ctx_of(request)
    return security.load_session(ctx.db, request.cookies.get(session_cookie_name(request)))


def require_admin(request: Request):
    """Dependency for every admin page: full (not MFA-pending) session."""
    sess = current_session(request)
    if sess is None or sess["mfa_pending"]:
        raise LoginRequired()
    request.state.session = sess
    return sess


def check_csrf(request: Request, sess, token: str | None) -> None:
    if not token or not security.consteq(token, sess["csrf_token"]):
        raise HTTPException(403, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")


def render(request: Request, template: str, status_code: int = 200, **context):
    sess = getattr(request.state, "session", None)
    context.setdefault("session", sess)
    context["csrf_token"] = sess["csrf_token"] if sess is not None else ""
    return TEMPLATES.TemplateResponse(request, template, context, status_code=status_code,
                                      headers={"Cache-Control": "no-store"})


def new_login_csrf() -> str:
    return secrets.token_urlsafe(32)

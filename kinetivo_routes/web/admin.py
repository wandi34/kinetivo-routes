"""Server-rendered admin UI (German)."""

from __future__ import annotations

import base64
import io
import json
import re
import time
from urllib.parse import quote

import segno
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .. import security
from ..parsing import ParseError, clean_text
from ..services import VIDEO_EXTS, create_route, delete_route, inspect_zip, request_transcode, route_files
from ..media import video_type_ok
from ..uploads import (
    UploadError, completed_upload, create_upload, delete_upload, get_upload, upload_path, write_chunk,
)
from .common import (
    check_csrf, client_ip, ctx_of, login_cookie_name, new_login_csrf, render, require_admin,
    session_cookie_name, set_cookie,
)
from .ranges import file_response

router = APIRouter(include_in_schema=False)

_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_URL_RE = re.compile(r"^https?://[^\s<>\"']+$")


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _get_route(request: Request, route_id: str):
    if not re.fullmatch(r"[a-f0-9]{32}", route_id):
        raise HTTPException(404)
    row = ctx_of(request).db.one("SELECT * FROM routes WHERE id = ?", (route_id,))
    if row is None:
        raise HTTPException(404, "Strecke nicht gefunden.")
    return row


# --- login ------------------------------------------------------------------------


@router.get("/")
def root():
    return _redirect("/admin")


@router.get("/admin/login")
def login_form(request: Request, error: str = ""):
    token = new_login_csrf()
    resp = render(request, "login.html", login_csrf=token, error=error)
    set_cookie(request, resp, login_cookie_name(request), token, 3600)
    return resp


def _login_csrf_ok(request: Request, token: str) -> bool:
    cookie = request.cookies.get(login_cookie_name(request))
    return bool(cookie and token and security.consteq(cookie, token))


@router.post("/admin/login")
def login(request: Request, username: str = Form(..., max_length=64), password: str = Form(..., max_length=1024),
          csrf_token: str = Form("")):
    ctx = ctx_of(request)
    if not _login_csrf_ok(request, csrf_token):
        return login_form(request, error="Sitzung abgelaufen, bitte erneut versuchen.")
    ip = client_ip(request)
    if security.login_blocked(ctx.db, username, ip, ctx.settings):
        resp = login_form(request, error="Zu viele Fehlversuche. Bitte später erneut versuchen.")
        resp.status_code = 429
        return resp
    user = ctx.db.one("SELECT * FROM users WHERE username = ?", (username.strip(),))
    ok = security.verify_password(user["password_hash"] if user else None, password)
    security.record_login(ctx.db, username.strip(), ip, ok)
    if not ok:
        resp = login_form(request, error="Benutzername oder Passwort ist falsch.")
        resp.status_code = 401
        return resp
    # Fresh session id on every login (no fixation); old one dropped.
    security.delete_session(ctx.db, request.cookies.get(session_cookie_name(request)))
    pending = bool(user["totp_enabled"])
    token = security.create_session(ctx.db, user["id"], ctx.settings.session_hours, mfa_pending=pending)
    resp = _redirect("/admin/login/totp" if pending else "/admin")
    set_cookie(request, resp, session_cookie_name(request), token,
               600 if pending else ctx.settings.session_hours * 3600)
    resp.delete_cookie(login_cookie_name(request), path="/")
    return resp


def _pending_session(request: Request):
    sess = security.load_session(ctx_of(request).db, request.cookies.get(session_cookie_name(request)))
    if sess is None or not sess["mfa_pending"]:
        return None
    return sess


@router.get("/admin/login/totp")
def totp_form(request: Request, error: str = ""):
    sess = _pending_session(request)
    if sess is None:
        return _redirect("/admin/login")
    return render(request, "totp.html", error=error, pending_csrf=sess["csrf_token"])


@router.post("/admin/login/totp")
def totp_submit(request: Request, code: str = Form(..., max_length=12), csrf_token: str = Form("")):
    ctx = ctx_of(request)
    sess = _pending_session(request)
    if sess is None:
        return _redirect("/admin/login")
    check_csrf(request, sess, csrf_token)
    ip = client_ip(request)
    if security.login_blocked(ctx.db, sess["username"], ip, ctx.settings):
        return render(request, "totp.html", 429, error="Zu viele Fehlversuche.", pending_csrf=sess["csrf_token"])
    user = ctx.db.one("SELECT * FROM users WHERE id = ?", (sess["user_id"],))
    ok = security.verify_totp(ctx.db, user["id"], user["totp_secret"], code, user["totp_last_step"])
    security.record_login(ctx.db, user["username"], ip, ok)
    if not ok:
        return render(request, "totp.html", 401, error="Code ist ungültig.", pending_csrf=sess["csrf_token"])
    token = security.upgrade_session(ctx.db, request.cookies.get(session_cookie_name(request)),
                                     ctx.settings.session_hours)
    resp = _redirect("/admin")
    set_cookie(request, resp, session_cookie_name(request), token, ctx.settings.session_hours * 3600)
    return resp


@router.post("/admin/logout")
def logout(request: Request, csrf_token: str = Form(""), sess=Depends(require_admin)):
    check_csrf(request, sess, csrf_token)
    security.delete_session(ctx_of(request).db, request.cookies.get(session_cookie_name(request)))
    resp = _redirect("/admin/login")
    resp.delete_cookie(session_cookie_name(request), path="/")
    return resp


# --- routes ------------------------------------------------------------------------


@router.get("/admin")
def route_list(request: Request, sess=Depends(require_admin)):
    ctx = ctx_of(request)
    routes = ctx.db.all(
        "SELECT r.*, (SELECT progress FROM jobs j WHERE j.route_id = r.id AND j.status = 'running'"
        " ORDER BY id DESC LIMIT 1) AS progress FROM routes r ORDER BY r.created_at DESC")
    return render(request, "routes.html", routes=routes)


@router.get("/admin/routes/new")
def route_new(request: Request, sess=Depends(require_admin)):
    s = ctx_of(request).settings
    return render(request, "route_new.html", max_upload=s.max_upload_bytes, chunk=min(32 * 1024**2, s.max_chunk_bytes),
                  video_exts=",".join("." + e for e in sorted(VIDEO_EXTS)))


@router.post("/admin/routes")
def route_create(request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                 mode: str = Form(...), xml_upload: str = Form(""), gpx_upload: str = Form(""),
                 video_upload: str = Form(""), zip_upload: str = Form("")):
    check_csrf(request, sess, csrf_token)
    ctx = ctx_of(request)
    uid = sess["user_id"]
    try:
        if mode == "zip":
            z = completed_upload(ctx, zip_upload, uid, {"zip"})
            contents = inspect_zip(upload_path(ctx, z["id"]), ctx.settings.max_upload_bytes)
            route_id = create_route(ctx, contents.xml_bytes, contents.xml_name, contents.gpx_bytes,
                                    {"source": "zip", "upload_id": z["id"], "member": contents.video_member,
                                     "filename": contents.video_member.rsplit("/", 1)[-1]})
        elif mode == "files":
            x = completed_upload(ctx, xml_upload, uid, {"xml"})
            g = completed_upload(ctx, gpx_upload, uid, {"gpx"})
            v = completed_upload(ctx, video_upload, uid, VIDEO_EXTS)
            with open(upload_path(ctx, v["id"]), "rb") as f:
                head = f.read(16)
            if not video_type_ok(v["filename"], head):
                raise ParseError(f"{v['filename']} ist kein unterstütztes Videoformat.")
            xml_bytes = upload_path(ctx, x["id"]).read_bytes()
            gpx_bytes = upload_path(ctx, g["id"]).read_bytes()
            route_id = create_route(ctx, xml_bytes, x["filename"], gpx_bytes,
                                    {"source": "upload", "upload_id": v["id"], "filename": v["filename"]})
            delete_upload(ctx, x["id"])
            delete_upload(ctx, g["id"])
        else:
            raise HTTPException(400)
    except (ParseError, UploadError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"route_id": route_id, "url": f"/admin/routes/{route_id}"})


def _infos_to_text(infos_json: str) -> str:
    lines = []
    for i in json.loads(infos_json):
        d = i["distance_m"]
        parts = [f"{d:g}"] + [f"{k}: {v}".replace("\n", "\\n") for k, v in i["texts"].items()]
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _text_to_infos(text: str) -> list[dict]:
    infos = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        try:
            d = float(parts[0].replace(",", "."))
        except ValueError:
            raise ValueError(f"Infotexte, Zeile {n}: Distanz fehlt oder ist keine Zahl.")
        if not (0 <= d <= 1e7):
            raise ValueError(f"Infotexte, Zeile {n}: Distanz außerhalb des gültigen Bereichs.")
        texts = {}
        for p in parts[1:]:
            lang, sep, value = p.partition(":")
            lang = lang.strip().lower()
            if not sep or not re.fullmatch(r"[a-z]{2,3}", lang):
                raise ValueError(f"Infotexte, Zeile {n}: erwartet 'sprache: text'.")
            texts[lang] = clean_text(value)[:1000]
        infos.append({"distance_m": d, "texts": texts})
    infos.sort(key=lambda i: i["distance_m"])
    return infos


@router.get("/admin/routes/{route_id}")
def route_detail(route_id: str, request: Request, sess=Depends(require_admin), error: str = "", saved: str = ""):
    ctx = ctx_of(request)
    route = _get_route(request, route_id)
    jobs = ctx.db.all("SELECT * FROM jobs WHERE route_id = ? ORDER BY id DESC LIMIT 10", (route_id,))
    return render(request, "route_detail.html", route=route, jobs=jobs, files=route_files(ctx, route_id),
                  infos_text=_infos_to_text(route["infos_json"]), error=error, saved=saved)


@router.post("/admin/routes/{route_id}")
def route_update(route_id: str, request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                 title: str = Form(..., max_length=200), country: str = Form("", max_length=2),
                 description: str = Form("", max_length=5000), source_name: str = Form("", max_length=200),
                 source_url: str = Form("", max_length=500), license: str = Form("", max_length=100),
                 attribution: str = Form("", max_length=2000), infos: str = Form("", max_length=50000)):
    check_csrf(request, sess, csrf_token)
    ctx = ctx_of(request)
    route = _get_route(request, route_id)
    country = country.strip().upper()
    source_url = source_url.strip()
    try:
        if not title.strip():
            raise ValueError("Titel darf nicht leer sein.")
        if country and not _COUNTRY_RE.match(country):
            raise ValueError("Land: bitte zweistelligen ISO-Code angeben (z. B. FR).")
        if source_url and not _URL_RE.match(source_url):
            raise ValueError("Quelle-URL muss mit http:// oder https:// beginnen.")
        info_list = _text_to_infos(infos)
        if route["published"] and (not license.strip() or not attribution.strip()):
            raise ValueError("Veröffentlichte Strecken brauchen Lizenz und Namensnennung.")
    except ValueError as exc:
        return render(request, "route_detail.html", 400, route=route,
                      jobs=ctx.db.all("SELECT * FROM jobs WHERE route_id = ? ORDER BY id DESC LIMIT 10", (route_id,)),
                      files=route_files(ctx, route_id), infos_text=infos, error=str(exc), saved="")
    ctx.db.run(
        "UPDATE routes SET title=?, country=?, description=?, source_name=?, source_url=?, license=?,"
        " attribution=?, infos_json=?, updated_at=? WHERE id=?",
        (title.strip(), country, description.strip(), source_name.strip(), source_url, license.strip(),
         attribution.strip(), json.dumps(info_list, ensure_ascii=False), time.time(), route_id),
    )
    return _redirect(f"/admin/routes/{route_id}?saved=1")


@router.post("/admin/routes/{route_id}/publish")
def route_publish(route_id: str, request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                  publish: int = Form(...)):
    check_csrf(request, sess, csrf_token)
    route = _get_route(request, route_id)
    if publish:
        if route["status"] != "ready":
            return _redirect(f"/admin/routes/{route_id}?error=" + quote("Erst nach erfolgreicher Transkodierung veröffentlichen."))
        if not route["license"] or not route["attribution"]:
            return _redirect(f"/admin/routes/{route_id}?error=Bitte+zuerst+Lizenz+und+Namensnennung+eintragen.")
    ctx_of(request).db.run("UPDATE routes SET published = ?, updated_at = ? WHERE id = ?",
                           (1 if publish else 0, time.time(), route_id))
    return _redirect(f"/admin/routes/{route_id}")


@router.post("/admin/routes/{route_id}/transcode")
def route_transcode(route_id: str, request: Request, sess=Depends(require_admin), csrf_token: str = Form("")):
    check_csrf(request, sess, csrf_token)
    route = _get_route(request, route_id)
    ctx = ctx_of(request)
    if "original" not in route_files(ctx, route_id):
        return _redirect(f"/admin/routes/{route_id}?error=Originalvideo+fehlt.")
    request_transcode(ctx, route["id"])
    return _redirect(f"/admin/routes/{route_id}")


@router.get("/admin/routes/{route_id}/delete")
def route_delete_confirm(route_id: str, request: Request, sess=Depends(require_admin)):
    return render(request, "route_delete.html", route=_get_route(request, route_id))


@router.post("/admin/routes/{route_id}/delete")
def route_delete(route_id: str, request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                 confirm: str = Form("")):
    check_csrf(request, sess, csrf_token)
    route = _get_route(request, route_id)
    if confirm != "yes":
        return _redirect(f"/admin/routes/{route_id}/delete")
    delete_route(ctx_of(request), route["id"])
    return _redirect("/admin")


@router.get("/admin/routes/{route_id}/status")
def route_status(route_id: str, request: Request, sess=Depends(require_admin)):
    route = _get_route(request, route_id)
    job = ctx_of(request).db.one(
        "SELECT kind, status, progress, message FROM jobs WHERE route_id = ? ORDER BY id DESC LIMIT 1", (route_id,))
    return JSONResponse({"status": route["status"], "message": route["status_message"],
                         "job": dict(job) if job else None}, headers={"Cache-Control": "no-store"})


@router.api_route("/admin/routes/{route_id}/files/{role}", methods=["GET", "HEAD"])
def route_file(route_id: str, role: str, request: Request, sess=Depends(require_admin)):
    _get_route(request, route_id)
    ctx = ctx_of(request)
    row = route_files(ctx, route_id).get(role)
    if row is None:
        raise HTTPException(404)
    return file_response(request, ctx.storage, row, cache="private, no-store")


# --- uploads (JSON, used by static/upload.js) ---------------------------------------


def _upload_error(exc: UploadError) -> JSONResponse:
    body = {"error": str(exc)}
    if exc.received is not None:
        body["received"] = exc.received
    return JSONResponse(body, status_code=exc.status)


@router.post("/admin/uploads")
async def upload_create(request: Request, sess=Depends(require_admin)):
    check_csrf(request, sess, request.headers.get("x-csrf-token"))
    try:
        data = await request.json()
        info = create_upload(ctx_of(request), sess["user_id"], str(data.get("filename", "")), int(data.get("size", 0)))
    except UploadError as exc:
        return _upload_error(exc)
    except (ValueError, TypeError):
        return JSONResponse({"error": "Ungültige Anfrage."}, status_code=400)
    return JSONResponse(info, status_code=201)


@router.get("/admin/uploads/{upload_id}")
def upload_status(upload_id: str, request: Request, sess=Depends(require_admin)):
    try:
        row = get_upload(ctx_of(request), upload_id)
    except UploadError as exc:
        return _upload_error(exc)
    if row["user_id"] != sess["user_id"]:
        return JSONResponse({"error": "Unbekannter Upload."}, status_code=404)
    return JSONResponse({"id": row["id"], "filename": row["filename"], "size": row["size"],
                         "received": row["received"]}, headers={"Cache-Control": "no-store"})


@router.put("/admin/uploads/{upload_id}")
async def upload_chunk(upload_id: str, offset: int, request: Request, sess=Depends(require_admin)):
    check_csrf(request, sess, request.headers.get("x-csrf-token"))
    ctx = ctx_of(request)
    try:
        row = get_upload(ctx, upload_id)
        if row["user_id"] != sess["user_id"]:
            raise UploadError("Unbekannter Upload.", 404)
        received = await write_chunk(ctx, upload_id, offset, request.stream())
    except UploadError as exc:
        return _upload_error(exc)
    return JSONResponse({"received": received, "size": row["size"]})


# --- API tokens ------------------------------------------------------------------------


@router.get("/admin/tokens")
def tokens(request: Request, sess=Depends(require_admin), error: str = ""):
    rows = ctx_of(request).db.all("SELECT * FROM api_tokens ORDER BY revoked_at IS NOT NULL, created_at DESC")
    return render(request, "tokens.html", tokens=rows, new_token=None, error=error)


@router.post("/admin/tokens")
def token_create(request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                 name: str = Form(..., max_length=100)):
    check_csrf(request, sess, csrf_token)
    ctx = ctx_of(request)
    try:
        _, token = security.create_api_token(ctx.db, name)
    except ValueError as exc:
        return _redirect("/admin/tokens?error=" + quote(str(exc)))
    rows = ctx.db.all("SELECT * FROM api_tokens ORDER BY revoked_at IS NOT NULL, created_at DESC")
    # Shown exactly once, never stored in clear text.
    return render(request, "tokens.html", tokens=rows, new_token=token, new_name=name)


@router.post("/admin/tokens/{token_id}/revoke")
def token_revoke(token_id: int, request: Request, sess=Depends(require_admin), csrf_token: str = Form("")):
    check_csrf(request, sess, csrf_token)
    ctx_of(request).db.run("UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                           (time.time(), token_id))
    return _redirect("/admin/tokens")


# --- account: password and TOTP -------------------------------------------------------------


def _account(request: Request, sess, status_code=200, **extra):
    user = ctx_of(request).db.one("SELECT * FROM users WHERE id = ?", (sess["user_id"],))
    return render(request, "account.html", status_code, user=user, **extra)


@router.get("/admin/account")
def account(request: Request, sess=Depends(require_admin), msg: str = ""):
    return _account(request, sess, msg=msg)


@router.post("/admin/account/password")
def account_password(request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                     current: str = Form(..., max_length=1024), new: str = Form(..., max_length=1024),
                     repeat: str = Form(..., max_length=1024)):
    check_csrf(request, sess, csrf_token)
    ctx = ctx_of(request)
    user = ctx.db.one("SELECT * FROM users WHERE id = ?", (sess["user_id"],))
    if not security.verify_password(user["password_hash"], current):
        return _account(request, sess, 400, error="Aktuelles Passwort ist falsch.")
    if new != repeat:
        return _account(request, sess, 400, error="Die neuen Passwörter stimmen nicht überein.")
    try:
        security.set_password(ctx.db, user["id"], new)  # also ends all sessions
    except ValueError as exc:
        return _account(request, sess, 400, error=str(exc))
    resp = _redirect("/admin/login")
    resp.delete_cookie(session_cookie_name(request), path="/")
    return resp


@router.post("/admin/account/totp/start")
def totp_start(request: Request, sess=Depends(require_admin), csrf_token: str = Form("")):
    check_csrf(request, sess, csrf_token)
    ctx = ctx_of(request)
    user = ctx.db.one("SELECT * FROM users WHERE id = ?", (sess["user_id"],))
    if user["totp_enabled"]:
        return _redirect("/admin/account")
    secret = security.new_totp_secret()
    ctx.db.run("UPDATE users SET totp_secret = ? WHERE id = ?", (secret, user["id"]))
    uri = security.totp_uri(secret, user["username"])
    buf = io.BytesIO()
    segno.make(uri, error="m").save(buf, kind="svg", scale=5, xmldecl=False, svgns=True)
    qr = "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
    return _account(request, sess, totp_secret=secret, totp_qr=qr)


@router.post("/admin/account/totp/confirm")
def totp_confirm(request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                 code: str = Form(..., max_length=12)):
    check_csrf(request, sess, csrf_token)
    ctx = ctx_of(request)
    user = ctx.db.one("SELECT * FROM users WHERE id = ?", (sess["user_id"],))
    if user["totp_enabled"] or not user["totp_secret"]:
        return _redirect("/admin/account")
    if not security.verify_totp(ctx.db, user["id"], user["totp_secret"], code, user["totp_last_step"]):
        return _account(request, sess, 400, error="Code ist ungültig. Bitte die Einrichtung neu starten.")
    ctx.db.run("UPDATE users SET totp_enabled = 1 WHERE id = ?", (user["id"],))
    return _redirect("/admin/account?msg=Zwei-Faktor-Anmeldung+ist+aktiv.")


@router.post("/admin/account/totp/disable")
def totp_disable(request: Request, sess=Depends(require_admin), csrf_token: str = Form(""),
                 password: str = Form(..., max_length=1024), code: str = Form(..., max_length=12)):
    check_csrf(request, sess, csrf_token)
    ctx = ctx_of(request)
    user = ctx.db.one("SELECT * FROM users WHERE id = ?", (sess["user_id"],))
    if not (security.verify_password(user["password_hash"], password)
            and security.verify_totp(ctx.db, user["id"], user["totp_secret"], code, user["totp_last_step"])):
        return _account(request, sess, 400, error="Passwort oder Code ist falsch.")
    ctx.db.run("UPDATE users SET totp_enabled = 0, totp_secret = NULL WHERE id = ?", (user["id"],))
    return _redirect("/admin/account?msg=Zwei-Faktor-Anmeldung+ist+deaktiviert.")


@router.get("/admin/api")
def api_docs(request: Request, sess=Depends(require_admin)):
    return Response(json.dumps(request.app.openapi(), ensure_ascii=False, indent=2),
                    media_type="application/json", headers={"Cache-Control": "no-store"})

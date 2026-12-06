"""Command line: server, worker and admin tasks.

    kinetivo-routes serve
    kinetivo-routes worker
    kinetivo-routes create-admin --username NAME [--password-stdin]
    kinetivo-routes reset-password --username NAME [--password-stdin]
    kinetivo-routes disable-totp --username NAME
    kinetivo-routes create-token NAME
    kinetivo-routes import-dir DIR
    kinetivo-routes export-openapi FILE
    kinetivo-routes backup-db FILE
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
from pathlib import Path

from . import security
from .config import Settings
from .media import video_type_ok
from .parsing import ParseError, parse_incyclist_xml
from .services import Context, create_route


def _read_password(args) -> str:
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\n")
    pw = getpass.getpass("Neues Passwort: ")
    if pw != getpass.getpass("Passwort wiederholen: "):
        raise SystemExit("Passwörter stimmen nicht überein.")
    return pw


def bootstrap_admin(ctx: Context) -> None:
    """Create the first admin from KR_BOOTSTRAP_ADMIN_* if no user exists yet."""
    user = os.environ.get("KR_BOOTSTRAP_ADMIN_USERNAME", "").strip()
    pw = os.environ.get("KR_BOOTSTRAP_ADMIN_PASSWORD", "")
    if not user or not pw:
        return
    if ctx.db.one("SELECT 1 FROM users LIMIT 1"):
        logging.warning("KR_BOOTSTRAP_ADMIN_* is set but users exist already; ignored. Remove it from .env.")
        return
    security.create_user(ctx.db, user, pw)
    logging.warning("Created admin %r from KR_BOOTSTRAP_ADMIN_*. Remove the password from .env now.", user)


def cmd_serve(args, settings: Settings) -> None:
    import uvicorn

    ctx = Context.create(settings)
    bootstrap_admin(ctx)
    if not ctx.db.one("SELECT 1 FROM users LIMIT 1"):
        logging.warning("No admin user yet. Create one: docker compose exec web kinetivo-routes create-admin --username NAME")
    uvicorn.run("kinetivo_routes.web.main:create_app", factory=True, host=args.host, port=args.port,
                proxy_headers=False, server_header=False, log_level=settings.log_level,
                timeout_keep_alive=30)


def cmd_worker(args, settings: Settings) -> None:
    from .worker import main_loop

    main_loop(Context.create(settings))


def cmd_create_admin(args, settings: Settings) -> None:
    ctx = Context.create(settings)
    try:
        security.create_user(ctx.db, args.username, _read_password(args))
    except ValueError as exc:
        raise SystemExit(str(exc))
    print(f"Admin {args.username!r} angelegt.")


def cmd_reset_password(args, settings: Settings) -> None:
    ctx = Context.create(settings)
    row = ctx.db.one("SELECT id FROM users WHERE username = ?", (args.username,))
    if row is None:
        raise SystemExit("Benutzer nicht gefunden.")
    try:
        security.set_password(ctx.db, row["id"], _read_password(args))
    except ValueError as exc:
        raise SystemExit(str(exc))
    print("Passwort geändert, alle Sitzungen beendet.")


def cmd_disable_totp(args, settings: Settings) -> None:
    ctx = Context.create(settings)
    n = ctx.db.run("UPDATE users SET totp_enabled = 0, totp_secret = NULL WHERE username = ?", (args.username,))
    print("Zwei-Faktor-Anmeldung deaktiviert." if n else "Benutzer nicht gefunden.")


def cmd_create_token(args, settings: Settings) -> None:
    ctx = Context.create(settings)
    _, token = security.create_api_token(ctx.db, args.name)
    print(token)


def cmd_import_dir(args, settings: Settings) -> None:
    """Import an Incyclist folder that is already on the server (e.g. the
    read-only /import mount). The video is copied by the worker."""
    ctx = Context.create(settings)
    d = Path(args.dir).resolve()
    xmls = sorted(p for p in d.iterdir() if p.suffix.lower() == ".xml")
    if not xmls:
        raise SystemExit("Keine .xml-Datei im Verzeichnis.")
    for xml in xmls:
        data = xml.read_bytes()
        try:
            meta = parse_incyclist_xml(data, xml.name)
        except ParseError as exc:
            print(f"{xml.name}: übersprungen ({exc})")
            continue
        gpx = (d / meta.gpx_file).resolve()
        video = (d / meta.video_file).resolve()
        for p in (gpx, video):
            if d not in p.parents or not p.is_file():
                raise SystemExit(f"{xml.name}: Datei fehlt oder liegt außerhalb: {p}")
        with open(video, "rb") as f:
            if not video_type_ok(video.name, f.read(16)):
                raise SystemExit(f"{video.name}: kein unterstütztes Videoformat.")
        route_id = create_route(ctx, data, xml.name, gpx.read_bytes(),
                                {"source": "path", "path": str(video), "filename": video.name})
        print(f"{xml.name}: Strecke {route_id} angelegt, Video wird vom Worker übernommen.")


def cmd_export_openapi(args, settings: Settings) -> None:
    from .web.main import create_app

    spec = create_app(settings).openapi()
    Path(args.file).write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n")
    print(f"OpenAPI geschrieben: {args.file}")


def cmd_backup_db(args, settings: Settings) -> None:
    """Consistent online copy of the SQLite database (safe while running)."""
    import sqlite3

    src = sqlite3.connect(str(settings.db_path))
    dst = sqlite3.connect(args.file)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    print(f"Datenbank gesichert: {args.file}")


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="kinetivo-routes")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8000)
    s.set_defaults(fn=cmd_serve)
    sub.add_parser("worker").set_defaults(fn=cmd_worker)
    for name, fn in (("create-admin", cmd_create_admin), ("reset-password", cmd_reset_password)):
        s = sub.add_parser(name)
        s.add_argument("--username", required=True)
        s.add_argument("--password-stdin", action="store_true")
        s.set_defaults(fn=fn)
    s = sub.add_parser("disable-totp")
    s.add_argument("--username", required=True)
    s.set_defaults(fn=cmd_disable_totp)
    s = sub.add_parser("create-token")
    s.add_argument("name")
    s.set_defaults(fn=cmd_create_token)
    s = sub.add_parser("import-dir")
    s.add_argument("dir")
    s.set_defaults(fn=cmd_import_dir)
    s = sub.add_parser("export-openapi")
    s.add_argument("file")
    s.set_defaults(fn=cmd_export_openapi)
    s = sub.add_parser("backup-db")
    s.add_argument("file")
    s.set_defaults(fn=cmd_backup_db)
    args = p.parse_args(argv)
    args.fn(args, Settings.from_env())


if __name__ == "__main__":
    main()

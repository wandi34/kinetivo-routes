"""Background worker: imports videos, renders previews and transcodes to
Ogg Theora. One job at a time; jobs live in the SQLite ``jobs`` table."""

from __future__ import annotations

import json
import logging
import shutil
import signal
import time

from . import media
from .parsing import ParseError
from .services import Context, enqueue, extract_member, store_file
from .uploads import cleanup_stale, delete_upload, upload_path

log = logging.getLogger("kinetivo_routes.worker")


class Cancelled(Exception):
    pass


def claim_job(ctx: Context):
    with ctx.db.tx() as c:
        row = c.execute("SELECT * FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        c.execute("UPDATE jobs SET status = 'running', started_at = ?, message = '' WHERE id = ?",
                  (time.time(), row["id"]))
    return row


def recover(ctx: Context) -> None:
    """A job left 'running' belongs to a worker that died: run it again."""
    ctx.db.run("UPDATE jobs SET status = 'queued', progress = 0 WHERE status = 'running'")


def _set_route(ctx: Context, route_id: str, **fields) -> None:
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    ctx.db.run(f"UPDATE routes SET {cols} WHERE id = ?", (*fields.values(), route_id))


def _job_alive(ctx: Context, job_id: int) -> bool:
    row = ctx.db.one("SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,))
    return row is not None and not row["cancel_requested"]


def _finish(ctx: Context, job_id: int, status: str, message: str = "") -> None:
    ctx.db.run("UPDATE jobs SET status = ?, message = ?, finished_at = ?, progress = CASE WHEN ? = 'done'"
               " THEN 1 ELSE progress END WHERE id = ?", (status, message, time.time(), status, job_id))


def run_import(ctx: Context, job) -> None:
    route_id = job["route_id"]
    payload = json.loads(job["payload_json"])
    work = ctx.settings.work_dir / f"import-{job['id']}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        source = payload["source"]
        filename = payload["filename"]
        ext = filename.rsplit(".", 1)[-1].lower()
        video = work / f"original.{ext}"
        _set_route(ctx, route_id, status="importing", status_message="Video wird übernommen.")
        if source == "upload":
            src = upload_path(ctx, payload["upload_id"])
            shutil.move(str(src), video)
        elif source == "zip":
            zpath = upload_path(ctx, payload["upload_id"])
            extract_member(zpath, payload["member"], video, ctx.settings.max_upload_bytes)
        elif source == "path":
            shutil.copyfile(payload["path"], video)
        else:
            raise ValueError(f"unknown source {source}")
        with open(video, "rb") as f:
            if not media.video_type_ok(filename, f.read(16)):
                raise ParseError("Die Videodatei hat nicht das erwartete Format.")
        info = media.probe(video)
        if not _job_alive(ctx, job["id"]):
            raise Cancelled()
        duration = info.duration_s or 0
        thumb = work / "thumbnail.jpg"
        media.make_thumbnail(video, thumb, duration * 0.1)
        route = ctx.db.one("SELECT profile_json FROM routes WHERE id = ?", (route_id,))
        if route is None:
            raise Cancelled()
        profile_png = work / "profile.png"
        media.make_profile_png(json.loads(route["profile_json"]), profile_png)
        store_file(ctx, route_id, "original", filename, video, move=True)
        store_file(ctx, route_id, "thumbnail", "thumbnail.jpg", thumb, move=True)
        store_file(ctx, route_id, "profile", "profile.png", profile_png, move=True)
        _set_route(ctx, route_id, video_codec=info.codec, video_width=info.width,
                   video_height=info.height, video_duration_s=info.duration_s,
                   framerate=info.fps or None, status="transcoding",
                   status_message="Transkodierung eingeplant.")
        enqueue(ctx, route_id, "transcode")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if payload.get("upload_id"):
            delete_upload(ctx, payload["upload_id"])


def run_transcode(ctx: Context, job) -> None:
    route_id = job["route_id"]
    route = ctx.db.one("SELECT * FROM routes WHERE id = ?", (route_id,))
    orig = ctx.db.one("SELECT storage_key FROM route_files WHERE route_id = ? AND role = 'original'",
                      (route_id,))
    if route is None or orig is None:
        raise ParseError("Originalvideo fehlt.")
    _set_route(ctx, route_id, status="transcoding", status_message="Transkodierung läuft.")
    s = ctx.settings
    out = s.work_dir / f"transcode-{job['id']}.ogv"
    last = [0.0]

    def progress(frac: float) -> bool:
        if time.time() - last[0] > 2:
            last[0] = time.time()
            ctx.db.run("UPDATE jobs SET progress = ? WHERE id = ?", (frac, job["id"]))
            return _job_alive(ctx, job["id"])
        return True

    try:
        with ctx.storage.local_path(orig["storage_key"]) as src:
            media.transcode(src, out, route["video_duration_s"], quality=s.transcode_quality,
                            gop=s.transcode_gop, max_height=s.transcode_max_height,
                            threads=s.transcode_threads, on_progress=progress)
        if not _job_alive(ctx, job["id"]):
            raise Cancelled()
        had_video = ctx.db.one("SELECT 1 FROM route_files WHERE route_id = ? AND role = 'video'", (route_id,))
        safe_name = (route["name"] or "video") + ".ogv"
        store_file(ctx, route_id, "video", safe_name, out, move=True)
        ctx.db.run(
            "UPDATE routes SET status = 'ready', status_message = '', updated_at = ?,"
            " revision = revision + ? WHERE id = ?",
            (time.time(), 1 if had_video else 0, route_id),
        )
    finally:
        out.unlink(missing_ok=True)


HANDLERS = {"import": run_import, "transcode": run_transcode}


def run_one(ctx: Context) -> bool:
    job = claim_job(ctx)
    if job is None:
        return False
    log.info("job %s %s route %s started", job["id"], job["kind"], job["route_id"])
    t0 = time.time()
    try:
        if job["cancel_requested"]:
            raise Cancelled()
        HANDLERS[job["kind"]](ctx, job)
        _finish(ctx, job["id"], "done", f"Fertig in {time.time() - t0:.0f} s.")
        log.info("job %s done in %.1f s", job["id"], time.time() - t0)
    except Cancelled:
        _finish(ctx, job["id"], "cancelled", "Abgebrochen.")
    except (ParseError, media.MediaError, OSError, ValueError) as exc:
        if not _job_alive(ctx, job["id"]):
            _finish(ctx, job["id"], "cancelled", "Abgebrochen.")
        else:
            log.warning("job %s failed: %s", job["id"], exc)
            _finish(ctx, job["id"], "error", str(exc))
            _set_route(ctx, job["route_id"], status="error", status_message=str(exc)[:500])
    except Exception as exc:  # keep the worker alive
        log.exception("job %s crashed", job["id"])
        _finish(ctx, job["id"], "error", f"Interner Fehler: {type(exc).__name__}")
        _set_route(ctx, job["route_id"], status="error", status_message="Interner Fehler im Worker.")
    return True


def main_loop(ctx: Context) -> None:
    stop = [False]

    def handle(_sig, _frm):
        stop[0] = True

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    recover(ctx)
    log.info("worker started")
    last_cleanup = 0.0
    while not stop[0]:
        if time.time() - last_cleanup > 3600:
            cleanup_stale(ctx)
            last_cleanup = time.time()
        if not run_one(ctx):
            time.sleep(ctx.settings.worker_poll_seconds)
    log.info("worker stopped")


"""Resumable chunked uploads.

The browser creates an upload with the final size, then sends the file in
chunks of a few MiB with ``PUT ?offset=N``. Every request stays short, so
reverse-proxy timeouts and body limits never see a multi-GB request, and an
interrupted upload continues from ``received`` after ``GET``.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from pathlib import Path
from typing import AsyncIterator

from .services import VIDEO_EXTS, Context

ALLOWED_EXTS = {"xml", "gpx", "zip", *VIDEO_EXTS}
_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_locks: dict[str, asyncio.Lock] = {}


class UploadError(ValueError):
    def __init__(self, message: str, status: int = 400, received: int | None = None):
        super().__init__(message)
        self.status = status
        self.received = received


def clean_filename(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    base = re.sub(r"[^\w.\- ()+,äöüÄÖÜß]", "_", base)[:200]
    if not base or base.startswith("."):
        raise UploadError("Ungültiger Dateiname.")
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if ext not in ALLOWED_EXTS:
        raise UploadError(f"Dateityp .{ext} ist nicht erlaubt.")
    return base


def upload_path(ctx: Context, upload_id: str) -> Path:
    if not _ID_RE.match(upload_id):
        raise UploadError("Unbekannter Upload.", 404)
    return ctx.settings.upload_dir / f"{upload_id}.part"


def create_upload(ctx: Context, user_id: int, filename: str, size: int) -> dict:
    filename = clean_filename(filename)
    if size <= 0 or size > ctx.settings.max_upload_bytes:
        raise UploadError("Die Datei ist leer oder überschreitet die maximale Größe.", 413)
    upload_id = secrets.token_hex(16)
    upload_path(ctx, upload_id).touch()
    now = time.time()
    ctx.db.run(
        "INSERT INTO uploads (id, filename, size, received, user_id, created_at, updated_at)"
        " VALUES (?, ?, ?, 0, ?, ?, ?)",
        (upload_id, filename, size, user_id, now, now),
    )
    return {"id": upload_id, "filename": filename, "size": size, "received": 0}


def get_upload(ctx: Context, upload_id: str):
    upload_path(ctx, upload_id)
    row = ctx.db.one("SELECT * FROM uploads WHERE id = ?", (upload_id,))
    if row is None:
        raise UploadError("Unbekannter Upload.", 404)
    return row


async def write_chunk(ctx: Context, upload_id: str, offset: int, body: AsyncIterator[bytes]) -> int:
    lock = _locks.setdefault(upload_id, asyncio.Lock())
    if lock.locked():
        raise UploadError("Für diesen Upload läuft bereits ein Teilstück.", 409)
    async with lock:
        row = get_upload(ctx, upload_id)
        if offset != row["received"]:
            raise UploadError("Offset passt nicht zum Stand des Uploads.", 409, row["received"])
        limit = min(ctx.settings.max_chunk_bytes, row["size"] - offset)
        path = upload_path(ctx, upload_id)
        written = 0
        with open(path, "r+b") as f:
            f.seek(offset)
            async for block in body:
                written += len(block)
                if written > limit:
                    f.truncate(offset)
                    raise UploadError("Teilstück ist zu groß.", 413, offset)
                f.write(block)
            f.truncate(offset + written)
        received = offset + written
        ctx.db.run("UPDATE uploads SET received = ?, updated_at = ? WHERE id = ?",
                   (received, time.time(), upload_id))
    _locks.pop(upload_id, None)
    return received


def completed_upload(ctx: Context, upload_id: str, user_id: int, exts: set[str]):
    row = get_upload(ctx, upload_id)
    if row["user_id"] != user_id:
        raise UploadError("Unbekannter Upload.", 404)
    if row["received"] != row["size"]:
        raise UploadError(f"Upload von {row['filename']} ist noch nicht vollständig.")
    ext = row["filename"].rsplit(".", 1)[-1].lower()
    if ext not in exts:
        raise UploadError(f"{row['filename']}: falscher Dateityp an dieser Stelle.")
    return row


def delete_upload(ctx: Context, upload_id: str) -> None:
    try:
        upload_path(ctx, upload_id).unlink(missing_ok=True)
    except UploadError:
        return
    ctx.db.run("DELETE FROM uploads WHERE id = ?", (upload_id,))


def cleanup_stale(ctx: Context, max_age_s: float = 3 * 86400) -> int:
    """Remove uploads nobody touched for a while and that no job references."""
    rows = ctx.db.all("SELECT id FROM uploads WHERE updated_at < ?", (time.time() - max_age_s,))
    n = 0
    for r in rows:
        busy = ctx.db.one("SELECT 1 FROM jobs WHERE status IN ('queued','running') AND payload_json LIKE ?",
                          (f'%{r["id"]}%',))
        if not busy:
            delete_upload(ctx, r["id"])
            n += 1
    return n

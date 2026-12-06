"""Route import, file bookkeeping and the job queue."""

from __future__ import annotations

import json
import posixpath
import secrets
import stat
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .db import Database, init_db
from .media import video_type_ok
from .parsing import (
    IncyclistRoute, ParseError, gpx_stats, guess_license, parse_gpx, parse_incyclist_xml,
)
from .storage import Storage, make_storage, sha256_file

VIDEO_EXTS = {"mp4", "m4v", "mov", "mkv", "webm", "avi"}
MAX_ZIP_MEMBERS = 200
MAX_SMALL_MEMBER = 100 * 1024 * 1024

ROLE_TYPES = {
    "xml": "application/xml",
    "gpx": "application/gpx+xml",
    "video": "video/ogg",
    "original": "application/octet-stream",
    "thumbnail": "image/jpeg",
    "profile": "image/png",
}

STATUS_LABELS = {
    "importing": "Import läuft",
    "transcoding": "Transkodierung läuft",
    "ready": "Bereit",
    "error": "Fehler",
}


@dataclass
class Context:
    settings: Settings
    db: Database
    storage: Storage

    @classmethod
    def create(cls, settings: Settings) -> "Context":
        settings.ensure_dirs()
        init_db(settings.db_path)
        return cls(settings, Database(settings.db_path), make_storage(settings))


# --- zip archives -----------------------------------------------------------


def _safe_member_name(name: str) -> str:
    n = name.replace("\\", "/")
    if n.startswith("/") or (len(n) > 1 and n[1] == ":") or "\x00" in n:
        raise ParseError(f"ZIP: unzulässiger Pfad {name!r}.")
    parts = [p for p in n.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ParseError(f"ZIP: unzulässiger Pfad {name!r} (Zip-Slip).")
    return "/".join(parts)


@dataclass
class ZipContents:
    xml_name: str
    xml_bytes: bytes
    gpx_bytes: bytes
    video_member: str
    video_size: int


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        raise ParseError(f"ZIP: {info.filename} ist zu groß.")
    with zf.open(info) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ParseError(f"ZIP: {info.filename} ist größer als angegeben.")
    return data


def inspect_zip(path: Path, max_bytes: int) -> ZipContents:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ParseError("Die Datei ist kein gültiges ZIP-Archiv.") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_MEMBERS:
            raise ParseError("ZIP: zu viele Einträge.")
        members: dict[str, zipfile.ZipInfo] = {}
        total = 0
        for info in infos:
            name = _safe_member_name(info.filename)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ParseError(f"ZIP: symbolische Links sind nicht erlaubt ({info.filename}).")
            if info.flag_bits & 0x1:
                raise ParseError("ZIP: verschlüsselte Einträge werden nicht unterstützt.")
            if info.is_dir():
                continue
            total += info.file_size
            members[name] = info
        if total > max_bytes:
            raise ParseError("ZIP: entpackte Größe überschreitet das Limit.")
        xml_names = [n for n in members if n.lower().endswith(".xml") and "__MACOSX" not in n]
        errors = []
        for xml_name in sorted(xml_names, key=lambda n: (n.count("/"), n)):
            try:
                xml_bytes = _read_member(zf, members[xml_name], 2 * 1024 * 1024)
                route = parse_incyclist_xml(xml_bytes, posixpath.basename(xml_name))
            except ParseError as exc:
                errors.append(f"{xml_name}: {exc}")
                continue
            base = posixpath.dirname(xml_name)
            gpx_name = _find_member(members, base, route.gpx_file)
            video_name = _find_member(members, base, route.video_file)
            if not gpx_name or not video_name:
                errors.append(f"{xml_name}: GPX oder Video fehlt im Archiv.")
                continue
            gpx_bytes = _read_member(zf, members[gpx_name], MAX_SMALL_MEMBER)
            with zf.open(members[video_name]) as f:
                head = f.read(16)
            if not video_type_ok(video_name, head):
                raise ParseError(f"ZIP: {video_name} ist kein unterstütztes Videoformat.")
            return ZipContents(posixpath.basename(xml_name), xml_bytes, gpx_bytes, video_name,
                               members[video_name].file_size)
        raise ParseError("ZIP: keine passende Incyclist-XML gefunden. " + " ".join(errors))


def _find_member(members: dict, base: str, ref: str) -> str | None:
    cand = posixpath.normpath(posixpath.join(base, ref)) if base else ref
    if cand in members:
        return cand
    want = posixpath.basename(ref).lower()
    hits = [n for n in members if posixpath.basename(n).lower() == want]
    return hits[0] if len(hits) == 1 else None


def extract_member(zip_path: Path, member: str, dst: Path, max_bytes: int) -> None:
    """Copy one member to ``dst``. The destination is chosen by us, never by
    the archive, and the copy is bounded by the declared size."""
    with zipfile.ZipFile(zip_path) as zf:
        info = zf.getinfo(member) if member in zf.namelist() else None
        if info is None:
            for i in zf.infolist():
                if _safe_member_name(i.filename) == member:
                    info = i
                    break
        if info is None:
            raise ParseError("ZIP: Videoeintrag nicht gefunden.")
        limit = min(info.file_size, max_bytes)
        written = 0
        with zf.open(info) as src, open(dst, "wb") as out:
            while block := src.read(1024 * 1024):
                written += len(block)
                if written > limit:
                    raise ParseError("ZIP: Video ist größer als angegeben.")
                out.write(block)


# --- routes -------------------------------------------------------------------


def _store_bytes(ctx: Context, route_id: str, role: str, filename: str, data: bytes) -> None:
    tmp = ctx.settings.work_dir / f"{route_id}-{role}-{secrets.token_hex(4)}"
    tmp.write_bytes(data)
    store_file(ctx, route_id, role, filename, tmp, move=True)


def store_file(ctx: Context, route_id: str, role: str, filename: str, src: Path, move: bool) -> None:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    key = f"routes/{route_id}/{role}.{ext}"
    size = src.stat().st_size
    digest = sha256_file(src)
    ctx.storage.put_file(key, src, move=move)
    ctx.db.run(
        "INSERT INTO route_files (route_id, role, storage_key, filename, content_type, size, sha256, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(route_id, role) DO UPDATE SET"
        " storage_key=excluded.storage_key, filename=excluded.filename, content_type=excluded.content_type,"
        " size=excluded.size, sha256=excluded.sha256, created_at=excluded.created_at",
        (route_id, role, key, filename, ROLE_TYPES.get(role, "application/octet-stream"), size, digest,
         time.time()),
    )


def create_route(ctx: Context, xml_bytes: bytes, xml_name: str, gpx_bytes: bytes,
                 video_payload: dict) -> str:
    """Validate the small files now (so the admin sees errors immediately) and
    leave the video work to the worker."""
    meta: IncyclistRoute = parse_incyclist_xml(xml_bytes, xml_name)
    stats = gpx_stats(parse_gpx(gpx_bytes))
    lic = guess_license(meta.infos)
    route_id = uuid.uuid4().hex
    now = time.time()
    with ctx.db.tx() as c:
        c.execute(
            "INSERT INTO routes (id, source_id, name, title, country, distance_m, ascent_m, descent_m,"
            " min_ele_m, max_ele_m, start_lat, start_lon, point_count, gpx_duration_s, framerate,"
            " start_frame, end_frame, source_name, source_url, license, attribution, infos_json,"
            " profile_json, status, status_message, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (route_id, meta.source_id, meta.name, meta.title, meta.country, stats.distance_m,
             stats.ascent_m, stats.descent_m, stats.min_ele_m, stats.max_ele_m, stats.start_lat,
             stats.start_lon, stats.point_count, stats.duration_s, meta.framerate, meta.start_frame,
             meta.end_frame, lic.source_name, lic.source_url, lic.license, lic.attribution,
             json.dumps([i.as_dict() for i in meta.infos], ensure_ascii=False),
             json.dumps(stats.profile), "importing", "Warte auf den Import des Videos.", now, now),
        )
    _store_bytes(ctx, route_id, "xml", xml_name, xml_bytes)
    _store_bytes(ctx, route_id, "gpx", posixpath.basename(meta.gpx_file), gpx_bytes)
    enqueue(ctx, route_id, "import", video_payload)
    return route_id


def enqueue(ctx: Context, route_id: str, kind: str, payload: dict | None = None) -> int:
    return ctx.db.run(
        "INSERT INTO jobs (route_id, kind, status, payload_json, created_at) VALUES (?, ?, 'queued', ?, ?)",
        (route_id, kind, json.dumps(payload or {}), time.time()),
    )


def request_transcode(ctx: Context, route_id: str) -> None:
    with ctx.db.tx() as c:
        c.execute(
            "UPDATE jobs SET cancel_requested = 1 WHERE route_id = ? AND kind = 'transcode'"
            " AND status IN ('queued', 'running')",
            (route_id,),
        )
        c.execute("UPDATE jobs SET status = 'cancelled', finished_at = ? WHERE route_id = ?"
                  " AND kind = 'transcode' AND status = 'queued'", (time.time(), route_id))
        c.execute(
            "INSERT INTO jobs (route_id, kind, status, payload_json, created_at) VALUES (?, 'transcode', 'queued', '{}', ?)",
            (route_id, time.time()),
        )
        c.execute("UPDATE routes SET status = 'transcoding', status_message = 'Transkodierung eingeplant.',"
                  " updated_at = ? WHERE id = ?", (time.time(), route_id))


def delete_route(ctx: Context, route_id: str) -> None:
    with ctx.db.tx() as c:
        c.execute("UPDATE jobs SET cancel_requested = 1 WHERE route_id = ?", (route_id,))
        jobs = c.execute("SELECT payload_json FROM jobs WHERE route_id = ? AND kind = 'import'"
                         " AND status IN ('queued','running')", (route_id,)).fetchall()
        c.execute("DELETE FROM routes WHERE id = ?", (route_id,))
    for j in jobs:
        _drop_upload(ctx, json.loads(j["payload_json"]).get("upload_id"))
    ctx.storage.delete_prefix(f"routes/{route_id}")


def _drop_upload(ctx: Context, upload_id: str | None) -> None:
    if not upload_id:
        return
    from .uploads import delete_upload
    delete_upload(ctx, upload_id)


def route_files(ctx: Context, route_id: str) -> dict[str, dict]:
    rows = ctx.db.all("SELECT * FROM route_files WHERE route_id = ?", (route_id,))
    return {r["role"]: dict(r) for r in rows}

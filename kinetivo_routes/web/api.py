"""Download API for the Kinetivo app, version 1. Every endpoint requires an
API token (``Authorization: Bearer krt_...``)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .. import security
from ..services import route_files
from .common import ctx_of
from .ranges import file_response

PUBLIC_ROLES = ("gpx", "xml", "video", "thumbnail", "profile")
FileRole = Literal["gpx", "xml", "video", "thumbnail", "profile"]

bearer = HTTPBearer(auto_error=False, description="Per-device token from the admin UI (krt_...)")


def require_token(request: Request, cred: HTTPAuthorizationCredentials | None = Depends(bearer)):
    row = security.check_api_token(ctx_of(request).db, cred.credentials if cred else None)
    if row is None:
        raise HTTPException(401, "Invalid or missing API token.", headers={"WWW-Authenticate": "Bearer"})
    return row


router = APIRouter(prefix="/api/v1", tags=["routes"], dependencies=[Depends(require_token)])


class FileEntry(BaseModel):
    role: FileRole = Field(description="gpx, xml (original Incyclist file), video (Ogg Theora), thumbnail (JPEG), profile (PNG)")
    filename: str
    url: str = Field(description="Path of the download endpoint, relative to the server root")
    size: int
    sha256: str
    content_type: str


class InfoText(BaseModel):
    distance_m: float = Field(description="Route distance at which the text is shown")
    texts: dict[str, str] = Field(description="Text per language code (e.g. de, en); line breaks as \\n")


class License(BaseModel):
    license: str = Field(description="e.g. 'CC BY-NC-SA 4.0'")
    attribution: str
    source_name: str
    source_url: str


class VideoInfo(BaseModel):
    codec: Literal["theora"] = "theora"
    container: Literal["ogg"] = "ogg"
    width: int | None
    height: int | None
    fps: float | None
    duration_s: float | None
    source_codec: str | None = Field(description="Codec of the original upload, for information")


class RouteSummary(BaseModel):
    id: str
    revision: int = Field(description="Increases when packaged files change; re-download if newer")
    updated_at: datetime
    title: str
    name: str
    country: str | None
    distance_m: float | None = Field(description="Computed from the GPX")
    ascent_m: float | None = Field(description="Computed from the GPX")
    descent_m: float | None
    duration_s: float | None = Field(description="Video duration")
    license: License
    thumbnail_url: str
    package_size: int = Field(description="Sum of all package files in bytes")


class RouteDetail(RouteSummary):
    source_id: str | None = Field(description="Incyclist route id from the XML")
    description: str
    min_ele_m: float | None
    max_ele_m: float | None
    start_lat: float | None
    start_lon: float | None
    framerate: float | None = Field(description="Frame rate from the Incyclist XML")
    start_frame: int | None
    end_frame: int | None
    video: VideoInfo
    infos: list[InfoText]
    profile: list[list[float]] = Field(description="Down-sampled elevation profile: [distance_m, elevation_m]")
    files: list[FileEntry]


class RouteList(BaseModel):
    routes: list[RouteSummary]


class PackageManifest(BaseModel):
    format: Literal["kinetivo-route-package"] = "kinetivo-route-package"
    format_version: Literal[1] = 1
    route: RouteDetail
    files: list[FileEntry]
    total_size: int


class TokenInfo(BaseModel):
    token_name: str
    api_version: Literal["1"] = "1"


def _files(ctx, route_id: str) -> list[FileEntry]:
    files = route_files(ctx, route_id)
    out = []
    for role in PUBLIC_ROLES:
        f = files.get(role)
        if f:
            out.append(FileEntry(role=role, filename=f["filename"], url=f"/api/v1/routes/{route_id}/files/{role}",
                                 size=f["size"], sha256=f["sha256"], content_type=f["content_type"]))
    return out


# Published routes stay available while a new transcode runs: the previous
# Theora file is served until the new one replaces it (revision then grows).
_VISIBLE = ("published = 1 AND EXISTS (SELECT 1 FROM route_files f"
            " WHERE f.route_id = routes.id AND f.role = 'video')")


def _published(ctx, route_id: str):
    row = ctx.db.one(f"SELECT * FROM routes WHERE id = ? AND {_VISIBLE}", (route_id,))
    if row is None:
        raise HTTPException(404, "Route not found.")
    return row


def _summary_fields(r, files: list[FileEntry]) -> dict:
    return dict(
        id=r["id"], revision=r["revision"],
        updated_at=datetime.fromtimestamp(r["updated_at"], timezone.utc),
        title=r["title"], name=r["name"], country=r["country"] or None,
        distance_m=r["distance_m"], ascent_m=r["ascent_m"], descent_m=r["descent_m"],
        duration_s=r["video_duration_s"],
        license=License(license=r["license"], attribution=r["attribution"],
                        source_name=r["source_name"], source_url=r["source_url"]),
        thumbnail_url=f"/api/v1/routes/{r['id']}/files/thumbnail",
        package_size=sum(f.size for f in files),
    )


def _detail(ctx, r) -> RouteDetail:
    files = _files(ctx, r["id"])
    height = r["video_height"]
    width = r["video_width"]
    max_h = ctx.settings.transcode_max_height
    if height and height > max_h and width:
        width = int(round(width * max_h / height / 2) * 2)
        height = max_h
    return RouteDetail(
        **_summary_fields(r, files),
        source_id=r["source_id"] or None, description=r["description"],
        min_ele_m=r["min_ele_m"], max_ele_m=r["max_ele_m"],
        start_lat=r["start_lat"], start_lon=r["start_lon"],
        framerate=r["framerate"], start_frame=r["start_frame"], end_frame=r["end_frame"],
        video=VideoInfo(width=width, height=height, fps=r["framerate"],
                        duration_s=r["video_duration_s"], source_codec=r["video_codec"]),
        infos=[InfoText(**i) for i in json.loads(r["infos_json"])],
        profile=json.loads(r["profile_json"]),
        files=files,
    )


@router.get("/me", response_model=TokenInfo, operation_id="getTokenInfo", summary="Check the token")
def me(token=Depends(require_token)):
    return TokenInfo(token_name=token["name"])


@router.get("/routes", response_model=RouteList, operation_id="listRoutes", summary="List published routes")
def list_routes(request: Request):
    ctx = ctx_of(request)
    rows = ctx.db.all(f"SELECT * FROM routes WHERE {_VISIBLE} ORDER BY title COLLATE NOCASE")
    return RouteList(routes=[RouteSummary(**_summary_fields(r, _files(ctx, r["id"]))) for r in rows])


@router.get("/routes/{route_id}", response_model=RouteDetail, operation_id="getRoute", summary="Route detail")
def route_detail(route_id: str, request: Request):
    ctx = ctx_of(request)
    return _detail(ctx, _published(ctx, route_id))


@router.get("/routes/{route_id}/package", response_model=PackageManifest, operation_id="getPackage",
            summary="Package manifest: everything the app needs to store a route offline")
def package(route_id: str, request: Request):
    ctx = ctx_of(request)
    detail = _detail(ctx, _published(ctx, route_id))
    return PackageManifest(route=detail, files=detail.files, total_size=sum(f.size for f in detail.files))


@router.head("/routes/{route_id}/files/{role}", operation_id="headFile",
             summary="Size, ETag and checksum of a package file without the body")
@router.get("/routes/{route_id}/files/{role}", operation_id="downloadFile",
                  summary="Download one package file (supports Range, If-Range, ETag)",
                  responses={200: {"description": "Whole file"}, 206: {"description": "Partial content"},
                             304: {"description": "Not modified (If-None-Match)"},
                             416: {"description": "Range not satisfiable"}})
def download(route_id: str, role: FileRole, request: Request):
    ctx = ctx_of(request)
    _published(ctx, route_id)
    row = route_files(ctx, route_id).get(role)
    if row is None:
        raise HTTPException(404, "File not found.")
    return file_response(request, ctx.storage, row)

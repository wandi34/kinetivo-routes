import hashlib
import os

import pytest

from kinetivo_routes import security
from kinetivo_routes.services import create_route, store_file

from .conftest import GPX, XML

VIDEO = os.urandom(300_000)


@pytest.fixture
def token(ctx):
    return security.create_api_token(ctx.db, "test device")[1]


@pytest.fixture
def ready_route(ctx, tmp_path):
    rid = create_route(ctx, XML.encode(), "XX_Test_Route.xml", GPX.encode(),
                       {"source": "path", "path": "/nonexistent", "filename": "x.mp4"})
    ctx.db.run("DELETE FROM jobs")
    f = tmp_path / "v.ogv"
    f.write_bytes(VIDEO)
    store_file(ctx, rid, "video", "XX_Test_Route.ogv", f, move=True)
    ctx.db.run("UPDATE routes SET status = 'ready', published = 1, video_duration_s = 2 WHERE id = ?", (rid,))
    return rid


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_api_requires_token(client, ready_route, ctx):
    for url in ("/api/v1/routes", f"/api/v1/routes/{ready_route}", f"/api/v1/routes/{ready_route}/package",
                f"/api/v1/routes/{ready_route}/files/video", "/api/v1/me"):
        assert client.get(url).status_code == 401
        assert client.get(url, headers=auth("krt_wrong")).status_code == 401
        assert client.get(url, headers={"Authorization": "Basic YWRtaW46eA=="}).status_code == 401


def test_revoked_token_rejected(client, ctx, token):
    assert client.get("/api/v1/me", headers=auth(token)).json()["token_name"] == "test device"
    ctx.db.run("UPDATE api_tokens SET revoked_at = 1")
    assert client.get("/api/v1/me", headers=auth(token)).status_code == 401


def test_admin_session_is_not_an_api_token(admin, ready_route):
    assert admin.get("/api/v1/routes").status_code == 401


def test_list_only_published_with_video(client, ctx, token, ready_route):
    other = create_route(ctx, XML.encode(), "b.xml", GPX.encode(), {"source": "path", "path": "/x", "filename": "x.mp4"})
    r = client.get("/api/v1/routes", headers=auth(token))
    ids = [x["id"] for x in r.json()["routes"]]
    assert ids == [ready_route]
    assert client.get(f"/api/v1/routes/{other}", headers=auth(token)).status_code == 404
    ctx.db.run("UPDATE routes SET status = 'transcoding' WHERE id = ?", (ready_route,))
    assert client.get("/api/v1/routes", headers=auth(token)).json()["routes"][0]["id"] == ready_route
    ctx.db.run("UPDATE routes SET published = 0 WHERE id = ?", (ready_route,))
    assert client.get("/api/v1/routes", headers=auth(token)).json()["routes"] == []
    assert client.get(f"/api/v1/routes/{ready_route}/files/video", headers=auth(token)).status_code == 404


def test_detail_and_package(client, token, ready_route):
    d = client.get(f"/api/v1/routes/{ready_route}", headers=auth(token)).json()
    assert d["title"] == "Testroute"
    assert d["ascent_m"] == pytest.approx(19)  # from GPX, not the "999 hm" info text
    assert d["license"]["license"] == "CC BY-NC-SA 4.0"
    assert d["infos"][0]["texts"]["de"].startswith("Testroute - Länge")
    assert d["video"]["codec"] == "theora"
    p = client.get(f"/api/v1/routes/{ready_route}/package", headers=auth(token)).json()
    assert p["format"] == "kinetivo-route-package" and p["format_version"] == 1
    roles = {f["role"]: f for f in p["files"]}
    assert set(roles) == {"xml", "gpx", "video"}
    assert "original" not in roles
    assert p["total_size"] == sum(f["size"] for f in p["files"])
    for f in p["files"]:
        body = client.get(f["url"], headers=auth(token)).content
        assert len(body) == f["size"]
        assert hashlib.sha256(body).hexdigest() == f["sha256"]


def test_range_requests(client, token, ready_route):
    url = f"/api/v1/routes/{ready_route}/files/video"
    h = auth(token)
    full = client.get(url, headers=h)
    assert full.status_code == 200 and full.headers["accept-ranges"] == "bytes"
    etag = full.headers["etag"]
    assert etag == f'"{hashlib.sha256(VIDEO).hexdigest()}"'

    r = client.get(url, headers={**h, "Range": "bytes=0-9"})
    assert r.status_code == 206 and r.content == VIDEO[:10]
    assert r.headers["content-range"] == f"bytes 0-9/{len(VIDEO)}"
    assert r.headers["content-length"] == "10"

    r = client.get(url, headers={**h, "Range": "bytes=100000-"})
    assert r.status_code == 206 and r.content == VIDEO[100000:]

    r = client.get(url, headers={**h, "Range": "bytes=-500"})
    assert r.status_code == 206 and r.content == VIDEO[-500:]

    r = client.get(url, headers={**h, "Range": f"bytes=10-{len(VIDEO) + 999}"})
    assert r.status_code == 206 and r.content == VIDEO[10:]

    r = client.get(url, headers={**h, "Range": f"bytes={len(VIDEO)}-"})
    assert r.status_code == 416 and r.headers["content-range"] == f"bytes */{len(VIDEO)}"

    # resume with a stale validator: whole file again
    r = client.get(url, headers={**h, "Range": "bytes=5-9", "If-Range": '"stale"'})
    assert r.status_code == 200 and r.content == VIDEO
    r = client.get(url, headers={**h, "Range": "bytes=5-9", "If-Range": etag})
    assert r.status_code == 206 and r.content == VIDEO[5:10]

    # multi-range is answered with the whole file (allowed by RFC 9110)
    r = client.get(url, headers={**h, "Range": "bytes=0-1,5-6"})
    assert r.status_code == 200

    r = client.get(url, headers={**h, "If-None-Match": etag})
    assert r.status_code == 304

    r = client.head(url, headers=h)
    assert r.status_code == 200 and r.headers["content-length"] == str(len(VIDEO)) and r.content == b""


def test_resume_reassembles_file(client, token, ready_route):
    url = f"/api/v1/routes/{ready_route}/files/video"
    h = auth(token)
    parts, off = [], 0
    while off < len(VIDEO):
        r = client.get(url, headers={**h, "Range": f"bytes={off}-{off + 65535}"})
        parts.append(r.content)
        off += len(r.content)
    assert b"".join(parts) == VIDEO


def test_invalid_role_and_route(client, token, ready_route):
    assert client.get(f"/api/v1/routes/{ready_route}/files/original", headers=auth(token)).status_code == 422
    assert client.get(f"/api/v1/routes/{ready_route}/files/..%2F..%2Fdb.sqlite3", headers=auth(token)).status_code in (404, 422)
    assert client.get("/api/v1/routes/doesnotexist", headers=auth(token)).status_code == 404


def test_committed_openapi_is_current(app):
    import json
    from pathlib import Path
    doc = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"
    if not doc.exists():
        pytest.skip("docs not available")
    assert json.loads(doc.read_text()) == json.loads(json.dumps(app.openapi())), \
        "run: kinetivo-routes export-openapi docs/openapi.json"

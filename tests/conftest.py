from __future__ import annotations

import io
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kinetivo_routes import security
from kinetivo_routes.config import Settings
from kinetivo_routes.web.main import create_app

PASSWORD = "correct horse battery"

XML = """<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<gpx-import>
    <name>XX_Test_Route</name>
    <id>abc123</id>
    <country>FR</country>
    <title>Testroute</title>
    <video-file-path>XX_Test_Route.mp4</video-file-path>
    <gpx-file-path>XX_Test_Route.gpx</gpx-file-path>
    <framerate>25.0</framerate>
    <start-frame>1</start-frame>
    <end-frame>50</end-frame>
    <informations>
        <information distance="20" de="Testroute - L&auml;nge: 1 km\\nAnstieg: 999 hm" en="Test route\\nAscent: 999 m" />
        <information distance="100" de="example.org\\nLizens: CC BY-NC-SA 4.0" en="example.org\\nLicense: CC BY-NC-SA 4.0\\n(Creative Commons)" />
        <information distance="300" de="Walnu&szlig;plantagen &amp; Berge" en="Walnut orchards" />
    </informations>
</gpx-import>
"""


def make_gpx(n: int = 20, climb_per_point: float = 1.0) -> str:
    pts = []
    for i in range(n):
        # ~11.1 m north per point (0.0001 deg latitude)
        pts.append(
            f'<trkpt lat="{44.0 + i * 0.0001:.6f}" lon="5.0"><ele>{500 + i * climb_per_point:.2f}</ele>'
            f"<time>2000-01-01T00:00:{i:02d}Z</time></trkpt>"
        )
    return ('<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
            "<trk><name>t</name><trkseg>" + "".join(pts) + "</trkseg></trk></gpx>")


GPX = make_gpx()


def has_encoder(name: str) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return re.search(rf"\b{name}\b", out) is not None


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
needs_theora = pytest.mark.skipif(not has_encoder("libtheora"), reason="ffmpeg without libtheora")


@pytest.fixture(scope="session")
def tiny_video(tmp_path_factory) -> Path:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    p = tmp_path_factory.mktemp("media") / "XX_Test_Route.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
         "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(p)],
        check=True,
    )
    return p


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings(data_dir=tmp_path / "data", cookie_secure=False)
    s.worker_poll_seconds = 0.01
    return s


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def ctx(app):
    return app.state.ctx


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def admin_user(ctx):
    return security.create_user(ctx.db, "admin", PASSWORD)


def csrf_from(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "no csrf token in page"
    return m.group(1)


def login(client, username="admin", password=PASSWORD):
    page = client.get("/admin/login")
    r = client.post("/admin/login", data={"username": username, "password": password,
                                          "csrf_token": csrf_from(page.text)}, follow_redirects=False)
    return r


@pytest.fixture
def admin(client, admin_user):
    r = login(client)
    assert r.status_code == 303, r.text
    page = client.get("/admin")
    client.csrf = csrf_from(page.text)
    return client


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def upload(client, filename: str, data: bytes, chunk: int = 1000) -> str:
    r = client.post("/admin/uploads", json={"filename": filename, "size": len(data)},
                    headers={"X-CSRF-Token": client.csrf})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    off = 0
    while off < len(data):
        r = client.put(f"/admin/uploads/{uid}?offset={off}", content=data[off:off + chunk],
                       headers={"X-CSRF-Token": client.csrf})
        assert r.status_code == 200, r.text
        off = r.json()["received"]
    return uid

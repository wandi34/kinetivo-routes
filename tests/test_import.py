"""Uploads, zip handling, the worker and the admin route pages."""

import io
import json
import stat
import subprocess
import zipfile

import pytest

from kinetivo_routes import worker
from kinetivo_routes.parsing import ParseError
from kinetivo_routes.services import inspect_zip

from .conftest import GPX, XML, needs_ffmpeg, needs_theora, upload, zip_bytes

MP4_HEAD = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100


# --- chunked uploads ---------------------------------------------------------


def test_chunked_upload_and_resume(admin, ctx):
    data = bytes(range(256)) * 40
    r = admin.post("/admin/uploads", json={"filename": "../../evil.mp4", "size": len(data)},
                   headers={"X-CSRF-Token": admin.csrf})
    assert r.status_code == 201
    up = r.json()
    assert up["filename"] == "evil.mp4"
    uid = up["id"]
    h = {"X-CSRF-Token": admin.csrf}
    assert admin.put(f"/admin/uploads/{uid}?offset=0", content=data[:4000], headers=h).json()["received"] == 4000
    # wrong offset: 409 with the server's position so the client can resume
    r = admin.put(f"/admin/uploads/{uid}?offset=100", content=data[100:200], headers=h)
    assert r.status_code == 409 and r.json()["received"] == 4000
    assert admin.get(f"/admin/uploads/{uid}").json()["received"] == 4000
    admin.put(f"/admin/uploads/{uid}?offset=4000", content=data[4000:], headers=h)
    path = ctx.settings.upload_dir / f"{uid}.part"
    assert path.read_bytes() == data


def test_upload_limits(admin, ctx):
    h = {"X-CSRF-Token": admin.csrf}
    assert admin.post("/admin/uploads", json={"filename": "a.exe", "size": 10}, headers=h).status_code == 400
    assert admin.post("/admin/uploads", json={"filename": "a.mp4", "size": 0}, headers=h).status_code == 413
    too_big = ctx.settings.max_upload_bytes + 1
    assert admin.post("/admin/uploads", json={"filename": "a.mp4", "size": too_big}, headers=h).status_code == 413
    uid = admin.post("/admin/uploads", json={"filename": "a.xml", "size": 10}, headers=h).json()["id"]
    r = admin.put(f"/admin/uploads/{uid}?offset=0", content=b"x" * 11, headers=h)
    assert r.status_code == 413
    assert admin.get(f"/admin/uploads/{uid}").json()["received"] == 0
    assert admin.get("/admin/uploads/not-an-id").status_code == 404


def test_upload_requires_session(client):
    assert client.post("/admin/uploads", json={"filename": "a.xml", "size": 1}).status_code == 401


# --- zip ----------------------------------------------------------------------


def _zip_to_file(tmp_path, files):
    p = tmp_path / "r.zip"
    p.write_bytes(zip_bytes(files))
    return p


def test_zip_with_folder(tmp_path):
    p = _zip_to_file(tmp_path, {"Route/XX_Test_Route.xml": XML.encode(), "Route/XX_Test_Route.gpx": GPX.encode(),
                                "Route/XX_Test_Route.mp4": MP4_HEAD, "__MACOSX/Route/._x.xml": b"junk"})
    c = inspect_zip(p, 10**9)
    assert c.video_member == "Route/XX_Test_Route.mp4"
    assert c.xml_name == "XX_Test_Route.xml"


@pytest.mark.parametrize("bad", ["../evil.mp4", "/abs/evil.mp4", "a/../../evil.mp4", "C:/evil.mp4"])
def test_zip_slip_rejected(tmp_path, bad):
    p = _zip_to_file(tmp_path, {"XX_Test_Route.xml": XML.encode(), "XX_Test_Route.gpx": GPX.encode(),
                                "XX_Test_Route.mp4": MP4_HEAD, bad: b"x"})
    with pytest.raises(ParseError):
        inspect_zip(p, 10**9)


def test_zip_symlink_rejected(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("XX_Test_Route.xml", XML)
        zf.writestr("XX_Test_Route.gpx", GPX)
        info = zipfile.ZipInfo("XX_Test_Route.mp4")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    p = tmp_path / "s.zip"
    p.write_bytes(buf.getvalue())
    with pytest.raises(ParseError, match="symbolische"):
        inspect_zip(p, 10**9)


def test_zip_limits_and_contents(tmp_path):
    with pytest.raises(ParseError):
        inspect_zip(_zip_to_file(tmp_path, {f"f{i}.txt": b"" for i in range(300)}), 10**9)
    with pytest.raises(ParseError, match="Limit"):
        inspect_zip(_zip_to_file(tmp_path, {"XX_Test_Route.xml": XML.encode(), "big.bin": b"0" * 5000}), 1000)
    with pytest.raises(ParseError, match="fehlt"):
        inspect_zip(_zip_to_file(tmp_path, {"XX_Test_Route.xml": XML.encode(), "XX_Test_Route.gpx": GPX.encode()}), 10**9)
    with pytest.raises(ParseError, match="Videoformat"):
        inspect_zip(_zip_to_file(tmp_path, {"XX_Test_Route.xml": XML.encode(), "XX_Test_Route.gpx": GPX.encode(),
                                            "XX_Test_Route.mp4": b"MZ" + b"\x00" * 100}), 10**9)
    p = tmp_path / "nozip.zip"
    p.write_bytes(b"not a zip")
    with pytest.raises(ParseError):
        inspect_zip(p, 10**9)


# --- full flow ---------------------------------------------------------------------


def _create_from_files(admin, video_bytes, xml=XML):
    ids = {
        "xml_upload": upload(admin, "XX_Test_Route.xml", xml.encode()),
        "gpx_upload": upload(admin, "XX_Test_Route.gpx", GPX.encode()),
        "video_upload": upload(admin, "XX_Test_Route.mp4", video_bytes, chunk=64 * 1024),
    }
    return admin.post("/admin/routes", data={"csrf_token": admin.csrf, "mode": "files", **ids})


def test_create_rejects_invalid_xml_immediately(admin, ctx):
    r = _create_from_files(admin, MP4_HEAD, xml="<kwt/>")
    assert r.status_code == 400 and "gpx-import" in r.json()["error"]
    assert ctx.db.one("SELECT COUNT(*) AS n FROM routes")["n"] == 0


def test_create_rejects_non_video(admin):
    r = _create_from_files(admin, b"<html>not a video</html>" * 10)
    assert r.status_code == 400 and "Videoformat" in r.json()["error"]


def test_create_route_requires_csrf(admin):
    r = admin.post("/admin/routes", data={"mode": "files"})
    assert r.status_code == 403


@needs_ffmpeg
def test_import_job_with_files(admin, ctx, tiny_video):
    r = _create_from_files(admin, tiny_video.read_bytes())
    assert r.status_code == 200, r.text
    rid = r.json()["route_id"]
    route = ctx.db.one("SELECT * FROM routes WHERE id = ?", (rid,))
    assert route["status"] == "importing"
    assert route["ascent_m"] == pytest.approx(19)
    assert worker.run_one(ctx)  # import
    route = ctx.db.one("SELECT * FROM routes WHERE id = ?", (rid,))
    assert route["status"] == "transcoding", route["status_message"]
    assert route["video_width"] == 320 and route["video_duration_s"] == pytest.approx(2, abs=0.1)
    roles = {r["role"] for r in ctx.db.all("SELECT role FROM route_files WHERE route_id = ?", (rid,))}
    assert roles == {"xml", "gpx", "original", "thumbnail", "profile"}
    assert ctx.db.one("SELECT COUNT(*) AS n FROM uploads")["n"] == 0
    assert list(ctx.settings.upload_dir.iterdir()) == []
    page = admin.get(f"/admin/routes/{rid}")
    assert page.status_code == 200 and "Testroute" in page.text
    assert admin.get(f"/admin/routes/{rid}/files/thumbnail").content[:2] == b"\xff\xd8"
    assert admin.get(f"/admin/routes/{rid}/files/profile").content[:4] == b"\x89PNG"


@needs_ffmpeg
def test_import_job_with_zip(admin, ctx, tiny_video):
    data = zip_bytes({"R/XX_Test_Route.xml": XML.encode(), "R/XX_Test_Route.gpx": GPX.encode(),
                      "R/XX_Test_Route.mp4": tiny_video.read_bytes()})
    uid = upload(admin, "route.zip", data, chunk=50_000)
    r = admin.post("/admin/routes", data={"csrf_token": admin.csrf, "mode": "zip", "zip_upload": uid})
    assert r.status_code == 200, r.text
    rid = r.json()["route_id"]
    assert worker.run_one(ctx)
    f = ctx.db.one("SELECT * FROM route_files WHERE route_id = ? AND role = 'original'", (rid,))
    assert f["size"] == tiny_video.stat().st_size


@needs_ffmpeg
def test_import_job_fails_on_broken_video(admin, ctx):
    r = _create_from_files(admin, MP4_HEAD + b"garbage" * 1000)
    rid = r.json()["route_id"]
    worker.run_one(ctx)
    route = ctx.db.one("SELECT * FROM routes WHERE id = ?", (rid,))
    assert route["status"] == "error" and route["status_message"]
    job = ctx.db.one("SELECT * FROM jobs WHERE route_id = ?", (rid,))
    assert job["status"] == "error"


@needs_theora
def test_transcode_job(admin, ctx, tiny_video):
    rid = _create_from_files(admin, tiny_video.read_bytes()).json()["route_id"]
    assert worker.run_one(ctx)  # import
    assert worker.run_one(ctx)  # transcode
    route = ctx.db.one("SELECT * FROM routes WHERE id = ?", (rid,))
    assert route["status"] == "ready", route["status_message"]
    assert route["revision"] == 1
    video = ctx.db.one("SELECT * FROM route_files WHERE route_id = ? AND role = 'video'", (rid,))
    with ctx.storage.local_path(video["storage_key"]) as p:
        assert p.read_bytes()[:4] == b"OggS"
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=codec_name,width,height", "-of", "json", str(p)],
                             capture_output=True, check=True).stdout
        s = json.loads(out)["streams"][0]
        assert s["codec_name"] == "theora" and s["width"] == 320
        assert len([x for x in json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(p)],
            capture_output=True).stdout)["streams"]]) == 1  # no audio
    job = ctx.db.one("SELECT * FROM jobs WHERE route_id = ? AND kind = 'transcode'", (rid,))
    assert job["status"] == "done" and job["progress"] == 1

    # publish, then re-run: revision grows, sha256 stays consistent
    r = admin.post(f"/admin/routes/{rid}/publish", data={"csrf_token": admin.csrf, "publish": 1},
                   follow_redirects=False)
    assert r.status_code == 303
    assert ctx.db.one("SELECT published FROM routes WHERE id = ?", (rid,))["published"] == 1
    admin.post(f"/admin/routes/{rid}/transcode", data={"csrf_token": admin.csrf})
    assert ctx.db.one("SELECT status FROM routes WHERE id = ?", (rid,))["status"] == "transcoding"
    assert worker.run_one(ctx)
    assert ctx.db.one("SELECT revision, status FROM routes WHERE id = ?", (rid,))["revision"] == 2


def test_transcode_cancelled_when_route_deleted(admin, ctx, tmp_path):
    from kinetivo_routes.services import create_route, delete_route, enqueue
    rid = create_route(ctx, XML.encode(), "x.xml", GPX.encode(), {"source": "path", "path": "/x", "filename": "x.mp4"})
    ctx.db.run("DELETE FROM jobs")
    enqueue(ctx, rid, "transcode")
    delete_route(ctx, rid)
    assert not worker.run_one(ctx)  # job went away with the route
    assert not (ctx.settings.storage_dir / "routes" / rid).exists()


def test_worker_recovers_running_jobs(ctx):
    from kinetivo_routes.services import create_route
    create_route(ctx, XML.encode(), "x.xml", GPX.encode(), {"source": "path", "path": "/x", "filename": "x.mp4"})
    ctx.db.run("UPDATE jobs SET status = 'running'")
    worker.recover(ctx)
    assert ctx.db.one("SELECT status FROM jobs")["status"] == "queued"


# --- admin pages ------------------------------------------------------------------


def _route(ctx):
    from kinetivo_routes.services import create_route
    rid = create_route(ctx, XML.encode(), "x.xml", GPX.encode(), {"source": "path", "path": "/x", "filename": "x.mp4"})
    ctx.db.run("DELETE FROM jobs")
    return rid


def test_edit_metadata(admin, ctx):
    rid = _route(ctx)
    form = {"csrf_token": admin.csrf, "title": "Neuer <b>Titel</b>", "country": "de", "description": "",
            "source_name": "x", "source_url": "https://example.org/a", "license": "CC BY 4.0",
            "attribution": "Foto: X", "infos": "10 | de: Hallo\\nWelt | en: Hello\n5 | de: Erst"}
    r = admin.post(f"/admin/routes/{rid}", data=form, follow_redirects=False)
    assert r.status_code == 303
    row = ctx.db.one("SELECT * FROM routes WHERE id = ?", (rid,))
    assert row["title"] == "Neuer <b>Titel</b>" and row["country"] == "DE"
    infos = json.loads(row["infos_json"])
    assert infos[0] == {"distance_m": 5.0, "texts": {"de": "Erst"}}
    assert infos[1]["texts"]["de"] == "Hallo\nWelt"
    page = admin.get(f"/admin/routes/{rid}").text
    assert "Neuer &lt;b&gt;Titel&lt;/b&gt;" in page  # escaped
    bad = dict(form, source_url="javascript:alert(1)")
    assert admin.post(f"/admin/routes/{rid}", data=bad).status_code == 400
    bad = dict(form, country="XYZ")
    assert admin.post(f"/admin/routes/{rid}", data=bad).status_code in (400, 422)
    bad = dict(form, infos="abc | de: x")
    assert admin.post(f"/admin/routes/{rid}", data=bad).status_code == 400


def test_publish_requires_ready_and_license(admin, ctx):
    rid = _route(ctx)
    admin.post(f"/admin/routes/{rid}/publish", data={"csrf_token": admin.csrf, "publish": 1})
    assert ctx.db.one("SELECT published FROM routes")["published"] == 0
    ctx.db.run("UPDATE routes SET status = 'ready', license = ''")
    admin.post(f"/admin/routes/{rid}/publish", data={"csrf_token": admin.csrf, "publish": 1})
    assert ctx.db.one("SELECT published FROM routes")["published"] == 0
    ctx.db.run("UPDATE routes SET license = 'CC BY 4.0'")
    admin.post(f"/admin/routes/{rid}/publish", data={"csrf_token": admin.csrf, "publish": 1})
    assert ctx.db.one("SELECT published FROM routes")["published"] == 1


def test_delete_needs_confirmation(admin, ctx):
    rid = _route(ctx)
    assert "endgültig" in admin.get(f"/admin/routes/{rid}/delete").text
    admin.post(f"/admin/routes/{rid}/delete", data={"csrf_token": admin.csrf})
    assert ctx.db.one("SELECT COUNT(*) AS n FROM routes")["n"] == 1
    admin.post(f"/admin/routes/{rid}/delete", data={"csrf_token": admin.csrf, "confirm": "yes"})
    assert ctx.db.one("SELECT COUNT(*) AS n FROM routes")["n"] == 0
    assert admin.get(f"/admin/routes/{rid}").status_code == 404


@needs_ffmpeg
def test_cli_import_dir_and_backup(tmp_path, settings, ctx, tiny_video, monkeypatch, capsys):
    from kinetivo_routes import cli
    src = tmp_path / "incoming"
    src.mkdir()
    (src / "XX_Test_Route.xml").write_text(XML)
    (src / "XX_Test_Route.gpx").write_text(GPX)
    (src / "XX_Test_Route.mp4").write_bytes(tiny_video.read_bytes())
    monkeypatch.setenv("KR_DATA_DIR", str(settings.data_dir))
    cli.main(["import-dir", str(src)])
    assert "angelegt" in capsys.readouterr().out
    assert worker.run_one(ctx)
    route = ctx.db.one("SELECT * FROM routes")
    assert route["status"] == "transcoding"
    assert (src / "XX_Test_Route.mp4").exists()  # source is only read
    cli.main(["backup-db", str(tmp_path / "backup.sqlite3")])
    import sqlite3
    assert sqlite3.connect(tmp_path / "backup.sqlite3").execute("SELECT COUNT(*) FROM routes").fetchone()[0] == 1


def test_cli_import_dir_rejects_outside_reference(tmp_path, settings, ctx, monkeypatch, capsys):
    from kinetivo_routes import cli
    src = tmp_path / "incoming"
    src.mkdir()
    (src / "a.xml").write_text(XML.replace("XX_Test_Route.gpx", "sub/../../outside.gpx"))
    monkeypatch.setenv("KR_DATA_DIR", str(settings.data_dir))
    cli.main(["import-dir", str(src)])
    assert "übersprungen" in capsys.readouterr().out
    assert ctx.db.one("SELECT COUNT(*) AS n FROM routes")["n"] == 0

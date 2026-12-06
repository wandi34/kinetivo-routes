import time

import pyotp
import pytest
from fastapi.testclient import TestClient

from kinetivo_routes import security
from kinetivo_routes.config import Settings
from kinetivo_routes.web.main import create_app

from .conftest import PASSWORD, csrf_from, login


def test_admin_pages_require_login(client):
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    r = client.get("/admin/tokens", headers={"Accept": "application/json"}, follow_redirects=False)
    assert r.status_code == 401
    r = client.post("/admin/tokens", data={"name": "x"}, follow_redirects=False)
    assert r.status_code == 401


def test_password_stored_as_argon2id(ctx, admin_user):
    row = ctx.db.one("SELECT password_hash FROM users WHERE id = ?", (admin_user,))
    assert row["password_hash"].startswith("$argon2id$")
    assert PASSWORD not in row["password_hash"]


def test_weak_password_rejected(ctx):
    with pytest.raises(ValueError):
        security.create_user(ctx.db, "bob", "short")
    with pytest.raises(ValueError):
        security.create_user(ctx.db, "longusername12", "longusername12")


def test_login_and_logout(client, admin_user, ctx):
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict")
    page = client.get("/admin")
    assert page.status_code == 200 and "Strecken" in page.text
    token = csrf_from(page.text)
    r = client.post("/admin/logout", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303
    assert ctx.db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
    assert client.get("/admin", follow_redirects=False).status_code == 303


def test_wrong_password(client, admin_user):
    r = login(client, password="wrong password!!")
    assert r.status_code == 401
    assert "falsch" in r.text
    r = login(client, username="nobody")
    assert r.status_code == 401


def test_login_requires_csrf(client, admin_user, ctx):
    client.get("/admin/login")
    r = client.post("/admin/login", data={"username": "admin", "password": PASSWORD, "csrf_token": "forged"},
                    follow_redirects=False)
    assert r.status_code == 200 and "Sitzung abgelaufen" in r.text
    assert ctx.db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0


def test_lockout_after_failures(client, admin_user, ctx):
    for _ in range(ctx.settings.login_max_failures_user):
        assert login(client, password="wrong password!!").status_code == 401
    r = login(client)  # correct password, but locked
    assert r.status_code == 429
    ctx.db.run("UPDATE login_attempts SET ts = ts - 3600")
    assert login(client).status_code == 303


def test_ip_rate_limit_across_usernames(client, admin_user, ctx):
    for i in range(ctx.settings.login_max_failures_ip):
        login(client, username=f"user{i}", password="wrong password!!")
    assert login(client).status_code == 429


def test_csrf_required_on_admin_forms(admin):
    r = admin.post("/admin/tokens", data={"name": "dev"}, follow_redirects=False)
    assert r.status_code == 403
    r = admin.post("/admin/tokens", data={"name": "dev", "csrf_token": "x" * 43}, follow_redirects=False)
    assert r.status_code == 403
    r = admin.post("/admin/tokens", data={"name": "dev", "csrf_token": admin.csrf})
    assert r.status_code == 200 and "krt_" in r.text


def test_csrf_required_on_upload_api(admin):
    r = admin.post("/admin/uploads", json={"filename": "a.xml", "size": 10})
    assert r.status_code == 403


def test_cross_origin_post_rejected(admin):
    r = admin.post("/admin/tokens", data={"name": "dev", "csrf_token": admin.csrf},
                   headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_secure_cookie_and_headers_behind_tls(tmp_path):
    s = Settings(data_dir=tmp_path / "d", cookie_secure=True)
    app = create_app(s)
    security.create_user(app.state.ctx.db, "admin", PASSWORD)
    with TestClient(app, base_url="https://testserver") as c:
        r = login(c)
        assert r.status_code == 303
        cookie = r.headers["set-cookie"]
        assert cookie.startswith("__Host-kr_session=") and "Secure" in cookie and "HttpOnly" in cookie
        page = c.get("/admin")
        assert page.status_code == 200
        h = page.headers
        assert "max-age=31536000" in h["strict-transport-security"]
        assert h["x-frame-options"] == "DENY"
        assert h["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["cache-control"] == "no-store"


def test_no_hsts_over_plain_http(client):
    assert "strict-transport-security" not in client.get("/admin/login").headers


def test_session_expiry(admin, ctx):
    ctx.db.run("UPDATE sessions SET expires_at = ?", (time.time() - 1,))
    assert admin.get("/admin", follow_redirects=False).status_code == 303


def test_totp_flow(admin, ctx, admin_user):
    page = admin.post("/admin/account/totp/start", data={"csrf_token": admin.csrf})
    assert page.status_code == 200 and "data:image/svg+xml" in page.text
    secret = ctx.db.one("SELECT totp_secret FROM users WHERE id = ?", (admin_user,))["totp_secret"]
    r = admin.post("/admin/account/totp/confirm", data={"csrf_token": admin.csrf, "code": "000000"})
    assert r.status_code == 400
    code = pyotp.TOTP(secret).now()
    r = admin.post("/admin/account/totp/confirm", data={"csrf_token": admin.csrf, "code": code},
                   follow_redirects=False)
    assert r.status_code == 303
    assert ctx.db.one("SELECT totp_enabled FROM users")["totp_enabled"] == 1

    admin.cookies.clear()
    r = login(admin)
    assert r.headers["location"] == "/admin/login/totp"
    # pending session is not a full session
    assert admin.get("/admin", follow_redirects=False).status_code == 303
    page = admin.get("/admin/login/totp")
    tok = csrf_from(page.text)
    # same code again (replay) is rejected
    r = admin.post("/admin/login/totp", data={"csrf_token": tok, "code": code})
    assert r.status_code == 401
    ctx.db.run("UPDATE users SET totp_last_step = 0")
    code = pyotp.TOTP(secret).now()
    r = admin.post("/admin/login/totp", data={"csrf_token": tok, "code": code}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert admin.get("/admin").status_code == 200


def test_password_change_ends_sessions(admin, ctx):
    r = admin.post("/admin/account/password", data={"csrf_token": admin.csrf, "current": PASSWORD,
                                                    "new": "another long password", "repeat": "another long password"},
                   follow_redirects=False)
    assert r.status_code == 303
    assert ctx.db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
    assert login(admin, password="another long password").status_code == 303


def test_token_shown_once_and_stored_hashed(admin, ctx):
    r = admin.post("/admin/tokens", data={"name": "Wohnzimmer", "csrf_token": admin.csrf})
    import re
    token = re.search(r"krt_[A-Za-z0-9_-]+", r.text).group(0)
    row = ctx.db.one("SELECT * FROM api_tokens")
    assert row["token_hash"] == security.sha256_hex(token)
    assert token not in str(dict(row))
    assert token not in admin.get("/admin/tokens").text


def test_bootstrap_admin_from_env(ctx, monkeypatch):
    from kinetivo_routes.cli import bootstrap_admin
    monkeypatch.setenv("KR_BOOTSTRAP_ADMIN_USERNAME", "boot")
    monkeypatch.setenv("KR_BOOTSTRAP_ADMIN_PASSWORD", "bootstrap password 1")
    bootstrap_admin(ctx)
    assert ctx.db.one("SELECT username FROM users")["username"] == "boot"
    monkeypatch.setenv("KR_BOOTSTRAP_ADMIN_USERNAME", "second")
    bootstrap_admin(ctx)  # ignored: users exist
    assert ctx.db.one("SELECT COUNT(*) AS n FROM users")["n"] == 1


def test_proxy_headers_only_from_trusted_proxy():
    import asyncio
    import ipaddress

    seen = {}

    async def inner(scope, receive, send):
        seen.update(scheme=scope["scheme"], client=scope["client"][0])

    mw = security.ProxyHeadersMiddleware(inner, [ipaddress.ip_network("172.18.0.0/16")])
    hdrs = [(b"x-forwarded-proto", b"https"), (b"x-forwarded-for", b"1.2.3.4, 9.9.9.9, 172.18.0.5")]
    asyncio.run(mw({"type": "http", "scheme": "http", "client": ("172.18.0.2", 1), "headers": hdrs}, None, None))
    assert seen == {"scheme": "https", "client": "9.9.9.9"}
    asyncio.run(mw({"type": "http", "scheme": "http", "client": ("8.8.8.8", 1), "headers": hdrs}, None, None))
    assert seen == {"scheme": "http", "client": "8.8.8.8"}
    # client inside the proxy network (e.g. Docker gateway): left-most hop
    hdrs = [(b"x-forwarded-for", b"172.18.0.1")]
    asyncio.run(mw({"type": "http", "scheme": "http", "client": ("172.18.0.2", 1), "headers": hdrs}, None, None))
    assert seen["client"] == "172.18.0.1"
    # spoofed garbage left of a valid hop is ignored
    hdrs = [(b"x-forwarded-for", b"evil, 5.6.7.8")]
    asyncio.run(mw({"type": "http", "scheme": "http", "client": ("172.18.0.2", 1), "headers": hdrs}, None, None))
    assert seen["client"] == "5.6.7.8"

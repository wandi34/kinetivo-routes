"""Authentication building blocks: password hashing, admin sessions, CSRF,
login throttling, TOTP and API tokens."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import time

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from .db import Database

# argon2id with the library's RFC 9106 "low memory" profile (64 MiB, t=3).
_ph = PasswordHasher()
_DUMMY_HASH = _ph.hash(secrets.token_hex(16))

MIN_PASSWORD_LENGTH = 12
TOKEN_PREFIX = "krt_"


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    try:
        return _ph.verify(stored_hash or _DUMMY_HASH, password) and stored_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_problem(password: str, username: str = "") -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Das Passwort muss mindestens {MIN_PASSWORD_LENGTH} Zeichen lang sein."
    if len(password) > 1024:
        return "Das Passwort ist zu lang."
    if username and password.lower() == username.lower():
        return "Das Passwort darf nicht dem Benutzernamen entsprechen."
    return None


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def consteq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# --- users -----------------------------------------------------------------


def create_user(db: Database, username: str, password: str) -> int:
    username = username.strip()
    if not username or len(username) > 64:
        raise ValueError("Ungültiger Benutzername.")
    problem = password_problem(password, username)
    if problem:
        raise ValueError(problem)
    if db.one("SELECT 1 FROM users WHERE username = ?", (username,)):
        raise ValueError("Benutzer existiert bereits.")
    return db.run(
        "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
        (username, hash_password(password), time.time()),
    )


def set_password(db: Database, user_id: int, password: str) -> None:
    row = db.one("SELECT username FROM users WHERE id = ?", (user_id,))
    problem = password_problem(password, row["username"] if row else "")
    if problem:
        raise ValueError(problem)
    with db.tx() as c:
        c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), user_id))
        c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


# --- sessions ----------------------------------------------------------------


def create_session(db: Database, user_id: int, hours: int, mfa_pending: bool) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    db.run(
        "INSERT INTO sessions (id_hash, user_id, csrf_token, mfa_pending, created_at, expires_at, last_seen)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (sha256_hex(token), user_id, secrets.token_urlsafe(32), int(mfa_pending), now,
         now + (600 if mfa_pending else hours * 3600), now),
    )
    return token


def load_session(db: Database, token: str | None):
    if not token or len(token) > 200:
        return None
    row = db.one(
        "SELECT s.*, u.username, u.totp_enabled FROM sessions s JOIN users u ON u.id = s.user_id"
        " WHERE s.id_hash = ?",
        (sha256_hex(token),),
    )
    if row is None:
        return None
    now = time.time()
    if row["expires_at"] < now:
        db.run("DELETE FROM sessions WHERE id_hash = ?", (row["id_hash"],))
        return None
    if now - row["last_seen"] > 60:
        db.run("UPDATE sessions SET last_seen = ? WHERE id_hash = ?", (now, row["id_hash"]))
    return row


def delete_session(db: Database, token: str | None) -> None:
    if token:
        db.run("DELETE FROM sessions WHERE id_hash = ?", (sha256_hex(token),))


def upgrade_session(db: Database, token: str, hours: int) -> str:
    """After a successful second factor: replace the session id (fixation)."""
    row = load_session(db, token)
    delete_session(db, token)
    return create_session(db, row["user_id"], hours, mfa_pending=False)


# --- login throttling --------------------------------------------------------


def login_blocked(db: Database, username: str, ip: str, settings) -> bool:
    since = time.time() - settings.login_window_seconds
    u = db.one(
        "SELECT COUNT(*) AS n, MAX(ts) AS last FROM login_attempts"
        " WHERE username = ? AND success = 0 AND ts > ?",
        (username.lower(), since),
    )
    if u["n"] >= settings.login_max_failures_user and time.time() - u["last"] < settings.lockout_seconds:
        return True
    i = db.one(
        "SELECT COUNT(*) AS n FROM login_attempts WHERE ip = ? AND success = 0 AND ts > ?",
        (ip, since),
    )
    return i["n"] >= settings.login_max_failures_ip


def record_login(db: Database, username: str, ip: str, success: bool) -> None:
    now = time.time()
    with db.tx() as c:
        c.execute(
            "INSERT INTO login_attempts (username, ip, ts, success) VALUES (?, ?, ?, ?)",
            (username.lower()[:64], ip, now, int(success)),
        )
        if success:
            c.execute("DELETE FROM login_attempts WHERE username = ? AND success = 0", (username.lower(),))
        c.execute("DELETE FROM login_attempts WHERE ts < ?", (now - 7 * 86400,))


# --- TOTP ----------------------------------------------------------------------


def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret: str, username: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name="Kinetivo Routes")


def verify_totp(db: Database, user_id: int, secret: str, code: str, last_step: int) -> bool:
    """Accept the current or adjacent 30 s step, never the same step twice."""
    code = code.strip().replace(" ", "")
    if not code.isdigit() or len(code) != 6:
        return False
    totp = pyotp.TOTP(secret)
    step_now = int(time.time() // 30)
    for step in (step_now - 1, step_now, step_now + 1):
        if step <= last_step:
            continue
        if hmac.compare_digest(totp.at(step * 30), code):
            db.run("UPDATE users SET totp_last_step = ? WHERE id = ?", (step, user_id))
            return True
    return False


# --- API tokens -------------------------------------------------------------------


def create_api_token(db: Database, name: str) -> tuple[int, str]:
    name = name.strip()
    if not name or len(name) > 100:
        raise ValueError("Bitte einen Namen (max. 100 Zeichen) angeben.")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    tid = db.run(
        "INSERT INTO api_tokens (name, token_hash, prefix, created_at) VALUES (?, ?, ?, ?)",
        (name, sha256_hex(token), token[: len(TOKEN_PREFIX) + 6], time.time()),
    )
    return tid, token


def check_api_token(db: Database, token: str | None):
    """Tokens have 256 bits of entropy, so a plain SHA-256 is an adequate
    at-rest hash (no need for a slow KDF) and allows indexed lookup."""
    if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 100:
        return None
    row = db.one(
        "SELECT * FROM api_tokens WHERE token_hash = ? AND revoked_at IS NULL", (sha256_hex(token),)
    )
    if row is None:
        return None
    now = time.time()
    if not row["last_used_at"] or now - row["last_used_at"] > 60:
        db.run("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["id"]))
    return row


# --- client address behind a trusted proxy ---------------------------------------


def _in(nets, ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in n for n in nets)


class ProxyHeadersMiddleware:
    """Honour X-Forwarded-Proto/-For only when the direct peer is a trusted
    proxy."""

    def __init__(self, app, trusted):
        self.app = app
        self.trusted = trusted

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and self.trusted:
            client = scope.get("client")
            if client and _in(self.trusted, client[0]):
                headers = {k.lower(): v for k, v in scope["headers"]}
                proto = headers.get(b"x-forwarded-proto", b"").decode("latin-1").split(",")[0].strip()
                if proto in ("http", "https"):
                    scope["scheme"] = proto
                xff = headers.get(b"x-forwarded-for", b"").decode("latin-1")
                hops = [h.strip() for h in xff.split(",") if h.strip()]
                client_ip = None
                for hop in reversed(hops):
                    try:
                        ipaddress.ip_address(hop)
                    except ValueError:
                        break
                    client_ip = hop
                    if not _in(self.trusted, hop):
                        break
                # The right-most untrusted hop, or the left-most one if every
                # hop is trusted (e.g. a client on the proxy's own network).
                if client_ip:
                    scope["client"] = (client_ip, 0)
        await self.app(scope, receive, send)

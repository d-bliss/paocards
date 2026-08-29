"""Authentication validation and small, persistent abuse controls."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

from flask import current_app, request

from database import transaction


USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,40}$")
COMMON_PASSWORDS = {
    "123456789012345",
    "correcthorsebatterystaple",
    "letmeinletmeinletmein",
    "passwordpassword",
    "paocardspaocards",
    "qwertyqwertyqwerty",
}


def validate_username(username: str) -> str | None:
    if not USERNAME_PATTERN.fullmatch(username):
        return "Use 3–40 letters, numbers, periods, hyphens, or underscores."
    return None


def validate_password(password: str, username: str = "") -> str | None:
    if len(password) < 15:
        return "Use at least 15 characters. A short, memorable phrase works well."
    if len(password) > 128:
        return "Use no more than 128 characters."
    simplified = re.sub(r"[^a-z0-9]", "", password.casefold())
    if simplified in COMMON_PASSWORDS:
        return "That password is too widely used. Please choose a more unusual phrase."
    if username and username.casefold() in password.casefold():
        return "Your password should not contain your username."
    return None


def generate_recovery_code() -> str:
    raw = secrets.token_hex(16).upper()
    return "-".join(raw[index : index + 4] for index in range(0, len(raw), 4))


def normalize_recovery_code(value: str) -> str:
    return re.sub(r"[^A-Fa-f0-9]", "", value).upper()


def client_address() -> str:
    # request.remote_addr is intentionally used instead of trusting arbitrary
    # forwarding headers. The production host should set the real proxy address.
    return request.remote_addr or "unknown"


def _bucket(scope: str, identity: str) -> str:
    secret = str(current_app.config["SECRET_KEY"]).encode()
    message = f"{scope}:{identity.casefold()}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def rate_limit_exceeded(scope: str, identity: str, limit: int, window_seconds: int) -> bool:
    """Return true when a fixed-window limit has already been exhausted."""
    now = int(time.time())
    bucket = _bucket(scope, identity)
    with transaction() as connection:
        row = connection.execute(
            "SELECT window_started, hits FROM rate_limits WHERE bucket = ?", (bucket,)
        ).fetchone()
        if row is None or now - row["window_started"] >= window_seconds:
            connection.execute(
                """
                INSERT INTO rate_limits (bucket, window_started, hits)
                VALUES (?, ?, 1)
                ON CONFLICT(bucket) DO UPDATE SET window_started = excluded.window_started, hits = 1
                """,
                (bucket, now),
            )
            return False
        if row["hits"] >= limit:
            return True
        connection.execute("UPDATE rate_limits SET hits = hits + 1 WHERE bucket = ?", (bucket,))
        if secrets.randbelow(50) == 0:
            connection.execute(
                "DELETE FROM rate_limits WHERE window_started < ?", (now - 86400,)
            )
    return False


def clear_rate_limit(scope: str, identity: str) -> None:
    bucket = _bucket(scope, identity)
    with transaction() as connection:
        connection.execute("DELETE FROM rate_limits WHERE bucket = ?", (bucket,))

"""Request-level protections for the web app: CSRF tokens, login throttling, response headers."""

from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import TYPE_CHECKING

from ..fsutil import atomic_write_text

if TYPE_CHECKING:
    from .users import User

# Pages and assets are served only from this app; nothing is loaded from elsewhere.
APP_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
# The inspection report is a self-contained file with inline CSS and no scripts.
REPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
BASE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


SECRET_KEY_MIN = 32


class SecretKeyError(ValueError):
    """The session-signing key is unusable. The message never holds the key."""


def _printable_ascii(key: str) -> bool:
    return all(" " <= c <= "~" for c in key)


def load_secret_key(data_dir: Path, env_value: str | None = None) -> str:
    """The session-signing key: from the environment, else ``<data_dir>/secret_key`` (created once).

    The file holds at least ``SECRET_KEY_MIN`` printable ASCII characters, spaces and line ends
    around them aside; every key this code generates does. Anything at that path that is not such a
    file (a link to nothing, a directory, a pipe, a file that cannot be read) is refused and never
    replaced: a new key signs everyone out, and a damaged key is something the site's owner should
    see. No message holds the key.
    """
    if env_value:
        if len(env_value.strip()) < SECRET_KEY_MIN:
            raise SecretKeyError(
                f"OMOP_AGENT_WEB_SECRET must hold at least {SECRET_KEY_MIN} characters besides spaces"
            )
        return env_value
    path = Path(data_dir) / "secret_key"
    fix = (
        "Delete it to generate a new one (which signs everyone out), or put a key of at least "
        f"{SECRET_KEY_MIN} printable characters in its place, for example from `openssl rand -hex 32`, "
        "readable only by the account the app runs as."
    )
    try:
        present = path.is_symlink() or path.exists()
        if present and not path.is_file():  # a link to nothing or to itself, a directory, a pipe
            raise SecretKeyError(f"The session key file {path} is not a file the app can read a key from. {fix}")
        raw = path.read_bytes() if present else None
    except OSError as e:
        raise SecretKeyError(f"The session key file {path} cannot be read ({e.strerror or type(e).__name__}). {fix}") from None
    if raw is not None:
        try:
            key = raw.decode("ascii").strip()
        except UnicodeDecodeError:
            key = None
        if key is None or not _printable_ascii(key):
            raise SecretKeyError(
                f"The session key file {path} holds characters other than printable ASCII. {fix}"
            ) from None
        if len(key) < SECRET_KEY_MIN:
            raise SecretKeyError(f"The session key file {path} holds a key shorter than {SECRET_KEY_MIN} characters. {fix}")
        return key
    key = secrets.token_urlsafe(48)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, key + "\n", mode=0o600)
    except OSError as e:
        raise SecretKeyError(
            f"The session key file {path} could not be created ({e.strerror or type(e).__name__}). Make "
            f"{path.parent} writable by the account the app runs as, or set OMOP_AGENT_WEB_SECRET."
        ) from None
    return key


def csrf_token(session: dict) -> str:
    token = session.get("csrf")
    if not token:
        token = session["csrf"] = secrets.token_urlsafe(32)
    return token


def csrf_ok(session: dict, submitted: str | None) -> bool:
    expected = session.get("csrf")
    return bool(expected and submitted and hmac.compare_digest(str(expected), str(submitted)))


# A browser that has signed in to an account gets a signed device cookie (OWASP, "Slow Down Online
# Guessing Attacks with Device Cookies"). Sign-ins that carry a valid one for the account are limited
# by that cookie alone, so failures from elsewhere, which lock the account for every other browser,
# do not lock out its owner. The cookie names the account by a keyed hash, not by name.
DEVICE_COOKIE = "omop_agent_device"
DEVICE_MAX_AGE_S = 180 * 24 * 3600
_DEVICE_SALT = "omop-agent device cookie"


def _account_tag(secret_key: str, user: User) -> str:
    # The password hash (salted afresh at every change) is part of the tag, so changing the
    # password ends every device cookie issued before. A sign-out keeps them: it is not a change
    # of credentials, and the exemption must survive the owner signing out.
    return hmac.new(secret_key.encode(), f"device:{user.name}:{user.password}".encode(), "sha256").hexdigest()[:32]


def device_cookie(secret_key: str, user: User) -> str:
    """A new device cookie value for ``user`` (a fresh id at every sign-in)."""
    from itsdangerous import URLSafeTimedSerializer

    data = {"a": _account_tag(secret_key, user), "d": secrets.token_urlsafe(16)}
    return URLSafeTimedSerializer(secret_key, salt=_DEVICE_SALT).dumps(data)


def device_id(secret_key: str, value: str | None, user: User | None) -> str | None:
    """The id of a device cookie issued for ``user`` since its password last changed, and not older
    than DEVICE_MAX_AGE_S; else None."""
    from itsdangerous import BadData, URLSafeTimedSerializer

    if not value or user is None:
        return None
    try:
        data = URLSafeTimedSerializer(secret_key, salt=_DEVICE_SALT).loads(value, max_age=DEVICE_MAX_AGE_S)
    except BadData:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("d"), str):
        return None
    return data["d"] if hmac.compare_digest(str(data.get("a", "")), _account_tag(secret_key, user)) else None


class LoginThrottle:
    """Locks sign-in out for a while after repeated failures.

    Keys are ``kind:value``; each kind has its own limit within the window:

    * ``pair`` (user name + client address): 5. Guessing one account from one place.
    * ``user``: 20, from anywhere. Slows guessing one account from many places, without letting
      a few typos from someone else's machine lock its owner out.
    * ``ip``: 30, for any names. Slows one machine trying many accounts.
    * ``device`` (a browser with a device cookie for the account): 5. Such a sign-in is limited by
      this key only, so the three above, which anyone can trip, do not stop the account's owner.
    """

    LIMITS = {"pair": 5, "user": 20, "ip": 30, "device": 5}

    def __init__(self, window_s: float = 900, lockout_s: float = 900, limits: dict[str, int] | None = None):
        self.window_s, self.lockout_s = window_s, lockout_s
        self.limits = {**self.LIMITS, **(limits or {})}
        self._fails: dict[str, deque[float]] = defaultdict(deque)
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def keys(user: str, ip: str, device: str | None = None) -> tuple[str, ...]:
        if device:
            return (f"device:{user}|{device}",)
        return (f"pair:{user}|{ip}", f"user:{user}", f"ip:{ip}")

    def blocked(self, *keys: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return any(self._locked_until.get(k, 0) > now for k in keys)

    def failure(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                q = self._fails[k]
                q.append(now)
                while q and q[0] < now - self.window_s:
                    q.popleft()
                if len(q) >= self.limits.get(k.split(":", 1)[0], 5):
                    self._locked_until[k] = now + self.lockout_s
                    q.clear()
            if len(self._fails) > 10_000:  # forget stale entries rather than grow without bound
                for k in [k for k, q in self._fails.items() if not q or q[-1] < now - self.window_s]:
                    del self._fails[k]

    def success(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                if k.startswith(("pair:", "device:")):  # a success clears only this user's own record
                    self._fails.pop(k, None)
                    self._locked_until.pop(k, None)


def safe_next(target: str | None, default: str = "/") -> str:
    """Only same-site paths are allowed as a post-login redirect."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return default

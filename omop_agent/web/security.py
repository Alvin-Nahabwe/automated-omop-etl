"""Request-level protections for the web app: CSRF tokens, login throttling, response headers."""

from __future__ import annotations

import errno
import hmac
import logging
import os
import secrets
import stat
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import TYPE_CHECKING

from ..fsutil import atomic_write_text

if TYPE_CHECKING:
    from .users import User

log = logging.getLogger(__name__)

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
SECRET_KEY_MIN_DISTINCT = 8  # a key with fewer distinct characters (``k`` * 32) is refused


class SecretKeyError(ValueError):
    """The session-signing key is unusable. The message never holds the key."""


def _printable_ascii(key: str) -> bool:
    return all(" " <= c <= "~" for c in key)


def is_weak_key(key: str) -> bool:
    """True for a key with too little variety to be random (fewer than ``SECRET_KEY_MIN_DISTINCT``
    distinct characters). Every key ``generate_secret_key`` makes passes."""
    return len(set(key)) < SECRET_KEY_MIN_DISTINCT


def generate_secret_key() -> str:
    return secrets.token_urlsafe(48)


_MODE_WARNED: set[tuple[str, str]] = set()  # (path, what was found) warned about once per start
_MODE_WARNED_LOCK = threading.Lock()


class _StderrHandler(logging.StreamHandler):
    """Writes to whatever ``sys.stderr`` is at the moment of each record."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))

    @property
    def stream(self):  # type: ignore[override]
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:
        pass


def warnings_to_stderr() -> None:
    """Make the web app's warnings (file modes, sign-in errors) reach stderr with a level prefix
    from the command line, without relying on Python's last-resort handler. Added once, and only
    when nothing configured the ``omop_agent.web`` logger."""
    logger = logging.getLogger("omop_agent.web")
    if not logger.handlers:
        logger.addHandler(_StderrHandler())


def _warn_once(path: Path, kind: str, message: str, *args: object) -> None:
    with _MODE_WARNED_LOCK:
        if (str(path), kind) in _MODE_WARNED:
            return
        _MODE_WARNED.add((str(path), kind))
    log.warning(message, *args)


def _forget_warned(path: Path) -> None:
    with _MODE_WARNED_LOCK:
        for k in [k for k in _MODE_WARNED if k[0] == str(path)]:
            _MODE_WARNED.discard(k)


_AS_THE_APP_SEES_IT = "The path is as the app sees it (in the bundle the host's ./data is mounted at /srv/data)."


def _advice(path: Path, owner: int, refused: bool = True) -> str:
    """What to run, by who owns the file; the command is last, so it can be copied as printed. A
    file of another account has to be handed to the app's account (a bare chmod by root would leave
    the app unable to read it); a root process needs no such hand-over. ``refused`` is False when
    nothing was tried (a link's target is not changed), so no cause of a refusal is named."""
    mine = os.geteuid()
    if mine == 0:
        why = (
            "A refusal as root usually means a read-only or root-squashed mount: change the mode "
            "where the file is writable. " if refused else ""
        )
        return f"{why}Run: chmod 600 {path}"
    if owner != mine:
        return (
            f"The file belongs to uid {owner} and this process runs as uid {mine}. As root or the "
            f"owner run: chown {mine} {path} && chmod 600 {path}"
        )
    cause = "The mode may come from the mount's options. " if refused else ""
    return f"{cause}Run: chmod 600 {path}"


def narrow_open_file(fd: int, path: Path) -> None:
    """``narrow_file_mode`` for a regular file that is already open (``fd``, which names ``path``)."""
    try:
        st = os.fstat(fd)
    except OSError as e:
        _warn_once(path, "fstat", "%s could not be checked for who can read it (%s).", path, e.strerror or type(e).__name__)
        return
    before = stat.S_IMODE(st.st_mode)
    if not before & 0o077:
        _forget_warned(path)  # private now: a later widening is news again
        return
    error: OSError | None = None
    try:
        os.fchmod(fd, 0o600)
    except OSError as e:
        error = e
    try:
        after = stat.S_IMODE(os.fstat(fd).st_mode)
    except OSError:
        after = 0o600 if error is None else before  # the change itself did not fail
    if after & 0o077:
        why = f" ({error.strerror or type(error).__name__})" if error else " (the filesystem kept the mode)"
        advice = _advice(path, st.st_uid)
        _warn_once(
            path, f"{before:04o}",
            "%s is accessible to other accounts (mode %04o) and its mode could not be narrowed%s. %s %s",
            path, before, why, _AS_THE_APP_SEES_IT, advice,
        )
        return
    log.warning("%s was accessible to other accounts (mode %04o); its mode was narrowed to 0600.", path, before)


def narrow_file_mode(path: Path) -> None:
    """Narrow a data-directory file that grants any group or other permission to 0600, and say so.

    The warning names the path and the modes, never the contents. A link is not followed (its target
    is not ours to change; one to a file others can access is warned about) and anything that is not
    a regular file is left to its reader. When the mode cannot be narrowed (the file belongs to
    another account, or the filesystem ignores modes) the warning says what to run, once per start
    per file and mode, and the caller goes on: such a file is already in use and refusing to start
    would not make it private. The change is made on an open descriptor, so a file swapped for a
    link in between is not followed.
    """
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return  # not there: the reader reports that in its own way
    except OSError as e:
        _warn_once(path, "lstat", "%s could not be checked for who can read it (%s).", path, e.strerror or type(e).__name__)
        return
    if stat.S_ISLNK(st.st_mode):  # not followed: the target is not ours to change, but say so
        try:
            target = Path(os.path.realpath(path))
            tst = os.stat(target)
        except FileNotFoundError:
            return  # a link to nothing: the reader refuses it, and says so
        except OSError as e:
            _warn_once(
                path, "link", "%s is a link whose target could not be examined (%s).", path, e.strerror or type(e).__name__
            )
            return
        if stat.S_ISREG(tst.st_mode) and tst.st_mode & 0o077:
            mode = stat.S_IMODE(tst.st_mode)
            _warn_once(
                path, f"link-{mode:04o}",
                "%s is a link to a file accessible to other accounts (mode %04o); the target is not changed. %s %s",
                path, mode, _AS_THE_APP_SEES_IT, _advice(target, tst.st_uid, refused=False),
            )
        else:
            _forget_warned(path)  # private now: a later widening is news again
        return
    if not stat.S_ISREG(st.st_mode):
        return
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        if st.st_mode & 0o077:
            _warn_once(
                path, f"{stat.S_IMODE(st.st_mode):04o}",
                "%s is accessible to other accounts (mode %04o) and could not be opened to narrow it (%s). %s %s",
                path, stat.S_IMODE(st.st_mode), e.strerror or type(e).__name__, _AS_THE_APP_SEES_IT,
                _advice(path, st.st_uid),
            )
        return
    try:
        narrow_open_file(fd, path)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def load_secret_key(data_dir: Path, env_value: str | None = None) -> str:
    """The session-signing key: from the environment, else ``<data_dir>/secret_key`` (created once).

    The file holds at least ``SECRET_KEY_MIN`` printable ASCII characters, spaces and line ends
    around them aside; every key this code generates does. Anything at that path that is not such a
    file (a link to nothing, a directory, a pipe, a file that cannot be read) is refused and never
    replaced: a new key signs everyone out, and a damaged key is something the site's owner should
    see. No message holds the key.
    """
    narrow_file_mode(Path(data_dir) / "secret_key")  # whichever key is used, a key file there is protected
    if env_value:
        if len(env_value.strip()) < SECRET_KEY_MIN:
            raise SecretKeyError(
                f"OMOP_AGENT_WEB_SECRET must hold at least {SECRET_KEY_MIN} characters besides spaces"
            )
        if is_weak_key(env_value.strip()):
            raise SecretKeyError(
                f"OMOP_AGENT_WEB_SECRET holds fewer than {SECRET_KEY_MIN_DISTINCT} different characters, "
                "too little variety for a signing key. Set a new one, for example from "
                "`openssl rand -hex 32` (this signs everyone out), or unset it to use the key in "
                f"{Path(data_dir) / 'secret_key'}."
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
        if is_weak_key(key):
            raise SecretKeyError(
                f"The session key file {path} holds a key with fewer than {SECRET_KEY_MIN_DISTINCT} "
                f"different characters, too little variety for a signing key. {fix} Or set a new "
                "OMOP_AGENT_WEB_SECRET."
            )
        return key
    key = generate_secret_key()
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
        self._inflight: dict[str, int] = defaultdict(int)  # attempts begun and not yet resolved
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

    def begin(self, *keys: str) -> bool:
        """``attempt`` as a yes/no: True when the attempt is refused."""
        return self.attempt(*keys) != "ok"

    def attempt(self, *keys: str) -> str:
        """Check the keys and, in the same step, count a password check as started. Returns "locked"
        (a lockout is in force, or the failures in the window alone reach a key's limit), "busy"
        (only the checks still running bring a key to its limit: a retry in a moment may pass) or
        "ok". A refused attempt counts for nothing. Every attempt that gets "ok" must end in
        ``failure``, ``success`` or ``release``, so concurrent attempts cannot all pass the check
        while a slow password hash runs."""
        now = time.monotonic()
        with self._lock:
            busy = False
            for k in keys:
                if self._locked_until.get(k, 0) > now:
                    return "locked"
                recent = sum(1 for t in self._fails.get(k, ()) if t >= now - self.window_s)
                limit = self.limits.get(k.split(":", 1)[0], 5)
                if recent >= limit:
                    return "locked"
                busy = busy or recent + self._inflight.get(k, 0) >= limit
            if busy:
                return "busy"
            for k in keys:
                self._inflight[k] += 1
            return "ok"

    def _resolve(self, keys: tuple[str, ...]) -> None:  # the caller holds the lock
        for k in keys:
            n = self._inflight.get(k, 0)
            if n > 1:
                self._inflight[k] = n - 1
            elif n == 1:
                del self._inflight[k]
            else:  # nothing in flight on this key: a resolve with no begin, a bug in the caller
                # (with another attempt in flight the count cannot tell the two apart and takes its slot)
                log.error("sign-in throttle: in-flight count of key %s would go below zero; left at zero", k, stack_info=True)

    def release(self, *keys: str) -> None:
        """End an attempt that was begun but ended with neither a wrong nor a right password (an error)."""
        with self._lock:
            self._resolve(keys)

    def failure(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._resolve(keys)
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
            self._resolve(keys)
            for k in keys:
                if k.startswith(("pair:", "device:")):  # a success clears only this user's own record
                    self._fails.pop(k, None)
                    self._locked_until.pop(k, None)


def safe_next(target: str | None, default: str = "/") -> str:
    """Only same-site paths are allowed as a post-login redirect."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return default

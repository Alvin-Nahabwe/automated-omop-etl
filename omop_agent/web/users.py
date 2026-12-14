"""Local accounts for the review web app.

Accounts live in ``<data_dir>/users.json`` (readable only by the app's own user) and are
managed with ``omop-agent users ...`` on the server, so whoever can run commands there
administers the app. Passwords are stored as scrypt hashes, never in clear. Roles, each
including the ones before it:

* ``viewer``: reads projects, ETL specs, mappings, run logs and reports;
* ``reviewer``: also edits mappings and approves the review gates;
* ``operator``: also starts and stops pipeline runs.

Every change to an account (password, role, disabling it) bumps its ``epoch``, which signs
out the sessions it already has.

This module uses only the standard library so ``omop-agent users`` works without the web
extras installed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import errno
import json
import logging
import os
import stat
import threading
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from ..fsutil import atomic_write_text, file_lock
from ..workspace import utcnow

ROLES = ("viewer", "reviewer", "operator")
MIN_PASSWORD_LENGTH = 10
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,39}$")
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


log = logging.getLogger(__name__)


class UserError(ValueError):
    """An account change that cannot be made (unknown user, weak password, ...)."""


class AccountsUnavailable(UserError):
    """The accounts file is there but cannot be examined or read: nothing is known about any account,
    so nobody can be signed in until it is repaired. The message names the path; show it to the
    operator, not to a visitor."""

    recoveries: int | None = None  # set by UserStore._load: the store's recoveries when this read failed


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **_SCRYPT)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${b64(salt)}${b64(digest)}"


_SCRYPT_MAXMEM = 2**30  # scrypt's default memory limit rejects valid hashes made with stronger parameters


def verify_password(password: str, stored: str, account: str = "") -> bool:
    who = account or "?"
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
    except (ValueError, AttributeError):
        # Never the hash or the password. The account cannot sign in until its password is set again.
        log.warning("the stored password hash of account '%s' is corrupt; set the password again", who)
        return False
    if scheme != "scrypt":
        log.warning("the stored password hash of account '%s' has an unsupported scheme; set the password again", who)
        return False
    try:
        pw = password.encode()
    except UnicodeEncodeError:
        return False  # not a password anyone could have set
    try:
        expected = base64.b64decode(digest)
        got = hashlib.scrypt(
            pw, salt=base64.b64decode(salt), dklen=len(expected), n=int(n), r=int(r), p=int(p),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        log.warning("the stored password hash of account '%s' is corrupt; set the password again", who)
        return False
    return hmac.compare_digest(got, expected)


_DUMMY_HASH = hash_password("not a real password: used to time unknown users")


@dataclass
class User:
    name: str
    role: str
    password: str = ""
    full_name: str = ""
    active: bool = True
    epoch: int = 0
    created_at: str = ""

    def can(self, role: str) -> bool:
        """True when this account is active and has ``role`` or a higher one."""
        return self.active and ROLES.index(self.role) >= ROLES.index(role)

    @property
    def display(self) -> str:
        return self.full_name or self.name


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise UserError(f"passwords need at least {MIN_PASSWORD_LENGTH} characters")


# What `_save` writes for each account (besides "name", which is the key): field -> accepted types.
_ACCOUNT_FIELDS: dict[str, tuple[type, ...]] = {
    "role": (str,), "password": (str,), "full_name": (str,), "active": (bool,), "epoch": (int,), "created_at": (str,),
}


def _accounts_problem(raw: object) -> str | None:
    """Why ``raw`` (the parsed users.json) is not what this program writes, or None. Every version
    writes each account under a name ``add`` accepts, with all six fields and their types, so anything
    else is refused rather than completed or guessed. Names are quoted with ``repr`` (no control
    character reaches the log); values are never quoted (a value can be a password hash)."""
    if not isinstance(raw, dict):
        return "it is not an object of accounts"
    for name, entry in raw.items():
        if not USERNAME.fullmatch(name):
            return f"the account name {name!r} is not one this program creates"
        if not isinstance(entry, dict):
            return f"the entry of account {name!r} is not an object"
        missing = [key for key in _ACCOUNT_FIELDS if key not in entry]
        if missing:
            return f"account {name!r} has no {', '.join(missing)}"
        for key, value in entry.items():
            kinds = _ACCOUNT_FIELDS.get(key)
            if kinds is None:
                return f"account {name!r} has a field this program does not write ({key!r})"
            if not isinstance(value, kinds) or (kinds == (int,) and isinstance(value, bool)):
                return (f"the field {key!r} of account {name!r} is not a "
                        f"{'whole number' if kinds == (int,) else kinds[0].__name__}, as this program writes it")
        if entry["role"] not in ROLES:
            return f"account {name!r} has a role that is not one of {', '.join(ROLES)}"
    return None


class UserStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "users.json"
        self._seen_accounts = False  # a read found accounts: a missing file is then an outage, not a first run
        self._state = threading.Lock()  # the app's threads share one store
        self._failures = 0  # failed reads so far
        self._failed_at: int | None = None  # the failure not yet followed by a good read that began after it
        self.recoveries = 0  # such good reads (the app logs the next outage afresh)
        self._done = 0  # good reads finished so far
        self._seen_at = 0  # _done when the last read that found accounts finished

    # ---- storage -----------------------------------------------------------------------
    def check_path(self, for_write: bool = False) -> bool:
        """True when ``users.json`` is there. Refuses (``AccountsUnavailable``) one that is a link to nothing
        (an unmounted backup or volume), a link loop, not a regular file, or that cannot be examined:
        reading such a file as "no accounts" would hide the problem. For writing a link is refused too,
        so a change never replaces the link or goes to a file the operator did not mean (``UserError``)."""
        try:
            lst = os.lstat(self.path)
        except FileNotFoundError:
            return False
        except OSError as e:
            raise AccountsUnavailable(f"The accounts file {self.path} cannot be examined ({e.strerror or type(e).__name__}).") from None
        st = lst
        if stat.S_ISLNK(lst.st_mode):
            try:
                st = os.stat(self.path)
            except FileNotFoundError:
                raise AccountsUnavailable(
                    f"The accounts file {self.path} is a link to nothing ({os.readlink(self.path)}). Mount or "
                    "restore its target, or remove the link to start with no accounts."
                ) from None
            except OSError as e:
                if e.errno == errno.ELOOP:
                    raise AccountsUnavailable(f"The accounts file {self.path} is a link loop; remove the link.") from None
                raise AccountsUnavailable(f"The accounts file {self.path} cannot be examined ({e.strerror or type(e).__name__}).") from None
            if for_write:
                raise UserError(
                    f"The accounts file {self.path} is a link to {os.path.realpath(self.path)}; changes would "
                    "replace the link. Replace the link with the file (or run the command on the target's data directory)."
                )
        if not stat.S_ISREG(st.st_mode):
            raise AccountsUnavailable(f"The accounts file {self.path} is not a regular file.")
        return True

    def _load(self) -> dict[str, User]:
        with self._state:
            started = self._failures
            born = self._done  # good reads finished before this one began (compared with _seen_at below)
        try:
            users = self._read()
        except AccountsUnavailable as e:
            with self._state:
                self._failures += 1
                self._failed_at = self._failures
                e.recoveries = self.recoveries
            raise
        with self._state:
            # a good read that began before the last failure says nothing about the file now
            if self._failed_at is not None and started >= self._failed_at:
                self._failed_at = None
                self.recoveries += 1
                # logged under the lock, so that a later failure is never logged before it
                log.warning("the accounts file %s can be read again; pages answer normally", self.path)
            self._done += 1
            if users:  # accounts seen by any read: in doubt, a missing file is an outage
                self._seen_accounts, self._seen_at = True, self._done
            elif born >= self._seen_at:  # it looked after every read that found accounts had finished
                self._seen_accounts = False  # a file reset by hand to no accounts is a first run again
        return users

    def _read(self) -> dict[str, User]:
        from .security import narrow_file_mode

        narrow_file_mode(self.path)  # a copy or restore with wider modes is narrowed, with a warning
        if not self.check_path():
            if self._seen_accounts:
                raise AccountsUnavailable(
                    f"The accounts file {self.path} was there and is now missing. Restore it, or, to start again "
                    "from no accounts, create the first account with `omop-agent users add`."
                )
            return {}
        try:
            text = self.path.read_text()
        except OSError as e:
            raise AccountsUnavailable(f"The accounts file {self.path} cannot be read ({e.strerror or type(e).__name__}).") from None
        except ValueError:  # not UTF-8; the message would quote a byte of the file
            raise AccountsUnavailable(f"The accounts file {self.path} is not valid: it is not text.") from None
        if not text.strip():  # the program never writes an empty file
            raise AccountsUnavailable(f"The accounts file {self.path} is not valid: it is empty.")
        try:
            raw = json.loads(text)
        except (ValueError, RecursionError):  # RecursionError: nested too deep for the parser
            raise AccountsUnavailable(f"The accounts file {self.path} is not valid: it is not the JSON this program writes.") from None
        problem = _accounts_problem(raw)
        if problem:  # checked before any account is built, so a later TypeError is a defect and is not caught
            raise AccountsUnavailable(f"The accounts file {self.path} is not valid: {problem}.")
        return {name: User(name=name, **u) for name, u in raw.items()}

    def _save(self, users: dict[str, User]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.check_path(for_write=True)  # never replace a link or a pipe
        data = {name: {k: v for k, v in asdict(u).items() if k != "name"} for name, u in sorted(users.items())}
        atomic_write_text(self.path, json.dumps(data, indent=2) + "\n", mode=0o600)

    def _change(self, name: str, fn) -> User:
        with file_lock(self.data_dir / ".users.lock"):
            users = self._load()
            user = users.get(name)
            if user is None:
                raise UserError(f"no user named '{name}'")
            fn(user)
            user.epoch += 1
            self._save(users)
            return user

    # ---- queries -----------------------------------------------------------------------
    def get(self, name: str) -> User | None:
        return self._load().get(name)

    def list(self) -> list[User]:
        return sorted(self._load().values(), key=lambda u: u.name)

    def authenticate(self, name: str, password: str) -> User | None:
        """The active user with this name and password, else None (in about the same time)."""
        user = self.get(name.strip().lower())
        ok = verify_password(password, user.password if user else _DUMMY_HASH, user.name if user else "")
        return user if (user is not None and ok and user.active) else None

    # ---- changes -----------------------------------------------------------------------
    def add(self, name: str, password: str, role: str, full_name: str = "") -> User:
        name = name.strip().lower()
        if not USERNAME.match(name):
            raise UserError("user names are 2-40 characters: lower-case letters, digits, '.', '_' or '-'")
        if role not in ROLES:
            raise UserError(f"role must be one of: {', '.join(ROLES)}")
        check_password(password)
        with file_lock(self.data_dir / ".users.lock"):
            users = self._load()
            if name in users:
                raise UserError(f"user '{name}' already exists")
            user = User(
                name=name, role=role, password=hash_password(password), full_name=full_name.strip(),
                created_at=utcnow().isoformat(timespec="seconds"),
            )
            users[name] = user
            self._save(users)
            return user

    def set_password(self, name: str, password: str) -> User:
        check_password(password)
        return self._change(name, lambda u: setattr(u, "password", hash_password(password)))

    def set_role(self, name: str, role: str) -> User:
        if role not in ROLES:
            raise UserError(f"role must be one of: {', '.join(ROLES)}")
        return self._change(name, lambda u: setattr(u, "role", role))

    def set_active(self, name: str, active: bool) -> User:
        return self._change(name, lambda u: setattr(u, "active", active))

    def sign_out_everywhere(self, name: str) -> User:
        return self._change(name, lambda u: None)

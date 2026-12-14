"""The web app's data-directory files (modes, weak keys) and the atomic sign-in throttle."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

import pytest

LOGGER = "omop_agent.web.security"
SECRET = "Zq7" + "abcdefghij" * 4


def _modes(path) -> int:
    return path.stat().st_mode & 0o777


# ---- file modes ------------------------------------------------------------------------


def test_a_session_key_file_with_group_or_other_access_is_narrowed_with_a_warning(tmp_path, caplog):
    from omop_agent.web.security import load_secret_key

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert load_secret_key(tmp_path) == SECRET
    assert _modes(path) == 0o600
    assert [str(path) in r.getMessage() for r in caplog.records] == [True]
    assert SECRET not in caplog.text


def test_a_private_session_key_file_is_left_alone_silently(tmp_path, caplog):
    from omop_agent.web.security import load_secret_key

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(0o400)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        load_secret_key(tmp_path)
    assert _modes(path) == 0o400 and not caplog.records


def test_users_json_with_other_access_is_narrowed_when_read(tmp_path, caplog):
    from omop_agent.web.users import UserStore

    store = UserStore(tmp_path)
    store.add("olive", "a password long enough", "operator")
    store.path.chmod(0o664)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert [u.name for u in UserStore(tmp_path).list()] == ["olive"]
    assert _modes(store.path) == 0o600
    assert any(str(store.path) in r.getMessage() for r in caplog.records)
    assert "scrypt" not in caplog.text


def test_the_cli_users_commands_narrow_users_json_too(tmp_path, caplog):
    from typer.testing import CliRunner

    from omop_agent.cli import app
    from omop_agent.web.users import UserStore

    store = UserStore(tmp_path)
    store.add("olive", "a password long enough", "operator")
    store.path.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        result = CliRunner().invoke(app, ["users", "list", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0 and "olive" in result.output
    assert _modes(store.path) == 0o600
    assert str(store.path) in caplog.text


def test_the_app_narrows_all_three_files_at_start_and_serves(tmp_path, caplog):
    from fastapi.testclient import TestClient

    from omop_agent.web.app import create_app
    from omop_agent.web.users import UserStore

    data = tmp_path / "data"
    UserStore(data).add("olive", "a password long enough", "operator")
    (data / "secret_key").write_text(SECRET + "\n")
    (data / "access.jsonl").write_text("{}\n")
    for name in ("secret_key", "users.json", "access.jsonl"):
        (data / name).chmod(0o644)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        client = TestClient(create_app(tmp_path / "projects", data))
    assert client.get("/healthz").status_code == 200
    for name in ("secret_key", "users.json", "access.jsonl"):
        assert _modes(data / name) == 0o600, name
        assert any(str(data / name) in r.getMessage() for r in caplog.records), name
    assert SECRET not in caplog.text


def test_a_mode_that_cannot_be_narrowed_is_warned_about_and_start_goes_on(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import load_secret_key

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(0o644)

    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", refuse)
    monkeypatch.setattr(os, "chmod", refuse)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert load_secret_key(tmp_path) == SECRET
    assert _modes(path) == 0o644
    assert f"chmod 600 {path}" in caplog.text and "accessible to other accounts" in caplog.text
    assert SECRET not in caplog.text


def test_a_filesystem_that_ignores_modes_is_warned_about(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import load_secret_key, narrow_file_mode

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(0o644)
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert load_secret_key(tmp_path) == SECRET
        narrow_file_mode(path)
        narrow_file_mode(path)
    assert f"chmod 600 {path}" in caplog.text
    assert caplog.text.count("chmod 600") == 1  # once per start, though users.json is read per request


def test_a_link_to_a_key_file_is_not_followed_but_is_warned_about_once(tmp_path, caplog):
    from omop_agent.web.security import load_secret_key, narrow_file_mode

    target = tmp_path / "mounted" / "key"
    target.parent.mkdir()
    target.write_text(SECRET + "\n")
    target.chmod(0o644)
    (tmp_path / "data").mkdir()
    link = tmp_path / "data" / "secret_key"
    link.symlink_to(target)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert load_secret_key(tmp_path / "data") == SECRET
        narrow_file_mode(link)
        narrow_file_mode(link)
    assert _modes(target) == 0o644
    assert caplog.text.count(f"chmod 600 {target}") == 1 and "link" in caplog.text
    assert SECRET not in caplog.text


def test_a_session_key_file_is_narrowed_even_when_the_environment_supplies_the_key(tmp_path, caplog):
    from omop_agent.web.security import load_secret_key

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert load_secret_key(tmp_path, "Env" + "abcdefghij" * 4) == "Env" + "abcdefghij" * 4
    assert _modes(path) == 0o600 and str(path) in caplog.text


# ---- weak keys -------------------------------------------------------------------------


@pytest.mark.parametrize("weak", ["k" * 32, "k" * 64, "ab" * 20, "abcdefg" * 6, "1234567" * 8])
def test_a_key_file_with_fewer_than_8_distinct_characters_is_refused_and_kept(tmp_path, weak):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    path = tmp_path / "secret_key"
    path.write_text(weak + "\n")
    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path)
    message = str(err.value)
    assert str(path) in message and "signs everyone out" in message and "OMOP_AGENT_WEB_SECRET" in message
    assert weak not in message
    assert path.read_text() == weak + "\n"  # never regenerated


@pytest.mark.parametrize("weak", ["k" * 40, "ab" * 20, "abcdefg" * 6])
def test_a_secret_from_the_environment_with_fewer_than_8_distinct_characters_is_refused(tmp_path, weak):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path, weak)
    assert "OMOP_AGENT_WEB_SECRET" in str(err.value) and weak not in str(err.value)
    assert "new" in str(err.value)


def test_a_key_with_8_distinct_characters_is_used(tmp_path):
    from omop_agent.web.security import load_secret_key

    key = "abcdefgh" * 5
    (tmp_path / "secret_key").write_text(key + "\n")
    assert load_secret_key(tmp_path) == key
    assert load_secret_key(tmp_path / "other", key) == key


def test_ten_thousand_generated_keys_all_pass_the_weak_key_check(tmp_path):
    from omop_agent.web.security import SECRET_KEY_MIN, generate_secret_key, is_weak_key

    keys = [generate_secret_key() for _ in range(10_000)]
    assert len(set(keys)) == 10_000
    assert not any(is_weak_key(k) or len(k) < SECRET_KEY_MIN for k in keys)


def test_the_app_refuses_to_start_on_a_weak_key(tmp_path):
    from omop_agent.web.app import create_app
    from omop_agent.web.security import SecretKeyError

    with pytest.raises(SecretKeyError):
        create_app(tmp_path / "projects", tmp_path / "data", secret_key="k" * 40)


# ---- the sign-in throttle is atomic ----------------------------------------------------


def test_concurrent_wrong_passwords_get_at_most_the_limit_of_password_checks():
    from omop_agent.web.security import LoginThrottle

    limit, threads = 5, 40
    t = LoginThrottle(limits={"pair": limit})
    checks, lock, go = [], threading.Lock(), threading.Barrier(threads)

    def attempt():
        keys = t.keys("rita", "10.0.0.5")
        go.wait()
        if t.begin(*keys):
            return
        try:
            with lock:
                checks.append(1)
            time.sleep(0.2)  # the slow password hash
        except BaseException:
            t.release(*keys)
            raise
        t.failure(*keys)

    workers = [threading.Thread(target=attempt) for _ in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert len(checks) == limit
    assert t.blocked(*t.keys("rita", "10.0.0.5"))


def test_in_flight_attempts_count_for_every_key():
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle(limits={"user": 3})  # the same account from four addresses
    assert [t.begin(*t.keys("rita", f"10.0.0.{i}")) for i in range(4)] == [False, False, False, True]
    t = LoginThrottle(limits={"ip": 3})  # four accounts from one address
    assert [t.begin(*t.keys(f"u{i}", "1.1.1.1")) for i in range(4)] == [False, False, False, True]
    t = LoginThrottle(limits={"user": 1})  # a refused attempt counts for nothing, on any key
    assert not t.begin(*t.keys("rita", "1.1.1.1"))
    assert t.begin(*t.keys("rita", "2.2.2.2"))
    assert "pair:rita|2.2.2.2" not in t._inflight and "ip:2.2.2.2" not in t._inflight


def test_a_released_or_resolved_attempt_frees_its_slot_and_a_raise_leaks_nothing():
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle(limits={"pair": 2})
    keys = t.keys("rita", "10.0.0.5")
    assert not t.begin(*keys)
    t.release(*keys)
    assert not t.begin(*keys)
    t.success(*keys)
    assert not t.begin(*keys) and not t.begin(*keys)
    assert t.begin(*keys)  # two in flight: the third waits
    t.failure(*keys)
    t.release(*keys)
    assert not t._inflight  # nothing left counted once every attempt is resolved


def test_the_device_key_is_the_only_key_of_a_device_sign_in():
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle()
    assert t.keys("rita", "10.0.0.5", "dev1") == ("device:rita|dev1",)
    for _ in range(5):  # the pair, user and ip keys are at their limits ...
        assert not t.begin(*t.keys("rita", "10.0.0.5"))
        t.failure(*t.keys("rita", "10.0.0.5"))
    assert t.blocked(*t.keys("rita", "10.0.0.5"))
    assert not t.begin(*t.keys("rita", "10.0.0.5", "dev1"))  # ... and the device key is not counted with them


def test_a_correct_password_clears_the_pair_record_after_begin_and_failure():
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle()
    keys = t.keys("rita", "10.0.0.5")
    for _ in range(4):
        assert not t.begin(*keys)
        t.failure(*keys)
    assert not t.begin(*keys)
    t.success(*keys)
    for _ in range(4):
        assert not t.begin(*keys)
        t.failure(*keys)
    assert not t.begin(*keys)  # 4 + 4 failures would have locked the pair at 5 had the success not cleared it


def test_the_sign_in_route_checks_at_most_the_limit_of_passwords_under_concurrency(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from omop_agent.web import app as web_app
    from omop_agent.web.users import UserStore

    data = tmp_path / "data"
    UserStore(data).add("rita", "a password long enough", "reviewer")
    app = web_app.create_app(tmp_path / "projects", data, secret_key="Zq7" + "abcdefghij" * 4)
    calls, lock = [], threading.Lock()

    def slow(self, name, password):
        with lock:
            calls.append(1)
        time.sleep(0.3)
        return None

    monkeypatch.setattr(UserStore, "authenticate", slow)
    statuses, n = [], 25

    def attempt():
        client = TestClient(app)
        import re

        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        r = client.post("/login", data={"username": "rita", "password": "wrong password", "csrf_token": token},
                        follow_redirects=False)
        with lock:
            statuses.append(r.status_code)

    workers = [threading.Thread(target=attempt) for _ in range(n)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert len(calls) <= 5, len(calls)
    assert sorted(set(statuses)) == [401, 429] and statuses.count(401) == len(calls)


def test_a_sign_in_that_raises_leaves_no_attempt_counted(tmp_path, monkeypatch):
    import re

    from fastapi.testclient import TestClient

    from omop_agent.web import app as web_app
    from omop_agent.web.users import UserStore

    data = tmp_path / "data"
    UserStore(data).add("rita", "a password long enough", "reviewer")
    app = web_app.create_app(tmp_path / "projects", data, secret_key="Zq7" + "abcdefghij" * 4)

    def boom(self, name, password):
        raise RuntimeError("database of accounts unreadable")

    monkeypatch.setattr(UserStore, "authenticate", boom)
    client = TestClient(app, raise_server_exceptions=False)
    for _ in range(12):
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        r = client.post("/login", data={"username": "rita", "password": "x", "csrf_token": token},
                        follow_redirects=False)
        assert r.status_code == 500  # never 429: an attempt that raised is not counted as in flight


# ---- silent-failure follow-ups ---------------------------------------------------------


def test_a_refusal_caused_only_by_checks_in_flight_is_told_apart_from_a_lockout():
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle(limits={"pair": 2})
    keys = t.keys("rita", "10.0.0.5")
    assert [t.attempt(*keys) for _ in range(3)] == ["ok", "ok", "busy"]
    t.failure(*keys)
    t.failure(*keys)  # two failures reach the limit: now a lockout
    assert t.attempt(*keys) == "locked" and t.begin(*keys)


def test_the_sign_in_route_says_busy_for_in_flight_refusals_and_logs_login_busy(tmp_path, monkeypatch):
    import re

    from fastapi.testclient import TestClient

    from omop_agent.web import app as web_app
    from omop_agent.web import security
    from omop_agent.web.users import UserStore

    data = tmp_path / "data"
    UserStore(data).add("rita", "a password long enough", "reviewer")
    app = web_app.create_app(tmp_path / "projects", data, secret_key=SECRET)
    client = TestClient(app, raise_server_exceptions=False)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    monkeypatch.setattr(
        security.LoginThrottle, "attempt", lambda self, *k: "busy", raising=True
    )
    r = client.post("/login", data={"username": "rita", "password": "x", "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 429 and "at once" in r.text and "15 minutes" not in r.text
    log = (data / "access.jsonl").read_text()
    assert '"login_busy"' in log and '"login_blocked"' not in log
    monkeypatch.setattr(security.LoginThrottle, "attempt", lambda self, *k: "locked", raising=True)
    r = client.post("/login", data={"username": "rita", "password": "x", "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 429 and "15 minutes" in r.text and '"login_blocked"' in (data / "access.jsonl").read_text()


def test_a_data_file_that_cannot_be_examined_is_warned_about_once(tmp_path, caplog, monkeypatch):
    from omop_agent.web import security

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    real = os.lstat

    def lstat(p, *a, **k):
        if str(p) == str(path):
            raise PermissionError(13, "Permission denied")
        return real(p, *a, **k)

    monkeypatch.setattr(os, "lstat", lstat)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        security.narrow_file_mode(path)
        security.narrow_file_mode(path)
    assert caplog.text.count("could not be checked") == 1 and "Permission denied" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        security.narrow_file_mode(tmp_path / "missing")
    assert not caplog.records  # a missing file is the reader's business


def test_a_count_never_goes_below_zero(caplog):
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle()
    keys = t.keys("rita", "10.0.0.5")
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        t.release(*keys)
    assert "below zero" in caplog.text and not t._inflight
    assert t.attempt(*keys) == "ok" and t._inflight[keys[0]] == 1


def test_an_error_in_the_password_check_is_logged_by_type_only_and_reraised(tmp_path, monkeypatch):
    import json
    import re

    from fastapi.testclient import TestClient

    from omop_agent.web import app as web_app
    from omop_agent.web.users import UserStore

    data = tmp_path / "data"
    UserStore(data).add("rita", "a password long enough", "reviewer")
    app = web_app.create_app(tmp_path / "projects", data, secret_key=SECRET)

    def boom(self, name, password):
        raise RuntimeError("detail with a secret value 12345")

    monkeypatch.setattr(UserStore, "authenticate", boom)
    client = TestClient(app, raise_server_exceptions=False)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    r = client.post("/login", data={"username": "rita", "password": "x", "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 500
    lines = [json.loads(x) for x in (data / "access.jsonl").read_text().splitlines()]
    err = [x for x in lines if x["event"] == "login_error"]
    assert len(err) == 1 and err[0]["user"] == "rita" and err[0]["error"] == "RuntimeError"
    assert "12345" not in (data / "access.jsonl").read_text()


def test_a_log_failure_does_not_replace_the_original_error(tmp_path, monkeypatch):
    import re

    from fastapi.testclient import TestClient

    from omop_agent.web import app as web_app
    from omop_agent.web.users import UserStore

    data = tmp_path / "data"
    UserStore(data).add("rita", "a password long enough", "reviewer")
    app = web_app.create_app(tmp_path / "projects", data, secret_key=SECRET)
    monkeypatch.setattr(UserStore, "authenticate", lambda self, n, p: (_ for _ in ()).throw(KeyError("original")))
    client = TestClient(app, raise_server_exceptions=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    real_open = os.open

    def no_log(p, *a, **k):
        if str(p).endswith("access.jsonl"):
            raise OSError(28, "No space left on device")
        return real_open(p, *a, **k)

    monkeypatch.setattr(os, "open", no_log)
    with pytest.raises(KeyError):
        client.post("/login", data={"username": "rita", "password": "x", "csrf_token": token}, follow_redirects=False)


def test_a_file_widened_again_after_a_failed_narrowing_is_warned_about_again(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(0o644)
    with monkeypatch.context() as m:
        m.setattr(os, "fchmod", lambda *a, **k: None)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            narrow_file_mode(path)
    assert caplog.text.count("chmod 600") == 1
    path.chmod(0o600)
    narrow_file_mode(path)  # found private: forgotten
    path.chmod(0o644)
    with monkeypatch.context() as m:
        m.setattr(os, "fchmod", lambda *a, **k: None)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            narrow_file_mode(path)
    assert caplog.text.count("chmod 600") == 2


# ---- third silent-failure pass ---------------------------------------------------------


def test_the_message_for_a_file_of_another_owner_advises_chown_to_the_running_uid(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 4242)  # not root: root is advised chmod only
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "users.json"
    path.write_text("{}\n")
    path.chmod(0o644)
    real, other = os.fstat, os.geteuid() + 1

    def fstat(fd):
        fields = list(real(fd))
        fields[4] = other  # st_uid: the file belongs to another account
        return os.stat_result(fields)

    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "fchmod", refuse)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    uid = os.geteuid()
    assert f"chown {uid} {path} && chmod 600 {path}" in caplog.text
    assert f"uid {uid}" in caplog.text and f"uid {other}" in caplog.text and "as the app sees it" in caplog.text


def test_the_message_for_a_read_only_mount_keeps_chmod_and_names_the_mount(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "users.json"
    path.write_text("{}\n")
    path.chmod(0o644)

    def refuse(*a, **k):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(os, "fchmod", refuse)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    assert f"chmod 600 {path}" in caplog.text and "chown" not in caplog.text and "mount" in caplog.text


def test_a_narrowing_that_worked_is_not_reported_as_failed_when_the_check_after_it_fails(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(0o644)

    real, calls, inode = os.fstat, [], path.stat().st_ino

    def broken(fd):  # the check after the change fails; the first one, before it, works
        st = real(fd)
        if st.st_ino != inode:  # another descriptor (pytest's own capture files on Python 3.11)
            return st
        calls.append(fd)
        if len(calls) > 1:
            raise OSError(5, "Input/output error")
        return st

    monkeypatch.setattr(os, "fstat", broken)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    assert "could not be narrowed" not in caplog.text and "narrowed to 0600" in caplog.text
    assert _modes(path) == 0o600


def test_the_warned_set_is_keyed_on_the_mode_too(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        path.chmod(0o644)
        narrow_file_mode(path)
        narrow_file_mode(path)
        path.chmod(0o666)
        narrow_file_mode(path)
    assert caplog.text.count("chmod 600") == 2


def test_the_cli_warnings_reach_stderr_with_a_level_without_pytests_log_capture(tmp_path):
    import subprocess
    import sys

    from omop_agent.web.users import UserStore

    UserStore(tmp_path).add("olive", "a password long enough", "operator")
    (tmp_path / "users.json").chmod(0o644)
    code = (
        "import sys; from omop_agent.cli import app; "
        f"sys.argv=['omop-agent','users','list','--data-dir',{str(tmp_path)!r}]; app()"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": os.getcwd()})
    assert r.returncode == 0, r.stderr
    assert f"WARNING: {tmp_path / 'users.json'} was accessible" in r.stderr
    assert r.stderr.count("WARNING:") == 1 and "olive" in r.stdout


def test_the_stderr_handler_is_added_once_and_only_when_none_exists():
    from omop_agent.web.security import warnings_to_stderr

    logger = logging.getLogger("omop_agent.web")
    before = list(logger.handlers)
    try:
        for h in before:
            logger.removeHandler(h)
        warnings_to_stderr()
        warnings_to_stderr()
        assert len(logger.handlers) == 1
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
        for h in before:
            logger.addHandler(h)
    other = logging.NullHandler()
    logger.addHandler(other)
    try:
        n = len(logger.handlers)
        warnings_to_stderr()
        assert len(logger.handlers) == n  # someone configured it: left alone
    finally:
        logger.removeHandler(other)


def test_serve_warnings_go_to_the_stderr_handler_too(tmp_path, monkeypatch):
    import uvicorn
    from typer.testing import CliRunner

    from omop_agent.cli import app as cli_app

    monkeypatch.delenv("OMOP_AGENT_WEB_SECRET", raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    data = tmp_path / "data"
    data.mkdir()
    (data / "secret_key").write_text(SECRET + "\n")
    (data / "secret_key").chmod(0o644)
    (tmp_path / "projects").mkdir()
    logger = logging.getLogger("omop_agent.web")
    saved = list(logger.handlers)
    for h in saved:
        logger.removeHandler(h)
    try:
        r = CliRunner().invoke(cli_app, ["serve", "--projects", str(tmp_path / "projects"), "--data-dir", str(data)])
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
        for h in saved:
            logger.addHandler(h)
    assert r.exit_code == 0, r.output
    assert "WARNING:" in r.stderr and str(data / "secret_key") in r.stderr and SECRET not in r.stderr


def test_a_users_json_that_is_a_link_to_nothing_is_refused_and_never_replaced(tmp_path):
    from omop_agent.web.users import UserError, UserStore

    link = tmp_path / "users.json"
    link.symlink_to(tmp_path / "missing" / "users.json")
    store = UserStore(tmp_path)
    for call in (store.list, lambda: store.get("olive"), lambda: store.add("olive", "a password long enough", "viewer")):
        with pytest.raises(UserError) as err:
            call()
        assert str(link) in str(err.value) and "link" in str(err.value)
    assert link.is_symlink() and not (tmp_path / "missing").exists()


def test_the_cli_and_serve_stop_on_a_users_json_that_is_a_link_to_nothing(tmp_path, monkeypatch):
    import uvicorn
    from typer.testing import CliRunner

    from omop_agent.cli import app as cli_app

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("the server started"))
    data = tmp_path / "data"
    data.mkdir()
    (data / "users.json").symlink_to(tmp_path / "missing")
    (tmp_path / "projects").mkdir()
    r = CliRunner().invoke(cli_app, ["users", "list", "--data-dir", str(data)])
    assert r.exit_code == 1 and str(data / "users.json") in "".join(r.output.split())
    r = CliRunner().invoke(cli_app, ["serve", "--projects", str(tmp_path / "projects"), "--data-dir", str(data)])
    assert r.exit_code == 1 and "".join(str(data / "users.json").split()) in "".join(r.output.split())


def test_users_json_that_is_a_pipe_is_refused_without_waiting(tmp_path):
    from omop_agent.web.users import UserError, UserStore

    os.mkfifo(tmp_path / "users.json")
    caught: list[BaseException] = []

    def go():
        try:
            UserStore(tmp_path).list()
        except BaseException as e:  # noqa: BLE001
            caught.append(e)

    worker = threading.Thread(target=go, daemon=True)
    worker.start()
    worker.join(5)
    if worker.is_alive():
        with open(tmp_path / "users.json", "w"):
            pass
        pytest.fail("reading a pipe blocked")
    assert type(caught[0]) is UserError and str(tmp_path / "users.json") in str(caught[0])


def test_a_corrupt_stored_hash_is_logged_without_the_hash_or_password(caplog):
    from omop_agent.web.users import verify_password

    stored = "scrypt$16384$8$1$!!notbase64!!$@@@@"
    with caplog.at_level(logging.WARNING):
        assert verify_password("a password long enough", stored, account="olive") is False
    assert "olive" in caplog.text and "corrupt" in caplog.text
    assert "notbase64" not in caplog.text and "a password long enough" not in caplog.text


def test_the_weak_environment_key_message_names_the_real_key_file(tmp_path):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path / "plain-install-data", "k" * 40)
    assert str(tmp_path / "plain-install-data" / "secret_key") in str(err.value)


def test_the_access_log_is_narrowed_when_it_is_widened_while_the_app_runs(tmp_path, caplog):
    from fastapi.testclient import TestClient

    from omop_agent.web.app import create_app

    data = tmp_path / "data"
    client = TestClient(create_app(tmp_path / "projects", data, secret_key=SECRET))
    import re

    def sign_in():
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        client.post("/login", data={"username": "nobody", "password": "x", "csrf_token": token}, follow_redirects=False)

    sign_in()
    log = data / "access.jsonl"
    assert _modes(log) == 0o600
    log.chmod(0o644)  # a rotation or restore while the server runs
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        sign_in()
    assert _modes(log) == 0o600 and str(log) in caplog.text


@pytest.mark.parametrize("mode", [0o640, 0o660, 0o604, 0o620, 0o710])
def test_a_file_open_to_its_group_only_is_narrowed_and_warned_about_like_one_open_to_all(tmp_path, caplog, mode):
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "secret_key"
    path.write_text(SECRET + "\n")
    path.chmod(mode)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    assert _modes(path) == 0o600 and str(path) in caplog.text and f"mode {mode:04o}" in caplog.text


def _as_owned_by_another(monkeypatch, path, uid):
    real = os.lstat

    def lstat(p, *a, **k):
        st = real(p, *a, **k)
        if str(p) != str(path):
            return st
        fields = list(st)
        fields[4] = uid  # st_uid
        return os.stat_result(fields)

    monkeypatch.setattr(os, "lstat", lstat)


def test_a_file_of_another_owner_that_cannot_be_opened_gets_chown_advice(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 4242)  # not root: root is advised chmod only
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "users.json"
    path.write_text("{}\n")
    path.chmod(0o660)
    other = os.geteuid() + 1
    _as_owned_by_another(monkeypatch, path, other)
    real_open = os.open

    def deny(p, *a, **k):
        if str(p) == str(path):
            raise PermissionError(13, "Permission denied")
        return real_open(p, *a, **k)

    monkeypatch.setattr(os, "open", deny)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    me = os.geteuid()
    assert f"chown {me} {path} && chmod 600 {path}" in caplog.text and f"uid {other}" in caplog.text


def test_a_file_the_process_owns_that_cannot_be_narrowed_gets_chmod_advice_whatever_the_errno(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "users.json"
    path.write_text("{}\n")
    path.chmod(0o644)

    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted")  # EPERM, but the file is ours

    monkeypatch.setattr(os, "fchmod", refuse)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    assert f"chmod 600 {path}" in caplog.text and "chown" not in caplog.text


def test_a_file_of_another_owner_whose_mode_cannot_change_gets_chown_advice_even_without_eperm(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 4242)  # not root: root is advised chmod only
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "users.json"
    path.write_text("{}\n")
    path.chmod(0o644)
    real = os.fstat
    other = os.geteuid() + 1

    def fstat(fd):
        fields = list(real(fd))
        fields[4] = other
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: (_ for _ in ()).throw(OSError(30, "Read-only file system")))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    assert "chown" in caplog.text


# ---- third review round ----------------------------------------------------------------


def _login_client(tmp_path, **kw):
    import re

    from fastapi.testclient import TestClient

    from omop_agent.web.app import create_app
    from omop_agent.web.users import UserStore

    data = tmp_path / "data"
    UserStore(data).add("rita", "a password long enough", "reviewer")
    client = TestClient(create_app(tmp_path / "projects", data, secret_key=SECRET), **kw)

    def post(password="a password long enough", user="rita"):
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        return client.post("/login", data={"username": user, "password": password, "csrf_token": token},
                           follow_redirects=False)

    return client, data, post


def _events(data):
    import json

    path = data / "access.jsonl"
    return [json.loads(x)["event"] for x in path.read_text().splitlines()] if path.exists() else []


def test_a_corrupt_users_json_gives_a_login_error_record_for_a_real_user_name(tmp_path):
    import json

    import re

    client, data, _ = _login_client(tmp_path, raise_server_exceptions=False)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    (data / "users.json").write_text("{not json")
    r = client.post("/login", data={"username": "rita", "password": "x", "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 500
    records = [json.loads(x) for x in (data / "access.jsonl").read_text().splitlines()]
    assert [r["event"] for r in records] == ["login_error"] and records[0]["user"] == "rita"
    assert "{not json" not in (data / "access.jsonl").read_text()


def test_an_unwritable_audit_log_does_not_change_a_failed_or_blocked_sign_in(tmp_path, caplog):
    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)
    (data / "access.jsonl").mkdir()  # every audit write now fails
    with caplog.at_level(logging.ERROR):
        r = post("wrong password")
    assert r.status_code == 401
    assert "login_failed" in caplog.text and "rita" in caplog.text and "IsADirectoryError" in caplog.text


def test_a_successful_sign_in_is_refused_when_its_audit_record_cannot_be_written(tmp_path, caplog):
    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)
    (data / "access.jsonl").mkdir()
    with caplog.at_level(logging.ERROR):
        r = post()
    assert r.status_code == 503 and "audit" in r.text
    assert "set-cookie" not in r.headers  # no session cookie is sent with the refusal
    assert client.get("/", follow_redirects=False).status_code == 303  # no session exists
    assert "IsADirectoryError" in caplog.text


def test_the_link_warning_gives_the_owner_based_advice_for_the_target(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 4242)  # not root: root is advised chmod only
    from omop_agent.web.security import narrow_file_mode

    target = tmp_path / "real" / "users.json"
    target.parent.mkdir()
    target.write_text("{}\n")
    target.chmod(0o644)
    link = tmp_path / "data" / "users.json"
    link.parent.mkdir()
    link.symlink_to(target)
    real, other = os.stat, os.geteuid() + 1

    def stat(p, *a, **k):
        st = real(p, *a, **k)
        if str(p) == str(target):
            f = list(st)
            f[4] = other
            return os.stat_result(f)
        return st

    monkeypatch.setattr(os, "stat", stat)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(link)
    assert f"chown {os.geteuid()} {target} && chmod 600 {target}" in caplog.text
    assert "as the app sees it" in caplog.text and _modes(target) == 0o644


def test_the_access_log_target_of_a_link_is_not_narrowed(tmp_path, caplog):
    client, data, post = _login_client(tmp_path)
    target = tmp_path / "shipper.log"
    target.write_text("")
    target.chmod(0o640)
    (data / "access.jsonl").symlink_to(target)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        post("wrong password")
    assert _modes(target) == 0o640 and "link" in caplog.text and "narrowed to 0600" not in caplog.text
    assert "login_failed" in target.read_text()


def test_users_json_that_is_a_link_to_a_store_is_refused_for_writing_and_kept(tmp_path):
    from omop_agent.web.users import UserError, UserStore

    store = UserStore(tmp_path / "shared")
    store.add("olive", "a password long enough", "operator")
    data = tmp_path / "data"
    data.mkdir()
    (data / "users.json").symlink_to(store.path)
    linked = UserStore(data)
    assert [u.name for u in linked.list()] == ["olive"]  # reading through the link is fine
    with pytest.raises(UserError) as err:
        linked.add("rita", "a password long enough", "viewer")
    assert str(data / "users.json") in str(err.value) and str(store.path) in str(err.value)
    assert (data / "users.json").is_symlink() and [u.name for u in store.list()] == ["olive"]


def test_a_link_target_widened_again_is_warned_about_again(tmp_path, caplog):
    from omop_agent.web.security import narrow_file_mode

    target = tmp_path / "t"
    target.write_text("{}\n")
    link = tmp_path / "users.json"
    link.symlink_to(target)
    counts = []
    for mode in (0o644, 0o600, 0o644, 0o666):
        target.chmod(mode)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            narrow_file_mode(link)
        counts.append(caplog.text.count("accessible to other accounts"))
    assert counts == [1, 0, 1, 1]


def test_a_lockout_on_a_later_key_is_not_shown_as_busy_from_an_earlier_one():
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle(limits={"pair": 1})
    keys = t.keys("rita", "1.1.1.1")
    assert t.attempt(*keys) == "ok"  # the pair key (first) is now full of in-flight checks
    t._locked_until["ip:1.1.1.1"] = time.monotonic() + 60  # a lockout on the last key
    assert t.attempt(*keys) == "locked"


def test_the_advice_for_a_root_process_is_chmod_and_names_the_mount(tmp_path, monkeypatch):
    from omop_agent.web import security

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    text = security._advice(tmp_path / "users.json", 1000)
    assert "chown" not in text and f"chmod 600 {tmp_path / 'users.json'}" in text and "mount" in text


def test_the_command_in_the_advice_ends_the_message(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import narrow_file_mode

    path = tmp_path / "users.json"
    path.write_text("{}\n")
    path.chmod(0o644)
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(path)
    assert caplog.records[-1].getMessage().endswith(f"chmod 600 {path}")


def test_an_unknown_scheme_is_logged_and_a_stronger_valid_scrypt_hash_still_verifies(caplog):
    import base64
    import hashlib

    from omop_agent.web.users import verify_password

    with caplog.at_level(logging.WARNING):
        assert verify_password("pw long enough", "bcrypt$a$b$c$d$e", account="olive") is False
    assert "olive" in caplog.text and "scheme" in caplog.text
    caplog.clear()
    salt = b"s" * 16
    digest = hashlib.scrypt(b"pw long enough", salt=salt, n=2**16, r=8, p=1, dklen=32, maxmem=2**28)
    stored = f"scrypt$65536$8$1${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"
    with caplog.at_level(logging.WARNING):
        assert verify_password("pw long enough", stored, account="olive") is True
    assert "corrupt" not in caplog.text


def test_a_link_loop_is_reported_as_a_loop(tmp_path):
    from omop_agent.web.users import UserError, UserStore

    (tmp_path / "users.json").symlink_to("users.json")
    with pytest.raises(UserError) as err:
        UserStore(tmp_path).list()
    assert "loop" in str(err.value) and "Mount or restore" not in str(err.value)


def test_the_below_zero_log_names_the_key(caplog):
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle()
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        t.release("pair:rita|1.1.1.1")
    assert "pair:rita|1.1.1.1" in caplog.text


@pytest.mark.parametrize("content", ["{not json", "[1, 2]"])
def test_the_users_commands_print_one_line_for_an_unreadable_accounts_file(tmp_path, content):
    from typer.testing import CliRunner

    from omop_agent.cli import app

    (tmp_path / "users.json").write_text(content)
    for args in (["list"], ["set-role", "olive", "viewer"]):
        r = CliRunner().invoke(app, ["users", *args, "--data-dir", str(tmp_path)])
        assert r.exit_code == 1 and "Traceback" not in r.output and r.exception is None or isinstance(r.exception, SystemExit)
        assert str(tmp_path / "users.json") in "".join(r.output.split())


def test_the_users_commands_print_one_line_when_the_accounts_file_cannot_be_read(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from omop_agent.cli import app

    (tmp_path / "users.json").write_text("{}")
    real = Path.read_text

    def deny(self, *a, **k):
        if self.name == "users.json":
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", deny)
    r = CliRunner().invoke(app, ["users", "list", "--data-dir", str(tmp_path)])
    assert r.exit_code == 1 and "Permission denied" in "".join(r.output.split()).replace("Permissiondenied", "Permission denied") or "Permissiondenied" in "".join(r.output.split())
    assert isinstance(r.exception, SystemExit)


def test_serve_stops_with_one_line_on_a_corrupt_accounts_file(tmp_path, monkeypatch):
    import uvicorn
    from typer.testing import CliRunner

    from omop_agent.cli import app as cli_app

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("the server started"))
    data = tmp_path / "data"
    data.mkdir()
    (data / "users.json").write_text("{not json")
    (tmp_path / "projects").mkdir()
    r = CliRunner().invoke(cli_app, ["serve", "--projects", str(tmp_path / "projects"), "--data-dir", str(data)])
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit)
    assert "".join(str(data / "users.json").split()) in "".join(r.output.split())


def test_the_503_path_releases_the_throttle(tmp_path):
    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)
    (data / "access.jsonl").mkdir()
    codes = [post().status_code for _ in range(12)]
    assert codes == [503] * 12, codes  # a leaked in-flight count would turn these into 429 "busy"


def test_a_blocked_sign_in_keeps_its_429_when_the_audit_log_cannot_be_written(tmp_path, caplog):
    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)
    codes = [post("wrong password").status_code for _ in range(5)]
    (data / "access.jsonl").rename(tmp_path / "saved.jsonl")
    (data / "access.jsonl").mkdir()
    with caplog.at_level(logging.ERROR):
        r = post("wrong password")
    assert r.status_code == 429, (codes, r.status_code)
    assert "login_blocked" in caplog.text


def test_a_bug_in_the_audit_write_is_logged_with_its_traceback(tmp_path, caplog, monkeypatch):
    from omop_agent.web import app as web_app

    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)

    def bug(fd, path):
        raise TypeError("a bug in the narrowing")

    monkeypatch.setattr(web_app, "narrow_open_file", bug)
    with caplog.at_level(logging.ERROR):
        r = post()
    assert r.status_code == 503
    assert any(rec.exc_info and rec.exc_info[0] is TypeError for rec in caplog.records)


def test_a_root_process_is_not_told_of_a_refusal_for_a_link_target(tmp_path, caplog, monkeypatch):
    from omop_agent.web.security import narrow_file_mode

    target = tmp_path / "real.json"
    target.write_text("{}\n")
    target.chmod(0o644)
    link = tmp_path / "users.json"
    link.symlink_to(target)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        narrow_file_mode(link)
    assert caplog.records[-1].getMessage().endswith(f"Run: chmod 600 {target}")
    assert "refusal" not in caplog.text and "read-only" not in caplog.text


def test_the_app_does_not_start_on_a_users_json_that_is_a_link_to_a_store(tmp_path):
    from omop_agent.web.app import create_app
    from omop_agent.web.users import UserError, UserStore

    store = UserStore(tmp_path / "shared")
    store.add("olive", "a password long enough", "operator")
    data = tmp_path / "data"
    data.mkdir()
    (data / "users.json").symlink_to(store.path)
    with pytest.raises(UserError) as err:
        create_app(tmp_path / "projects", data, secret_key=SECRET)
    assert str(data / "users.json") in str(err.value) and "link" in str(err.value)


def test_signing_out_ends_the_session_even_when_the_account_store_fails(tmp_path, caplog, monkeypatch):
    import re

    from omop_agent.web.users import UserError, UserStore

    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)
    assert post().status_code == 303

    def refuse(self, name):
        raise UserError("the accounts file cannot be written")

    monkeypatch.setattr(UserStore, "sign_out_everywhere", refuse)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text).group(1)
    with caplog.at_level(logging.ERROR):
        r = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303  # this browser is signed out
    assert "rita" in caplog.text and "UserError" in caplog.text


def test_signing_out_with_a_corrupt_accounts_file_ends_the_browser_session_and_says_so(tmp_path, caplog):
    import re

    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)
    assert post().status_code == 303
    good = (data / "users.json").read_text()
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text).group(1)
    (data / "users.json").write_text("{broken")  # really corrupt, nothing patched
    with caplog.at_level(logging.ERROR):
        r = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "rita" in caplog.text and "other sessions" in caplog.text
    (data / "users.json").write_text(good)  # repaired
    assert client.get("/", follow_redirects=False).status_code == 303  # this browser stayed signed out
    page = client.get("/login").text
    assert "signed out in this browser" in page and "other sessions could not be ended" in page


def test_a_partial_sign_out_is_flashed_on_the_sign_in_page(tmp_path, monkeypatch):
    import re

    from omop_agent.web.users import UserStore

    client, data, post = _login_client(tmp_path, raise_server_exceptions=False)
    assert post().status_code == 303
    monkeypatch.setattr(UserStore, "sign_out_everywhere", lambda self, name: (_ for _ in ()).throw(OSError("x")))
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text).group(1)
    client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert _events(data)[-1] == "logout_partial"
    assert "other sessions could not be ended" in client.get("/login").text


def test_a_complete_sign_out_flashes_nothing(tmp_path):
    import re

    client, data, post = _login_client(tmp_path)
    assert post().status_code == 303
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text).group(1)
    client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert "could not be ended" not in client.get("/login").text

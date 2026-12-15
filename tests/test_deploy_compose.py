"""deploy/compose.yaml: the model server's start-up check of its key and its health check, run as the
container runs them (the shell, curl, a stand-in server), not read as text."""

from __future__ import annotations

import http.server
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

COMPOSE = Path(os.environ.get("OMOP_AGENT_COMPOSE_FILE") or Path(__file__).parent.parent / "deploy" / "compose.yaml")
KEY = "0123456789abcdefABCDEF"


@pytest.fixture(scope="module")
def services():
    return yaml.safe_load(COMPOSE.read_text())["services"]


@pytest.fixture(scope="module")
def llm(services):
    return services["llm"]


def _guard(llm, key: str | None, program: str = "echo STARTED") -> subprocess.CompletedProcess:
    """Run the entrypoint with the program it starts replaced. compose writes a dollar sign as two;
    the shell sees one."""
    _, flag, script, name = llm["entrypoint"]
    assert flag == "-c" and "exec /app/llama-server" in script
    script = script.replace("$$", "$").replace("exec /app/llama-server", f"exec {program}")
    env = {} if key is None else {"LLAMA_API_KEY": key}
    return subprocess.run(["/bin/sh", "-c", script, name, "-m", "x"], env=env, capture_output=True, text=True)


A15, A16 = "a" * 15, "a" * 16


@pytest.mark.parametrize("key", [None, "", '"', '""', '"x"', " ", "a b" + "c" * 20, "line\n" + A16, "abé" + A16,
                                 '"' + A16, "a,b" + A16, A16 + ",", A15, "abc123", "a-" * 12, "$" * 20])
def test_the_model_server_does_not_start_on_a_key_it_could_read_as_no_key_or_another_key(llm, key):
    r = _guard(llm, key)
    assert r.returncode == 1 and "STARTED" not in r.stdout, (key, r)
    assert r.stderr.startswith("omop-agent: OMOP_AGENT_LLM_API_KEY"), r.stderr
    assert not key or len(key) < 3 or key not in r.stderr  # a refused key is not echoed


@pytest.mark.parametrize("key", [A16, "aB3" * 16, "0123456789abcdef" * 3])
def test_the_model_server_starts_on_a_long_key_of_letters_and_digits(llm, key):
    r = _guard(llm, key)
    assert r.returncode == 0 and r.stdout.strip() == "STARTED -m x", r


def test_the_key_that_reaches_the_server_is_the_one_in_the_environment_and_the_one_the_app_sends(llm, services):
    r = _guard(llm, KEY, program="sh -c 'echo LLAMA_API_KEY=$LLAMA_API_KEY'")
    assert r.returncode == 0 and f"LLAMA_API_KEY={KEY}" in r.stdout.splitlines(), r
    # both services take the one variable of .env, in the same form
    assert llm["environment"]["LLAMA_API_KEY"] == "${OMOP_AGENT_LLM_API_KEY:-}"
    assert services["app"]["environment"]["OMOP_AGENT_LLM_API_KEY"] == "${OMOP_AGENT_LLM_API_KEY:-}"


def test_the_refusal_names_the_command_that_reaches_the_app_and_the_log(llm):
    """`up -d llm` would recreate only the model server and leave the app with its old key."""
    r = _guard(llm, "")
    assert "up -d llm" not in r.stderr
    assert "docker compose --profile llm up -d --wait" in r.stderr and "docker compose logs llm" in r.stderr
    assert "shell" in r.stderr and "overrides .env" in r.stderr  # a variable exported in the shell wins over .env


class _Stub(http.server.ThreadingHTTPServer):
    """A stand-in model server. mode: keyed (401 without the key, 200 with it), open (200 to anyone),
    loading (503 to anyone), lost (401 to anyone: the key it holds is not the one sent)."""

    def __init__(self, mode: str, key: str):
        self.mode, self.key, self.requests = mode, key, []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                auth = self.headers.get("Authorization")
                outer.requests.append((self.path, auth))
                code = {"open": 200, "loading": 503, "lost": 401}.get(outer.mode)
                if code is None:
                    code = 200 if auth == f"Bearer {outer.key}" else 401
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        super().__init__(("127.0.0.1", 0), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()


@pytest.fixture
def probe(llm, tmp_path):
    """run(mode) -> (stub, run_once): the health check of compose.yaml, on a stand-in server, with its
    marker file in a private folder and a curl that records its arguments."""
    real = shutil.which("curl")
    assert real, "curl is needed to run the health check here (it is what the container runs)"
    wrapper = tmp_path / "bin" / "curl"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{tmp_path}/curl-args"\nexec {real} "$@"\n')
    wrapper.chmod(0o755)
    assert llm["healthcheck"]["test"][0] == "CMD-SHELL"
    stubs = []

    def make(mode: str, key: str = KEY):
        stub = _Stub(mode, key)
        stubs.append(stub)
        script = llm["healthcheck"]["test"][1].replace("$$", "$")
        assert "127.0.0.1:8080" in script and "/tmp/.unauthenticated-refused" in script
        script = script.replace("127.0.0.1:8080", f"127.0.0.1:{stub.server_address[1]}")
        script = script.replace("/tmp/.unauthenticated-refused", str(tmp_path / "marker"))

        def run_once() -> int:
            env = {"PATH": f"{wrapper.parent}:{os.environ['PATH']}", "LLAMA_API_KEY": KEY}
            return subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True, timeout=30).returncode

        return stub, run_once

    yield make, tmp_path
    for s in stubs:
        s.shutdown()


def test_the_health_check_passes_on_a_keyed_server_and_asks_for_a_refusal_only_once(probe):
    make, tmp = probe
    stub, run = make("keyed")
    assert [run() for _ in range(4)] == [0, 0, 0, 0]
    without = [r for r in stub.requests if r[1] is None]
    with_key = [r for r in stub.requests if r[1] == f"Bearer {KEY}"]
    assert len(without) == 1 and len(with_key) == 4, stub.requests  # the server's warning is written once
    assert KEY not in (tmp / "curl-args").read_text()  # the key never goes on a command line


@pytest.mark.parametrize("mode", ["open", "loading", "lost"])
def test_the_health_check_fails_when_the_server_is_open_loading_or_holds_another_key(probe, mode):
    make, tmp = probe
    stub, run = make(mode)
    assert all(run() != 0 for _ in range(3))
    if mode != "lost":  # a server that answered 401 to the first request has refused it: nothing is trusted yet
        assert not (tmp / "marker").exists()


def test_a_server_that_starts_refusing_only_after_loading_is_not_trusted_before_it_refused(probe):
    """While loading the probe fails without leaving the marker, so the refusal is still asked for later."""
    make, tmp = probe
    stub, run = make("loading")
    assert run() != 0 and not (tmp / "marker").exists()
    stub.mode = "keyed"
    assert run() == 0 and (tmp / "marker").exists()

"""The review web app (FastAPI, server-rendered pages, no JavaScript needed).

Screens: projects; a project's stages, review gates and runs; the ETL design with an approve
button and a diff against the approved version; the code mappings, with the model's reasoning,
the candidates and a vocabulary search, and approve / flag / reject per term; run logs; the
inspection report; the audit trail.

Everything a reviewer does is written to the same files the command line uses (the mapping
CSVs, ``approvals.json``) and to the project's audit log with the reviewer's name.
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import json
import logging
import os
import stat
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlencode

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from .. import codes_review, old_prompts, people_review, privacy_review
from ..approvals import (
    GATE_PHRASES,
    GATES,
    ApprovalConflict,
    UnreadableReview,
    WarningsNotAccepted,
    approved_snapshot,
    gate_state,
    mapping_changes,
    record_approval,
    without_default_lines,
)
from ..db import Schemas, connect
from ..textclip import clip
from ..design.render import build_rules, tables_filled
from ..design.validate import SpecIssue
from ..etl.compiler import key_sources
from ..models import ConceptCandidate, DQReport, ETLSpec, MappingDecision, RepairAction
from ..literals import mask_spec
from ..outside import mappings_outside, masks_for
from ..people import PeopleLinks, PersonLink, link_errors, load_facts, save_links
from ..report.inspection import RULE_MARK, is_type_name
from ..runlock import RunInProgress, run_lock
from ..vocab.review import import_review, update_review_row
from ..workspace import utcnow, without_lone_surrogates
from .jobs import KIND_LABELS, KINDS, JobBusy, JobStore
from .projects import Project, get_project, list_projects, schema_conflicts_for
from .security import (
    APP_CSP,
    BASE_HEADERS,
    DEVICE_COOKIE,
    DEVICE_MAX_AGE_S,
    REPORT_CSP,
    LoginThrottle,
    csrf_ok,
    csrf_token,
    device_cookie,
    device_id,
    load_secret_key,
    narrow_file_mode,
    narrow_open_file,
    safe_next,
)
from .users import ROLES, USERNAME, AccountsUnavailable, User, UserStore

HERE = Path(__file__).parent
STAGE_ORDER = ["staging", "profile", "annotate", "vocab_load", "design", "vocab_map", "build", "quality", "report"]
GATE_PAGES = {  # where a run that waits for a review sends the reader: page, link text
    "people": ("people", "Check how each table leads to a person"),
    "privacy": ("privacy", "Check what will be sent to the model"),
    "design": ("spec", "Review the ETL design"),
    "codes": ("codes", "Check the codes that will be sent for mapping"),
    "vocab_map": ("mappings", "Review the code mappings"),
}
STAGE_LABELS = {
    "staging": "Copy the source",
    "people": "Confirm the links to people",
    "profile": "Profile the source",
    "privacy": "Review what is sent to the model",
    "annotate": "Interpret the profile",
    "vocab_load": "Load the vocabulary",
    "design": "Design the ETL",
    "codes": "Review the codes sent for mapping",
    "vocab_map": "Map source codes",
    "build": "Build the CDM",
    "quality": "Quality checks",
    "report": "Inspection report",
}
MAPPING_FILTERS = {
    "review": "Needs review",
    "unmapped": "No concept",
    "approved": "Approved",
    "rejected": "Rejected",
    "all": "All",
}
PAGE_SIZE = 100
SEARCH_MIN_SCORE = 0.1  # weaker lexical matches are noise in the reviewer's list
NOTE_MAX = 1000
FLASH_MAX = 1500  # characters of a refusal shown after a redirect (flash messages live in the session cookie)
PASSWORD_MAX = 1024
# Audit fields too large or too raw to show in the browser.
AUDIT_HIDDEN = {"system", "prompt", "response", "transcript", "tool_calls", "sql", "traceback"}
# What viewers see of a run (outside.py has the rule for source values, counts and design). Its free text (a stage's or a job's message, its log, a design check, an
# activity's details, the full report) can quote a source value: a database error's message and
# DETAIL, a value in a log line. Viewers are outside the circle that sees record values, so they get
# fixed sentences, the shareable report, and of an activity only the fields below, which hold names,
# counts and states; a field not listed (one added later included) is left out.
WITHHELD_NOTE = "Details withheld: they can quote source data. Reviewers and operators can see them."
AUDIT_VIEWER_FIELDS = {  # ("rows" and "tables" hold exact counts, small ones included: not listed)
    "stage", "job", "kind", "status", "outcome", "mode", "iteration", "attempt", "limit", "returncode",
    "checks", "passed", "version", "wait_seconds", "digest", "error_type",
}
VIEWER_JOB_MESSAGES = {
    "failed": "The run failed.", "failed_quality": "The run finished; quality checks failed.",
    "passed": "The run finished and passed.", "cancelled": "The run was stopped.",
}
STAGE_VIEWER_FIELDS = ("status", "at")  # of a stage's state; its error becomes WITHHELD_NOTE
ISSUE_VIEWER_FIELDS = ("severity", "target_table", "target_field")  # of a design check; its message too


def sees_run_text(user: Any) -> bool:
    """Whether ``user`` may read a run's free text (see WITHHELD_NOTE): reviewers and operators."""
    return user is not None and user.can("reviewer")


def for_viewer(job: Any, status: str) -> Any:
    """``job`` with its message replaced by a fixed sentence for its status (none for a run that is
    queued, running or interrupted: the page says what those mean)."""
    if status == "waiting_review":
        text = f"The run is waiting for a reviewer to approve the {GATE_PHRASES.get(job.stage or '', 'next step')}."
    elif status in VIEWER_JOB_MESSAGES:
        text = VIEWER_JOB_MESSAGES[status] + (f" {WITHHELD_NOTE}" if job.message else "")
    else:
        text = ""
    return job.model_copy(update={"message": text})


def stage_for_viewer(info: Any) -> Any:
    """A stage's state without its error text (``ws.mark(..., error=...)``)."""
    if not isinstance(info, dict):
        return None
    out = {k: info[k] for k in STAGE_VIEWER_FIELDS if k in info}
    if info.get("error"):
        out["error"] = WITHHELD_NOTE
    return out


def gate_for_viewer(gate: Any, sees: bool = False) -> Any:
    """A review gate without the approver's note, which is free text; as it is for one who ``sees``."""
    if sees or gate.approval is None or not gate.approval.note:
        return gate
    return gate.model_copy(update={"approval": gate.approval.model_copy(update={"note": ""})})


EDIT_NOTE = "Withheld. Reviewers and operators can see it."
REPAIR_VIEWER_FIELDS = ("iteration", "target_table", "target_field", "trigger")  # of a repairs.json entry


def repairs_for_viewer(entries: list[Any]) -> list[dict[str, Any]]:
    """The repair agent's edits as viewers see them: where each was, what it was for and whether it was
    applied, as in the shareable report (``_repairs_section``, ``report/inspection.py``). Stricter where
    the two differ: only a JSON ``false`` counts as applied, and an entry that is not a valid
    ``RepairAction`` (a file edited by hand) is shown as not applied, with nothing of it. The shareable
    report shows no edit of a file with such an entry, so then only whether each was applied is shown."""
    actions: list[RepairAction | None] = []
    for e in entries:
        try:
            actions.append(RepairAction.model_validate(e))
        except ValidationError:
            actions.append(None)
    readable = None not in actions
    return [{**({k: getattr(action, k) for k in REPAIR_VIEWER_FIELDS} if readable else {}),
             "reverted": action is None or e.get("reverted") is not False, "change": EDIT_NOTE, "rationale": ""}
            for e, action in zip(entries, actions)]


class LoginRequired(Exception):
    def __init__(self, next_path: str):
        self.next_path = next_path


def _fmt_dt(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    return value.strftime("%Y-%m-%d %H:%M UTC")


def _status_cls(status: str | None) -> str:
    s = (status or "").lower()
    if s in {"done", "passed", "approved", "running"}:
        return "ok"
    if s in {"failed", "failed_quality", "rejected", "interrupted", "cancelled"}:
        return "fail"
    if s in {"awaiting_review", "waiting_review", "changed since approval", "awaiting review", "flagged", "unchecked", "queued"}:
        return "warn"
    return "muted"


LINK_KINDS = {
    "person": "A column identifies the person",
    "through": "A column refers to another table",
    "not_people": "The table does not describe people",
    "undecided": "Not decided: withhold its values",
}


def people_links(tables: dict[str, Any]) -> dict[str, PersonLink]:
    return PeopleLinks.model_validate({"tables": tables}).tables


def links_from_form(form: dict[str, str], review: dict[str, Any]) -> PeopleLinks:
    """The links as the People page's form gives them, one set of fields per staged table by its position.
    Raises ValueError for a table whose fields do not go together."""
    out: dict[str, PersonLink] = {}
    for i, table in enumerate(review["links"]):
        kind, column, target = (form.get(f"{name}_{i}", "") for name in ("link", "column", "target"))
        fields: dict[str, Any] = {"link": kind}
        if kind in ("person", "through"):
            fields["column"] = column or None
        if kind == "through":
            at, _, parent_column = target.partition(":")
            tables = list(review["links"])
            parent = tables[int(at)] if at.isdecimal() and int(at) < len(tables) else None
            fields |= {"table": parent, "parent_column": parent_column or None}
        try:
            out[table] = PersonLink.model_validate(fields)
        except ValidationError:
            raise ValueError(f"{table}: choose " + ("the column that identifies the person" if kind == "person" else
                             "its column and the column it refers to" if kind == "through" else "one of the answers")) from None
    return PeopleLinks(tables=out)


def term_anchor(svid: str, code: str) -> str:
    return "t-" + hashlib.sha1(f"{svid}\x00{code}".encode()).hexdigest()[:12]


def create_app(
    projects_dir: Path,
    data_dir: Path,
    secure_cookies: bool = False,
    session_hours: float = 8,
    secret_key: str | None = None,
) -> FastAPI:
    projects_dir, data_dir = Path(projects_dir), Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    users = UserStore(data_dir)
    throttle = LoginThrottle()
    session_s = int(session_hours * 3600)

    env = Environment(loader=FileSystemLoader(str(HERE / "templates")), autoescape=True)
    env.filters["dt"] = _fmt_dt
    env.filters["statuscls"] = _status_cls
    env.globals.update(STAGE_LABELS=STAGE_LABELS, GATES=GATES, KIND_LABELS=KIND_LABELS, ROLES=ROLES)
    templates = Jinja2Templates(env=env)

    app = FastAPI(title="omop-agent", docs_url=None, redoc_url=None, openapi_url=None)
    signing_key = load_secret_key(data_dir, secret_key)
    users.check_path(for_write=True)  # a link to nothing, or one the app will not write through (every sign-out writes)
    users.list()  # stops the start on a file that cannot be read, and learns whether accounts exist
    narrow_file_mode(data_dir / "access.jsonl")  # users.json is narrowed at each read, by UserStore
    app.add_middleware(
        SessionMiddleware,
        secret_key=signing_key,
        session_cookie="omop_agent_session",
        max_age=session_s,
        same_site="strict",
        https_only=secure_cookies,
    )

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response: Response = await call_next(request)
        for k, v in BASE_HEADERS.items():
            response.headers.setdefault(k, v)
        response.headers.setdefault("Content-Security-Policy", APP_CSP)
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if secure_cookies:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    # ---- helpers -----------------------------------------------------------------------
    def access_log(event: str, **fields: Any) -> bool:
        """Append an audit record. Never raises: a record that cannot be written is reported loudly
        on stderr (event, user, address, error type) and False is returned, so a caller that must not
        go on without its record (a successful sign-in) can refuse."""
        path = data_dir / "access.jsonl"
        try:
            record = {"ts": utcnow().isoformat(), "event": event, **fields}
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a") as fh:
                if os.path.islink(path):
                    narrow_file_mode(path)  # a link's target is not changed; say what to run
                else:
                    narrow_open_file(fh.fileno(), path)  # a rotation or restore may have widened it
                fh.write(json.dumps(record) + "\n")
            return True
        except Exception as e:  # noqa: BLE001 - reported below, and the caller decides what follows
            logging.getLogger(__name__).error(
                "audit record not written to %s: event=%s user=%s ip=%s error=%s%s", path, event,
                fields.get("user", "-"), fields.get("ip", "-"), type(e).__name__,
                f" ({e.strerror})" if getattr(e, "strerror", None) else "",
                exc_info=not isinstance(e, OSError),  # an OSError is described by its strerror; a bug needs its traceback
            )
            return False

    def current_user(request: Request) -> User | None:
        return session_user(request.session)

    def session_user(s: Any) -> User | None:
        name = s.get("user")
        if not name:
            return None
        user = users.get(name)
        if (
            user is None
            or not user.active
            or s.get("epoch") != user.epoch
            or time.time() - float(s.get("iat", 0)) > session_s
        ):
            for k in ("user", "epoch", "iat"):
                s.pop(k, None)
            return None
        return user

    def need(request: Request, role: str = "viewer") -> User:
        user = current_user(request)
        if user is None:
            path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            raise LoginRequired(path if request.method == "GET" else "/")
        if not user.can(role):
            raise HTTPException(403, f"This needs the {role} role; you are signed in as a {user.role}.")
        return user

    async def form_of(request: Request) -> dict[str, str]:
        form = await request.form()
        data = {k: v for k, v in form.items() if isinstance(v, str)}
        if not csrf_ok(request.session, data.get("csrf_token")):
            raise HTTPException(403, "This form has expired or did not come from this site. Reload the page and try again.")
        return data

    def flash(request: Request, kind: str, message: str) -> None:
        request.session.setdefault("flash", []).append([kind, message])

    def render(request: Request, name: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
        if "user" not in ctx:  # not read when given: the page shown while the accounts cannot be read passes None
            ctx["user"] = current_user(request)
        ctx["csrf"] = csrf_token(request.session)
        ctx["flashes"] = request.session.pop("flash", [])
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def project_or_404(pid: str) -> Project:
        proj = get_project(projects_dir, pid)
        if proj is None:
            raise HTTPException(404, "No such project.")
        return proj

    def configured(proj: Project) -> Project:
        if proj.cfg is None:
            raise HTTPException(409, f"The project's omop_agent.yaml could not be read: {proj.error}")
        return proj

    @contextmanager
    def vocab_conn(proj: Project) -> Iterator[Any]:
        """A read-only connection to the project's database, or None if it is not reachable."""
        try:
            conn = connect(proj.cfg.target.url, connect_timeout=5)  # type: ignore[union-attr]
            conn.read_only = True
        except Exception:
            yield None
            return
        try:
            yield conn
        finally:
            conn.close()

    def spec_domains(proj: Project) -> dict | None:
        """Per source vocabulary, the domains the project's current spec accepts (``import_review``
        refreshes the decisions with them first, as the command line does, so an edit is checked
        against the spec as it is now); None without a readable spec."""
        from ..models import SourceAnnotations, SourceProfile
        from ..privacy import apply_overrides
        from ..vocab.mapper import source_vocabulary_domains

        ws = proj.ws
        if not ws.spec_yaml.exists():
            return None
        try:
            spec = ws.load_yaml(ws.spec_yaml, ETLSpec)
            profile = None
            if ws.profile_json.exists():
                ann = ws.load_json(ws.annotations_json, SourceAnnotations) if ws.annotations_json.exists() else None
                profile = apply_overrides(ws.load_json(ws.profile_json, SourceProfile), proj.cfg.privacy, ann)  # type: ignore[union-attr]
            return source_vocabulary_domains(spec, profile, proj.cfg.privacy)  # type: ignore[union-attr]
        except (OSError, ValueError, yaml.YAMLError):  # pydantic's ValidationError is a ValueError
            return None

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    # ---- errors ------------------------------------------------------------------------
    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        return redirect("/login?" + urlencode({"next": exc.next_path}))

    unavailable_logged: list = []  # [when, reason, recoveries] of the last "accounts cannot be read" line

    def accounts_unavailable(request: Request, exc: AccountsUnavailable) -> HTMLResponse:
        """Every page while the accounts file cannot be read: 503 with a fixed sentence (the path and the
        reason go to the server log, again when the reason changes or the file was readable in between, and
        at most once a minute otherwise),
        no sign-in form, and a sign-out for a browser that may still hold a session, which is neither
        shown as signed in nor as signed out."""
        now, key = time.monotonic(), [str(exc), users.recoveries]
        # a failure read before a recovery was logged is not logged after it: the log's last word stays true
        stale = exc.recoveries is not None and exc.recoveries < key[1]
        if not stale and (not unavailable_logged or key != unavailable_logged[1:] or now - unavailable_logged[0] >= 60):
            unavailable_logged[:] = [now, *key]
            logging.getLogger(__name__).error(
                "every page answers 503 until the accounts file is repaired (logged again when the reason "
                "changes, otherwise at most once a minute): %s", key[0],
            )
        return render(request, "unavailable.html.j2", status_code=503, user=None,
                      signed_in=bool(request.session.get("user")))

    @app.exception_handler(AccountsUnavailable)
    async def accounts_unavailable_page(request: Request, exc: AccountsUnavailable):
        return await run_in_threadpool(accounts_unavailable, request, exc)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        titles = {403: "Not allowed", 404: "Not found", 409: "Project not usable"}
        # An AccountsUnavailable raised while rendering this page reaches the handler above: Starlette
        # wraps each route's exception handling inside the app-wide one.
        return await run_in_threadpool(
            render, request, "error.html.j2", status_code=exc.status_code,
            title=titles.get(exc.status_code, "Something went wrong"), message=str(exc.detail),
        )

    # ---- sign in / out -----------------------------------------------------------------
    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return PlainTextResponse("ok")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return FileResponse(HERE / "static" / "favicon.svg", media_type="image/svg+xml")

    @app.get("/login")
    def login_page(request: Request, next: str = "/"):
        nxt = safe_next(next)
        if current_user(request):
            return redirect(nxt)
        return render(request, "login.html.j2", next=nxt, no_users=not users.list())

    @app.post("/login")
    async def login(request: Request):
        form = await form_of(request)
        return await run_in_threadpool(_login, request, form)

    def _login(request: Request, form: dict[str, str]):
        typed = form.get("username", "").strip().lower()
        name = typed if USERNAME.match(typed) else ""  # anything else is never logged or echoed
        password = form.get("password", "")
        ip = request.client.host if request.client else "?"
        who = name or "(not a user name)"
        try:
            if name:
                device = device_id(signing_key, request.cookies.get(DEVICE_COOKIE), users.get(name))
            else:  # read anyway, before the sign-in limit: during an outage every sign-in gets the outage page
                users.list()
                device = None
        except BaseException as e:  # a broken accounts file: nothing has begun, so nothing to release
            access_log("login_error", user=who, ip=ip, error=type(e).__name__)
            raise
        keys = throttle.keys(name or "?", ip, device)
        nxt = safe_next(form.get("next"))
        verdict = throttle.attempt(*keys)
        if verdict != "ok":
            busy = verdict == "busy"  # no lockout: only sign-ins still being checked fill the limit
            access_log("login_busy" if busy else "login_blocked", user=who, ip=ip)
            return render(
                request, "login.html.j2", status_code=429, next=nxt, username=name,
                error=(
                    "Too many sign-ins are being checked at once. Try again in a moment." if busy
                    else "Too many failed sign-ins. Wait 15 minutes and try again."
                ),
            )
        try:
            user = users.authenticate(name or "-", password[:PASSWORD_MAX])
        except BaseException as e:
            throttle.release(*keys)  # an attempt that raised is neither a failure nor a success
            access_log("login_error", user=who, ip=ip, error=type(e).__name__)
            raise
        if user is None or len(password) > PASSWORD_MAX:
            throttle.failure(*keys)
            access_log("login_failed", user=who, ip=ip)
            return render(
                request, "login.html.j2", status_code=401, next=nxt, username=name,
                error="Wrong user name or password.",
            )
        throttle.success(*keys)
        if not access_log("login", user=user.name, ip=ip):
            # No session without its audit record.
            return render(
                request, "login.html.j2", status_code=503, next=nxt, username=name,
                error="Sign-in is unavailable: the audit log cannot be written. Ask the administrator.",
            )
        request.session.clear()
        request.session.update({"user": user.name, "epoch": user.epoch, "iat": time.time()})
        csrf_token(request.session)
        response = redirect(nxt)
        response.set_cookie(
            DEVICE_COOKIE, device_cookie(signing_key, user), max_age=DEVICE_MAX_AGE_S, path="/login",
            httponly=True, samesite="strict", secure=secure_cookies,
        )
        return response

    @app.post("/logout")
    async def logout(request: Request):
        await form_of(request)
        return await run_in_threadpool(_logout, request)

    def _logout(request: Request):
        # This browser is signed out first, whatever the account store does; the store is read
        # (for the audit record and to end the account's other sessions) only afterwards.
        before = dict(request.session)
        ip = request.client.host if request.client else "?"
        request.session.clear()
        name = before.get("user")
        if name:
            try:
                user = session_user(before)
                if user:
                    users.sign_out_everywhere(user.name)  # a copied session cookie stops working too
                    access_log("logout", user=user.name, ip=ip)
            except Exception as e:  # noqa: BLE001 - reported, and shown to the user below
                logging.getLogger(__name__).error(
                    "sign-out of %s from %s: the account's other sessions were not ended: %s", name, ip,
                    type(e).__name__,
                )
                flash(
                    request, "error",
                    "You are signed out in this browser, but your other sessions could not be ended. "
                    "Tell the administrator.",
                )
                access_log("logout_partial", user=name, ip=ip, error=type(e).__name__)
        return redirect("/login")

    # ---- projects ----------------------------------------------------------------------
    def summary(proj: Project, user: Any = None) -> dict[str, Any]:
        """A project's state for the home and project pages, as ``user`` may see it (WITHHELD_NOTE)."""
        out: dict[str, Any] = {"project": proj}
        if proj.cfg is None:
            return out
        ws = proj.ws
        try:
            stages = ws.state()["stages"]
            stages.items()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            stages, out["problem"] = {}, f"{ws.state_json.name} cannot be read ({type(e).__name__})."
        out["stages"] = stages
        from ..privacy_review import refresh, sends_to_llm

        out["sends_data"] = sends_to_llm(proj.cfg)
        for step, needed in ((people_review.refresh, True), (refresh, out["sends_data"])):
            try:
                if needed:
                    step(proj.cfg, ws)
            except (OSError, ValueError):  # a file that cannot be read: the page of the review says why
                pass
        out["gates"] = {g: gate_state(ws, g) for g in GATES}
        jobs = JobStore(ws)
        active = jobs.active()
        out["active_job"] = active
        out["last_job"] = next(iter(jobs.list(limit=1)), None)
        if not sees_run_text(user):
            out["stages"] = {s: stage_for_viewer(i) for s, i in stages.items()}
            for k in ("active_job", "last_job"):
                if out[k] is not None:
                    out[k] = for_viewer(out[k], jobs.status(out[k]))
        out["has_report"] = ws.report_html.exists()
        out["dq"] = None
        if ws.dq_json.exists():
            try:
                out["dq"] = ws.load_json(ws.dq_json, DQReport)
            except (ValidationError, ValueError):
                pass
        return out

    @app.get("/")
    def home(request: Request):
        user = need(request)
        return render(
            request, "projects.html.j2", user=user, projects=[summary(p, user) for p in list_projects(projects_dir)],
            projects_dir=str(projects_dir),
        )

    @app.get("/p/{pid}")
    def project_page(request: Request, pid: str):
        user = need(request)
        proj = project_or_404(pid)
        ctx = summary(proj, user)
        if ctx.get("problem"):
            raise HTTPException(409, ctx["problem"] + " Restore it from a backup of the project.")
        sees = sees_run_text(user)
        if proj.cfg is not None:
            jobs = JobStore(proj.ws)
            ctx["jobs"] = []
            for j in jobs.list(limit=15):
                st = jobs.status(j)
                ctx["jobs"].append((j if sees else for_viewer(j, st), st))
            ctx["counts"] = _mapping_counts(proj)
            order = STAGE_ORDER + [s for s in ctx["stages"] if s not in STAGE_ORDER]
            ctx["stage_rows"] = [(s, ctx["stages"].get(s)) for s in order]  # summary() withheld errors already
            ctx["conflicts"] = schema_conflicts_for(proj.dir, proj.cfg)
            holder = jobs.holder()
            ctx["old_prompts"] = old_prompts.notice(n) if sees and (n := len(old_prompts.find(proj.ws))) else None
            ctx["other_run"] = holder if holder is not None and ctx["active_job"] is None else None
        return render(request, "project.html.j2", user=user, tab="overview", **ctx)

    def _mapping_counts(proj: Project) -> dict[str, int] | None:
        if not proj.ws.decisions_json.exists():
            return None
        return _counts(_decisions(proj))

    def _decisions(proj: Project, *args: Any, **kw: Any) -> list[MappingDecision]:
        try:
            return import_review(proj.ws, *args, **kw)
        except (ValueError, csv.Error) as e:
            raise HTTPException(409, f"{proj.ws.decisions_json.name} cannot be read ({type(e).__name__}), or a CSV file of "
                                     "the mappings. Restore it from a backup, or map the codes again.") from e

    # ---- how each table leads to a person ----------------------------------------------
    @app.get("/p/{pid}/people")
    def people_page(request: Request, pid: str):
        user = need(request)
        proj = configured(project_or_404(pid))
        review, problem, sees = None, None, sees_run_text(user)
        try:
            review = people_review.refresh(proj.cfg, proj.ws)  # type: ignore[arg-type]
        except OSError as e:
            problem = f"The links could not be read ({type(e).__name__})."
        except ValueError as e:
            problem = str(e) if sees else f"A file of the links cannot be read. {WITHHELD_NOTE}"
        return render(
            request, "people.html.j2", user=user, project=proj, tab="people", problem=problem, review=review, sees=sees,
            gate=gate_for_viewer(gate_state(proj.ws, "people"), sees), busy=JobStore(proj.ws).busy(),
            links=people_links(review["links"]) if review else {}, kinds=LINK_KINDS,
            positions={t: i for i, t in enumerate(review["links"])} if review else {},
        )

    @app.post("/p/{pid}/people/save")
    async def save_people(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_save_people, request, pid, form)

    def _save_people(request: Request, pid: str, form: dict[str, str]):
        user = need(request, "reviewer")
        proj = configured(project_or_404(pid))
        back = f"/p/{pid}/people"
        try:
            with run_lock(proj.ws, f"links to people edited by {user.name}", wait_s=2):
                review = people_review.refresh(proj.cfg, proj.ws)  # type: ignore[arg-type]
                if review is None:
                    raise ValueError("the source has not been copied yet")
                if form.get("expected_digest", "") != gate_state(proj.ws, "people").digest:
                    raise ApprovalConflict("people")
                links = links_from_form(form, review)
                errors = link_errors(links, load_facts(proj.ws))
                if errors:
                    raise ValueError("; ".join(errors))
                before = people_links(review["links"])
                save_links(proj.ws, links)
                people_review.refresh(proj.cfg, proj.ws)  # type: ignore[arg-type]
        except RunInProgress:
            flash(request, "error", "A pipeline run is in progress. The links can be changed when it has finished.")
        except ApprovalConflict:
            flash(request, "error", "Not saved: the links changed after you opened the page. Check them again.")
        except (OSError, ValueError) as e:
            flash(request, "error", f"Not saved: {clip(str(e), FLASH_MAX)}.")
        else:
            changed = sorted(t for t in links.tables if links.tables[t] != before.get(t))
            proj.ws.audit("people_links_changed", by=user.name, tables=changed)
            flash(request, "ok", "Saved. Read the warnings, then confirm the links." if changed else "Nothing changed.")
        return redirect(back)

    @app.post("/p/{pid}/people/approve")
    async def approve_people(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_approve_gate, request, pid, "people", form, f"/p/{pid}/people")

    # ---- the codes sent for mapping ------------------------------------------------------
    @app.get("/p/{pid}/codes")
    def codes_page(request: Request, pid: str):
        user = need(request)
        proj = configured(project_or_404(pid))
        path, review, problem = codes_review.review_path(proj.ws), None, None
        try:
            review = json.loads(path.read_text()) if path.exists() else None
        except (OSError, ValueError):
            pass
        sees, gate = sees_run_text(user), gate_state(proj.ws, "codes")
        if gate.unreadable:
            review, problem = None, "The list of codes could not be read. Run the pipeline again."
        return render(
            request, "codes.html.j2", user=user, project=proj, tab="mappings", problem=problem, review=review, sees=sees,
            gate=gate_for_viewer(gate, sees),
        )

    @app.post("/p/{pid}/codes/approve")
    async def approve_codes(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_approve_gate, request, pid, "codes", form, f"/p/{pid}/codes")

    # ---- privacy review ----------------------------------------------------------------
    @app.get("/p/{pid}/privacy")
    def privacy_page(request: Request, pid: str):
        from ..privacy_review import build_review, declare_hint, not_needed_reason, refresh, sends_to_llm

        user = need(request)
        proj = configured(project_or_404(pid))
        ws = proj.ws
        sends = sends_to_llm(proj.cfg)  # type: ignore[arg-type]
        review, problem = None, None
        try:
            if sends and refresh(proj.cfg, ws) is not None:  # type: ignore[arg-type]
                review = build_review(proj.cfg, ws)  # type: ignore[arg-type]
        except (OSError, ValueError) as e:
            problem = f"The profile or the annotations could not be read ({type(e).__name__}). Profile the source again."
        return render(
            request, "privacy.html.j2", user=user, project=proj, tab="privacy", sends=sends, review=review,
            problem=problem, gate=gate_for_viewer(gate_state(ws, "privacy"), sees_run_text(user)),
            sees=sees_run_text(user), undeclared=declare_hint(proj.cfg) is not None,  # type: ignore[arg-type]
            not_needed=None if sends else not_needed_reason(proj.cfg),  # type: ignore[arg-type]
        )

    @app.post("/p/{pid}/privacy/approve")
    async def approve_privacy(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_approve_gate, request, pid, "privacy", form, f"/p/{pid}/privacy")

    # ---- ETL design --------------------------------------------------------------------
    @app.get("/p/{pid}/spec")
    def spec_page(request: Request, pid: str):
        user = need(request)
        proj = configured(project_or_404(pid))
        ws, sees = proj.ws, sees_run_text(user)
        ctx: dict[str, Any] = {"project": proj, "gate": gate_state(ws, "design"), "spec": None, "sees": sees, "spec_error": None,
                               "key_sources": {"person": [], "visit": []}, "rules": [],
                               "tables": {"mapped": [], "derived": [], "moved": []}, "file_problems": []}
        try:
            text = ws.spec_yaml.read_text() if ws.spec_yaml.exists() else None
        except (OSError, UnicodeDecodeError):  # the gate says so
            text = None
        if text is not None:
            ctx["spec_text"] = text if sees else None
            try:
                spec = ETLSpec.model_validate(yaml.safe_load(text))
            except (ValidationError, yaml.YAMLError) as e:
                ctx["spec_error"] = clip(str(e), 3000) if sees else WITHHELD_NOTE
            else:
                ctx["spec"] = spec if sees else mask_spec(spec, masks_for(ws, proj.cfg.privacy))  # type: ignore[union-attr]
            if ctx["spec"] is not None:  # the other mappings whose keys go into the person and visit id maps
                ctx["key_sources"] = {
                    what: [{"table": tm.source.table, "expression": expr} for tm, expr, _ in key_sources(ctx["spec"], t)]
                    for what, t in (("person", "person"), ("visit", "visit_occurrence"))
                }
                ctx["rules"] = build_rules(ctx["spec"])  # one row per key, periods, routing, eras
                ctx["tables"] = tables_filled(ctx["spec"])
            try:
                approved = approved_snapshot(ws, "design")
            except UnreadableReview as e:
                approved = None
                ctx["file_problems"].append(str(e))
            ctx["changed"] = approved is not None and not ctx["gate"].current
            if ctx["changed"] and sees:
                # lines that only write a field this version added at its default are not a change
                ctx["diff"] = list(
                    difflib.unified_diff(
                        without_default_lines(approved).splitlines(), without_default_lines(text).splitlines(),
                        "approved", "current", lineterm="", n=2,
                    )
                )
        issues_path = ws.root / "design_issues.json"
        problems = ctx["file_problems"]
        ctx["issues"] = _entries(_json_list(issues_path, problems), SpecIssue, issues_path.name, problems)
        repairs = _json_list(ws.repairs_json, problems)
        ctx["repairs"] = _entries(repairs, RepairAction, ws.repairs_json.name, problems)
        if not sees:
            ctx["issues"] = [  # a check's message can carry a database error (design/validate.py)
                {**{k: i.get(k) for k in ISSUE_VIEWER_FIELDS}, "message": WITHHELD_NOTE}
                for i in ctx["issues"] if _is_valid(SpecIssue, i)  # nothing of a check edited by hand
            ]
            ctx["gate"] = gate_for_viewer(ctx["gate"])
            # from the whole list, as the shareable report decides on the whole file: an entry that
            # is not an object is a row marked not applied, and makes every row show its status only
            ctx["repairs"] = repairs_for_viewer(repairs)
        return render(request, "spec.html.j2", user=user, tab="spec", **ctx)

    @app.post("/p/{pid}/spec/approve")
    async def approve_spec(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_approve_gate, request, pid, "design", form, f"/p/{pid}/spec")

    def _approve_gate(request: Request, pid: str, stage: str, form: dict, back: str):
        user = need(request, "reviewer")
        proj = configured(project_or_404(pid))
        expected, note = form.get("expected_digest", ""), form.get("note", "")[:NOTE_MAX]
        try:  # approve only what the reviewer saw
            if stage == "design" and proj.ws.spec_yaml.exists():  # and only a design without errors
                from ..design.gate import approve_design

                try:
                    if JobStore(proj.ws).active() is not None:  # queued, not holding the run lock yet
                        raise RunInProgress("a run of this project is in progress")
                    check, approval = approve_design(proj.cfg, proj.ws, user.name, note, expected_digest=expected,  # type: ignore[arg-type]
                                                     holder=f"design approval by {user.name}", connect_timeout=5)
                except RunInProgress:
                    flash(request, "error", "A pipeline run is in progress. The ETL design can be approved when it "
                                            "has finished.")
                    return redirect(back)
                if approval is None:  # the message goes in the session cookie: kept well under its size limit
                    text = check.message("edit etl_spec.yaml on the server, or start a run that redrafts it "
                                         "(\"Redraft the ETL design\").")
                    flash(request, "error", "The ETL design cannot be approved. " + (
                        text if len(text) <= FLASH_MAX else text[:FLASH_MAX] + " … (more on the design page after a run)"))
                    return redirect(back)
            else:
                if stage == "people":  # as the settings are now, not as they were when a page was opened
                    people_review.refresh(proj.cfg, proj.ws)  # type: ignore[arg-type]
                elif stage == "privacy":
                    privacy_review.refresh(proj.cfg, proj.ws)  # type: ignore[arg-type]
                record_approval(proj.ws, stage, user.name, note, expected_digest=expected,
                                accept_warnings=form.get("accept_warnings") == "yes")
        except ApprovalConflict:
            flash(request, "error", f"The {GATE_PHRASES[stage]} changed after you opened the page. Review it again.")
            return redirect(back)
        except WarningsNotAccepted:
            flash(request, "error", "Not confirmed: tick the box that says you have read the warnings and they do not "
                                    "apply, or change the links.")
            return redirect(back)
        except (FileNotFoundError, ValueError) as e:
            flash(request, "error", clip(str(e), FLASH_MAX))
            return redirect(back)
        msg = f"{GATES[stage]} approved."
        if user.can("operator"):
            msg += " You can now continue the pipeline from the project page."
        else:
            msg += " An operator can now continue the pipeline."
        flash(request, "ok", msg)
        return redirect(back)

    # ---- code mappings -----------------------------------------------------------------
    @app.get("/p/{pid}/mappings")
    def mappings_page(
        request: Request, pid: str, filter: str = "review", vocab: str = "", page: int = 1, term: str = "", q: str = ""
    ):
        user = need(request)
        proj = configured(project_or_404(pid))
        ws = proj.ws
        if not ws.decisions_json.exists():
            return render(request, "mappings.html.j2", user=user, project=proj, decisions=None, tab="mappings",
                          gate=gate_for_viewer(gate_state(ws, "vocab_map"), sees_run_text(user)),
                          codes_gate=gate_state(ws, "codes"))
        filter = filter if filter in MAPPING_FILTERS else "review"
        schemas = Schemas.from_config(proj.cfg.target)  # type: ignore[union-attr]
        search_results = None
        search_error = None
        domains = spec_domains(proj)
        with vocab_conn(proj) as conn:
            decisions = _decisions(proj, conn, schemas, domains=domains)
            sees = sees_run_text(user)
            withheld: set[str] = set()
            if not sees:  # before anything is looked up by code: a viewer's ?term= finds only what it shows
                decisions, withheld = mappings_outside(decisions, proj.cfg.privacy.min_cell_count)  # type: ignore[union-attr]
            vocabs = sorted({d.source_vocabulary_id for d in decisions})
            in_vocab = [d for d in decisions if not vocab or d.source_vocabulary_id == vocab]
            counts = _counts(in_vocab)
            rows = sorted(
                (d for d in in_vocab if _matches(d, filter)),
                key=lambda d: (d.source_vocabulary_id, -d.frequency, d.source_code),
            )
            pages = max(1, -(-len(rows) // PAGE_SIZE))
            page = min(max(1, page), pages)
            shown = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
            open_term = next((d for d in shown if term_anchor(d.source_vocabulary_id, d.source_code) == term), None)
            if open_term is not None and q.strip():
                if conn is None:
                    search_error = "The vocabulary database cannot be reached, so it cannot be searched."
                else:
                    from ..vocab.mapper import search_candidates

                    try:
                        found = search_candidates(conn, schemas, q.strip()[:200], open_term.target_domain, limit=15,
                                                  also=open_term.accepted_domains)
                        search_results = [c for c in found if c.score >= SEARCH_MIN_SCORE]
                    except Exception as e:  # e.g. the vocabulary is not loaded yet
                        search_error = f"Search failed: {type(e).__name__}"
        gate = gate_for_viewer(gate_state(ws, "vocab_map"), sees)
        changes, file_problems = [], []
        if gate.approval and not gate.current:
            try:
                changes = mapping_changes(ws)
            except UnreadableReview as e:
                file_problems.append(str(e))
        return render(
            request, "mappings.html.j2", user=user, project=proj, decisions=shown, total=len(rows), counts=counts,
            vocabs=vocabs, vocab=vocab, filter=filter, filters=MAPPING_FILTERS, page=page, pages=pages,
            open_term=open_term, q=q, search_results=search_results, search_error=search_error, gate=gate,
            changes=changes, file_problems=file_problems, sees=sees, withheld=withheld,
            codes_gate=gate_state(ws, "codes"), min_people=proj.cfg.privacy.min_cell_count,  # type: ignore[union-attr]
            busy=JobStore(ws).busy(),
            choices=lambda d: _choices(d, search_results if d is open_term else None),
            records=lambda d: "withheld" if d.source_code in withheld else f"{d.frequency:,}",
            db_ok=conn is not None, anchor=term_anchor, tab="mappings", include_unchecked=proj.cfg.mapping.use_unchecked_in_etl,  # type: ignore[union-attr]
        )

    @app.post("/p/{pid}/mappings/decide")
    async def decide(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_decide, request, pid, form)

    def _decide(request: Request, pid: str, form: dict[str, str]):
        user = need(request, "reviewer")
        proj = configured(project_or_404(pid))
        ws = proj.ws
        svid, code = form.get("vocab_id", ""), form.get("code", "")
        back_q = {k: form.get(f"back_{k}", "") for k in ("filter", "vocab", "page")}
        back = f"/p/{pid}/mappings?" + urlencode({k: v for k, v in back_q.items() if v}) + "#" + term_anchor(svid, code)
        action = form.get("action", "")
        if action not in {"approve", "flag", "reject"}:
            raise HTTPException(400, "Unknown action.")
        paused = "A pipeline run is in progress. Mapping edits are paused until it finishes."
        if JobStore(ws).active() is not None:
            flash(request, "error", paused)
            return redirect(back)
        try:
            # Hold the run lock while checking and saving, so no run starts in between and
            # overwrites the edit (runs from the command line take the same lock).
            with run_lock(ws, f"mapping edit by {user.name}", wait_s=2):
                return _save_decision(request, proj, user, form, svid, code, action, back)
        except RunInProgress:
            flash(request, "error", paused)
            return redirect(back)

    def _save_decision(request, proj: Project, user: User, form: dict, svid: str, code: str, action: str, back: str):
        ws = proj.ws
        schemas = Schemas.from_config(proj.cfg.target)  # type: ignore[union-attr]
        domains = spec_domains(proj)
        with vocab_conn(proj) as conn:
            decisions = _decisions(proj, conn, schemas, domains=domains)
            d = next((x for x in decisions if x.source_vocabulary_id == svid and x.source_code == code), None)
            if d is None:
                raise HTTPException(404, "That source code is not in the mappings.")
            if form.get("expected_target") != str(d.target_concept_id) or form.get("expected_status") != d.status:
                who = f" by {d.reviewed_by}" if d.reviewed_by else ""
                flash(request, "error", f"'{code}' was changed{who} after you opened the page. Check it again before saving.")
                return redirect(back)
            changes: dict[str, str] = {
                "reviewed_by": user.name,
                "reviewed_at": utcnow().isoformat(timespec="seconds"),
                "review_note": form.get("note", "").strip()[:NOTE_MAX],
            }
            target = d.target_concept_id
            if action == "approve":
                try:
                    target = int(form.get("concept_id", str(d.target_concept_id)))
                except ValueError:
                    raise HTTPException(400, "The selected concept is not a number.")
                if target == 0:
                    if target != d.target_concept_id:
                        changes.update(target_concept_id="0", target_concept_name="", target_domain_id="", target_vocabulary_id="")
                else:  # every approval of a concept is checked, also of the one the decision holds (it may be
                    # one the domain check rejected, or one of a domain the design no longer accepts)
                    concept = next((c for c in d.candidates if c.concept_id == target), None)
                    if conn is not None:
                        from ..vocab.mapper import accepted_domains, check_concept

                        concept, why = check_concept(conn, schemas, target, accepted_domains(d))
                        if concept is None:
                            flash(request, "error", f"Not saved: {why}.")
                            return redirect(back)
                    elif concept is None and target != d.target_concept_id:
                        flash(request, "error", "Not saved: the vocabulary database cannot be reached to check that concept.")
                        return redirect(back)
                    if concept is not None:  # also the same concept: the review file may hold a rejected id
                        changes.update(
                            target_concept_id=str(concept.concept_id), target_concept_name=concept.concept_name,
                            target_domain_id=concept.domain_id, target_vocabulary_id=concept.vocabulary_id,
                        )
                changes["status"] = "APPROVED"
            else:
                changes["status"] = {"flag": "FLAGGED", "reject": "REJECTED"}[action]
        try:
            update_review_row(ws, svid, code, changes)
        except KeyError:
            flash(request, "error", f"'{code}' is missing from the review files; run the mapping step again.")
            return redirect(back)
        ws.audit(
            "mapping_reviewed", by=user.name, source_vocabulary_id=svid, source_code=code, action=action,
            before={"target_concept_id": d.target_concept_id, "status": d.status},
            after={"target_concept_id": target, "status": changes["status"]}, note=changes["review_note"],
        )
        labels = {"APPROVED": "approved", "FLAGGED": "flagged for discussion", "REJECTED": "rejected"}
        flash(request, "ok", f"'{code}' {labels[changes['status']]}.")
        return redirect(back)

    @app.post("/p/{pid}/mappings/approve")
    async def approve_mappings(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_approve_gate, request, pid, "vocab_map", form, f"/p/{pid}/mappings")

    # ---- runs --------------------------------------------------------------------------
    @app.post("/p/{pid}/runs")
    async def start_run(request: Request, pid: str):
        form = await form_of(request)
        return await run_in_threadpool(_start_run, request, pid, form)

    def _start_run(request: Request, pid: str, form: dict[str, str]):
        user = need(request, "operator")
        proj = configured(project_or_404(pid))
        kind = form.get("kind", "continue")
        if kind not in KINDS:
            raise HTTPException(400, "Unknown kind of run.")
        if kind != "continue" and form.get("confirm") != "yes":
            flash(request, "error", f"Tick the confirmation box to {KIND_LABELS[kind].lower()}.")
            return redirect(f"/p/{pid}")
        try:
            job = JobStore(proj.ws).start(kind, user.name, proj.config_path)
        except JobBusy as e:
            flash(request, "error", str(e).capitalize() + ".")
            return redirect(f"/p/{pid}")
        return redirect(f"/p/{pid}/runs/{job.id}")

    @app.get("/p/{pid}/runs/{job_id}")
    def run_page(request: Request, pid: str, job_id: str):
        user = need(request)
        proj = configured(project_or_404(pid))
        jobs = JobStore(proj.ws)
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "No such run.")
        status = jobs.status(job)
        sees = sees_run_text(user)
        return render(
            request, "run.html.j2", user=user, project=proj, job=job if sees else for_viewer(job, status),
            status=status, log=jobs.log_tail(job_id) if sees else None, log_withheld=not sees,
            live=status in ("queued", "running"), tab="overview", review_page=GATE_PAGES.get(job.stage or ""),
        )

    @app.post("/p/{pid}/runs/{job_id}/stop")
    async def stop_run(request: Request, pid: str, job_id: str):
        await form_of(request)
        return await run_in_threadpool(_stop_run, request, pid, job_id)

    def _stop_run(request: Request, pid: str, job_id: str):
        user = need(request, "operator")
        proj = configured(project_or_404(pid))
        if JobStore(proj.ws).cancel(job_id):
            proj.ws.audit("web_run_stop_requested", job=job_id, by=user.name)
            flash(request, "ok", "Asked the run to stop.")
        else:
            flash(request, "error", "That run is not running.")
        return redirect(f"/p/{pid}/runs/{job_id}")

    # ---- report and audit --------------------------------------------------------------
    @app.get("/p/{pid}/report")
    def report(request: Request, pid: str, version: str = "full"):
        user = need(request)
        proj = configured(project_or_404(pid))
        full, copy = proj.ws.report_html, proj.ws.root / "report.shareable.html"
        path = copy if version == "shareable" or not sees_run_text(user) else full  # viewers: the copy only
        if path == copy and full.exists() and (not copy.exists() or copy.stat().st_mtime < full.stat().st_mtime):
            # a report written without its copy (report --no-shareable), or whose copy failed, leaves
            # an older copy behind: it describes another build
            raise HTTPException(404, "The shareable copy of the inspection report is missing or older than the full "
                                     "report, which is shown to reviewers and operators only. The next run writes both.")
        if not path.exists():
            raise HTTPException(404, "There is no inspection report yet: it is written at the end of a run.")
        if path == copy and RULE_MARK not in copy.read_text(errors="replace"):
            raise HTTPException(404, "The shareable copy of the inspection report was written by an earlier version, which "
                                     "withheld fewer values. The next run writes a new one, and so does "
                                     "\"omop-agent report\".")
        return FileResponse(path, media_type="text/html", headers={"Content-Security-Policy": REPORT_CSP})

    @app.get("/p/{pid}/audit")
    def audit(request: Request, pid: str):
        user = need(request)
        proj = configured(project_or_404(pid))
        events, skipped, unreadable = [], [], False
        sees = sees_run_text(user)
        log_path = proj.ws.audit_log
        try:
            recorded = proj.ws.read_audit(skipped)
        except OSError as e:  # the page still answers, saying the log could not be read
            recorded = []
            cause = _unreadable_cause(log_path, e)
            if cause is not None:  # None: removed while being read, shown as a missing log is
                logging.getLogger(__name__).warning("%s could not be read: %s", log_path, cause)
                unreadable = True
        for e in reversed(recorded[-400:]):
            details = {k: v for k, v in e.items() if k not in {"ts", "event", "by"} | AUDIT_HIDDEN
                       and (sees or (k in AUDIT_VIEWER_FIELDS and (k != "error_type" or is_type_name(v))))}
            text = json.dumps(details, ensure_ascii=False, default=str)
            events.append({"ts": e.get("ts"), "event": e.get("event"), "by": e.get("by"), "details": clip(text, 400)})
        return render(request, "audit.html.j2", user=user, project=proj, events=events, tab="audit",
                      skipped=len(skipped), unreadable=unreadable)

    return app


def _unreadable_cause(path: Path, error: OSError) -> str | None:
    """Why reading ``path`` raised ``error``, for the server log: an error's type name, or "a link
    to nothing"; None when the file is not there (never written, or removed while it was read),
    which a page shows as missing. A FileNotFoundError on a path that is still there, or whose
    presence cannot be checked, is a cause."""
    if not isinstance(error, FileNotFoundError):
        return type(error).__name__
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError as e:
        return type(e).__name__
    if stat.S_ISLNK(mode) and not os.path.exists(path):
        return "a link to nothing"
    return type(error).__name__


def _read_work_file(path: Path, problems: list[str]) -> str | None:
    """The text of ``path``, a file under ``work/``; None when it is missing, and also when it is
    not a readable file or not UTF-8, which is then named in ``problems`` (a page must still
    render; what is wrong is said, never the file's contents nor the error's text)."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        why = cause = "not valid UTF-8"
    except OSError as e:
        cause = _unreadable_cause(path, e)
        if cause is None:
            return None
        why = "not a readable file"
    logging.getLogger(__name__).warning("%s could not be read: %s", path, cause)
    problems.append(f"{path.name} could not be read ({why}); it is not shown here.")
    return None


def _json_list(path: Path, problems: list[str]) -> list:
    """A JSON list from ``path``; empty when it is missing, and also when it cannot be read (see
    :func:`_read_work_file`), is not valid JSON or is not a list, which is then named in
    ``problems``. Each item has any lone surrogate as U+FFFD; one nested too deeply for that is
    None."""
    text = _read_work_file(path, problems)
    if text is None:
        return []
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        why = "not valid JSON"
    else:
        if isinstance(data, list):
            return [_readable(item) for item in data]
        why = "not a list"
    logging.getLogger(__name__).warning("%s could not be read: %s", path, why)
    problems.append(f"{path.name} could not be read ({why}); it is not shown here.")
    return []


def _readable(item: Any) -> Any:
    """``item`` with any lone surrogate as U+FFFD (it cannot be sent in a page), or None when it
    is nested too deeply to go through."""
    try:
        return without_lone_surrogates(item)
    except RecursionError:
        return None


def _is_valid(model: type, entry: Any) -> bool:
    """Whether ``entry`` validates as ``model`` (a RepairAction or a SpecIssue)."""
    try:
        model.model_validate(entry)
    except ValidationError:
        return False
    return True


def _entries(entries: list, model: type, name: str, problems: list[str]) -> list[dict[str, Any]]:
    """The ``entries`` of the file ``name`` that are objects (a list or a number has nothing to
    show); how many are not valid ``model``s (a file edited by hand) is said in ``problems``,
    never what they hold. Callers decide what of an invalid object a role sees."""
    bad = sum(not _is_valid(model, entry) for entry in entries)
    if bad:
        problems.append(f"{bad} entr{'y' if bad == 1 else 'ies'} of {name} {'is' if bad == 1 else 'are'} not valid "
                        "(edited by hand?).")
    return [e for e in entries if isinstance(e, dict)]


def _choices(d: MappingDecision, results: list[ConceptCandidate] | None) -> list[ConceptCandidate]:
    """Concepts a reviewer can pick for ``d``: search results, then the candidates, then the current one."""
    seen: set[int] = set()
    out: list[ConceptCandidate] = []
    for c in [*(results or []), *d.candidates]:
        if c.concept_id not in seen:
            seen.add(c.concept_id)
            out.append(c)
    if d.target_concept_id and d.target_concept_id not in seen:
        out.append(
            ConceptCandidate(
                concept_id=d.target_concept_id, concept_name=d.target_concept_name or "",
                domain_id=d.target_domain_id or "", vocabulary_id=d.target_vocabulary_id or "",
                concept_class_id="", standard_concept="S", concept_code="",
            )
        )
    return out


def _matches(d: MappingDecision, filter: str) -> bool:
    if filter == "review":
        return d.status in ("UNCHECKED", "FLAGGED")
    if filter == "unmapped":
        return d.target_concept_id == 0 and d.status != "REJECTED"
    if filter == "approved":
        return d.status == "APPROVED"
    if filter == "rejected":
        return d.status == "REJECTED"
    return True


def _counts(decisions: list[MappingDecision]) -> dict[str, int]:
    return {f: sum(1 for d in decisions if _matches(d, f)) for f in MAPPING_FILTERS}

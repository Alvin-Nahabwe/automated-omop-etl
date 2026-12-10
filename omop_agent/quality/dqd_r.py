"""Optional: run the official OHDSI Achilles + DataQualityDashboard R packages.

``write_r_script`` renders ``quality/r/run_achilles_dqd.R`` into ``<workdir>/r/`` with the
connection settings of ``target.url`` (host, port, database, user). The password is never
written to disk: the script reads it from ``OMOP_AGENT_DB_PASSWORD``, which ``run_r_dqd`` sets
for the Rscript process only. DQD writes its results as JSON to ``<workdir>/dqd/``;
``parse_dqd_json`` turns them into ``CheckResult``s that feed the same gate as the built-in
checks.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Iterable
from importlib import resources
from pathlib import Path
from typing import Any

from psycopg.conninfo import conninfo_to_dict

from ..config import ProjectConfig
from ..db import normalize_url
from ..fsutil import atomic_write_text
from ..textclip import clip
from ..models import CheckResult, DQReport
from ..workspace import Workspace, utcnow
from .checks import FIELD_SUMMARY, NOT_IMPLEMENTED, check_catalog, gate

R_PACKAGES = ("DatabaseConnector", "Achilles", "DataQualityDashboard")
TEMPLATE = "run_achilles_dqd.R"
RESULTS_FILE = "dqd_results.json"
PASSWORD_ENV = "OMOP_AGENT_DB_PASSWORD"

_TOKEN = re.compile(r"\{\{(\w+)\}\}")


def r_script_path(ws: Workspace) -> Path:
    return ws.root / "r" / TEMPLATE


def dqd_output_dir(ws: Workspace) -> Path:
    return ws.root / "dqd"


def dqd_results_path(ws: Workspace) -> Path:
    return dqd_output_dir(ws) / RESULTS_FILE


def r_available(cfg: ProjectConfig) -> bool:
    """True when Rscript is on PATH and DatabaseConnector, Achilles and DQD can be loaded."""
    exe = shutil.which(cfg.quality.rscript)
    if not exe:
        return False
    probe = "for (p in c({})) if (!requireNamespace(p, quietly = TRUE)) quit(status = 1)".format(
        ", ".join(f'"{p}"' for p in R_PACKAGES)
    )
    try:
        proc = subprocess.run([exe, "-e", probe], capture_output=True, timeout=180)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _connection(cfg: ProjectConfig) -> dict[str, str]:
    """libpq connection parameters of the target database (including the password, if any)."""
    params = conninfo_to_dict(normalize_url(cfg.target.url))
    return {k: str(v) for k, v in params.items() if v is not None}


def _r_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    s = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{s}"'


def render_r_script(cfg: ProjectConfig, ws: Workspace, run_achilles: bool = True) -> str:
    """The R script text for this project (no password in it)."""
    conn = _connection(cfg)
    host = conn.get("host") or "localhost"
    if host.startswith("/"):  # a libpq socket directory; JDBC needs TCP
        host = "localhost"
    dbname = conn.get("dbname") or conn.get("user") or "postgres"
    values: dict[str, Any] = {
        "server": f"{host}/{dbname}",
        "port": int(conn.get("port") or 5432),
        "user": conn.get("user") or os.environ.get("PGUSER", ""),
        "cdm_schema": cfg.target.cdm_schema,
        "vocab_schema": cfg.target.vocab_schema,
        "results_schema": cfg.target.results_schema,
        "cdm_source_name": cfg.cdm_source.cdm_source_name,
        "output_folder": str(dqd_output_dir(ws).resolve()),
        "results_file": RESULTS_FILE,
        "small_cell_count": int(cfg.privacy.min_cell_count),
        "run_achilles": run_achilles,
    }
    template = resources.files("omop_agent.quality").joinpath("r").joinpath(TEMPLATE).read_text(encoding="utf-8")

    def repl(m: re.Match[str]) -> str:
        if m.group(1) not in values:
            raise KeyError(f"unknown placeholder {m.group(0)} in {TEMPLATE}")
        return _r_literal(values[m.group(1)])

    return _TOKEN.sub(repl, template)


def write_r_script(cfg: ProjectConfig, ws: Workspace) -> Path:
    """Render the Achilles + DQD script into ``<workdir>/r/run_achilles_dqd.R``."""
    path = r_script_path(ws)
    path.parent.mkdir(parents=True, exist_ok=True)
    dqd_output_dir(ws).mkdir(parents=True, exist_ok=True)
    path.write_text(render_r_script(cfg, ws))
    return path


# --------------------------------------------------------------------------------------
# DQD results JSON
# --------------------------------------------------------------------------------------


def _missing(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip() in {"", "NA", "NaN", "NULL"})


def _num(v: Any, default: float = 0.0) -> float:
    if isinstance(v, list):  # jsonlite may box scalars
        v = v[0] if v else None
    if _missing(v):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _flag(v: Any) -> bool:
    if isinstance(v, list):
        v = v[0] if v else None
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes"}
    return bool(v) if v is not None else False


def _text(v: Any) -> str:
    if isinstance(v, list):
        v = v[0] if v else None
    return "" if _missing(v) else str(v)


def parse_dqd_json(path: Path, cfg: ProjectConfig) -> list[CheckResult]:
    """Convert a DQD results file (``CheckResults`` list) into ``CheckResult``s.

    Tolerant of missing keys and of R's ``NA`` values.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = data.get("CheckResults") if isinstance(data, dict) else data
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError("CheckResults is not a list of checks")
    catalog = check_catalog()
    out: list[CheckResult] = []
    for r in rows:
        name = _text(r.get("checkName")) or "unknown"
        level = _text(r.get("checkLevel")).upper()
        if level not in {"TABLE", "FIELD", "CONCEPT"}:
            level = catalog[name].level if name in catalog else "FIELD"
        info = catalog.get(name)
        severity = _text(r.get("severity")).lower() or (info.severity if info else "convention")
        if severity not in {"fatal", "convention", "characterization"}:
            severity = info.severity if info else "convention"
        # DQD gives a group of concepts as one string ("4090861, 4025213"); keep the first id.
        concept_ids = re.findall(r"\d+", _text(r.get("conceptId")))
        is_error = _flag(r.get("isError"))
        error = _text(r.get("error")) or ("DQD reported an error" if is_error else "")
        out.append(
            CheckResult(
                check_name=name,
                check_level=level,  # type: ignore[arg-type]
                table=_text(r.get("cdmTableName")).lower(),
                field=_text(r.get("cdmFieldName")).lower() or None,
                concept_id=int(concept_ids[0]) if concept_ids else None,
                description=_text(r.get("checkDescription")) or (info.description if info else name),
                category=_text(r.get("category")) or (info.category if info else ""),
                subcategory=_text(r.get("subcategory")) or (info.subcategory if info else ""),
                severity=severity,  # type: ignore[arg-type]
                num_violated_rows=int(_num(r.get("numViolatedRows"))),
                num_denominator_rows=int(_num(r.get("numDenominatorRows"))),
                pct_violated_rows=_num(r.get("pctViolatedRows")),
                threshold_pct=_num(r.get("thresholdValue")),
                failed=_flag(r.get("failed")),
                not_applicable=_flag(r.get("notApplicable")),
                error=error or None,
                sql=_text(r.get("queryText")) or None,
            )
        )
    return out


R_LOG = "rscript.log"  # R's standard output, then its stderr
STDERR_LOG = "rscript.stderr"  # R's stderr alone, besides rscript.log
# the language of the driver's messages, and the format of the numbers in them (an entry's number in a
# failed batch); the format and display settings override the base ones when a site gives them, and
# a site's locale extension, script or variant (u-nu-arab: Arabic digits) is cleared
JVM_ENGLISH = (
    "-Duser.language=en -Duser.country=US -Duser.language.display=en -Duser.country.display=US "
    "-Duser.language.format=en -Duser.country.format=US -Duser.extensions= -Duser.extensions.format= "
    "-Duser.script.format= -Duser.variant.format="
)


def _keep(path: Path, text: str) -> str | None:
    """Write one of the run's files whole or not at all: None, or why it was not written."""
    try:
        atomic_write_text(path, text)
        return None
    except (OSError, ValueError) as e:
        return f"{type(e).__name__}" + (f" [Errno {e.errno}]" if isinstance(e, OSError) and e.errno else "")


def _keep_all(ws: Workspace, files: list[tuple[Path, str]]) -> None:
    unwritten = {path.name: why for path, text in files if (why := _keep(path, text))}
    if unwritten:
        ws.audit("dqd_r_log_unwritten", files=unwritten, note="the run's logs could not be written")


# the JVM prints the options it picked up from the environment on stderr when it starts
_JVM_BANNER = re.compile(r"(?:NOTE: )?Picked up (?:JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS):")


def _own_lines(text: str) -> list[str]:
    """R's error output without blank lines and the JVM's start-up lines."""
    return [ln for ln in text.splitlines() if ln.strip() and not _JVM_BANNER.match(ln)]


R_UNAVAILABLE = "Error: R, or one of the R packages it needs, was not available for this run\n"
# the last line of a failed run's error output when this program has no cause to give: every failed
# run's output ends with a line of this program's, so R's own last line is never read as a cause
R_OUTPUT_END = "(end of R's output)"
# the lines this program writes, after R's own output, to say why a run failed: they hold no value
# (in words, a signal's or an exception's name, the timeout's seconds), so they are shown unredacted
_CAUSE_LINE = re.compile(
    r"Error: (?:R, or one of the R packages it needs, was not available for this run|Rscript was stopped by "
    r"(?:SIG[A-Z0-9]+|a signal)|Rscript exited with an error status and wrote no error \(the status is in the "
    rf"audit log\)|timed out after \d+ s|Rscript exited without writing {re.escape(RESULTS_FILE)}|"
    rf"{re.escape(RESULTS_FILE)} (?:holds no checks|could not be read \(\w+\))|Rscript could not be started "
    r"\(\w+\)|the R script could not be written \(\w+\))")


def _split_cause(text: str) -> tuple[str, str]:
    """R's output and the line this program wrote after it to say why the run failed ("" if none)."""
    body = text.rstrip()
    head, _, last = body.rpartition("\n")
    if last == R_OUTPUT_END:
        return head, ""
    return (head, last) if _CAUSE_LINE.fullmatch(last) else (text, "")


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return "a signal"


class RunNotStarted(Exception):
    """The run's folder could not be made, or an earlier run's files in it removed: no run is made,
    so none of them is read as its own."""


def _start_run(ws: Workspace) -> tuple[Path, Path, Path]:
    """Remove an earlier run's results and logs, so nothing of it is read as this run's."""
    out_dir = dqd_output_dir(ws)
    files = dqd_results_path(ws), out_dir / R_LOG, out_dir / STDERR_LOG
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RunNotStarted(f"{out_dir.name}/ could not be created ({type(e).__name__})") from e
    try:
        for f in files:
            f.unlink(missing_ok=True)
    except OSError as e:
        raise RunNotStarted(f"{out_dir.name}/ could not be cleared of an earlier run's files ({type(e).__name__})") from e
    return files


def mark_r_unavailable(ws: Workspace) -> None:
    """For a run that found R missing before ``run_r_dqd``: its files say so, not an earlier run's.
    Raises ``RunNotStarted`` when they cannot be removed."""
    _keep_all(ws, [(_start_run(ws)[2], R_UNAVAILABLE)])


def run_r_dqd(
    cfg: ProjectConfig, ws: Workspace, timeout: int = 7200, *, outcome: dict[str, str] | None = None
) -> DQReport | None:
    """Run Achilles + DQD through Rscript. Returns None when R is unavailable or the run fails.

    An earlier run's files are removed first (``RunNotStarted`` when they cannot be), so
    ``r_failure_summary`` is always about this run. Every failure is audited (``dqd_r_failed``) and
    leaves its cause in ``dqd/rscript.stderr``, after R's own output (``R_OUTPUT_END`` when it has none). When ``outcome`` is given it
    holds R's error output (``stderr``), the cause (``cause``) and whether R's output was kept in
    ``dqd/rscript.log`` (``log``: written, unwritten, or none when Rscript did not run); a file that
    cannot be written is audited with why (``dqd_r_log_unwritten``) and is then absent. A fault in this program while reading the results is raised, after the logs are kept."""
    results, log, err_log = _start_run(ws)
    out_dir = log.parent

    def end(returncode: int | str, err: str, out: str | None = None, note: str = "", cause: str = "") -> None:
        """Keep the logs of a run that ended (``note`` goes to rscript.log only; ``cause``, this
        program's line saying why the run failed, follows R's output in both), and audit a failure."""
        own = cause or (R_OUTPUT_END if returncode != 0 else "")
        err_kept = err + (f"\n{own}\n" if own else "")
        _keep_all(ws, [(err_log, err_kept)] + ([] if out is None else [(log, out + "\n--- stderr ---\n" + err_kept + note)]))
        if outcome is not None:
            outcome.update(stderr=err, cause=cause, log="none" if out is None else "written" if log.exists() else "unwritten")
        if returncode != 0:
            written = {"log": str(log.relative_to(ws.root))} if log.exists() else {}
            ws.audit("dqd_r_failed", returncode=returncode, **written)

    if not r_available(cfg):
        end("R not available", "", cause=R_UNAVAILABLE.strip())
        return None
    try:
        script = write_r_script(cfg, ws)
    except OSError as e:
        end("script unwritten", "", cause=f"Error: the R script could not be written ({type(e).__name__})")
        return None
    env = dict(os.environ)
    # the Java driver writes its error fields with labels in the JVM's language, which redact_error
    # reads in every language the driver ships; English keeps them as PostgreSQL's own (the later
    # setting wins over one the site gives)
    env["JAVA_TOOL_OPTIONS"] = " ".join(filter(None, [env.get("JAVA_TOOL_OPTIONS"), JVM_ENGLISH]))
    password = _connection(cfg).get("password") or os.environ.get("PGPASSWORD", "")
    env[PASSWORD_ENV] = password
    ws.audit("dqd_r_start", script=str(script.relative_to(ws.root)))
    try:
        proc = subprocess.run(
            [shutil.which(cfg.quality.rscript) or cfg.quality.rscript, str(script)],
            cwd=out_dir,  # DatabaseConnector writes errorReportSql.txt into the working directory
            env=env,
            capture_output=True,
            text=True,
            errors="replace",  # R prints in the locale's encoding
            timeout=timeout,
        )
        out, err, returncode = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as e:
        out, err = (x.decode(errors="replace") if isinstance(x, bytes) else (x or "") for x in (e.stdout, e.stderr))
        returncode, cause = f"timeout after {timeout} s", f"Error: timed out after {timeout} s"
    except OSError as e:
        out, err, returncode = None, "", f"failed to start: {e}"
        cause = f"Error: Rscript could not be started ({type(e).__name__})"
    else:
        cause = ""
    checks: list[CheckResult] = []
    note = ""
    # in words: a number in R's output is withheld by the summary, and a signal's is no help
    if isinstance(returncode, int) and returncode < 0:  # e.g. killed for memory: what R printed is not why
        cause = f"Error: Rscript was stopped by {_signal_name(-returncode)}"
    elif isinstance(returncode, int) and returncode != 0 and not _own_lines(err):
        cause = "Error: Rscript exited with an error status and wrote no error (the status is in the audit log)"
    elif returncode == 0 and not results.exists():
        returncode, cause = "no results", f"Error: Rscript exited without writing {RESULTS_FILE}"
    elif returncode == 0:
        try:
            checks = parse_dqd_json(results, cfg)
        except (OSError, ValueError, OverflowError, RecursionError) as e:  # a file DQD did not write this way
            returncode, cause = "unreadable results", f"Error: {RESULTS_FILE} could not be read ({type(e).__name__})"
            note = f"\n{type(e).__name__}: {e}\n"
        except Exception as e:  # a fault in this program: raised, with R's output kept
            end(f"fault reading results: {type(e).__name__}", err, out, f"\n{type(e).__name__}: {e}\n")
            raise
        else:
            if not checks:
                returncode, cause = "no checks", f"Error: {RESULTS_FILE} holds no checks"
    end(returncode, err, out, note, cause)
    if returncode != 0:
        return None
    passed, blocking = gate(checks, cfg)
    ws.audit("dqd_r_done", checks=len(checks), failed=sum(c.failed for c in checks), passed=passed)
    return DQReport(run_at=utcnow(), engine="dqd", results=checks, passed=passed, blocking_failures=blocking)


def r_failure_summary(
    ws: Workspace, max_lines: int = 3, *, known: Iterable[str] | None = None, stderr: str | None = None,
    cause: str | None = None,
) -> str:
    """Why this run failed and the first few lines of R's last error, from ``<workdir>/dqd/
    rscript.stderr``, for the report, ``dq_results.json`` and the run's log (the web app's job log).

    The cause this program wrote after R's output comes first, as written: it holds no value. R's own
    output goes whole through ``redact_error`` (keeping the names in ``known``) before any line is
    picked: a value can span lines (the server prints its line breaks as they are), so a cut made
    first could start inside one. Redaction withholds a doubtful value to the end of the text when
    the text was cut, so when earlier output holds such text, R's part of the summary is the part
    before it, not the last error. The full error is in ``dqd/rscript.log``. The lines keep their
    indentation, the first is never an indented line (it would follow the caller's text, not a line
    break), and lines left out after them are marked with "…". With a cause, R's part is shown only
    when R wrote an error line. ``stderr`` and ``cause`` are the run's error output and cause as
    ``run_r_dqd`` gave them in ``outcome``, which holds them even when the file could not be written."""
    if stderr is None:
        err_log = dqd_output_dir(ws) / STDERR_LOG
        if not err_log.exists():  # never rscript.log: its first part is R's output, not an error
            return f"R's error output was not kept (no dqd/{STDERR_LOG}; see the audit log)"
        stderr, cause = _split_cause(err_log.read_text(encoding="utf-8", errors="replace"))
    r_part = _r_error_lines(stderr, max_lines, known, need_error=bool(cause))
    if cause:
        return clip(cause + (f"\n{r_part}" if r_part else ""), 500)
    return r_part or "R wrote no error of its own (see dqd/rscript.log and the audit log)"


def _r_error_lines(stderr: str, max_lines: int, known: Iterable[str] | None, *, need_error: bool) -> str:
    kept = _own_lines(stderr)
    if not kept:
        return ""
    # one line break, and a line break before the first line, so every field line follows "\n"
    text = "\n" + "\n".join(kept)
    from .repair import redact_error  # repair imports this module

    # always a cut: R cuts a long message (R_WarnLength) and marks it in its own language, and a
    # dropped line could be one of a value's; so a doubtful value is withheld to the end
    text = redact_error(text, known=known, cut=True)
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    starts = [i for i, ln in enumerate(lines) if ln.startswith("Error")]
    if need_error and not starts:
        return ""
    first = starts[-1] if starts else max(len(lines) - max_lines, 0)
    while first > 0 and lines[first][:1].isspace():  # an R in another language writes no "Error" line
        first -= 1
    picked = lines[first : first + max_lines]
    head = "…\n" if picked and picked[0][:1].isspace() else ""
    return clip(head + "\n".join(picked) + ("\n…" if first + max_lines < len(lines) else ""), 500)

R_RUN_CHECK = "officialDqdRun"
# how a failed run's summary is introduced wherever it is stored (the report reads it as cut text)
R_RUN_FAILED = "the R run failed: "


def r_missing_result(problem: str) -> CheckResult:
    """A failing fatal result standing for an official DQD run that could not happen
    (``quality.require_r_dqd``), so the gate fails instead of passing on the built-in checks."""
    return CheckResult(
        check_name=R_RUN_CHECK,
        check_level="ETL",
        table="cdm",
        description="The official R Achilles and DataQualityDashboard must run (quality.require_r_dqd), "
        f"but did not: {problem}",
        category="Conformance",
        subcategory="Completeness of checks",
        severity="fatal",
        failed=True,
        error=clip(problem, 1000),
    )


def merge_results(builtin: list[CheckResult], dqd: list[CheckResult]) -> list[CheckResult]:
    """All DQD results plus the built-in results DQD does not cover.

    The built-in engine's "not implemented" placeholders and per-table field summaries are dropped,
    and so is any built-in result for a check DQD also ran (same check, table, field and concept),
    so each check is counted once and the official DQD result wins.
    """
    def key(r: CheckResult) -> tuple[str, str, str, int | None]:
        return (r.check_name, r.table, r.field or "", r.concept_id)

    covered = {key(r) for r in dqd}
    keep = [
        r
        for r in builtin
        if key(r) not in covered and r.check_name != FIELD_SUMMARY and NOT_IMPLEMENTED not in r.description
    ]
    return keep + dqd

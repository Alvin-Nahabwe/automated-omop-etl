"""Command-line interface: ``omop-agent <command>``."""

from __future__ import annotations

import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer.core import TyperGroup

from .config import load_config
from .fsutil import UnreadableFile


class _Commands(TyperGroup):
    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except UnreadableFile as e:  # whichever command read it
            console.print(str(e), style="red", highlight=False, markup=False)
            raise typer.Exit(1) from None


app = typer.Typer(
    cls=_Commands,
    add_completion=False,
    pretty_exceptions_show_locals=False,  # a frame's locals can hold a key or a connection string
    no_args_is_help=True,
    help="AI agent for automated OMOP CDM ETL: profile -> design -> map vocabularies -> build -> check/repair -> report.",
)
console = Console()

ConfigOpt = typer.Option(Path("omop_agent.yaml"), "--config", "-c", help="Project config file.")


@contextmanager
def _exclusive(p):
    """Hold the project's run lock (shared with the web app) while a stage changes the workspace."""
    import psycopg

    from .etl.runner import server_error
    from .llm import LLMCredentialsRefused, ToolStopped
    from .pipeline import PipelineStopped, StepNeeded
    from .runlock import RunInProgress, run_lock

    stack = ExitStack()
    try:
        stack.enter_context(run_lock(p.ws, f"command line, pid {os.getpid()}"))
    except RunInProgress as e:
        console.print(f"[red]Not started: {e}.[/]")
        p.close()
        raise typer.Exit(3)
    with stack:
        try:
            yield
        except PipelineStopped as e:
            console.print(f"[yellow]{e}[/]")
            p.close()
            raise typer.Exit(2)
        except psycopg.errors.LockNotAvailable as e:  # a lock_timeout of the role or the server (design/validate.py)
            console.print(f"[red]{escape(server_error(e))}[/]", highlight=False)
            p.close()
            raise typer.Exit(1)
        except (StepNeeded, UnreadableFile) as e:
            console.print(f"[red]{escape(str(e))}[/]", highlight=False)
            p.close()
            raise typer.Exit(1)
        except (LLMCredentialsRefused, ToolStopped) as e:  # the stage is normally marked failed and audited already
            console.print(f"[red]{escape(str(e))}[/]", highlight=False)
            p.close()
            raise typer.Exit(1)


def _show_people(cfg, ws) -> bool:
    """Print how each table leads to a person, and have the warnings accepted one by one."""
    from .people import PersonLink
    from .people_review import build_review, serious_warnings

    review = build_review(cfg, ws)
    assert review is not None  # the gate asks only once the source is staged
    table = Table("table", "rows", "link")
    for t, link in review["links"].items():
        table.add_row(escape(t), f"{review['rows'].get(t, 0):,}", escape(PersonLink.model_validate(link).describe()))
    console.print(table)
    for w in review["warnings"]:
        if not w["serious"]:
            console.print(f"  note: {w['text']}", highlight=False, markup=False)
    for text in serious_warnings(review):
        console.print(f"  ! {text}", style="yellow", highlight=False, markup=False)
        if not typer.confirm("Have you checked this, and is the link right?", default=False):
            console.print(f"Change the link in {ws.root / 'people.yaml'} and run again.", highlight=False, markup=False)
            return False
    return True


def _pipeline(config: Path, mode: str = "stage"):
    """A Pipeline whose review gates behave as ``mode`` says:

    * ``interactive`` (``omop-agent run``): ask at the terminal; a yes is recorded as an approval
      by the logged-in user, and an artifact already approved as it is now passes without asking;
    * ``recorded`` (``run --recorded-approvals``): pass only with a recorded approval;
    * ``skip`` (``run --yes``): do not stop (and say so in the audit log and report);
    * ``stage`` (single stage commands): the design and mapping gates are not checked (the stage is
      an explicit action and its output is reviewed afterwards), but data goes to the model only after
      a recorded privacy review.

    * ``demo`` (``omop-agent demo``): as ``skip``, and the demo confirms the links of the data it made.

    In every other mode the links from each table to a person must have been confirmed (Pipeline._people_gate).
    """
    import getpass

    from .approvals import GATE_PHRASES, GATES, ApprovalConflict, gate_state, record_approval, recorded_approver
    from .pipeline import RECORDED_GATES, Pipeline, auto_approve

    cfg = load_config(config)
    p = Pipeline(cfg, log=lambda m: console.print(m, highlight=False))
    recorded = recorded_approver(p.ws)

    def interactive(stage: str, message: str, paths: list[str]) -> bool:
        state = gate_state(p.ws, stage) if stage in GATES else None
        if state is not None and state.current:
            return True
        console.print(f"\n[bold yellow]Review: {GATES.get(stage, stage)}[/] {message}")
        for path in paths:
            console.print(f"  • {path}")
        if state is not None and state.reasons:
            console.print(f"The earlier approval no longer holds: {'; '.join(state.reasons)}.", highlight=False, markup=False)
        if stage == "people" and not _show_people(p.cfg, p.ws):
            return False
        if not typer.confirm(f"Approve the {GATE_PHRASES.get(stage, stage)} and continue?", default=False):
            return False
        if stage in GATES:
            try:  # the approval is of what was checked before the prompt (the design), not of an edit since
                expected = p.checked_design_digest if stage == "design" else state.digest if state else None
                record_approval(p.ws, stage, f"{getpass.getuser()} (terminal)", expected_digest=expected,
                                accept_warnings=stage == "people")  # accepted at the prompt (_show_people)
            except ApprovalConflict:
                console.print(f"[yellow]The {GATE_PHRASES.get(stage, stage)} changed while you were reviewing it, so "
                              "it was not approved. Run again to check it and review it as it is now.[/]")
                return False
        return True

    def stage_command(stage: str, message: str, paths: list[str]) -> bool:
        return recorded(stage, message, paths) if stage in RECORDED_GATES else True

    def demo(stage: str, message: str, paths: list[str]) -> bool:
        if stage == "people":  # the demo made the data, so it knows who each row belongs to
            record_approval(p.ws, stage, "omop-agent demo (synthetic data it generated)")
        return True

    interactive.mode, demo.mode, stage_command.mode = "interactive", "skip", "stage"  # type: ignore[attr-defined]
    interactive.confirms_people = demo.confirms_people = True  # type: ignore[attr-defined]
    p.approver = {"interactive": interactive, "recorded": recorded, "skip": auto_approve, "stage": stage_command,
                  "demo": demo}[mode]
    return p


@app.command()
def init(
    directory: Path = typer.Argument(Path("."), help="Where to write omop_agent.yaml."),
    name: str = typer.Option("my-omop-project", help="Project name."),
    source_type: str = typer.Option("csv", help="csv or database."),
    source: str = typer.Option("./data", help="CSV directory, or SQLAlchemy URL for a database source."),
    db_url: Optional[str] = typer.Option(
        None,
        help="Target PostgreSQL URL (${VAR} / ${VAR:-default} are read from the environment). Default: "
        "${OMOP_AGENT_DB_URL} when that variable is set (as in the Docker bundle), else a local server.",
    ),
    athena_dir: str = typer.Option("./vocab", help="Unzipped Athena vocabulary download."),
    schema_prefix: Optional[str] = typer.Option(
        None, help="Prefix of this project's database schemas (<prefix>_cdm, ...). Default: the directory name.",
    ),
) -> None:
    """Write a starter omop_agent.yaml."""
    import os
    import re

    prefix = schema_prefix or re.sub(r"[^a-z0-9]+", "_", directory.resolve().name.lower()).strip("_")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", prefix or ""):
        prefix = f"p_{prefix}"[:40].rstrip("_") if prefix else "omop"
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", prefix):
        raise typer.BadParameter("--schema-prefix: lower-case letters, digits and _, starting with a letter")

    if db_url is None:
        db_url = (
            "${OMOP_AGENT_DB_URL}" if os.environ.get("OMOP_AGENT_DB_URL")
            else "postgresql://${PGUSER:-postgres}:${PGPASSWORD:-}@localhost:5432/omop"
        )
    source_type = source_type.strip().lower()
    if source_type not in {"csv", "database"}:
        raise typer.BadParameter("--source-type must be 'csv' or 'database'")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "omop_agent.yaml"
    if path.exists():
        raise typer.BadParameter(f"{path} already exists")

    def q(value: str) -> str:  # a YAML-safe (JSON) double-quoted scalar
        return json.dumps(value, ensure_ascii=False)

    src = (
        f"  type: csv\n  path: {q(source)}\n"
        "  # Missing-value markers staged as NULL (default for CSV files: NA, NULL, \\N and .); [] keeps them.\n"
        "  # na_values: [\"NA\", \"NULL\", '\\N', \".\"]\n"
        if source_type == "csv"
        else f"  type: database\n  url: {q(source)}\n  schema: public\n"
        "  # Values to store as NULL when staging (none by default for a database source).\n"
        "  # na_values: [\"NA\"]\n"
    )
    path.write_text(
        f"""# omop-agent project configuration. ${{VAR}} and ${{VAR:-default}} are read from the environment.
name: {q(name)}
workdir: ./work

source:
{src}
target:
  url: {q(db_url)}
  # Schemas are named after the project so several projects can share one database.
  cdm_schema: {prefix}_cdm
  vocab_schema: {prefix}_cdm   # the OHDSI convention: vocabulary tables live in the CDM schema
  staging_schema: {prefix}_src
  etl_schema: {prefix}_etl
  results_schema: {prefix}_results
  # etl_role: omop_etl        # optional least-privilege role for running the generated SQL

vocabulary:
  athena_dir: {q(athena_dir)}

llm:
  # A self-hosted open-weight model behind an OpenAI-compatible server (see docs/local-llm.md):
  # llama.cpp's llama-server (default URL below), Ollama (http://127.0.0.1:11434/v1) or vLLM.
  provider: openai_compatible  # openai_compatible | replay | none
  base_url: ${{OMOP_AGENT_LLM_URL:-http://127.0.0.1:8080/v1}}
  model: ${{OMOP_AGENT_LLM_MODEL:-gpt-oss-120b}}   # the name the server knows the model by
  # Until this says true, a reviewer approves what is sent to the model (the privacy review), and
  # other projects' remembered source text is kept out of prompts. Set it true only when the model
  # itself runs on infrastructure you control: not when a local address forwards to a remote model
  # (an SSH tunnel, a gateway or VPN, an Ollama ":cloud" model).
  # on_premises: true
  # A key for the model server (OMOP_AGENT_LLM_API_KEY) is sent only over https or over http to this
  # machine. The bundle's "llm" service is another host on the compose network, reached over http:
  # uncomment this only for a server you control on a network you trust.
  # allow_http_key: true
  reasoning_effort: medium     # gpt-oss: low | medium (its default) | high
  # timeout_seconds: 3600      # CPU inference is slow; one call may take minutes
  # record_dir: ./recordings   # save live answers for offline replay

privacy:
  min_cell_count: 5            # values that fewer different people have never reach the LLM or a viewer
  send_values_to_llm: true
  pii_columns: []              # extra "table.column" identifiers to withhold

mapping:
  auto_approve_confidence: 0.9
  use_unchecked_in_etl: true
  # Mappings people approved, shared by the projects on this server that name the same file: reused
  # for the same terms and shown to the model for similar ones (docs/local-llm.md). Uncomment to use it.
  # memory_path: ${{OMOP_AGENT_MAPPING_MEMORY:-~/.omop-agent/mapping_memory.sqlite}}

quality:
  max_repair_iterations: 3
  blocking_severities: [fatal]
  # The official R Achilles + DataQualityDashboard: on in the omop-agent R image (Dockerfile.r).
  use_r_dqd: ${{OMOP_AGENT_USE_R_DQD:-false}}
  require_r_dqd: ${{OMOP_AGENT_REQUIRE_R_DQD:-false}}   # fail the gate if R cannot run

cdm_source:
  cdm_source_name: {q(name)}
  cdm_source_abbreviation: {q(name[:25])}
  cdm_holder: ""
  source_description: ""
  # The date of the data extract: observation periods still open (no exit date) end on it.
  # Unset, the build derives it from the exit dates and reports it (etlSourceReleaseDate).
  # source_release_date: 2024-06-30

etl:
  # The site's time zone. Set it when times carry an offset or 'Z' (e.g. ODK submission times):
  # they are then converted to it. Unset, an offset is ignored and the time is kept as written.
  # timezone: Africa/Nairobi
  # Dates with an unknown day or month (00, 97-99), other than birth and death dates:
  # widest = start dates take the first day, end dates the last, other dates the 15th; reject = NULL.
  partial_dates: widest
"""
    )
    load_config(path)  # fail now, not on the first command, if the file is not valid
    console.print(f"Wrote {path}")


@app.command()
def run(
    config: Path = ConfigOpt,
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't stop at review gates."),
    fresh: bool = typer.Option(False, help="Start over: re-stage, re-profile, redraft and remap everything."),
    redesign: bool = typer.Option(False, help="Redraft the ETL spec (the current one is backed up)."),
    remap: bool = typer.Option(False, help="Map every source code again instead of keeping reviewed decisions."),
    recorded_approvals: bool = typer.Option(
        False,
        "--recorded-approvals",
        help="Don't ask at review gates: continue only where a reviewer has approved the current "
        "artifacts (in the web app or with `omop-agent approve`), otherwise stop.",
    ),
) -> None:
    """Run the whole pipeline (stops for review after design and mapping unless --yes).

    Re-running resumes: existing artifacts, including a hand-edited etl_spec.yaml and reviewed
    mappings, are kept unless --fresh / --redesign / --remap say otherwise."""
    from .pipeline import PipelineStopped, SpecInvalid

    if yes and recorded_approvals:
        raise typer.BadParameter("use either --yes or --recorded-approvals, not both")
    p = _pipeline(config, "skip" if yes else "recorded" if recorded_approvals else "interactive")
    with _exclusive(p):
        try:
            report = p.run_all(fresh=fresh, redesign=redesign, remap=remap)
        except PipelineStopped as e:
            console.print(f"[yellow]{e}[/]")
            raise typer.Exit(2)
        except SpecInvalid as e:
            console.print(f"[red]{escape(str(e))}[/]", highlight=False)
            raise typer.Exit(1)
        console.print(f"\n[bold {'green' if report.passed else 'red'}]{'PASSED' if report.passed else 'FAILED'}[/] -> {p.ws.report_html}")
        raise typer.Exit(0 if report.passed else 1)


@app.command()
def profile(
    config: Path = ConfigOpt,
    restage: bool = typer.Option(False, help="Copy the source again, also when an earlier run stopped for the links "
                                             "to a person to be confirmed."),
) -> None:
    """Stage the source data and write the scan report (profile.md).

    Stops until someone has confirmed how each table leads to a person (`omop-agent approve people`);
    then run it again."""
    p = _pipeline(config)
    with _exclusive(p):
        try:
            p.stage_and_profile(restage=True if restage else None)
        finally:
            p.close()


@app.command()
def annotate(config: Path = ConfigOpt) -> None:
    """Ask the LLM to interpret the profile (annotations.json)."""
    p = _pipeline(config)
    with _exclusive(p):
        try:
            p.annotate()
        finally:
            p.close()


@app.command("vocab-load")
def vocab_load(config: Path = ConfigOpt, force: bool = typer.Option(False, help="Reload even if the version matches.")) -> None:
    """Load the Athena vocabulary download."""
    p = _pipeline(config)
    with _exclusive(p):
        try:
            p.load_vocabulary(force=force)
        finally:
            p.close()


@app.command("vocab-download")
def vocab_download(
    config: Path = ConfigOpt,
    url_env: str = typer.Option("ATHENA_DOWNLOAD_URL", help="Environment variable holding Athena's download link."),
    dest: Optional[Path] = typer.Option(None, help="Where to unpack (default: vocabulary.athena_dir from the config)."),
) -> None:
    """Download and unpack the Athena bundle from the link Athena e-mailed you (the link is never printed)."""
    from .vocab.download import fetch_athena

    cfg = load_config(config)
    target = dest or cfg.vocabulary.athena_dir
    if target is None:
        raise typer.BadParameter("set vocabulary.athena_dir in the config or pass --dest")
    try:
        fetch_athena(Path(target), url_env, log=lambda m: console.print(m, highlight=False))
    except RuntimeError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    console.print(f"Next: omop-agent vocab-load -c {config}")


@app.command()
def design(config: Path = ConfigOpt) -> None:
    """Draft the ETL specification (etl_spec.yaml / etl_spec.md)."""
    from .pipeline import SpecInvalid

    p = _pipeline(config)
    with _exclusive(p):
        try:
            p.design()
        except SpecInvalid as e:  # the draft is kept; it has errors to fix before it can be reviewed
            console.print(f"[red]{escape(str(e))}[/]", highlight=False)
            raise typer.Exit(1)
        finally:
            p.close()


@app.command("map")
def map_codes(
    config: Path = ConfigOpt,
    remap: bool = typer.Option(False, help="Map every term again instead of keeping earlier/reviewed decisions."),
) -> None:
    """Evaluate the vocabulary and map source codes (mappings/*.csv)."""
    from .pipeline import SpecInvalid

    p = _pipeline(config)
    with _exclusive(p):
        try:
            p.map_vocabulary(remap=remap)
        except SpecInvalid as e:  # the spec has errors: nothing is mapped through it
            console.print(f"[red]{escape(str(e))}[/]", highlight=False)
            raise typer.Exit(1)
        finally:
            p.close()


@app.command("apply-mappings")
def apply_mappings(config: Path = ConfigOpt) -> None:
    """Load reviewed mappings/*.csv edits into source_to_concept_map."""
    p = _pipeline(config)
    with _exclusive(p):
        try:
            n = p.apply_reviewed_mappings()
            console.print(f"{n} mappings written")
        finally:
            p.close()


@app.command("mapping-memory")
def mapping_memory(config: Path = ConfigOpt) -> None:
    """Record this project's reviewed mappings in the shared mapping memory and show its size.

    Runs on its own whenever mappings are written (map, apply-mappings, run); use it after
    reviewing in a spreadsheet, or to see what the memory holds."""
    from .vocab.review import import_review

    p = _pipeline(config)
    try:
        memory = p.mapping_memory()
        if memory is None:
            console.print("No mapping memory: set mapping.memory_path in the project config.")
            raise typer.Exit(1)
        failed = False
        if p.ws.decisions_json.exists():
            n = p.remember_mappings(import_review(p.ws))
            if n is not None:
                console.print(f"recorded {n} reviewed mappings of this project")
            failed = n is None  # the pipeline's log above says why
        st = memory.stats()
        for text in (memory.warning, memory.notice):
            if text:
                console.print(f"[yellow]{escape(text)}[/]", highlight=False)
        console.print(f"{memory.path}: {st['mappings']} mappings to {st['concepts']} concepts "
                      f"from {st['projects']} project(s)")
        if failed:
            raise typer.Exit(1)
    finally:
        p.close()


@app.command()
def build(
    config: Path = ConfigOpt,
    repair: bool = typer.Option(True, help="Run quality checks and the repair loop after building."),
) -> None:
    """Compile the spec to SQL and load the CDM."""
    from .pipeline import SpecInvalid

    p = _pipeline(config)
    with _exclusive(p):
        try:
            if repair:
                report = p.build_check_repair()
                raise typer.Exit(0 if report.passed else 1)
            result = p.build()
            raise typer.Exit(0 if result.ok else 1)
        except SpecInvalid as e:
            console.print(f"[red]{escape(str(e))}[/]", highlight=False)
            raise typer.Exit(1)
        finally:
            p.close()


@app.command()
def check(config: Path = ConfigOpt) -> None:
    """Run the data-quality checks on the loaded CDM."""
    p = _pipeline(config)
    try:
        report = p.check()
        table = Table("check", "severity", "violated", "%", "threshold")
        for r in report.failed()[:40]:
            table.add_row(r.key, r.severity, str(r.num_violated_rows), f"{100 * r.pct_violated_rows:.1f}", f"{r.threshold_pct:g}")
        if report.failed():
            console.print(table)
        raise typer.Exit(0 if report.passed else 1)
    finally:
        p.close()


@app.command()
def report(
    config: Path = ConfigOpt,
    shareable: bool = typer.Option(
        True, help="Also write report.shareable.* (for readers outside the review: rare source values and free texts withheld)."
    ),
) -> None:
    """Write the inspection report (report.md / report.html)."""
    p = _pipeline(config)
    try:
        p.report(shareable=shareable)
    finally:
        p.close()


@app.command()
def status(config: Path = ConfigOpt) -> None:
    """Show stage status and the review gates."""
    cfg = load_config(config)
    from .approvals import GATES, gate_state
    from .workspace import Workspace

    ws = Workspace(cfg.workdir)
    table = Table("stage", "status", "at")
    for stage, info in ws.state().get("stages", {}).items():
        table.add_row(stage, info.get("status", ""), info.get("at", ""))
    console.print(table)
    from .privacy_review import not_needed_reason, refresh, sends_to_llm

    from . import people_review

    try:
        people_review.refresh(cfg, ws)
    except ValueError as e:
        console.print(f"! {e}", style="red", highlight=False, markup=False)
    if sends_to_llm(cfg):
        refresh(cfg, ws)
    gates = Table("review gate", "state", "approved by", "at")
    for stage in GATES:
        if stage == "privacy" and not sends_to_llm(cfg):
            gates.add_row(stage, f"not needed: {not_needed_reason(cfg)}", "", "")
            continue
        g = gate_state(ws, stage)
        a = g.approval
        gates.add_row(stage, g.label, a.by if a else "", a.at.isoformat(timespec="seconds") if a else "")
    console.print(gates)
    _print_old_prompts(ws)
    _print_llm_location(cfg)


def _print_old_prompts(ws) -> None:
    from .old_prompts import find, notice

    if n := len(find(ws)):
        console.print(f"! {notice(n)}", style="yellow", highlight=False, markup=False)


@app.command("old-prompts")
def old_prompts(
    delete: bool = typer.Option(False, "--delete", help="Delete the listed files, after asking."),
    config: Path = ConfigOpt,
) -> None:
    """List what earlier versions wrote for the model, and delete it on request.

    Those versions counted rows, not people, so these files can hold values that only one person has. A
    run makes again what it needs of them."""
    from .old_prompts import find, kept, not_looked_at
    from .runlock import RunInProgress, run_lock
    from .workspace import Workspace

    def say(text: str, **kw) -> None:
        console.print(text, highlight=False, markup=False, soft_wrap=True, **kw)

    cfg = load_config(config)
    ws = Workspace(cfg.workdir)
    files = find(ws)
    if files:
        say(f"{len(files)} file(s) in {ws.root} written by a count of rows, not of people, or unreadable:")
        for p in files:
            say(f"  {p.relative_to(ws.root)}")
    elif not not_looked_at(ws):
        say(f"No files in {ws.root} were written for the model by an earlier version.")
    if skipped := not_looked_at(ws):
        say(f"Not looked at, because each is a symbolic link: {', '.join(skipped)}. Check where they lead yourself.")
    if files and delete and typer.confirm(f"Delete these {len(files)} files? They cannot be brought back.", default=False):
        try:
            with run_lock(ws, f"command line, pid {os.getpid()}"):
                files = [p for p in files if p in set(find(ws))]  # a run since the question may have replaced some
                for p in files:
                    p.unlink()
        except RunInProgress as e:
            say(f"Not deleted: {e}.", style="red")
            raise typer.Exit(3)
        ws.audit("old_prompts_deleted", files=len(files))
        say(f"Deleted {len(files)} file(s). Backups of this folder may still hold them.")
    elif files:
        say("Nothing was deleted." if delete else "Delete them with `omop-agent old-prompts --delete`.")
    if rest := kept(ws):
        names = sorted({str(p.relative_to(ws.root)) for p in rest if p.parent == ws.root}
                       | {f"{p.parent.relative_to(ws.root)}/" for p in rest if p.parent != ws.root})
        say(f"Not listed above and not deleted by this command, but possibly holding values of single people: "
            f"{', '.join(names)}. A run uses them, or they record what was done. The web app does not show such values "
            "in them to viewers.")
    if cfg.llm.record_dir:
        say(f"The model's recorded answers in {cfg.llm.record_dir} (llm.record_dir) are not looked at.")
    if ws.root.stat().st_mode & 0o077:
        say(f"Other accounts of this server may be able to open the folder. To close it: chmod 700 {ws.root}")


def _print_llm_location(cfg) -> None:
    """Whether the model server is declared on premises, and any reason to doubt that (advisory)."""
    from .privacy_review import declare_hint, on_premises_warnings

    for warning in on_premises_warnings(cfg):
        console.print(f"! {warning}", style="yellow", highlight=False, markup=False)
    hint = declare_hint(cfg)
    if hint:
        console.print(hint, highlight=False, markup=False)


@app.command()
def approve(
    stage: str = typer.Argument(
        ..., help="people (how each table leads to a person), privacy (what is sent to the model), design (the ETL "
        "spec), codes (the source codes sent for mapping) or vocab_map (the code mappings)."
    ),
    by: str = typer.Option(..., "--by", help="Reviewer's name, recorded with the approval."),
    note: str = typer.Option("", help="Optional comment kept with the approval."),
    accept_warnings: bool = typer.Option(
        False, "--accept-warnings", help="people: the warnings about the links have been checked and do not apply."),
    config: Path = ConfigOpt,
) -> None:
    """Record that a reviewer approved what one of the review gates shows.

    Check the artifact first: work/people_review.md, work/privacy_review.md, work/etl_spec.md,
    work/codes_review.md or work/mappings/*.csv.
    `omop-agent run --recorded-approvals` (and runs started from the web app) continue past a
    review gate only while what was approved is unchanged."""
    from . import people_review
    from .approvals import GATES, ApprovalConflict, WarningsNotAccepted, record_approval
    from .privacy_review import REVIEW_MD, not_needed_reason, refresh, sends_to_llm
    from .workspace import Workspace

    stage = {"mappings": "vocab_map", "spec": "design"}.get(stage, stage)
    if stage not in GATES:
        raise typer.BadParameter(f"stage must be one of: {', '.join(GATES)}")
    cfg = load_config(config)
    ws = Workspace(cfg.workdir)
    if stage == "privacy" and not sends_to_llm(cfg):
        console.print(f"Not needed: {not_needed_reason(cfg)}.", highlight=False, markup=False)
        return
    try:
        if stage == "privacy" and refresh(cfg, ws) is not None:
            console.print(f"Approving {ws.root / REVIEW_MD} as it is now (rebuilt from the current profile and settings).")
        if stage == "people":
            people_review.refresh(cfg, ws)
        if stage == "design" and ws.spec_yaml.exists():  # a design with errors passes no review
            from .design.gate import approve_design
            from .runlock import RunInProgress
            from .web.jobs import JobStore

            try:
                if JobStore(ws).active() is not None:  # a web run queued, not holding the run lock yet
                    raise RunInProgress("a run of this project is in progress")
                check, a = approve_design(cfg, ws, by, note, holder=f"command line approval, pid {os.getpid()}")
            except RunInProgress as e:
                console.print(f"[red]Not approved: {escape(str(e))}. Approve it when the run has finished.[/]")
                raise typer.Exit(3)
            if a is None:
                fix = f"edit {ws.spec_yaml} and approve it again, or redraft it with `omop-agent run --redesign`."
                console.print(f"[red]{escape(check.message(fix))}[/]", highlight=False)
                raise typer.Exit(1)
        else:
            a = record_approval(ws, stage, by, note, accept_warnings=accept_warnings)
    except WarningsNotAccepted as e:
        console.print(f"Not confirmed. {e}", style="red", highlight=False, markup=False)
        console.print(f"Change the link in {ws.root / 'people.yaml'}, or confirm it with --accept-warnings if the "
                      "warning does not apply.", highlight=False, markup=False)
        raise typer.Exit(1)
    except ValueError as e:
        console.print(f"Not approved: {e}", style="red", highlight=False, markup=False)
        raise typer.Exit(1)
    except ApprovalConflict:
        console.print(f"[red]{ws.spec_yaml} changed while it was being checked. Approve it again.[/]")
        raise typer.Exit(1)
    except FileNotFoundError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    console.print(f"{GATES[stage]} approved by {a.by} at {a.at.isoformat(timespec='seconds')}")


@app.command()
def demo(
    directory: Path = typer.Argument(Path("omop-demo"), help="Where to create the demo project."),
    db_url: str = typer.Option(..., "--db-url", envvar="OMOP_AGENT_DB_URL", help="PostgreSQL URL (schemas demo_* are created)."),
    provider: str = typer.Option("replay", help="replay (offline, recorded answers) or openai_compatible (a local model server, see --llm-url)."),
    llm_url: str = typer.Option("http://127.0.0.1:8080/v1", "--llm-url", help="openai_compatible: the model server's URL."),
    llm_model: str = typer.Option("gpt-oss-120b", "--llm-model", help="openai_compatible: the served model's name."),
    people: int = typer.Option(1500, help="Synthetic population size."),
    schema_prefix: str = typer.Option("demo", help="Schemas are named <prefix>_cdm, <prefix>_vocab, ..."),
    run_pipeline: bool = typer.Option(True, "--run/--no-run", help="Run the pipeline after creating the project."),
) -> None:
    """Create and run a demo on synthetic HDSS + clinic data with a synthetic vocabulary."""
    from .demo import create_demo_project

    cfg_path = create_demo_project(
        directory, db_url, provider=provider, n_people=people, schema_prefix=schema_prefix,
        llm_url=llm_url, llm_model=llm_model,
    )
    console.print(f"Demo project written to {directory} (config {cfg_path})")
    if run_pipeline:
        from .pipeline import SpecInvalid

        p = _pipeline(cfg_path, "demo")
        with _exclusive(p):
            try:
                report = p.run_all(fresh=True)
            except SpecInvalid as e:  # a live model's design with errors stops at the design gate
                console.print(f"[red]{escape(str(e))}[/]", highlight=False)
                raise typer.Exit(1)
        console.print(f"\n[bold {'green' if report.passed else 'red'}]{'PASSED' if report.passed else 'FAILED'}[/] -> {p.ws.report_html}")
        raise typer.Exit(0 if report.passed else 1)


DataDirOpt = typer.Option(
    Path("omop-agent-data"), "--data-dir", envvar="OMOP_AGENT_DATA",
    help="Where the web app keeps its accounts, session key and sign-in log.",
)


@app.command()
def serve(
    projects: Path = typer.Option(
        Path("projects"), "--projects", envvar="OMOP_AGENT_PROJECTS",
        help="Directory with one sub-directory (containing omop_agent.yaml) per project.",
    ),
    data_dir: Path = DataDirOpt,
    host: str = typer.Option("127.0.0.1", help="Address to listen on. Put a TLS reverse proxy in front for network use."),
    port: int = typer.Option(8000, help="Port to listen on."),
    secure_cookies: bool = typer.Option(
        False, "--secure-cookies/--no-secure-cookies", envvar="OMOP_AGENT_SECURE_COOKIES",
        help="Send the session cookie over HTTPS only (turn on when served behind HTTPS).",
    ),
    session_hours: float = typer.Option(8, envvar="OMOP_AGENT_SESSION_HOURS", help="Sign users out after this long."),
    forwarded_allow_ips: str = typer.Option(
        "127.0.0.1", envvar="FORWARDED_ALLOW_IPS",
        help="Reverse proxies trusted to report the client address (X-Forwarded-For).",
    ),
) -> None:
    """Start the review web app: review the ETL design and code mappings, run the pipeline, read reports."""
    import os

    try:
        import uvicorn

        from .web.app import create_app
    except ImportError as e:
        console.print(f"[red]The web app needs extra packages ({e.name}): pip install 'omop-agent[web]'[/]")
        raise typer.Exit(1)
    from .web.security import SecretKeyError, warnings_to_stderr
    from .web.users import UserError, UserStore

    warnings_to_stderr()
    try:
        web = create_app(
            projects, data_dir, secure_cookies=secure_cookies, session_hours=session_hours,
            secret_key=os.environ.get("OMOP_AGENT_WEB_SECRET"),
        )
    except (SecretKeyError, UserError) as e:
        console.print(f"[red]{escape(str(e))}[/]", highlight=False, soft_wrap=True)
        raise typer.Exit(1)
    try:
        no_accounts = not UserStore(data_dir).list()
    except UserError as e:
        console.print(f"[red]{escape(str(e))}[/]", highlight=False, soft_wrap=True)
        raise typer.Exit(1)
    if no_accounts:
        console.print(f"[yellow]No accounts yet. Create one: omop-agent users add NAME --role operator --data-dir {data_dir}[/]")
    console.print(f"Serving projects from {projects.resolve()} on http://{host}:{port}")
    uvicorn.run(
        web, host=host, port=port, proxy_headers=True, forwarded_allow_ips=forwarded_allow_ips,
        server_header=False, log_level="info",
    )


users_app = typer.Typer(no_args_is_help=True, help="Manage the web app's accounts (run on the server).")
app.add_typer(users_app, name="users")


def _password(password_stdin: bool) -> str:
    import sys

    if password_stdin:
        return sys.stdin.readline().rstrip("\n")
    return typer.prompt("Password", hide_input=True, confirmation_prompt=True)


def _users(data_dir: Path):
    from .web.security import warnings_to_stderr
    from .web.users import UserStore

    warnings_to_stderr()
    return UserStore(data_dir)


def _user_change(fn, *args) -> None:
    from .web.users import UserError

    try:
        user = fn(*args)
    except UserError as e:
        console.print(f"[red]{escape(str(e))}[/]", highlight=False, soft_wrap=True)
        raise typer.Exit(1)
    if user is not None:
        console.print(f"{user.name}: {user.role}{'' if user.active else ' (disabled)'}")


@users_app.command("add")
def users_add(
    name: str = typer.Argument(..., help="Sign-in name (lower case)."),
    role: str = typer.Option("reviewer", help="viewer, reviewer or operator."),
    full_name: str = typer.Option("", help="Name shown in the app and on approvals."),
    password_stdin: bool = typer.Option(False, help="Read the password from standard input instead of prompting."),
    data_dir: Path = DataDirOpt,
) -> None:
    """Create an account."""
    _user_change(_users(data_dir).add, name, _password(password_stdin), role, full_name)


@users_app.command("list")
def users_list(data_dir: Path = DataDirOpt) -> None:
    """List the accounts."""
    from .web.users import UserError

    table = Table("name", "full name", "role", "active", "created")
    try:
        accounts = _users(data_dir).list()
    except UserError as e:
        console.print(f"[red]{escape(str(e))}[/]", highlight=False, soft_wrap=True)
        raise typer.Exit(1)
    for u in accounts:
        table.add_row(u.name, u.full_name, u.role, "yes" if u.active else "no", u.created_at)
    console.print(table)


@users_app.command("passwd")
def users_passwd(
    name: str,
    password_stdin: bool = typer.Option(False, help="Read the password from standard input instead of prompting."),
    data_dir: Path = DataDirOpt,
) -> None:
    """Set a new password (signs the account out everywhere)."""
    _user_change(_users(data_dir).set_password, name, _password(password_stdin))


@users_app.command("set-role")
def users_set_role(name: str, role: str = typer.Argument(..., help="viewer, reviewer or operator."), data_dir: Path = DataDirOpt) -> None:
    """Change an account's role (signs it out everywhere)."""
    _user_change(_users(data_dir).set_role, name, role)


@users_app.command("disable")
def users_disable(name: str, data_dir: Path = DataDirOpt) -> None:
    """Disable an account (signs it out at once; its approvals stay in the audit trail)."""
    _user_change(_users(data_dir).set_active, name, False)


@users_app.command("enable")
def users_enable(name: str, data_dir: Path = DataDirOpt) -> None:
    """Re-enable a disabled account."""
    _user_change(_users(data_dir).set_active, name, True)


@app.command("llm-check")
def llm_check(
    config: Path = ConfigOpt,
    schemas: bool = typer.Option(True, "--schemas/--no-schemas", help="Check that the server accepts every answer schema."),
) -> None:
    """Check that the configured model answers as the pipeline needs (synthetic prompts, no project data)."""
    from .llm import make_llm
    from .llm.check import run_checks

    cfg = load_config(config)
    llm = make_llm(cfg.llm)
    from .privacy_review import destination

    where = f" at {destination(cfg)}" if cfg.llm.provider == "openai_compatible" else ""
    console.print(f"Checking {cfg.llm.provider} / {llm.model}{where} (CPU models can take minutes per answer) ...")
    _print_llm_location(cfg)
    report = run_checks(llm, schemas=schemas)
    table = Table("check", "result", "seconds", "detail")
    for c in report.checks:
        table.add_row(c.name, "[green]ok[/]" if c.ok else "[red]failed[/]", f"{c.seconds:.1f}", c.detail)
    console.print(table)
    raise typer.Exit(0 if report.ok else 1)


@app.command("show-spec")
def show_spec(config: Path = ConfigOpt) -> None:
    """Print the current ETL spec summary."""
    cfg = load_config(config)
    from .models import ETLSpec
    from .workspace import Workspace

    ws = Workspace(cfg.workdir)
    spec = ws.load_yaml(ws.spec_yaml, ETLSpec)
    console.print_json(json.dumps({m.target_table: m.source.table for m in spec.table_mappings}))


def main(argv: Optional[list[str]] = None) -> None:
    app(argv)


if __name__ == "__main__":
    main()

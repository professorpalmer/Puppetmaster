"""``puppetmaster flow``: start a graph once, wake on done, gate or stuck.

The CLI and the MCP ``puppetmaster_flow`` tool share :func:`flow_action`, so
both surfaces return the same compact run summary.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

# Exit codes for scripts and background pilots.
EXIT_DONE, EXIT_PROBLEM, EXIT_USAGE, EXIT_RUNNING, EXIT_WAITING = 0, 1, 2, 3, 4


def add_flow_parser(subcommands: Any) -> None:
    flow = subcommands.add_parser(
        "flow",
        help=(
            "Run a flow graph: write one graph, start it, and be woken only when it "
            "finishes, gets stuck, or waits at a gate."
        ),
    )
    actions = flow.add_subparsers(dest="flow_action", required=True)

    def with_cwd(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("--cwd", help="Workspace whose state holds the run (default: current directory).")
        return parser

    with_cwd(actions.add_parser("validate", help="Check a graph without running it.")).add_argument("graph")
    with_cwd(actions.add_parser("save", help="Save a graph under its id for reuse.")).add_argument("graph")

    run = with_cwd(actions.add_parser("run", help="Start a run in the background (or --foreground)."))
    run.add_argument("graph", help="Graph JSON file, saved graph id, or - for stdin.")
    run.add_argument("--input", default="", help="The run's {{input}}.")
    run.add_argument("--input-file", help="Read {{input}} from a file.")
    run.add_argument("--continue", dest="continue_from",
                     help="Continue a prior run: its nodes resume their own sessions with this input.")
    run.add_argument("--wait", action="store_true", help="Block until the run wakes the pilot.")
    run.add_argument("--timeout", type=float, default=0.0, help="With --wait: give up after N seconds.")
    run.add_argument("--foreground", action="store_true", help="Walk in this process instead of a detached one.")
    run.add_argument("--worker-mode", choices=["subprocess", "inline"], default=None,
                     help="inline (default): workers run as threads in the walker. subprocess: one process per worker.")

    status = with_cwd(actions.add_parser("status", help="Compact run summary."))
    status.add_argument("run_id")
    status.add_argument("--since", type=int, default=0, help="Only steps after this index.")

    wait = with_cwd(actions.add_parser("wait", help="Block until done, failed, stuck, waiting or interrupted."))
    wait.add_argument("run_id")
    wait.add_argument("--timeout", type=float, default=0.0)
    wait.add_argument("--since", type=int, default=0)

    resume = with_cwd(actions.add_parser("resume", help="Walk a run: answer a gate, resume, or restart."))
    resume.add_argument("run_id")
    resume.add_argument("--answer", help="Answer for the gate the run waits at.")
    resume.add_argument("--restart", action="store_true", help="Reopen a failed, stuck or stopped run.")
    resume.add_argument("--reset-loops", action="store_true", help="With --restart: reset loop budgets.")
    resume.add_argument("--extra-steps", type=int, default=0, help="With --restart: allow N more steps.")
    resume.add_argument("--background", action="store_true", help="Walk in a detached process.")

    with_cwd(actions.add_parser("stop", help="Stop a run and cut what it has in flight.")).add_argument("run_id")
    cut = with_cwd(actions.add_parser("cut", help="Fail the node in flight; its fail edges take over."))
    cut.add_argument("run_id")
    cut.add_argument("--reason", default="")
    claim = with_cwd(actions.add_parser(
        "claim", help="Claim shared paths the pilot writes while the run works in its checkout."))
    claim.add_argument("run_id")
    claim.add_argument("paths", nargs="+", help="Paths or globs relative to the checkout.")

    decisions = with_cwd(actions.add_parser(
        "decisions", help="The decisions the build workers of a run reported, widest scope first."))
    decisions.add_argument("run_id")
    decisions.add_argument("--markdown", action="store_true", help="Print a page to read, not JSON.")

    review = with_cwd(actions.add_parser(
        "review", help="Write the page for the person who signs a run: what is not verified, "
                       "the files to read first, the decisions, each hunk outside a pattern."))
    review.add_argument("run_id")
    review.add_argument("--markdown", action="store_true", help="Print the page, not the compact JSON.")

    signoff = with_cwd(actions.add_parser(
        "signoff", help="Record your verdict on the review page of a run. Refused when the "
                        "checkout changed after the page was written."))
    signoff.add_argument("run_id")
    signoff.add_argument("verdict", choices=["approve", "reject"])
    signoff.add_argument("--note", default="")

    listing = with_cwd(actions.add_parser("list", help="Recent runs."))
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--all", action="store_true", help="Include map item runs.")

    with_cwd(actions.add_parser("show", help="Full run record.")).add_argument("run_id")

    events = with_cwd(actions.add_parser(
        "events", help="Print a run's event log as JSON lines (read-only; never claims work)."))
    events.add_argument("run_id")
    events.add_argument("--since", type=int, default=0, help="Only events with seq above N.")
    events.add_argument("--follow", action="store_true",
                        help="Keep printing new events until the run ends (a gate keeps it open).")
    events.add_argument("--timeout", type=float, default=0.0, help="With --follow: stop after N seconds.")
    events.add_argument("--children", action="store_true",
                        help="Also print the events of map item runs, after their map step.")
    actions.add_parser("schema", help="Print the JSON Schema of a flow event.")
    check = with_cwd(actions.add_parser(
        "check-events", help="Check an events.jsonl file (or a run's log) against the schema."))
    check.add_argument("source", help="Path to a .jsonl file, or a flow run id.")
    compare = with_cwd(actions.add_parser(
        "compare", help="Compare runs of one flow: shape, revisits, cost and wall time."))
    compare.add_argument("run_ids", nargs="+", metavar="run_id",
                         help="Baseline run first; each other run is compared with it.")


def run_flow_command(args: argparse.Namespace, state_dir: Path) -> int:
    if args.flow_action == "events":
        return _print_events(args, Path(state_dir))
    params = {key: value for key, value in vars(args).items() if value is not None}
    try:
        if params.get("graph") == "-":
            params["graph"] = json.loads(sys.stdin.read())
        if params.get("input_file"):
            params["input"] = Path(params["input_file"]).read_text(encoding="utf-8")
        body, code = flow_action(state_dir, args.flow_action, params, backend=args.backend)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.flow_action == "decisions" and params.get("markdown"):
        from puppetmaster import decision_record

        sys.stdout.write(decision_record.render_markdown(body))
        return code
    if args.flow_action == "review" and params.get("markdown"):
        sys.stdout.write(Path(body["page"]).read_text(encoding="utf-8"))
        return code
    print(json.dumps(body, indent=2, default=str))
    return code


def flow_action(state_dir: Path, action: str, params: dict, *, backend: str = "sqlite",
                max_block_seconds: Optional[float] = None) -> tuple[dict, int]:
    """Run one flow action; returns ``(body, exit_code)``. Raises ValueError on bad input."""
    from puppetmaster import flow
    from puppetmaster.worker_fence import is_worker_process, nested_starts_allowed

    state_dir = Path(state_dir)
    if action in ("run", "resume") and is_worker_process() and not nested_starts_allowed():
        raise ValueError(
            "nested flow start refused (PUPPETMASTER_WORKER=1): this process is already a "
            "Puppetmaster worker. Override: PUPPETMASTER_ALLOW_NESTED=1"
        )
    if action == "claim" and is_worker_process():
        raise ValueError("a Puppetmaster worker cannot claim paths; claims are the pilot's own writes")
    base = params.get("cwd")
    if action in ("validate", "save", "run") and not params.get("graph"):
        raise ValueError(f"flow {action} needs a graph (a JSON file, a saved graph id, or the graph)")
    if action == "schema":
        from puppetmaster import flow_events

        return flow_events.schema(), EXIT_DONE
    if action == "check-events":
        return _check_events(state_dir, str(params.get("source") or ""))
    if action == "compare":
        from puppetmaster import flow_compare

        ids = [str(run_id) for run_id in params.get("run_ids") or []]
        if len(ids) < 2:
            raise ValueError("compare needs at least two run ids")
        return flow_compare.compare([flow.load_run(state_dir, run_id) for run_id in ids]), EXIT_DONE
    if action == "validate":
        problems = flow.validate_graph(flow.load_graph(state_dir, params["graph"], base=base))
        return {"valid": not problems, "problems": problems}, EXIT_DONE if not problems else EXIT_USAGE
    if action == "save":
        path = flow.save_graph(state_dir, flow.load_graph(state_dir, params["graph"], base=base))
        return {"saved": str(path)}, EXIT_DONE
    if action == "list":
        return {"runs": flow.list_runs(state_dir, int(params.get("limit") or 20),
                                       include_children=bool(params.get("all")))}, EXIT_DONE
    if action == "run":
        graph = flow.load_graph(state_dir, params["graph"], base=base)
        run = flow.new_run(state_dir, graph, str(params.get("input") or ""),
                           continue_from=params.get("continue_from"), cwd=params.get("cwd"),
                           backend=backend, worker_mode=params.get("worker_mode") or None)
        if params.get("foreground"):
            run = flow.walk(state_dir, run.run_id)
        else:
            flow.spawn_background_walk(state_dir, run.run_id)
            if params.get("wait"):
                run = flow.wait_for_event(state_dir, run.run_id,
                                          _block(params.get("timeout"), max_block_seconds))
            else:
                run = flow.load_run(state_dir, run.run_id)
        return _summary(state_dir, run), _exit(run.status)
    run_id = str(params.get("run_id") or "")
    if action == "status":
        run = flow.refresh_liveness(state_dir, run_id)
        return _summary(state_dir, run, since=int(params.get("since") or 0)), _exit(run.status)
    if action == "show":
        return flow.load_run(state_dir, run_id).to_dict(), EXIT_DONE
    if action == "decisions":
        from puppetmaster import decision_record

        return decision_record.report(flow.load_run(state_dir, run_id).results), EXIT_DONE
    if action == "review":
        from puppetmaster import flow_review

        run = flow.load_run(state_dir, run_id)
        if run.parent:
            raise ValueError(f"{run_id} is a map item run; review its top run {run.parent.get('run_id')}")
        return flow_review.write(state_dir, run), EXIT_DONE
    if action == "signoff":
        from puppetmaster import flow_review

        if params.get("answered_via") == "mcp":
            # The verdict is the person's. An agent that signs its own work is no review.
            raise ValueError(f"a sign-off is the person's own: they run "
                             f"`puppetmaster flow signoff {run_id} approve|reject` in a terminal")
        return flow_review.sign(state_dir, flow.load_run(state_dir, run_id), str(params.get("verdict") or ""),
                                by=f"cli:{flow._whoami() or 'unknown'}",
                                note=str(params.get("note") or "")), EXIT_DONE
    if action == "wait":
        run = flow.wait_for_event(state_dir, run_id, _block(params.get("timeout"), max_block_seconds))
        return _summary(state_dir, run, since=int(params.get("since") or 0)), _exit(run.status)
    if action == "resume":
        if params.get("background"):
            run, should_walk = flow.prepare_resume(
                state_dir, run_id, answer=params.get("answer"), restart=bool(params.get("restart")),
                reset_loops=bool(params.get("reset_loops")), extra_steps=int(params.get("extra_steps") or 0),
                answered_by=_answered_by(params))
            if should_walk:
                flow.spawn_background_walk(state_dir, run_id)
        else:
            run = flow.walk(state_dir, run_id, answer=params.get("answer"),
                            restart=bool(params.get("restart")),
                            reset_loops=bool(params.get("reset_loops")),
                            extra_steps=int(params.get("extra_steps") or 0),
                            answered_by=_answered_by(params))
        return _summary(state_dir, run), _exit(run.status)
    if action == "stop":
        run = flow.request_stop(state_dir, run_id)
        return _with_open_work(state_dir, run, _summary(state_dir, run)), _exit(run.status)
    if action == "cut":
        run = flow.cut_node(state_dir, run_id, str(params.get("reason") or ""))
        return _with_open_work(state_dir, run, _summary(state_dir, run)), _exit(run.status)
    if action == "claim":
        paths = params.get("paths")
        return {"run_id": run_id, "claims": flow.claim_paths(
            state_dir, run_id, [paths] if isinstance(paths, str) else list(paths or []))}, EXIT_DONE
    raise ValueError(f"unknown flow action {action!r}")


def _answered_by(params: dict) -> Optional[str]:
    """``<surface>:<login>`` of a gate answer, for the approval record."""
    if params.get("answer") is None:
        return None
    from puppetmaster.flow import _whoami

    return f"{params.get('answered_via') or 'cli'}:{_whoami() or 'unknown'}"


def _print_events(args: argparse.Namespace, state_dir: Path) -> int:
    from puppetmaster import flow, flow_events

    try:
        flow.load_run(state_dir, args.run_id)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    source = (flow_events.follow(state_dir, args.run_id, since=args.since, timeout=args.timeout)
              if args.follow else flow_events.read(state_dir, args.run_id, since=args.since))
    for event in source:
        _emit_line(event)
        if args.children:
            _emit_children(state_dir, event)
    return EXIT_DONE


def _emit_children(state_dir: Path, event: dict) -> None:
    """Each item run's log after its map step, down through nested maps."""
    from puppetmaster import flow_events

    if event.get("type") != "step":
        return
    for child in (event.get("children") or {}).values():
        if child:
            for item in flow_events.read(state_dir, child):
                _emit_line(item)
                _emit_children(state_dir, item)


def _emit_line(event: dict) -> None:
    sys.stdout.write(json.dumps(event, separators=(",", ":"), default=str) + "\n")
    sys.stdout.flush()


def _check_events(state_dir: Path, source: str) -> tuple[dict, int]:
    from puppetmaster import flow_events

    path = Path(source).expanduser()
    if not path.is_file():
        path = flow_events.events_path(state_dir, source)
        if not path.is_file():
            raise ValueError(f"no events file at {source!r} and no run with that id")
    lines = path.read_text(encoding="utf-8").split("\n")
    rows = flow_events.check_lines(lines)
    body = {"source": str(path), "events": sum(1 for line in lines if line.strip()),
            "valid": not rows, "problems": rows[:50]}
    return body, EXIT_DONE if not rows else EXIT_USAGE


def _summary(state_dir: Path, run: Any, since: int = 0) -> dict:
    from puppetmaster import flow

    body = flow.run_summary(run, since=since)
    body["state_dir"] = str(state_dir)
    if run.status == "stopped":
        _with_open_work(state_dir, run, body)
    return body


def _with_open_work(state_dir: Path, run: Any, body: dict) -> dict:
    """Say whether the stop or cut has taken effect; a cooperative request is not."""
    from puppetmaster import flow

    work = flow.open_work(state_dir, run)
    body["settled"] = not work
    if work:
        body["open_work"] = work[:20]
        body["note"] = ("Stop and cut are cooperative. The work in open_work can still "
                        "write files. Call wait on this run: it returns when that work "
                        "settles. Do not treat these workers as stopped before then.")
    return body


def _block(requested: Any, cap: Optional[float]) -> float:
    seconds = float(requested or 0)
    if cap is not None and cap > 0 and (seconds <= 0 or seconds > cap):
        return cap
    return seconds


def _exit(status: str) -> int:
    if status == "done":
        return EXIT_DONE
    if status == "waiting":
        return EXIT_WAITING
    if status == "running":
        return EXIT_RUNNING
    return EXIT_PROBLEM

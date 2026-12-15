"""Command-line entry point: ``uv run salesops-agent <command>``.

Commands:
    ask "<question>"   run the agent once and print the answer (use "-" to read stdin)
    info               show versions, enabled tools and data counts (no LLM call)
    runs               list recent runs from logs/runs.jsonl (--failed for failures only)
    trace <ref>        show one run's trace as a timeline (<run_id>, last, or last-failed)
    versions           check versioned artifacts against versions.lock.json
                       (--update re-locks after a version bump and exports schemas/)
"""

from __future__ import annotations

import argparse
import json
import sys

from .config import ConfigError, load_settings
from .data import CRMRepository, DataError
from .observability import configure_logging
from .prompts import PromptError, load_prompt
from .tools import TOOL_SPECS, TOOLSET_VERSION, ToolConfigError


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="salesops-agent", description="UdaCenture SalesOps Agent")
    parser.add_argument("--config", help="Path to the agent config (default: configs/agent.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)

    ask = sub.add_parser("ask", help="Ask the agent a question")
    ask.add_argument("question", help='The question or instruction for the agent ("-" reads it from stdin)')
    ask.add_argument("--prompt-version", help="Use this prompt version instead of the one in config (e.g. v1)")
    ask.add_argument("--task-id", help="Optional task ID recorded in logs and traces")
    ask.add_argument("--json", action="store_true", help="Print the full run result as JSON")
    ask.add_argument("-v", "--verbose", action="store_true", help="Print each setup stage to stderr")
    ask.add_argument("--approval", choices=["approve", "reject", "ask"],
                     help="Human decision for high-risk actions such as sending an email: approve, reject, or ask "
                          "(show each action and prompt interactively). Without it, nothing is sent.")

    sub.add_parser("info", help="Show versions, enabled tools and data counts")

    runs = sub.add_parser("runs", help="List recent runs from logs/runs.jsonl")
    runs.add_argument("-n", "--limit", type=int, default=20, help="How many runs to show (default 20)")
    runs.add_argument("--failed", action="store_true", help="Only failed runs")
    runs.add_argument("--status", choices=["success", "failed", "blocked"], help="Only runs with this status")
    runs.add_argument("--task", help="Only runs whose task ID starts with this (e.g. eval:)")

    trace = sub.add_parser("trace", help="Show one run's trace as a readable timeline")
    trace.add_argument("ref", help="A run ID, a trace file path, 'last' or 'last-failed'")
    trace.add_argument("--json", action="store_true", help="Print the raw (redacted) trace JSON")

    versions = sub.add_parser("versions", help="Check prompts, tools, schemas and config against versions.lock.json")
    mode = versions.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Exit 1 if anything is unversioned or not locked (default)")
    mode.add_argument("--update", action="store_true", help="Re-lock after version bumps and export JSON schemas")
    return parser


EXIT_OK, EXIT_RUN_FAILED, EXIT_SETUP_FAILED, EXIT_BLOCKED = 0, 1, 2, 3


def _cmd_ask(args: argparse.Namespace) -> int:
    from .agent import AgentSetupError, build_agent, record_setup_failure, run_agent  # lazy: pulls in LangChain

    question = sys.stdin.read().strip() if args.question == "-" else args.question.strip()
    if not question:
        print("Error: the question is empty.", file=sys.stderr)
        return EXIT_SETUP_FAILED

    settings = load_settings(args.config)
    if args.prompt_version:
        settings.prompt.version = args.prompt_version
    configure_logging(settings.logs_dir)

    try:
        runtime = build_agent(settings)
    except AgentSetupError as exc:
        result = record_setup_failure(settings, question, exc, task_id=args.task_id)
        _print_setup(exc.stages, verbose=True)  # always show where setup stopped
        _print_result(result, as_json=args.json)
        return EXIT_SETUP_FAILED

    _print_setup(runtime.setup, args.verbose)
    result = run_agent(runtime, question, task_id=args.task_id, approval=args.approval,
                       approver=_interactive_approver if args.approval == "ask" else None)
    _print_result(result, as_json=args.json)
    _print_hitl(result)
    return {"success": EXIT_OK, "blocked": EXIT_BLOCKED}.get(result.status, EXIT_RUN_FAILED)


def _interactive_approver(request) -> bool | None:
    """Show the proposed action to the human at the terminal and ask for a decision."""
    if not sys.stdin.isatty():
        print("[approval] --approval ask needs an interactive terminal; treating as not given.", file=sys.stderr)
        return None
    s = request.summary
    print("\n" + "=" * 70 + f"\nAPPROVAL REQUIRED: {request.action}  ({request.approval_id})", file=sys.stderr)
    if request.action == "send_email":
        print(f"To:      {s['to']}\nSubject: {s['subject']}\n\n{s['body_preview']}", file=sys.stderr)
    else:
        print(json.dumps(s, indent=2), file=sys.stderr)
    if request.flags:
        print(f"\n!! Flagged for review: {', '.join(request.flags)}", file=sys.stderr)
    print("=" * 70, file=sys.stderr)
    answer = input("Approve this action? [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _print_hitl(result) -> None:
    for d in result.hitl:
        print(f"[approval] {d['action']}: {d['decision'].upper()} by {d['decided_by']} ({d['approval_id']})"
              f"{' - ' + d['reason'] if d.get('reason') else ''}", file=sys.stderr)


def _print_setup(stages: list[dict], verbose: bool) -> None:
    if not verbose:
        return
    for st in stages:
        details = {k: v for k, v in st.items() if k not in ("stage", "status", "duration_ms")}
        duration = f"{st['duration_ms']:>7.1f} ms" if "duration_ms" in st else " " * 10
        print(f"[setup] {st['status']:<6} {st['stage']:<20} {duration}  {json.dumps(details, default=str)}",
              file=sys.stderr)


def _print_result(result, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result.__dict__, indent=2, default=str))
    elif result.status == "blocked":
        blocked = next(g for g in result.guardrails if g["action"] in ("block", "review"))
        print(result.answer, flush=True)
        verb = "HELD FOR REVIEW" if blocked["action"] == "review" else "BLOCKED"
        print(f"\n[run {result.run_id} | {verb} by {blocked['stage']} guardrail: {', '.join(blocked['categories'])} "
              f"| policy {blocked['policy']} | trace: {result.trace_path}]", file=sys.stderr)
    elif result.status == "success":
        print(result.answer, flush=True)  # answer first, then the run summary on stderr
        print(f"\n[run {result.run_id} | {result.latency_ms:.0f} ms | "
              f"tools: {', '.join(c['name'] for c in result.tool_calls) or 'none'} | "
              f"est. ${result.estimated_cost_usd or 0:.6f} | trace: {result.trace_path}]", file=sys.stderr)
    else:
        print(f"Run {result.run_id} failed: {result.failure_reason}\nTrace: {result.trace_path}", file=sys.stderr)


def _cmd_info(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    prompt = load_prompt(settings.prompts_dir, settings.prompt.name, settings.prompt.version)
    repo = CRMRepository.from_settings(settings)
    info = {
        "config": {"path": str(settings.config_path), "version": settings.config_version, "sha256": settings.config_sha256[:12]},
        "prompt": {"ref": prompt.ref, "sha256": prompt.sha256[:12], "path": str(prompt.path)},
        "model": settings.agent.model,
        "toolset": TOOLSET_VERSION,
        "tools": [{"name": n, "version": TOOL_SPECS[n].version, "risk": TOOL_SPECS[n].risk} for n in settings.tools.enabled],
        "data": repo.stats(),
    }
    print(json.dumps(info, indent=2))
    return 0


def _cmd_versions(args: argparse.Namespace) -> int:
    from . import versioning

    settings = load_settings(args.config)
    current = versioning.build_manifest(settings)
    problems = versioning.check_lock(current, versioning.read_lock(settings))

    width = max(len(k) for k in current)
    for key, art in current.items():
        print(f"{key:<{width}}  {art.version:<8}  {art.sha256[:12]}")
    print()

    if args.update:
        blocking = [p for p in problems if p.blocks_update]
        if blocking:
            for p in blocking:
                print(f"REFUSED  {p.message}", file=sys.stderr)
            print("Bump the version of each artifact above, then run --update again.", file=sys.stderr)
            return 1
        lock = versioning.write_lock(settings, current)
        exported = versioning.export_schemas(settings)
        print(f"Locked {len(current)} artifacts in {lock.name}; exported {len(exported)} schema files to schemas/.")
        return 0

    for p in problems:
        print(f"{p.kind.upper():<30} {p.message}", file=sys.stderr)
    if problems:
        print("\nRun `uv run salesops-agent versions --update` once every changed artifact has a new version.",
              file=sys.stderr)
        return 1
    print("All versioned artifacts match versions.lock.json.")
    return 0


def _cmd_runs(args: argparse.Namespace) -> int:
    from .observability.inspect import read_runs, render_runs, select_runs

    settings = load_settings(args.config)
    status = "failed" if args.failed else args.status
    print(render_runs(select_runs(read_runs(settings.logs_dir), status=status, task=args.task, limit=args.limit)))
    return 0


def _cmd_trace(args: argparse.Namespace) -> int:
    from .observability.inspect import render_trace, resolve_trace

    settings = load_settings(args.config)
    path = resolve_trace(args.ref, settings.logs_dir, settings.traces_dir)
    if path is None:
        print(f"No trace found for {args.ref!r}.", file=sys.stderr)
        return 1
    data = json.loads(path.read_text(encoding="utf-8"))
    print(json.dumps(data, indent=2) if args.json else render_trace(data))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    handlers = {"ask": _cmd_ask, "info": _cmd_info, "versions": _cmd_versions, "runs": _cmd_runs,
                "trace": _cmd_trace}
    try:
        return handlers[args.command](args)
    except (ConfigError, PromptError, DataError, ToolConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

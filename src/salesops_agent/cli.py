"""Command-line entry point: ``uv run salesops-agent <command>``.

Commands:
    ask "<question>"   run the agent once and print the answer
    info               show versions, enabled tools and data counts (no LLM call)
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
    ask.add_argument("question", help="The question or instruction for the agent")
    ask.add_argument("--task-id", help="Optional task ID recorded in logs and traces")
    ask.add_argument("--json", action="store_true", help="Print the full run result as JSON")

    sub.add_parser("info", help="Show versions, enabled tools and data counts")

    versions = sub.add_parser("versions", help="Check prompts, tools, schemas and config against versions.lock.json")
    mode = versions.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Exit 1 if anything is unversioned or not locked (default)")
    mode.add_argument("--update", action="store_true", help="Re-lock after version bumps and export JSON schemas")
    return parser


def _cmd_ask(args: argparse.Namespace) -> int:
    from .agent import build_agent, run_agent  # imported lazily: pulls in LangChain

    settings = load_settings(args.config)
    configure_logging(settings.logs_dir)
    runtime = build_agent(settings)
    result = run_agent(runtime, args.question, task_id=args.task_id)

    if args.json:
        print(json.dumps(result.__dict__, indent=2, default=str))
    elif result.status == "success":
        print(result.answer)
        print(f"\n[run {result.run_id} | {result.latency_ms:.0f} ms | "
              f"tools: {', '.join(c['name'] for c in result.tool_calls) or 'none'} | "
              f"est. ${result.estimated_cost_usd or 0:.6f} | trace: {result.trace_path}]", file=sys.stderr)
    else:
        print(f"Run {result.run_id} failed: {result.failure_reason}\nTrace: {result.trace_path}", file=sys.stderr)
    return 0 if result.status == "success" else 1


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


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    handlers = {"ask": _cmd_ask, "info": _cmd_info, "versions": _cmd_versions}
    try:
        return handlers[args.command](args)
    except (ConfigError, PromptError, DataError, ToolConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

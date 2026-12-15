"""Sandbox child process (layers 2 and 3). Standard library only; never imports the app.

Started by ``executor.py`` as ``python -I -S -B _runner.py`` with an empty
environment and a temporary working directory. It reads one JSON request from
stdin: {code, data, today, limits}. It runs the already validated code with a
whitelist of builtins, under a PEP 578 audit hook that aborts any file, network,
process or import activity, and writes one JSON response to stdout.
"""

import collections
import datetime
import heapq  # noqa: F401  pre-loaded: Counter.most_common imports it lazily
import io
import itertools  # noqa: F401
import json
import math
import operator  # noqa: F401
import statistics
import sys

BLOCKED_EVENT_PREFIXES = (
    "open", "import", "compile", "socket.", "subprocess.", "os.", "shutil.", "ctypes.", "winreg.", "msvcrt.",
    "_winapi.", "urllib.", "http.", "ftplib.", "smtplib.", "webbrowser.", "pty.", "glob.", "pathlib.",
    "sqlite3.", "builtins.input", "sys._getframe", "code.__new__", "function.__new__", "object.__setattr__",
)


def main() -> None:
    request = json.loads(sys.stdin.read())
    limits = request["limits"]
    stdout = io.StringIO()

    def safe_print(*args, **kwargs):
        if stdout.tell() < limits["max_stdout_chars"]:
            stdout.write(" ".join(str(a) for a in args) + "\n")

    def safe_range(*args):
        r = range(*args)
        if len(r) > limits["max_range"]:
            raise ValueError(f"range of {len(r)} items exceeds the limit of {limits['max_range']}")
        return r

    def parse_date(value):
        return datetime.date.fromisoformat(value) if value else None

    def days_between(start, end):
        start = parse_date(start) if isinstance(start, str) else start
        end = parse_date(end) if isinstance(end, str) else end
        return (end - start).days

    safe_builtins = {
        "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict, "enumerate": enumerate,
        "filter": filter, "float": float, "int": int, "isinstance": isinstance, "len": len, "list": list,
        "map": map, "max": max, "min": min, "print": safe_print, "range": safe_range, "reversed": reversed,
        "round": round, "set": set, "sorted": sorted, "str": str, "sum": sum, "tuple": tuple, "zip": zip,
        "ValueError": ValueError, "KeyError": KeyError, "TypeError": TypeError,
        "ZeroDivisionError": ZeroDivisionError, "Exception": Exception,
    }
    today = datetime.date.fromisoformat(request["today"])
    namespace = {
        "__builtins__": safe_builtins,
        **request["data"],
        "today": today,
        "Counter": collections.Counter, "defaultdict": collections.defaultdict,
        "mean": statistics.mean, "median": statistics.median, "stdev": statistics.pstdev,
        "sqrt": math.sqrt, "floor": math.floor, "ceil": math.ceil,
        "parse_date": parse_date, "days_between": days_between,
    }
    code = compile(request["code"], "<analysis>", "exec")  # compiled before the audit hook goes up

    allowed_exec = [1]

    def audit(event, args):
        if event == "import" and args and args[0] in sys.modules:
            return  # already in memory (pre-loaded above): no file access, no new code
        if event == "exec":
            if allowed_exec[0]:
                allowed_exec[0] -= 1  # exactly one exec: the validated analysis code
                return
            raise RuntimeError("sandbox: exec is blocked")
        if event.startswith(BLOCKED_EVENT_PREFIXES):
            raise RuntimeError(f"sandbox: {event} is blocked")

    sys.addaudithook(audit)  # cannot be removed for the rest of the process

    try:
        exec(code, namespace)
    except Exception as exc:  # report, never re-raise: the parent reads one JSON response
        _emit({"status": "error", "error_type": "runtime", "message": f"{type(exc).__name__}: {exc}",
               "stdout": stdout.getvalue()})
        return

    if "result" not in namespace:
        _emit({"status": "error", "error_type": "runtime", "message": "the code did not assign `result`"})
        return
    try:
        encoded = json.dumps(namespace["result"], default=_jsonable)
    except (TypeError, ValueError) as exc:
        _emit({"status": "error", "error_type": "output", "message": f"result is not JSON-serializable: {exc}"})
        return
    if len(encoded) > limits["max_output_chars"]:
        _emit({"status": "error", "error_type": "output",
               "message": f"result is {len(encoded)} characters; the limit is {limits['max_output_chars']}. "
                          "Aggregate further (counts, totals, top N) instead of returning raw records."})
        return
    _emit({"status": "ok", "result": json.loads(encoded), "stdout": stdout.getvalue()})


def _jsonable(value):
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    raise TypeError(f"{type(value).__name__} is not JSON-serializable")


def _emit(payload) -> None:
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()


if __name__ == "__main__":
    main()

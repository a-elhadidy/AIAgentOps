"""Static validation of analysis code, before anything runs (layer 1 of the sandbox).

The code is parsed into an AST and rejected unless it stays inside a small,
data-analysis subset of Python. Validation never executes the code.
"""

from __future__ import annotations

import ast

MAX_CODE_CHARS = 5000
MAX_AST_NODES = 3000

# Statements and expressions with no place in a data analysis snippet.
FORBIDDEN_NODES: dict[type, str] = {
    ast.Import: "imports are not allowed",
    ast.ImportFrom: "imports are not allowed",
    ast.Global: "global is not allowed",
    ast.Nonlocal: "nonlocal is not allowed",
    ast.ClassDef: "class definitions are not allowed",
    ast.AsyncFunctionDef: "async code is not allowed",
    ast.AsyncFor: "async code is not allowed",
    ast.AsyncWith: "async code is not allowed",
    ast.Await: "async code is not allowed",
    ast.Yield: "generators are not allowed",
    ast.YieldFrom: "generators are not allowed",
    ast.With: "with-statements are not allowed",
}

# Names that would give access to the interpreter, the file system or introspection.
FORBIDDEN_NAMES = {
    "eval", "exec", "compile", "open", "input", "breakpoint", "help", "exit", "quit",
    "getattr", "setattr", "delattr", "hasattr", "globals", "locals", "vars", "dir",
    "type", "object", "super", "memoryview", "bytearray", "classmethod", "staticmethod", "property",
    "__import__", "__builtins__", "__loader__", "__spec__",
}

# Attributes that allow string-format based attribute traversal or class introspection.
FORBIDDEN_ATTRIBUTES = {"format", "format_map", "mro"}


class SandboxViolation(ValueError):
    """The code was rejected before execution."""


def validate(code: str) -> None:
    """Raise SandboxViolation listing every rule the code breaks; return None if it is acceptable."""
    problems: list[str] = []
    if not code.strip():
        raise SandboxViolation("code is empty")
    if len(code) > MAX_CODE_CHARS:
        raise SandboxViolation(f"code is {len(code)} characters; the limit is {MAX_CODE_CHARS}")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        line = (exc.text or "").strip()
        hint = ""
        if line.rstrip().endswith(("or", "and", "\\")):
            hint = " Wrap multi-line conditions in parentheses."
        elif any(f"; {kw} " in line or f";{kw} " in line for kw in ("for", "if", "while", "def", "try")):
            hint = (" `for`/`if` blocks cannot follow ';' on one line: put each statement on its own line, "
                    "or use a comprehension, e.g. result = dict(Counter(t['severity'] for t in support_tickets)).")
        raise SandboxViolation(f"syntax error on line {exc.lineno}: {exc.msg}: `{line[:120]}`.{hint} "
                               "Fix the code before retrying; resending the same code fails the same way.") from exc

    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_AST_NODES:
        problems.append(f"code is too complex ({len(nodes)} syntax nodes; limit {MAX_AST_NODES})")

    assigns_result = False
    for node in nodes:
        reason = FORBIDDEN_NODES.get(type(node))
        if reason:
            problems.append(f"line {getattr(node, 'lineno', '?')}: {reason}")
        elif isinstance(node, ast.Name):
            if node.id.startswith("_"):
                problems.append(f"line {node.lineno}: names starting with '_' are not allowed ({node.id})")
            elif node.id in FORBIDDEN_NAMES:
                problems.append(f"line {node.lineno}: {node.id} is not allowed")
            if node.id == "result" and isinstance(node.ctx, ast.Store):
                assigns_result = True
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                problems.append(f"line {node.lineno}: attributes starting with '_' are not allowed (.{node.attr})")
            elif node.attr in FORBIDDEN_ATTRIBUTES:
                problems.append(f"line {node.lineno}: .{node.attr} is not allowed")
        elif isinstance(node, (ast.FunctionDef, ast.Lambda)) and getattr(node, "decorator_list", []):
            problems.append(f"line {node.lineno}: decorators are not allowed")

    if not assigns_result:
        problems.append("assign the final answer to a variable named `result`")
    if problems:
        raise SandboxViolation("; ".join(dict.fromkeys(problems)))

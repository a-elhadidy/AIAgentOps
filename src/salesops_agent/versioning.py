"""Version lock for prompts, tools, schemas and configuration.

Problem this solves: in the prototype, "the same prompt produced different
behavior a week later" and nobody could tell whether a prompt, tool, dependency
or config change caused it.

Every versioned artifact (prompts, tools, schemas, config, guardrail policies,
evaluation suites) gets a fingerprint (SHA-256 of its content).
``versions.lock.json`` records the version and fingerprint of each one, and the
rule is simple:

    content changed  ->  version must change too

``check_lock`` reports any artifact whose content changed while its version
stayed the same, plus artifacts that are new or re-versioned but not yet
locked. A test runs this check, so an unversioned change fails CI. After
bumping a version, ``salesops-agent versions --update`` re-locks and exports
the JSON schemas to ``schemas/``. Dependencies are locked separately by
``uv.lock``.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import yaml

from .config import Settings
from .data import CRMRepository
from .evaluation.tasks import load_suite
from .guardrails import load_policy
from .observability.tracing import TRACE_SCHEMA_VERSION, RunTrace
from .prompts import list_prompt_versions, load_prompt
from .schemas import ALL_SCHEMAS, SCHEMA_VERSION
from .tools import TOOL_SPECS, TOOLSET_VERSION, build_tools

LOCK_FILENAME = "versions.lock.json"


@dataclass(frozen=True)
class Artifact:
    key: str
    version: str
    sha256: str


@dataclass(frozen=True)
class Problem:
    kind: str  # "changed_without_version_bump" | "not_locked" | "removed"
    key: str
    message: str

    @property
    def blocks_update(self) -> bool:
        return self.kind == "changed_without_version_bump"


def _sha(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _tool_payloads(settings: Settings) -> dict[str, dict[str, Any]]:
    """Everything that defines a tool's behavior: contract plus implementation source."""
    all_enabled = settings.model_copy(deep=True)
    all_enabled.tools.enabled = list(TOOL_SPECS)  # fingerprint every tool, not just enabled ones
    payloads = {}
    for t in build_tools(CRMRepository.from_settings(settings), all_enabled):
        spec = TOOL_SPECS[t.name]
        payloads[t.name] = {
            "version": spec.version,
            "risk": spec.risk,
            "description": t.description,
            "args_schema": t.tool_call_schema.model_json_schema(),
            "source": inspect.getsource(t.func),
        }
    return payloads


def build_manifest(settings: Settings) -> dict[str, Artifact]:
    artifacts: list[Artifact] = []
    for config_file in sorted((settings.root / "configs").glob("*.yaml")):
        text = config_file.read_text(encoding="utf-8")
        version = str((yaml.safe_load(text) or {}).get("config_version", "unversioned"))
        artifacts.append(Artifact(f"config:{config_file.stem}", version, _sha(text)))

    for prompt_dir in sorted(p for p in settings.prompts_dir.iterdir() if p.is_dir()):
        for version in list_prompt_versions(settings.prompts_dir, prompt_dir.name):
            prompt = load_prompt(settings.prompts_dir, prompt_dir.name, version)
            artifacts.append(Artifact(f"prompt:{prompt.ref}", version, prompt.sha256))

    tools = _tool_payloads(settings)
    for name, payload in tools.items():
        artifacts.append(Artifact(f"tool:{name}", payload["version"], _sha(payload)))
    artifacts.append(Artifact("toolset", TOOLSET_VERSION, _sha({n: _sha(p) for n, p in tools.items()})))

    for name, model in ALL_SCHEMAS.items():
        artifacts.append(Artifact(f"schema:{name}", SCHEMA_VERSION, _sha(model.model_json_schema())))
    artifacts.append(Artifact("schema:RunTrace", TRACE_SCHEMA_VERSION, _sha([f.name for f in fields(RunTrace)])))

    policies_dir = settings.root / "policies"
    for policy_file in sorted(policies_dir.glob("*.yaml")) if policies_dir.exists() else []:
        policy = load_policy(policy_file)
        artifacts.append(Artifact(f"policy:{policy.policy}", policy.policy_version, policy.sha256))

    evals_dir = settings.root / "evals"
    for suite_file in sorted(evals_dir.glob("*.yaml")) if evals_dir.exists() else []:
        suite = load_suite(suite_file)
        artifacts.append(Artifact(f"eval_suite:{suite.suite}", suite.suite_version, suite.sha256))

    return {a.key: a for a in artifacts}


def lock_path(settings: Settings) -> Path:
    return settings.root / LOCK_FILENAME


def read_lock(settings: Settings) -> dict[str, Artifact]:
    path = lock_path(settings)
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {k: Artifact(k, v["version"], v["sha256"]) for k, v in raw["artifacts"].items()}


def check_lock(current: dict[str, Artifact], locked: dict[str, Artifact]) -> list[Problem]:
    problems: list[Problem] = []
    for key, art in current.items():
        old = locked.get(key)
        if old is None:
            problems.append(Problem("not_locked", key, f"{key} {art.version} is new and not in the lock file"))
        elif old.version == art.version and old.sha256 != art.sha256:
            problems.append(Problem(
                "changed_without_version_bump", key,
                f"{key} content changed but its version is still {art.version}: bump the version",
            ))
        elif old.version != art.version:
            problems.append(Problem("not_locked", key, f"{key} bumped {old.version} -> {art.version}; re-lock it"))
    for key in locked.keys() - current.keys():
        problems.append(Problem("removed", key, f"{key} is in the lock file but no longer exists"))
    return sorted(problems, key=lambda p: (not p.blocks_update, p.key))


def write_lock(settings: Settings, current: dict[str, Artifact]) -> Path:
    path = lock_path(settings)
    payload = {
        "_comment": "Generated by `salesops-agent versions --update`. Do not edit by hand.",
        "artifacts": {k: {"version": a.version, "sha256": a.sha256} for k, a in sorted(current.items())},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def export_schemas(settings: Settings) -> list[Path]:
    """Write JSON Schema files, in folders named by version, so old versions stay readable."""
    out: list[Path] = []
    data_dir = settings.root / "schemas" / "data" / f"v{SCHEMA_VERSION}"
    data_dir.mkdir(parents=True, exist_ok=True)
    for name, model in ALL_SCHEMAS.items():
        path = data_dir / f"{name}.schema.json"
        path.write_text(json.dumps(model.model_json_schema(), indent=2) + "\n", encoding="utf-8", newline="\n")
        out.append(path)

    tools_dir = settings.root / "schemas" / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    tools = {n: {k: v for k, v in p.items() if k != "source"} for n, p in _tool_payloads(settings).items()}
    path = tools_dir / f"toolset-v{TOOLSET_VERSION}.json"
    path.write_text(json.dumps({"toolset_version": TOOLSET_VERSION, "tools": tools}, indent=2) + "\n",
                    encoding="utf-8", newline="\n")
    out.append(path)
    return out

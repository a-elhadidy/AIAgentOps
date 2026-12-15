"""Versioned prompt registry.

Prompts live outside the code in ``prompts/<name>/<version>.yaml``. Every loaded
prompt carries its name, version and a content hash, which are recorded with
each run so that prompt edits are always attributable.

Templates use ``$variable`` placeholders (``string.Template``), so literal
braces in prompt text need no escaping.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from string import Template

import yaml


class PromptError(RuntimeError):
    """Raised when a prompt file is missing or malformed."""


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    description: str
    template: str
    sha256: str
    path: Path

    def render(self, **variables: str) -> str:
        """Fill ``$placeholders``. Raises KeyError if a placeholder has no value."""
        return Template(self.template).substitute(**variables)

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"


def load_prompt(prompts_dir: Path, name: str, version: str) -> Prompt:
    path = prompts_dir / name / f"{version}.yaml"
    if not path.exists():
        available = sorted(p.stem for p in (prompts_dir / name).glob("*.yaml")) if (prompts_dir / name).exists() else []
        raise PromptError(f"Prompt {name}@{version} not found at {path}. Available versions: {available or 'none'}")

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for key in ("name", "version", "template"):
        if key not in data:
            raise PromptError(f"Prompt file {path} is missing required key '{key}'")
    if data["name"] != name or str(data["version"]) != version:
        raise PromptError(
            f"Prompt file {path} declares {data['name']}@{data['version']}, expected {name}@{version}"
        )

    template = data["template"]
    return Prompt(
        name=name,
        version=version,
        description=str(data.get("description", "")).strip(),
        template=template,
        sha256=hashlib.sha256(template.encode("utf-8")).hexdigest(),
        path=path,
    )


def list_prompt_versions(prompts_dir: Path, name: str) -> list[str]:
    return sorted(p.stem for p in (prompts_dir / name).glob("*.yaml"))

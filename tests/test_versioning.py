"""Versioning tests: the lock is current, and unversioned changes are caught."""

from __future__ import annotations

import json
import shutil

import pytest

from salesops_agent.config import load_settings
from salesops_agent.data import CRMRepository, DataError
from salesops_agent.schemas import RunRecord
from salesops_agent.versioning import Artifact, build_manifest, check_lock, read_lock


@pytest.fixture(scope="module")
def settings():
    return load_settings()


def test_versions_lock_is_current(settings):
    """Fails when a prompt, tool, schema or config changed without a version bump and re-lock.

    Fix: bump the artifact's version, then run `uv run salesops-agent versions --update`.
    """
    problems = check_lock(build_manifest(settings), read_lock(settings))
    assert problems == [], "\n".join(p.message for p in problems)


def test_change_without_version_bump_is_flagged():
    locked = {"prompt:x@v1": Artifact("prompt:x@v1", "v1", "aaa")}
    current = {"prompt:x@v1": Artifact("prompt:x@v1", "v1", "bbb")}
    [problem] = check_lock(current, locked)
    assert problem.kind == "changed_without_version_bump" and problem.blocks_update


def test_version_bump_needs_relock_but_is_allowed():
    locked = {"config": Artifact("config", "1.0.0", "aaa")}
    current = {"config": Artifact("config", "1.1.0", "bbb")}
    [problem] = check_lock(current, locked)
    assert problem.kind == "not_locked" and not problem.blocks_update


def test_removed_artifact_is_flagged():
    [problem] = check_lock({}, {"tool:old": Artifact("tool:old", "1.0.0", "aaa")})
    assert problem.kind == "removed"


def test_editing_a_published_prompt_in_place_is_detected(settings, tmp_path):
    """End to end: edit prompts/salesops_system/v1.yaml in a copy, keep the version, expect a failure."""
    for folder in ("configs", "prompts", "policies", "data", "evals"):
        shutil.copytree(settings.root / folder, tmp_path / folder)
    prompt_file = tmp_path / "prompts" / "salesops_system" / "v1.yaml"
    prompt_file.write_text(prompt_file.read_text(encoding="utf-8").replace("be concise", "be brief"), encoding="utf-8")

    copy = settings.model_copy(deep=True)
    copy.root = tmp_path
    problems = check_lock(build_manifest(copy), read_lock(settings))
    assert [(p.kind, p.key) for p in problems] == [("changed_without_version_bump", "prompt:salesops_system@v1")]


def _copy_data(settings, tmp_path):
    data_dir = tmp_path / "data"
    shutil.copytree(settings.data_dir, data_dir)
    return data_dir


def test_data_schema_rejects_invalid_record(settings, tmp_path):
    data_dir = _copy_data(settings, tmp_path)
    accounts = json.loads((data_dir / "accounts.json").read_text(encoding="utf-8"))
    accounts[0]["account_status"] = "vip"  # not an allowed status
    (data_dir / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
    with pytest.raises(DataError, match="Account schema"):
        CRMRepository(data_dir, settings.data.files)


def test_data_integrity_rejects_orphan_records(settings, tmp_path):
    data_dir = _copy_data(settings, tmp_path)
    contacts = json.loads((data_dir / "contacts.json").read_text(encoding="utf-8"))
    contacts[0]["account_id"] = "A999"
    (data_dir / "contacts.json").write_text(json.dumps(contacts), encoding="utf-8")
    with pytest.raises(DataError, match="unknown accounts"):
        CRMRepository(data_dir, settings.data.files)


def test_run_record_schema_rejects_unknown_status():
    with pytest.raises(ValueError):
        RunRecord(run_id="r", timestamp="t", user_input="q", status="weird", tools_called=[], latency_ms=1,
                  input_tokens=0, output_tokens=0, estimated_cost_usd=None, failure_reason=None,
                  versions={}, trace_path=None)

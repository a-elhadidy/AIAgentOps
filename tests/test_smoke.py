"""Offline smoke tests: project wiring, config, prompts, data and tools. No LLM calls."""

from __future__ import annotations

import json

import pytest

from salesops_agent.cli import main as cli_main
from salesops_agent.config import ConfigError, load_settings, require_credentials
from salesops_agent.data import CRMRepository
from salesops_agent.observability import RunTrace, estimate_cost_usd
from salesops_agent.prompts import PromptError, load_prompt
from salesops_agent.tools import TOOL_SPECS, build_tools


@pytest.fixture(scope="module")
def settings():
    return load_settings()


@pytest.fixture(scope="module")
def repo(settings):
    return CRMRepository.from_settings(settings)


@pytest.fixture()
def tools(settings, repo, tmp_path):
    settings = settings.model_copy(deep=True)
    settings.paths.email_outbox = tmp_path / "outbox.json"
    return {t.name: t for t in build_tools(repo, settings)}, settings.email_outbox


def test_settings_load_and_are_versioned(settings):
    assert settings.config_version
    assert len(settings.config_sha256) == 64
    assert settings.agent.temperature == 0
    assert settings.data_dir.is_dir()


def test_missing_credentials_fail_fast(settings, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        require_credentials(settings)


def test_prompt_is_versioned(settings):
    prompt = load_prompt(settings.prompts_dir, settings.prompt.name, settings.prompt.version)
    assert prompt.ref == "salesops_system@v3"
    assert "Today's date is 2026-12-15." in prompt.render(today="2026-12-15")
    with pytest.raises(KeyError):
        prompt.render()  # $today is required
    v1 = load_prompt(settings.prompts_dir, settings.prompt.name, "v1")  # older versions stay loadable
    assert "SalesOps Agent for UdaCenture" in v1.render()
    with pytest.raises(PromptError):
        load_prompt(settings.prompts_dir, settings.prompt.name, "v999")


def test_data_counts_match_prototype(repo):
    assert repo.stats() == {
        "accounts": 109, "customer_accounts": 27, "contacts": 280, "opportunities": 182,
        "activities": 188, "support_tickets": 33, "product_usage": 27,
    }


@pytest.mark.parametrize("query, expected_id", [
    ("TechStart Inc.", "A003"), ("techstart", "A003"), ("A002", "A002"), ("GlobalRetail Ltd", "A002"),
])
def test_account_resolution(repo, query, expected_id):
    assert repo.resolve_account(query)["account_id"] == expected_id


def test_unknown_account_returns_error_instead_of_crashing(tools):
    registry, _ = tools
    # In the notebook these raised NameError (difflib was never imported).
    assert "error" in registry["lookup_account"].invoke({"account_name_or_id": "Unknown Company XYZ"})
    assert registry["lookup_account"].invoke({"account_name_or_id": "Techstrat"})["account_id"] == "A003"


def test_all_prototype_tools_are_registered(tools, settings):
    registry, _ = tools
    assert list(registry) == settings.tools.enabled
    assert set(registry) == set(TOOL_SPECS)


def test_draft_and_send_email_use_configured_outbox(tools):
    registry, outbox = tools
    draft = registry["draft_email"].invoke({"account_name_or_id": "Acme Corp", "purpose": "next steps"})
    assert draft["to"] == "omar.stone@acmecorp.example.com" and draft["status"] == "drafted"
    # Outside an agent run there is no runtime context to carry an approval, so the tool cannot even be
    # invoked (no bypass by calling it directly), and nothing is written.
    with pytest.raises(Exception, match="runtime"):
        registry["send_email"].invoke({"to": draft["to"], "subject": draft["subject"], "body": draft["body"]})
    assert not outbox.exists()


def test_cost_estimate(settings):
    assert estimate_cost_usd(settings, 1_000_000, 1_000_000) == pytest.approx(0.75)
    assert estimate_cost_usd(settings, 10, 10, model="unknown:model") is None


def test_trace_writes_json(tmp_path):
    trace = RunTrace(run_id="run_test", input="hi", versions={"prompt": "x@v1"})
    trace.add_event("tool_call", tool="lookup_account", args={})
    trace.finish("success", final_output="ok")
    data = json.loads(trace.write(tmp_path).read_text())
    assert data["status"] == "success" and data["events"][0]["seq"] == 1 and data["latency_ms"] >= 0


def test_cli_info_runs_without_llm(capsys):
    assert cli_main(["info"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["prompt"]["ref"] == "salesops_system@v3"
    assert info["data"]["accounts"] == 109


def test_contract_timing_is_computed_in_code(settings, repo, tmp_path):
    s = settings.model_copy(deep=True)
    s.agent.today = __import__("datetime").date(2026, 6, 1)
    s.paths.email_outbox = tmp_path / "outbox.json"
    tools = {t.name: t for t in build_tools(repo, s)}
    techstart = tools["lookup_account"].invoke({"account_name_or_id": "TechStart Inc."})
    assert (techstart["contract_status"], techstart["days_until_contract_end"]) == ("ended", -4)  # ended 2026-05-28
    acme = tools["lookup_account_context"].invoke({"account_name_or_id": "Acme Corp"})["account"]
    assert (acme["contract_status"], acme["days_until_contract_end"]) == ("active", 91)  # ends 2026-08-31


def test_pipeline_summary_separates_open_from_closed(tools):
    registry, _ = tools
    summary = registry["summarize_pipeline"].invoke({})
    assert summary["open_pipeline"]["total_count"] == 133
    assert summary["open_pipeline"]["total_amount_usd"] == 26_525_000
    assert summary["open_pipeline"]["average_amount_usd"] == 199_436.09
    assert summary["open_pipeline"]["by_stage"]["Negotiation"]["average_amount_usd"] == round(4_750_000 / 23, 2)
    assert set(summary["open_pipeline"]["by_stage"]).isdisjoint({"Closed Won", "Closed Lost"})
    assert summary["closed_not_pipeline"]["total_count"] == 49

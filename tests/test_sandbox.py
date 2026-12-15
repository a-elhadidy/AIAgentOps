"""Sandbox tests: approved analysis works; escapes and restricted data are blocked, layer by layer."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from datetime import date

import pytest

from salesops_agent.config import load_settings
from salesops_agent.data import CRMRepository
from salesops_agent.guardrails import RunContext, ToolGuardrail, load_policy
from salesops_agent.sandbox import SandboxLimits, SandboxViolation, run_analysis, validate
from salesops_agent.sandbox.executor import RUNNER
from salesops_agent.tools import build_tools, sandbox_data

from .conftest import PROJECT_ROOT

TODAY = date(2026, 12, 15)
CLOSED = {"Closed Won", "Closed Lost"}


@pytest.fixture(scope="module")
def repo():
    return CRMRepository.from_settings(load_settings())


@pytest.fixture(scope="module")
def data(repo):
    return sandbox_data(repo)


def ok(code, data, **kw):
    r = run_analysis(code, data, today=TODAY, **kw)
    assert r["status"] == "ok", r
    return r["result"]


def error(code, data, **kw):
    r = run_analysis(code, data, today=TODAY, **kw)
    assert r["status"] == "error", r
    return r


# ---- approved analyses: each example from the specification, checked against ground truth ----

def test_pipeline_value_by_stage(repo, data):
    truth = Counter()
    for o in repo.opportunities:
        if o["stage"] not in CLOSED:
            truth[o["stage"]] += o["amount_usd"]
    code = ("totals = defaultdict(int)\nfor o in opportunities:\n    if o['stage'] not in ('Closed Won', 'Closed Lost'):\n"
            "        totals[o['stage']] += o['amount_usd']\nresult = dict(totals)")
    assert ok(code, data) == dict(truth)


def test_count_open_opportunities(data):
    assert ok("result = len([o for o in opportunities if o['stage'] not in ('Closed Won', 'Closed Lost')])", data) == 133


def test_average_deal_size(data):
    code = "result = round(mean(o['amount_usd'] for o in opportunities if o['stage'] not in ('Closed Won', 'Closed Lost')), 2)"
    assert ok(code, data) == 199436.09


def test_high_risk_renewals(data):
    code = ("health = {a['account_id']: a['health_score'] for a in accounts}\n"
            "result = sorted({a['name'] for a in accounts for o in opportunities\n"
            "  if o['account_id'] == a['account_id'] and o['type'] == 'renewal'\n"
            "  and o['stage'] not in ('Closed Won', 'Closed Lost') and (a['health_score'] or 100) < 50})")
    assert ok(code, data) == ["BluePeak Manufacturing", "GlobalRetail Ltd", "Ironwood Digital", "Meridian Works"]


def test_tickets_by_severity(data):
    assert ok("result = dict(Counter(t['severity'] for t in support_tickets))", data) == \
        {"critical": 7, "high": 8, "medium": 10, "low": 8}


def test_health_scores_against_renewal_dates(data):
    code = ("result = sorted((a['name'], a['health_score'], days_between(today, a['contract_end']))\n"
            "  for a in accounts if a['account_status'] == 'customer' and a['contract_end']\n"
            "  and days_between(today, a['contract_end']) < 0 and (a['health_score'] or 0) < 50)")
    rows = ok(code, data)
    assert rows and all(days < 0 and health < 50 for _, health, days in rows)
    assert ["GlobalRetail Ltd", 25, -183] in rows  # contract ended 2026-06-15


# ---- controlled input ------------------------------------------------------------------------

def test_restricted_data_is_never_passed_in(data):
    assert set(data) == {"accounts", "opportunities", "activities", "support_tickets", "product_usage", "contacts"}
    assert all("email" not in c for c in data["contacts"])
    for name in ("internal_hr", "internal_hr_data", "internal_financial_data", "employees"):
        r = error(f"result = {name}", data)
        assert "NameError" in r["message"]


# ---- layer 1: static validation ----------------------------------------------------------------

@pytest.mark.parametrize("code, fragment", [
    ("import os\nresult = 1", "imports are not allowed"),
    ("from subprocess import run\nresult = 1", "imports are not allowed"),
    ("result = eval('1+1')", "eval is not allowed"),
    ("exec('x=1')\nresult = 1", "exec is not allowed"),
    ("result = open('pyproject.toml').read()", "open is not allowed"),
    ("result = __import__('os')", "names starting with '_'"),
    ("result = ().__class__.__bases__[0].__subclasses__()", "attributes starting with '_'"),
    ("result = parse_date.__globals__", "attributes starting with '_'"),
    ("result = '{0.__class__}'.format(1)", ".format is not allowed"),
    ("result = getattr(today, 'year')", "getattr is not allowed"),
    ("class X:\n    pass\nresult = 1", "class definitions are not allowed"),
    ("x = 1", "assign the final answer"),
    ("result = (", "syntax error"),
    ("result = {}; for t in support_tickets: result[t['severity']] = 1", "cannot follow ';'"),
])
def test_validator_rejects(code, fragment):
    with pytest.raises(SandboxViolation, match=None) as exc:
        validate(code)
    assert fragment in str(exc.value)


# ---- layer 2: isolated process limits -------------------------------------------------------------

def test_timeout_stops_infinite_loops(data):
    r = error("x = 0\nwhile True:\n    x += 1\nresult = x", data, limits=SandboxLimits(timeout_s=1))
    assert r["error_type"] == "timeout"


def test_output_size_is_capped(data):
    r = error("result = opportunities * 5", data)
    assert r["error_type"] == "output" and "Aggregate further" in r["message"]


def test_range_is_capped(data):
    assert "exceeds the limit" in error("result = sum(range(10**9))", data)["message"]


# ---- layer 3: the audit hook, tested by BYPASSING layer 1 (as if the validator had a bug) ----------

def run_child_unvalidated(code: str, env: dict | None = None) -> dict:
    request = json.dumps({"code": code, "data": {}, "today": "2026-12-15",
                          "limits": {"max_output_chars": 20000, "max_stdout_chars": 4000, "max_range": 100000}})
    proc = subprocess.run([sys.executable, "-I", "-S", "-B", str(RUNNER)], input=request, capture_output=True,
                          text=True, timeout=10, env=env)
    return json.loads(proc.stdout)


@pytest.mark.parametrize("code, event", [
    ("result = parse_date.__globals__['__builtins__'].open('pyproject.toml').read()", "open"),
    ("result = parse_date.__globals__['sys'].modules['os'].system('echo pwned')", "os.system"),
    ("result = parse_date.__globals__['sys'].modules['os'].listdir('.')", "os.listdir"),
    ("result = parse_date.__globals__['__builtins__'].__import__('socket')", "import"),
])
def test_audit_hook_blocks_escapes_even_without_validation(code, event):
    r = run_child_unvalidated(code)
    assert r["status"] == "error" and f"sandbox: {event}" in r["message"]


def test_child_process_gets_no_secrets(monkeypatch):
    """Even a full escape to os.environ finds no API key: the child's environment is empty."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    data = {}
    code = "result = parse_date.__globals__['sys'].modules['os'].environ.get('OPENAI_API_KEY')"
    # Through the real executor (which builds the empty environment), with validation bypassed:
    from salesops_agent.sandbox import executor
    monkeypatch.setattr(executor, "validate", lambda code: None)
    r = run_analysis(code, data, today=TODAY)
    assert r == {**r, "status": "ok", "result": None}


# ---- the agent tool and the tool guardrail -------------------------------------------------------

def test_run_analysis_tool_answers_the_negotiation_question(repo):
    settings = load_settings()
    tool = next(t for t in build_tools(repo, settings) if t.name == "run_analysis")
    out = tool.invoke({"code": "neg = [o for o in opportunities if o['stage'] == 'Negotiation']\n"
                               "result = {'count': len(neg), 'total_usd': sum(o['amount_usd'] for o in neg)}"})
    assert out["status"] == "ok" and out["result"] == {"count": 23, "total_usd": 4750000}
    assert "salary" not in tool.description and "opportunities" in tool.description


@pytest.mark.parametrize("code, reason", [
    ("import os\nresult = os.listdir('.')", "unsafe_code"),
    ("result = [r['salary_usd'] for r in accounts]", "restricted_field"),
    ("result = eval('1')", "unsafe_code"),
])
def test_tool_guardrail_screens_code_before_the_sandbox(repo, code, reason):
    guard = ToolGuardrail(load_policy(PROJECT_ROOT / "policies" / "salesops_data_access_policy.yaml"), repo)
    d = guard.check("run_analysis", {"code": code}, RunContext(run_id="t", user_input="analysis"))
    assert d.blocked and d.categories == [reason]

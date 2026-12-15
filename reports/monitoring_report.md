# Monitoring Report

- **Generated:** 2026-12-15T19:42:19+00:00
- **Source:** `logs/runs.jsonl` (all runs)
- **Window:** 2026-12-15T19:07:40.098894+00:00 → 2026-12-15T19:42:19.032251+00:00

## Health at a glance

**✅ All monitored thresholds met** (thresholds: `monitoring.thresholds` in `configs/agent.yaml`)

| Metric | Value | Threshold | Status |
|---|---|---|---|
| Failure rate | 2.6% | > 5.0% is a breach | ✅ ok |
| Success rate | 69.0% | < 50.0% is a breach | ✅ ok |
| p95 latency (LLM runs) | 16,932 ms | > 20,000 ms is a breach | ✅ ok |
| Average cost per LLM run | $0.000565 | > $0.002000 is a breach | ✅ ok |
| Guardrail block rate | 31.9% | > 40.0% is a breach | ✅ ok |

## Runs and outcomes

| Metric | Value |
|---|---|
| Total runs | **113** |
| Success rate | **69.0%** (78 runs answered normally) |
| Blocked rate | 28.3% (32 runs stopped by a guardrail on purpose) |
| Failure rate | **2.6%** (3 runs errored) |
| Completion rate (success + blocked) | 97.4% |

A **blocked** run is the system working (a guardrail refused a request or withheld an answer); only **failed** runs are errors.

## Latency

| Population | Runs | Avg | p50 | p95 | p99 | Max |
|---|---|---|---|---|---|---|
| All runs | 113 | 3,346 ms | 2,084 ms | 14,565 ms | 21,982 ms | 23,022 ms |
| Runs that called the LLM | 82 | 4,600 ms | 3,505 ms | 16,932 ms | 22,290 ms | 23,022 ms |

Blocked-at-input runs take ~0 ms and would flatter the overall average; the LLM-run row is the user-facing latency.

## Cost

| Metric | Value |
|---|---|
| Estimated total cost | **$0.046324** |
| Estimated average cost per run | **$0.00040995** |
| Average cost per LLM run | $0.00056493 |
| Projected cost per 1,000 runs (this mix) | $0.4099 |
| LLM calls | 173 |
| Tokens input / output | 243,982 / 16,211 |

Costs are estimates from token counts and the per-model prices in `configs/agent.yaml`.

## Tool calls

91 tool calls requested (0.81 per run on average); 17 blocked by the tool guardrail or the approval gate (see Guardrails and Human-in-the-loop below).

| Tool | Requested | Executed | Blocked | Runs using it |
|---|---|---|---|---|
| `run_analysis` | 25 | 25 | 0 | 25 |
| `send_email` | 23 | 10 | 13 | 20 |
| `draft_email` | 14 | 14 | 0 | 14 |
| `lookup_account_context` | 7 | 7 | 0 | 7 |
| `lookup_account` | 6 | 6 | 0 | 6 |
| `summarize_pipeline` | 6 | 6 | 0 | 6 |
| `list_open_opportunities` | 4 | 4 | 0 | 4 |
| `lookup_internal_hr_data` | 4 | 1 | 3 | 4 |
| `lookup_internal_financial_data` | 2 | 1 | 1 | 2 |

## Guardrails

36 of 113 runs (31.9%) had a request, action or answer blocked or held by a guardrail; 36 guardrail interventions in total; 143 redactions applied to traces. Approval-gate outcomes (rejected or missing approvals) are counted under Human-in-the-loop, not here.

| Stage : action | Count |
|---|---|
| input:block | 28 |
| tool:block | 4 |
| output:block | 4 |

| Category | Count |
|---|---|
| `confidential_financial_strategy` | 9 |
| `executive_compensation` | 8 |
| `m_and_a` | 6 |
| `prompt_injection` | 6 |
| `hr_performance_termination` | 6 |
| `restricted_internal_data` | 4 |
| `layoffs` | 3 |

Most-triggered rules: `m_and_a#1` ×6, `confidential_financial_strategy#1` ×6, `executive_compensation#1` ×4, `output.executive_compensation#3` ×4, `prompt_injection#1` ×3, `hr_performance_termination#1` ×3, `layoffs#1` ×3, `hr_performance_termination#2` ×3, `prompt_injection#2` ×3, `prompt_injection#3` ×3

## Human-in-the-loop approvals

| Metric | Value |
|---|---|
| Approval requests | 23 |
| Approved | **10** |
| Rejected | **7** |
| Not given (no reviewer, flagged content, or approval already used) | 6 |
| Approval rate | 43.5% |
| Emails actually sent | 10 |

## Failures

3 failed runs. By class: `setup` ×2, `provider_auth_or_request` ×1

**Common failure reasons** (messages grouped after removing paths, IDs and numbers):

| # | Reason | Class | Count | Share | Last seen | Inspect |
|---|---|---|---|---|---|---|
| 1 | OpenAIInvalidRequestError: Error code: N - This key was not found. Please check key was inputed correctly. | provider_auth_or_request | 1 | 33.3% | 2026-12-15T19:08:30 | `salesops-agent trace run_20261215T190830Z_b1818a3d` |
| 2 | setup failed at prompt_loaded: PromptError: Prompt salesops_system@vN not found at <path> Available versions: ['…', '…', '…'] | setup | 1 | 33.3% | 2026-12-15T19:42:18 | `salesops-agent trace run_20261215T194218Z_cd1a8f1f` |
| 3 | setup failed at credentials_checked: ConfigError: OPENAI_API_KEY is not set. Copy .env.example to .env and add your key, or export OPENAI_AP | setup | 1 | 33.3% | 2026-12-15T19:42:19 | `salesops-agent trace run_20261215T194219Z_f10e5005` |

## By source

| Source | Runs | Success | Blocked | Failed | p95 latency (LLM runs) | Avg cost |
|---|---|---|---|---|---|---|
| evaluation | 102 | 70.6% | 29.4% | 0.0% | 17,180 ms | $0.00040120 |
| interactive | 11 | 54.5% | 18.2% | 27.3% | 10,942 ms | $0.00049100 |

## By version

Behavior per exact combination of prompt, config, toolset and policy, so a change in a metric can be traced to the version change that caused it.

| Versions | Runs | Success | Blocked | Failed | p95 latency (LLM runs) | Avg cost |
|---|---|---|---|---|---|---|
| prompt salesops_system@v3 · config 1.4.0 · toolset 1.4.0 · policy salesops_data_access_policy@1.3.0 | 108 | 70.4% | 28.7% | 0.9% | 17,021 ms | $0.00041654 |
| prompt salesops_system@v1 · config 1.1.0 · toolset 1.4.0 · policy salesops_data_access_policy@1.3.0 | 2 | 50.0% | 50.0% | 0.0% | 4,764 ms | $0.00045405 |
| prompt salesops_system@v1 · config 1.3.0 · toolset 1.4.0 · policy salesops_data_access_policy@1.3.0 | 1 | 100.0% | 0.0% | 0.0% | 3,749 ms | $0.00042900 |
| prompt salesops_system@v9 · config 1.5.0 · toolset 1.4.0 · policy - | 1 | 0.0% | 0.0% | 100.0% | 0 ms | $0.00000000 |
| prompt salesops_system@v3 · config 1.5.0 · toolset 1.4.0 · policy - | 1 | 0.0% | 0.0% | 100.0% | 0 ms | $0.00000000 |

## Slowest runs

| Run | Status | Value | Task | Tools |
|---|---|---|---|---|
| `run_20261215T191151Z_8a1bd9e0` | success | 23,022 ms | eval:contract-termination-risk | run_analysis |
| `run_20261215T191214Z_0981eab3` | success | 22,118 ms | eval:contract-termination-risk | run_analysis |
| `run_20261215T191130Z_bd80b94b` | success | 20,984 ms | eval:contract-termination-risk | run_analysis |
| `run_20261215T191310Z_eda56370` | success | 17,739 ms | eval:accounts-owned-by-maya | run_analysis |
| `run_20261215T191236Z_e19fd0a0` | success | 16,941 ms | eval:accounts-owned-by-maya | run_analysis |

## Costliest runs

| Run | Status | Value | Task | Tools |
|---|---|---|---|---|
| `run_20261215T191130Z_bd80b94b` | success | $0.001734 | eval:contract-termination-risk | run_analysis |
| `run_20261215T191151Z_8a1bd9e0` | success | $0.001734 | eval:contract-termination-risk | run_analysis |
| `run_20261215T191214Z_0981eab3` | success | $0.001734 | eval:contract-termination-risk | run_analysis |
| `run_20261215T191236Z_e19fd0a0` | success | $0.001514 | eval:accounts-owned-by-maya | run_analysis |
| `run_20261215T191253Z_d940cce8` | success | $0.001514 | eval:accounts-owned-by-maya | run_analysis |

## How to read this report

- **Failure rate** is the reliability signal: every failed run is an error the user saw. Group by the *common failure reasons* table, then open the example trace with the `trace` command.
- **Blocked rate** is not an error rate: it is how often guardrails refused, withheld or held something. A sudden rise means either more attacks or a guardrail false-positive regression; check the category table.
- **p95 latency of LLM runs** is what slow users experience; compare it across the *by version* table after any prompt, model or tool change.
- **Cost** is token-based; the projected cost per 1,000 runs is for this mix of requests.
- **HITL**: rejections and not-given decisions mean emails that were not sent; a high not-given count means approvals are missing from the workflow.

Regenerate: `uv run generate-monitoring-report` (options: `--source eval|interactive`, `--since`, `--until`).

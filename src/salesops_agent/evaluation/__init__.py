"""Evaluation suite.

- ``tasks``   suite definition (``evals/*.yaml``), loading and validation
- ``checks``  deterministic scoring of one run (tools, answer regexes, side effects, budgets)
- ``runner``  ``uv run evaluate``: run the suite, aggregate, compare with the previous run
"""

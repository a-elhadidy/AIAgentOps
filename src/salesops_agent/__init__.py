"""UdaCenture SalesOps Agent: the notebook prototype as an operational Python package.

Module map:
    config         configuration loading, validation and credential preflight
    prompts        versioned prompt registry (prompts/<name>/<version>.yaml)
    data           CRM data repository and account lookup helpers
    tools          agent tool definitions and the tool registry
    agent          agent construction and invocation
    cli            command-line entry point (``salesops-agent``)
    observability  structured logging, run traces and cost estimation
    evaluation     evaluation suite
    reporting      monitoring and evaluation reports
"""

__version__ = "0.1.0"

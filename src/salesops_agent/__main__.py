"""Allow ``python -m salesops_agent``, equivalent to the ``salesops-agent`` command."""

import sys

from .cli import main

sys.exit(main())

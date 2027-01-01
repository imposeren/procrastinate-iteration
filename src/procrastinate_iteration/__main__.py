"""The command line of the package: `python -m procrastinate_iteration migrate <address>`.

Docs: architecture/migrations.md#the-migration-command
"""

import sys

from ._internal.migrate.migrate import run_command_line

if __name__ == "__main__":
    sys.exit(run_command_line(sys.argv[1:]))

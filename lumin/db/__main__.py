"""Create or update the tables: `python -m lumin.db`.

Does the same as `alembic upgrade head`, but an error never shows the database's
address. Job logs are public.
"""

import logging
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from lumin.logs import safe_error, setup_logging

log = logging.getLogger("lumin.db")


def main() -> int:
    setup_logging()
    try:
        command.upgrade(Config(Path(__file__).parents[2] / "alembic.ini"), "head")
    except Exception as problem:
        log.error("Could not update the tables: %s", safe_error(problem))
        return 1
    log.info("Tables are up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())

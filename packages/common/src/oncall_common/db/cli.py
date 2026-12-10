"""oncall-db: apply migrations and seed reference data.

oncall-db upgrade        apply all migrations
oncall-db downgrade REV  roll back to a revision (e.g. base)
oncall-db seed           upsert the service catalog
oncall-db wait           block until the database accepts connections
"""

import argparse
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from alembic import command
from alembic.config import Config

from oncall_common.db.catalog import seed_catalog
from oncall_common.db.session import build_engine, build_session_factory, ping, transaction
from oncall_common.knowledge.runbooks import seed_runbooks
from oncall_common.settings import DataPlaneSettings

MIGRATIONS = Path(__file__).with_name("migrations")


def alembic_config(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def wait_for_database(url: str, timeout_s: float = 120, interval_s: float = 2) -> None:
    engine = build_engine(url, pool_size=1)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            ping(engine)
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(interval_s)
        finally:
            engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oncall-db", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("upgrade")
    down = sub.add_parser("downgrade")
    down.add_argument("revision")
    sub.add_parser("seed")
    sub.add_parser("wait")
    args = parser.parse_args(argv)

    url = DataPlaneSettings().database_url
    if args.command == "wait":
        wait_for_database(url)
    elif args.command == "upgrade":
        command.upgrade(alembic_config(url), "head")
    elif args.command == "downgrade":
        command.downgrade(alembic_config(url), args.revision)
    else:
        factory = build_session_factory(build_engine(url, pool_size=1))
        with transaction(factory) as session:
            services = seed_catalog(session)
            runbooks = seed_runbooks(session)
        print(f"seeded {services} services, {runbooks} runbooks")
    return 0


if __name__ == "__main__":
    sys.exit(main())

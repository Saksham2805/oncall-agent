"""Service catalog: seeding and neighbour lookup."""

from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from oncall_common.db.models import ServiceCatalogEntry

DEFAULT_CATALOG = Path(__file__).with_name("service_catalog.yaml")


def load_catalog_file(path: Path = DEFAULT_CATALOG) -> dict[str, dict[str, Any]]:
    return yaml.safe_load(path.read_text())["services"]


def seed_catalog(session: Session, path: Path = DEFAULT_CATALOG) -> int:
    entries = load_catalog_file(path)
    for name, spec in entries.items():
        stmt = insert(ServiceCatalogEntry).values(
            name=name,
            tier=spec.get("tier", "backend"),
            description=spec.get("description", ""),
            dependencies=spec.get("dependencies", []),
        )
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["name"],
                set_={
                    "tier": stmt.excluded.tier,
                    "description": stmt.excluded.description,
                    "dependencies": stmt.excluded.dependencies,
                },
            )
        )
    return len(entries)


def neighbours(graph: dict[str, list[str]], service: str) -> set[str]:
    """Services one call away from ``service`` in either direction."""
    callees = set(graph.get(service, []))
    callers = {name for name, deps in graph.items() if service in deps}
    return callees | callers


def load_graph(session: Session) -> dict[str, list[str]]:
    rows = session.execute(select(ServiceCatalogEntry.name, ServiceCatalogEntry.dependencies))
    return {name: list(deps) for name, deps in rows}

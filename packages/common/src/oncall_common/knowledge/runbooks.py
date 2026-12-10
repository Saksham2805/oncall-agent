"""Runbooks shipped with the product: markdown files with a small front-matter header."""

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from oncall_common.db.models import Document

RUNBOOK_DIR = Path(__file__).with_name("runbooks")


@dataclass(frozen=True)
class Runbook:
    slug: str
    title: str
    services: list[str]
    body: str


def parse_runbook(path: Path) -> Runbook:
    text = path.read_text()
    if not text.startswith("---\n"):
        raise ValueError(f"{path.name}: missing front matter")
    header, body = text[4:].split("\n---\n", 1)
    fields = dict(line.split(":", 1) for line in header.strip().splitlines())
    fields = {k.strip(): v.strip() for k, v in fields.items()}
    services = [s.strip() for s in fields.get("services", "").split(",") if s.strip()]
    return Runbook(slug=path.stem, title=fields["title"], services=services, body=body.strip())


def load_runbooks(directory: Path = RUNBOOK_DIR) -> list[Runbook]:
    return [parse_runbook(p) for p in sorted(directory.glob("*.md"))]


def seed_runbooks(session: Session, directory: Path = RUNBOOK_DIR) -> int:
    runbooks = load_runbooks(directory)
    for rb in runbooks:
        stmt = insert(Document).values(
            kind="runbook", slug=rb.slug, title=rb.title, services=rb.services, body=rb.body
        )
        session.execute(
            stmt.on_conflict_do_update(
                constraint="documents_kind_slug_key",
                set_={"title": rb.title, "services": rb.services, "body": rb.body},
            )
        )
    return len(runbooks)

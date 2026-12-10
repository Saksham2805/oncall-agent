import uuid
from datetime import UTC, datetime

from oncall_common.db.catalog import load_catalog_file, neighbours
from oncall_common.schemas import AgentTask, AlertMessage, dump


def test_neighbours_are_one_hop_in_both_directions() -> None:
    graph = {"frontend": ["checkout"], "checkout": ["payment", "cart"], "cart": [], "payment": []}
    assert neighbours(graph, "checkout") == {"frontend", "payment", "cart"}
    assert neighbours(graph, "payment") == {"checkout"}
    assert neighbours(graph, "unknown") == set()


def test_seed_catalog_is_consistent() -> None:
    catalog = load_catalog_file()
    names = set(catalog)
    for name, spec in catalog.items():
        missing = set(spec["dependencies"]) - names
        assert not missing, f"{name} depends on undeclared services {missing}"
    assert "flagd" not in names  # deliberately excluded: it would merge unrelated incidents


def test_alert_message_roundtrip_and_dedup_id() -> None:
    message = AlertMessage(
        alert_id=uuid.uuid4(),
        fingerprint="fp",
        alertname="X",
        service="cart",
        severity="critical",
        status="firing",
        starts_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        received_at=datetime(2026, 12, 10, 9, 1, tzinfo=UTC),
    )
    raw = dump(message)
    assert '"schema":"alert.v1"' in raw
    assert AlertMessage.model_validate_json(raw) == message
    assert message.dedup_id() == "fp:2026-12-10T09:00:00+00:00:firing"


def test_agent_task_dedup_is_per_incident_for_start_only() -> None:
    incident, thread = uuid.uuid4(), uuid.uuid4()
    start_a = AgentTask(type="start", incident_id=incident, thread_id=thread)
    start_b = AgentTask(type="start", incident_id=incident, thread_id=thread)
    resume = AgentTask(type="resume", incident_id=incident, thread_id=thread)
    assert start_a.dedup_id() == start_b.dedup_id()
    assert resume.dedup_id() == str(resume.task_id)

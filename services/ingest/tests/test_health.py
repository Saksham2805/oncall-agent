from fastapi.testclient import TestClient

from oncall_ingest.app import IngestSettings, create_app


def test_healthz_reports_ok() -> None:
    # The engine and queue client are created lazily, so no database is needed here.
    client = TestClient(create_app(IngestSettings()))

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "ingest"}

from fastapi.testclient import TestClient

from oncall_common import CommonSettings
from oncall_ingest.app import create_app


def test_healthz_reports_ok() -> None:
    client = TestClient(create_app(CommonSettings(service_name="ingest")))

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "ingest"}

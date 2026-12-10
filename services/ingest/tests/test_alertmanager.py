from datetime import UTC, datetime

from oncall_ingest.alertmanager import WebhookAlert, compute_fingerprint, normalize


def make(labels: dict[str, str], **extra: object) -> WebhookAlert:
    return WebhookAlert.model_validate(
        {"status": "firing", "labels": labels, "startsAt": "2026-12-10T09:00:00Z", **extra}
    )


def test_normalize_prefers_service_name_and_maps_zero_end_time_to_none() -> None:
    alert = normalize(
        make(
            {
                "alertname": "ServiceErrorRateHigh",
                "service_name": "payment",
                "job": "x",
                "severity": "critical",
            },
            annotations={"summary": "payment error rate above 5%"},
            endsAt="0001-01-01T00:00:00Z",
        )
    )
    assert alert.service == "payment"
    assert alert.severity == "critical"
    assert alert.summary == "payment error rate above 5%"
    assert alert.ends_at is None
    assert alert.starts_at == datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def test_normalize_falls_back_when_labels_are_missing() -> None:
    alert = normalize(make({}))
    assert (alert.alertname, alert.service, alert.severity) == ("unknown", "unknown", "warning")


def test_fingerprint_is_order_independent_and_label_sensitive() -> None:
    a = compute_fingerprint({"alertname": "X", "service_name": "cart"})
    b = compute_fingerprint({"service_name": "cart", "alertname": "X"})
    c = compute_fingerprint({"service_name": "cart", "alertname": "Y"})
    assert a == b
    assert a != c


def test_alertmanager_fingerprint_is_used_when_present() -> None:
    assert normalize(make({"alertname": "X"}, fingerprint="abc123")).fingerprint == "abc123"

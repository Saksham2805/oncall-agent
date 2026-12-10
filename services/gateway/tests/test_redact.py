from oncall_gateway.redact import Redactor


def redact(text: str) -> tuple[str, dict[str, int]]:
    from collections import Counter

    counts: Counter[str] = Counter()
    return Redactor().redact_text(text, counts), dict(counts)


def test_personal_data_is_masked() -> None:
    out, counts = redact(
        "user bob@example.com paid with 4111 1111 1111 1111 from DE89 3704 0044 0532 0130 00"
    )
    assert out == "user <EMAIL> paid with <CARD_NUMBER> from <IBAN>"
    assert counts == {"EMAIL": 1, "CARD_NUMBER": 1, "IBAN": 1}


def test_numbers_that_fail_luhn_are_left_alone() -> None:
    # Timestamps and ids look like card numbers but are not.
    out, counts = redact("trace 1796890747831563070 order 1234567890123")
    assert out == "trace 1796890747831563070 order 1234567890123"
    assert counts == {}


def test_secrets_are_masked_but_keys_kept_for_context() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlLXNpZ25hdHVyZQ"
    out, counts = redact(
        f"password=hunter2xx token {jwt} Authorization: Bearer abcdefghijklmnop1234 AKIAABCDEFGHIJKLMNOP"
    )
    assert "hunter2xx" not in out and "password=<SECRET>" in out
    assert (
        jwt not in out and "abcdefghijklmnop1234" not in out and "AKIAABCDEFGHIJKLMNOP" not in out
    )
    assert counts["SECRET"] == 1 and counts["JWT"] == 1 and counts["AWS_ACCESS_KEY"] == 1


def test_structures_are_redacted_recursively_without_mutating_input() -> None:
    original = {"rows": [{"email": "a@b.io", "n": 3}], "note": "ok"}
    redacted, counts = Redactor().redact(original)
    assert redacted == {"rows": [{"email": "<EMAIL>", "n": 3}], "note": "ok"}
    assert original["rows"][0]["email"] == "a@b.io"
    assert counts["EMAIL"] == 1

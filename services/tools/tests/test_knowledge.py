import uuid

from oncall_tools.chunking import chunk_document
from oncall_tools.knowledge import combine


def test_a_short_document_is_one_chunk_prefixed_with_its_title() -> None:
    body = "Checkout orchestrates payment.\n\nChecks:\n- Origin of errors in traces."
    assert chunk_document("Checkout failures", body) == [
        "Checkout failures\n\nCheckout orchestrates payment.\n\nChecks:\n- Origin of errors in traces."
    ]


def test_paragraphs_are_merged_up_to_the_limit_and_headings_start_a_paragraph() -> None:
    body = "## Symptoms\n" + "a " * 6 + "\n\n" + "b " * 6 + "\n## Fix\n" + "c " * 6
    chunks = chunk_document("T", body, max_words=10)
    assert [c.split("\n\n", 1)[1].split()[0] for c in chunks] == ["Symptoms", "b", "Fix"]
    assert all(c.startswith("T\n\n") for c in chunks)


def test_an_empty_body_still_yields_the_title() -> None:
    assert chunk_document("Only a title", "") == ["Only a title"]


def test_semantic_order_leads_and_keyword_only_matches_follow() -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    matches = combine([a, b], [c, b])
    assert [m.document_id for m in matches] == [a, b, c]  # keywords never reorder
    assert [m.matched_by for m in matches] == [["semantic"], ["semantic", "keyword"], ["keyword"]]

"""Snapshot-specific annotations must not leak into extraction or the original score."""

import gzip
import hashlib
import json

import pytest

from examples.product_benchmark import reviewed_labels, run


@pytest.fixture
def snapshot(tmp_path):
    key = "a" * 64
    url = "https://shop.test/items/A9"
    body = b'<html><body><div itemprop="sku">A9</div><b>Code A9</b></body></html>'
    labels = {key: {"url": url, "sku": ["wrong"]}}
    (tmp_path / "html").mkdir()
    (tmp_path / "html" / f"{key}.html.gz").write_bytes(gzip.compress(body))
    (tmp_path / "ground-truth.json").write_text(json.dumps(labels))
    entry = {
        "id": key,
        "field": "sku",
        "original": ["wrong"],
        "reviewed": ["A9"],
        "markers": ['itemprop="sku">A9', "Code A9"],
        "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
        "html_sha256": hashlib.sha256(body).hexdigest(),
        "reason": "The product code and the item attribute agree.",
    }
    return labels, entry


def test_review_preserves_original_score_and_cannot_supply_a_prediction(tmp_path, snapshot):
    labels, entry = snapshot
    review = tmp_path / "review.json"
    review.write_text(json.dumps([entry]))
    report = run(tmp_path, 1, review=review)
    assert report["page_results"]["exact"] == 0
    assert report["reviewed"]["page_results"]["exact"] == 1
    assert json.loads((tmp_path / "ground-truth.json").read_text()) == labels
    (tmp_path / "fetch-log.json").write_text(json.dumps({entry["id"]: {"ok": False}}))
    failed = run(tmp_path, 1, review=review)
    assert failed["reviewed"]["page_results"]["exact"] == 0
    assert failed["reviewed"]["page_results"]["errors"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"original": ["altered"]},
        {"url_sha256": "0" * 64},
        {"html_sha256": "0" * 64},
        {"markers": ["A9", "nonexistent"]},
        {"reviewed": []},
        {"field": "unknown"},
    ],
)
def test_review_rejects_stale_or_unsupported_annotations(tmp_path, snapshot, change):
    labels, entry = snapshot
    review = tmp_path / "review.json"
    review.write_text(json.dumps([{**entry, **change}]))
    with pytest.raises(ValueError):
        reviewed_labels(tmp_path, labels, review)


def test_review_rejects_duplicate_annotation(tmp_path, snapshot):
    labels, entry = snapshot
    review = tmp_path / "review.json"
    review.write_text(json.dumps([entry, entry]))
    with pytest.raises(ValueError, match="Duplicate"):
        reviewed_labels(tmp_path, labels, review)

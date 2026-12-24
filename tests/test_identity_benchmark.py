"""Offline product identity baselines on synthetic pairs."""

import hashlib

import pytest

from examples import product_identity_benchmark as benchmark


def pair(**changes):
    return {
        "searched_brand": "AC-ME",
        "found_brand": "ac-me",
        "searched_number": " ＡＢ-01 ",
        "found_number": "ab-01",
        "searched_name": "Valve assembly",
        "found_name": "Assembly valve",
        "label": 1,
        **changes,
    }


def test_brand_and_identifier_normalize_independently():
    rows = [
        pair(),
        pair(found_brand="ACME"),
        pair(found_number="ab01"),
        pair(found_brand="Other", label=0),
        pair(found_number="AB-1", label=0),
    ]
    rules = benchmark.score(rows)["results"]
    assert rules["literal_brand_and_number"]["true_match"] == 1
    assert rules["literal_number_brand"]["true_match"] == 2
    assert rules["compact_number_brand"]["true_match"] == 3
    assert rules["compact_number_brand"]["false_accept"] == 0
    assert rules["literal_number"]["false_accept"] == rules["compact_number"]["false_accept"] == 1
    assert rules["title_token_set_90"]["false_accept"] == 2


@pytest.mark.parametrize("missing", [None, "", "  ", "---"])
def test_missing_fields_neither_match_nor_earn_rejection_credit(missing):
    rows = [
        pair(searched_number=missing, found_number=missing),
        pair(found_number=missing, label=0),
    ]
    rules = benchmark.score(rows)["results"]
    for name, result in rules.items():
        if name == "title_token_set_90":
            assert result["coverage"] == 1
            continue
        assert result["abstained_match"] == result["abstained_nonmatch"] == 1
        assert result["true_rejection"] == result["false_accept"] == 0
        assert result["precision"] is None
        assert result["recall"] == result["coverage"] == 0


def test_recall_includes_abstentions_and_precision_counts_only_acceptances():
    rows = [
        pair(),
        pair(found_brand=None, found_name=None),
        pair(found_number="AB-02"),
        pair(label=0),
        pair(found_brand="Other", label=0),
    ]
    rules = benchmark.score(rows)["results"]
    assert rules["literal_number_brand"] == {
        "true_match": 1,
        "false_accept": 1,
        "false_rejection": 1,
        "true_rejection": 1,
        "abstained_match": 1,
        "abstained_nonmatch": 0,
        "precision": 0.5,
        "recall": 0.33333,
        "coverage": 0.8,
    }
    assert rules["title_token_set_90"]["abstained_match"] == 1
    assert rules["literal_number"]["coverage"] == 1


@pytest.mark.parametrize("invalid", [None, "0", 2])
def test_invalid_labels_are_never_inferred(invalid):
    with pytest.raises(ValueError, match="binary label at row 2"):
        benchmark.score([pair(), pair(label=invalid)])


def test_local_parquet_reads_every_row_without_claiming_pilot_provenance(tmp_path):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    path = tmp_path / "pairs.parquet"
    rows = [pair(searched_part_id="one"), pair(searched_part_id="one", label=0)]
    pq.write_table(pa.Table.from_pylist(rows), path, row_group_size=1)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    report = benchmark.run(path)
    assert report["test_pairs"] == 2
    assert report["positive_pairs"] == report["negative_pairs"] == 1
    assert report["source_sha256"] == digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "revision" not in report
    assert report["results"]["number_ratio_95"]["precision"] == 0.5

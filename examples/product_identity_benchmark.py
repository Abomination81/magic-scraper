"""Run fixed product matching rules offline. Pass one local MARKT-PILOT Parquet file for JSON on stdout."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import unicodedata

import rapidfuzz
from rapidfuzz import fuzz

TEST_SHA256 = "144e800f9dacec58fb6524e8d0e8f7a1aa49abb68aca49a58d546368e488bbcc"
FIELDS = [f"{side}_{field}" for side in ("searched", "found") for field in ("brand", "number", "name")]


def literal(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold().strip()
    return text if any(c.isalnum() for c in text) else ""


def compact(text: str) -> str:
    return "".join(c for c in text if c.isalnum())


def predict(fields: dict[str, str]) -> dict[str, bool | None]:
    """The six pilot rules use compact brands. Also compare fully literal brand and number."""
    a, b = fields["searched_number"], fields["found_number"]
    x, y = fields["searched_brand"], fields["found_brand"]
    t, u = fields["searched_name"], fields["found_name"]
    same_number = a == b if a and b else None
    same_compact = compact(a) == compact(b) if a and b else None
    same_brand = compact(x) == compact(y) if x and y else None
    complete = same_number is not None and same_brand is not None
    return {
        "literal_brand_and_number": x == y and same_number if complete else None,
        "literal_number_brand": same_brand and same_number if complete else None,
        "compact_number_brand": same_brand and same_compact if complete else None,
        "literal_number": same_number,
        "compact_number": same_compact,
        "number_ratio_95": fuzz.ratio(a, b) >= 95 if a and b else None,
        "title_token_set_90": fuzz.token_set_ratio(t, u) >= 90 if t and u else None,
    }


def ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 5) if denominator else None


def score(rows):
    counts = defaultdict(Counter)
    pairs = positives = 0
    for row in rows:
        label = row.get("label")
        if type(label) not in (int, bool) or label not in (0, 1):
            raise ValueError(f"Expected binary label at row {pairs + 1}")
        predictions = predict({key: literal(row[key]) for key in FIELDS})
        for name, decision in predictions.items():
            counts[name][label, decision] += 1
        pairs += 1
        positives += label
    if not pairs:
        raise ValueError("No labeled pairs")

    results = {}
    for name, count in counts.items():
        tp, fp = count[1, True], count[0, True]
        results[name] = dict(
            true_match=tp,
            false_accept=fp,
            false_rejection=count[1, False],
            true_rejection=count[0, False],
            abstained_match=count[1, None],
            abstained_nonmatch=count[0, None],
            precision=ratio(tp, tp + fp),
            recall=ratio(tp, positives),
            coverage=ratio(pairs - count[1, None] - count[0, None], pairs),
        )
    return dict(test_pairs=pairs, positive_pairs=positives, negative_pairs=pairs - positives, results=results)


def run(path: Path) -> dict:
    import pyarrow.parquet as pq

    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
        source.seek(0)
        table = pq.ParquetFile(source).read(columns=[*FIELDS, "label"])
        report = score(table.to_pylist())
    if digest == TEST_SHA256:
        report.update(
            dataset="trettenmeier/markt-pilot",
            revision="033e7ec22172478f3faa39f872384e05436946a7",
            license="CC BY-SA 4.0",
        )
    return dict(
        mode="offline",
        scope="Fixed independent matching rules only. Scraper performance is unmeasured.",
        file=path.name,
        source_sha256=digest,
        rapidfuzz=rapidfuzz.__version__,
        unicode=unicodedata.unidata_version,
        literal="NFKC, casefold, trim",
        compact="Keep only alphanumerics after literal normalization.",
        brand="Compact for both number_brand rules. Literal for literal_brand_and_number.",
        missing="Abstain if any required field lacks alphanumerics. Recall includes all positive pairs.",
        **report,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    print(json.dumps(run(parser.parse_args().dataset), indent=2))

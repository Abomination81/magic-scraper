"""Regression cases for saved HTML tables with merged cells and generated link fields."""

import pytest
from bs4 import BeautifulSoup

from magic_scraper.page_tables import read_table


def records(markup):
    table = BeautifulSoup(f"<table>{markup}</table>", "lxml").table
    return read_table(table, "https://local.example/")[0]


@pytest.mark.parametrize("explicit", [True, False])
def test_two_column_group_headings_label_the_following_rows(explicit):
    header = "<tr><th>ID</th><th>Item</th></tr>"
    if explicit:
        header = f"<thead>{header}</thead>"
    rows = records(
        header
        + """
        <tbody><tr><th scope="rowgroup" colspan="2">Fruit</th></tr>
        <tr><td>01</td><td>apple</td></tr><tr><td>02</td><td>pear</td></tr></tbody>
        <tbody><tr><th colspan="2">Herbs</th></tr><tr><td>03</td><td>mint</td></tr></tbody>
        """
    )
    assert rows == [
        {"ID": "01", "Item": "apple", "_group": "Fruit"},
        {"ID": "02", "Item": "pear", "_group": "Fruit"},
        {"ID": "03", "Item": "mint", "_group": "Herbs"},
    ]


def test_two_column_data_and_row_headers_are_not_group_labels():
    rows = records("""
        <thead><tr><th>ID</th><th>Item</th></tr></thead>
        <tr><td colspan="2">unassigned</td></tr>
        <tr><th scope="row" colspan="1">01</th><td></td></tr>
        <tr><th scope="row" colspan="2">total</th></tr>
        """)
    assert rows == [
        {"ID": "unassigned", "Item": "unassigned"},
        {"ID": "01", "Item": ""},
        {"ID": "total", "Item": "total"},
    ]


def test_fully_spanned_empty_row_consumes_one_row_without_duplicating_the_record():
    rows = records("""
        <tr><th>ID</th><th>Value</th></tr>
        <tr><td rowspan="2">A</td><td rowspan="2">B</td></tr>
        <tr></tr><tr><td>C</td><td>D</td></tr>
        """)
    assert rows == [{"ID": "A", "Value": "B"}, {"ID": "C", "Value": "D"}]


def test_spans_expire_independently_and_stop_at_the_next_body():
    rows = records("""
        <thead><tr><th>ID</th><th>Value</th></tr></thead>
        <tbody><tr><td rowspan="0">A</td><td rowspan="3">B</td></tr>
        <tr></tr><tr></tr><tr><td>C</td></tr></tbody>
        <tbody><tr><td>D</td><td>E</td></tr></tbody>
        """)
    assert rows == [{"ID": "A", "Value": "B"}, {"ID": "A", "Value": "C"}, {"ID": "D", "Value": "E"}]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("source_columns", [("Item_links",), ("Item_link", "Item_links", "Item_link_urls")])
def test_link_lists_never_replace_source_columns(reverse, source_columns):
    cells = {"Item": '<a href="/one">A</a> <a href="/two">B</a>'}
    cells.update({name: f"original {name}" for name in source_columns})
    order = list(reversed(cells)) if reverse else list(cells)
    header = "".join(f"<th>{name}</th>" for name in order)
    data = "".join(f"<td>{cells[name]}</td>" for name in order)
    (row,) = records(f"<tr>{header}</tr><tr>{data}</tr>")
    urls = ["https://local.example/one", "https://local.example/two"]
    assert row["Item"] == "A B"
    for name in source_columns:
        assert row[name] == cells[name]
    first = "Item_link_url" if "Item_link" in cells else "Item_link"
    assert row[first] == urls[0]
    assert urls in row.values()


def test_ragged_rows_reserve_the_same_link_columns():
    rows = records("""
        <tr><th>Item</th><th>Item_link</th><th>Item_links</th></tr>
        <tr><td><a href="/one">A</a> <a href="/two">B</a></td></tr>
        <tr><td><a href="/one">C</a> <a href="/two">D</a></td><td>x</td><td>y</td></tr>
        """)
    for row in rows:
        assert row["Item_link_url"] == "https://local.example/one"
        assert row["Item_link_urls"] == ["https://local.example/one", "https://local.example/two"]
    assert rows[1]["Item_link"] == "x" and rows[1]["Item_links"] == "y"

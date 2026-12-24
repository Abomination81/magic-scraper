import copy
import json
from pathlib import Path

import pytest

from magic_scraper.openapi_expressions import Exchange
from magic_scraper.openapi_runtime import match_exchange, match_template, response_links
from magic_scraper.openapi_spec import build


def contract(document=None):
    if document is None:
        document = json.loads((Path(__file__).parent / "fixtures/response-link.json").read_text())["document"]
    return build(json.dumps(document), "json", "https://publisher.test/docs/openapi.json", 100)


@pytest.mark.parametrize(
    "template,url,values",
    [
        ("https://publisher.test/exports/{id}", "https://publisher.test/exports/7?filter=x", {"id": "7"}),
        (
            "https://publisher.test/files/{name}",
            "https://publisher.test/files/a%2Fb.csv",
            {"name": "a/b.csv"},
        ),
        (
            "https://publisher.test/files/{name}",
            "https://publisher.test/files/a%252Fb.csv",
            {"name": "a%2Fb.csv"},
        ),
        (
            "https://publisher.test/files/{name}",
            "https://publisher.test/files/%E9%9B%AA.csv",
            {"name": "雪.csv"},
        ),
        ("https://publisher.test/café/{name}", "https://publisher.test/caf%C3%A9/test", {"name": "test"}),
        ("https://publisher.test/%69tems/{id}", "https://publisher.test/items/7", {"id": "7"}),
        ("https://publisher.test/a/{id}/b/{id}", "https://publisher.test/a/7/b/7", {"id": "7"}),
        ("https://publisher.test/file.{ext}", "https://publisher.test/file.csv", {"ext": "csv"}),
    ],
)
def test_template_values_preserve_encoding_without_changing_hierarchy(template, url, values):
    result = match_template(template, url)
    assert result.found and result.value == values


@pytest.mark.parametrize(
    "template,url",
    [
        ("https://publisher.test/files/{name}", "https://other.test/files/a.csv"),
        ("https://publisher.test/files/{name}", "http://publisher.test/files/a.csv"),
        ("https://publisher.test/files/{name}", "https://publisher.test/files/a/b.csv"),
        ("https://publisher.test/files/{name}", "https://publisher.test/files/%FF.csv"),
        ("https://publisher.test/files/{name}", "https://publisher.test/files/%ZZ.csv"),
        ("https://publisher.test/a/{id}/b/{id}", "https://publisher.test/a/7/b/8"),
        ("https://publisher.test/{broken", "https://publisher.test/value"),
        ("https://publisher.test/api?x=1", "https://publisher.test/api?x=1"),
    ],
)
def test_wrong_origins_ambiguous_paths_and_invalid_encodings_do_not_match(template, url):
    assert not match_template(template, url).found


def test_multiple_parameters_in_one_segment_do_not_guess_a_split_or_backtrack():
    template = "https://publisher.test/" + "{a}{b}{c}{d}" * 16 + "/never"
    result = match_template(template, "https://publisher.test/" + "x" * 7000 + "/missing")
    assert result.reason == "ambiguous_path_parameter_segment"
    assert not match_template("https://publisher.test/" + "雪" * 1000, "https://publisher.test/item").found


def test_observed_export_matches_referenced_definition_and_response_link():
    value = contract()
    result = match_exchange([value], Exchange("https://publisher.test/api/exports/7", "GET", 200))
    assert result.found and result.value.path_values == {"id": "7"}
    assert result.value.operation["definition_pointer"] == "/components/pathItems/Export/get"
    links = response_links(result.value, 200)
    assert links.found and len(links.value) == 1
    assert links.value[0]["target_operation"] == "/paths/~1files~1{name}/get"
    assert not response_links(result.value, 404).found


def test_exact_paths_win_but_template_intersections_and_duplicate_descriptions_are_ambiguous():
    document = {
        "openapi": "3.1.1",
        "info": {},
        "paths": {
            "/{entity}/me": {"get": {"responses": {"200": {"description": "One"}}}},
            "/users/{id}": {"get": {"responses": {"200": {"description": "Two"}}}},
        },
    }
    exchange = Exchange("https://publisher.test/users/me", "GET", 200)
    assert match_exchange([contract(document)], exchange).reason == "ambiguous_operation_match"
    document["paths"]["/users/me"] = {
        "get": {"operationId": "exact", "responses": {"200": {"description": "Exact"}}}
    }
    value = contract(document)
    found = match_exchange([value], exchange)
    assert found.found and found.value.operation["operationId"] == "exact"
    other = copy.deepcopy(value)
    other["id"] = "other-document"
    assert match_exchange([value, other], exchange).reason == "ambiguous_operation_match"
    exchange.method = "POST"
    assert match_exchange([value], exchange).reason == "operation_match_missing"


def test_exact_response_without_links_does_not_fall_back_to_range_or_default_links():
    link = {"operationId": "target"}
    document = {
        "openapi": "3.1.1",
        "info": {},
        "paths": {
            "/source": {
                "get": {
                    "responses": {
                        "200": {"description": "No link"},
                        "2XX": {"description": "Range", "links": {"range": link}},
                        "default": {"description": "Default", "links": {"default": link}},
                    }
                }
            },
            "/target": {"get": {"operationId": "target", "responses": {"200": {"description": "Done"}}}},
        },
    }
    match = match_exchange([contract(document)], Exchange("https://publisher.test/source", "GET", 200)).value
    assert response_links(match, 200).value == []
    assert response_links(match, 201).value[0]["name"] == "range"
    assert response_links(match, 404).value[0]["name"] == "default"


def test_exact_path_in_one_description_does_not_override_another_matching_description():
    template = contract(
        {
            "openapi": "3.1.1",
            "info": {},
            "paths": {"/users/{id}": {"get": {"responses": {"200": {"description": "Template"}}}}},
        }
    )
    concrete = contract(
        {
            "openapi": "3.1.1",
            "info": {},
            "paths": {"/users/me": {"get": {"responses": {"200": {"description": "Concrete"}}}}},
        }
    )
    result = match_exchange([template, concrete], Exchange("https://publisher.test/users/me", "GET", 200))
    assert result.reason == "ambiguous_operation_match"

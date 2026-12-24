import copy
import hashlib
import json

import pytest

from magic_scraper.tableau_coverage import audit_tableau


def inventory():
    return {
        "workbook": "Owned workbook",
        "active": "Dashboard",
        "sheets": [
            {
                "name": "Dashboard",
                "worksheets": [
                    {
                        "name": "Records",
                        "columns": {
                            "value": [
                                {
                                    "name": "Business Name",
                                    "id": "name",
                                    "type": "string",
                                    "index": 0,
                                },
                                {
                                    "name": "ATTR(City)",
                                    "id": "city",
                                    "type": "string",
                                    "index": 1,
                                },
                            ]
                        },
                        "filters": {
                            "value": [
                                {
                                    "field": field,
                                    "type": "categorical",
                                    "isAllSelected": True,
                                    "exclude": False,
                                    "applied": [],
                                    "domain": {
                                        "value": {
                                            "kind": "sdk_default_domain",
                                            "count": 2,
                                            "truncated": False,
                                            "values": [
                                                {"native": "A"},
                                                {"native": "B"},
                                            ],
                                        }
                                    },
                                }
                                for field in ("Business Name", "City", "County")
                            ]
                        },
                        "tables": {"error": {"code": "permission_denied", "permission": True}},
                        "datasources": {
                            "value": [
                                {
                                    "name": "Source",
                                    "tables": {
                                        "error": {
                                            "code": "permission_denied",
                                            "permission": True,
                                        }
                                    },
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }


def worksheet(value):
    return value["sheets"][0]["worksheets"][0]


def audit(value=None, **options):
    return audit_tableau(value or inventory(), **options)["interfaces"][0]


def test_original_fields_and_aggregation_distinctions_are_preserved():
    row = audit(required_fields=["City", "County", "Unobserved"])
    assert row["columns"][1] == {
        "caption": "ATTR(City)",
        "field_id": "city",
        "type": "string",
        "index": 1,
        "aggregation_caption_hint": {"function": "ATTR", "label": "City"},
    }
    assert row["filter_context_only_fields"] == ["County"]
    assert [r["status"] for r in row["required_fields"]] == [
        "returned_aggregation_caption_hint",
        "filter_context_only",
        "not_observed",
    ]
    assert all(r["verified_source_value"] is False for r in row["required_fields"])


def test_ambiguous_captions_retain_both_ids():
    value = inventory()
    worksheet(value)["columns"]["value"].append(
        {"name": "Business Name", "id": "other-name", "type": "string", "index": 2}
    )
    row = audit(value, required_fields=["Business Name"])
    assert row["ambiguous_captions"] == ["Business Name"]
    assert row["required_fields"][0]["status"] == "ambiguous_returned_caption"
    assert row["required_fields"][0]["returned_field_ids"] == ["name", "other-name"]


@pytest.mark.parametrize("kind", ["truncated", "nonstring", "native_null", "duplicate", "count"])
def test_ineligible_domains_remain_visible(kind):
    value = inventory()
    domain = worksheet(value)["filters"]["value"][2]["domain"]["value"]
    if kind == "truncated":
        domain.update(count=3, truncated=True)
    elif kind == "nonstring":
        domain["values"][0]["native"] = 123
    elif kind == "native_null":
        domain["values"][0]["native"] = None
    elif kind == "duplicate":
        domain["values"][1]["native"] = "A"
    else:
        domain["count"] = 3
    row = audit(value)["filters"][2]
    assert not row["partition_candidate"] and row["concerns"]
    assert row["filter_context_only"]


def test_null_marker_is_retained_as_distinct_context():
    value = inventory()
    worksheet(value)["filters"]["value"][2]["domain"]["value"]["values"][0]["native"] = "%null%"
    row = audit(value)["filters"][2]
    assert row["domain"]["tableau_null_markers"] == 1
    assert row["partition_candidate"]
    assert row["partition_status"] == "requires_relevant_domain_and_selection_probe"


@pytest.mark.parametrize("selection", [(False, False), (None, False), (True, True), (True, None)])
def test_existing_or_unknown_selection_prevents_automatic_partition(selection):
    value = inventory()
    worksheet(value)["filters"]["value"][2].update(isAllSelected=selection[0], exclude=selection[1])
    assert not audit(value)["filters"][2]["partition_candidate"]


def test_underlying_denial_is_separate_from_summary_field_coverage():
    row = audit()
    assert len(row["columns"]) == 2
    assert row["underlying_tables"]["metadata_error"]["permission"]
    assert row["underlying_tables"]["row_access_verified"] is False
    assert row["datasource_tables"][0]["metadata_error"]["permission"]


def test_declared_underlying_table_does_not_establish_record_access():
    value = inventory()
    worksheet(value)["tables"] = {"value": [{"id": "table", "caption": "Data"}]}
    assert audit(value)["underlying_tables"] == {
        "metadata_error": None,
        "declared_tables": 1,
        "row_access_verified": False,
    }


def test_domain_permission_error_is_unavailable_not_empty_complete_domain():
    value = inventory()
    worksheet(value)["filters"]["value"][2]["domain"] = {
        "error": {"code": "permission_denied", "permission": True}
    }
    row = audit(value)["filters"][2]
    assert row["domain"]["available"] is False
    assert not row["partition_candidate"]


@pytest.mark.parametrize(
    "broken",
    [
        [],
        {},
        {"value": [], "error": {}},
        {"error": {"code": "denied", "permission": 1}},
    ],
)
def test_malformed_success_error_wrappers_are_rejected(broken):
    value = inventory()
    worksheet(value)["columns"] = broken
    with pytest.raises(ValueError):
        audit(value)


def test_unavailable_columns_do_not_claim_required_field_absent():
    value = inventory()
    worksheet(value)["columns"] = {"error": {"code": "unavailable"}}
    assert (
        audit(value, required_fields=["Unobserved"])["required_fields"][0]["status"]
        == "returned_columns_unavailable"
    )


def test_duplicate_source_field_ids_are_rejected():
    value = inventory()
    worksheet(value)["columns"]["value"][1]["id"] = "name"
    with pytest.raises(ValueError, match="duplicate field ID"):
        audit(value)


@pytest.mark.parametrize("required", [{}, "County", ["County", "County"]])
def test_invalid_required_fields_are_rejected(required):
    with pytest.raises(ValueError):
        audit(required_fields=required)


def test_optional_artifact_observations_do_not_establish_same_selection_or_source_completeness():
    profile = {
        "records": 5,
        "fields": {
            "Business Name": {
                "field_id": "name",
                "name": "Business Name",
                "populated": 5,
                "null": 0,
                "empty": 0,
                "asterisk_markers": 0,
            }
        },
    }
    report = {
        "status": "complete",
        "records": 5,
        "source_total": 5,
        "pages": 1,
        "coverage": "reader_pages_and_count_reconciled",
        "recipe": {"tableau": {"mode": "summary", "sheet": "Dashboard", "worksheet": "Records"}},
    }
    result = audit_tableau(inventory(), field_profile=profile, collection_report=report)
    assert result["collection"]["reported_complete"]
    assert result["collection"]["selection_alignment"] == "not_verified_by_this_audit"
    assert result["source_record_completeness"] == "not_established_by_metadata_audit"
    assert result["source_field_completeness"] == "not_established_by_metadata_audit"


def test_inputs_are_not_mutated():
    value = inventory()
    before = copy.deepcopy(value)
    audit(value)
    assert before == value


@pytest.mark.parametrize(
    "budget,value",
    [("MAX_JSON_NODES", 5), ("MAX_JSON_DEPTH", 2), ("MAX_TEXT_BYTES", 10)],
)
def test_metadata_budgets_are_enforced(monkeypatch, budget, value):
    monkeypatch.setattr("magic_scraper.tableau_coverage." + budget, value)
    with pytest.raises(ValueError, match="budget"):
        audit()


def test_nonfinite_metadata_rejected_before_audit():
    value = inventory()
    value["unexpected"] = float("nan")
    with pytest.raises(ValueError, match="finite JSON"):
        audit(value)


def test_raw_domain_and_applied_values_do_not_enter_summary():
    value = inventory()
    field = worksheet(value)["filters"]["value"][2]
    field["applied"] = [{"native": "PRIVATE_APPLIED_SENTINEL"}]
    field["domain"]["value"]["values"][0]["native"] = "PRIVATE_DOMAIN_SENTINEL"
    raw = json.dumps(audit_tableau(value))
    assert "PRIVATE_APPLIED_SENTINEL" not in raw and "PRIVATE_DOMAIN_SENTINEL" not in raw


def test_local_file_adapter_binds_inputs_and_output(tmp_path):
    from magic_scraper.tableau_coverage_files import run_audit

    source = tmp_path / "inventory.json"
    source.write_text(json.dumps(inventory()))
    output = tmp_path / "report.json"
    result = run_audit(source, output, required_fields=["County"])
    saved = json.loads(output.read_text())
    assert saved["inputs"]["inventory"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert result["artifact"]["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert output.stat().st_mode & 0o777 == 0o600
    assert result["interfaces"] == 1
    with pytest.raises(ValueError, match="separate"):
        run_audit(source, source)


@pytest.mark.parametrize("raw", ['{"key":1,"key":2}', '{"key":NaN}'])
def test_file_adapter_rejects_ambiguous_or_nonfinite_json(tmp_path, raw):
    from magic_scraper.tableau_coverage_files import read

    source = tmp_path / "bad.json"
    source.write_text(raw)
    with pytest.raises(ValueError):
        read(source)


def test_file_adapter_enforces_byte_bound(tmp_path):
    from magic_scraper.tableau_coverage_files import read

    source = tmp_path / "big.json"
    source.write_text('{"key":"value"}')
    with pytest.raises(ValueError, match="max_input_bytes"):
        read(source, max_input_bytes=5)


def test_parameter_context_is_bound_without_exporting_choices():
    value = inventory()
    value["parameters"] = {
        "value": [
            {
                "name": "State",
                "current": {"native": "PRIVATE_CURRENT", "alias": "PRIVATE_ALIAS"},
                "allowableCount": 52,
                "truncated": False,
            }
        ]
    }
    result = audit_tableau(value)
    assert result["parameter_context"]["observations"][0]["allowable_count"] == 52
    raw = json.dumps(result)
    assert "PRIVATE_CURRENT" not in raw and "PRIVATE_ALIAS" not in raw


def test_malformed_parameter_wrapper_is_rejected():
    value = inventory()
    value["parameters"] = {"value": "State"}
    with pytest.raises(ValueError):
        audit(value)


def test_integrated_cli_audits_without_changing_inputs(tmp_path, monkeypatch, capsys):
    import sys
    from magic_scraper.cli import main

    source = tmp_path / "inventory.json"
    source.write_text(json.dumps(inventory()))
    original = source.read_bytes()
    output = tmp_path / "audit.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "magic-scraper",
            "audit-tableau",
            "--inventory",
            str(source),
            "--required-field",
            "County",
            "--out",
            str(output),
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["interfaces"] == 1
    assert source.read_bytes() == original
    saved = json.loads(output.read_text())
    assert saved["inputs"]["inventory"]["sha256"] == hashlib.sha256(original).hexdigest()
    assert saved["interfaces"][0]["filter_context_only_fields"]


def test_integrated_cli_rejects_output_over_input(tmp_path, monkeypatch):
    import sys
    from magic_scraper.cli import main

    source = tmp_path / "inventory.json"
    source.write_text(json.dumps(inventory()))
    original = source.read_bytes()
    monkeypatch.setattr(
        sys, "argv", ["magic-scraper", "audit-tableau", "--inventory", str(source), "--out", str(source)]
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 3 and source.read_bytes() == original


@pytest.mark.parametrize("counts", [(5, 5, 5), (1, 1, 1)])
def test_contradictory_field_profile_counts_are_rejected(counts):
    profile = {
        "records": 5,
        "fields": {
            "Business Name": {
                "populated": counts[0],
                "null": counts[1],
                "empty": counts[2],
                "asterisk_markers": 0,
            }
        },
    }
    with pytest.raises(ValueError, match="reconcile"):
        audit_tableau(inventory(), field_profile=profile)

"""Ensure that invalid options cannot silently change the selected records."""

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from magic_scraper import keychain_results as store
from magic_scraper.keychain import mcp, read_result, run_tool, specialists
from magic_scraper.recipes import MISSING, pointer, pointer_set


@pytest.mark.parametrize("token", ["-1", "+1", "01", "١", "1 ", " 1", "0_1", "-", "1.0"])
def test_list_indices_and_object_keys_are_distinct(token):
    source = {"list": [{"id": 1}, {"id": 2}], "map": {token: 3}}
    path = f"/list/{token}"
    assert pointer(source, path) is MISSING
    assert pointer(source, f"/map/{token}") == 3
    for target in (path, path + "/id"):
        with pytest.raises(ValueError):
            pointer_set(source, target, 4)
    assert source["list"][-1]["id"] == 2


def test_escaped_paths_root_and_invalid_paths():
    source = {"": 1, "~2": 2, "a/b~": [0, 1]}
    assert pointer(source, "") is source
    assert pointer(source, "/") == 1
    assert pointer(source, "/~02") == 2
    assert pointer(source, "/~2") is MISSING
    assert pointer(source, "a") is MISSING
    changed = pointer_set(source, "/a~1b~0/1", 42)
    assert pointer(changed, "/a~1b~0/1") == 42 and source["a/b~"] == [0, 1]


async def test_invalid_indices_and_misspelled_options_at_tool_boundaries(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    root = store.start_run()
    store.save_index(root, {}, store.write_sections(root, {"records": [{"tags": ["a", "b"]}]}))
    result = await read_result(root.name, "records", fields=["/tags/0", "/tags/-1", "/tags/01"])
    assert result["rows"] == [{"/tags/0": "a"}]
    args = dict(run_ids=[root.name], keys=["/tags/-1"])
    audit = await run_tool("audit_saved_records", args)
    assert audit["status"] != "ok"
    args.update(keys=["/tags/0"], expected_totla=2)
    with pytest.raises(ToolError, match="expected_totla"):
        await specialists.call_tool("audit_saved_records", args)
    assert (await run_tool("audit_saved_records", args))["unknown"] == ["expected_totla"]
    with pytest.raises(ToolError, match="limti"):
        await mcp.call_tool("read_result", dict(run_id=root.name, section="records", limti=1))


@pytest.mark.parametrize("opts", [{"fields": ["id"]}, {"contains": "x"}, {"char_offset": 3}])
async def test_section_list_cannot_silently_ignore_row_selection(tmp_path, monkeypatch, opts):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    root = store.start_run()
    store.save_index(root, {}, store.write_sections(root, {"records": [{"id": 1}]}))
    with pytest.raises(ValueError, match="section"):
        await read_result(root.name, **opts)


async def test_verify_full_never_returns_unverified_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    root = store.start_run()
    store.save_index(root, {"status": "ok"}, store.write_sections(root, {"records": [{"id": 1}]}))
    (root / "records.jsonl").write_bytes(b'{"id":2}\n')
    assert (await read_result(root.name))["sections"] == {"records": 1}
    with pytest.raises(ValueError, match="section"):
        await read_result(root.name, verify_full=True)
    with pytest.raises(ValueError, match="changed"):
        await read_result(root.name, verify_full=True, output_dir=str(tmp_path / "out"))
    assert not list((tmp_path / "out").glob("*"))

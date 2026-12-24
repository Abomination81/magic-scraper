"""Durable Tableau reader pages, full exports, and independent reader replay."""

import hashlib
import json
import math

from .artifacts import atomic_write
from .harvest import Collector, sha
from .models import Observation, utcnow
from .recipes import canonical
from .tableau_browser import TableauApiError, TableauBrowser
from .tableau_spec import TableauQuery, is_view
from .urls import clean
from .credentials import fingerprint


def columns_schema(columns):
    if not isinstance(columns, list) or len(columns) > 5000:
        raise ValueError("tableau_invalid_columns")
    ids = []
    for col in columns:
        if not isinstance(col, dict) or any(
            not isinstance(col.get(k), str) or not col[k] for k in ("name", "id", "type")
        ):
            raise ValueError("tableau_invalid_column_metadata")
        ids.append(col["id"])
    if len(set(ids)) != len(ids):
        raise ValueError("tableau_duplicate_field_id")
    names = [c["name"] for c in columns]
    schema = [
        {**c, "output_key": c["name"] if names.count(c["name"]) == 1 else c["name"] + " [" + c["id"] + "]"}
        for c in columns
    ]
    if len({c["output_key"] for c in schema}) != len(schema):
        raise ValueError("tableau_ambiguous_output_column")
    return schema


def records_from_page(data, *, start, metadata):
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("tableau_invalid_page")
    if data.get("limited") is not False:
        raise ValueError("tableau_page_count_limited_or_unknown")
    if isinstance(data.get("isSummary"), bool) and data["isSummary"] != (metadata["mode"] == "summary"):
        raise ValueError("tableau_page_data_kind_mismatch")
    schema = columns_schema(data.get("columns"))
    records = []
    for i, cells in enumerate(data["rows"]):
        if not isinstance(cells, list) or len(cells) != len(schema):
            raise ValueError("tableau_row_column_mismatch")
        row = {
            "values": {},
            "formatted": {},
            "aliases": {},
            "_tableau": {
                "row": start + i + 1,
                "kind": metadata["mode"],
                "sheet": metadata["state"]["sheet"],
                "worksheet": metadata["state"]["worksheet"],
                "logical_table_id": metadata["logical_table_id"],
                "datasource_id": metadata["datasource_id"],
            },
        }
        for c, v in zip(schema, cells):
            if not isinstance(v, dict) or any(
                k not in v for k in ("native", "value", "formatted", "alias", "hasAlias")
            ):
                raise ValueError("tableau_invalid_data_value")
            key = c["output_key"]
            row["values"][key] = v["native"]
            row["formatted"][key] = v["formatted"]
            if v["hasAlias"]:
                row["aliases"][key] = v["alias"]
        records.append(row)
    return schema, records


class TableauCollector(Collector):
    def __init__(self, request, directory, *, client=None):
        r = request.recipe
        if not is_view(r.url) or r.method != "GET":
            raise ValueError("tableau_published_view_url_required")
        if r.pagination != "auto" or r.row_path not in (None, "") or r.item_path or r.start is not None:
            raise ValueError("tableau_adapter_owns_reader_pagination")
        if any((r.next_path, r.total_path, r.has_more_path, r.snapshot_path, r.page_param, r.limit_param)):
            raise ValueError("tableau_adapter_owns_metadata_contract")
        if r.key_paths and r.key_paths != ["/_tableau/row"]:
            raise ValueError("tableau_preserves_reader_row_positions_not_business_ids")
        if r.page_size > 10_000:
            raise ValueError("tableau_page_size_maximum_10000")
        self.query = r.tableau or TableauQuery()
        self.spec = None
        self.browser = None
        self.replayed = 0
        super().__init__(request, directory, client=client)

    def configure_access(self):
        from .tableau_access import configure_tableau_access

        configure_tableau_access(self.transport, self.request.recipe.url, self.request.recipe.access_binding)

    def validate_metadata(self, metadata):
        if not isinstance(metadata, dict) or any(
            type(metadata.get(k)) is not int or metadata[k] < 0 for k in ("total", "pages")
        ):
            raise ValueError("tableau_invalid_reader_counts")
        expected = self.request.recipe.tableau_state_hash
        if expected and fingerprint(metadata.get("state")) != expected:
            raise ValueError("tableau_inventory_selection_changed")
        total, pages = metadata["total"], metadata["pages"]
        if (total == 0 and pages != 0) or (total > 0 and not 1 <= pages <= total):
            raise ValueError("tableau_inconsistent_reader_counts")
        if metadata["mode"] != self.query.mode:
            raise ValueError("tableau_data_kind_changed")
        if self.request.recipe.expected_count is not None and total != self.request.recipe.expected_count:
            raise ValueError("expected_count_disagrees_with_source_total")
        saved = self.store.get("tableau")
        if saved and metadata != saved["metadata"]:
            raise ValueError("tableau_reader_count_or_selection_changed")
        return saved or {
            "metadata": metadata,
            "phase": "rows",
            "verify_page": 0,
            "schema": None,
            "effective_page_size": None,
            "reconciled": False,
        }

    def validate_local(self):
        pages = self.store.db.execute("SELECT number,rows_hash,row_count,added FROM pages ORDER BY number")
        seen = 0
        digest = hashlib.sha256()
        for expected_number, (number, rows_hash, row_count, added) in enumerate(pages, 1):
            self.store.tick()
            if number != expected_number or row_count != added:
                raise ValueError("tableau_page_checkpoint_corrupt")
            rows = []
            for ordinal, key, body, body_hash in self.store.db.execute(
                "SELECT ordinal,key,body,body_hash FROM records WHERE page=? ORDER BY ordinal", (number,)
            ):
                self.store.tick()
                row = json.loads(body)
                seen += 1
                if (
                    ordinal != seen
                    or row.get("_tableau", {}).get("row") != ordinal
                    or key != sha(canonical([ordinal]))
                    or sha(body) != body_hash
                ):
                    raise ValueError("tableau_record_checkpoint_corrupt")
                rows.append(row)
            if len(rows) != row_count or sha(canonical(rows)) != rows_hash:
                raise ValueError("tableau_page_record_hash_mismatch")
            digest.update(canonical([number, rows_hash, row_count]).encode())
        if seen != self.store.state["row_count"]:
            raise ValueError("tableau_record_count_checkpoint_corrupt")
        page_count = self.store.db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        if page_count != self.store.state["page_count"] or not 0 <= self.spec["verify_page"] <= page_count:
            raise ValueError("tableau_page_count_checkpoint_corrupt")
        if self.spec.get("pages_hash") and digest.hexdigest() != self.spec["pages_hash"]:
            raise ValueError("tableau_sealed_pages_changed")
        return digest.hexdigest()

    async def page(self, index):
        data = await self.browser.call("page", page=index)
        start = index * (self.spec["effective_page_size"] or 0)
        schema, rows = records_from_page(data, start=start, metadata=self.spec["metadata"])
        if self.spec["schema"] is not None and schema != self.spec["schema"]:
            raise ValueError("tableau_columns_changed")
        if self.spec["effective_page_size"] is None:
            self.spec["effective_page_size"] = len(rows)
            if (
                not rows
                or math.ceil(self.spec["metadata"]["total"] / len(rows)) != self.spec["metadata"]["pages"]
            ):
                raise ValueError("tableau_page_layout_disagrees_with_reader")
        expected = min(self.spec["effective_page_size"], self.spec["metadata"]["total"] - start)
        if len(rows) != expected:
            raise ValueError("tableau_page_row_count_mismatch")
        self.spec["schema"] = schema
        return data, rows

    async def compare_page(self, index):
        _, rows = await self.page(index)
        saved = self.store.db.execute("SELECT rows_hash FROM pages WHERE number=?", (index + 1,)).fetchone()
        if not saved or saved[0] != sha(canonical(rows)):
            raise ValueError("tableau_reader_page_changed")
        self.replayed += 1

    async def collect(self):
        try:
            self.browser = TableauBrowser(
                self.robots, timeout=self.request.timeout, mode=self.request.browser
            )
            async with self.browser:
                await self.browser.call("select", query=self.query.model_dump())
                metadata = await self.browser.call("open", pageSize=self.request.recipe.page_size)
                self.spec = self.validate_metadata(metadata)
                self.validate_local()
                with self.store.db:
                    self.store.set("tableau", self.spec)
                self.store.update(
                    source_total=metadata["total"],
                    plan={
                        **self.store.state["plan"],
                        "adapter": "tableau",
                        "row_path": "",
                        "key_paths": ["/_tableau/row"],
                    },
                )
                if self.spec["phase"] == "rows":
                    # Readers are session-bound. Verify the entire committed prefix before appending.
                    for index in range(self.store.state["page_count"]):
                        await self.compare_page(index)
                    while self.store.state["page_count"] < metadata["pages"]:
                        if self.pages_this_run >= self.request.max_pages:
                            self.store.update(status="partial", reason="page_budget_exhausted")
                            return
                        index = self.store.state["page_count"]
                        data, rows = await self.page(index)
                        new, duplicates = self.store.prepare_records(
                            rows, self.store.state["plan"], self.request.recipe.url
                        )
                        if duplicates or len(new) != len(rows):
                            raise ValueError("tableau_row_position_repeated")
                        if self.store.state["row_count"] + len(rows) > self.request.max_records:
                            self.store.update(status="partial", reason="record_budget_exhausted")
                            return
                        if (
                            self.store.state["records_bytes"]
                            + sum(len(b.encode()) + 1 for b, _ in new.values())
                            > self.request.max_output_bytes
                        ):
                            self.store.update(status="partial", reason="output_byte_budget_exhausted")
                            return
                        body = canonical(data)
                        observation = Observation(
                            requested_url=self.request.recipe.url,
                            url=self.request.recipe.url,
                            status_code=200,
                            content_hash=sha(body),
                            size=len(body.encode()),
                            state="accessible",
                            engine=self.browser.runtime.selected,
                        )
                        self.store.commit_page(
                            self.request.recipe.url,
                            observation,
                            rows,
                            self.store.state["plan"],
                            self.request.recipe.url,
                            "",
                            {"total": metadata["total"], "snapshot": None},
                            new,
                            0,
                            body={"tableau_reader_page": index},
                            checkpoint=lambda db: self.store.set("tableau", self.spec),
                        )
                        self.pages_this_run += 1
                    if self.store.state["row_count"] != metadata["total"]:
                        raise ValueError("tableau_reader_total_mismatch")
                    self.spec.update(phase="verify", pages_hash=self.validate_local())
                    with self.store.db:
                        self.store.set("tableau", self.spec)
                    metadata = await self.browser.call("open", pageSize=self.request.recipe.page_size)
                    self.validate_metadata(metadata)
                for index in range(self.spec["verify_page"], metadata["pages"]):
                    await self.compare_page(index)
                    self.spec["verify_page"] = index + 1
                    with self.store.db:
                        self.store.set("tableau", self.spec)
                if await self.browser.call("state") != metadata["state"]:
                    raise ValueError("tableau_selection_changed_during_collection")
                self.spec.update(phase="complete", reconciled=True)
                state = {
                    **self.store.state,
                    "status": "complete",
                    "reason": "",
                    "next_url": None,
                    "terminal_reason": "reader_pages_and_count_reconciled",
                    "updated_at": utcnow(),
                }
                with self.store.db:
                    self.store.set("tableau", self.spec)
                    self.store.set("state", state)
                self.store.state = state
        except TableauApiError as exc:
            status = "partial" if exc.permission or exc.limit else "failed"
            reason = str(exc)
            if self.browser and self.browser.access_failure:
                status = "partial"
                reason = "fetch:" + self.browser.access_failure
            retry_at = max((s.get("retry_at", 0) for s in self.transport.access.states.values()), default=0)
            self.store.fail(self.request.recipe.url, status, reason, retry_after_at=retry_at)
        finally:
            if self.browser:
                with self.store.db:
                    self.store.set("tableau_browser", self.browser.evidence())

    def report(self):
        self.spec = self.store.get("tableau")
        if self.spec and self.store.state["status"] == "complete":
            self.validate_local()
        report = super().report()
        report["adapter"] = {
            "name": "tableau",
            "mode": self.query.mode,
            "replayed_pages_this_run": self.replayed,
            "browser": self.store.get("tableau_browser"),
        }
        if self.spec:
            metadata = self.spec["metadata"]
            report["adapter"].update(
                phase=self.spec["phase"],
                worksheet=metadata["state"]["worksheet"],
                sheet=metadata["state"]["sheet"],
                source_rows=metadata["total"],
                reader_pages=metadata["pages"],
                verified_pages=self.spec["verify_page"],
                reconciled=self.spec["reconciled"],
                pages_sha256=self.spec.get("pages_hash"),
            )
            path = self.directory / "tableau-metadata.json"
            atomic_write(
                path, json.dumps(clean({"metadata": metadata, "columns": self.spec["schema"]}), indent=2)
            )
            report["artifacts"]["source_metadata"] = str(path)
            profiles = {
                c["output_key"]: {
                    "field_id": c["id"],
                    "name": c["name"],
                    "populated": 0,
                    "null": 0,
                    "empty": 0,
                    "asterisk_markers": 0,
                }
                for c in self.spec["schema"] or []
            }
            for (body,) in self.store.db.execute("SELECT body FROM records ORDER BY ordinal"):
                row = json.loads(body)
                for key, profile in profiles.items():
                    value = row["values"].get(key)
                    category = (
                        "null"
                        if value is None
                        else "empty"
                        if isinstance(value, str) and not value.strip()
                        else "populated"
                    )
                    profile[category] += 1
                    if profile["name"].startswith("ATTR(") and row["formatted"].get(key) == "*":
                        profile["asterisk_markers"] += 1
            profile_path = self.directory / "tableau-field-profile.json"
            atomic_write(
                profile_path,
                json.dumps(
                    {
                        "records": report["records"],
                        "fields": profiles,
                        "note": "Asterisk markers in ATTR columns may indicate multiple aggregated values; they are not verified individual contacts.",
                    },
                    indent=2,
                ),
            )
            report["artifacts"]["field_profile"] = str(profile_path)
            if report["status"] == "complete":
                report["coverage"] = "reader_pages_and_count_reconciled"
        report["snapshot_consistency"] = "source_changed" if "changed" in report["reason"] else "unverified"
        report["deduplication"] = "reader_row_position_identical_values_preserved"
        report["limitations"].extend(
            [
                "Summary rows are worksheet aggregates; underlying and data-source tables require their own selections and permissions.",
                "Reader counts and matching page replays are source observations, not independent business-ID reconciliation or a transactional snapshot.",
                "A new browser reader replays the committed prefix before appending. Verification may span reader sessions. Browser resource byte limits are enforced after transfers; SDK page JSON has a separate bound.",
            ]
        )
        atomic_write(self.directory / "job.json", json.dumps(report, indent=2))
        return report

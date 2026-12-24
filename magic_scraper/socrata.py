"""SODA 2.1/3.0 row collection with durable keyset traversal and version/ID reconciliation."""

import hashlib
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from .artifacts import atomic_write
from .harvest import Collector, sha
from .models import utcnow
from .recipes import canonical, resolved_body
from .socrata_spec import endpoint, parse_query, projection, soda3_body
from .urls import clean


class Stopped(Exception):
    pass


class TooLarge(Exception):
    pass


def row_identity(row):
    if (
        not isinstance(row, dict)
        or type(row.get(":id")) not in (str, int)
        or row[":id"] == ""
        or len(str(row[":id"])) > 2000
    ):
        raise ValueError("socrata_stable_row_id_missing_or_invalid")
    value = row.get(":updated_at")
    if value is not None and type(value) not in (str, int):
        raise ValueError("socrata_row_version_invalid")
    return canonical(row[":id"]), sha(canonical([row[":id"]])), canonical(value)


class SocrataCollector(Collector):
    def __init__(self, request, directory, *, client=None):
        recipe = request.recipe
        identity = endpoint(recipe.url)
        if not identity:
            raise ValueError("socrata_resource_metadata_or_soda3_endpoint_required")
        protocol, self.dataset = identity
        self.protocol = "2.1" if protocol == "metadata" else protocol
        if (
            recipe.pagination != "auto"
            or recipe.row_path not in (None, "")
            or recipe.item_path
            or recipe.start is not None
        ):
            raise ValueError("socrata_adapter_owns_row_pagination_and_shape")
        if recipe.key_paths and recipe.key_paths != ["/:id"]:
            raise ValueError("socrata_record_key_must_be_system_id")
        if any((recipe.next_path, recipe.total_path, recipe.has_more_path, recipe.snapshot_path)):
            raise ValueError("socrata_adapter_owns_metadata_contract")
        parts = urlsplit(recipe.url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        params = {}
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            if k in params:
                raise ValueError("socrata_duplicate_query_parameter")
            params[k] = v
        self.credentials = {k: v for k, v in params.items() if k == "$$app_token"}
        self.parameters = {}
        self.extra = {}
        body = resolved_body(recipe, request.requests_dir)
        if self.protocol == "3.0":
            if set(params) - {"query", "$$app_token"}:
                raise ValueError("socrata_unsupported_soda3_url_option")
            if body is not None and "query" in params:
                raise ValueError("socrata_query_defined_twice")
            body = body if body is not None else {"query": params.get("query", "SELECT *")}
            self.columns, self.where = soda3_body(body)
            self.parameters = body.get("parameters", {})
            self.query_url = self.origin + f"/api/v3/views/{self.dataset}/query.json"
        else:
            if recipe.method != "GET":
                raise ValueError("socrata_soda2_requires_get")
            known = {
                "$select",
                "$where",
                "$limit",
                "$offset",
                "$order",
                "$q",
                "$query",
                "$$app_token",
                "$$exclude_system_fields",
            }
            if set(params) - known:
                raise ValueError("socrata_unsupported_soda2_query_option")
            if "$query" in params:
                if any(k in params for k in ("$select", "$where", "$q")):
                    raise ValueError("socrata_full_query_and_filter_options_conflict")
                self.columns, self.where = parse_query(params["$query"])
            else:
                self.columns, self.where = projection(params.get("$select", "*")), params.get("$where", "")
                # Validate the predicate as one complete WHERE clause; do not drop injected clauses.
                if self.where:
                    parsed = parse_query("SELECT * WHERE " + self.where)
                    if parsed[1] != self.where.strip():
                        raise ValueError("socrata_where_contains_another_clause")
                if "$q" in params:
                    self.extra["$q"] = params["$q"]
            self.query_url = self.origin + f"/resource/{self.dataset}.json"
        self.metadata_url = self.origin + f"/api/views/{self.dataset}.json"
        if self.credentials:
            self.metadata_url += "?" + urlencode(self.credentials)
        self.spec = None
        super().__init__(request, directory, client=client)
        self.native_spec = dict(
            source_url=recipe.url,
            source_method=recipe.method,
            source_body=self.template,
            binding=recipe.access_binding,
            adapter="socrata",
            resource=self.origin + "/" + self.dataset,
            endpoints=[
                ("GET", self.metadata_url.split("?")[0]),
                ("POST" if self.protocol == "3.0" else "GET", self.query_url),
            ],
        )

    async def observe(self, url, body=None):
        if body is not None:
            if self.protocol != "3.0" or url.split("?")[0] != self.query_url:
                raise ValueError("socrata_post_endpoint_changed")
            return await self.transport.request("POST", url, json_body=body, read_only=True)
        return await self.transport.get(url, refresh=True)

    def query(self, *, phase="rows", cursor=None, size=None):
        where = self.where
        if cursor is not None:
            if type(cursor) not in (str, int):
                raise ValueError("socrata_invalid_cursor")
            literal = "'" + cursor.replace("'", "''") + "'" if isinstance(cursor, str) else str(cursor)
            where = ("(" + where + ") AND " if where else "") + ":id > " + literal
        if phase == "count":
            selected = "count(*) AS v3_count"
        elif phase == "verify":
            selected = ":id,:updated_at"
        else:
            columns = list(self.columns)
            if ":*" not in columns:
                columns += [c for c in (":id", ":updated_at") if c not in columns]
            selected = ",".join(columns)
        if self.protocol == "2.1":
            params = {**self.credentials, **self.extra, "$select": selected}
            if where:
                params["$where"] = where
            if phase != "count":
                params.update({"$order": ":id", "$limit": size})
            url = self.query_url + "?" + urlencode(params)
            if len(url) > 8000:
                raise ValueError("socrata_get_query_too_long_use_soda3")
            return self.register_native(url, phase=phase), None
        sql = "SELECT " + selected + (" WHERE " + where if where else "")
        if phase != "count":
            sql += " ORDER BY :id LIMIT " + str(size)
        body = {
            "query": sql,
            "includeSystem": True,
            "includeSynthetic": False,
            "orderingSpecifier": "total",
            "timeout": max(1, int(self.request.timeout)),
        }
        if self.parameters:
            body["parameters"] = self.parameters
        url = self.query_url + ("?" + urlencode(self.credentials) if self.credentials else "")
        return self.register_native(url, body, phase=phase), body

    async def response(self, url, body=None, *, split=False):
        observation = await self.fetch(url, body)
        if observation is None:
            reason = self.store.state["reason"]
            if split and reason == "fetch:truncated":
                self.store.update(status="partial", reason="socrata_shrinking_response", failure_count=0)
                raise TooLarge()
            if reason == "fetch:budget_exhausted":
                self.store.update(
                    status="partial", reason="request_or_byte_budget_exhausted", failure_count=0
                )
            raise Stopped()
        if observation.redirects:
            raise ValueError("socrata_redirect_requires_new_endpoint")
        return self.decode(observation), observation

    async def metadata(self):
        data, _ = await self.response(self.register_native(self.metadata_url, phase="metadata"))
        if (
            not isinstance(data, dict)
            or data.get("id") != self.dataset
            or not isinstance(data.get("columns"), list)
        ):
            raise ValueError("socrata_dataset_metadata_identity_mismatch")
        if data.get("viewType", "tabular") != "tabular":
            raise ValueError("socrata_non_tabular_asset")
        fields = [
            {k: c.get(k) for k in ("fieldName", "dataTypeName", "id")}
            for c in data["columns"]
            if isinstance(c, dict)
        ]
        if len(fields) != len(data["columns"]) or any(
            not isinstance(c["fieldName"], str)
            or not c["fieldName"]
            or not isinstance(c["dataTypeName"], str)
            for c in fields
        ):
            raise ValueError("socrata_invalid_column_metadata")
        available = {c["fieldName"] for c in fields}
        if any(
            c not in ("*", ":*", ":id", ":updated_at", ":created_at") and c not in available
            for c in self.columns
        ):
            raise ValueError("socrata_selected_column_not_in_metadata")
        schema_hash = sha(
            canonical(
                {
                    "columns": fields,
                    "rowIdentifierColumnId": data.get("rowIdentifierColumnId"),
                    "query": data.get("query"),
                }
            )
        )
        markers = {k: data.get(k) for k in ("rowsUpdatedAt", "viewLastModified", "publicationDate")}
        saved = self.store.get("socrata")
        if saved and saved["schema_hash"] != schema_hash:
            raise ValueError("socrata_schema_or_view_query_changed")
        if saved and saved["markers"] != markers:
            raise ValueError("socrata_source_markers_changed")
        count_data, _ = await self.response(*self.query(phase="count"))
        if not isinstance(count_data, list) or len(count_data) != 1 or not isinstance(count_data[0], dict):
            raise ValueError("socrata_invalid_count_response")
        count = count_data[0].get("v3_count")
        if type(count) not in (str, int) or not re.fullmatch(r"\d{1,18}", str(count)):
            raise ValueError("socrata_invalid_count")
        count = int(count)
        if saved and saved["count"] != count:
            raise ValueError("socrata_source_count_changed")
        if self.request.recipe.expected_count is not None and self.request.recipe.expected_count != count:
            raise ValueError("expected_count_disagrees_with_source_total")
        if count > self.request.max_inventory_ids:
            self.store.update(status="partial", reason="socrata_inventory_budget_exhausted")
            raise Stopped()
        self.spec = saved or {
            "schema_hash": schema_hash,
            "markers": markers,
            "count": count,
            "phase": "rows",
            "cursor": None,
            "verify_cursor": None,
            "verify_count": 0,
            "batch_size": min(self.request.recipe.page_size, 50_000),
            "reconciled": False,
        }
        with self.store.db:
            self.store.set("socrata", self.spec)
            self.store.set("socrata_metadata", clean(data))
        self.store.update(
            source_total=count,
            plan={**self.store.state["plan"], "adapter": "socrata", "row_path": "", "key_paths": ["/:id"]},
        )

    def initialize(self):
        self.store.db.executescript("""
          CREATE TABLE IF NOT EXISTS socrata_inventory(
            phase TEXT NOT NULL, row_id TEXT NOT NULL, record_key TEXT NOT NULL, version TEXT NOT NULL,
            PRIMARY KEY(phase,row_id), UNIQUE(phase,record_key));
        """)

    def inventory_hash(self, phase):
        digest = hashlib.sha256()
        count = 0
        for row_id, key, version in self.store.db.execute(
            "SELECT row_id,record_key,version FROM socrata_inventory WHERE phase=? ORDER BY row_id", (phase,)
        ):
            self.store.tick()
            if key != sha(canonical([json.loads(row_id)])):
                raise ValueError("socrata_inventory_key_corrupt")
            digest.update((canonical([row_id, version]) + "\n").encode())
            count += 1
        expected = self.spec.get(phase + "_hash")
        expected_count = self.store.state["row_count"] if phase == "observed" else self.spec["verify_count"]
        if count != expected_count:
            raise ValueError("socrata_inventory_count_disagrees_with_checkpoint")
        if expected and (expected != digest.hexdigest() or count != self.spec["count"]):
            raise ValueError("socrata_inventory_checkpoint_changed")
        return digest.hexdigest()

    def validate_checkpoint(self):
        self.inventory_hash("observed")
        self.inventory_hash("verify")
        last_id, count = None, 0
        for key, body, body_hash, row_id, version in self.store.db.execute("""
            SELECT r.key,r.body,r.body_hash,i.row_id,i.version FROM records r
            LEFT JOIN socrata_inventory i ON i.phase='observed' AND i.record_key=r.key
            ORDER BY r.ordinal
        """):
            self.store.tick()
            row = json.loads(body)
            identity = row_identity(row)
            if sha(body) != body_hash or identity != (row_id, key, version):
                raise ValueError("socrata_inventory_record_mismatch")
            last_id = row[":id"]
            count += 1
        if count != self.store.state["row_count"] or self.spec["cursor"] != last_id:
            raise ValueError("socrata_row_cursor_disagrees_with_checkpoint")
        cursor = self.spec["verify_cursor"]
        if (self.spec["verify_count"] == 0 and cursor is not None) or (
            self.spec["verify_count"] > 0
            and not self.store.db.execute(
                "SELECT 1 FROM socrata_inventory WHERE phase='verify' AND row_id=?",
                (canonical(cursor),),
            ).fetchone()
        ):
            raise ValueError("socrata_verification_cursor_disagrees_with_checkpoint")

    def validate_rows(self, rows):
        if not isinstance(rows, list):
            raise ValueError("socrata_record_array_missing")
        identities = [row_identity(row) for row in rows]
        if len({i[0] for i in identities}) != len(identities):
            raise ValueError("socrata_duplicate_id_in_page")
        return identities

    async def collect(self):
        try:
            self.initialize()
            await self.metadata()
            self.validate_checkpoint()
            if self.store.state["page_count"]:
                anchor = self.store.get("anchor")
                anchor_options = self.store.get("socrata_anchor")
                expected = self.query(size=anchor_options["size"])
                if (anchor["url"], anchor.get("body")) != expected:
                    raise ValueError("socrata_anchor_request_changed")
                rows, _ = await self.response(*expected)
                self.validate_rows(rows)
                if sha(canonical(rows)) != anchor["rows_hash"]:
                    raise ValueError("source_anchor_changed_since_checkpoint")
                self.store.update(resume_anchor_checks=self.store.state["resume_anchor_checks"] + 1)
            while self.spec["phase"] in ("rows", "verify"):
                phase = self.spec["phase"]
                seen = self.store.state["row_count"] if phase == "rows" else self.spec["verify_count"]
                if (
                    phase == "rows"
                    and seen < self.spec["count"]
                    and self.pages_this_run >= self.request.max_pages
                ):
                    self.store.update(status="partial", reason="page_budget_exhausted")
                    return
                size = self.spec["batch_size"] if seen < self.spec["count"] else 1
                cursor = self.spec["cursor" if phase == "rows" else "verify_cursor"]
                url, body = self.query(phase=phase, cursor=cursor, size=size)
                try:
                    rows, observation = await self.response(url, body, split=True)
                except TooLarge:
                    if size == 1:
                        raise ValueError("socrata_single_record_exceeds_response_cap") from None
                    self.spec["batch_size"] = max(1, size // 2)
                    with self.store.db:
                        self.store.set("socrata", self.spec)
                    continue
                identities = self.validate_rows(rows)
                if seen + len(rows) > self.spec["count"]:
                    raise ValueError("socrata_rows_exceed_source_count")
                if not rows:
                    if seen != self.spec["count"]:
                        raise ValueError("socrata_early_pagination_end")
                    if phase == "rows":
                        self.spec = {
                            **self.spec,
                            "phase": "verify",
                            "observed_hash": self.inventory_hash("observed"),
                        }
                        with self.store.db:
                            self.store.set("socrata", self.spec)
                        await self.metadata()
                        continue
                    await self.finish()
                    return
                if rows[-1][":id"] == cursor:
                    raise ValueError("socrata_keyset_cursor_not_advancing")
                if phase == "rows":
                    state = self.store.state
                    new, duplicates = self.store.prepare_records(rows, state["plan"], url)
                    if duplicates:
                        raise ValueError("socrata_keyset_repeated_record")
                    if state["row_count"] + len(new) > self.request.max_records:
                        self.store.update(status="partial", reason="record_budget_exhausted")
                        return
                    if (
                        state["records_bytes"] + sum(len(b.encode()) + 1 for b, _ in new.values())
                        > self.request.max_output_bytes
                    ):
                        self.store.update(status="partial", reason="output_byte_budget_exhausted")
                        return
                    pending = {**self.spec, "cursor": rows[-1][":id"]}

                    def checkpoint(db):
                        db.executemany("INSERT INTO socrata_inventory VALUES ('observed',?,?,?)", identities)
                        self.store.set("socrata", pending)
                        if not state["page_count"]:
                            self.store.set("socrata_anchor", {"size": size})

                    self.store.commit_page(
                        url,
                        observation,
                        rows,
                        state["plan"],
                        self.request.recipe.url,
                        "",
                        {"total": self.spec["count"], "snapshot": None},
                        new,
                        0,
                        body=body,
                        checkpoint=checkpoint,
                    )
                    self.spec = pending
                    self.pages_this_run += 1
                else:
                    pending = {
                        **self.spec,
                        "verify_cursor": rows[-1][":id"],
                        "verify_count": seen + len(rows),
                    }
                    with self.store.db:
                        self.store.db.executemany(
                            "INSERT INTO socrata_inventory VALUES ('verify',?,?,?)", identities
                        )
                        self.store.set("socrata", pending)
                    self.spec = pending
        except Stopped:
            return

    async def finish(self):
        await self.metadata()
        self.inventory_hash("observed")
        difference = self.store.db.execute("""SELECT row_id,version FROM socrata_inventory WHERE phase='observed'
          EXCEPT SELECT row_id,version FROM socrata_inventory WHERE phase='verify' LIMIT 1""").fetchone()
        if difference or self.spec["verify_count"] != self.store.state["row_count"]:
            raise ValueError("socrata_id_or_row_version_changed")
        self.spec = {
            **self.spec,
            "phase": "complete",
            "reconciled": True,
            "verify_hash": self.inventory_hash("verify"),
        }
        state = {
            **self.store.state,
            "status": "complete",
            "reason": "",
            "next_url": None,
            "terminal_reason": "id_and_row_version_reconciled",
            "updated_at": utcnow(),
        }
        with self.store.db:
            self.store.set("socrata", self.spec)
            self.store.set("state", state)
        self.store.state = state

    def report(self):
        spec = self.store.get("socrata")
        if spec and self.store.state["status"] == "complete":
            self.spec = spec
            self.validate_checkpoint()
        report = super().report()
        if spec:
            self.spec = spec
            if report["status"] == "complete":
                self.inventory_hash("observed")
                self.inventory_hash("verify")
            versioned = self.store.db.execute(
                "SELECT COUNT(*) FROM socrata_inventory WHERE phase='observed' AND version!='null'"
            ).fetchone()[0]
            report["adapter"] = {
                "name": "socrata",
                "protocol": self.protocol,
                "dataset": self.dataset,
                "phase": spec["phase"],
                "source_count": spec["count"],
                "verification_rows": spec["verify_count"],
                "rows_with_version": versioned,
                "ids_and_available_versions_reconciled": spec["reconciled"],
                "observed_inventory_sha256": spec.get("observed_hash"),
                "verified_inventory_sha256": spec.get("verify_hash"),
                "source_markers": spec["markers"],
            }
            if report["status"] == "complete" and spec["reconciled"]:
                report["coverage"] = "id_and_row_version_reconciled"
            report["snapshot_consistency"] = (
                "observed_source_markers_consistent"
                if any(v is not None for v in spec["markers"].values())
                else "unverified"
            )
            if "changed" in report["reason"]:
                report["snapshot_consistency"] = "source_changed"
            path = self.directory / "socrata-metadata.json"
            atomic_write(path, json.dumps(self.store.get("socrata_metadata"), indent=2))
            report["artifacts"]["source_metadata"] = str(path)
            report["limitations"].append(
                "ID/version reconciliation compares observations over time, not a transactionally consistent snapshot. Missing row versions and changes after verification remain uncertainty; exports, blobs and aggregate queries require other contracts."
            )
        atomic_write(self.directory / "job.json", json.dumps(report, indent=2))
        return report

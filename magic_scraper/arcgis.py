"""Durable ArcGIS ID inventories, exact feature batches, and final membership reconciliation."""

import hashlib
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .arcgis_spec import is_layer
from .artifacts import atomic_write
from .harvest import Collector, sha
from .recipes import canonical, escape, resolved_body
from .urls import clean, safe_url
from .models import utcnow

MIN_ID, MAX_ID = -(2**63), 2**63 - 1
CONTROL = {
    "f",
    "returnidsonly",
    "returncountonly",
    "returnextentonly",
    "resultoffset",
    "resultrecordcount",
    "orderByFields".lower(),
    "resultpaginationtoken",
    "returnexceededlimitfeatures",
}
SUPPORTED = {
    "where",
    "time",
    "geometry",
    "geometrytype",
    "insr",
    "spatialrel",
    "distance",
    "units",
    "relationparam",
    "gdbversion",
    "historicmoment",
    "sqlformat",
    "datumtransformation",
    "outsr",
    "returnz",
    "returnm",
    "geometryprecision",
    "maxallowableoffset",
    "quantizationparameters",
    "returntruecurves",
    "returncentroid",
    "returnenvelope",
    "cachehint",
    "token",
    "apikey",
    "objectids",
    "outfields",
    "returngeometry",
    "resulttype",
    "returndistinctvalues",
}
PARAM_NAMES = {
    name.lower(): name
    for name in (
        "returnIdsOnly",
        "returnCountOnly",
        "outFields",
        "returnGeometry",
        "objectIds",
        "orderByFields",
        "resultRecordCount",
        "geometryType",
        "inSR",
        "spatialRel",
        "relationParam",
        "gdbVersion",
        "historicMoment",
        "sqlFormat",
        "datumTransformation",
        "outSR",
        "returnZ",
        "returnM",
        "geometryPrecision",
        "maxAllowableOffset",
        "quantizationParameters",
        "returnTrueCurves",
        "returnCentroid",
        "returnEnvelope",
        "cacheHint",
        "apiKey",
        "resultType",
        "returnDistinctValues",
    )
}


class Stopped(Exception):
    """The shared transport has already persisted an actionable stop reason."""


class ResponseTooLarge(Exception):
    """Shrink a known read partition rather than repeating an oversized response."""


def integer(value):
    if type(value) is not int or not MIN_ID <= value <= MAX_ID:
        raise ValueError("arcgis_object_id_must_be_signed_64_bit_integer")
    return value


class ArcGISCollector(Collector):
    def __init__(self, request, directory, *, client=None):
        recipe = request.recipe
        if not is_layer(recipe.url) or (recipe.method == "POST" and recipe.body_encoding != "form"):
            raise ValueError("ArcGIS collection needs a GET or form POST layer/query URL")
        if recipe.pagination != "auto" or recipe.row_path not in (None, "/features") or recipe.item_path:
            raise ValueError("ArcGIS uses its own ID pagination and complete /features records")
        if recipe.start is not None or any(
            (recipe.total_path, recipe.next_path, recipe.has_more_path, recipe.snapshot_path)
        ):
            raise ValueError("ArcGIS continuation and metadata are controlled by its adapter")
        parts = urlsplit(recipe.url)
        path = re.sub(r"/query/?$", "", parts.path, flags=re.I).rstrip("/")
        self.layer_url = urlunsplit(parts._replace(path=path, query="", fragment=""))
        self.base = {}
        self.form = recipe.method == "POST"
        source_body = resolved_body(recipe, request.requests_dir)
        for key, value in [*parse_qsl(parts.query, keep_blank_values=True), *(source_body or {}).items()]:
            key = key.lower()
            if key in self.base:
                raise ValueError("arcgis_duplicate_query_parameter")
            if key not in CONTROL and key not in SUPPORTED and value:
                raise ValueError("arcgis_unsupported_query_parameter:" + key)
            self.base[key] = value
        if self.base.get("returndistinctvalues", "false").lower() not in ("false", ""):
            raise ValueError("arcgis_aggregated_or_distinct_queries_need_a_separate_contract")
        if self.base.get("resulttype", "standard").lower() not in ("standard", "none", ""):
            raise ValueError("arcgis_tiled_queries_are_not_layer_collections")
        self.base = {k: v for k, v in self.base.items() if k not in CONTROL and v != ""}
        self.base.setdefault("where", "1=1")
        self.base.setdefault("outfields", "*")
        self.base.setdefault("returngeometry", "true")
        self.base["f"] = "json"
        self.layer = None
        self.spec = None
        super().__init__(request, directory, client=client)
        self.native_spec = dict(
            source_url=recipe.url,
            source_method=recipe.method,
            source_body=self.template,
            source_encoding="form" if self.form else None,
            binding=recipe.access_binding,
            adapter="arcgis",
            resource=self.layer_url,
            endpoints=[(recipe.method, self.layer_url), (recipe.method, self.layer_url + "/query")],
        )

    def wire(self, url):
        if not self.form:
            return url, None
        parts = urlsplit(url)
        return urlunsplit(parts._replace(query="")), dict(parse_qsl(parts.query, keep_blank_values=True))

    def register_native(self, url, body=None, *, phase):
        endpoint, form = self.wire(url)
        if self.transport.native:
            self.transport.native.register(
                endpoint,
                "POST" if self.form else "GET",
                form,
                phase=phase,
                body_encoding="form" if self.form else None,
            )
        return url

    async def fetch(self, url, body=None):
        endpoint, form = self.wire(url)
        return await super().fetch(endpoint, form)

    def query(self, **changes):
        params = dict(self.base)
        for key, value in changes.items():
            if value is None:
                params.pop(key.lower(), None)
            else:
                params[key.lower()] = str(value)
        url = self.layer_url + "/query?" + urlencode({PARAM_NAMES.get(k, k): v for k, v in params.items()})
        if len(url.encode()) > (200_000 if self.form else 8000):
            raise ValueError("arcgis_query_form_too_large" if self.form else "arcgis_query_url_too_long")
        phase = (
            "count"
            if params.get("returncountonly") == "true"
            else "inventory"
            if params.get("returnidsonly") == "true"
            else "features"
        )
        return self.register_native(url, phase=phase)

    async def observe(self, url, body=None):
        observation = await super().observe(url, body)
        if not observation.truncated and observation.status_code:
            try:
                value = json.loads(observation.body)
            except ValueError:
                value = None
            envelope = value.get("error") if isinstance(value, dict) else None
            if observation.status_code in (498, 499) or (
                200 <= observation.status_code < 300
                and isinstance(envelope, dict)
                and envelope.get("code") in (498, 499)
            ):
                observation.state = "authentication_required"
                self.transport.access.observe(
                    url,
                    observation.state,
                    operation=self.transport.operation_key(
                        url, "POST" if self.form else "GET", body, "form" if self.form else None
                    ),
                )
        return observation

    async def response(self, url, *, split_large=False):
        observation = await self.fetch(url)
        if observation is None:
            if split_large and self.store.state["reason"] == "fetch:truncated":
                self.store.update(status="partial", reason="arcgis_shrinking_response", failure_count=0)
                raise ResponseTooLarge()
            if self.store.state["reason"] == "fetch:budget_exhausted":
                self.store.update(
                    status="partial", reason="request_or_byte_budget_exhausted", failure_count=0
                )
            raise Stopped()
        if observation.redirects:
            raise ValueError("arcgis_redirect_requires_new_endpoint")
        data = self.decode(observation)
        if not isinstance(data, dict):
            raise ValueError("arcgis_object_response_required")
        return data, observation

    async def count(self, where=None):
        data, _ = await self.response(
            self.query(
                returnCountOnly="true",
                returnIdsOnly="false",
                outFields=None,
                returnGeometry="false",
                **({"where": where} if where is not None else {}),
            )
        )
        value = data.get("count")
        if type(value) is not int or value < 0 or data.get("exceededTransferLimit"):
            raise ValueError("arcgis_invalid_count")
        return value

    async def metadata(self):
        credentials = {k: v for k, v in self.base.items() if k in ("token", "apikey", "gdbversion")}
        metadata_url = self.layer_url
        metadata_url = (
            metadata_url
            + "?"
            + urlencode({PARAM_NAMES.get(k, k): v for k, v in {**credentials, "f": "json"}.items()})
        )
        layer, _ = await self.response(self.register_native(metadata_url, phase="metadata"))
        fields = layer.get("fields")
        if not isinstance(fields, list):
            raise ValueError("arcgis_layer_fields_missing")
        oid = layer.get("objectIdField") or layer.get("objectIdFieldName")
        candidates = [
            f.get("name")
            for f in fields
            if isinstance(f, dict) and f.get("type") in ("esriFieldTypeOID", "esriFieldTypeObjectID")
        ]
        if not oid and len(candidates) == 1:
            oid = candidates[0]
        if (
            not isinstance(oid, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", oid)
            or oid not in candidates
        ):
            raise ValueError("arcgis_stable_numeric_object_id_field_required")
        if (layer.get("uniqueIdInfo") or {}).get("OIDFieldContainsHashValue"):
            raise ValueError("arcgis_hashed_object_ids_not_supported")
        capabilities = layer.get("capabilities", "")
        if capabilities and "query" not in {c.strip().lower() for c in capabilities.split(",")}:
            raise ValueError("arcgis_layer_not_queryable")
        advanced = layer.get("advancedQueryCapabilities") or {}
        historic = self.base.get("historicmoment")
        if historic and not (
            layer.get("supportsQueryWithHistoricMoment")
            or advanced.get("supportsQueryWithHistoricMoment")
            or (layer.get("archivingInfo") or {}).get("supportsQueryWithHistoricMoment")
        ):
            raise ValueError("arcgis_historic_moment_not_supported")
        if historic and not re.fullmatch(r"\d+", historic):
            raise ValueError("arcgis_invalid_historic_moment")
        schema = {
            "oid": oid,
            "fields": fields,
            "geometryType": layer.get("geometryType"),
            "spatialReference": (layer.get("extent") or {}).get("spatialReference"),
        }
        marker = (layer.get("editingInfo") or {}).get("lastEditDate")
        saved = self.store.get("arcgis")
        if saved and self.form and saved.get("form_parameters") != self.template:
            raise ValueError("arcgis_source_form_changed")
        if saved and saved["schema_hash"] != sha(canonical(schema)):
            raise ValueError("arcgis_layer_schema_changed")
        if saved and not historic and saved["edit_marker"] != marker:
            raise ValueError("arcgis_layer_edit_marker_changed")
        total = await self.count()
        if saved and saved["total"] != total:
            raise ValueError("arcgis_source_count_changed")
        if self.request.recipe.expected_count is not None and self.request.recipe.expected_count != total:
            raise ValueError("expected_count_disagrees_with_source_total")
        if total > self.request.max_inventory_ids:
            self.store.update(status="partial", reason="arcgis_inventory_budget_exhausted")
            raise Stopped()
        self.layer = layer
        self.spec = saved or {
            "oid": oid,
            "schema_hash": sha(canonical(schema)),
            "edit_marker": marker,
            "total": total,
            "historic_moment": historic,
            "phase": "inventory",
            "reconciled": False,
            "bounds": [MIN_ID, MAX_ID],
            "batch_size": min(self.request.recipe.page_size, 500),
            **({"form_parameters": self.template} if self.form else {}),
        }
        fields_param = self.base["outfields"]
        if fields_param != "*" and oid.lower() not in {f.strip().lower() for f in fields_param.split(",")}:
            self.base["outfields"] = fields_param + "," + oid
        maximum = layer.get("maxRecordCount")
        if type(maximum) is int and maximum > 0:
            self.spec["batch_size"] = min(self.spec["batch_size"], maximum)
        plan = {
            **self.store.state["plan"],
            "adapter": "arcgis",
            "row_path": "/features",
            "key_paths": ["/attributes/" + escape(oid)],
        }
        if self.request.recipe.key_paths and self.request.recipe.key_paths != plan["key_paths"]:
            raise ValueError("arcgis_key_must_be_metadata_object_id")
        self.store.update(plan=plan, source_total=total)
        if (
            not saved
            and total
            > min(
                self.request.arcgis_partition_size,
                maximum if type(maximum) is int and maximum > 0 else self.request.arcgis_partition_size,
            )
            and (advanced.get("supportsOrderBy") or layer.get("supportsAdvancedQueries"))
        ):
            extremes = []
            for direction in ("ASC", "DESC"):
                data, _ = await self.response(
                    self.query(
                        outFields=oid,
                        returnGeometry="false",
                        orderByFields=oid + " " + direction,
                        resultRecordCount=1,
                    )
                )
                features = data.get("features")
                if not isinstance(features, list) or len(features) != 1:
                    break
                extremes.append(integer(features[0].get("attributes", {}).get(oid)))
            if len(extremes) == 2 and extremes[0] <= extremes[1]:
                self.spec["bounds"] = extremes
        with self.store.db:
            self.store.set("arcgis", self.spec)
            self.store.set("arcgis_layer", clean(layer))

    def initialize(self):
        self.store.db.executescript("""
          CREATE TABLE IF NOT EXISTS arcgis_ids(
            phase TEXT NOT NULL, oid INTEGER NOT NULL, record_key TEXT NOT NULL,
            PRIMARY KEY(phase,oid));
          CREATE INDEX IF NOT EXISTS arcgis_ids_record ON arcgis_ids(phase,record_key);
          CREATE TABLE IF NOT EXISTS arcgis_ranges(
            phase TEXT NOT NULL, lo INTEGER NOT NULL, hi INTEGER NOT NULL,
            expected INTEGER, done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(phase,lo,hi));
        """)

    def where(self, lo, hi):
        if (lo, hi) == (MIN_ID, MAX_ID):
            return self.base["where"]
        return f"({self.base['where']}) AND ({self.spec['oid']} >= {lo} AND {self.spec['oid']} <= {hi})"

    async def inventory(self, phase):
        db = self.store.db
        lo, hi = self.spec["bounds"]
        if not db.execute("SELECT 1 FROM arcgis_ranges WHERE phase=? LIMIT 1", (phase,)).fetchone():
            with db:
                db.execute(
                    "INSERT INTO arcgis_ranges VALUES (?,?,?,?,0)", (phase, lo, hi, self.spec["total"])
                )
        while row := db.execute(
            "SELECT lo,hi,expected FROM arcgis_ranges WHERE phase=? AND done=0 ORDER BY lo,hi LIMIT 1",
            (phase,),
        ).fetchone():
            lo, hi, expected = row
            where = self.where(lo, hi)
            if expected is None:
                expected = await self.count(where)
            ids = None
            if expected <= self.request.arcgis_partition_size:
                try:
                    data, _ = await self.response(
                        self.query(
                            where=where,
                            returnIdsOnly="true",
                            returnCountOnly="false",
                            outFields=None,
                            returnGeometry="false",
                        ),
                        split_large=True,
                    )
                except ResponseTooLarge:
                    data = {"objectIds": [], "exceededTransferLimit": True}
                ids = data.get("objectIds")
                if data.get("objectIdFieldName") not in (None, self.spec["oid"]) or not isinstance(ids, list):
                    raise ValueError("arcgis_invalid_id_inventory")
                ids = [integer(oid) for oid in ids]
                if len(set(ids)) != len(ids) or any(not lo <= oid <= hi for oid in ids):
                    raise ValueError("arcgis_duplicate_or_out_of_range_ids")
                if len(ids) > expected:
                    raise ValueError("arcgis_inventory_count_changed")
                if len(ids) != expected or data.get("exceededTransferLimit"):
                    ids = None
            with db:
                if ids is None:
                    if lo == hi:
                        raise ValueError("arcgis_id_inventory_cannot_reconcile")
                    middle = (lo + hi) // 2
                    db.executemany(
                        "INSERT INTO arcgis_ranges VALUES (?,?,?,NULL,0)",
                        [(phase, lo, middle), (phase, middle + 1, hi)],
                    )
                else:
                    db.executemany(
                        "INSERT INTO arcgis_ids VALUES (?,?,?)",
                        ((phase, oid, sha(canonical([oid]))) for oid in ids),
                    )
                db.execute(
                    "UPDATE arcgis_ranges SET done=1,expected=? WHERE phase=? AND lo=? AND hi=?",
                    (expected, phase, lo, hi),
                )
        count = db.execute("SELECT COUNT(*) FROM arcgis_ids WHERE phase=?", (phase,)).fetchone()[0]
        if count != self.spec["total"]:
            raise ValueError("arcgis_inventory_count_mismatch")

    def set_phase(self, phase):
        self.spec = {**self.spec, "phase": phase}
        if phase == "features":
            self.spec["initial_id_hash"] = self.inventory_hash()
        with self.store.db:
            self.store.set("arcgis", self.spec)

    def inventory_hash(self):
        digest = hashlib.sha256()
        count = 0
        for oid, key in self.store.db.execute(
            "SELECT oid,record_key FROM arcgis_ids WHERE phase='initial' ORDER BY oid"
        ):
            self.store.tick()
            if key != sha(canonical([oid])):
                raise ValueError("arcgis_inventory_checkpoint_key_mismatch")
            digest.update((str(oid) + "\n").encode())
            count += 1
        if self.spec.get("initial_id_hash") and (
            count != self.spec["total"] or digest.hexdigest() != self.spec["initial_id_hash"]
        ):
            raise ValueError("arcgis_inventory_checkpoint_changed")
        return digest.hexdigest()

    def validate_features(self, data, ids):
        features = data.get("features")
        if not isinstance(features, list):
            raise ValueError("arcgis_features_missing")
        keyed = {}
        for feature in features:
            if not isinstance(feature, dict) or not isinstance(feature.get("attributes"), dict):
                raise ValueError("arcgis_feature_attributes_missing")
            oid = integer(feature["attributes"].get(self.spec["oid"]))
            if oid in keyed:
                raise ValueError("arcgis_duplicate_feature_id")
            keyed[oid] = feature
        if set(keyed) - set(ids):
            raise ValueError("arcgis_unrequested_feature_id")
        return [keyed[oid] for oid in sorted(keyed)], set(keyed) == set(ids)

    async def collect(self):
        try:
            self.initialize()
            await self.metadata()
            if self.spec["phase"] == "inventory":
                await self.inventory("initial")
                self.set_phase("features")
            self.inventory_hash()
            if self.store.state["page_count"]:
                anchor = self.store.get("anchor")
                try:
                    ids = [
                        int(v)
                        for v in {k.lower(): v for k, v in parse_qsl(urlsplit(anchor["url"]).query)}[
                            "objectids"
                        ].split(",")
                    ]
                    if anchor["url"] != self.query(objectIds=",".join(map(str, ids))):
                        raise ValueError()
                except (KeyError, ValueError):
                    raise ValueError("arcgis_anchor_request_changed") from None
                data, _ = await self.response(anchor["url"])
                rows, complete = self.validate_features(data, ids)
                if not complete or sha(canonical(rows)) != anchor["rows_hash"]:
                    raise ValueError("source_anchor_changed_since_checkpoint")
                self.store.update(resume_anchor_checks=self.store.state["resume_anchor_checks"] + 1)
            while self.spec["phase"] == "features":
                ids = [
                    r[0]
                    for r in self.store.db.execute(
                        """SELECT i.oid FROM arcgis_ids i LEFT JOIN records r ON r.key=i.record_key
                  WHERE i.phase='initial' AND r.key IS NULL ORDER BY i.oid LIMIT ?""",
                        (self.spec["batch_size"],),
                    )
                ]
                if not ids:
                    self.set_phase("verify")
                    break
                if self.pages_this_run >= self.request.max_pages:
                    self.store.update(status="partial", reason="page_budget_exhausted")
                    return
                while True:
                    try:
                        url = self.query(objectIds=",".join(map(str, ids)))
                        break
                    except ValueError:
                        if len(ids) == 1:
                            raise
                        ids = ids[: len(ids) // 2]
                try:
                    data, observation = await self.response(url, split_large=True)
                    rows, complete = self.validate_features(data, ids)
                    oversized = bool(data.get("exceededTransferLimit"))
                except ResponseTooLarge:
                    complete, oversized = False, True
                if not complete or oversized:
                    if len(ids) == 1:
                        raise ValueError("arcgis_missing_or_truncated_requested_id")
                    self.spec["batch_size"] = max(1, len(ids) // 2)
                    with self.store.db:
                        self.store.set("arcgis", self.spec)
                    continue
                state = self.store.state
                new, duplicates = self.store.prepare_records(rows, state["plan"], url)
                if duplicates:
                    raise ValueError("arcgis_duplicate_committed_id")
                if state["row_count"] + len(new) > self.request.max_records:
                    self.store.update(status="partial", reason="record_budget_exhausted")
                    return
                if (
                    state["records_bytes"] + sum(len(b.encode()) + 1 for b, _ in new.values())
                    > self.request.max_output_bytes
                ):
                    self.store.update(status="partial", reason="output_byte_budget_exhausted")
                    return
                self.store.commit_page(
                    url,
                    observation,
                    rows,
                    state["plan"],
                    self.request.recipe.url,
                    "",
                    {"total": self.spec["total"], "snapshot": self.spec["edit_marker"]},
                    new,
                    0,
                )
                self.pages_this_run += 1
            if self.spec["phase"] == "verify":
                await self.metadata()
                await self.inventory("verify")
                difference = self.store.db.execute("""SELECT oid FROM arcgis_ids WHERE phase='initial'
                  EXCEPT SELECT oid FROM arcgis_ids WHERE phase='verify' LIMIT 1""").fetchone()
                if difference or self.store.state["row_count"] != self.spec["total"]:
                    raise ValueError("arcgis_id_universe_changed_or_incomplete")
                await self.metadata()
                self.spec = {**self.spec, "phase": "complete", "reconciled": True}
                state = {
                    **self.store.state,
                    "status": "complete",
                    "reason": "",
                    "next_url": None,
                    "terminal_reason": "id_universe_reconciled",
                    "updated_at": utcnow(),
                }
                with self.store.db:
                    self.store.set("arcgis", self.spec)
                    self.store.set("state", state)
                self.store.state = state
        except Stopped:
            return

    def report(self):
        report = super().report()
        spec = self.store.get("arcgis")
        if spec:
            self.spec = spec
            if report["status"] == "complete":
                self.inventory_hash()
            digest = hashlib.sha256()
            for (oid,) in self.store.db.execute(
                "SELECT oid FROM arcgis_ids WHERE phase='initial' ORDER BY oid"
            ):
                self.store.tick()
                digest.update((str(oid) + "\n").encode())
            report["adapter"] = {
                "name": "arcgis",
                "phase": spec["phase"],
                "object_id_field": spec["oid"],
                "source_count": spec["total"],
                "id_universe_sha256": digest.hexdigest(),
                "id_universe_reconciled": spec["reconciled"],
                "historic_moment": spec["historic_moment"],
                "layer_url": safe_url(self.layer_url),
                "edit_marker": spec["edit_marker"],
                "pending_inventory_partitions": self.store.db.execute(
                    "SELECT COUNT(*) FROM arcgis_ranges WHERE done=0"
                ).fetchone()[0],
            }
            if report["status"] == "complete" and spec["reconciled"]:
                report["coverage"] = "id_universe_reconciled"
            report["snapshot_consistency"] = (
                "historic_moment_requested_supported"
                if spec["historic_moment"]
                else "observed_edit_marker_consistent"
                if spec["edit_marker"] is not None
                else "unverified"
            )
            if any(x in report["reason"] for x in ("changed", "source_anchor")):
                report["snapshot_consistency"] = "source_changed"
            layer_path = self.directory / "arcgis-layer.json"
            atomic_write(layer_path, json.dumps(self.store.get("arcgis_layer"), indent=2))
            report["artifacts"]["layer_metadata"] = str(layer_path)
            report["limitations"].append(
                "ID reconciliation verifies membership for the selected query, not immutable values or a transactionally consistent snapshot. Geometry is Esri JSON; attachment bodies and related records are separate resources."
            )
        atomic_write(self.directory / "job.json", json.dumps(report, indent=2))
        return report

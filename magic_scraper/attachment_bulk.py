"""Durable, count-reconciled ArcGIS bulk attachment inventories."""

import time
from itertools import chain
from urllib.parse import urlencode

from .attachment_bulk_spec import BulkInventoryStop, counts, page_items, metadata_contract
from .batch_spec import digest
from .dataset_source import decode
from .file_batch import export_jsonl
from .recipes import canonical
from .urls import clean


class BulkInventory:
    def __init__(self, job):
        self.job, self.db, self.req = job, job.store.db, job.request
        self.bytes, self.pages = 0, 0
        self.layer = job.store.get("bulk_layer")
        if self.layer is not None and digest(canonical(self.layer)) != job.store.get("bulk_layer_hash"):
            raise ValueError("Bulk attachment layer checkpoint changed")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS bulk_batches(id TEXT PRIMARY KEY,phase TEXT NOT NULL,
            parents TEXT NOT NULL,parents_hash TEXT NOT NULL,counts TEXT,counts_hash TEXT,
            done INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS bulk_members(phase TEXT NOT NULL,oid INTEGER NOT NULL,
            batch TEXT NOT NULL REFERENCES bulk_batches(id),expected INTEGER,
            PRIMARY KEY(phase,oid),UNIQUE(batch,oid));
          CREATE TABLE IF NOT EXISTS bulk_pages(batch TEXT NOT NULL REFERENCES bulk_batches(id),
            offset INTEGER NOT NULL,n INTEGER NOT NULL,page_size INTEGER NOT NULL,
            body TEXT NOT NULL,hash TEXT NOT NULL,PRIMARY KEY(batch,offset));
          CREATE TABLE IF NOT EXISTS bulk_items(batch TEXT NOT NULL,oid INTEGER NOT NULL,
            aid INTEGER NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,page_offset INTEGER NOT NULL,
            PRIMARY KEY(batch,oid,aid),FOREIGN KEY(batch,oid) REFERENCES bulk_members(batch,oid),
            FOREIGN KEY(batch,page_offset) REFERENCES bulk_pages(batch,offset));
          CREATE TABLE IF NOT EXISTS bulk_zeros(batch TEXT NOT NULL,oid INTEGER NOT NULL,
            body TEXT NOT NULL,hash TEXT NOT NULL,PRIMARY KEY(batch,oid),
            FOREIGN KEY(batch,oid) REFERENCES bulk_members(batch,oid));
        """)
        self.validate()

    def reserve(self, size):
        if self.bytes + size > self.req.max_inventory_bytes:
            raise BulkInventoryStop("attachment_inventory_body_bytes_limit")
        self.bytes += size

    def checked(self, raw, hashed):
        if not isinstance(raw, str) or digest(raw) != hashed:
            raise ValueError("Bulk attachment response checkpoint changed")
        self.reserve(len(raw.encode()))
        return decode(raw)

    def selected(self, oid):
        return bool(self.db.execute("SELECT 1 FROM features WHERE oid=?", (oid,)).fetchone())

    def feature_body(self, batch, oid):
        parts, size = [], 2
        for (raw,) in self.db.execute(
            "SELECT body FROM bulk_items WHERE batch=? AND oid=? ORDER BY aid", (batch, oid)
        ):
            size += len(raw.encode()) + bool(parts)
            if size > self.req.max_record_bytes:
                raise BulkInventoryStop("bulk_feature_inventory_bytes_limit")
            parts.append(raw)
        return "[" + ",".join(parts) + "]"

    @staticmethod
    def page_contract(data, offset, n, total, page_size):
        flag = data.get("exceededTransferLimit")
        if flag is not None and type(flag) is not bool:
            raise BulkInventoryStop("bulk_attachment_transfer_flag_invalid")
        if n > page_size or offset + n > total:
            raise BulkInventoryStop("bulk_attachment_page_exceeds_count_or_bound")
        if not n and offset != total:
            raise BulkInventoryStop("bulk_attachment_page_made_no_progress")
        if flag is False and offset + n < total or flag is True and offset + n >= total:
            raise BulkInventoryStop("bulk_attachment_transfer_flag_contradicts_count")

    def validate(self):
        started = time.monotonic()

        def tick():
            if time.monotonic() - started > self.req.max_validation_seconds:
                raise ValueError("Bulk attachment checkpoint validation time limit")

        if self.db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Bulk attachment checkpoint references corrupt")
        active = set()
        try:
            for batch, phase, raw, hashed, count_raw, count_hash, done in self.db.execute(
                "SELECT id,phase,parents,parents_hash,counts,counts_hash,done FROM bulk_batches ORDER BY id"
            ):
                tick()
                parents = self.checked(raw, hashed)
                if (
                    not self.layer
                    or self.layer["mode"] != "bulk"
                    or phase not in {"inventory", "verify"}
                    or done not in (0, 1)
                    or not isinstance(parents, list)
                    or not 1 <= len(parents) <= 200
                    or any(type(p) is not int or not self.selected(p) for p in parents)
                    or parents != sorted(set(parents))
                    or batch != digest(canonical([phase, parents]))
                ):
                    raise ValueError("Bulk attachment batch membership corrupt")
                if not done:
                    if phase in active:
                        raise ValueError("Multiple active bulk attachment batches")
                    active.add(phase)
                count_data = self.checked(count_raw, count_hash) if count_raw is not None else None
                if count_data is not None and count_data.get("exceededTransferLimit"):
                    raise ValueError("Bulk attachment count response was truncated")
                expected = (
                    counts(count_data, parents, self.req.max_attachments_per_feature)
                    if count_data is not None
                    else dict.fromkeys(parents)
                )
                members = list(
                    self.db.execute(
                        "SELECT phase,oid,expected FROM bulk_members WHERE batch=? ORDER BY oid", (batch,)
                    )
                )
                if members != [(phase, p, expected[p]) for p in parents]:
                    raise ValueError("Bulk attachment counts or parent checkpoint changed")
                total, cursor, terminal = sum(v or 0 for v in expected.values()), 0, False
                for offset, n, size, body, h in self.db.execute(
                    "SELECT offset,n,page_size,body,hash FROM bulk_pages WHERE batch=? ORDER BY offset",
                    (batch,),
                ):
                    tick()
                    if count_raw is None or terminal or offset != cursor or not 1 <= size <= 10000:
                        raise ValueError("Bulk attachment page offsets corrupt")
                    data = self.checked(body, h)
                    entries = list(page_items(data, expected, self.layer["aliases"]))
                    if len(entries) != n:
                        raise ValueError("Bulk attachment page cardinality corrupt")
                    self.page_contract(data, offset, n, total, size)
                    for oid, info in entries:
                        tick()
                        item = self.db.execute(
                            "SELECT body,hash,page_offset FROM bulk_items WHERE batch=? AND oid=? AND aid=?",
                            (batch, oid, info["id"]),
                        ).fetchone()
                        raw_info = canonical(info)
                        if item != (raw_info, digest(raw_info), offset):
                            raise ValueError("Bulk attachment item differs from its response")
                        self.reserve(len(raw_info.encode()))
                    cursor += n
                    terminal = n == 0
                    self.pages += 1
                if (
                    self.db.execute("SELECT count(*) FROM bulk_items WHERE batch=?", (batch,)).fetchone()[0]
                    != cursor
                ):
                    raise ValueError("Bulk attachment items are missing, duplicated or orphaned")
                zeros = set()
                for oid, body, h in self.db.execute(
                    "SELECT oid,body,hash FROM bulk_zeros WHERE batch=?", (batch,)
                ):
                    tick()
                    data = self.checked(body, h)
                    if (
                        count_raw is None
                        or expected.get(oid) != 0
                        or data.get("attachmentInfos") != []
                        or data.get("exceededTransferLimit")
                    ):
                        raise ValueError("Bulk attachment empty-parent checkpoint corrupt")
                    zeros.add(oid)
                for oid in parents:
                    tick()
                    found = self.db.execute(
                        "SELECT count(*) FROM bulk_items WHERE batch=? AND oid=?", (batch, oid)
                    ).fetchone()[0]
                    if found > (expected[oid] or 0):
                        raise ValueError("Bulk attachment parent count exceeded")
                    if done:
                        body, verified = self.db.execute(
                            "SELECT body,verified FROM features WHERE oid=?", (oid,)
                        ).fetchone()
                        if (
                            found != expected[oid]
                            or body != self.feature_body(batch, oid)
                            or phase == "verify"
                            and not verified
                        ):
                            raise ValueError("Committed bulk attachment feature differs from its inventory")
                if done and (
                    count_raw is None
                    or cursor != total
                    or total
                    and not terminal
                    or zeros != {p for p in parents if expected[p] == 0}
                ):
                    raise ValueError("Bulk attachment batch completion is unproven")
            if self.pages > self.req.max_bulk_pages:
                raise BulkInventoryStop("bulk_attachment_page_limit")
            for oid, body, verified in self.db.execute("SELECT oid,body,verified FROM features"):
                tick()
                if body is not None:
                    self.reserve(len(body.encode()))
                if self.layer and self.layer["mode"] == "bulk":
                    for phase, required in (("inventory", body is not None), ("verify", bool(verified))):
                        if (
                            required
                            and not self.db.execute(
                                "SELECT 1 FROM bulk_members m JOIN bulk_batches b ON m.batch=b.id WHERE m.phase=? AND m.oid=? AND b.done=1",
                                (phase, oid),
                            ).fetchone()
                        ):
                            raise ValueError("Bulk attachment feature has no completed batch")
        except BulkInventoryStop as exc:
            raise ValueError(
                "Bulk attachment checkpoint invalid or above current bounds: " + str(exc)
            ) from exc

    def observe_metadata(self, data):
        contract = metadata_contract(data, self.req.inventory_strategy)
        if self.layer is not None and self.layer != contract:
            with self.db:
                self.job.store.set("phase", "source_changed")
            raise BulkInventoryStop("bulk_attachment_layer_contract_changed")
        with self.db:
            self.job.store.set("bulk_layer", contract)
            self.job.store.set("bulk_layer_hash", digest(canonical(contract)))
        self.layer = contract

    def url(self, parents, *, offset=None, size=None):
        params = dict(f="json", objectIds=",".join(map(str, parents)), returnUrl="false")
        if offset is None:
            params["returnCountOnly"] = "true"
        else:
            params.update(resultOffset=offset, resultRecordCount=size)
        url = self.job.layer + "/queryAttachments?" + urlencode(params)
        native = self.job.transport.native
        return native.attachment_query(url, parents, self.selected) if native else url

    def batch(self, phase):
        existing = self.db.execute(
            "SELECT id,parents FROM bulk_batches WHERE phase=? AND done=0", (phase,)
        ).fetchone()
        if existing:
            return existing[0], decode(existing[1])
        remaining = self.req.max_features_per_run - self.job.feature_calls
        condition = "body IS NULL" if phase == "inventory" else "verified=0"
        parents = [
            r[0]
            for r in self.db.execute(
                "SELECT oid FROM features WHERE " + condition + " ORDER BY oid LIMIT ?",
                (max(1, min(remaining, self.req.max_bulk_parents)),),
            )
        ]
        if not parents:
            return None, []
        if remaining <= 0:
            raise BulkInventoryStop("feature_inventory_budget_exhausted")
        raw, batch = canonical(parents), digest(canonical([phase, parents]))
        self.reserve(len(raw.encode()))
        with self.db:
            self.db.execute(
                "INSERT INTO bulk_batches(id,phase,parents,parents_hash) VALUES (?,?,?,?)",
                (batch, phase, raw, digest(raw)),
            )
            self.db.executemany(
                "INSERT INTO bulk_members(phase,oid,batch) VALUES (?,?,?)",
                ((phase, oid, batch) for oid in parents),
            )
        return batch, parents

    async def collect_batch(self, batch, parents, verify):
        job, db = self.job, self.db
        if job.feature_calls + len(parents) > self.req.max_features_per_run:
            raise BulkInventoryStop("bulk_batch_exceeds_remaining_feature_budget")
        job.feature_calls += len(parents)
        raw = db.execute("SELECT counts FROM bulk_batches WHERE id=?", (batch,)).fetchone()[0]
        if raw is None:
            data = await job.fetch(self.url(parents))
            expected = counts(data, parents, self.req.max_attachments_per_feature)
            raw = canonical(data)
            self.reserve(len(raw.encode()))
            with db:
                db.execute(
                    "UPDATE bulk_batches SET counts=?,counts_hash=? WHERE id=?", (raw, digest(raw), batch)
                )
                db.executemany(
                    "UPDATE bulk_members SET expected=? WHERE batch=? AND oid=?",
                    ((n, batch, oid) for oid, n in expected.items()),
                )
        else:
            expected = counts(decode(raw), parents, self.req.max_attachments_per_feature)
        for oid, n in expected.items():
            if n or db.execute("SELECT 1 FROM bulk_zeros WHERE batch=? AND oid=?", (batch, oid)).fetchone():
                continue
            data = await job.fetch(job.attachment_list_url(oid))
            if data.get("attachmentInfos") != []:
                raise BulkInventoryStop("bulk_count_omitted_nonempty_parent")
            raw = canonical(data)
            self.reserve(len(raw.encode()))
            with db:
                db.execute("INSERT INTO bulk_zeros VALUES (?,?,?,?)", (batch, oid, raw, digest(raw)))
        total = sum(expected.values())
        while total and not db.execute("SELECT 1 FROM bulk_pages WHERE batch=? AND n=0", (batch,)).fetchone():
            if self.pages >= self.req.max_bulk_pages:
                raise BulkInventoryStop("bulk_attachment_page_limit")
            offset = db.execute("SELECT count(*) FROM bulk_items WHERE batch=?", (batch,)).fetchone()[0]
            size = min(self.req.max_bulk_page_size, self.layer["maximum"])
            data = await job.fetch(self.url(parents, offset=offset, size=size), pagination=True)
            entries = list(page_items(data, expected, self.layer["aliases"]))
            self.page_contract(data, offset, len(entries), total, size)
            seen, increment = set(), {}
            for oid, info in entries:
                key = oid, info["id"]
                if (
                    key in seen
                    or db.execute(
                        "SELECT 1 FROM bulk_items WHERE batch=? AND oid=? AND aid=?", (batch, *key)
                    ).fetchone()
                ):
                    raise BulkInventoryStop("bulk_attachment_duplicate_item")
                seen.add(key)
                increment[oid] = increment.get(oid, 0) + 1
                job.item(oid, info)
            for oid, n in increment.items():
                have = db.execute(
                    "SELECT count(*) FROM bulk_items WHERE batch=? AND oid=?", (batch, oid)
                ).fetchone()[0]
                if have + n > expected[oid]:
                    raise BulkInventoryStop("bulk_attachment_parent_count_exceeded")
            raw = canonical(data)
            items = [
                (batch, oid, info["id"], canonical(info), digest(canonical(info)), offset)
                for oid, info in entries
            ]
            self.reserve(len(raw.encode()) + sum(len(i[3].encode()) for i in items))
            with db:
                db.execute(
                    "INSERT INTO bulk_pages VALUES (?,?,?,?,?,?)",
                    (batch, offset, len(items), size, raw, digest(raw)),
                )
                db.executemany("INSERT INTO bulk_items VALUES (?,?,?,?,?,?)", items)
            self.pages += 1
        # Commit the entire batch only after every per-parent count and empty-parent check reconciles.
        with db:
            for oid, n in expected.items():
                if (
                    db.execute(
                        "SELECT count(*) FROM bulk_items WHERE batch=? AND oid=?", (batch, oid)
                    ).fetchone()[0]
                    != n
                ):
                    raise BulkInventoryStop("bulk_attachment_parent_count_mismatch")
                body = self.feature_body(batch, oid)
                if verify:
                    old, hashed = db.execute(
                        "SELECT body,body_hash FROM features WHERE oid=?", (oid,)
                    ).fetchone()
                    if body != old or digest(body) != hashed:
                        # Let the enclosing transaction roll back partial verified flags.
                        raise BulkInventoryStop("attachment_inventory_changed_after_download")
                    db.execute("UPDATE features SET verified=1 WHERE oid=?", (oid,))
                else:
                    self.reserve(len(body.encode()))
                    db.execute(
                        "UPDATE features SET body=?,body_hash=? WHERE oid=?", (body, digest(body), oid)
                    )
            db.execute("UPDATE bulk_batches SET done=1 WHERE id=?", (batch,))

    async def inventory(self, verify):
        phase = "verify" if verify else "inventory"
        while True:
            batch, parents = self.batch(phase)
            if batch is None:
                with self.db:
                    self.job.store.set("phase", "complete" if verify else "download")
                return
            try:
                await self.collect_batch(batch, parents, verify)
            except BulkInventoryStop as exc:
                if str(exc) == "attachment_inventory_changed_after_download":
                    with self.db:
                        self.job.store.set("phase", "source_changed")
                raise

    def provenance(self, oid, aid):
        row = self.db.execute(
            "SELECT i.batch,i.page_offset,p.hash FROM bulk_items i JOIN bulk_members m ON i.batch=m.batch AND i.oid=m.oid JOIN bulk_pages p ON i.batch=p.batch AND i.page_offset=p.offset WHERE m.phase='inventory' AND i.oid=? AND i.aid=?",
            (oid, aid),
        ).fetchone()
        return dict(batch=row[0], page_offset=row[1], response_sha256=row[2]) if row else None

    def evidence(self):
        size, started = 0, time.monotonic()
        for batch, phase, parents, raw, hashed in self.db.execute(
            "SELECT id,phase,parents,counts,counts_hash FROM bulk_batches ORDER BY phase,id"
        ):
            values = [] if raw is None else [("count", None, raw, hashed)]
            for kind, key, body, h in chain(
                values,
                self.db.execute(
                    "SELECT 'page',offset,body,hash FROM bulk_pages WHERE batch=? ORDER BY offset", (batch,)
                ),
                self.db.execute(
                    "SELECT 'empty_parent',oid,body,hash FROM bulk_zeros WHERE batch=? ORDER BY oid", (batch,)
                ),
            ):
                row = clean(
                    dict(
                        batch=batch,
                        phase=phase,
                        parents=decode(parents),
                        kind=kind,
                        position=key,
                        response=decode(body),
                        private_response_sha256=h,
                    )
                )
                size += len((canonical(row) + "\n").encode())
                if size > self.req.max_inventory_bytes:
                    raise BulkInventoryStop("bulk_attachment_evidence_bytes_limit")
                if time.monotonic() - started > self.req.max_validation_seconds:
                    raise BulkInventoryStop("bulk_attachment_evidence_time_limit")
                yield row

    def export(self):
        if not self.layer or self.layer["mode"] != "bulk":
            return {}
        return {
            "attachment_inventory": export_jsonl(self.job.directory / "bulk-inventory.jsonl", self.evidence())
        }

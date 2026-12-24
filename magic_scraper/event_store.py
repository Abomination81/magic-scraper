"""A streamed, hash-chained event journal owned by the durable UI job lock."""

import base64
import hashlib
import time
from contextlib import contextmanager, nullcontext
from copy import deepcopy

from .batch_spec import digest
from .dataset_source import decode, bounded_json
from .file_batch import FileStore, export_jsonl
from .jsonl_reader import parse, url_values
from .jsonl_spec import JSONLinesProblem, JSONLinesRequest
from .models import utcnow
from .recipes import canonical
from .urls import safe_url
from .batch import no_symlink
from .dataset_source import file_mark
from .line_stream_spec import LINE_PROTOCOLS, line_request


class EventLimit(ValueError):
    pass


class EventStore(FileStore):
    def __init__(self, directory, options, contract):
        super().__init__(directory, "events")
        self.options = options
        self.in_atomic = False
        self.streams = None
        self.stream_artifacts = {}
        self.parser = JSONLinesRequest(
            source_dir=str(directory),
            max_line_bytes=options.max_message_bytes,
            max_token_bytes=options.max_message_bytes,
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS journal(n INTEGER PRIMARY KEY,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,chain TEXT NOT NULL)"
        )
        self.db.commit()
        self.state = self.get(
            "state",
            {
                "entries": 0,
                "connections": 0,
                "messages": 0,
                "bytes": 0,
                "payload_bytes": 0,
                "chain": "",
                "issues": [],
            },
        )
        old = self.get("contract")
        if old is not None and old != contract:
            self.close()
            raise ValueError("Event capture identity changed")
        if old is None:
            with self.db:
                self.set("contract", contract)
                self.set("state", self.state)
        try:
            self.validate()
            self.validate_export()
            if options.fetch_streams is not None:
                from .fetch_stream_store import FetchStreamStore

                self.streams = FetchStreamStore(self, options.fetch_streams)
        except BaseException:
            self.close()
            raise

    @contextmanager
    def atomic(self):
        """Commit raw chunks and their message projections in one SQLite transaction."""
        if self.in_atomic:
            raise ValueError("Nested event transactions are not supported")
        state, connections = deepcopy(self.state), deepcopy(self.connection_state)
        self.in_atomic = True
        try:
            with self.db:
                yield
        except BaseException:
            self.state, self.connection_state = state, connections
            raise
        finally:
            self.in_atomic = False

    def transaction(self):
        return nullcontext() if self.in_atomic else self.db

    def issue(self, reason):
        if reason not in self.state["issues"] and len(self.state["issues"]) < 100:
            self.state["issues"].append(reason)
            with self.transaction():
                self.set("state", self.state)

    def json_projection(self, event, data):
        parser = self.parser
        if event.get("protocol") in LINE_PROTOCOLS:
            parser = line_request(event["line_framing"])
            if event.get("json_line", {}).get("kind") == "blank":
                if parser.blank_lines != "preserve" or data.strip(b" \t\r\n"):
                    raise ValueError("Line stream blank projection corrupt")
                return {"parse_status": "blank_line_preserved"}
        try:
            record, numbers = parse(data, parser, lambda: None)
            return dict(record=record, numbers=numbers)
        except JSONLinesProblem as exc:
            return dict(parse_status=str(exc))

    def append(self, event):
        event = dict(event)
        key, kind = event["connection"], event["kind"]
        if kind == "open":
            if key in self.connection_state:
                raise ValueError("Duplicate event connection")
        elif (
            kind not in {"message", "sent", "end"}
            or key not in self.connection_state
            or self.connection_state[key]["ended"]
        ):
            raise ValueError("Event connection missing or ended")
        if event["kind"] == "open" and self.state["connections"] >= self.options.max_connections:
            self.issue("event_connection_budget")
            raise EventLimit("event_connection_budget")
        event["at"] = utcnow()
        event["url"] = safe_url(event.get("url", ""))
        payload = event.pop("payload", None)
        size = 0
        if event["kind"] == "message":
            data = payload.encode() if isinstance(payload, str) else bytes(payload)
            size = len(data)
            if (
                size > self.options.max_message_bytes
                or self.state["messages"] >= self.options.max_messages
                or self.state["payload_bytes"] + size > self.options.max_total_bytes
            ):
                self.issue("event_payload_budget")
                raise EventLimit("event_payload_budget")
            event.update(
                payload_bytes=size,
                payload_sha256=hashlib.sha256(data).hexdigest(),
                encoding="utf8" if isinstance(payload, str) else "base64",
                data=payload if isinstance(payload, str) else base64.b64encode(data).decode(),
            )
            if isinstance(payload, str):
                event.update(self.json_projection(event, data))
        n = self.state["entries"] + 1
        event["ordinal"] = n
        raw = bounded_json(event, self.options.max_message_bytes * 10 + 16384)
        length, hashed = len(raw.encode()), digest(raw)
        if self.state["bytes"] + length > self.options.max_storage_bytes:
            self.issue("event_storage_budget")
            raise EventLimit("event_storage_budget")
        chain = digest(canonical([self.state["chain"], n, hashed, length]))
        state = {
            **self.state,
            "entries": n,
            "connections": self.state["connections"] + int(event["kind"] == "open"),
            "chain": chain,
            "bytes": self.state["bytes"] + length,
            "messages": self.state["messages"] + int(event["kind"] == "message"),
            "payload_bytes": self.state["payload_bytes"] + size,
        }
        with self.transaction():
            self.db.execute("INSERT INTO journal VALUES (?,?,?,?,?)", (n, raw, hashed, length, chain))
            self.set("state", state)
        self.state = state
        if kind == "open":
            self.connection_state[key] = {"ended": False, "url": event["url"], "protocol": event["protocol"]}
        elif kind == "end":
            self.connection_state[key]["ended"] = True
        return event

    def anchor(self):
        value = dict(self.state, issues=list(self.state["issues"]))
        if self.streams is not None:
            value["fetch_streams"] = self.streams.anchor()
        return value

    def verify_anchor(self, anchor):
        anchor = dict(anchor)
        if self.streams is not None:
            self.streams.verify_anchor(anchor.pop("fetch_streams", None))
        if set(anchor) != set(self.state) or not isinstance(anchor["entries"], int) or anchor["entries"] < 0:
            raise ValueError("Event checkpoint accounting corrupt")
        if anchor["entries"] > self.state["entries"]:
            raise ValueError("Event journal lost committed entries")
        row = self.db.execute("SELECT chain FROM journal WHERE n=?", (anchor["entries"],)).fetchone()
        if anchor["chain"] != (row[0] if row else ""):
            raise ValueError("Event journal differs from UI checkpoint")
        if not set(anchor["issues"]).issubset(self.state["issues"]):
            raise ValueError("Event journal lost coverage issues")
        expected = dict(entries=0, connections=0, messages=0, bytes=0, payload_bytes=0)
        deadline = time.monotonic() + self.options.max_validation_seconds
        for raw, size in self.db.execute(
            "SELECT body,bytes FROM journal WHERE n<=? ORDER BY n", (anchor["entries"],)
        ):
            if time.monotonic() > deadline:
                raise ValueError("Event checkpoint validation time bound exceeded")
            event = decode(raw)
            expected["entries"] += 1
            expected["bytes"] += size
            expected["connections"] += int(event["kind"] == "open")
            expected["messages"] += int(event["kind"] == "message")
            expected["payload_bytes"] += event.get("payload_bytes", 0)
        if any(anchor[k] != v for k, v in expected.items()):
            raise ValueError("Event checkpoint accounting differs from journal")

    def recover(self):
        for key, row in list(self.connection_state.items()):
            if not row["ended"]:
                self.issue("interrupted_capture")
                try:
                    if row["protocol"] in {"fetch_sse", *LINE_PROTOCOLS} and self.streams is not None:
                        self.streams.end(key, "process_interrupted")
                        continue
                    self.append(
                        dict(
                            kind="end",
                            connection=key,
                            url=row["url"],
                            protocol=row["protocol"],
                            reason="process_interrupted",
                        )
                    )
                except EventLimit:
                    break  # Preserve the bounded journal and explicit interruption issue.

    def rows(self):
        for (raw,) in self.db.execute("SELECT body FROM journal ORDER BY n"):
            yield decode(raw)

    def validate(self):
        deadline = time.monotonic() + self.options.max_validation_seconds
        state = dict(
            entries=0,
            connections=0,
            messages=0,
            bytes=0,
            payload_bytes=0,
            chain="",
            issues=self.state["issues"],
        )
        connections = {}
        limit = self.options.max_message_bytes * 10 + 16384
        for n, raw, hashed, size, chain, actual in self.db.execute(
            "SELECT n,substr(body,1,?),hash,bytes,chain,length(CAST(body AS BLOB)) FROM journal ORDER BY n",
            (limit + 1,),
        ):
            if time.monotonic() > deadline:
                raise ValueError("Event validation time bound exceeded")
            if size > limit or size != actual or size != len(raw.encode()) or digest(raw) != hashed:
                raise ValueError("Event journal entry corrupt")
            row = decode(raw)
            if row.get("protocol") in LINE_PROTOCOLS and (
                self.options.fetch_streams is None or self.options.fetch_streams.json_lines is None
            ):
                raise ValueError("Saved line stream requires its original framing contract")
            if (
                n != state["entries"] + 1
                or row["ordinal"] != n
                or row["kind"] not in {"open", "message", "sent", "end"}
            ):
                raise ValueError("Event journal ordinal or kind corrupt")
            key = row["connection"]
            if row["kind"] == "open":
                if key in connections:
                    raise ValueError("Duplicate event connection")
                connections[key] = {"ended": False, "url": row["url"], "protocol": row["protocol"]}
                state["connections"] += 1
            elif key not in connections or connections[key]["ended"]:
                raise ValueError("Event connection missing or ended")
            elif row["kind"] == "end":
                connections[key]["ended"] = True
            if row["kind"] == "message":
                if row["encoding"] not in {"utf8", "base64"}:
                    raise ValueError("Event payload encoding corrupt")
                data = (
                    row["data"].encode()
                    if row["encoding"] == "utf8"
                    else base64.b64decode(row["data"], validate=True)
                )
                if (
                    len(data) != row["payload_bytes"]
                    or hashlib.sha256(data).hexdigest() != row["payload_sha256"]
                ):
                    raise ValueError("Event payload corrupt")
                if len(data) > self.options.max_message_bytes:
                    raise ValueError("Saved event exceeds message bound")
                if row["encoding"] == "utf8":
                    projection = self.json_projection(row, data)
                    if {k: row[k] for k in ("record", "numbers", "parse_status") if k in row} != projection:
                        raise ValueError("Event JSON projection differs from payload")
                state["messages"] += 1
                state["payload_bytes"] += len(data)
            state.update(
                entries=n,
                bytes=state["bytes"] + size,
                chain=digest(canonical([state["chain"], n, hashed, size])),
            )
            if chain != state["chain"]:
                raise ValueError("Event journal chain corrupt")
        if state != self.state:
            raise ValueError("Event journal accounting corrupt")
        if (
            state["messages"] > self.options.max_messages
            or state["payload_bytes"] > self.options.max_total_bytes
            or state["bytes"] > self.options.max_storage_bytes
            or len(connections) > self.options.max_connections
        ):
            raise ValueError("Saved event inventory exceeds requested bounds")
        self.connection_state = connections
        if self.streams is not None:
            self.streams.validate()

    def export(self, discovery):
        self.validate()
        self.validate_export()
        if self.streams is not None:
            from .fetch_stream_export import export

            self.stream_artifacts = export(self.streams)
        deadline = time.monotonic() + self.options.max_validation_seconds
        links = 0

        def records():
            nonlocal links
            for row in self.rows():
                if time.monotonic() > deadline:
                    raise ValueError("Event export validation time bound exceeded")
                if row["kind"] != "message":
                    continue
                if "record" in row:
                    for url, pointer in url_values(row["record"]):
                        if links >= self.options.max_links:
                            self.issue("event_link_budget")
                            break
                        links += 1
                        proof = discovery.graph.proof(
                            row["url"],
                            "browser_event_message",
                            f"{row['connection']}:{row['ordinal']}:{pointer}",
                            content_hash=row["payload_sha256"],
                        )
                        parent = discovery.graph.node(
                            row["protocol"],
                            row["url"],
                            key=row["connection"],
                            state="observed",
                            evidence=proof,
                        )
                        discovery.enqueue(url, 1, "page", parent, "event_references_resource", proof)
                yield row

        path = self.directory / "event-records.jsonl"
        receipt = export_jsonl(path, records())
        with self.db:
            self.set("export", receipt)
            self.set("export_entries", self.state["entries"])
        return receipt

    def validate_export(self):
        previous = self.get("export")
        path = self.directory / "event-records.jsonl"
        no_symlink(path)
        if previous is None:
            if path.exists():
                raise ValueError("Event export has no original receipt")
            return
        last = self.get("export_entries")
        if not isinstance(last, int) or not 0 <= last <= self.state["entries"]:
            raise ValueError("Event export prefix corrupt")
        deadline = time.monotonic() + self.options.max_validation_seconds
        hashed, size, count = hashlib.sha256(), 0, 0
        for row in self.rows():
            if row["ordinal"] > last:
                break
            if time.monotonic() > deadline:
                raise ValueError("Event export validation time bound exceeded")
            if row["kind"] != "message":
                continue
            raw = (canonical(row) + "\n").encode()
            hashed.update(raw)
            size += len(raw)
            count += 1
        expected = dict(path=str(path), sha256=hashed.hexdigest(), bytes=size, rows=count)
        if previous != expected:
            raise ValueError("Event export receipt differs from original journal")
        if path.exists():
            from .downloads import hash_file

            mark = file_mark(path)
            if (
                path.stat().st_size != size
                or hash_file(path, deadline=deadline).hexdigest() != previous["sha256"]
                or file_mark(path) != mark
            ):
                raise ValueError("Saved event export changed")

    def report(self):
        return {
            "coverage": "bounded_observed_messages",
            "remote_completeness": "not_established",
            **self.anchor(),
            "capture_complete": not self.state["issues"],
        }

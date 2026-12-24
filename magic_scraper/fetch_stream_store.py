"""Atomic response-byte evidence and deterministic SSE message projections."""

import hashlib
import time

from .batch_spec import digest
from .dataset_source import decode
from .event_store import EventLimit
from .recipes import canonical
from .sse_framing import SSEParser, SSELimit
from .jsonl_spec import JSONLinesProblem
from .line_stream_framing import LineParser
from .line_stream_spec import LINE_PROTOCOLS

STREAM_PROTOCOLS = {"fetch_sse", *LINE_PROTOCOLS}


def empty_state():
    return dict(chunks=0, raw_bytes=0, storage_bytes=0, chain="")


class FetchStreamStore:
    def __init__(self, events, options):
        self.events, self.db, self.options = events, events.db, options
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS stream_chunks "
            "(n INTEGER PRIMARY KEY,connection TEXT NOT NULL,seq INTEGER NOT NULL,"
            "raw BLOB NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,chain TEXT NOT NULL)"
        )
        self.db.commit()
        self.state = events.get("stream_state", empty_state())
        self.opened, self.parsers, self.sequences = {}, {}, {}
        self.validate()

    def parser(self, metadata=None):
        metadata = metadata or {}
        if metadata.get("protocol") in LINE_PROTOCOLS or "line_framing" in metadata:
            framing = metadata.get("line_framing", {})
            options = self.options.json_lines
            mime = (
                metadata.get("response_headers", {}).get("content-type", "").split(";", 1)[0].strip().lower()
            )
            if (
                options is None
                or framing != options.framing(framing.get("format"))
                or options.mime_types.get(mime) != framing["format"]
                or metadata.get("protocol", "fetch_" + framing["format"]) != "fetch_" + framing["format"]
            ):
                raise ValueError("Line stream framing or observed MIME changed")
            return LineParser(framing)
        return SSEParser(max_line_bytes=self.options.line_bytes, max_event_bytes=self.options.event_bytes)

    def anchor(self):
        return dict(self.state)

    def open(self, metadata):
        key = metadata["connection"]
        parser = self.parser(metadata)
        protocol = (
            "fetch_" + metadata["line_framing"]["format"] if isinstance(parser, LineParser) else "fetch_sse"
        )
        row = self.events.append(dict(metadata, kind="open", protocol=protocol))
        self.opened[key], self.parsers[key], self.sequences[key] = row, parser, 0
        return row

    def envelope(self, key, message, chunk, seq, index):
        source = self.opened[key]
        return {
            **{k: v for k, v in source.items() if k not in {"kind", "at", "ordinal"}},
            "kind": "message",
            **(
                dict(payload=message["payload"], json_line=message["json_line"])
                if source["protocol"] in LINE_PROTOCOLS
                else dict(payload=message["data"], event_id=message["id"], event_name=message["event"])
            ),
            "stream_chunk": chunk,
            "stream_sequence": seq,
            "stream_event_index": index,
            **({"stream_terminal": True} if chunk is None else {}),
        }

    def feed(self, key, data):
        if key not in self.opened or self.events.connection_state[key]["ended"]:
            raise ValueError("Stream connection is missing or ended")
        if not data:
            return None
        if (
            len(data) > self.options.max_chunk_bytes
            or self.state["chunks"] >= self.options.max_chunks
            or self.state["raw_bytes"] + len(data) > self.options.max_bytes
        ):
            raise EventLimit("stream_chunk_byte_budget")
        # Parsing cannot advance the live state until raw bytes and projections
        # commit together. This also protects against SQLite/write failures.
        parser = self.parsers[key].copy()
        n, seq = self.state["chunks"] + 1, self.sequences[key] + 1
        messages, failure = [], ""
        try:
            for message in parser.feed(data):
                messages.append(message)
        except (SSELimit, JSONLinesProblem) as exc:
            failure = str(exc)
        with self.events.atomic():
            first = self.events.state["entries"] + 1
            for index, message in enumerate(messages):
                self.events.append(self.envelope(key, message, n, seq, index))
            body = dict(
                codec=2 if isinstance(parser, LineParser) else 1,
                connection=key,
                sequence=seq,
                bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                parser=parser.checkpoint() if not failure else None,
                failure=failure,
                messages=len(messages),
                first_message=first if messages else None,
                event_entries=self.events.state["entries"],
                event_chain=self.events.state["chain"],
            )
            raw = canonical(body)
            hashed, size = digest(raw), len(raw.encode()) + len(data)
            if self.state["storage_bytes"] + size > self.options.max_storage_bytes:
                raise EventLimit("stream_storage_budget")
            state = dict(
                chunks=n,
                raw_bytes=self.state["raw_bytes"] + len(data),
                storage_bytes=self.state["storage_bytes"] + size,
                chain=digest(canonical([self.state["chain"], n, hashed, size])),
            )
            self.db.execute(
                "INSERT INTO stream_chunks VALUES (?,?,?,?,?,?,?,?)",
                (n, key, seq, data, raw, hashed, size, state["chain"]),
            )
            self.events.set("stream_state", state)
            if failure:
                self.events.issue(failure)
        self.state, self.parsers[key], self.sequences[key] = state, parser, seq
        return failure

    def terminal(self, key):
        parser = self.parsers[key].copy()
        return dict(
            response_bytes=parser.received,
            response_sha256=parser.raw_hash.hexdigest(),
            framing_failed=parser.failed,
            unfinished_event=None if parser.failed else parser.finish()["unfinished_event"],
        )

    def end(self, key, reason):
        if self.events.connection_state[key]["ended"]:
            return
        source = self.opened[key]
        if source["protocol"] in LINE_PROTOCOLS:
            messages, terminal = self.line_terminal(key, reason)
            with self.events.atomic():
                first = self.events.state["entries"] + 1
                for index, message in enumerate(messages):
                    self.events.append(self.envelope(key, message, None, self.sequences[key], index))
                self.events.append(
                    dict(
                        kind="end",
                        connection=key,
                        url=source["url"],
                        protocol=source["protocol"],
                        reason=reason,
                        terminal_messages=len(messages),
                        first_terminal_message=first if messages else None,
                        stream_sequence=self.sequences[key],
                        **terminal,
                    )
                )
                if terminal["framing_failure"]:
                    self.events.issue(terminal["framing_failure"])
            return terminal["framing_failure"]
        self.events.append(
            dict(
                kind="end",
                connection=key,
                url=source["url"],
                protocol="fetch_sse",
                reason=reason,
                **self.terminal(key),
            )
        )

    def line_terminal(self, key, reason):
        parser = self.parsers[key].copy()
        messages = []
        if not parser.failed:
            try:
                messages = parser.finish(reason)
            except JSONLinesProblem:
                pass  # Preserve the original rejected tail and explicit failure.
        return messages, dict(
            response_bytes=parser.received,
            response_sha256=parser.raw_hash.hexdigest(),
            framing_failed=parser.failed,
            framing_failure=parser.failure,
            unframed_bytes=parser.received - parser.offset,
            physical_lines=parser.lines,
            source_complete=reason == "response_ended" and not parser.failed,
            parser=parser.checkpoint() if not parser.failed else None,
        )

    def verify_message(self, envelope, ordinal):
        saved = self.db.execute("SELECT body FROM journal WHERE n=?", (ordinal,)).fetchone()
        if saved is None:
            raise ValueError("Stream message projection missing")
        saved = decode(saved[0])
        payload = envelope.pop("payload")
        envelope.update(
            data=payload,
            encoding="utf8",
            payload_bytes=len(payload.encode()),
            payload_sha256=hashlib.sha256(payload.encode()).hexdigest(),
        )
        projection = {
            k: v for k, v in saved.items() if k not in {"at", "ordinal", "record", "numbers", "parse_status"}
        }
        if projection != envelope:
            raise ValueError("Stream message differs from original response bytes")

    def raw_chunks(self, key, *, upto=None):
        # Callers validate the store before reading; SQLite supplies one bounded
        # accepted chunk at a time rather than materializing a whole response.
        upto = self.sequences[key] if upto is None else upto
        for (data,) in self.db.execute(
            "SELECT raw FROM stream_chunks WHERE connection=? AND seq<=? ORDER BY n", (key, upto)
        ):
            yield data

    def verify_anchor(self, anchor):
        if (
            not isinstance(anchor, dict)
            or set(anchor) != set(empty_state())
            or type(anchor["chunks"]) is not int
            or not 0 <= anchor["chunks"] <= self.state["chunks"]
        ):
            raise ValueError("Stream checkpoint accounting corrupt")
        state = empty_state()
        deadline = time.monotonic() + self.events.options.max_validation_seconds
        for n, body, size, chain in self.db.execute(
            "SELECT n,body,bytes,chain FROM stream_chunks WHERE n<=? ORDER BY n", (anchor["chunks"],)
        ):
            if time.monotonic() > deadline:
                raise ValueError("Stream checkpoint validation time bound exceeded")
            state.update(
                chunks=n,
                raw_bytes=state["raw_bytes"] + decode(body)["bytes"],
                storage_bytes=state["storage_bytes"] + size,
                chain=chain,
            )
        if state != anchor:
            raise ValueError("Stream journal differs from UI checkpoint")

    def validate(self):
        deadline = time.monotonic() + self.events.options.max_validation_seconds
        self.opened, self.parsers, self.sequences = {}, {}, {}
        ended, expected_messages = {}, 0
        for row in self.events.rows():
            if time.monotonic() > deadline:
                raise ValueError("Stream validation time bound exceeded")
            if row.get("protocol") not in STREAM_PROTOCOLS:
                continue
            key = row["connection"]
            if row["kind"] == "open":
                self.opened[key], self.parsers[key], self.sequences[key] = row, self.parser(row), 0
            elif row["kind"] == "message":
                expected_messages += 1
            elif row["kind"] == "end":
                ended[key] = row
        state, messages_seen, last_message = empty_state(), 0, 0
        for n, key, seq, data, raw, hashed, size, chain, raw_size, body_size in self.db.execute(
            "SELECT n,connection,seq,substr(raw,1,?),substr(body,1,16385),hash,bytes,chain,"
            "length(raw),length(CAST(body AS BLOB)) FROM stream_chunks ORDER BY n",
            (self.options.max_chunk_bytes + 1,),
        ):
            if time.monotonic() > deadline:
                raise ValueError("Stream validation time bound exceeded")
            if (
                n != state["chunks"] + 1
                or key not in self.opened
                or seq != self.sequences[key] + 1
                or raw_size > self.options.max_chunk_bytes
                or len(data) != raw_size
                or body_size > 16384
                or len(raw.encode()) != body_size
                or size != body_size + raw_size
                or digest(raw) != hashed
            ):
                raise ValueError("Stream chunk identity or storage corrupt")
            body, parser = decode(raw), self.parsers[key]
            if (
                body.get("codec") != (2 if isinstance(parser, LineParser) else 1)
                or body.get("connection") != key
                or body.get("sequence") != seq
                or body.get("bytes") != len(data)
                or body.get("sha256") != hashlib.sha256(data).hexdigest()
                or parser.failed
            ):
                raise ValueError("Stream chunk bytes or sequence corrupt")
            failure, count = "", 0
            try:
                for message in parser.feed(data):
                    ordinal = body["first_message"] + count
                    if ordinal <= last_message or ordinal <= self.opened[key]["ordinal"]:
                        raise ValueError("Stream message order corrupt")
                    envelope = self.envelope(key, message, n, seq, count)
                    self.verify_message(envelope, ordinal)
                    if key in ended and ordinal >= ended[key]["ordinal"]:
                        raise ValueError("Stream message follows its termination")
                    count += 1
                    last_message = ordinal
            except (SSELimit, JSONLinesProblem) as exc:
                failure = str(exc)
            anchor = self.db.execute(
                "SELECT chain FROM journal WHERE n=?", (body["event_entries"],)
            ).fetchone()
            if (
                body["messages"] != count
                or body["failure"] != failure
                or body["parser"] != (parser.checkpoint() if not failure else None)
                or (not count and body["first_message"] is not None)
                or (count and body["first_message"] + count - 1 != body["event_entries"])
                or not anchor
                or body["event_chain"] != anchor[0]
                or body["event_entries"] < self.opened[key]["ordinal"]
                or (key in ended and body["event_entries"] >= ended[key]["ordinal"])
            ):
                raise ValueError("Stream framing or event journal anchor corrupt")
            state = dict(
                chunks=n,
                raw_bytes=state["raw_bytes"] + len(data),
                storage_bytes=state["storage_bytes"] + size,
                chain=digest(canonical([state["chain"], n, hashed, size])),
            )
            if chain != state["chain"]:
                raise ValueError("Stream journal chain corrupt")
            self.sequences[key] = seq
            messages_seen += count
        if state != self.state:
            raise ValueError("Stream journal accounting corrupt")
        if (
            state["chunks"] > self.options.max_chunks
            or state["raw_bytes"] > self.options.max_bytes
            or state["storage_bytes"] > self.options.max_storage_bytes
        ):
            raise ValueError("Saved stream exceeds requested bounds")
        for key, row in ended.items():
            if self.opened[key]["protocol"] in LINE_PROTOCOLS:
                messages, terminal = self.line_terminal(key, row["reason"])
                if (
                    row.get("terminal_messages") != len(messages)
                    or row.get("stream_sequence") != self.sequences[key]
                    or row.get("first_terminal_message")
                    != (row["ordinal"] - len(messages) if messages else None)
                ):
                    raise ValueError("Line stream terminal projection accounting corrupt")
                for index, message in enumerate(messages):
                    ordinal = row["first_terminal_message"] + index
                    if ordinal <= self.opened[key]["ordinal"]:
                        raise ValueError("Line stream terminal message precedes its connection")
                    self.verify_message(
                        self.envelope(key, message, None, self.sequences[key], index), ordinal
                    )
                messages_seen += len(messages)
            else:
                terminal = self.terminal(key)
            if any(row.get(k) != v for k, v in terminal.items()):
                raise ValueError("Stream termination differs from original bytes")
        if messages_seen != expected_messages:
            raise ValueError("Stream journal accounting corrupt")
        from .fetch_stream_export import validate_exports

        validate_exports(self)

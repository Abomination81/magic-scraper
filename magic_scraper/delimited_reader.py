"""Strict streaming CSV records; inference never consumes an incomplete sample row."""

import codecs
import csv
import threading
from contextlib import contextmanager

from .delimited_spec import DelimitedProblem

# csv.field_size_limit is process-global. All changes by this adapter are serialized
# and restored, including generator cancellation and concurrent MCP worker threads.
FIELD_LOCK = threading.RLock()


class Lines:
    def __init__(self, stream, request, tick):
        self.stream, self.request, self.tick = stream, request, tick
        self.record_chars = self.total_chars = self.line = 0

    def __iter__(self):
        return self

    def __next__(self):
        self.tick()
        remaining = self.request.max_record_chars - self.record_chars
        text = self.stream.readline(remaining + 1)
        if not text:
            raise StopIteration
        if len(text) > remaining:
            raise DelimitedProblem("record_character_budget")
        if "\0" in text:
            raise DelimitedProblem("nul_in_text")
        self.record_chars += len(text)
        self.total_chars += len(text)
        self.line += 1
        return text


def encoding(path, request):
    if request.encoding != "auto":
        return request.encoding
    with path.open("rb") as stream:
        prefix = stream.read(4)
    for bom, name in [
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ]:
        if prefix.startswith(bom):
            return name
    return "utf-8"


@contextmanager
def rows(path, settings, request, tick=lambda: None):
    with FIELD_LOCK:
        previous = csv.field_size_limit()
        csv.field_size_limit(request.max_field_chars)
        try:
            with path.open(encoding=settings["encoding"], errors="strict", newline="") as stream:
                lines = Lines(stream, request, tick)
                reader = csv.reader(
                    lines,
                    delimiter=settings["delimiter"],
                    quotechar=request.quotechar,
                    escapechar=request.escapechar,
                    doublequote=request.doublequote,
                    skipinitialspace=False,
                    strict=True,
                )

                def values():
                    while True:
                        start = lines.line + 1
                        lines.record_chars = 0
                        try:
                            value = next(reader)
                        except StopIteration:
                            return
                        except UnicodeError as exc:
                            raise DelimitedProblem("invalid_text_encoding") from exc
                        except csv.Error as exc:
                            reason = (
                                "field_character_budget"
                                if "field larger than field limit" in str(exc)
                                else "malformed_delimited_record"
                            )
                            raise DelimitedProblem(reason) from exc
                        if len(value) > request.max_columns:
                            raise DelimitedProblem("column_budget")
                        yield value, start, lines.line, lines.total_chars

                yield values()
        finally:
            csv.field_size_limit(previous)


def settings(path, request, tick=lambda: None):
    result = {"encoding": encoding(path, request), "delimiter": request.delimiter}
    if request.delimiter != "auto":
        return result
    try:
        with path.open(encoding=result["encoding"], errors="strict", newline="") as stream:
            prefix = stream.read(256).lstrip().lower()
    except UnicodeError as exc:
        raise DelimitedProblem("invalid_text_encoding") from exc
    if prefix.startswith(("<!doctype html", "<html", "<body", "<head", "<script", "<?xml")):
        raise DelimitedProblem("markup_is_not_delimited_data")
    candidates = []
    for delimiter in (",", "\t", ";", "|"):
        widths = []
        try:
            with rows(path, {**result, "delimiter": delimiter}, request, tick) as stream:
                for value, _, _, chars in stream:
                    if chars > request.sample_chars:
                        break
                    if value:
                        widths.append(len(value))
                    if len(widths) >= request.sample_rows:
                        break
        except DelimitedProblem:
            continue
        if len(widths) >= 2 and min(widths) > 1 and len(set(widths)) == 1:
            candidates.append(delimiter)
    if len(candidates) != 1:
        raise DelimitedProblem("delimiter_unresolved_set_explicitly")
    return {**result, "delimiter": candidates[0]}

"""Stream HTML access signals with bounded parser state; never execute downloaded HTML."""

import codecs
import hashlib
import re
from html.parser import HTMLParser

CHUNK = 65536
MAX_DEPTH = 256
MAX_TOKEN = 65536
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
INERT = {"pre", "code", "template", "noscript", "textarea"}


class ContentLimit(Exception):
    pass


class Signals(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.title = ""
        self.heading = ""
        self.vendor = False
        self.password_form = False
        self.challenge_form = False

    def handle_starttag(self, tag, attrs):
        if len(self.stack) >= MAX_DEPTH or len(self.get_starttag_text()) > MAX_TOKEN:
            raise ContentLimit()
        values = dict(attrs)
        hidden = (
            any(frame[1] for frame in self.stack)
            or tag in INERT
            or "hidden" in values
            or (values.get("aria-hidden") or "").lower() == "true"
            or re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", values.get("style") or "", re.I)
        )
        if not hidden:
            src = values.get("src") or ""
            if tag == "script" and re.search(r"/cdn-cgi/challenge-platform/", src, re.I):
                self.vendor = True
            if tag == "iframe" and (
                src.startswith("https://challenges.cloudflare.com/") or "_Incapsula_Resource" in src
            ):
                self.vendor = True
            if tag in {"form", "div"} and values.get("id") in {
                "challenge-form",
                "px-captcha",
                "challenge-stage",
            }:
                self.challenge_form = True
            if (
                tag == "input"
                and (values.get("type") or "").lower() == "password"
                and "disabled" not in values
            ):
                self.password_form |= any(frame[0] == "form" and not frame[1] for frame in self.stack)
        if tag not in VOID:
            self.stack.append((tag, bool(hidden)))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, value):
        if not self.stack or any(frame[1] for frame in self.stack):
            return
        tag = self.stack[-1][0]
        if tag == "title":
            self.title = (self.title + value)[:512]
        if tag in {"h1", "h2"}:
            self.heading = (self.heading + value)[:1024]

    def result(self):
        title = " ".join(self.title.lower().split())
        heading = " ".join(self.heading.lower().split())
        challenge_title = bool(
            re.search(
                r"^(?:just a moment|verify (?:that )?you are human|security (?:check|verification)|attention required|checking your browser)",
                title,
            )
        )
        challenge_heading = bool(
            re.search(r"^(?:verify (?:that )?you are human|checking your browser)", heading)
        )
        if (self.vendor or self.challenge_form) and (challenge_title or challenge_heading):
            return "challenge", ["html_challenge_structure"]
        if self.password_form and re.search(r"\b(?:sign in|log in|login|authentication required)\b", title):
            return "authentication_required", ["html_login_password_form"]
        if (self.vendor or self.challenge_form) and not challenge_title:
            return "no_access_signal", ["challenge_widget_without_access_page"]
        return "no_access_signal", []


def encoding(prefix):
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


def inspect_body(path, tick=lambda: None):
    """Non-HTML needs a prefix; HTML streams through EOF with fixed retained state."""
    initial = path.stat()
    size = initial.st_size
    hashed, scanned = hashlib.sha256(), 0
    with path.open("rb") as stream:
        first = stream.read(CHUNK)
        hashed.update(first)
        scanned += len(first)
        name = encoding(first)
        decoder = codecs.getincrementaldecoder(name)(errors="strict")
        try:
            text = decoder.decode(first, final=scanned == size)
        except UnicodeError:
            # Binary downloads are normal. An HTML-looking invalid UTF-8 prefix is uncertain.
            text = first.decode("ascii", errors="ignore")
            invalid = True
        else:
            invalid = False
        prefix = text.lstrip("\ufeff \t\r\n")
        prefix = re.sub(r"^(?:(?:<!--[\s\S]*?-->|<\?xml[^>]*\?>)\s*)+", "", prefix)
        html = bool(re.match(r"<(?:!doctype\s+html\b|html\b|head\b|body\b|title\b|form\b)", prefix, re.I))
        state, reasons = "no_access_signal", []
        if not html:
            if len(first) == CHUNK and (not prefix or prefix.startswith(("<!--", "<?xml"))):
                state, reasons = "inspection_limit", ["html_sniff_window_incomplete"]
        elif invalid:
            state, reasons = "inspection_limit", ["html_encoding_invalid"]
        else:
            parser = Signals()
            try:
                while True:
                    tick()
                    parser.feed(text)
                    if len(parser.rawdata) > MAX_TOKEN:
                        raise ContentLimit()
                    chunk = stream.read(CHUNK)
                    if not chunk:
                        if parser.rawdata.lstrip().startswith("<"):
                            raise ContentLimit()
                        parser.close()
                        break
                    hashed.update(chunk)
                    scanned += len(chunk)
                    text = decoder.decode(chunk, final=scanned == size)
                state, reasons = parser.result()
            except (ContentLimit, UnicodeError):
                state, reasons = "inspection_limit", ["html_parser_state_limit_or_encoding"]
            if state == "no_access_signal" and parser.rawdata:
                state, reasons = "inspection_limit", ["html_token_incomplete"]
    tick()
    final = path.stat()
    if any(
        getattr(initial, k) != getattr(final, k)
        for k in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    ):
        raise ValueError("Browser payload changed during content inspection")
    return dict(
        version=1,
        representation="html" if html else "other",
        classification=state,
        reasons=reasons,
        scanned_bytes=scanned,
        scanned_sha256=hashed.hexdigest(),
        complete=scanned == size,
        encoding=name if html else None,
    )

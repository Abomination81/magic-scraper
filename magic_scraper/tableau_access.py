"""View-bound browser credentials; runtime sessions never enter durable identity."""

import re
from collections import Counter
from urllib.parse import parse_qsl, urlsplit

from .credentials import fingerprint, validate
from .tableau_spec import VIEW
from .urls import normalize_url, origin

# Parameters added by the publisher's embedding library, not arbitrary view filters.
EMBED_PARAMETERS = {
    ":embed",
    ":showVizHome",
    ":apiID",
    ":apiInternalVersion",
    ":apiExternalVersion",
    ":toolbar",
    ":tabs",
    ":device",
    ":display_count",
    ":showShareOptions",
    ":origin",
    ":render",
    ":isGuestRedirectFromVizportal",
    ":redirect",
    ":mobile",
    ":embcount",
    "navType",
    "navSrc",
    "mobile",
    ":disableUrlActionsPopups",
    ":hideEditButton",
    ":hideEditInDesktopButton",
    ":suppressDefaultEditBehavior",
    ":jsdebug",
}


class TableauAccess:
    def __init__(self, profile, source, binding):
        if not profile or profile.operation_key(source) != binding:
            raise ValueError("Tableau source differs from its credential binding")
        entry = profile.data.get("access_bindings", {}).get(binding)
        validate(profile, binding, entry)
        if entry.get("parameters"):
            raise ValueError("Tableau query/form credentials require a separate embedding contract")
        self.profile_identity = profile.data["id"]
        self.binding = binding
        self.source = normalize_url(source)
        p = urlsplit(self.source)
        match = VIEW.fullmatch(p.path)
        if not match or re.search(r"%(?:2f|5c|2e)|\\", p.path, re.I):
            raise ValueError("Tableau credential source requires an unambiguous published view")
        self.origin, self.path = origin(source), p.path.rstrip("/")
        self.query = parse_qsl(p.query, keep_blank_values=True)
        if len(dict(self.query)) != len(self.query):
            raise ValueError("Tableau credential source has duplicate query parameters")
        site = p.path.split("/views/", 1)[0]
        self.root = "/vizql" + site + "/w/" + match[1] + "/v/" + match[2]
        self.contract = fingerprint([1, self.profile_identity, binding, "tableau", self.source])
        self.sessions = set()
        self.attempts = Counter()

    def phase(self, url, method="GET", body=None, body_encoding=None):
        from .tableau_browser import READ_COMMANDS, SESSION_COMMANDS

        p = urlsplit(url)
        if origin(url) != self.origin:
            return ""
        if method == "GET" and p.path.rstrip("/") == self.path:
            pairs = parse_qsl(p.query, keep_blank_values=True)
            supplied = dict(pairs)
            if (
                len(supplied) == len(pairs)
                and all(supplied.get(k) == v for k, v in self.query)
                and all((k, v) in self.query or k in EMBED_PARAMETERS for k, v in pairs)
            ):
                return "view"
            return ""
        if method != "POST" or not p.path.startswith(self.root + "/"):
            return ""
        suffix = p.path[len(self.root) :]
        if (
            re.fullmatch(r"/startSession/(?:sessions/[A-Za-z0-9_.:~-]{1,256}/)?viewing", suffix)
            and not self.sessions
        ):
            pairs = parse_qsl(p.query, keep_blank_values=True)
            if len(dict(pairs)) == len(pairs) and all(
                (k, v) in self.query or k in EMBED_PARAMETERS for k, v in pairs
            ):
                return "start"
        if p.query:
            return ""
        match = re.fullmatch(r"/bootstrapSession/sessions/([A-Za-z0-9_.:~-]{1,256})", suffix)
        if match and (not self.sessions or match[1] in self.sessions):
            return "bootstrap"
        match = re.fullmatch(r"/sessions/([A-Za-z0-9_.:~-]{1,256})/commands/(tabdoc|tabsrv)/([^/]+)", suffix)
        if match and match[1] in self.sessions:
            if match[3] in READ_COMMANDS:
                return "reader"
            if match[3] in SESSION_COMMANDS:
                return "selection"
        return ""

    def sensitive(self, url):
        path = urlsplit(url).path
        # Versioned runtime assets share the /vizql prefix. They remain ordinary
        # browser resources and never receive the selected view's auth headers.
        if re.fullmatch(r"/vizql/v_[A-Za-z0-9_]+/(javascripts|css|images|fonts)/.+", path):
            return False
        return "/views/" in path or path.startswith("/vizql/")

    def operation_key(self, url, method="GET", body=None, body_encoding=None):
        return self.binding if self.phase(url, method, body, body_encoding) else ""

    def headers(self, profile, url, jar=None, method="GET", body=None, body_encoding=None):
        if profile.data["id"] != self.profile_identity:
            raise ValueError("Tableau credential profile identity changed")
        entry = profile.data.get("access_bindings", {}).get(self.binding)
        validate(profile, self.binding, entry)
        return dict(entry["headers"]) if self.phase(url, method, body, body_encoding) else {}

    def accepted(self, url, phase, status):
        if phase == "bootstrap" and 200 <= status < 300:
            self.sessions.add(urlsplit(url).path.rsplit("/", 1)[-1])

    def report(self):
        return {
            "adapter": "tableau",
            "source_binding": self.binding,
            "contract_hash": self.contract,
            "phase_requests": dict(self.attempts),
            "runtime_sessions": len(self.sessions),
        }


def configure_tableau_access(transport, source, binding=""):
    profile = transport.profile
    if not binding and profile and profile.data.get("credential_policy") == "scoped":
        key = profile.operation_key(source)
        if key in profile.data.get("access_bindings", {}):
            binding = key
    if binding:
        transport.native = TableauAccess(profile, source, binding)
    return transport.native

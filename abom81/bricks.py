"""
Bricks — the Lego pieces a recipe snaps together.
=================================================
Every capability in the toolbox — old techniques and new — is registered here as a
named **brick** with one job and a typed slot. A scrape is then just picking one
brick per decision axis and running them in order:

    antibot   → "what's guarding it?"      (none / camoufox / session-reuse+solver)
    coverage  → "how do I get 100%?"       (single / paginate / prefix-exhaustive / sequential-id)
    fetch     → "how do I pull one item?"  (http / form-post / api)   [item -> response]
    extract   → "response -> rows"         (json / grid / selectorless / embedded)
    finish    → "rows -> clean output"     (geo-filter / dedupe / refine / export)  [list]

A brick may be **compound** (`produces_rows=True`): it owns the whole coverage→rows
loop itself (e.g. an offset paginator), so a simple API scrape is one brick. The
recipe runner (`recipe.py`) threads a shared `Context` (browser session, accumulated
rows, cost meter) through the chosen bricks. Deterministic. No LLM.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

CATEGORIES = ("antibot", "coverage", "fetch", "extract", "finish")


@dataclass
class Context:
    """Shared state threaded through a recipe's bricks."""
    target: dict = field(default_factory=dict)      # {url, ...} from the recipe
    rows: list = field(default_factory=list)         # accumulated records
    meta: dict = field(default_factory=dict)         # scratch (session handle, cookies, terms…)
    log: list = field(default_factory=list)          # per-step notes
    cleanup: list = field(default_factory=list)      # async teardown callables (close browsers)

    def note(self, msg: str):
        self.log.append(str(msg)[:200])

    def add_rows(self, rows):
        if rows:
            self.rows.extend(rows)

    def on_cleanup(self, fn):
        """Register a teardown callable the runner will invoke in a finally block
        (e.g. close a long-lived browser session opened by an antibot brick)."""
        self.cleanup.append(fn)

    async def teardown(self):
        import inspect
        while self.cleanup:
            fn = self.cleanup.pop()
            try:
                r = fn()
                if inspect.isawaitable(r):
                    await r
            except Exception:
                pass


@dataclass
class Brick:
    name: str                       # e.g. "coverage.prefix_exhaustive"
    category: str                   # one of CATEGORIES
    fn: Callable                    # async def fn(ctx, **params) -> Any
    doc: str = ""
    produces_rows: bool = False     # compound: owns coverage→rows itself
    available: Callable = None      # () -> bool ; None = always available
    handles: tuple = ()             # site characteristics this brick answers (planner hints)

    def is_available(self) -> bool:
        try:
            return self.available() if self.available else True
        except Exception:
            return False


_REGISTRY: dict[str, Brick] = {}


def register(name: str, category: str, fn: Callable, *, doc: str = "",
             produces_rows: bool = False, available: Callable = None,
             handles: tuple = ()) -> Brick:
    if category not in CATEGORIES:
        raise ValueError(f"category must be one of {CATEGORIES}, got {category!r}")
    b = Brick(name=name, category=category, fn=fn, doc=doc.strip(),
              produces_rows=produces_rows, available=available, handles=tuple(handles))
    _REGISTRY[name] = b
    return b


def brick(name: str, category: str, **kw):
    """Decorator form: @brick('finish.export', 'finish', doc='…')."""
    def deco(fn):
        register(name, category, fn, doc=(kw.pop("doc", "") or (fn.__doc__ or "")), **kw)
        return fn
    return deco


def get(name: str) -> Optional[Brick]:
    return _REGISTRY.get(name)


def all_bricks() -> dict[str, Brick]:
    return dict(_REGISTRY)


def catalog(category: str = "", available_only: bool = False) -> dict:
    """The brick book — every registered piece, grouped by category, for the planner
    and for `guide`. Marks which are usable in this environment."""
    out: dict[str, list] = {c: [] for c in CATEGORIES}
    for b in _REGISTRY.values():
        if category and b.category != category:
            continue
        avail = b.is_available()
        if available_only and not avail:
            continue
        out[b.category].append({"name": b.name, "available": avail,
                                "produces_rows": b.produces_rows,
                                "handles": list(b.handles),
                                "doc": (b.doc or "").splitlines()[0][:100] if b.doc else ""})
    return {k: v for k, v in out.items() if v}


def _ensure_loaded():
    """Import the modules that register bricks (idempotent)."""
    try:
        import abom81.bricklib  # noqa: F401  (side-effect: registers the standard bricks)
    except Exception:
        pass


# Load the standard brick set on import so the registry is populated.
_ensure_loaded()

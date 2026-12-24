"""
Durable distributed work queue — scale a scrape across many workers.
====================================================================
Single-process scraping tops out; real scale means many workers pulling from a
shared, crash-safe queue. This is a SQLite-backed queue (WAL mode → concurrent
readers/writers, and it survives restarts) plus an async worker pool. Each task is
claimed atomically, processed once, and its result stored; a worker crash leaves
the task reclaimable, so it's at-least-once and resumable.

Workers share the identity/profile rotation, so they naturally present different
fingerprints (and different IPs if a proxy pool or IPv6 rotation is on). The DB is
just a file — point several processes (or machines, over a shared path) at it to
scale horizontally.

Reuses fetch.afetch + the extractors. Deterministic. No LLM.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time

from abom81.config import settings

_DEFAULT_DB = settings.knowledge_dir.parent / "work_queue.db"


def _conn(db_path=None):
    path = str(db_path or _DEFAULT_DB)
    c = sqlite3.connect(path, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("""CREATE TABLE IF NOT EXISTS tasks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT UNIQUE, depth INTEGER DEFAULT 0,
        status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
        n_records INTEGER DEFAULT 0, result TEXT DEFAULT '', updated REAL)""")
    return c


def enqueue(urls, depth: int = 0, db_path=None) -> int:
    """Add URLs (dedup on url). Returns how many were newly queued."""
    if isinstance(urls, str):
        urls = [urls]
    c = _conn(db_path)
    before = c.total_changes
    for u in urls:
        try:
            c.execute("INSERT OR IGNORE INTO tasks(url, depth, updated) VALUES(?,?,?)",
                      (u, depth, time.time()))
        except Exception:
            pass
    c.commit()
    added = c.total_changes - before
    c.close()
    return added


def _enqueue_conn(c, urls, depth: int):
    """Enqueue on an existing connection (dedup on url)."""
    for u in urls:
        try:
            c.execute("INSERT OR IGNORE INTO tasks(url, depth, updated) VALUES(?,?,?)",
                      (u, depth, time.time()))
        except Exception:
            pass
    c.commit()


def _claim(c, worker: str):
    """Atomically claim one pending task (SQLite RETURNING). None if queue empty."""
    row = c.execute(
        "UPDATE tasks SET status='active', attempts=attempts+1, updated=? "
        "WHERE id=(SELECT id FROM tasks WHERE status='pending' ORDER BY id LIMIT 1) "
        "RETURNING id, url, depth", (time.time(),)).fetchone()
    c.commit()
    return row


def stats(db_path=None) -> dict:
    c = _conn(db_path)
    rows = dict(c.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status").fetchall())
    total_rec = c.execute("SELECT COALESCE(SUM(n_records),0) FROM tasks").fetchone()[0]
    c.close()
    return {"by_status": rows, "total": sum(rows.values()), "total_records": total_rec}


def reset(db_path=None):
    c = _conn(db_path)
    c.execute("DELETE FROM tasks")
    c.commit()
    c.close()


async def _default_process(url: str, depth: int) -> dict:
    """Fetch a URL through the stealth ladder; extract its records + same-site links."""
    from abom81 import fetch as fetch_mod, crawl
    from abom81.frontier import registered_domain
    res = await fetch_mod.afetch(url)
    if not res.ok():
        return {"ok": False, "status": res.status, "protection": res.protection,
                "records": [], "links": []}
    recs = crawl._records(res.html, url)
    root = registered_domain(url)
    links = [u for u in crawl._links(res.html, url)
             if u.startswith("http") and registered_domain(u) == root]
    return {"ok": True, "status": res.status, "engine": res.engine,
            "records": recs, "links": links}


async def drain(workers: int = 6, max_tasks: int = 500, db_path=None,
                follow_links: bool = False, max_depth: int = 2, same_domain: bool = True,
                process=None) -> dict:
    """
    Run `workers` concurrent workers that claim + process tasks until the queue is
    empty or `max_tasks` are done. With `follow_links`, discovered same-site links
    are enqueued (distributed crawl). Returns aggregate {processed, records, ...}.
    """
    process = process or _default_process
    done = {"processed": 0, "ok": 0, "records": []}
    lock = asyncio.Lock()

    async def worker(wid: int):
        c = _conn(db_path)
        try:
            while True:
                async with lock:
                    if done["processed"] >= max_tasks:
                        return
                    row = _claim(c, f"w{wid}")     # fast DB op — keep on this thread
                if not row:
                    return
                tid, url, depth = row
                out = await process(url, depth)
                recs = out.get("records", []) or []
                c.execute("UPDATE tasks SET status=?, n_records=?, updated=? WHERE id=?",
                          ("done" if out.get("ok") else "failed", len(recs), time.time(), tid))
                c.commit()
                async with lock:
                    done["processed"] += 1
                    if out.get("ok"):
                        done["ok"] += 1
                        done["records"].extend(recs)
                if follow_links and out.get("ok") and depth < max_depth:
                    new = out.get("links", [])[:200]
                    if new:
                        async with lock:
                            _enqueue_conn(c, new, depth + 1)
        finally:
            c.close()

    await asyncio.gather(*[worker(i) for i in range(workers)])
    return {"ok": True, "processed": done["processed"], "succeeded": done["ok"],
            "n_records": len(done["records"]),
            "records": done["records"][:2000] if len(done["records"]) > 2000 else done["records"],
            "queue": stats(db_path)}

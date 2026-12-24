"""JSON metadata shared by durable SQLite job stores."""

import json
import sqlite3

from .recipes import canonical


class MetadataStore:
    """The job owns the connection, schema and transaction boundary."""

    db: sqlite3.Connection

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, canonical(value)))

"""SQLite-backed dedup store.

Tracks which postings we've already shown to the user. The DB file
(`data/seen.sqlite`) is committed back to the repo by the GitHub Actions
workflow so state persists across runs.

Session #6 changes:
  - New column `fit_rationale`, added automatically to an existing DB
    (no data is lost; old rows just have it empty).
  - mark_seen now UPDATES the score and rationale of a posting that is
    already in the DB (keeping its original first_seen date). Before, it
    used INSERT OR IGNORE, so --force-rescore could never correct an old
    score.
  - get_seen_info(): look up stored score/rationale/first_seen, so the
    digest can show them for postings seen in earlier runs.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from typing import Iterable

from .models import Posting


SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_postings (
    uid          TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    title        TEXT NOT NULL,
    institution  TEXT,
    url          TEXT NOT NULL,
    first_seen   TEXT NOT NULL,
    fit_score    INTEGER
);

CREATE INDEX IF NOT EXISTS idx_first_seen ON seen_postings(first_seen);
"""

# Columns added after the original schema: (name, SQL type).
# Each is added to an existing DB if it's missing.
ADDED_COLUMNS = [
    ("fit_rationale", "TEXT"),
]


class DedupStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        existing = {
            row[1] for row in self._conn.execute("PRAGMA table_info(seen_postings)")
        }
        for name, sql_type in ADDED_COLUMNS:
            if name not in existing:
                self._conn.execute(
                    f"ALTER TABLE seen_postings ADD COLUMN {name} {sql_type}"
                )

    def is_seen(self, uid: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM seen_postings WHERE uid = ? LIMIT 1", (uid,)
        )
        return cur.fetchone() is not None

    def filter_new(self, postings: Iterable[Posting]) -> list[Posting]:
        """Return only postings we haven't seen before."""
        return [p for p in postings if not self.is_seen(p.uid)]

    def get_seen_info(self, uids: Iterable[str]) -> dict[str, dict]:
        """Return {uid: {"fit_score", "fit_rationale", "first_seen"}} for
        every uid that is in the DB. Unknown uids are simply absent."""
        info: dict[str, dict] = {}
        for uid in uids:
            row = self._conn.execute(
                "SELECT fit_score, fit_rationale, first_seen "
                "FROM seen_postings WHERE uid = ?",
                (uid,),
            ).fetchone()
            if row is not None:
                info[uid] = {
                    "fit_score": row[0],
                    "fit_rationale": row[1],
                    "first_seen": row[2],
                }
        return info

    def mark_seen(self, postings: Iterable[Posting]) -> None:
        """Insert new postings; for postings already in the DB, update the
        title/institution/url/score/rationale but keep first_seen."""
        now = datetime.now(timezone.utc).isoformat()
        rows = [
            (p.uid, p.source, p.title, p.institution, p.url, now,
             p.fit_score, p.fit_rationale)
            for p in postings
        ]
        self._conn.executemany(
            "INSERT INTO seen_postings "
            "(uid, source, title, institution, url, first_seen, fit_score, fit_rationale) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(uid) DO UPDATE SET "
            "  title = excluded.title, "
            "  institution = excluded.institution, "
            "  url = excluded.url, "
            "  fit_score = excluded.fit_score, "
            "  fit_rationale = excluded.fit_rationale",
            rows,
        )
        self._conn.commit()

    def close(self):
        self._conn.close()

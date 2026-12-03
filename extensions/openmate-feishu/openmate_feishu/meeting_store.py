"""The Feishu meeting cache and its append-only archive positions, in the extension's existing store."""

from __future__ import annotations

import json

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS meetings (
        meeting_id TEXT PRIMARY KEY, owner TEXT NOT NULL, topic TEXT NOT NULL,
        start REAL, end REAL, note_id TEXT NOT NULL DEFAULT '', minute_token TEXT NOT NULL DEFAULT '',
        note_doc_token TEXT NOT NULL DEFAULT '', verbatim_doc_token TEXT NOT NULL DEFAULT '',
        note_url TEXT NOT NULL DEFAULT '', note_title TEXT NOT NULL DEFAULT '',
        minute_url TEXT NOT NULL DEFAULT '', app_link TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'pending', summary TEXT NOT NULL DEFAULT '',
        todos TEXT NOT NULL DEFAULT '[]', chapters TEXT NOT NULL DEFAULT '[]', people TEXT NOT NULL DEFAULT '[]',
        links TEXT NOT NULL DEFAULT '[]',
        transcript TEXT, tries INTEGER NOT NULL DEFAULT 0, misses INTEGER NOT NULL DEFAULT 0,
        next_try REAL NOT NULL DEFAULT 0, updated REAL NOT NULL, kb_seq INTEGER NOT NULL DEFAULT 0,
        transcript_seq INTEGER NOT NULL DEFAULT 0, transcript_tries INTEGER NOT NULL DEFAULT 0,
        transcript_next REAL NOT NULL DEFAULT 0, archive_offered INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS meetings_end ON meetings(owner, end DESC, meeting_id)",
    "CREATE INDEX IF NOT EXISTS meetings_due ON meetings(owner, state, next_try)",
    "CREATE INDEX IF NOT EXISTS meetings_kb ON meetings(owner, kb_seq)",
    "CREATE INDEX IF NOT EXISTS meetings_transcript_kb ON meetings(owner, transcript_seq)",
    "CREATE INDEX IF NOT EXISTS meetings_transcript_due ON meetings(owner, state, transcript_next)"
    " WHERE transcript IS NULL AND transcript_next >= 0",
    "CREATE INDEX IF NOT EXISTS meetings_minute ON meetings(owner, minute_token)",
    "CREATE INDEX IF NOT EXISTS meetings_note ON meetings(owner, note_doc_token)",
)
_JSON = ("todos", "chapters", "people", "links")
_SEQ_KEY = "meetings_archive_seq"
_BRIEF = "meeting_id, topic, start, end, note_url, minute_url, app_link, state"


def _row(raw):
    out = dict(raw)
    for key in _JSON:
        if key in out:
            out[key] = json.loads(out[key])
    return out


class MeetingStore:
    def __init__(self, store):
        self.store = store
        store._tx(self._setup, chat_ids=())

    @staticmethod
    def _setup(db):
        for sql in _SCHEMA:
            db.execute(sql)

    def has_rows(self, owner):
        return self.store._one("SELECT 1 FROM meetings WHERE owner=? LIMIT 1", (owner,)) is not None

    def discover(self, owner, found, now):
        if not found:
            return
        # The same meeting may be seen by another identity. It belongs to that identity only after a fresh read.
        def write(db):
            db.executemany("DELETE FROM meetings WHERE meeting_id=? AND owner!=?", [(mid, owner) for mid in found])
            db.executemany(
                "INSERT INTO meetings(meeting_id, owner, topic, app_link, updated) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(meeting_id) DO NOTHING",
                [(mid, owner, topic, link, now) for mid, (topic, link) in found.items()])
        self.store._tx(write, chat_ids=())

    def known(self, owner, found):
        if not found:
            return set()
        marks = ",".join("?" for _ in found)
        return {r[0] for r in self.store._all(
            "SELECT meeting_id FROM meetings WHERE meeting_id IN (%s) AND owner=?" % marks, (*found, owner))}

    def due(self, owner, now):
        return [_row(r) for r in self.store._all(
            "SELECT * FROM meetings WHERE owner=? AND state='pending' AND next_try<=? ORDER BY next_try",
            (owner, now))]

    def due_transcripts(self, owner, now):
        return [_row(r) for r in self.store._all(
            "SELECT * FROM meetings WHERE owner=? AND state='ready' AND transcript IS NULL AND transcript_next>=0 "
            "AND transcript_next<=? ORDER BY transcript_next LIMIT 20", (owner, now))]

    def save(self, owner, mid, fields):
        """Assign archive positions in the same transaction that first makes their content available."""
        def write(db):
            row = db.execute("SELECT kb_seq, transcript_seq FROM meetings WHERE meeting_id=? AND owner=?",
                             (mid, owner)).fetchone()
            if row is None:
                return False
            values = {key: json.dumps(value, ensure_ascii=False) if key in _JSON else value
                      for key, value in fields.items()}
            notify = False
            for key, present in (("kb_seq", fields.get("state") == "ready"),
                                 ("transcript_seq", bool(fields.get("transcript")))):
                if present and not row[key]:
                    db.execute("INSERT INTO meta(key,value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE "
                               "SET value=CAST(value AS INTEGER)+1", (_SEQ_KEY,))
                    values[key] = int(db.execute("SELECT value FROM meta WHERE key=?", (_SEQ_KEY,)).fetchone()[0])
                    notify = True
            db.execute("UPDATE meetings SET " + ", ".join(key + "=?" for key in values) +
                       " WHERE meeting_id=? AND owner=?", (*values.values(), mid, owner))
            return notify
        return self.store._tx(write, chat_ids=())

    def recent(self, owner, since, now, limit, *, view="", query=""):
        columns = _BRIEF
        clauses = ["owner=?", "end BETWEEN ? AND ?"]
        args = [owner, since, now]
        if view == "items":
            columns += ", minute_token"
            clauses.append("(state='denied' OR (state='ready' AND archive_offered=1))")
        if view == "page":
            columns += ", todos, archive_offered"
            columns += ", (SELECT value FROM meta WHERE key='account_name') AS self_name"
        if query:
            clauses.append("instr(lower(topic), lower(?))>0")
            args.append(query)
        return [_row(r) for r in self.store._all(
            "SELECT " + columns + " FROM meetings WHERE " + " AND ".join(clauses) +
            " ORDER BY end DESC, meeting_id LIMIT ?", (*args, limit))]

    def get(self, owner, mid):
        row = self.store._one("SELECT * FROM meetings WHERE meeting_id=? AND owner=? AND end IS NOT NULL", (mid, owner))
        return _row(row) if row else None

    def cached_title(self, owner, kind, token):
        columns = {"minutes": ("minute_token", "topic"), "docx": ("note_doc_token", "note_title")}.get(kind)
        if not columns:
            return ""
        field, title = columns
        row = self.store._one("SELECT " + title + " FROM meetings WHERE owner=? AND " + field + "=?"
                              " AND " + title + "!='' LIMIT 1", (owner, token))
        return row[0] if row else ""

    def high_water(self):
        return int(self.store.meta_get(_SEQ_KEY, "0"))

    def archive(self, owner, after, limit):
        return [_row(r) for r in self.store._all(
            """WITH events(seq, meeting_id, part) AS (
                SELECT kb_seq, meeting_id, 'note' FROM meetings WHERE owner=? AND kb_seq>?
                UNION ALL
                SELECT transcript_seq, meeting_id, 'transcript' FROM meetings WHERE owner=? AND transcript_seq>?
            )
            SELECT meetings.*, events.seq, events.part FROM events JOIN meetings USING(meeting_id)
            ORDER BY events.seq LIMIT ?""", (owner, after, owner, after, limit))]

    def offered(self, owner, ids):
        if not ids:
            return False
        return self.store._tx(lambda db: db.executemany(
            "UPDATE meetings SET archive_offered=1 WHERE owner=? AND meeting_id=? AND archive_offered=0",
            [(owner, mid) for mid in ids]).rowcount > 0, chat_ids=())

"""Local mail cache and append-only positions for Persona's archive."""

import json

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS mails (
        message_id TEXT PRIMARY KEY, owner TEXT NOT NULL, thread_id TEXT NOT NULL, folder TEXT NOT NULL,
        subject TEXT NOT NULL, from_name TEXT NOT NULL, from_addr TEXT NOT NULL, "to" TEXT NOT NULL,
        cc TEXT NOT NULL, reply_to TEXT NOT NULL, at REAL NOT NULL, labels TEXT NOT NULL,
        important INTEGER NOT NULL, unread INTEGER NOT NULL, mine INTEGER NOT NULL, body TEXT NOT NULL,
        attachments TEXT NOT NULL, kb_seq INTEGER NOT NULL DEFAULT 0, inbox_seen INTEGER NOT NULL DEFAULT 0,
        inbox_listed INTEGER NOT NULL DEFAULT 0,
        replied_at REAL NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS mails_at ON mails(owner, at DESC, message_id)",
    "CREATE INDEX IF NOT EXISTS mails_thread ON mails(owner, thread_id, at DESC)",
    "CREATE INDEX IF NOT EXISTS mails_kb ON mails(owner, kb_seq)",
    "CREATE INDEX IF NOT EXISTS mails_inbox ON mails(owner, at DESC) WHERE inbox_seen=1",
    """CREATE TABLE IF NOT EXISTS mail_reply_cards (
        digest BLOB PRIMARY KEY, card TEXT NOT NULL, saved_at REAL NOT NULL
    )""",
)
_JSON = ("to", "cc", "reply_to", "labels", "attachments")
_COLUMNS = ('message_id', 'thread_id', 'folder', 'subject', 'from_name', 'from_addr', 'to', 'cc',
            'reply_to', 'at', 'labels', 'important', 'unread', 'mine', 'body', 'attachments', 'inbox_seen', 'inbox_listed')
_BRIEF = "message_id, thread_id, subject, from_name, from_addr, at, unread, important"
_SEQ_KEY = "mail_archive_seq"
_CARD_TTL = 7 * 86400
_CARD_MOST = 256


def _row(raw):
    result = dict(raw)
    for key in _JSON:
        if key in result:
            result[key] = json.loads(result[key])
    return result


def _marks(values):
    return ",".join("?" for _ in values)


class MailStore:
    def __init__(self, store, now):
        self.store = store

        def setup(db):
            for sql in _SCHEMA:
                db.execute(sql)
            self._prune_reply_cards(db, now)

        store._tx(setup, chat_ids=())

    def settings(self, owner):
        return json.loads(self.store.meta_get("mail:" + owner, "{}"))

    @staticmethod
    def _prune_reply_cards(db, now):
        db.execute("DELETE FROM mail_reply_cards WHERE saved_at<=?", (now - _CARD_TTL,))

    def remember_reply_card(self, digest, card, now):
        serialized = json.dumps(card, ensure_ascii=False)

        def write(db):
            self._prune_reply_cards(db, now)
            old = db.execute("SELECT card FROM mail_reply_cards WHERE digest=?", (digest,)).fetchone()
            if old is not None and old[0] != serialized:
                return False
            db.execute("INSERT OR REPLACE INTO mail_reply_cards(digest, card, saved_at) VALUES (?,?,?)",
                       (digest, serialized, now))
            db.execute("DELETE FROM mail_reply_cards WHERE digest IN ("
                       "SELECT digest FROM mail_reply_cards ORDER BY saved_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
                       (_CARD_MOST,))
            return True

        return self.store._tx(write, chat_ids=())

    def reply_card(self, digest, now):
        value = self.store._one("SELECT card FROM mail_reply_cards WHERE digest=? AND saved_at>?",
                                (digest, now - _CARD_TTL))
        return json.loads(value[0]) if value is not None else None

    def known(self, owner, ids):
        if not ids:
            return {}
        return {r["message_id"]: _row(r) for r in self.store._all(
            "SELECT message_id, folder, labels, \"to\", from_addr, inbox_seen FROM mails "
            "WHERE owner=? AND message_id IN (%s)" % _marks(ids), (owner, *ids))}

    def save(self, owner, settings, details, updates, unread, inbox, sent, *, now):
        """Commit successful details and the complete unread snapshot together."""
        def write(db):
            self._prune_reply_cards(db, now)
            current = db.execute("SELECT value FROM meta WHERE key='lark_cli_open_id'").fetchone()
            if current is None or current[0] != owner:
                return False, False
            before = db.total_changes
            for column, ids in (("unread", unread), ("inbox_listed", inbox)):
                sql = "UPDATE mails SET " + column + "=0 WHERE owner=? AND " + column + "=1"
                if ids:
                    sql += " AND message_id NOT IN (%s)" % _marks(ids)
                db.execute(sql, (owner, *ids))
            quoted = ", ".join('"%s"' % column for column in _COLUMNS)
            for item in details:
                # A shared message ID must be fetched afresh before replacing the previous owner's cached copy.
                db.execute("DELETE FROM mails WHERE message_id=? AND owner!=?", (item["message_id"], owner))
                vals = [json.dumps(item[key], ensure_ascii=False) if key in _JSON else item[key] for key in _COLUMNS]
                db.execute("INSERT INTO mails (owner, " + quoted + ") VALUES (?," + _marks(vals) + ") "
                           "ON CONFLICT(message_id) DO NOTHING", (owner, *vals))
            for mid, folder, labels, unread_flag, inbox_seen in updates:
                values = (folder, json.dumps(labels, ensure_ascii=False), "IMPORTANT" in labels,
                          unread_flag, folder == "SENT", inbox_seen, mid in inbox)
                db.execute(
                    "UPDATE mails SET folder=?, labels=?, important=?, unread=?, mine=?, inbox_seen=?, inbox_listed=? "
                    "WHERE owner=? AND message_id=? "
                    "AND (folder,labels,important,unread,mine,inbox_seen,inbox_listed)!=(?,?,?,?,?,?,?)",
                    (*values, owner, mid, *values))
            db.executemany("UPDATE mails SET replied_at=? WHERE owner=? AND thread_id=? AND inbox_seen=1 "
                           "AND at<? AND replied_at<?", [(at, owner, thread, at, at) for thread, at in sent.items()])
            eligible = db.execute(
                "SELECT message_id FROM mails WHERE owner=? AND kb_seq=0 AND (mine=1 OR important=1) "
                "ORDER BY at, message_id", (owner,)).fetchall()
            if eligible:
                saved = db.execute("SELECT value FROM meta WHERE key=?", (_SEQ_KEY,)).fetchone()
                seq = int(saved[0]) if saved else 0
                db.executemany("UPDATE mails SET kb_seq=? WHERE message_id=?",
                               [(seq + i, r[0]) for i, r in enumerate(eligible, 1)])
                db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (_SEQ_KEY, seq + len(eligible)))
            changed = db.total_changes != before
            saved = json.dumps(settings, ensure_ascii=False)
            db.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                       "WHERE value!=excluded.value", ("mail:" + owner, saved))
            return changed or db.total_changes != before, bool(eligible)
        return self.store._tx(write, chat_ids=())

    def recent(self, owner, since, now, limit, *, inbox=False, unread_only=False, query=""):
        clauses = ["owner=?", "at BETWEEN ? AND ?"]
        args = [owner, since, now]
        if inbox:
            clauses.append("folder='INBOX' AND important=1 AND inbox_listed=1")
        if unread_only:
            clauses.append("unread=1")
        if query:
            clauses.append("instr(lower(subject || ' ' || from_name || ' ' || from_addr || ' ' || body), lower(?))>0")
            args.append(query)
        return [dict(r) for r in self.store._all(
            "SELECT " + _BRIEF + " FROM mails WHERE " + " AND ".join(clauses) +
            " ORDER BY at DESC, message_id LIMIT ?", (*args, limit))]

    def get(self, owner, mid):
        value = self.store._one("SELECT * FROM mails WHERE owner=? AND message_id=?", (owner, mid))
        return _row(value) if value else None

    def thread(self, owner, thread, mid):
        return [dict(r) for r in self.store._all(
            "SELECT " + _BRIEF + ", substr(body,1,500) AS preview, mine FROM mails "
            "WHERE owner=? AND thread_id=? AND message_id!=? ORDER BY at DESC, message_id", (owner, thread, mid))]

    def inbox(self, owner, since):
        return [dict(r) for r in self.store._all(
            """SELECT """ + _BRIEF + """, folder, substr(body,1,200) AS excerpt,
               (replied_at>at OR EXISTS(SELECT 1 FROM mails s WHERE s.owner=m.owner AND s.thread_id=m.thread_id
                AND s.folder='SENT' AND s.at>m.at)) AS replied
               FROM mails m WHERE owner=? AND inbox_seen=1 AND (at>=? OR unread=1)
               ORDER BY at DESC, message_id""", (owner, since))]

    def high_water(self):
        return int(self.store.meta_get(_SEQ_KEY, "0"))

    def archive(self, owner, after, limit):
        return [_row(r) for r in self.store._all(
            """SELECT m.*, (SELECT max(t.at) FROM mails t WHERE t.owner=m.owner AND t.thread_id=m.thread_id
                            AND t.kb_seq>0 AND (t.important=1 OR t.mine=1)) AS updated_at
               FROM mails m WHERE owner=? AND kb_seq>? ORDER BY kb_seq LIMIT ?""", (owner, after, limit))]

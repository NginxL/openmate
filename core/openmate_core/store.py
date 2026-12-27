"""The extension's own store: one SQLite file (mode 0600) in its data directory.

What it keeps: chats, messages (each once per chat by id; seq is the archive cursor), a name cache, the send journal
(each write's key once: sending → done | uncertain) and the /agent run journal. Every write is one transaction, so a
crash leaves either the old or the new row, never half of one.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None

from .backend import BackendError, Chat, Message

SCHEMA_VERSION = 2  # 2: messages.blocked
REACTION_UPDATES_MOST = 20000  # reaction_updates rows kept (the archive reads them soon after they come)

SNAPSHOT_MAX_BYTES = 1024 * 1024

_DAY = 24 * 3600
RETAIN_PER_CHAT = 300
SENDS_KEEP = 30 * _DAY  # a send journal entry is kept this long after its last change (sends_prune)
ANSWER_KEEP = 7 * _DAY  # who answers an automatic reply's request (answer_take): kept this long
GRACE_RECEIVED = _DAY
ARCHIVE_STALE_DAYS = 7
BATCH = 5000
_ARCHIVE_ACK = "message_archive_ack"
_ARCHIVE_REPLAY = "message_archive_replay"
_ARCHIVE_ACK_AT = "message_archive_ack_at"
_LEGACY_ARCHIVE_READ = "archive_read"
_RETENTION_STARTED_AT = "message_retention_started_at"
_PRUNED_POSITION = "message_pruned_position:"
_PRUNED_UNTIL = "message_pruned_until:"  # when the newest of them was said
_PRUNED_SAID = "message_pruned_said:"  # (versions before that one: only of those without a place in the chat)

_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS snapshots (key TEXT PRIMARY KEY, at REAL NOT NULL, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS catchup_progress (chat_id TEXT PRIMARY KEY, before_at REAL, since REAL, rounds INTEGER)",
    # the one answer an automatic reply's request may get (answer_take): who holds it
    "CREATE TABLE IF NOT EXISTS auto_answers (chat_id TEXT NOT NULL, request_id TEXT NOT NULL, holder TEXT NOT NULL, "
    "updated REAL NOT NULL, PRIMARY KEY (chat_id, request_id))",
    """CREATE TABLE IF NOT EXISTS chats (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT 'group',
        name TEXT NOT NULL DEFAULT '',
        peer_id TEXT NOT NULL DEFAULT '',
        topic INTEGER NOT NULL DEFAULT 0,
        members INTEGER NOT NULL DEFAULT 0,
        muted INTEGER NOT NULL DEFAULT 0,
        last_at REAL NOT NULL DEFAULT 0,
        updated REAL NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS messages (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        id TEXT NOT NULL,
        position INTEGER NOT NULL,
        sender_id TEXT NOT NULL DEFAULT '',
        sender_name TEXT NOT NULL DEFAULT '',
        mine INTEGER NOT NULL DEFAULT 0,
        type TEXT NOT NULL DEFAULT 'TEXT',
        text TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL DEFAULT 0,
        root_id TEXT NOT NULL DEFAULT '',
        thread_id TEXT NOT NULL DEFAULT '',
        parent_id TEXT NOT NULL DEFAULT '',
        at_me INTEGER NOT NULL DEFAULT 0,
        at_all INTEGER NOT NULL DEFAULT 0,
        media TEXT NOT NULL DEFAULT '[]',
        from_history INTEGER NOT NULL DEFAULT 0,
        received REAL NOT NULL DEFAULT 0,
        blocked INTEGER NOT NULL DEFAULT 0,
        UNIQUE (chat_id, id))""",
    "CREATE INDEX IF NOT EXISTS messages_chat_position ON messages (chat_id, position)",
    "CREATE INDEX IF NOT EXISTS messages_chat_root_pos ON messages (chat_id, root_id, position, seq)",
    "CREATE INDEX IF NOT EXISTS messages_id ON messages (id)",
    "CREATE INDEX IF NOT EXISTS messages_thread ON messages (thread_id) WHERE thread_id != ''",
    "CREATE INDEX IF NOT EXISTS messages_placeless ON messages (chat_id, at, seq) WHERE position <= 0",
    # the account's own lines and the @me it got, per chat: 需要我 finds the last of each without a scan
    "CREATE INDEX IF NOT EXISTS messages_chat_mine ON messages (chat_id, position, seq) WHERE mine = 1",
    "CREATE INDEX IF NOT EXISTS messages_chat_at_me ON messages (chat_id, position, seq) WHERE at_me = 1 AND mine = 0",
    # the groups the account wrote in (自动代答's list), and how many messages came today (the 今天 counts)
    "CREATE INDEX IF NOT EXISTS messages_spoke ON messages (chat_id, at) WHERE mine = 1 AND type != 'SYSTEM'",
    "CREATE INDEX IF NOT EXISTS messages_others_at ON messages (at, chat_id) WHERE mine = 0 AND type != 'SYSTEM'",
    "CREATE INDEX IF NOT EXISTS messages_blank ON messages (at, chat_id) WHERE text = ''",
    # history pages (history_rows) walk a chat by when its lines were said, a missing time as when one came in
    "CREATE INDEX IF NOT EXISTS messages_chat_when ON messages (chat_id, (CASE WHEN at > 0 THEN at ELSE received END), seq)",
    """CREATE TABLE IF NOT EXISTS names (
        user_id TEXT NOT NULL,
        chat_id TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL,
        updated REAL NOT NULL,
        PRIMARY KEY (user_id, chat_id))""",
    """CREATE TABLE IF NOT EXISTS sends (
        key TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        state TEXT NOT NULL,
        result TEXT NOT NULL DEFAULT '{}',
        created REAL NOT NULL,
        updated REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        thread_key TEXT NOT NULL,
        state TEXT NOT NULL,
        created REAL NOT NULL,
        updated REAL NOT NULL,
        data TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX IF NOT EXISTS runs_thread ON runs (chat_id, thread_key)",
    "CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, at REAL NOT NULL)",
    # who is a program: kind "bot" (bots and AI assistants) or "user", as the service told it (Backend.people_kinds)
    "CREATE TABLE IF NOT EXISTS people (id TEXT PRIMARY KEY, kind TEXT NOT NULL, checked REAL NOT NULL)",
    # what the user marked 处理完: hidden while it is still the same (version: its last message, its update time)
    "CREATE TABLE IF NOT EXISTS dismissed (key TEXT PRIMARY KEY, version TEXT NOT NULL, at REAL NOT NULL)",
    # groups the user marked for 自动代答: an @me there is answered by the Agent as the user, with no confirmation
    "CREATE TABLE IF NOT EXISTS autoreply (chat_id TEXT PRIMARY KEY, at REAL NOT NULL)",
    # groups the account left or deleted (Backend.on_chat_gone): out of every list until a newer message brings one back
    "CREATE TABLE IF NOT EXISTS gone (chat_id TEXT PRIMARY KEY, at REAL NOT NULL)",
    # a chat's picture (Chat.avatar: "" when the service said it has none) and when the service was last asked; a
    # table of its own, so an older version opening the store (a rollback) finds every table as it knew it
    "CREATE TABLE IF NOT EXISTS avatars (chat_id TEXT PRIMARY KEY, value TEXT NOT NULL, checked REAL NOT NULL)",
    # whether the account muted a group in the service's own client (Backend.chat_mute): state "muted", "normal" or
    # "unknown" (asked, and the service did not say), and when it was last asked; a table of its own, like avatars
    # (owner: the account it was asked for; an older version's account switch does not empty this table, so a row of
    # another account's is never read)
    # a message as safe Markdown for the thread page (Message.markdown), only one with formatting: a table of its own
    "CREATE TABLE IF NOT EXISTS markdown (chat_id TEXT NOT NULL, id TEXT NOT NULL, text TEXT NOT NULL, "
    "PRIMARY KEY (chat_id, id))",
    # the account's own reactions on messages that need the user, as the done check last read them (owner_response)
    "CREATE TABLE IF NOT EXISTS owner_reactions (chat_id TEXT NOT NULL, id TEXT NOT NULL, type TEXT NOT NULL, "
    "PRIMARY KEY (chat_id, id))",
    # messages the service says the account has read (inbox_read_reply: Backend.my_reads), those of the Inbox's items
    # that the user spoke after in the same chat; read stays read, so only those found read are kept
    "CREATE TABLE IF NOT EXISTS owner_reads (chat_id TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY (chat_id, id))",
    # a message's reactions each time they were read changed ([{key, count, mine}] as JSON), for archive.changes
    # (Platform.archive_reactions): its "reactions" feed hands the rows after its checkpoint (seq); AUTOINCREMENT, so a
    # wipe never brings a seq back and the hub's cursor stays good
    "CREATE TABLE IF NOT EXISTS reaction_updates (seq INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, "
    "id TEXT NOT NULL, reactions TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS reaction_updates_message ON reaction_updates (chat_id, id, seq)",
    "CREATE TABLE IF NOT EXISTS mutes (chat_id TEXT PRIMARY KEY, state TEXT NOT NULL, checked REAL NOT NULL, "
    "owner TEXT NOT NULL DEFAULT '')",
    # where the account stands in a chat in the service's own client (Backend.read_states): the main stream read up
    # to read_position, the newest position the service said (last_position), 完成 since done_at (0: not), when it
    # was last told; per account like mutes (a version before this one's account switch does not empty it)
    "CREATE TABLE IF NOT EXISTS read_states (chat_id TEXT PRIMARY KEY, read_position INTEGER NOT NULL DEFAULT 0, "
    "last_position INTEGER NOT NULL DEFAULT 0, done_at REAL NOT NULL DEFAULT 0, checked REAL NOT NULL, "
    "owner TEXT NOT NULL DEFAULT '')",
    # one row per automatic reply started (自动代答, 文档代答): the hourly and daily most count these, not the pruned runs
    "CREATE TABLE IF NOT EXISTS guest_quota (chat_id TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS guest_quota_chat ON guest_quota (chat_id, kind, at)",
    # Persona's 渠道 (channel.py). The user's lines for Persona ("in"), handed over in order from this table (state
    # pending → handed / failed / dropped / expired): the account they were heard for and where each was asked (the
    # answer goes back there); what the channel sent ("out"); and what else this program sent as the user ("echo")
    """CREATE TABLE IF NOT EXISTS channel_msgs (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        id TEXT NOT NULL,
        dir TEXT NOT NULL,
        owner TEXT NOT NULL DEFAULT '',
        placement TEXT NOT NULL DEFAULT '',
        root_id TEXT NOT NULL DEFAULT '',
        ref TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL DEFAULT '',
        quote TEXT NOT NULL DEFAULT '',
        parent TEXT NOT NULL DEFAULT '',
        unsupported TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL,
        UNIQUE (chat_id, id))""",
    # the questions Persona put in the channel chat (one row per piece sent for one: its ref), followed till they
    # ended: seen waiting at the hub (and its session, to read how it ended), the line of the user's that may have
    # answered it here (here: the line's id; it counts once that line was handed over), and how it ended
    """CREATE TABLE IF NOT EXISTS channel_asks (
        ix TEXT NOT NULL,
        ref TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL,
        raised TEXT NOT NULL DEFAULT '',
        seen INTEGER NOT NULL DEFAULT 0,
        machine_id TEXT NOT NULL DEFAULT '',
        session_id TEXT NOT NULL DEFAULT '',
        here TEXT NOT NULL DEFAULT '',
        tries INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'open',
        ended REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (ix, ref))""",
    # the account a channel.send ref was first tried under: a later try of it under another account sends nothing (kept
    # through restarts and account switches, so it is not in the wipe)
    "CREATE TABLE IF NOT EXISTS channel_refs (key TEXT PRIMARY KEY, owner TEXT NOT NULL, at REAL NOT NULL)",
    # a chat's id on the service's open platform (Chat.open_id, Feishu's "oc_…"), as the service said it: how Persona's
    # outbound sends (outbound.py) name a chat. A table of its own (an older version opening the store ignores it);
    # only a backend whose chats say one writes it
    "CREATE TABLE IF NOT EXISTS open_ids (open_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS open_ids_chat ON open_ids (chat_id)",
    """CREATE TABLE IF NOT EXISTS agent_bindings (
        chat_id TEXT PRIMARY KEY, owner TEXT NOT NULL, id TEXT NOT NULL,
        machine_id TEXT NOT NULL, session_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('agent', 'assistant')), title TEXT NOT NULL,
        reply_mode TEXT NOT NULL DEFAULT 'explicit', context_mode TEXT NOT NULL DEFAULT 'since_last',
        last_at REAL NOT NULL DEFAULT 0, last_seq INTEGER NOT NULL DEFAULT 0,
        limit_notice INTEGER NOT NULL DEFAULT 0)""",
    # Phase 2A safety tables (independent tables so older versions can still open the store cleanly)
    """CREATE TABLE IF NOT EXISTS account_locks (
        backend_id TEXT PRIMARY KEY,
        core_account_id TEXT NOT NULL,
        hub_slot TEXT NOT NULL DEFAULT '',
        remote_user_id TEXT NOT NULL,
        remote_tenant_id TEXT NOT NULL DEFAULT '',
        remote_account_id TEXT NOT NULL DEFAULT '',
        session_fingerprint TEXT NOT NULL DEFAULT '',
        strict_no_wipe INTEGER NOT NULL DEFAULT 1,
        locked_at REAL NOT NULL,
        verified_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS backend_sync_state (
        backend_id TEXT NOT NULL,
        account_id TEXT NOT NULL,
        scope_type TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        watermark_pos INTEGER NOT NULL DEFAULT 0,
        watermark_at REAL NOT NULL DEFAULT 0,
        cursor_json TEXT NOT NULL DEFAULT '{}',
        updated REAL NOT NULL,
        PRIMARY KEY (backend_id, account_id, scope_type, scope_id))""",
    """CREATE TABLE IF NOT EXISTS message_origins (
        account_id TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        first_origin TEXT NOT NULL,
        security_state TEXT NOT NULL DEFAULT 'normal',
        client_id TEXT NOT NULL DEFAULT '',
        first_seen_at REAL NOT NULL,
        recalled_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (account_id, chat_id, message_id))""",
    """CREATE TABLE IF NOT EXISTS message_handled (
        account_id TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        purpose TEXT NOT NULL,
        outcome TEXT NOT NULL,
        handled_at REAL NOT NULL,
        PRIMARY KEY (account_id, chat_id, message_id, purpose))""",
    """CREATE TABLE IF NOT EXISTS message_tombstones (
        account_id TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        marked_at REAL NOT NULL,
        notice TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (account_id, chat_id, message_id))""",
    """CREATE TABLE IF NOT EXISTS search_cursors (
        handle TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        backend_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        scope_hash TEXT NOT NULL,
        raw_cursor TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS search_cursors_exp ON search_cursors (expires_at)",
    # Phase 2B unified per-part persistent write journal and signed confirmation scopes
    """CREATE TABLE IF NOT EXISTS write_journal (
        op_key TEXT NOT NULL,
        part_index INTEGER NOT NULL DEFAULT 0,
        account_id TEXT NOT NULL DEFAULT '',
        tenant_id TEXT NOT NULL DEFAULT '',
        backend_id TEXT NOT NULL DEFAULT '',
        backend_gen INTEGER NOT NULL DEFAULT 0,
        op_kind TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        chat_id TEXT NOT NULL DEFAULT '',
        target_id TEXT NOT NULL DEFAULT '',
        client_id TEXT NOT NULL,
        request_digest TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL,
        result_message_id TEXT NOT NULL DEFAULT '',
        http_status INTEGER NOT NULL DEFAULT 0,
        error_code TEXT NOT NULL DEFAULT '',
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (op_key, part_index))""",
    "CREATE INDEX IF NOT EXISTS write_journal_client ON write_journal (account_id, client_id)",
    "CREATE INDEX IF NOT EXISTS write_journal_mid ON write_journal (account_id, result_message_id) WHERE result_message_id != ''",
    "CREATE INDEX IF NOT EXISTS write_journal_uncertain ON write_journal (account_id, chat_id, state) WHERE state = 'uncertain'",
    """CREATE TABLE IF NOT EXISTS confirm_scopes (
        card_key TEXT PRIMARY KEY,
        tool_name TEXT NOT NULL,
        args_digest TEXT NOT NULL,
        account_id TEXT NOT NULL DEFAULT '',
        tenant_id TEXT NOT NULL DEFAULT '',
        account_slot TEXT NOT NULL DEFAULT '',
        backend_id TEXT NOT NULL DEFAULT '',
        backend_gen INTEGER NOT NULL DEFAULT 0,
        policy_mode TEXT NOT NULL DEFAULT '',
        expires_at REAL NOT NULL,
        created_at REAL NOT NULL,
        consumed_by TEXT NOT NULL DEFAULT '',
        consumed_at REAL NOT NULL DEFAULT 0,
        host_card_id TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS confirm_scopes_lookup ON confirm_scopes (tool_name, args_digest, expires_at)",
]

_WRITE_JOURNAL_NS = uuid.uuid5(uuid.NAMESPACE_URL, "https://openmate.local/write-journal/v1")
WRITE_JOURNAL_STATES = frozenset(("pending", "uncertain", "confirmed", "failed_definite", "rejected"))
_WRITE_JOURNAL_FINAL_LOCK = frozenset(("uncertain", "confirmed"))


_CROSS_DB_GUARD_MU = threading.Lock()
_CROSS_DB_DIR_LOCKS: Dict[str, threading.RLock] = {}
_CROSS_DB_TLS = threading.local()
_ACCOUNT_LOCK_FILENAME = ".openmate-account-lock.lck"


def _norm_lock_dir(data_dir: str) -> str:
    raw = str(data_dir or "").strip()
    if not raw or raw == ":memory:":
        return ""
    try:
        return os.path.realpath(os.path.abspath(raw))
    except OSError:
        return os.path.abspath(raw)


@contextlib.contextmanager
def cross_db_lock(data_dir: str):
    """Serialize cross-DB account-lock creation (openmate.db) and account wipe (wechat.db) until commit.

    Uses a per-directory reentrant thread lock paired with a POSIX advisory file lock (fcntl.flock) on a 0600
    lock file inside data_dir so independent threads AND separate processes strictly follow the same lock order.
    """
    key = _norm_lock_dir(data_dir)
    if not key:
        yield
        return
    with _CROSS_DB_GUARD_MU:
        tlock = _CROSS_DB_DIR_LOCKS.get(key)
        if tlock is None:
            tlock = threading.RLock()
            _CROSS_DB_DIR_LOCKS[key] = tlock
    depths = getattr(_CROSS_DB_TLS, "depths", None)
    if depths is None:
        depths = {}
        _CROSS_DB_TLS.depths = depths
    tlock.acquire()
    depth = int(depths.get(key, 0))
    depths[key] = depth + 1
    fd: Optional[int] = None
    try:
        if depth == 0 and _fcntl is not None and os.path.isdir(key):
            lock_path = os.path.join(key, _ACCOUNT_LOCK_FILENAME)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            _fcntl.flock(fd, _fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            try:
                if _fcntl is not None:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if depth <= 0:
            depths.pop(key, None)
        else:
            depths[key] = depth
        tlock.release()


def _is_synthetic_message_id(mid: str) -> bool:
    """True for local placeholders or synthetic IDs that must NEVER be accepted as proof of remote delivery."""
    s = str(mid or "").strip()
    return (not s) or s.startswith(("local:", "hub-", "tmp:", "pending:"))


def deterministic_client_id(account_id: str, op_key: str, part_index: int = 0) -> str:
    """Deterministic UUIDv5 per (account_id, op_key, part_index); never regenerated randomly across retries."""
    seed = "%s:%s:%d" % (str(account_id or ""), str(op_key or ""), int(part_index))
    return str(uuid.uuid5(_WRITE_JOURNAL_NS, seed))

_TOMBSTONE_STATES = frozenset((
    "recalled",
    "recalled_retained",
    "deleted",
    "dlp_blocked",
    "decrypt_failed",
    "ephemeral",
    "restricted",
))
_VALID_ORIGINS = frozenset((
    "live_new",
    "history_backfill",
    "history_catchup",
    "edit_update",
    "agent_echo",
    "messaging_manual",
    "local_placeholder",
    "sync_copy",
    "unconfirmed",
))
_RECALL_NOTICE_TEXT = "[这条消息已撤回]"
_DELETE_NOTICE_TEXT = "[这条消息已删除]"
_RESTRICTED_NOTICE_TEXT = "[受限消息，内容不可查看]"

# those outside threads, found by position without passing over the replies between them
_HEADS = "INDEXED BY messages_chat_root_pos WHERE root_id = '' AND "
_MESSAGE_COLUMNS = (
    "seq, chat_id, id, position, sender_id, sender_name, mine, type, text, at, root_id, thread_id, parent_id, "
    "at_me, at_all, media, from_history, received, blocked"
)

# What archive.changes hands over (views.is_system / views.has_content) as SQL: not a system line, and some text that
# is not only blanks, or some media.
_ARCHIVABLE = ("type != 'SYSTEM' AND (trim(text, ' ' || char(9, 10, 11, 12, 13, 160, 12288)) != '' "
               "OR media NOT IN ('', '[]'))")  # wider than views.has_content (other blanks): the caller checks again
_REPLIES_PLACED = "replies_placed"  # meta: the replies stored without a place were given one (_place_replies)
_WHEN = "(CASE WHEN at > 0 THEN at ELSE received END)"  # as in the messages_chat_when index, word for word


def _is_reply(m: Message) -> bool:
    """A thread's reply (never the thread's own first message, which some services give its own id as its root)."""
    return bool(m.root_id) and m.root_id != m.id


def normalized_body_hash(text: str) -> str:
    """Deterministic SHA-256 over whitespace-normalized message body text for client_id-less echo fallback."""
    norm = " ".join(str(text or "").split())
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def history_sql(chat_id: str, older_than: Optional[tuple], newer_than: Optional[tuple], inclusive: bool, limit: int):
    """Store.history_rows' query. The bound is a range on the time plus a tie on seq: SQLite then seeks the
    messages_chat_when index to it (a row value would only filter)."""
    cond, args = "chat_id = ?", [chat_id]
    if newer_than is not None:
        when, seq = float(newer_than[0]), int(newer_than[1])
        cond += " AND %s >= ? AND (%s > ? OR seq > ?)" % (_WHEN, _WHEN)
        args += [when, when, seq]
        order = _WHEN + ", seq"
    else:
        if older_than is not None:
            when, seq = float(older_than[0]), int(older_than[1])
            cond += " AND %s <= ? AND (%s < ? OR seq %s ?)" % (_WHEN, _WHEN, "<=" if inclusive else "<")
            args += [when, when, seq]
        order = _WHEN + " DESC, seq DESC"
    sql = ("SELECT " + _MESSAGE_COLUMNS + ", " + _WHEN + " AS _when FROM messages WHERE " + cond + " AND " + _ARCHIVABLE +
           " ORDER BY " + order + " LIMIT ?")
    return sql, args + [int(limit)]


_INSERT_COLUMNS = ("chat_id, id, position, sender_id, sender_name, mine, type, text, at, root_id, thread_id, parent_id, "
                   "at_me, at_all, media, from_history, received, blocked")


def media_json(m: Message) -> str:
    return json.dumps([x.to_dict() for x in (m.media or [])], ensure_ascii=False)


def _message_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("mine", "at_me", "at_all", "from_history", "blocked"):
        d[k] = bool(d[k])
    media = d["media"]
    try:
        d["media"] = json.loads(media) if media and media != "[]" else []
    except ValueError:
        d["media"] = []
    return d


def _live_row(r: sqlite3.Row, m: Message) -> dict:
    """A stored row as add_messages answers it: with the placement and same_as the backend read (not columns). A
    placement comes with the thread it was read with, which wins over a row an older reading stored (and its quote,
    when the live reading names one)."""
    d = _message_row(r)
    if m.placement:
        d.update(placement=m.placement, root_id=m.root_id or "", thread_id=m.thread_id or "")
        if m.parent_id:
            d["parent_id"] = m.parent_id
    if m.same_as:
        d["same_as"] = m.same_as
    # this reading's own: whether it @-mentions the user (the stored at_me keeps any reading's), whether it is of an
    # edit, and its text after the leading @s as the backend cut it
    d["live_at_me"] = bool(m.at_me)
    # …and what this reading itself says (the stored row keeps an earlier reading's @ and words: an edit that took the
    # @ away, or a body this reading could not decode, never has 自动代答 answer what it said before)
    d["live_text"] = m.text or ""
    d["live_media"] = bool(m.media)
    d["live_blocked"] = bool(m.blocked)
    d["live_unreadable"] = bool(getattr(m, "unreadable", False))
    if m.mention_ids:
        d["mention_ids"] = m.mention_ids
    d["edited"] = m.edited  # True, False, or None (the backend could not tell)
    if m.text_after_mentions is not None:
        d["text_after_mentions"] = m.text_after_mentions
    if m.quote_part:
        d["quote_part"] = m.quote_part
    if m.title:
        d["post_title"] = m.title
    if getattr(m, "starts_quoted", False):
        d["starts_quoted"] = True
    if getattr(m, "starts_code", False):
        d["starts_code"] = True
    if getattr(m, "has_code", False):
        d["has_code"] = True
    return d


def _chat_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["topic"] = bool(d["topic"])
    d["muted"] = bool(d["muted"])
    return d


class Store:
    """A serialized writer and a separate read-only WAL connection."""


    def __init__(self, path: str, legacy_blocked_texts: Iterable[str] = ()):
        """legacy_blocked_texts: see Platform.legacy_blocked_texts (a store made before messages.blocked)."""
        self.path = path
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        # Create the file 0600 before SQLite opens it: its journal files take the database file's mode.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        self._lock = threading.RLock()
        self._read_lock = threading.Lock()
        self._chat_lock = threading.Lock()  # version publication only, never held while running SQL
        self._chat_generation = 0
        self._chat_versions: Dict[str, int] = {}
        self.changes = 0
        self._retention_checkpoint = False
        self.snapshot_scope = (0, "")
        # the /agent runs an account switch wiped (ids are never reused): a thread of the account before that still
        # holds one never writes it back into the next account's store (run_put)
        self._wiped_runs: set = set()
        self._pruned_runs: Dict[str, float] = {}  # run id → when the prune took it out (the last day's)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._migrate([str(t) for t in legacy_blocked_texts if t])
            for stmt in _SCHEMA:
                self._db.execute(stmt)
            self._db.execute("DELETE FROM agent_bindings WHERE chat_id IN (SELECT chat_id FROM gone)")
            if "owner" not in {r[1] for r in self._db.execute("PRAGMA table_info(mutes)").fetchall()}:
                self._db.execute("ALTER TABLE mutes ADD COLUMN owner TEXT NOT NULL DEFAULT ''")  # (made without it)
            cs_cols = {r[1] for r in self._db.execute("PRAGMA table_info(confirm_scopes)").fetchall()}
            if cs_cols and "consumed_by" not in cs_cols:
                self._db.execute("ALTER TABLE confirm_scopes ADD COLUMN consumed_by TEXT NOT NULL DEFAULT ''")
            if cs_cols and "consumed_at" not in cs_cols:
                self._db.execute("ALTER TABLE confirm_scopes ADD COLUMN consumed_at REAL NOT NULL DEFAULT 0")
            if cs_cols and "account_slot" not in cs_cols:
                self._db.execute("ALTER TABLE confirm_scopes ADD COLUMN account_slot TEXT NOT NULL DEFAULT ''")
            if cs_cols and "host_card_id" not in cs_cols:
                self._db.execute("ALTER TABLE confirm_scopes ADD COLUMN host_card_id TEXT NOT NULL DEFAULT ''")
            mt_cols = {r[1] for r in self._db.execute("PRAGMA table_info(message_tombstones)").fetchall()}
            if mt_cols and "notice" not in mt_cols:
                self._db.execute("ALTER TABLE message_tombstones ADD COLUMN notice TEXT NOT NULL DEFAULT ''")
            msg_cols = {r[1] for r in self._db.execute("PRAGMA table_info(messages)").fetchall()}
            if msg_cols and "row_version" not in msg_cols:
                self._db.execute("ALTER TABLE messages ADD COLUMN row_version INTEGER NOT NULL DEFAULT 1")
            if msg_cols and "projection_version" not in msg_cols:
                self._db.execute("ALTER TABLE messages ADD COLUMN projection_version INTEGER NOT NULL DEFAULT 0")
            if self._db.execute("PRAGMA user_version").fetchone()[0] == 0:
                # a new store; an older one's version is _migrate's to set (with what it marks), never set over here
                self._db.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
            self._place_replies()

        self._reader = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True,
                                       check_same_thread=False, isolation_level=None, timeout=30)
        self._reader.row_factory = sqlite3.Row
        self.snapshot_scope = (0, self.meta_get("account_id"))

    def _migrate(self, legacy_blocked_texts: List[str]) -> None:
        """An older store's messages table gains the columns of this version, in one transaction. A version before
        this one sets user_version 1 again when it opens the store (a rollback): what it stored meanwhile carries no
        blocked mark, so the old texts mark it at the next upgrade."""
        # The longer index starts with the same (chat_id, root_id) columns.
        self._db.execute("DROP INDEX IF EXISTS messages_chat_root")

        def columns(db) -> set:
            return {r[1] for r in db.execute("PRAGMA table_info(messages)").fetchall()}

        def pending(db) -> bool:
            cols = columns(db)  # none: a new store, made with every column below
            return bool(cols) and ("blocked" not in cols or db.execute("PRAGMA user_version").fetchone()[0] < 2)

        if not pending(self._db):
            return

        def run(db):
            if not pending(db):
                return  # another connection to the file migrated it meanwhile
            if "blocked" not in columns(db):
                db.execute("ALTER TABLE messages ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0")
            db.execute("PRAGMA user_version=2")  # with the marks, in this transaction
            if legacy_blocked_texts:
                # what told a blocked message then: its text was the backend's note (once: later rows say themselves)
                db.execute("UPDATE messages SET blocked = 1 WHERE text IN (%s)" % ",".join("?" * len(legacy_blocked_texts)),
                           legacy_blocked_texts)

        self._tx(run)

    def _place_replies(self) -> None:
        """The threads' replies stored without a place in their chat (a version before this one kept the pushed ones as
        the service gave them, below zero) get the one add_messages gives a new one, once."""
        if self._db.execute("SELECT 1 FROM meta WHERE key = ?", (_REPLIES_PLACED,)).fetchone():
            return

        def run(db):
            rows = db.execute("SELECT seq, chat_id, at, received FROM messages WHERE position <= 0 "
                              "AND root_id != '' AND root_id != id").fetchall()
            for r in rows:
                at = float(r["at"] or 0) or float(r["received"] or 0)
                place = self._thread_history_position(db, Message(id="", chat_id=r["chat_id"], position=0, at=at),
                                                      first=False)
                if place > 0:
                    db.execute("UPDATE messages SET position = ? WHERE seq = ?", (place, r["seq"]))
            db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')", (_REPLIES_PLACED,))

        self._tx(run, count=False)  # (nothing has read the store yet)

    def close(self) -> None:
        with self._lock, self._read_lock:
            try:
                self._reader.close()
                self._db.close()
            except sqlite3.Error:
                pass

    # ---- small helpers ----

    def _tx(self, fn, *, count: bool = True, chat_ids: Optional[Iterable[str]] = None):
        """fn(db) in one write transaction. Whatever fails (fn, or the COMMIT itself: SQLITE_BUSY), the transaction is
        rolled back before the error goes up. A commit that changes rows invalidates cached chat reads unless the
        caller opts out for bookkeeping that cannot affect those reads. chat_ids can be filled by fn: None means
        the affected chats are unknown, () means the write affects no chat or message rows."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                before = self._db.total_changes
                out = fn(self._db)
                self._db.execute("COMMIT")
                if count and self._db.total_changes != before:
                    with self._chat_lock:
                        if chat_ids is None:
                            self._invalidate_chats()
                        else:
                            for cid in chat_ids:
                                self._chat_versions[cid] = self._chat_versions.get(cid, 0) + 1
                        self.changes += 1
                return out
            except BaseException:
                if self._db.in_transaction:
                    try:
                        self._db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass  # the original error says more
                raise

    def _invalidate_chats(self) -> None:
        # Caller holds _chat_lock.
        self._chat_generation += 1
        self._chat_versions.clear()

    def chat_versions(self, chat_ids: Iterable[str]) -> Tuple[int, Dict[str, int]]:
        """The current generation and committed versions of the requested chats."""
        with self._chat_lock:
            return self._chat_generation, {cid: self._chat_versions.get(cid, 0) for cid in chat_ids}

    def _all(self, sql: str, args: Iterable = ()) -> List[sqlite3.Row]:
        with self._read_lock:
            return self._reader.execute(sql, tuple(args)).fetchall()

    def _one(self, sql: str, args: Iterable = ()) -> Optional[sqlite3.Row]:
        with self._read_lock:
            return self._reader.execute(sql, tuple(args)).fetchone()

    # ---- persisted read models ----

    def snapshot(self, key: str):
        r = self._one("SELECT at, value FROM snapshots WHERE key = ? AND length(CAST(value AS BLOB)) <= ?",
                      (key, SNAPSHOT_MAX_BYTES))
        if r is None:
            return None
        data = json.loads(r["value"])
        return (r["at"], data["snapshot"]) if data.get("owner") == self.snapshot_scope[1] else None

    def save_snapshot(self, key: str, at: float, value, scope: tuple, valid) -> None:
        encoded = json.dumps({"owner": scope[1], "snapshot": value}, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False)
        if len(encoded.encode("utf-8")) > SNAPSHOT_MAX_BYTES:
            return

        def run(db):
            if scope == self.snapshot_scope and valid():
                db.execute("INSERT INTO snapshots (key, at, value) VALUES (?, ?, ?) "
                           "ON CONFLICT(key) DO UPDATE SET at = excluded.at, value = excluded.value",
                           (key, at, encoded))

        self._tx(run, count=False)

    def drop_snapshot(self, key: str) -> None:
        self._tx(lambda db: db.execute("DELETE FROM snapshots WHERE key = ?", (key,)), count=False)

    # ---- meta ----

    def meta_get(self, key: str, default: str = "") -> str:
        r = self._one("SELECT value FROM meta WHERE key = ?", (key,))
        return r["value"] if r else default

    def meta_set(self, key: str, value: str) -> None:
        self._tx(lambda db: db.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                                       "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value)), chat_ids=())

    def meta_delete(self, key: str) -> None:
        self._tx(lambda db: db.execute("DELETE FROM meta WHERE key = ?", (key,)), chat_ids=())

    def begin_catch_up(self, at: float, last_event: float) -> None:
        """Keep the oldest outage, and freeze the boundary for chats covered on the link that just ended."""
        def run(db):
            db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('catchup_before', ?)", (str(at),))
            db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('catchup_alive', "
                       "MAX(?, COALESCE((SELECT CAST(value AS REAL) FROM meta WHERE key = 'last_live_at'), 0)))",
                       (last_event,))
            db.execute("UPDATE catchup_progress SET before_at = ? WHERE before_at IS NULL AND rounds IS NULL", (at,))

        self._tx(run, count=False)

    def catchup_progress(self) -> Dict[str, tuple]:
        """A covered chat has no rounds; a deferred chat keeps its original bounds and number of later tries."""
        return {r["chat_id"]: (r["before_at"], r["since"], r["rounds"]) for r in self._all(
            "SELECT chat_id, before_at, since, rounds FROM catchup_progress WHERE before_at IS NOT NULL OR rounds IS NOT NULL")}

    def keep_debt(self, chat_id: str, before_at: Optional[float], since: float) -> None:
        """A chat a catch-up read part way and could not owe its rest: a debt from these bounds (an older one's kept,
        the earlier of each), read again by the next catch-up from the newest."""
        def run(db):
            r = db.execute("SELECT before_at, since, rounds FROM catchup_progress WHERE chat_id = ?", (chat_id,)).fetchone()
            if r is not None and r[2] is not None:
                b = before_at if r[0] is None else (r[0] if before_at is None else min(r[0], before_at))
                db.execute("UPDATE catchup_progress SET before_at = ?, since = ? WHERE chat_id = ?",
                           (b, min(r[1] if r[1] is not None else since, since), chat_id))
            else:
                db.execute("INSERT OR REPLACE INTO catchup_progress (chat_id, before_at, since, rounds) VALUES (?, ?, ?, 0)",
                           (chat_id, before_at, since))

        self._tx(run, count=False)

    def mark_catchup_chat(self, chat_id: str) -> None:
        self._tx(lambda db: db.execute("INSERT OR REPLACE INTO catchup_progress (chat_id) VALUES (?)",
                                       (chat_id,)), count=False)

    def finish_catch_up(self, started: float, first: bool, debts: Dict[str, tuple], discarded: Iterable[str],
                        limited_feed: bool) -> None:
        """Publish the checkpoint and its remaining per-chat debts together."""
        def run(db):
            db.execute("DELETE FROM meta WHERE key IN ('catchup_before', 'catchup_alive')")
            db.execute("DELETE FROM catchup_progress WHERE rounds IS NULL")
            db.executemany("DELETE FROM catchup_progress WHERE chat_id = ?", ((cid,) for cid in discarded))
            db.executemany("INSERT OR REPLACE INTO catchup_progress (chat_id, before_at, since, rounds) VALUES (?, ?, ?, ?)",
                           ((cid, *progress) for cid, progress in debts.items()))
            values = [("caught_up_at", "%.3f" % started)]
            if first:
                values.append(("initial_history_done", "1"))
            if limited_feed:
                # The normal overlap would list the same capped prefix again on a quick reconnect.
                values.append(("catchup_list_cutoff", str(started)))
            db.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", values)

        self._tx(run, count=False)

    # ---- chats ----

    def upsert_chat(self, chat: Chat, now: Optional[float] = None) -> None:
        self.upsert_chats([chat], now=now)

    def upsert_chats(self, chats: Iterable[Chat], mutes: Optional[Dict[str, str]] = None, owner: str = "",
                     now: Optional[float] = None) -> None:
        """Chats as the service describes them, and what it says of groups' mute states ({chat id: state}, for the
        account owner), in one transaction: a list of a hundred was two hundred, and a new message waited for them."""
        now = now or time.time()
        chats = list(chats)

        def one(db, chat):
            db.execute(
                """INSERT INTO chats (id, kind, name, peer_id, topic, members, muted, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     kind = excluded.kind,
                     name = CASE WHEN excluded.name != '' THEN excluded.name ELSE chats.name END,
                     peer_id = CASE WHEN excluded.peer_id != '' THEN excluded.peer_id ELSE chats.peer_id END,
                     topic = excluded.topic,
                     members = CASE WHEN excluded.members > 0 THEN excluded.members ELSE chats.members END,
                     muted = excluded.muted,
                     updated = excluded.updated""",
                (chat.id, chat.kind or "group", chat.name or "", chat.peer_id or "", int(bool(chat.topic)), int(chat.members or 0), int(bool(chat.muted)), now),
            )
            avatar = getattr(chat, "avatar", None)
            if avatar is not None:  # the service said (none is "": asked, and known to have none)
                db.execute("INSERT INTO avatars (chat_id, value, checked) VALUES (?, ?, ?) "
                           "ON CONFLICT(chat_id) DO UPDATE SET value = excluded.value, checked = excluded.checked",
                           (chat.id, str(avatar), now))
            open_id = str(getattr(chat, "open_id", "") or "")
            if open_id:  # one open id names one chat, and a chat has one: the newest word replaces an older one
                db.execute("DELETE FROM open_ids WHERE chat_id = ? AND open_id != ?", (chat.id, open_id))
                db.execute("INSERT INTO open_ids (open_id, chat_id, at) VALUES (?, ?, ?) "
                           "ON CONFLICT(open_id) DO UPDATE SET chat_id = excluded.chat_id, at = excluded.at",
                           (open_id, chat.id, now))

        def run(db):
            for chat in chats:
                one(db, chat)
            for cid, state in (mutes or {}).items():
                self._set_mute(db, cid, state, owner, now)

        self._tx(run, chat_ids=[c.id for c in chats])

    def chat_of_open_id(self, open_id: str) -> str:
        """The chat the service said has this open-platform id ("" when none did)."""
        r = self._one("SELECT chat_id FROM open_ids WHERE open_id = ?", (open_id,))
        return str(r["chat_id"]) if r else ""

    def open_id_of(self, chat_id: str) -> str:
        """The open-platform id the service said this chat has ("" when it did not)."""
        r = self._one("SELECT open_id FROM open_ids WHERE chat_id = ? ORDER BY at DESC LIMIT 1", (chat_id,))
        return str(r["open_id"]) if r else ""

    def open_ids_known(self) -> int:
        r = self._one("SELECT COUNT(*) AS n FROM open_ids", ())
        return int(r["n"]) if r else 0

    def set_avatar(self, chat_id: str, value: str, now: Optional[float] = None) -> None:
        """A chat's picture as the service says it now ("": none), the chat's other fields left as they are."""
        self._tx(lambda db: db.execute(
            "INSERT INTO avatars (chat_id, value, checked) VALUES (?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET value = excluded.value, checked = excluded.checked",
            (str(chat_id), str(value or ""), now or time.time())), chat_ids=())

    def avatars(self, ids: Iterable[str]) -> Dict[str, Tuple[str, float]]:
        """{chat id: (picture, when it was asked)} of those of ids the service was asked about ("": it has none)."""
        ids = sorted({str(i) for i in ids if i})
        out: Dict[str, Tuple[str, float]] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._all("SELECT chat_id, value, checked FROM avatars WHERE chat_id IN (%s)" % ",".join("?" * len(part)), part)
            out.update({r["chat_id"]: (r["value"], float(r["checked"])) for r in rows})
        return out

    def markdowns(self, chat_id: str, ids: Iterable[str]) -> Dict[str, str]:
        """{message id: its Markdown} of those of ids (in chat) that have one."""
        ids = sorted({str(i) for i in ids if i})
        out: Dict[str, str] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._all("SELECT id, text FROM markdown WHERE chat_id = ? AND id IN (%s)" % ",".join("?" * len(part)),
                             [chat_id] + part)
            out.update({r["id"]: r["text"] for r in rows})
        return out

    def owner_reactions(self, chat_ids: Iterable[str]) -> Dict[str, Dict[str, str]]:
        """{chat id: {message id: the type of the account's reaction there}} of these chats."""
        ids = sorted({str(i) for i in chat_ids if i})
        out: Dict[str, Dict[str, str]] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for r in self._all("SELECT chat_id, id, type FROM owner_reactions WHERE chat_id IN (%s)"
                               % ",".join("?" * len(part)), part):
                out.setdefault(r["chat_id"], {})[r["id"]] = r["type"]
        return out

    def set_owner_reactions(self, read: List[Tuple[str, str, Optional[str]]]) -> None:
        """What a read of the account's reactions found: (chat id, message id, the type, or None for none). Only what
        changed is written (the chats it changed are read again by the Inbox)."""
        if not read:
            return
        known = self.owner_reactions({c for c, _, _ in read})
        put = [(c, m, t) for c, m, t in read if t is not None and known.get(c, {}).get(m) != t]
        gone = [(c, m) for c, m, t in read if t is None and m in known.get(c, {})]
        if not put and not gone:
            return
        chats = {c for c, _, _ in put} | {c for c, _ in gone}

        def go(db):
            db.executemany("INSERT INTO owner_reactions (chat_id, id, type) VALUES (?, ?, ?) "
                           "ON CONFLICT(chat_id, id) DO UPDATE SET type = excluded.type", put)
            db.executemany("DELETE FROM owner_reactions WHERE chat_id = ? AND id = ?", gone)
        self._tx(go, chat_ids=chats)

    def reactions_latest(self, chat_id: str, message_ids: Iterable[str]) -> Dict[str, list]:
        """{message id: its reactions as last read ([{key, count, mine}])} of these messages of the chat, those read."""
        ids = sorted({str(i) for i in message_ids if i})
        out: Dict[str, list] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for r in self._all("SELECT id, reactions FROM reaction_updates WHERE seq IN (SELECT MAX(seq) FROM "
                               "reaction_updates WHERE chat_id = ? AND id IN (%s) GROUP BY id)" % ",".join("?" * len(part)),
                               [chat_id] + part):
                try:
                    out[r["id"]] = json.loads(r["reactions"])
                except ValueError:
                    continue
        return out

    def reaction_update_put(self, chat_id: str, message_id: str, reactions: list, now: Optional[float] = None) -> bool:
        """A message's reactions as read now: kept as an update when they differ from the last read (a message never
        read before only when it has some). Whether one was kept. The oldest go past REACTION_UPDATES_MOST rows."""
        value = json.dumps(sorted(reactions, key=lambda x: str(x.get("key"))), ensure_ascii=False, sort_keys=True)
        at = time.time() if now is None else now

        def go(db):
            last = db.execute("SELECT reactions FROM reaction_updates WHERE chat_id = ? AND id = ? ORDER BY seq DESC "
                              "LIMIT 1", (chat_id, message_id)).fetchone()
            if (last is None and not reactions) or (last is not None and last["reactions"] == value):
                return False
            seq = db.execute("INSERT INTO reaction_updates (chat_id, id, reactions, at) VALUES (?, ?, ?, ?)",
                             (chat_id, message_id, value, at)).lastrowid
            db.execute("DELETE FROM reaction_updates WHERE seq <= ?", (seq - REACTION_UPDATES_MOST,))
            return True
        return bool(self._tx(go, count=False))  # bookkeeping: no chat read changes with it

    def reaction_updates_after(self, after_seq: int, limit: int) -> List[dict]:
        """The reaction updates after a seq, oldest first: [{seq, chat_id, id, reactions, at}]."""
        out = []
        for r in self._all("SELECT seq, chat_id, id, reactions, at FROM reaction_updates WHERE seq > ? ORDER BY seq "
                           "LIMIT ?", (after_seq, limit)):
            try:
                reactions = json.loads(r["reactions"])
            except ValueError:
                reactions = []
            out.append({"seq": r["seq"], "chat_id": r["chat_id"], "id": r["id"], "reactions": reactions, "at": r["at"]})
        return out

    def owner_reads(self, chat_ids: Iterable[str]) -> Dict[str, set]:
        """{chat id: {message ids the account has read, as the service said (inbox_read_reply)}} of these chats."""
        ids = sorted({str(i) for i in chat_ids if i})
        out: Dict[str, set] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for r in self._all("SELECT chat_id, id FROM owner_reads WHERE chat_id IN (%s)" % ",".join("?" * len(part)),
                               part):
                out.setdefault(r["chat_id"], set()).add(r["id"])
        return out

    def set_owner_reads(self, read: List[Tuple[str, str]]) -> None:
        """Messages found read (chat id, message id): kept, and their chats read again by the Inbox when new."""
        known = self.owner_reads({c for c, _ in read})
        put = sorted({(str(c), str(m)) for c, m in read if c and m and str(m) not in known.get(str(c), set())})
        if put:
            self._tx(lambda db: db.executemany("INSERT OR IGNORE INTO owner_reads (chat_id, id) VALUES (?, ?)", put),
                     chat_ids={c for c, _ in put})

    def set_mute(self, chat_id: str, state: str, owner: str = "", now: Optional[float] = None) -> None:
        """A group's mute state as the service says it now: "muted", "normal" or "unknown", for the account owner."""
        self._tx(lambda db: self._set_mute(db, chat_id, state, owner, now or time.time()), chat_ids=())

    @staticmethod
    def _set_mute(db, chat_id: str, state: str, owner: str, now: float) -> None:
        if state not in ("muted", "normal", "unknown"):
            state = "unknown"
        db.execute(
            "INSERT INTO mutes (chat_id, state, checked, owner) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET state = excluded.state, checked = excluded.checked, owner = excluded.owner",
            (str(chat_id), state, now, owner or ""))

    def mutes(self, ids: Iterable[str], owner: str = "") -> Dict[str, Tuple[str, float]]:
        """{chat id: (state, when it was asked)} of those of ids the service was asked about for the account owner."""
        ids = sorted({str(i) for i in ids if i})
        out: Dict[str, Tuple[str, float]] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._all("SELECT chat_id, state, checked FROM mutes WHERE owner = ? AND chat_id IN (%s)"
                             % ",".join("?" * len(part)), [owner or ""] + part)
            out.update({r["chat_id"]: (r["state"], float(r["checked"])) for r in rows})
        return out

    def note_read_states(self, states: Dict[str, dict], owner: str = "", now: Optional[float] = None) -> List[str]:
        """What the service said of chats' read positions ({chat id: {"read_position"?, "last_position"?,
        "done_at"?}}), for the account owner: a read position never goes back (a read is not undone; an older answer
        that crossed a newer one must not reopen what was read), the newest position neither; done_at, when said, is
        when the chat was in 完成 with nothing newer (0: not in 完成), the latest such time kept. The chats whose row
        changed (their cached reads are drawn again; an unchanged answer changes nothing)."""
        now = time.time() if now is None else now
        rows = []
        for cid, st in (states or {}).items():
            if not cid or not isinstance(st, dict):
                continue
            marked_unread = bool(st.get("marked_unread") is True)
            read = st.get("read_position")
            last = st.get("last_position")
            done = st.get("done_at") if "done_at" in st else None
            if done is not None and not isinstance(done, (int, float)) or isinstance(done, bool):
                done = None
            rows.append((str(cid), int(read) if (not marked_unread and type(read) is int and read > 0) else None,
                         int(last) if type(last) is int and last > 0 else None,
                         None if done is None else float(done or 0), marked_unread))
        if not rows:
            return []
        changed: List[str] = []

        def run(db):
            for cid, read, last, done, marked_unread in rows:
                old = db.execute("SELECT read_position, last_position, done_at, owner FROM read_states "
                                 "WHERE chat_id = ?", (cid,)).fetchone()
                if old is not None and old["owner"] != (owner or ""):
                    old = None  # another account's row: replaced
                r0, l0, d0 = (int(old["read_position"]), int(old["last_position"]), float(old["done_at"])) \
                    if old is not None else (0, 0, 0.0)
                r1 = 0 if marked_unread else max(r0, read or 0)
                l1 = max(l0, last or 0, r1)
                d1 = 0.0 if marked_unread else (d0 if done is None else (max(d0, done) if done > 0 else 0.0))
                if old is not None and (r1, l1, d1) == (r0, l0, d0):
                    continue
                db.execute("INSERT INTO read_states (chat_id, read_position, last_position, done_at, checked, owner) "
                           "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
                           "read_position = excluded.read_position, last_position = excluded.last_position, "
                           "done_at = excluded.done_at, checked = excluded.checked, owner = excluded.owner",
                           (cid, r1, l1, d1, now, owner or ""))
                changed.append(cid)

        self._tx(run, chat_ids=changed)
        return changed

    def read_states(self, ids: Iterable[str], owner: str = "") -> Dict[str, dict]:
        """{chat id: {"read_position", "last_position", "done_at", "checked"}} of those of ids the service told about
        for the account owner."""
        ids = sorted({str(i) for i in ids if i})
        out: Dict[str, dict] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._all("SELECT chat_id, read_position, last_position, done_at, checked FROM read_states "
                             "WHERE owner = ? AND chat_id IN (%s)" % ",".join("?" * len(part)), [owner or ""] + part)
            out.update({r["chat_id"]: {"read_position": int(r["read_position"]), "last_position": int(r["last_position"]),
                                       "done_at": float(r["done_at"]), "checked": float(r["checked"])} for r in rows})
        return out

    def anchor_rows(self, *, mine: bool, chat: str = "", since: float = 0.0, until: float = 0.0, offset: int = 0,
                    limit: int = 20) -> List[dict]:
        """The account's own lines (mine) or the lines that @ it (else), newest first, with a position, not system
        lines: history.anchors' local seed, offset rows on."""
        cond = ["position > 0", "type != 'SYSTEM'", "mine = 1" if mine else "at_me = 1 AND mine = 0"]
        args: List[Any] = []
        if chat:
            cond.append("chat_id = ?")
            args.append(chat)
        if since:
            cond.append(_WHEN + " >= ?")
            args.append(float(since))
        if until:
            cond.append(_WHEN + " < ?")
            args.append(float(until))
        rows = self._all("SELECT " + _MESSAGE_COLUMNS + ", " + _WHEN + " AS _when FROM messages WHERE " +
                         " AND ".join(cond) + " ORDER BY _when DESC, seq DESC LIMIT ? OFFSET ?",
                         args + [int(limit), max(0, int(offset))])
        return [_message_row(r) for r in rows]

    def search_rows(self, words: List[str], *, chat: str = "", sender: str = "", at_me: bool = False,
                    offset: int = 0, limit: int = 20) -> List[dict]:
        """Stored lines (not system lines) whose text or sender name holds every word, newest first, offset rows on:
        the message search when the service's own cannot be asked."""
        cond, args = ["type != 'SYSTEM'"], []  # type: List[str], List[Any]
        for w in words:
            cond.append("(instr(lower(text), ?) > 0 OR instr(lower(sender_name), ?) > 0)")
            args += [w.lower(), w.lower()]
        if chat:
            cond.append("chat_id = ?")
            args.append(chat)
        if sender:
            cond.append("sender_id = ?")
            args.append(sender)
        if at_me:
            cond.append("at_me = 1 AND mine = 0")
        rows = self._all("SELECT " + _MESSAGE_COLUMNS + ", " + _WHEN + " AS _when FROM messages WHERE " +
                         " AND ".join(cond) + " ORDER BY _when DESC, seq DESC LIMIT ? OFFSET ?",
                         args + [int(limit), max(0, int(offset))])
        return [_message_row(r) for r in rows]

    def position_window(self, chat_id: str, lo: int, hi: int) -> List[dict]:
        """The chat's main-stream lines with positions lo to hi (both included), oldest first."""
        rows = self._all("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? AND position BETWEEN ? AND ? "
                         "AND root_id = '' ORDER BY position, seq", (chat_id, int(lo), int(hi)))
        return [_message_row(r) for r in rows]

    def people_kinds(self, ids: Iterable[str]) -> Dict[str, str]:
        """{id: "bot" | "user"} of those of ids the service told about."""
        ids = sorted({str(i) for i in ids if i})
        out: Dict[str, str] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._all("SELECT id, kind FROM people WHERE id IN (%s)" % ",".join("?" * len(part)), part)
            out.update({r["id"]: r["kind"] for r in rows})
        return out

    def set_people_kinds(self, kinds: Dict[str, str], now: Optional[float] = None) -> None:
        now = now or time.time()
        rows = [(str(i), k, now) for i, k in kinds.items() if i and k in ("bot", "user")]
        if rows:
            self._tx(lambda db: db.executemany(
                "INSERT INTO people (id, kind, checked) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET kind = excluded.kind, checked = excluded.checked", rows), chat_ids=())

    def dismissed(self, keys: Iterable[str]) -> Dict[str, str]:
        """{key: version} of those of keys the user marked 处理完."""
        keys = sorted({str(k) for k in keys if k})
        out: Dict[str, str] = {}
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            rows = self._all("SELECT key, version FROM dismissed WHERE key IN (%s)" % ",".join("?" * len(part)), part)
            out.update({r["key"]: r["version"] for r in rows})
        return out

    def dismiss(self, key: str, version: str, now: Optional[float] = None) -> None:
        now = now or time.time()

        def run(db):
            db.execute("INSERT INTO dismissed (key, version, at) VALUES (?, ?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET version = excluded.version, at = excluded.at", (key, version, now))
            db.execute("DELETE FROM dismissed WHERE at < ?", (now - 30 * 86400,))

        self._tx(run, chat_ids=())

    def undismiss(self, key: str) -> None:
        self._tx(lambda db: db.execute("DELETE FROM dismissed WHERE key = ?", (key,)), chat_ids=())

    def chats_of_messages(self, message_ids: Iterable[str]) -> List[str]:
        """The chats these stored messages are in."""
        ids = sorted({str(i) for i in message_ids if i})
        out: set = set()
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._all("SELECT DISTINCT chat_id FROM messages WHERE id IN (%s)" % ",".join("?" * len(part)), part)
            out.update(r["chat_id"] for r in rows)
        return sorted(out)

    def dismiss_if(self, key: str, version: str, expected: Optional[str], now: Optional[float] = None) -> bool:
        """dismiss, only while the key's mark is still expected (None: no mark): a background writer read it before a
        slow step, and the user may have changed it meanwhile. Whether it wrote."""
        now = now or time.time()
        out = [False]

        def run(db):
            row = db.execute("SELECT version FROM dismissed WHERE key = ?", (key,)).fetchone()
            if (row[0] if row is not None else None) != expected:
                return
            db.execute("INSERT INTO dismissed (key, version, at) VALUES (?, ?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET version = excluded.version, at = excluded.at", (key, version, now))
            db.execute("DELETE FROM dismissed WHERE at < ?", (now - 30 * 86400,))  # as dismiss: a month at most
            out[0] = True

        self._tx(run, chat_ids=())
        return out[0]

    def undismiss_if(self, key: str, expected: str) -> bool:
        """undismiss, only while the key's mark is still expected. Whether it deleted."""
        out = [False]

        def run(db):
            out[0] = db.execute("DELETE FROM dismissed WHERE key = ? AND version = ?", (key, expected)).rowcount > 0

        self._tx(run, chat_ids=())
        return out[0]

    def count_since(self, since: float) -> dict:
        """Other people's messages since then (not system lines), and in how many chats."""
        r = self._one("SELECT COUNT(*) AS n, COUNT(DISTINCT chat_id) AS c FROM messages "
                      "WHERE at >= ? AND mine = 0 AND type != 'SYSTEM'", (since,))
        return {"messages": int(r["n"] or 0), "chats": int(r["c"] or 0)} if r else {"messages": 0, "chats": 0}

    def chats_with_types(self, types, since: float, limit: int) -> List[str]:
        """Chats with a message of one of these types since then, the most recent first."""
        types = [str(t).upper() for t in types]
        if not types:
            return []
        rows = self._all(
            "SELECT chat_id, MAX(at) AS last FROM messages WHERE type IN (%s) AND at >= ? GROUP BY chat_id "
            "ORDER BY last DESC LIMIT ?" % ",".join("?" * len(types)), types + [since, limit])
        return [r["chat_id"] for r in rows]

    def empty_positions(self, types, since: float, limit: int) -> Dict[str, Tuple[int, int, int]]:
        """{chat: (lowest, highest position, how many)} of the messages of these types stored with no text since then
        (read as nothing by an older reading), the chats with the most recent first, at most limit chats."""
        types = [str(t).upper() for t in types]
        if not types:
            return {}
        rows = self._all(
            "SELECT chat_id, MIN(position) AS lo, MAX(position) AS hi, COUNT(*) AS n, MAX(at) AS last FROM messages "
            "INDEXED BY messages_blank WHERE text = '' AND at >= ? AND type IN (%s) "
            "AND chat_id NOT IN (SELECT chat_id FROM gone) GROUP BY chat_id ORDER BY last DESC LIMIT ?"
            % ",".join("?" * len(types)), [since] + types + [limit])
        return {r["chat_id"]: (int(r["lo"]), int(r["hi"]), int(r["n"])) for r in rows}

    def blank_rows(self, types, since: float, limit: int) -> List[Tuple[str, int]]:
        """(chat, position) of the messages of these types stored with no text since then, the newest first (a few
        each catch-up: every one has its turn as the newer ones fill or age out)."""
        types = [str(t).upper() for t in types]
        if not types:
            return []
        rows = self._all("SELECT chat_id, position FROM messages INDEXED BY messages_blank WHERE text = '' AND at >= ? "
                         "AND type IN (%s) AND chat_id NOT IN (SELECT chat_id FROM gone) ORDER BY at DESC LIMIT ?"
                         % ",".join("?" * len(types)), [since] + types + [limit])
        return [(r["chat_id"], int(r["position"])) for r in rows]

    def get_chat(self, chat_id: str) -> Optional[dict]:
        r = self._one("SELECT * FROM chats WHERE id = ?", (chat_id,))
        return _chat_row(r) if r else None

    def dm_peer(self, chat_id: str) -> str:
        """The other person of a direct chat as this store knows them: the chat's peer_id, else whoever but the account
        wrote in it last ("" for a group, or a direct chat nobody else has written in)."""
        chat = self.get_chat(chat_id)
        if chat is None or chat.get("kind") != "dm":
            return ""
        if chat.get("peer_id"):
            return str(chat["peer_id"])
        r = self._one("SELECT sender_id FROM messages WHERE chat_id = ? AND mine = 0 AND sender_id != '' "
                      "ORDER BY at DESC, seq DESC LIMIT 1", (chat_id,))
        return str(r["sender_id"]) if r else ""

    def newest_position(self, chat_id: str) -> Optional[int]:
        """The position of the newest message stored of chat, None when none is."""
        rows = self._all("SELECT MAX(position) AS p FROM messages WHERE chat_id = ?", (chat_id,))
        p = rows[0]["p"] if rows else None
        return None if p is None else int(p)

    def newest_main_position(self, chat_id: str) -> Optional[int]:
        """The position of the newest main-stream message stored of chat (a thread's reply, which may take the main
        stream's newest position when it is stored, left out), None when none is."""
        rows = self._all("SELECT MAX(position) AS p FROM messages WHERE chat_id = ? AND root_id = ''", (chat_id,))
        p = rows[0]["p"] if rows else None
        return None if p is None else int(p)

    def newest_position_before(self, chat_id: str, before: float) -> Optional[int]:
        """The highest position already stored before this instant, by local receipt time."""
        row = self._one("SELECT position FROM messages WHERE chat_id = ? AND received < ? "
                        "ORDER BY position DESC LIMIT 1", (chat_id, before))
        return int(row["position"]) if row else None

    def chats_since(self, since: float, limit: int, only: Optional[Iterable[str]] = None) -> List[dict]:
        """Chats active since then (none the account left), the most recent first; with only, just those ids."""
        if only is not None:
            ids = sorted({str(i) for i in only})
            if not ids:
                return []
            rows = self._all("SELECT * FROM chats WHERE last_at >= ? AND id IN (%s) AND id NOT IN (SELECT chat_id FROM gone) "
                             "ORDER BY last_at DESC, id LIMIT ?" % ",".join("?" * len(ids)), [since] + ids + [limit])
            return [_chat_row(r) for r in rows]
        rows = self._all("SELECT * FROM chats WHERE last_at >= ? AND id NOT IN (SELECT chat_id FROM gone) "
                         "ORDER BY last_at DESC, id LIMIT ?", (since, limit))
        return [_chat_row(r) for r in rows]

    def groups_i_spoke_in(self, limit: int) -> List[dict]:
        """Group chats with the account's own messages, the one it wrote in last first (mine_at: that time)."""
        rows = self._all("SELECT c.*, MAX(m.at) AS mine_at FROM messages m JOIN chats c ON c.id = m.chat_id "
                         "WHERE m.mine = 1 AND m.type != 'SYSTEM' AND c.kind != 'dm' "
                         "AND c.id NOT IN (SELECT chat_id FROM gone) "
                         "GROUP BY m.chat_id ORDER BY mine_at DESC, c.id LIMIT ?",
                         (int(limit),))
        out = []
        for r in rows:
            d = _chat_row(r)
            d["mine_at"] = float(r["mine_at"] or 0)
            out.append(d)
        return out

    def chats_recent(self, limit: int, query: str = "") -> List[dict]:
        if query:
            rows = self._all(
                "SELECT * FROM chats WHERE (name LIKE ? OR id = ?) AND id NOT IN (SELECT chat_id FROM gone) "
                "ORDER BY last_at DESC, id LIMIT ?",
                ("%" + query.replace("%", "").replace("_", "") + "%", query, limit),
            )
        else:
            rows = self._all("SELECT * FROM chats WHERE id NOT IN (SELECT chat_id FROM gone) "
                             "ORDER BY last_at DESC, id LIMIT ?", (limit,))
        return [_chat_row(r) for r in rows]

    # ---- messages ----

    def add_messages(self, msgs: List[Message], from_history: bool, now: Optional[float] = None, *,
                     catchup: bool = False, thread_history: bool = False,
                     strict_origin: bool = False, account_id: str = "", origin: str = "",
                     claim_fresh: float = 0.0) -> List[dict]:
        """Store messages not stored yet (by chat and id). A later copy only renews the text and type when it reads
        otherwise (an edit, or a better reading by a newer version). Answers the new rows, and, for a live copy of a
        message a history read stored first, that row once (its first live delivery, claimed here: from_history
        turns 0), so a command or an @me read in by a catch-up before its push still reaches /agent. An answered row
        also has the message's placement and same_as when the backend read them, and, with a placement, the thread and
        quote of that same live reading (none of it stored: /agent keeps what it needs with its run).
        Catch-up respects each chat's pruned boundary. Thread history can carry replies without main-stream positions.
        When strict_origin is True (external backends): local placeholders are skipped, message_origins and
        message_tombstones are enforced, and recalled/deleted tombstones are never reverted by subsequent catch-up
        reads. A history row stays history there whatever is delivered later, but for one case: claim_fresh > 0, and a
        message sent within that many seconds is delivered live for the first time (a reconnect's history read got to
        it before its push). It is claimed once, as above; an edit, an echo of a send, a recalled or withheld message
        never is."""
        now = now or time.time()
        changed = set()

        def _may_be_ours(db, m, acct: str) -> bool:
            """Whether an own message reads like a write whose outcome is not known, sent about then: an echo without
            its client id. Judged by when the message was sent as well as by now, so one read back or delivered late is
            still known for it."""
            if not m.mine or not (m.text or "").strip():
                return False
            norm_body = " ".join((m.text or "").split())
            inc_hash = normalized_body_hash(norm_body)
            sent = float(m.at or 0) or now
            for cr in db.execute(
                    "SELECT result_json FROM write_journal "
                    "WHERE account_id = ? AND chat_id = ? AND source != 'messaging_ui' "
                    "AND state IN ('uncertain', 'pending') AND (ABS(updated_at - ?) <= 120.0 "
                    "OR (? >= created_at - 120.0 AND ? <= updated_at + 120.0))",
                    (acct, m.chat_id, now, sent, sent)).fetchall():
                try:
                    cd = json.loads(cr["result_json"] or "{}")
                except ValueError:
                    continue
                if isinstance(cd, dict):
                    chash = str(cd.get("_body_hash") or "").strip()
                    if chash and inc_hash and chash == inc_hash:
                        return True
                    ctext = str(cd.get("body") or cd.get("sent_text") or "").strip()
                    if ctext and " ".join(ctext.split()) == norm_body:
                        return True
            return False

        def _detect_send_origin(db, msg_id: str, client_id: str = "", acct: str = "", chat_id: str = "",
                                *, mine: bool = True) -> str:
            # Non-outgoing messages can NEVER confirm our write_journal or be classified as our own send echo.
            if not mine:
                return ""
            # Check unified write_journal first (covers confirmed, uncertain, pending; reconciles uncertain echo by client_id).
            wj_row = None
            cid_s = str(client_id or "").strip()
            mid_s = str(msg_id or "").strip()
            acct_s = str(acct or "").strip()
            chat_s = str(chat_id or "").strip()
            if cid_s and acct_s:
                wj_row = db.execute(
                    "SELECT op_key, part_index, source, state, account_id, chat_id, result_message_id, result_json "
                    "FROM write_journal "
                    "WHERE account_id = ? AND client_id = ? AND (chat_id = '' OR chat_id = ?) "
                    "AND state IN ('confirmed', 'uncertain', 'pending') LIMIT 1",
                    (acct_s, cid_s, chat_s),
                ).fetchone()
                # Only an outgoing (mine=True) event on the same account & chat carrying a real non-synthetic server ID
                # may converge pending/uncertain -> confirmed.
                if (wj_row is not None and str(wj_row["state"]) in ("pending", "uncertain")
                        and acct_s and chat_s and str(wj_row["account_id"] or "") == acct_s
                        and not _is_synthetic_message_id(mid_s)
                        and (not str(wj_row["chat_id"] or "") or str(wj_row["chat_id"]) == chat_s)):
                    # Passive echo reconciliation: converge pending/uncertain -> confirmed in BOTH write_journal
                    # and legacy sends within the same transaction, without triggering any new action.
                    try:
                        merged = json.loads(wj_row["result_json"] or "{}")
                        if not isinstance(merged, dict):
                            merged = {}
                    except ValueError:
                        merged = {}
                    merged.pop("error", None)
                    if str(wj_row["source"] or "") == "messaging_ui":
                        merged["message_id"] = mid_s
                    else:
                        merged["message_ref"] = mid_s
                        merged.setdefault("text", "已发送")
                    if chat_s:
                        merged.setdefault("chat", chat_s)
                        merged.setdefault("chat_id", chat_s)
                    rjson = json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
                    upd = db.execute(
                        "UPDATE write_journal SET state = 'confirmed', result_message_id = ?, "
                        "chat_id = CASE WHEN chat_id = '' THEN ? ELSE chat_id END, "
                        "result_json = ?, updated_at = ? "
                        "WHERE op_key = ? AND part_index = ? AND account_id = ? "
                        "AND (chat_id = '' OR chat_id = ?) AND state IN ('pending', 'uncertain')",
                        (mid_s, chat_s, rjson, now, wj_row["op_key"], int(wj_row["part_index"]), acct_s, chat_s),
                    )
                    if (upd.rowcount or 0) == 1:
                        legacy_row = db.execute(
                            "SELECT result FROM sends WHERE key = ? AND state IN ('uncertain', 'sending')",
                            (wj_row["op_key"],),
                        ).fetchone()
                        if legacy_row is not None:
                            try:
                                lres = json.loads(legacy_row["result"] or "{}")
                                if not isinstance(lres, dict):
                                    lres = {}
                            except ValueError:
                                lres = {}
                            lres.pop("error", None)
                            if str(wj_row["source"] or "") == "messaging_ui":
                                lres["message_id"] = mid_s
                            else:
                                lres["message_ref"] = mid_s
                                lres.setdefault("text", "已发送")
                            if chat_s:
                                lres.setdefault("chat", chat_s)
                            db.execute(
                                "UPDATE sends SET state = 'done', result = ?, updated = ? "
                                "WHERE key = ? AND state IN ('uncertain', 'sending')",
                                (json.dumps(lres, ensure_ascii=False, separators=(",", ":")), now, wj_row["op_key"]),
                            )
            if wj_row is None and mid_s and acct_s:
                wj_row = db.execute(
                    "SELECT op_key, part_index, source, state, account_id, chat_id FROM write_journal "
                    "WHERE account_id = ? AND result_message_id = ? AND (chat_id = '' OR chat_id = ?) "
                    "AND state IN ('confirmed', 'uncertain', 'pending') LIMIT 1",
                    (acct_s, mid_s, chat_s),
                ).fetchone()
            if wj_row is not None:
                wj_chat = str(wj_row["chat_id"] or "")
                if (not wj_chat or not chat_s or wj_chat == chat_s) and str(wj_row["account_id"] or "") == acct_s:
                    return "messaging_manual" if str(wj_row["source"] or "") == "messaging_ui" else "agent_echo"
            if not mid_s:
                return ""
            try:
                rows = db.execute(
                    "SELECT kind, result FROM sends WHERE state IN ('done', 'uncertain', 'sending') "
                    "AND (json_extract(result, '$.message_ref') = ? OR json_extract(result, '$.message_id') = ?) "
                    "LIMIT 5",
                    (mid_s, mid_s),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
                for r in db.execute("SELECT kind, result FROM sends WHERE state IN ('done', 'uncertain', 'sending')"):
                    try:
                        res = json.loads(r["result"])
                    except ValueError:
                        continue
                    if res.get("message_ref") == mid_s or res.get("message_id") == mid_s:
                        rows.append(r)
            for r in rows:
                try:
                    res = json.loads(r["result"] or "{}")
                except ValueError:
                    res = {}
                r_chat = str(res.get("chat") or res.get("chat_id") or "").strip() if isinstance(res, dict) else ""
                if r_chat and chat_s and r_chat != chat_s:
                    continue
                return "messaging_manual" if str(r["kind"] or "") == "messaging" else "agent_echo"
            return ""

        def _safe_notice(sec: str, custom_notice: str = "") -> Tuple[str, str]:
            """Fixed safe notice per security state: NEVER reads incoming message text/markdown/media."""
            if sec in ("recalled", "recalled_retained"):
                return (custom_notice.strip() or _RECALL_NOTICE_TEXT), "SYSTEM"
            if sec == "deleted":
                return (custom_notice.strip() or _DELETE_NOTICE_TEXT), "SYSTEM"
            if sec == "dlp_blocked":
                return "[飞书的安全策略拦下了这条消息，内容看不到]", "TEXT"
            return _RESTRICTED_NOTICE_TEXT, "TEXT"

        def run(db):
            new = []
            pruned = {}
            recalled_for_spill: List[Tuple[str, str, str]] = []
            acct = account_id
            if not acct:
                meta_row = db.execute("SELECT value FROM meta WHERE key = 'account_id'").fetchone()
                acct = str(meta_row[0]) if meta_row else ""
            # a page's main-stream messages first: a reply in it is given its place beside them, not beside what came later
            for m in sorted(msgs, key=lambda m: int(m.position) <= 0 and _is_reply(m)) if from_history else msgs:
                if not m.id or not m.chat_id:
                    continue
                if strict_origin and (getattr(m, "is_local_placeholder", False) or str(m.id).startswith("local:")):
                    db.execute(
                        "INSERT OR IGNORE INTO message_origins "
                        "(account_id, chat_id, message_id, first_origin, security_state, client_id, first_seen_at, recalled_at) "
                        "VALUES (?, ?, ?, 'local_placeholder', 'normal', ?, ?, 0)",
                        (acct, m.chat_id, m.id, str(getattr(m, "client_id", "") or ""), now),
                    )
                    continue
                sec = str(getattr(m, "security_state", "") or "normal").strip().lower()
                custom_notice = str(getattr(m, "tombstone_notice", "") or "").strip()
                tomb = db.execute(
                    "SELECT state, notice FROM message_tombstones WHERE account_id = ? AND chat_id = ? AND message_id = ?",
                    (acct, m.chat_id, m.id),
                ).fetchone()
                orig_row = (
                    db.execute(
                        "SELECT first_origin, security_state FROM message_origins "
                        "WHERE account_id = ? AND chat_id = ? AND message_id = ?",
                        (acct, m.chat_id, m.id),
                    ).fetchone()
                    if strict_origin else None
                )
                legacy_blocked = (
                    db.execute(
                        "SELECT type FROM messages WHERE chat_id = ? AND id = ? AND blocked = 1",
                        (m.chat_id, m.id),
                    ).fetchone()
                    if strict_origin else None
                )
                if (tomb is not None
                        or (orig_row is not None and str(orig_row["security_state"]) in _TOMBSTONE_STATES)
                        or legacy_blocked is not None):
                    # Irreversible tombstone (enabled across ALL backends including WeChat): never restore text/markdown/media/parent.
                    if tomb is not None:
                        t_state = str(tomb["state"])
                        t_notice = str(tomb["notice"] or "") or custom_notice
                    elif orig_row is not None and str(orig_row["security_state"]) in _TOMBSTONE_STATES:
                        t_state = str(orig_row["security_state"])
                        t_notice = custom_notice
                    else:
                        t_state = "recalled" if str(legacy_blocked["type"] or "").upper() == "SYSTEM" else "restricted"
                        t_notice = custom_notice
                        db.execute(
                            "INSERT OR IGNORE INTO message_tombstones "
                            "(account_id, chat_id, message_id, state, reason, marked_at, notice) "
                            "VALUES (?, ?, ?, ?, 'legacy_blocked', ?, ?)",
                            (acct, m.chat_id, m.id, t_state, now, t_notice),
                        )
                        db.execute(
                            "INSERT INTO message_origins "
                            "(account_id, chat_id, message_id, first_origin, security_state, client_id, first_seen_at, recalled_at) "
                            "VALUES (?, ?, ?, 'history_backfill', ?, '', ?, ?) "
                            "ON CONFLICT(account_id, chat_id, message_id) DO UPDATE SET "
                            "security_state = excluded.security_state, recalled_at = excluded.recalled_at",
                            (acct, m.chat_id, m.id, t_state, now, now),
                        )
                    safe_text, safe_type = _safe_notice(t_state, t_notice)
                    db.execute("DELETE FROM markdown WHERE chat_id = ? AND id = ?", (m.chat_id, m.id))
                    existing_msg = db.execute(
                        "SELECT 1 FROM messages WHERE chat_id = ? AND id = ?", (m.chat_id, m.id)
                    ).fetchone()
                    if existing_msg is not None:
                        db.execute(
                            "UPDATE messages SET text = ?, type = ?, media = '[]', parent_id = '', "
                            "root_id = CASE WHEN root_id = '' THEN ? ELSE root_id END, "
                            "thread_id = CASE WHEN thread_id = '' THEN ? ELSE thread_id END, "
                            "blocked = 1, at_me = 0, at_all = 0, row_version = row_version + 1 "
                            "WHERE chat_id = ? AND id = ? AND (blocked = 0 OR media != '[]' OR text != ? OR parent_id != '' "
                            "OR (root_id = '' AND ? != '') OR (thread_id = '' AND ? != ''))",
                            (safe_text, safe_type, m.root_id or "", m.thread_id or "",
                             m.chat_id, m.id, safe_text, m.root_id or "", m.thread_id or ""),
                        )
                    elif not strict_origin:
                        pos = int(m.position)
                        db.execute(
                            "INSERT OR IGNORE INTO messages (" + _MESSAGE_COLUMNS.replace("seq, ", "") + ") "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                m.chat_id, m.id, pos, m.sender_id or "", m.sender_name or "", int(bool(m.mine)),
                                safe_type, safe_text, float(m.at or 0), m.root_id or "", m.thread_id or "", "",
                                0, 0, "[]", 1, now, 1,
                            ),
                        )
                        changed.add(m.chat_id)
                    continue
                if sec in _TOMBSTONE_STATES:
                    safe_text, safe_type = _safe_notice(sec, custom_notice)
                    pos = int(m.position)
                    if pos <= 0 and (thread_history or _is_reply(m)):
                        pos = self._thread_history_position(db, m, first=thread_history)
                    db.execute(
                        "INSERT OR REPLACE INTO message_tombstones "
                        "(account_id, chat_id, message_id, state, reason, marked_at, notice) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (acct, m.chat_id, m.id, sec, "ingest", now, custom_notice),
                    )
                    self._bump_recall_epoch_locked(db, acct, m.chat_id)
                    recalled_for_spill.append((acct, m.chat_id, m.id))
                    if strict_origin:
                        db.execute(
                            "INSERT INTO message_origins "
                            "(account_id, chat_id, message_id, first_origin, security_state, client_id, first_seen_at, recalled_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(account_id, chat_id, message_id) DO UPDATE SET "
                            "security_state = excluded.security_state, recalled_at = excluded.recalled_at",
                            (acct, m.chat_id, m.id, "history_backfill" if from_history else "live_new",
                             sec, str(getattr(m, "client_id", "") or ""), now, now),
                        )
                    db.execute("DELETE FROM markdown WHERE chat_id = ? AND id = ?", (m.chat_id, m.id))
                    cur = db.execute(
                        "INSERT OR IGNORE INTO messages (" + _MESSAGE_COLUMNS.replace("seq, ", "") + ") "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            m.chat_id, m.id, pos, m.sender_id or "", m.sender_name or "", int(bool(m.mine)),
                            safe_type, safe_text, float(m.at or 0), m.root_id or "", m.thread_id or "", "",
                            0, 0, "[]", 1, now, 1,
                        ),
                    )
                    if cur.rowcount != 1:
                        db.execute(
                            "UPDATE messages SET text = ?, type = ?, media = '[]', parent_id = '', "
                            "root_id = CASE WHEN root_id = '' THEN ? ELSE root_id END, "
                            "thread_id = CASE WHEN thread_id = '' THEN ? ELSE thread_id END, "
                            "blocked = 1, at_me = 0, at_all = 0, row_version = row_version + 1 "
                            "WHERE chat_id = ? AND id = ?",
                            (safe_text, safe_type, m.root_id or "", m.thread_id or "", m.chat_id, m.id),
                        )
                    changed.add(m.chat_id)
                    continue
                position = int(m.position)
                if catchup:
                    if m.chat_id not in pruned:
                        pruned[m.chat_id] = self._pruned_position(db, m.chat_id)
                    floor = pruned[m.chat_id]
                    if position > 0:
                        below = floor is not None and position <= floor
                    else:  # no place in the chat: by when it was said
                        said = [db.execute("SELECT value FROM meta WHERE key = ?", (_PRUNED_UNTIL + m.chat_id,)).fetchone()]
                        if said[0] is None:  # pruned before that was noted: what is kept says since when
                            said = [db.execute("SELECT value FROM meta WHERE key = ?",
                                               (_PRUNED_SAID + m.chat_id,)).fetchone()]
                            if floor is not None:
                                said.append(db.execute(
                                    "SELECT at FROM messages " + _HEADS + "chat_id = ? AND position > ? "
                                    "ORDER BY position, seq LIMIT 1", (m.chat_id, max(0, floor))).fetchone())
                        below = any(s is not None and float(m.at or 0) <= float(s[0] or 0) for s in said)
                    if below and not db.execute(
                            "SELECT 1 FROM messages WHERE chat_id = ? AND id = ?", (m.chat_id, m.id)).fetchone():
                        continue  # background reads stop at pruned history; explicit paging may fetch it
                if position <= 0 and (thread_history or _is_reply(m)):
                    # A service may give a thread's reply no place in the chat (Feishu: a position below zero), pushed or
                    # read back alike: without one it never came up among the chat's recent lines, the Inbox's included.
                    position = self._thread_history_position(db, m, first=thread_history or not from_history)
                before = db.total_changes
                if m.text and not m.text.strip():
                    m.text = ""  # spaces alone are no text: it stays one to read again
                msg_origin = ""
                echo_origin = ""
                if strict_origin:
                    msg_client_id = str(getattr(m, "client_id", "") or "").strip()
                    echo_origin = _detect_send_origin(
                        db, m.id, msg_client_id, acct, m.chat_id, mine=bool(m.mine)
                    )
                    hint = str(getattr(m, "origin_hint", "") or origin or "").strip()
                    if echo_origin == "agent_echo":
                        # Write journal / sends reconciliation always takes highest precedence over any origin hint.
                        msg_origin = "agent_echo"
                    elif echo_origin == "messaging_manual":
                        msg_origin = "messaging_manual"
                    elif m.same_as and hint in ("", "live_new", "history_backfill", "history_catchup"):
                        msg_origin = "sync_copy"
                    elif hint in ("history_backfill", "history_catchup") and _may_be_ours(db, m, acct):
                        msg_origin = "unconfirmed"
                    elif hint in _VALID_ORIGINS:
                        msg_origin = hint
                    elif from_history:
                        msg_origin = "history_backfill"
                    elif m.edited is True:
                        msg_origin = "edit_update"
                    else:
                        # Conservative fallback: an own message that reads like a write of unknown outcome is
                        # 'unconfirmed', so it never sets anything off.
                        msg_origin = "unconfirmed" if _may_be_ours(db, m, acct) else "live_new"
                    eff_from_history = 1 if (
                        from_history or msg_origin in ("history_backfill", "history_catchup", "edit_update",
                                                       "agent_echo", "sync_copy", "local_placeholder", "unconfirmed")
                    ) else 0
                else:
                    msg_client_id = str(getattr(m, "client_id", "") or "").strip()
                    if msg_client_id:
                        _detect_send_origin(db, m.id, msg_client_id, acct, m.chat_id, mine=bool(m.mine))
                    eff_from_history = int(bool(from_history))
                if strict_origin:
                    # Known to have been edited, whoever sent it and however it was read: a late copy of what it said
                    # before changes nothing and sets nothing off.
                    edit_key = "edited:%s:%s:%s" % (acct, m.chat_id, m.id)
                    if m.edited is True or "edit_update" in (origin, str(getattr(m, "origin_hint", "") or "")):
                        db.execute("INSERT OR REPLACE INTO seen (key, at) VALUES (?, ?)", (edit_key, now))
                    elif db.execute("SELECT 1 FROM seen WHERE key = ?", (edit_key,)).fetchone():
                        continue
                m_pver = int(getattr(m, "projection_version", 0) or 0)
                cur = db.execute(
                    "INSERT OR IGNORE INTO messages (" + _MESSAGE_COLUMNS.replace("seq, ", "") + ") "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        m.chat_id, m.id, position, m.sender_id or "", m.sender_name or "", int(bool(m.mine)),
                        (m.type or "TEXT").upper(), m.text or "", float(m.at or 0), m.root_id or "", m.thread_id or "",
                        m.parent_id or "", int(bool(m.at_me)), int(bool(m.at_all)),
                        json.dumps([x.to_dict() for x in (m.media or [])], ensure_ascii=False), eff_from_history, now,
                        int(bool(m.blocked)),
                    ),
                )
                if cur.rowcount == 1 and m_pver > 0:
                    db.execute("UPDATE messages SET projection_version = ? WHERE seq = ?", (m_pver, cur.lastrowid))
                if cur.rowcount == 1 and ((m.text or "").strip() or m.blocked):
                    if m.markdown and not m.blocked:
                        db.execute("INSERT INTO markdown (chat_id, id, text) VALUES (?, ?, ?) ON CONFLICT(chat_id, id) "
                                   "DO UPDATE SET text = excluded.text", (m.chat_id, m.id, m.markdown))
                if cur.rowcount != 1:
                    if strict_origin:
                        # Record legacy row's origin if missing, without flipping from_history or deleting/reinserting.
                        ex_row = db.execute("SELECT from_history FROM messages WHERE chat_id = ? AND id = ?",
                                            (m.chat_id, m.id)).fetchone()
                        cid_val = str(getattr(m, "client_id", "") or "").strip()
                        db.execute(
                            "INSERT OR IGNORE INTO message_origins "
                            "(account_id, chat_id, message_id, first_origin, security_state, client_id, first_seen_at, recalled_at) "
                            "VALUES (?, ?, ?, ?, 'normal', ?, ?, 0)",
                            (acct, m.chat_id, m.id,
                             "agent_echo" if echo_origin == "agent_echo" else (
                                 "history_backfill" if (ex_row and ex_row["from_history"]) else (msg_origin or "live_new")
                             ),
                             cid_val, now),
                        )
                        if msg_origin in ("unconfirmed", "sync_copy"):
                            # …and what this reading knows of a history row: it is never taken for a new message later.
                            db.execute(
                                "UPDATE message_origins SET first_origin = ? WHERE account_id = ? AND chat_id = ? "
                                "AND message_id = ? AND first_origin IN ('history_backfill', 'history_catchup')",
                                (msg_origin, acct, m.chat_id, m.id))
                        if echo_origin == "agent_echo":
                            # Monotonic tightening only: if a late echo confirms agent_echo by client_id,
                            # tighten first_origin to 'agent_echo' so it can NEVER trigger or settle.
                            db.execute(
                                "UPDATE message_origins SET first_origin = 'agent_echo', "
                                "client_id = CASE WHEN ? != '' THEN ? ELSE client_id END "
                                "WHERE account_id = ? AND chat_id = ? AND message_id = ?",
                                (cid_val, cid_val, acct, m.chat_id, m.id),
                            )
                    in_place = bool(getattr(m, "in_place_projection", False))
                    cur_row = db.execute(
                        "SELECT type, text, mine, blocked, row_version, projection_version "
                        "FROM messages WHERE chat_id = ? AND id = ?",
                        (m.chat_id, m.id),
                    ).fetchone()
                    cur_pver = int(cur_row["projection_version"] or 0) if cur_row is not None else 0
                    cur_ver = int(cur_row["row_version"] or 1) if cur_row is not None else 1
                    # Monotonic source version guard: reject stale history/reprojection snapshots from reverting newer
                    # projected text in core while strictly preserving archive seq.
                    stale_snapshot = (not m.blocked) and (
                        (m_pver > 0 and cur_pver > 0 and m_pver <= cur_pver)
                        or (m_pver == 0 and cur_pver > 0 and (from_history or in_place))
                    )
                    if not stale_snapshot and ((m.text or "").strip() or m.blocked):
                        if m.markdown and not m.blocked:
                            db.execute("INSERT INTO markdown (chat_id, id, text) VALUES (?, ?, ?) ON CONFLICT(chat_id, id) "
                                       "DO UPDATE SET text = excluded.text WHERE text != excluded.text",
                                       (m.chat_id, m.id, m.markdown))
                        else:
                            db.execute("DELETE FROM markdown WHERE chat_id = ? AND id = ?", (m.chat_id, m.id))
                    blank = (
                        None if (strict_origin or in_place or cur_pver > 0 or stale_snapshot) else
                        (db.execute("SELECT " + _INSERT_COLUMNS + " FROM messages WHERE chat_id = ? AND id = ? "
                                    "AND text = ''", (m.chat_id, m.id)).fetchone() if (m.text or "").strip() else None)
                    )
                    if blank is not None:
                        # stored with no text by an older reading: moved to the end (a new seq), so the archive's
                        # cursor, already past it, hands it over with its text now
                        db.execute("DELETE FROM messages WHERE chat_id = ? AND id = ?", (m.chat_id, m.id))
                        db.execute("INSERT INTO messages (" + _INSERT_COLUMNS + ") VALUES (%s)"
                                   % ",".join("?" * len(tuple(blank))), tuple(blank))
                    kind = (m.type or "TEXT").upper()
                    if m.blocked:  # marked whatever its text (a reading with none keeps the stored one, now blocked)
                        db.execute("UPDATE messages SET text = CASE WHEN ? != '' THEN ? ELSE text END, "
                                   "type = CASE WHEN ? != '' THEN ? ELSE type END, blocked = 1, "
                                   "row_version = row_version + 1 "
                                   "WHERE chat_id = ? AND id = ? AND (text != ? OR blocked = 0)",
                                   (m.text or "", m.text or "", m.text or "", kind, m.chat_id, m.id, m.text or ""))
                    elif not stale_snapshot and m.text and not (m.keep_text and blank is None):
                        # (a reading that says less than one before keeps the stored text: blank is None here means it
                        # has one)
                        # a blocked message stays so (a later reading that is not the note, a decode failure's
                        # placeholder, never brings it to the archive); only a recall's notice replaces its note.
                        # Never downgrade an existing local SYSTEM notice (e.g. "处理中...") back to TEXT.
                        if cur_row is not None:
                            cur_type = str(cur_row["type"] or "").upper()
                            cur_blocked = int(cur_row["blocked"] or 0)
                            if cur_blocked and kind != "SYSTEM":
                                pass
                            elif cur_type == "SYSTEM" and kind != "SYSTEM" and (
                                    in_place or bool(cur_row["mine"]) or "撤回" in str(cur_row["text"] or "")):
                                pass
                            else:
                                next_pver = max(cur_pver, m_pver)
                                upd = db.execute(
                                    "UPDATE messages SET text = ?, type = ?, row_version = row_version + 1, "
                                    "projection_version = MAX(projection_version, ?) "
                                    "WHERE chat_id = ? AND id = ? AND (text != ? OR type != ?) "
                                    "AND (blocked = 0 OR ? = 'SYSTEM') "
                                    "AND row_version = ? AND (? = 0 OR projection_version < ?)",
                                    (m.text, kind, next_pver, m.chat_id, m.id, m.text, kind, kind,
                                     cur_ver, m_pver, m_pver),
                                )
                                if (upd.rowcount or 0) == 0 and m_pver > cur_pver:
                                    db.execute(
                                        "UPDATE messages SET projection_version = ? "
                                        "WHERE chat_id = ? AND id = ? AND blocked = 0 AND row_version = ? "
                                        "AND projection_version < ?",
                                        (m_pver, m.chat_id, m.id, cur_ver, m_pver),
                                    )
                    elif not stale_snapshot and m_pver > cur_pver and cur_row is not None and not int(cur_row["blocked"] or 0):
                        db.execute(
                            "UPDATE messages SET projection_version = ? "
                            "WHERE chat_id = ? AND id = ? AND blocked = 0 AND row_version = ? "
                            "AND projection_version < ?",
                            (m_pver, m.chat_id, m.id, cur_ver, m_pver),
                        )
                    if (m.type or "").upper() == "POST" and m.text and not m.blocked:
                        # a rich text's pictures as this reading has them (an earlier one may have had none, an edit
                        # others): they are its words' (Feishu)
                        db.execute("UPDATE messages SET media = ? WHERE chat_id = ? AND id = ? AND media != ?",
                                   (media_json(m), m.chat_id, m.id, media_json(m)))
                    if (m.type or "").upper() == "SYSTEM" and not m.media:
                        # turned into a notice (a recall): what it carried is not offered any more
                        db.execute("UPDATE messages SET media = '[]' WHERE chat_id = ? AND id = ? AND media != '[]'",
                                   (m.chat_id, m.id))
                    if strict_origin and m.root_id and m.root_id != m.id and not m.same_as:
                        # an earlier reading may have known only what it answers, not the thread it is in
                        db.execute("UPDATE messages SET root_id = ?, thread_id = CASE WHEN thread_id = '' THEN ? "
                                   "ELSE thread_id END WHERE chat_id = ? AND id = ? AND root_id = '' AND parent_id != ''",
                                   (m.root_id, m.thread_id or "", m.chat_id, m.id))
                        if m.thread_id:
                            # …or have named the thread after another reply, or by an id no message has, when its first
                            # message was not to be had: that makes one thread as many as there are replies answered in
                            # it. A first message at hand settles it, and is never given up for a guess.
                            first, reply = [
                                "EXISTS (SELECT 1 FROM messages r WHERE r.chat_id = messages.chat_id AND r.id = %s "
                                "AND r.root_id " + known for known in ("IN ('', r.id))", "NOT IN ('', r.id))")]
                            db.execute(
                                "UPDATE messages SET root_id = :root, "
                                "thread_id = CASE WHEN thread_id = root_id THEN :thread ELSE thread_id END "
                                "WHERE chat_id = :chat AND id = :id AND root_id NOT IN ('', :root) "
                                "AND thread_id IN (:thread, root_id) AND NOT " + first % "messages.root_id"
                                + " AND (" + first % ":root" + " OR (" + reply % "messages.root_id"
                                + " AND NOT " + reply % ":root" + "))",
                                {"root": m.root_id, "thread": m.thread_id, "chat": m.chat_id, "id": m.id})
                    if m.at_me or m.at_all:  # a history read may not know whom a message mentions (Feishu)
                        db.execute("UPDATE messages SET at_me = MAX(at_me, ?), at_all = MAX(at_all, ?) "
                                   "WHERE chat_id = ? AND id = ? AND (at_me < ? OR at_all < ?)",
                                   (int(bool(m.at_me)), int(bool(m.at_all)), m.chat_id, m.id,
                                    int(bool(m.at_me)), int(bool(m.at_all))))
                    if (strict_origin and claim_fresh > 0 and not from_history
                            and msg_origin in ("live_new", "messaging_manual") and m.edited is not True
                            and m.at and abs(now - float(m.at)) <= claim_fresh
                            and db.execute(
                                "UPDATE messages SET from_history = 0 WHERE chat_id = ? AND id = ? AND from_history = 1 "
                                "AND blocked = 0 AND EXISTS (SELECT 1 FROM message_origins o WHERE o.account_id = ? "
                                "AND o.chat_id = messages.chat_id AND o.message_id = messages.id "
                                "AND o.security_state = 'normal' AND (o.first_origin IN ('history_backfill', "
                                "'history_catchup') OR (o.first_origin = 'messaging_manual' AND ? = o.first_origin)))",
                                (m.chat_id, m.id, acct, msg_origin)).rowcount == 1):
                        db.execute(
                            "UPDATE message_origins SET first_origin = ? "
                            "WHERE account_id = ? AND chat_id = ? AND message_id = ?",
                            (msg_origin, acct, m.chat_id, m.id))
                        r = db.execute("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? AND id = ?",
                                       (m.chat_id, m.id)).fetchone()
                        if r is not None:
                            row = _live_row(r, m)  # its first live delivery
                            row["first_origin"], row["security_state"] = msg_origin, "normal"
                            new.append(row)
                    if (not strict_origin and not from_history and db.execute(
                            "UPDATE messages SET from_history = 0 WHERE chat_id = ? AND id = ? AND from_history = 1",
                            (m.chat_id, m.id)).rowcount == 1):
                        r = db.execute("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? AND id = ?",
                                       (m.chat_id, m.id)).fetchone()
                        if r is not None:
                            new.append(_live_row(r, m))  # its first live delivery
                    if db.total_changes != before:
                        changed.add(m.chat_id)
                    continue
                if strict_origin:
                    db.execute(
                        "INSERT OR IGNORE INTO message_origins "
                        "(account_id, chat_id, message_id, first_origin, security_state, client_id, first_seen_at, recalled_at) "
                        "VALUES (?, ?, ?, ?, 'normal', ?, ?, 0)",
                        (acct, m.chat_id, m.id, msg_origin or "live_new",
                         str(getattr(m, "client_id", "") or ""), now),
                    )
                changed.add(m.chat_id)
                if (m.type or "").upper() != "SYSTEM":
                    db.execute(
                        "INSERT INTO chats (id, updated, last_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(id) DO UPDATE SET last_at = MAX(chats.last_at, excluded.last_at)",
                        (m.chat_id, now, float(m.at or 0)),
                    )
                r = db.execute("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE seq = ?", (cur.lastrowid,)).fetchone()
                row = _live_row(r, m)
                if strict_origin:
                    row["first_origin"] = msg_origin or "live_new"
                    row["security_state"] = "normal"
                    if getattr(m, "client_id", ""):
                        row["client_id"] = str(m.client_id)
                new.append(row)
            return new, recalled_for_spill

        res_rows, recalled_items = self._tx(run, chat_ids=changed)
        if recalled_items:
            from . import spill as _spill
            for r_acct, r_chat, r_mid in recalled_items:
                try:
                    _spill.invalidate_chat_spills(r_acct, r_chat, message_id=r_mid)
                except Exception:
                    pass
        return res_rows

    def reproject_messages_in_place(
        self,
        msgs: Iterable[Message],
        *,
        account_id: str = "",
        expected_versions: Optional[Dict[Tuple[str, str], int]] = None,
    ) -> int:
        """Update display text/type/parent/media on existing rows strictly in-place.

        Guarantees:
        - NEVER deletes or reinserts rows -> archive seq, from_history, message_origins, and handled marks never move.
        - NEVER overwrites tombstoned, recalled, blocked, or stale-version rows.
        - NEVER downgrades an existing local SYSTEM notice (e.g. "处理中...") back to TEXT.
        - Rejects out-of-order / late older non-tombstone projections via monotonic projection_version and expected_versions.
        - Preserves existing non-empty parent_id when the reprojected message has an empty parent_id.
        """
        items = list(msgs)
        if not items:
            return 0
        changed = set()

        def run(db):
            acct = account_id
            if not acct:
                meta_row = db.execute("SELECT value FROM meta WHERE key = 'account_id'").fetchone()
                acct = str(meta_row[0]) if meta_row else ""
            updated = 0
            for m in items:
                if not m.id or not m.chat_id:
                    continue
                tomb = db.execute(
                    "SELECT 1 FROM message_tombstones WHERE account_id = ? AND chat_id = ? AND message_id = ?",
                    (acct, m.chat_id, m.id),
                ).fetchone()
                if tomb is not None:
                    continue
                orig_sec = db.execute(
                    "SELECT security_state FROM message_origins WHERE account_id = ? AND chat_id = ? AND message_id = ?",
                    (acct, m.chat_id, m.id),
                ).fetchone()
                if orig_sec is not None and str(orig_sec["security_state"]) in _TOMBSTONE_STATES:
                    continue
                cur = db.execute(
                    "SELECT type, text, parent_id, mine, blocked, row_version, projection_version "
                    "FROM messages WHERE chat_id = ? AND id = ?",
                    (m.chat_id, m.id),
                ).fetchone()
                if cur is None:
                    continue
                if int(cur["blocked"] or 0):
                    continue
                cur_type = str(cur["type"] or "").upper()
                cur_text = str(cur["text"] or "")
                cur_parent = str(cur["parent_id"] or "")
                cur_ver = int(cur["row_version"] or 1)
                cur_pver = int(cur["projection_version"] or 0)
                m_pver = int(getattr(m, "projection_version", 0) or 0)
                if expected_versions is not None:
                    exp_v = expected_versions.get((m.chat_id, m.id))
                    if exp_v is not None and int(exp_v) != cur_ver:
                        continue
                if m_pver > 0 and m_pver <= cur_pver:
                    continue
                if m_pver == 0 and cur_pver > 0 and expected_versions is None:
                    continue
                if cur_type == "SYSTEM" and "撤回" in cur_text:
                    continue
                new_type = (m.type or "TEXT").upper()
                # Preserve local SYSTEM notices (e.g. "处理中...") against being flipped back to TEXT.
                if cur_type == "SYSTEM" and new_type != "SYSTEM" and bool(cur["mine"]):
                    new_type = "SYSTEM"
                new_text = m.text if (m.text or "").strip() else cur_text
                new_parent = str(m.parent_id or "").strip() or cur_parent
                if new_text == cur_text and new_type == cur_type and new_parent == cur_parent:
                    if m_pver > cur_pver:
                        db.execute(
                            "UPDATE messages SET projection_version = ? "
                            "WHERE chat_id = ? AND id = ? AND blocked = 0 AND row_version = ? AND projection_version < ?",
                            (m_pver, m.chat_id, m.id, cur_ver, m_pver),
                        )
                    continue
                next_pver = m_pver if m_pver > cur_pver else cur_pver
                res = db.execute(
                    "UPDATE messages SET text = ?, type = ?, parent_id = ?, row_version = row_version + 1, "
                    "projection_version = ? "
                    "WHERE chat_id = ? AND id = ? AND blocked = 0 AND row_version = ? "
                    "AND (? = 0 OR projection_version < ?)",
                    (new_text, new_type, new_parent, next_pver, m.chat_id, m.id, cur_ver, m_pver, m_pver),
                )
                if res.rowcount == 1:
                    updated += 1
                    changed.add(m.chat_id)
            return updated

        return self._tx(run, chat_ids=changed)

    @staticmethod
    def _thread_history_position(db, m: Message, first: bool = True) -> int:
        """Place a reply with no main-stream position beside the main-stream messages of its time. One said before all
        of them shares the first one's; with first False it keeps none (paging goes by its time, and meets it there)."""
        match = db.execute(f"SELECT position FROM messages WHERE chat_id = ? AND root_id = '' AND {_WHEN} <= ? "
                           f"ORDER BY {_WHEN} DESC, seq DESC LIMIT 1", (m.chat_id, m.at)).fetchone()
        if match is not None:
            return match[0]
        if not first:
            return int(m.position)
        lowest = db.execute("SELECT MIN(position) FROM messages WHERE chat_id = ? AND root_id = ''",
                           (m.chat_id,)).fetchone()[0]
        # Share the first local position so main-stream paging can still fetch everything before it.
        return lowest if lowest is not None else 0

    def message(self, chat_id: str, msg_id: str) -> Optional[dict]:
        r = self._one("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? AND id = ?", (chat_id, msg_id))
        return _message_row(r) if r else None

    def find_message(self, msg_id: str) -> Optional[dict]:
        r = self._one("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE id = ? ORDER BY seq LIMIT 1", (msg_id,))
        return _message_row(r) if r else None

    def thread_place(self, name: str) -> Optional[Tuple[str, str]]:
        """(chat id, root id) of the thread a service names by its first message's id, or by an id of the thread's own;
        None when nothing of it is here."""
        r = self._one("SELECT chat_id, id AS root FROM messages WHERE id = ? AND root_id IN ('', id)", (name,)) or self._one(
            "SELECT chat_id, CASE WHEN root_id != '' THEN root_id ELSE id END AS root FROM messages "
            "WHERE thread_id = ? AND thread_id != '' ORDER BY root_id = '' LIMIT 1", (name,))
        return (str(r["chat_id"]), str(r["root"])) if r else None

    def recent_own_messages(self, chat_id: str, since: float, until: float) -> List[dict]:
        """The account's own non-system messages in the time window, newest first, with their effective time."""
        rows = self._all(f"SELECT id, chat_id, type, text, parent_id, root_id, {_WHEN} AS sent_at FROM messages "
                         f"WHERE chat_id = ? AND mine = 1 AND type != 'SYSTEM' AND {_WHEN} BETWEEN ? AND ? "
                         "ORDER BY sent_at DESC", (chat_id, since, until))
        return [dict(r) for r in rows]

    def messages_before(self, chat_id: str, before_position: Optional[int], limit: int) -> List[dict]:
        """Up to limit messages of chat before before_position (the newest when None), oldest first."""
        if before_position is None:
            rows = self._all(
                "SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? ORDER BY position DESC, seq DESC LIMIT ?",
                (chat_id, limit),
            )
        else:
            rows = self._all(
                "SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? AND position < ? ORDER BY position DESC, seq DESC LIMIT ?",
                (chat_id, int(before_position), limit),
            )
        return [_message_row(r) for r in reversed(rows)]

    def main_before(self, chat_id: str, position: Optional[int], seq: int, limit: int, *, low: int = 1,
                    heads: bool = False) -> List[dict]:
        """Up to limit of the chat's messages with a place in its main stream (a position above zero) before
        (position, seq) (None: the newest), none below low, newest first. heads: those outside threads."""
        sql = ("SELECT " + _MESSAGE_COLUMNS + " FROM messages " + (_HEADS if heads else "WHERE ") +
               "chat_id = ? AND position >= ? ")
        args: list = [chat_id, max(1, int(low))]
        if position is not None:
            sql += "AND position <= ? AND (position < ? OR seq < ?) "
            args += [int(position), int(position), int(seq)]
        rows = self._all(sql + "ORDER BY position DESC, seq DESC LIMIT ?", (*args, limit))
        return [_message_row(r) for r in rows]

    def own_places_before(self, chat_id: str, position: int, limit: int) -> List[dict]:
        """Up to limit of the chat's messages with a place of their own in its main stream before position, oldest
        first: not a thread's reply that was given a main-stream message's (_thread_history_position)."""
        rows = self._all(
            "SELECT " + _MESSAGE_COLUMNS + " FROM messages AS m WHERE chat_id = ? AND position < ? AND position > 0 "
            "AND (root_id = '' OR NOT EXISTS (SELECT 1 FROM messages AS h INDEXED BY messages_chat_root_pos "
            "WHERE h.chat_id = m.chat_id AND h.root_id = '' AND h.position = m.position)) "
            "ORDER BY position DESC, seq DESC LIMIT ?", (chat_id, int(position), limit))
        return [_message_row(r) for r in reversed(rows)]

    def main_time(self, chat_id: str, position: int, topic: bool = False) -> Optional[float]:
        """When the first message at its own place from position on was said (outside a topic chat a thread's reply may
        have been given another message's); None when there is none."""
        rows = self._all("SELECT at FROM messages " + ("WHERE " if topic else _HEADS) +
                         "chat_id = ? AND position >= ? ORDER BY position, seq LIMIT 1",
                         (chat_id, max(1, int(position))))
        return float(rows[0]["at"] or 0) if rows else None

    def placeless_before(self, chat_id: str, at: Optional[float], seq: int, limit: int) -> List[dict]:
        """Up to limit of the messages without a place in the main stream (a thread's replies: a position of zero or
        below, the same for many) said before (at, seq) (None: the newest), newest first."""
        sql = "SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? AND position <= 0 "
        args: list = [chat_id]
        if at is not None:
            sql += "AND at <= ? AND (at < ? OR seq < ?) "
            args += [float(at), float(at), int(seq)]
        rows = self._all(sql + "ORDER BY at DESC, seq DESC LIMIT ?", (*args, limit))
        return [_message_row(r) for r in rows]

    def replies_below(self, chat_id: str, position: int, seq: int, since: float) -> List[dict]:
        """The threads' replies said at since or later that stand before (position, seq), newest first: outside a topic
        chat a reply may have been given an older message's position."""
        rows = self._all("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? AND position > 0 "
                         "AND position <= ? AND (position < ? OR seq < ?) AND root_id != '' AND at >= ? "
                         "ORDER BY at DESC, seq DESC", (chat_id, int(position), int(position), int(seq), float(since)))
        return [_message_row(r) for r in rows]

    def thread_messages(self, chat_id: str, root_id: str, limit: int, *, by_time: bool = False,
                        before: Optional[Tuple[float, int]] = None) -> List[dict]:
        """The thread rooted at root_id (its root first), the newest limit messages, oldest first. by_time: by when they
        were said, not by their place in the chat: replies share one, and one read back late was stored after newer
        ones; before (at, seq): of those said before it. Asked for by one of its replies (some were filed under it while
        the first message was not to be had), it is the thread that reply is in."""
        rows = self._thread_rows(chat_id, root_id, limit, by_time, before)
        r = self._one("SELECT root_id FROM messages WHERE chat_id = ? AND id = ? AND root_id NOT IN ('', id)",
                      (chat_id, root_id))
        if r is None:
            return rows
        when = lambda m: float(m.get("at") or 0) or float(m.get("received") or 0)  # noqa: E731  (as _WHEN)
        both = {m["seq"]: m for m in rows + self._thread_rows(chat_id, str(r["root_id"]), limit, by_time, before)}
        return sorted(both.values(), key=lambda m: (when(m) if by_time else m["position"], m["seq"]))[-limit:]

    def _thread_rows(self, chat_id: str, root_id: str, limit: int, by_time: bool,
                     before: Optional[Tuple[float, int]]) -> List[dict]:
        if by_time:
            at, seq = before if before is not None else (math.inf, 0)
            until = f"AND ({_WHEN} < ? OR ({_WHEN} = ? AND seq < ?)) "
            rows = self._all(
                "SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE seq IN ("
                "SELECT seq FROM (SELECT seq FROM messages INDEXED BY messages_chat_root_pos WHERE chat_id = ? "
                f"AND root_id = ? {until}ORDER BY {_WHEN} DESC, seq DESC LIMIT ?) "
                f"UNION SELECT seq FROM messages WHERE chat_id = ? AND id = ? {until}) "
                f"ORDER BY {_WHEN} DESC, seq DESC LIMIT ?",
                (chat_id, root_id, at, at, seq, limit, chat_id, root_id, at, at, seq, limit),
            )
            return [_message_row(r) for r in reversed(rows)]
        rows = self._all(  # the newest replies through their index (limited there), then the root by id
            "SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE seq IN ("
            "SELECT seq FROM (SELECT seq FROM messages INDEXED BY messages_chat_root_pos WHERE chat_id = ? "
            "AND root_id = ? ORDER BY position DESC, seq DESC LIMIT ?) "
            "UNION SELECT seq FROM messages WHERE chat_id = ? AND id = ?) "
            "ORDER BY position DESC, seq DESC LIMIT ?",
            (chat_id, root_id, limit, chat_id, root_id, limit),
        )
        return [_message_row(r) for r in reversed(rows)]

    def inbox_rows(self, chat_id: str, limit: int = 60) -> List[dict]:
        """The recent inbox rows and, if still unanswered, the older @me displaced by chatter."""
        return self.inbox_rows_many([chat_id], limit)[chat_id]

    def inbox_rows_many(self, chat_ids: Iterable[str], limit: int = 60) -> Dict[str, List[dict]]:
        """Batch bounded index seeks even for chats with very long histories."""
        ids = list(dict.fromkeys(chat_ids))
        out: Dict[str, List[dict]] = {cid: [] for cid in ids}

        def spoke(rows: List[dict], cid: str) -> bool:
            """The user wrote here, where it may settle an older @: in the main stream, or in a thread of one of these
            lines. What they said in another thread stands at a place of the main stream too, and settles none of it."""
            mine = [r for r in rows if r["mine"] and r["type"] != "SYSTEM"]
            here = {r["id"] for r in rows} if mine else ()
            return any(not r["root_id"] or r["root_id"] in here for r in mine) or bool(
                mine and self._one("SELECT 1 FROM chats WHERE id = ? AND topic = 1", (cid,)))

        def order(r) -> tuple:
            # A thread reply can share a position with its root.
            return (int(r["position"]), float(r["at"] or 0), int(r["seq"]))

        for offset in range(0, len(ids), 200):  # below SQLite's compound SELECT and bind limits
            batch = ids[offset:offset + 200]
            recent = ("SELECT * FROM (SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE chat_id = ? "
                      "ORDER BY position DESC, at DESC, seq DESC LIMIT ?)")
            for r in self._all(" UNION ALL ".join([recent] * len(batch)), [v for cid in batch for v in (cid, limit)]):
                out[r["chat_id"]].append(_message_row(r))
            recover = {}
            for cid in batch:
                rows = out[cid]
                rows.sort(key=order)
                if rows and len(rows) == limit and not spoke(rows, cid):
                    recover[cid] = min(map(order, rows))
            if not recover:
                continue

            bounds = self._all(
                "WITH wanted(id) AS (VALUES " + ",".join(["(?)"] * len(recover)) + ") "
                "SELECT m.chat_id, m.position, m.at, m.seq FROM wanted JOIN messages m ON m.seq = ("
                "SELECT seq FROM messages INDEXED BY messages_chat_mine WHERE chat_id = wanted.id "
                "AND mine = 1 AND type != 'SYSTEM' "
                "AND (root_id = '' OR EXISTS (SELECT 1 FROM chats WHERE id = wanted.id AND topic = 1)) "
                "ORDER BY position DESC, at DESC, seq DESC LIMIT 1)", recover)
            lows = {r["chat_id"]: order(r) for r in bounds}
            mentions = ("SELECT * FROM (SELECT " + _MESSAGE_COLUMNS + " FROM messages AS m INDEXED BY messages_chat_at_me "
                        "WHERE chat_id = ? AND at_me = 1 AND mine = 0 AND position <= ? AND position >= ? "
                        "AND NOT EXISTS (SELECT 1 FROM messages AS a WHERE a.chat_id = m.chat_id AND a.mine = 1 "
                        "AND a.type != 'SYSTEM' AND a.blocked = 0 "
                        "AND a.root_id = CASE WHEN m.root_id != '' THEN m.root_id ELSE m.id END AND a.at >= m.at) "
                        "ORDER BY position DESC, at DESC, seq DESC LIMIT 20)")
            args = []
            for cid, first in recover.items():
                args.extend((cid, first[0], max(lows.get(cid, (-1,))[0], 0)))
            best = {}
            for r in self._all(" UNION ALL ".join([mentions] * len(recover)), args):
                cid, pos = r["chat_id"], order(r)
                if lows.get(cid, (-1, -1.0, -1)) < pos < recover[cid] and (cid not in best or pos > order(best[cid])):
                    best[cid] = r
            for cid, r in best.items():
                out[cid].insert(0, _message_row(r))
        return out

    def messages_after(self, chat_id: str, position: int, limit: int, *, heads: bool = False) -> List[dict]:
        """Up to limit messages after position, oldest first. heads: those outside threads."""
        rows = self._all("SELECT " + _MESSAGE_COLUMNS + " FROM messages " + (_HEADS if heads else "WHERE ") +
                         "chat_id = ? AND position > ? ORDER BY position, seq LIMIT ?",
                         (chat_id, int(position), limit))
        return [_message_row(r) for r in rows]

    def history_rows(self, chat_id: str, *, older_than: Optional[tuple] = None, newer_than: Optional[tuple] = None,
                     inclusive: bool = False, limit: int) -> List[dict]:
        """Up to limit lines of chat that may be archivable (_ARCHIVABLE: no system lines, not visibly empty), oldest
        first by (when, seq), each with its key as "_key": the newest ones older than older_than (up to it with
        inclusive; the newest of all when both bounds are None), or the oldest ones newer than newer_than. A bound
        is a (when, seq) pair; when is the line's time, or the time it came in when it has none."""
        sql, args = history_sql(chat_id, older_than, newer_than, inclusive, limit)
        rows = self._all(sql, args)
        out = []
        for r in rows:
            d = _message_row(r)
            d["_key"] = (float(d.pop("_when") or 0), int(d["seq"]))
            out.append(d)
        return out if newer_than is not None else out[::-1]

    def position_rows(self, chat_id: str, position: int) -> List[dict]:
        """chat's lines at this position, oldest first by (when, seq), each with its key as "_key" (history_rows')."""
        rows = self._all("SELECT " + _MESSAGE_COLUMNS + ", " + _WHEN + " AS _when FROM messages "
                         "WHERE chat_id = ? AND position = ? ORDER BY _when, seq", (chat_id, int(position)))
        out = []
        for r in rows:
            d = _message_row(r)
            d["_key"] = (float(d.pop("_when") or 0), int(d["seq"]))
            out.append(d)
        return out

    def message_counts(self) -> Dict[str, int]:
        """How many messages (not system lines) each chat has stored."""
        rows = self._all("SELECT chat_id, COUNT(*) AS n FROM messages WHERE type != 'SYSTEM' GROUP BY chat_id")
        return {r["chat_id"]: int(r["n"] or 0) for r in rows}

    def archive_rows(self, after_seq: int, limit: int) -> List[dict]:
        rows = self._all("SELECT " + _MESSAGE_COLUMNS + " FROM messages WHERE seq > ? ORDER BY seq LIMIT ?", (after_seq, limit))
        return [_message_row(r) for r in rows]

    def message_count(self) -> int:
        r = self._one("SELECT COUNT(*) AS n FROM messages")
        return int(r["n"]) if r else 0

    # ---- message retention ----

    def observe_message_retention(self, now: Optional[float] = None) -> float:
        """Remember when retention was enabled, even if archiving never starts."""
        started = self.meta_get(_RETENTION_STARTED_AT)
        if started:
            return float(started)
        now = time.time() if now is None else now

        def start(db):
            db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (_RETENTION_STARTED_AT, str(now)))
            return float(db.execute("SELECT value FROM meta WHERE key = ?", (_RETENTION_STARTED_AT,)).fetchone()[0])

        return self._tx(start, count=False)

    def reset_message_retention(self) -> None:
        if self.meta_get(_RETENTION_STARTED_AT):
            self.meta_delete(_RETENTION_STARTED_AT)

    @staticmethod
    def _archive_progress(db) -> tuple:
        meta = dict(db.execute("SELECT key, value FROM meta WHERE key IN (?, ?, ?, ?)",
                               (_ARCHIVE_ACK, _ARCHIVE_REPLAY, _ARCHIVE_ACK_AT, _LEGACY_ARCHIVE_READ)).fetchall())
        if _ARCHIVE_ACK not in meta and _LEGACY_ARCHIVE_READ in meta:
            # The earlier retention setting stored the most recent incoming cursor and poll time together.
            seq, _, at = meta[_LEGACY_ARCHIVE_READ].partition(":")
            try:
                return int(seq), None, float(at)
            except ValueError:
                pass
        return (int(meta[_ARCHIVE_ACK]) if _ARCHIVE_ACK in meta else None,
                int(meta[_ARCHIVE_REPLAY]) if _ARCHIVE_REPLAY in meta else None,
                float(meta[_ARCHIVE_ACK_AT]) if _ARCHIVE_ACK_AT in meta else None)

    def acknowledge_message_archive(self, after: int, now: Optional[float] = None) -> None:
        """The incoming cursor confirms delivery. The next cursor offered in an answer does not."""
        now = time.time() if now is None else now

        def acknowledge(db):
            ack, replay, changed_at = self._archive_progress(db)
            if after == (ack if replay is None else replay) and changed_at is not None:
                return  # a poll with the same message cursor does not keep it active
            values = [(_ARCHIVE_ACK_AT, str(now)), (_ARCHIVE_ACK, str(after if ack is None else max(ack, after)))]
            if ack is not None and after < ack:
                # Keep the high-water mark, but protect the rows the hub has yet to read again.
                values.append((_ARCHIVE_REPLAY, str(after)))
            elif replay is not None:
                db.execute("DELETE FROM meta WHERE key = ?", (_ARCHIVE_REPLAY,))
            db.executemany("INSERT INTO meta (key, value) VALUES (?, ?) "
                           "ON CONFLICT(key) DO UPDATE SET value = excluded.value", values)

        self._tx(acknowledge, count=False)

    @staticmethod
    def _pruned_position(db, chat_id: str) -> Optional[int]:
        row = db.execute("SELECT value FROM meta WHERE key = ?", (_PRUNED_POSITION + chat_id,)).fetchone()
        return int(row[0]) if row is not None else None

    def pruned_position(self, chat_id: str) -> Optional[int]:
        """The newest position removed from this chat, inclusive."""
        with self._read_lock:
            return self._pruned_position(self._reader, chat_id)

    def position_after_prune(self, chat_id: str, position: int) -> Optional[tuple]:
        """For an old bare history cursor, find the first retained position after it."""
        with self._read_lock:
            floor = self._pruned_position(self._reader, chat_id)
            if floor is None or position > floor:
                return None
            row = self._reader.execute(f"SELECT {_WHEN} AS _when, seq FROM messages WHERE chat_id = ? AND position > ? "
                                       "ORDER BY position, _when, seq LIMIT 1", (chat_id, position)).fetchone()
            return (row[0], row[1] - 1) if row is not None else None

    def prune_messages(self, retention_days: int, now: Optional[float] = None, stopping=lambda: False) -> int:
        """Prune old rows below each chat's cut in batches, using recent archive progress if available."""
        if retention_days <= 0 or stopping():
            return 0
        now = time.time() if now is None else now
        cutoff = now - retention_days * _DAY
        grace = now - GRACE_RECEIVED
        started_at = self.observe_message_retention(now)
        if self._one("SELECT 1 FROM meta WHERE key = ? AND NOT EXISTS (SELECT 1 FROM meta WHERE key = ?)",
                     (_ARCHIVE_ACK, _ARCHIVE_ACK_AT)):
            # An older store has an acknowledgement but no timestamp. Start observing it today.
            self._tx(lambda db: db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                                           (_ARCHIVE_ACK_AT, str(now))), count=False)
        active_since = now - ARCHIVE_STALE_DAYS * _DAY
        total = 0
        for chat in self._all("SELECT DISTINCT chat_id FROM messages"):
            cid = chat[0]

            def batch(db):
                nth = db.execute("SELECT position FROM messages WHERE chat_id = ? "
                                 "ORDER BY position DESC, seq DESC LIMIT 1 OFFSET ?", (cid, RETAIN_PER_CHAT - 1)).fetchone()
                if nth is None:
                    return 0
                ack, replay, changed_at = self._archive_progress(db)
                active = (started_at if changed_at is None else changed_at) > active_since
                if active and ack is None:
                    return 0
                recent = db.execute(f"SELECT MIN(position) FROM messages WHERE chat_id = ? AND {_WHEN} >= ?",
                                    (cid, cutoff)).fetchone()[0]
                cut = nth[0] if recent is None else min(recent, nth[0])
                if active:
                    rule, bound = "seq <= ?", ack if replay is None else replay
                else:
                    rule, bound = f"{_WHEN} < ?", cutoff
                rows = db.execute("SELECT seq, id, position, at FROM messages WHERE chat_id = ? AND position < ? "
                                  f"AND received < ? AND {rule} ORDER BY position, seq LIMIT ?",
                                  (cid, cut, grace, bound, BATCH)).fetchall()
                if not rows:
                    return 0
                db.executemany("DELETE FROM markdown WHERE chat_id = ? AND id = ?", ((cid, r["id"]) for r in rows))
                db.executemany("DELETE FROM messages WHERE seq = ?", ((r["seq"],) for r in rows))
                db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                           "value = excluded.value WHERE CAST(value AS INTEGER) < CAST(excluded.value AS INTEGER)",
                           (_PRUNED_POSITION + cid, str(rows[-1]["position"])))
                # up to when what went was said, whatever its place: a reply read back later is told by its time
                said = max((float(r["at"] or 0) for r in rows), default=None)
                if said is not None:
                    db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                               "value = excluded.value WHERE CAST(value AS REAL) < CAST(excluded.value AS REAL)",
                               (_PRUNED_UNTIL + cid, repr(said)))
                return len(rows)

            while not stopping():
                deleted = self._tx(batch, chat_ids=(cid,))
                total += deleted
                if deleted < BATCH:
                    break
            if stopping():
                return total

        with self._lock:
            if not stopping():
                if self._db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                    self._db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    self._db.execute("VACUUM")
                    self._retention_checkpoint = True
                else:
                    self._db.execute("PRAGMA incremental_vacuum").fetchall()
                if self._retention_checkpoint:
                    busy, _, _ = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    self._retention_checkpoint = bool(busy)
        return total

    # ---- names ----

    def put_name(self, user_id: str, name: str, chat_id: str = "", now: Optional[float] = None) -> None:
        if not user_id or not name:
            return
        now = now or time.time()
        self._tx(
            lambda db: db.execute(
                "INSERT INTO names (user_id, chat_id, name, updated) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, chat_id) DO UPDATE SET name = excluded.name, updated = excluded.updated",
                (user_id, chat_id or "", name, now),
            ),
            chat_ids=(),
        )

    def name(self, user_id: str, chat_id: str = "", *, here_only: bool = False) -> str:
        """here_only: the name in that chat or none, never another chat's (a nickname, a remark of the user's)."""
        if not user_id:
            return ""
        if chat_id:
            r = self._one("SELECT name FROM names WHERE user_id = ? AND chat_id = ?", (user_id, chat_id))
            if r:
                return r["name"]
        if here_only:
            return ""
        r = self._one("SELECT name FROM names WHERE user_id = ? ORDER BY chat_id = '' DESC, updated DESC LIMIT 1", (user_id,))
        return r["name"] if r else ""

    # ---- the one answer of an automatic reply's request ----

    def answer_take(self, chat_id: str, request_id: str, holder: str, over: Iterable[str] = (),
                    now: Optional[float] = None) -> Optional[str]:
        """The one answer an automatic reply's request (an @ of the user) may get, taken for holder: "draft" (a
        confirmation card quotes it), "sent:<journal key>" (that card approved), "reply:<journal key>" (the run's own
        reply). None when holder has it now (it had it, nobody had, or the one who had is in over); else who has it.
        Kept ANSWER_KEEP after its last change."""
        ok, before = self.answer_claim(chat_id, request_id, holder, over, now)
        return None if ok else before

    def answer_claim(self, chat_id: str, request_id: str, holder: str, over: Iterable[str] = (),
                     now: Optional[float] = None) -> Tuple[bool, Optional[str]]:
        """answer_take, saying who held it before: (taken, the holder before: None when nobody did), so a send that
        surely did not go out gives it back to just that (answer_give)."""
        now = now or time.time()
        over = tuple(over)

        def run(db):
            db.execute("DELETE FROM auto_answers WHERE updated < ?", (now - ANSWER_KEEP,))
            r = db.execute("SELECT holder FROM auto_answers WHERE chat_id = ? AND request_id = ?",
                           (chat_id, request_id)).fetchone()
            if r is None:
                db.execute("INSERT INTO auto_answers (chat_id, request_id, holder, updated) VALUES (?, ?, ?, ?)",
                           (chat_id, request_id, holder, now))
                return True, None
            if r[0] == holder:
                return True, holder
            if r[0] in over:
                db.execute("UPDATE auto_answers SET holder = ?, updated = ? WHERE chat_id = ? AND request_id = ?",
                           (holder, now, chat_id, request_id))
                return True, r[0]
            return False, r[0]

        return self._tx(run, count=False)

    def answer_holder(self, chat_id: str, request_id: str) -> Optional[str]:
        """Who holds the one answer of an automatic reply's request (answer_take), None when nobody does."""
        r = self._one("SELECT holder FROM auto_answers WHERE chat_id = ? AND request_id = ?", (chat_id, request_id))
        return r["holder"] if r else None

    def answer_give(self, chat_id: str, request_id: str, holder: str, back: Optional[str] = None) -> None:
        """holder's answer given up (it surely did not go out): to back, or to nobody (None)."""
        def run(db):
            if back is None:
                db.execute("DELETE FROM auto_answers WHERE chat_id = ? AND request_id = ? AND holder = ?",
                           (chat_id, request_id, holder))
            else:
                db.execute("UPDATE auto_answers SET holder = ?, updated = ? WHERE chat_id = ? AND request_id = ? "
                           "AND holder = ?", (back, time.time(), chat_id, request_id, holder))

        self._tx(run, count=False)

    # ---- the send journal ----

    def send_get(self, key: str) -> Optional[dict]:
        r = self._one("SELECT * FROM sends WHERE key = ?", (key,))
        if not r:
            return None
        d = dict(r)
        try:
            d["result"] = json.loads(d["result"] or "{}")
        except ValueError:
            d["result"] = {}
        return d

    def send_claim(self, key: str, kind: str, now: Optional[float] = None) -> bool:
        """Claim key for one send (state sending). False: someone has it already."""
        now = now or time.time()
        return self._tx(
            lambda db: db.execute(
                "INSERT OR IGNORE INTO sends (key, kind, state, result, created, updated) VALUES (?, ?, 'sending', '{}', ?, ?)",
                (key, kind, now, now),
            ).rowcount
            == 1,
            count=False,
        )

    def send_finish(self, key: str, state: str, result: Dict, now: Optional[float] = None) -> None:
        now = now or time.time()
        self._tx(
            lambda db: db.execute(
                "UPDATE sends SET state = ?, result = ?, updated = ? WHERE key = ?",
                (state, json.dumps(result, ensure_ascii=False), now, key),
            ),
            count=False,
        )

    def send_release(self, key: str) -> None:
        """Drop a claim whose send surely did not go out: the same key may try again."""
        self._tx(lambda db: db.execute("DELETE FROM sends WHERE key = ? AND state = 'sending'", (key,)), count=False)

    def sends_interrupted(self, now: Optional[float] = None) -> int:
        """At start: a send still 'sending' was cut off by a crash; it may have gone out."""
        now = now or time.time()
        return self._tx(lambda db: db.execute("UPDATE sends SET state = 'uncertain', updated = ? WHERE state = 'sending'",
                                              (now,)).rowcount, count=False)

    def sends_done(self, prefix: str, since: float) -> List[Tuple[str, dict]]:
        """(key, result) of the sends done since then whose key starts with prefix."""
        rows = self._all("SELECT key, result FROM sends WHERE state = 'done' AND updated >= ? AND substr(key, 1, ?) = ? "
                         "ORDER BY created", (since, len(prefix), prefix))
        out = []
        for r in rows:
            try:
                out.append((r["key"], json.loads(r["result"] or "{}")))
            except ValueError:
                continue
        return out

    def sends_prune(self, before: float, keep: Iterable[str] = ()) -> None:
        # an outbound send's key (outbound.py, "outbound:<request_key>") is the hub's and may come again any time: it
        # stays, so a late repeat is answered from here and never sent a second time (a platform without outbound
        # sends has none). An /agent request's sends ("agent:<run id>:…") stay while the request is kept: what it sent
        # (a reply, its fallback, its timeout notice) is how a later reply knows it was answered, whatever the clock
        # said when this ran. keep: other keys that stay (none so far)
        keep = sorted(set(keep))
        if len(keep) > 500:
            return  # (never so many: nothing pruned this time rather than a statement too long)
        but = " AND key NOT IN (%s)" % ",".join("?" * len(keep)) if keep else ""
        self._tx(lambda db: db.execute(
            "DELETE FROM sends WHERE updated < ? AND state NOT IN ('sending', 'uncertain') "
            "AND key NOT LIKE 'outbound:%' "
            "AND NOT (substr(key, 1, 6) = 'agent:' "
            "AND substr(key, 7, instr(substr(key, 7), ':') - 1) IN (SELECT id FROM runs))" + but,
            (before, *keep)), count=False)

    def sent_any(self, msg_id: str, *, client_id: str = "", account_id: str = "") -> bool:
        """Whether a send of any kind (excluding messaging_ui manual sends) matches msg_id or client_id in
        write_journal (confirmed, uncertain, or pending) or the legacy sends ledger."""
        mid_s = str(msg_id or "").strip()
        cid_s = str(client_id or "").strip()
        if not mid_s and not cid_s:
            return False
        if cid_s:
            if account_id:
                hit = self._one(
                    "SELECT 1 FROM write_journal WHERE account_id = ? AND client_id = ? "
                    "AND state IN ('confirmed', 'uncertain', 'pending') AND source != 'messaging_ui' LIMIT 1",
                    (account_id, cid_s),
                )
            else:
                hit = self._one(
                    "SELECT 1 FROM write_journal WHERE client_id = ? "
                    "AND state IN ('confirmed', 'uncertain', 'pending') AND source != 'messaging_ui' LIMIT 1",
                    (cid_s,),
                )
            if hit is not None:
                return True
        if not mid_s:
            return False
        if account_id:
            wj_hit = self._one(
                "SELECT 1 FROM write_journal WHERE account_id = ? AND result_message_id = ? "
                "AND state IN ('confirmed', 'uncertain', 'pending') AND source != 'messaging_ui' LIMIT 1",
                (account_id, mid_s),
            )
        else:
            wj_hit = self._one(
                "SELECT 1 FROM write_journal WHERE result_message_id = ? "
                "AND state IN ('confirmed', 'uncertain', 'pending') AND source != 'messaging_ui' LIMIT 1",
                (mid_s,),
            )
        if wj_hit is not None:
            return True
        try:
            return self._one("SELECT 1 FROM sends WHERE state = 'done' "
                             "AND json_extract(result, '$.message_ref') = ? LIMIT 1", (mid_s,)) is not None
        except sqlite3.OperationalError:  # an SQLite without JSON
            for r in self._all("SELECT result FROM sends WHERE state = 'done'"):
                try:
                    if json.loads(r["result"]).get("message_ref") == mid_s:
                        return True
                except ValueError:
                    continue
            return False

    def sent_message(self, msg_id: str, kind: str) -> bool:
        """Whether a completed send of this kind returned the service's message ID."""
        if not msg_id:
            return False
        try:
            return self._one("SELECT 1 FROM sends WHERE state = 'done' AND kind = ? "
                             "AND json_extract(result, '$.message_ref') = ? LIMIT 1", (kind, msg_id)) is not None
        except sqlite3.OperationalError:  # an SQLite without JSON
            for r in self._all("SELECT result FROM sends WHERE state = 'done' AND kind = ?", (kind,)):
                try:
                    if json.loads(r["result"]).get("message_ref") == msg_id:
                        return True
                except ValueError:
                    continue
            return False

    # ---- /agent runs ----

    def agent_bindings(self, owner: str) -> List[dict]:
        return [dict(r) for r in self._all("SELECT * FROM agent_bindings WHERE owner = ? ORDER BY chat_id", (owner,))]

    def agent_binding(self, chat_id: str, owner: str) -> Optional[dict]:
        row = self._one("SELECT * FROM agent_bindings WHERE chat_id = ? AND owner = ?", (chat_id, owner))
        return dict(row) if row else None

    def set_agent_binding(self, chat_id: str, owner: str, binding_id: str, machine_id: str, session_id: str,
                          kind: str, title: str) -> None:
        self._tx(lambda db: db.execute(
            "INSERT OR REPLACE INTO agent_bindings (chat_id, owner, id, machine_id, session_id, kind, title) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (chat_id, owner, binding_id, machine_id, session_id, kind, title)), count=False)

    def delete_agent_binding(self, chat_id: str, owner: str, binding_id: str) -> bool:
        return self._tx(lambda db: db.execute("DELETE FROM agent_bindings WHERE chat_id = ? AND owner = ? AND id = ?",
                                               (chat_id, owner, binding_id)).rowcount == 1, count=False)

    def advance_agent_binding(self, binding_id: str, at: float, seq: int) -> None:
        self._tx(lambda db: db.execute("UPDATE agent_bindings SET last_at = ?, last_seq = ? WHERE id = ? "
                                       "AND (last_at, last_seq) < (?, ?)", (at, seq, binding_id, at, seq)), count=False)

    def reserve_agent_binding_send(self, chat_id: str, binding_id: str, at: float, limit: int) -> str:
        """Reserve a send in the rolling hour. Only the first overflow before a slot frees up gets a notice."""
        kind = "agent_binding:" + binding_id  # the same timestamp ledger as the other per-chat quotas

        def reserve(db):
            binding = db.execute("SELECT limit_notice FROM agent_bindings WHERE chat_id = ? AND id = ?",
                                 (chat_id, binding_id)).fetchone()
            if binding is None:
                return "gone"
            used = db.execute("SELECT COUNT(*) FROM guest_quota WHERE chat_id = ? AND kind = ? AND at > ?",
                              (chat_id, kind, at - 3600)).fetchone()[0]
            if used >= limit:
                db.execute("UPDATE agent_bindings SET limit_notice = 1 WHERE chat_id = ?", (chat_id,))
                return "limited" if not binding["limit_notice"] else "silent"
            db.execute("UPDATE agent_bindings SET limit_notice = 0 WHERE chat_id = ?", (chat_id,))
            db.execute("INSERT INTO guest_quota (chat_id, kind, at) VALUES (?, ?, ?)", (chat_id, kind, at))
            db.execute("DELETE FROM guest_quota WHERE at < ?", (at - 3 * 86400,))
            return "ok"

        return self._tx(reserve, count=False)

    def agent_binding_context(self, chat_id: str, after: tuple, before: tuple, limit: int) -> List[dict]:
        # Group and thread positions need not share an order. Use message time with the store sequence as a tie-breaker.
        rows = self._all(f"SELECT {_MESSAGE_COLUMNS} FROM messages INDEXED BY messages_chat_when "
                         f"WHERE chat_id = ? AND {_ARCHIVABLE} AND {_WHEN} BETWEEN ? AND ? "
                         f"AND ({_WHEN}, seq) > (?, ?) AND ({_WHEN}, seq) < (?, ?) "
                         f"ORDER BY {_WHEN} DESC, seq DESC LIMIT ?", (chat_id, after[0], before[0], *after, *before, limit))
        return [_message_row(r) for r in reversed(rows)]

    def run_put(self, run: dict, now: Optional[float] = None) -> bool:
        """Write the run; False (nothing written) for one an account switch wiped."""
        return self._tx(lambda db: self._put_run(db, run, now or time.time()), chat_ids=())

    def _put_run(self, db, run: dict, now: float) -> bool:
        if run["id"] in self._wiped_runs:
            return False
        run["updated"] = now
        data = {k: v for k, v in run.items() if k not in ("id", "chat_id", "request_id", "thread_key", "state", "created", "updated")}
        db.execute(
            """INSERT INTO runs (id, chat_id, request_id, thread_key, state, created, updated, data)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET state = excluded.state, updated = excluded.updated, data = excluded.data,
                 thread_key = excluded.thread_key""",
            (run["id"], run["chat_id"], run["request_id"], run["thread_key"], run["state"], run["created"], now,
             json.dumps(data, ensure_ascii=False)),
        )
        return True

    def run_wiped(self, run_id: str) -> bool:
        """The run was the account's signed in before, wiped by the switch: nothing is said or sent for it."""
        with self._lock:
            return run_id in self._wiped_runs

    @staticmethod
    def _run_row(r: sqlite3.Row) -> dict:
        d = dict(r)
        try:
            data = json.loads(d.pop("data") or "{}")
        except ValueError:
            data = {}
        data.update(d)
        return data

    def run_get(self, run_id: str) -> Optional[dict]:
        r = self._one("SELECT * FROM runs WHERE id = ?", (run_id,))
        return self._run_row(r) if r else None

    def runs_in_state(self, states: Iterable[str]) -> List[dict]:
        states = list(states)
        rows = self._all("SELECT * FROM runs WHERE state IN (%s) ORDER BY created" % ",".join("?" * len(states)), states)
        return [self._run_row(r) for r in rows]

    def runs_cut_off(self) -> List[dict]:
        """The runs a stop may have cut off in the middle of a send (agent.py, settle_cut_off): a reply's place still
        held (reply_holds, or a document's count kept before them), a fallback or a timeout notice claimed. At start,
        before anything else reads a run."""
        try:
            rows = self._all(
                "SELECT * FROM runs WHERE json_extract(data, '$.reply_holds') IS NOT NULL "
                "OR json_extract(data, '$.fallback') = 'claimed' OR json_extract(data, '$.timeout_notice') = 'claimed' "
                "OR (json_extract(data, '$.kind') = 'doc' AND json_extract(data, '$.reply_inflight') > 0)")
        except sqlite3.OperationalError:  # an SQLite without JSON: each kept run read
            rows = self._all("SELECT * FROM runs")
        return [run for run in (self._run_row(r) for r in rows)
                if run.get("reply_holds") or "claimed" in (run.get("fallback"), run.get("timeout_notice"))
                or (run.get("kind") == "doc" and int(run.get("reply_inflight") or 0) > 0)]

    def runs_in_thread(self, chat_id: str, thread_key: str) -> List[dict]:
        rows = self._all("SELECT * FROM runs WHERE chat_id = ? AND thread_key = ? ORDER BY created DESC", (chat_id, thread_key))
        return [self._run_row(r) for r in rows]

    def runs_in_chat(self, chat_id: str, limit: int = 50) -> List[dict]:
        rows = self._all("SELECT * FROM runs WHERE chat_id = ? ORDER BY created DESC LIMIT ?", (chat_id, limit))
        return [self._run_row(r) for r in rows]

    def runs_for_request(self, chat_id: str, message_id: str) -> List[dict]:
        rows = self._all("SELECT * FROM runs WHERE chat_id = ? AND request_id = ?", (chat_id, message_id))
        return [self._run_row(r) for r in rows]

    def sent_by_a_run(self, chat_id: str, msg_id: str) -> bool:
        """Whether a run of the chat (any still kept) sent this message: it is in the run's reply_ids."""
        if not msg_id:
            return False
        try:
            return self._one("SELECT 1 FROM runs, json_each(runs.data, '$.reply_ids') AS r WHERE runs.chat_id = ? "
                             "AND r.value = ? LIMIT 1", (chat_id, msg_id)) is not None
        except sqlite3.OperationalError:  # an SQLite without JSON: each kept run of the chat read
            rows = self._all("SELECT * FROM runs WHERE chat_id = ?", (chat_id,))
            return any(msg_id in (self._run_row(r).get("reply_ids") or []) for r in rows)

    def run_that_sent(self, chat_id: str, msg_id: str) -> Optional[dict]:
        """The run of the chat (any still kept) that sent this message (in its reply_ids), the newest; None."""
        if not msg_id:
            return None
        try:
            r = self._one("SELECT runs.* FROM runs, json_each(runs.data, '$.reply_ids') AS r WHERE runs.chat_id = ? "
                          "AND r.value = ? ORDER BY runs.created DESC LIMIT 1", (chat_id, msg_id))
            return self._run_row(r) if r is not None else None
        except sqlite3.OperationalError:  # an SQLite without JSON: each kept run of the chat read
            rows = [self._run_row(r) for r in self._all("SELECT * FROM runs WHERE chat_id = ? ORDER BY created DESC",
                                                         (chat_id,))]
            return next((r for r in rows if msg_id in (r.get("reply_ids") or [])), None)

    def runs_since(self, since: float, limit: int = 50) -> List[dict]:
        rows = self._all("SELECT * FROM runs WHERE created >= ? ORDER BY created DESC LIMIT ?", (since, limit))
        return [self._run_row(r) for r in rows]

    def chat_gone(self, chat_id: str, now: Optional[float] = None) -> None:
        """The account left or deleted this chat: out of the lists, with its auto-reply and session binding removed."""
        at = now or time.time()

        def run(db):
            # told again (at a start): the first time stays, so a message after it still brings the chat back
            db.execute("INSERT OR IGNORE INTO gone (chat_id, at) VALUES (?, ?)", (chat_id, at))
            db.execute("DELETE FROM autoreply WHERE chat_id = ?", (chat_id,))
            db.execute("DELETE FROM agent_bindings WHERE chat_id = ?", (chat_id,))

        self._tx(run, chat_ids=(chat_id,))

    def is_gone(self, chat_id: str) -> bool:
        """The account left or deleted this chat (chat_gone), and no newer message brought it back."""
        return self._one("SELECT 1 FROM gone WHERE chat_id = ?", (chat_id,)) is not None

    def chats_back(self, latest: Dict[str, float]) -> int:
        """Chats with a message newer than when they went (joined again): back in the lists. How many came back."""
        gone = {r["chat_id"] for r in self._all("SELECT chat_id FROM gone")} if latest else set()
        latest = {c: at for c, at in latest.items() if c in gone}  # nearly always none: no write then
        if not latest:
            return 0
        changed = set()

        def run(db):
            for cid, at in latest.items():
                if db.execute("DELETE FROM gone WHERE chat_id = ? AND at < ?", (cid, at)).rowcount:
                    changed.add(cid)

        self._tx(run, chat_ids=changed)
        return len(changed)

    def chat_ids_named(self, name: str) -> List[str]:
        """The chats (none the account left) with exactly this name."""
        rows = self._all("SELECT id FROM chats WHERE name = ? AND id NOT IN (SELECT chat_id FROM gone) ORDER BY id",
                         (name,))
        return [r["id"] for r in rows]

    # ---- Persona's 渠道 ----

    def channel_msg_put(self, chat_id: str, msg_id: str, direction: str, owner: str = "", placement: str = "",
                        root_id: str = "", ref: str = "", text: str = "", quote: str = "", parent: str = "",
                        unsupported: str = "", state: str = "", now: Optional[float] = None) -> bool:
        """Keep one of the channel's messages (once: False when it was kept already, so it is also the claim). What the
        channel sent ("out") is the channel's even when the send was kept as an echo first."""
        tail = " ON CONFLICT (chat_id, id) DO UPDATE SET dir = 'out', ref = excluded.ref WHERE dir = 'echo'" \
            if direction == "out" else ""
        return self._tx(lambda db: db.execute(
            "INSERT INTO channel_msgs (chat_id, id, dir, owner, placement, root_id, ref, text, quote, parent, unsupported, "
            "state, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)" + (tail or " ON CONFLICT (chat_id, id) DO NOTHING"),
            (chat_id, msg_id, direction, owner or "", placement or "", root_id or "", ref or "", text or "",
             quote or "", parent or "", unsupported or "", state or "", now or time.time())).rowcount == 1, count=False)

    def channel_msg(self, chat_id: str, msg_id: str) -> Optional[dict]:
        r = self._one("SELECT * FROM channel_msgs WHERE chat_id = ? AND id = ?", (chat_id, msg_id))
        return dict(r) if r else None

    def channel_in_pending(self) -> List[dict]:
        """The lines still to hand over, in the order they were taken."""
        return [dict(r) for r in self._all("SELECT * FROM channel_msgs WHERE dir = 'in' AND state = 'pending' ORDER BY seq")]

    def channel_in_set(self, chat_id: str, msg_id: str, state: str) -> bool:
        """A pending line's end (False when it is no longer pending: wiped, or settled already)."""
        return self._tx(lambda db: db.execute(
            "UPDATE channel_msgs SET state = ? WHERE chat_id = ? AND id = ? AND dir = 'in' AND state = 'pending'",
            (state, chat_id, msg_id)).rowcount == 1, count=False)

    def channel_asked_since(self, chat_id: str, since: float, other_than: str = "") -> bool:
        """Whether a question (other than other_than) was first put in the chat after then (by its first piece)."""
        return self._one("SELECT 1 FROM channel_asks WHERE chat_id = ? AND ix != ? GROUP BY ix HAVING MIN(at) > ? LIMIT 1",
                         (chat_id, other_than, since)) is not None

    def channel_ask_first(self, ix: str) -> Optional[float]:
        """When question ix was first put in a chat (None when it is not followed)."""
        r = self._one("SELECT MIN(at) AS at FROM channel_asks WHERE ix = ?", (ix,))
        return float(r["at"]) if r and r["at"] is not None else None

    def channel_mark_here(self, chat_id: str, line_id: str, until: float) -> None:
        """A line handed over (or on its way) may answer the questions open in the chat that were put there before it
        came: marked with it, unless a line before it may have answered them already (handed, or on its way)."""
        self._tx(lambda db: db.execute(
            "UPDATE channel_asks SET here = ? WHERE chat_id = ? AND state = 'open' AND at <= ? AND (here = '' OR here NOT IN "
            "(SELECT id FROM channel_msgs WHERE chat_id = channel_asks.chat_id AND dir = 'in' "
            "AND state IN ('pending', 'handed')))", (line_id, chat_id, until)), count=False)

    def channel_forget_pending(self) -> int:
        """Signed out: the lines not handed over yet go nowhere."""
        return self._tx(lambda db: db.execute(
            "UPDATE channel_msgs SET state = 'expired' WHERE dir = 'in' AND state = 'pending'").rowcount, count=False)

    def channel_ref_bind(self, key: str, owner: str, now: Optional[float] = None) -> str:
        """The account key was first tried under (this one, when it is new)."""
        def run(db):
            db.execute("INSERT OR IGNORE INTO channel_refs (key, owner, at) VALUES (?, ?, ?)", (key, owner, now or time.time()))
            return db.execute("SELECT owner FROM channel_refs WHERE key = ?", (key,)).fetchone()["owner"]

        return self._tx(run, count=False)

    def channel_ask_put(self, ix: str, ref: str, chat_id: str, message_id: str, now: Optional[float] = None) -> bool:
        """Follow a question's piece (once: False when it was followed already)."""
        return self._tx(lambda db: db.execute(
            "INSERT OR IGNORE INTO channel_asks (ix, ref, chat_id, message_id, at) VALUES (?, ?, ?, ?, ?)",
            (ix, ref, chat_id, message_id or "", now or time.time())).rowcount == 1, count=False)

    def channel_ask(self, ix: str, ref: str) -> Optional[dict]:
        r = self._one("SELECT * FROM channel_asks WHERE ix = ? AND ref = ?", (ix, ref))
        return dict(r) if r else None

    def channel_ask_state(self, ix: str, ref: str) -> str:
        r = self.channel_ask(ix, ref)
        return r["state"] if r else ""

    def channel_asks_open(self, chat_id: Optional[str] = None) -> List[dict]:
        """The questions not known to have ended (of one chat, or all), the oldest first."""
        if chat_id is None:
            rows = self._all("SELECT * FROM channel_asks WHERE state = 'open' ORDER BY at, ix, ref")
        else:
            rows = self._all("SELECT * FROM channel_asks WHERE state = 'open' AND chat_id = ? ORDER BY at, ix, ref",
                             (chat_id,))
        return [dict(r) for r in rows]

    def channel_ask_set(self, ix: str, ref: str, **fields) -> bool:
        """Update an open question (seen, raised, machine_id, session_id, here, state, ended); False when it is no longer
        open."""
        cols = [k for k in ("seen", "raised", "machine_id", "session_id", "here", "tries", "state", "ended") if k in fields]
        if not cols:
            return False
        sql = "UPDATE channel_asks SET %s WHERE ix = ? AND ref = ? AND state = 'open'" % ", ".join(
            "%s = ?" % k for k in cols)
        return self._tx(lambda db: db.execute(sql, [fields[k] for k in cols] + [ix, ref]).rowcount == 1, count=False)

    def channel_ask_end(self, ix: str, ref: str, state: str) -> None:
        """How a question being taken back ended."""
        self._tx(lambda db: db.execute("UPDATE channel_asks SET state = ? WHERE ix = ? AND ref = ?", (state, ix, ref)),
                 count=False)

    def channel_restart(self, fresh_since: float, now: Optional[float] = None) -> None:
        """At the start: a question cut off while being taken back is looked at again; a line not handed over is
        handed over still if it is fresh, else let go."""
        def run(db):
            db.execute("UPDATE channel_asks SET state = 'open' WHERE state = 'recalling'")
            db.execute("UPDATE channel_msgs SET state = 'expired' WHERE dir = 'in' AND state = 'pending' AND at < ?",
                       (fresh_since,))

        self._tx(run, count=False)

    def channel_prune(self, before: float, refs_before: float) -> None:
        def run(db):
            db.execute("DELETE FROM channel_msgs WHERE at < ? AND state != 'pending'", (before,))
            db.execute("DELETE FROM channel_asks WHERE at < ?", (before,))
            db.execute("DELETE FROM channel_refs WHERE at < ?", (refs_before,))  # as long as the send journal keeps one

        self._tx(run, count=False)

    def autoreply_chats(self) -> List[str]:
        return [r["chat_id"] for r in self._all("SELECT chat_id FROM autoreply ORDER BY at")]

    def autoreply_set(self, chat_id: str, on: bool, now: Optional[float] = None) -> None:
        if on:
            self._tx(lambda db: db.execute("INSERT OR IGNORE INTO autoreply (chat_id, at) VALUES (?, ?)",
                                           (chat_id, now or time.time())), chat_ids=())
        else:
            self._tx(lambda db: db.execute("DELETE FROM autoreply WHERE chat_id = ?", (chat_id,)), chat_ids=())

    def runs_prune(self, before: float, keep: int, protect=()) -> None:
        """Forget runs older than before, and all but the newest keep; never one still starting or running, nor one
        in protect (a request a newer one still waits on)."""
        spare = sorted({p for p in protect if p})
        extra = (" AND id NOT IN (%s)" % ",".join("?" * len(spare))) if spare else ""

        def run(db):
            old = "created < ? AND state NOT IN ('starting', 'running')" + extra
            many = "id NOT IN (SELECT id FROM runs ORDER BY created DESC LIMIT ?) AND state NOT IN ('starting', 'running')" + extra
            ids = [r["id"] for r in db.execute("SELECT id FROM runs WHERE " + old, (before, *spare)).fetchall()]
            db.execute("DELETE FROM runs WHERE " + old, (before, *spare))
            ids += [r["id"] for r in db.execute("SELECT id FROM runs WHERE " + many, (keep, *spare)).fetchall()]
            db.execute("DELETE FROM runs WHERE " + many, (keep, *spare))
            return ids

        with self._lock:  # remembered a day: an account switch meanwhile counts them wiped too (run_put, run_wiped)
            now = time.time()
            for rid in [r for r, at in self._pruned_runs.items() if now - at > 86400.0]:
                del self._pruned_runs[rid]
            for rid in self._tx(run, chat_ids=()):
                self._pruned_runs[rid] = now

    def run_count(self) -> int:
        r = self._one("SELECT COUNT(*) AS n FROM runs")
        return int(r["n"]) if r else 0

    # ---- handled-once keys ----

    def seen_has(self, key: str) -> bool:
        return self._one("SELECT 1 FROM seen WHERE key = ?", (key,)) is not None

    def seen_add(self, key: str, now: Optional[float] = None) -> bool:
        """Record key; False when it was recorded already (the thing was handled)."""
        now = now or time.time()
        return self._tx(lambda db: db.execute("INSERT OR IGNORE INTO seen (key, at) VALUES (?, ?)", (key, now)).rowcount == 1,
                        count=False)

    def seen_prune(self, before: float) -> None:
        self._tx(lambda db: db.execute("DELETE FROM seen WHERE at < ?", (before,)), count=False)

    # ---- guest quota ----

    def quota_backfill(self) -> None:
        """Once: the guest runs still kept count in the new ledger (so an upgrade never resets a group's quota)."""
        def run(db):
            if db.execute("SELECT 1 FROM meta WHERE key = 'guest_quota_backfilled'").fetchone():
                return
            since = time.time() - 3 * 86400
            for r in db.execute("SELECT chat_id, created, data FROM runs WHERE created >= ?", (since,)).fetchall():
                try:
                    kind = json.loads(r["data"] or "{}").get("kind")
                except ValueError:
                    kind = None
                if kind in ("auto", "doc"):
                    db.execute("INSERT INTO guest_quota (chat_id, kind, at) VALUES (?, ?, ?)",
                               (r["chat_id"], kind, r["created"]))
            db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('guest_quota_backfilled', '1')")

        self._tx(run, count=False)

    def quota_add(self, chat_id: str, kind: str, at: float) -> None:
        def run(db):
            db.execute("INSERT INTO guest_quota (chat_id, kind, at) VALUES (?, ?, ?)", (chat_id, kind, at))
            db.execute("DELETE FROM guest_quota WHERE at < ?", (at - 3 * 86400,))

        self._tx(run, count=False)

    def quota_count(self, chat_id: str, kind: str, since: float) -> int:
        r = self._one("SELECT COUNT(*) AS n FROM guest_quota WHERE chat_id = ? AND kind = ? AND at >= ?",
                      (chat_id, kind, since))
        return int(r["n"]) if r else 0

    def quota_reserve(self, chat_id: str, kind: str, at: float, limits: list, run: dict) -> tuple:
        """Reserve once across all rolling windows and save the run's reservation in the same transaction."""
        def reserve(db):
            for seconds, limit in limits:
                # The window remains full until the oldest admission that would restore capacity expires.
                admissions = db.execute(
                    "SELECT at FROM guest_quota WHERE chat_id = ? AND kind = ? AND at > ? ORDER BY at DESC LIMIT ?",
                    (chat_id, kind, at - seconds, limit)).fetchall()
                if len(admissions) == limit:
                    oldest = admissions[-1]["at"]
                    notice = (chat_id, "%s:notice:%d" % (kind, seconds), oldest)
                    sent = db.execute("SELECT 1 FROM guest_quota WHERE chat_id = ? AND kind = ? AND at = ?",
                                      notice).fetchone()
                    if not sent:
                        db.execute("INSERT INTO guest_quota (chat_id, kind, at) VALUES (?, ?, ?)", notice)
                    return ("silent" if sent else "limited"), seconds, limit, oldest + seconds
            if not self._put_run(db, run, at):
                return "gone", 0, 0, 0
            db.execute("INSERT INTO guest_quota (chat_id, kind, at) VALUES (?, ?, ?)", (chat_id, kind, at))
            db.execute("DELETE FROM guest_quota WHERE at < ?", (at - 3 * 86400,))
            return "ok", 0, 0, 0

        return self._tx(reserve, chat_ids=())

    def wipe_account_data(self, owner: str = "", *, forbid_wipe: bool = False) -> None:
        """Forget the chats of the account signed in before (another one signed in). Message seqs keep growing, so
        the hub's archive cursor stays valid. The send journal stays: request ids are the hub's. owner: the account
        the store is for from now on, written in the same transaction."""
        if forbid_wipe:
            raise RuntimeError("wipe_account_data is forbidden in strict external mode")

        def run(db):
            # Refuse implicit account-switch wipes whenever ANY strict_no_wipe account lock exists in this shared data dir.
            strict_locks = db.execute(
                "SELECT backend_id, core_account_id, remote_user_id FROM account_locks WHERE strict_no_wipe = 1"
            ).fetchall()
            if strict_locks:
                locked_ids = {
                    str(r["core_account_id"] or "") for r in strict_locks if str(r["core_account_id"] or "")
                } | {
                    str(r["remote_user_id"] or "") for r in strict_locks if str(r["remote_user_id"] or "")
                }
                if not owner or not locked_ids or owner not in locked_ids:
                    raise RuntimeError(
                        "wipe_account_data refused: strict account lock exists (%s); "
                        "use a separate data directory or explicit migration" % (", ".join(sorted(locked_ids)) or "locked")
                    )
            runs = [r["id"] for r in db.execute("SELECT id FROM runs").fetchall()]
            # the groups marked for 自动代答 and who is a person were the old account's choices and knowledge
            for table in ("chats", "messages", "names", "runs", "seen", "autoreply", "people", "guest_quota", "gone", "agent_bindings",
                          "channel_msgs", "channel_asks", "avatars", "mutes", "markdown", "open_ids", "snapshots",
                          "owner_reactions", "owner_reads", "reaction_updates", "catchup_progress", "auto_answers",
                          "read_states"):
                db.execute("DELETE FROM " + table)
            db.execute("DELETE FROM dismissed WHERE key LIKE 'chat:%'")  # its chats' 处理完 (and 恢复) marks
            # its history marks, and its name (the next one's is written next, when it has one)
            db.execute("DELETE FROM meta WHERE key IN ('initial_history_done', 'caught_up_at', 'catchup_before', "
                       "'catchup_alive', 'last_live_at', 'catchup_list_cutoff', 'render_version', "
                       "'account_name', 'catchup_owed', 'missed_ats', 'catchup_unfinished', 'auto_thread_cards')")
            db.execute("DELETE FROM meta WHERE key GLOB ? OR key GLOB ? OR key GLOB ?",
                       (_PRUNED_POSITION + "*", _PRUNED_SAID + "*", _PRUNED_UNTIL + "*"))
            db.execute("DELETE FROM meta WHERE key GLOB 'agent_conv:*'")  # its routes' shared conversations (agent.py)
            if owner:
                db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('account_id', ?)", (owner,))
            return runs

        with self._lock:  # no run_put between the wipe and the ids it took out
            before = self.changes
            self._wiped_runs.update(self._tx(run))
            if self.changes == before:  # an empty wipe still starts a new generation
                with self._chat_lock:
                    self._invalidate_chats()
            self.snapshot_scope = (self.snapshot_scope[0] + 1, owner or self.snapshot_scope[1])
            self._wiped_runs.update(self._pruned_runs)  # pruned lately: a thread may still hold one of those too
            self._pruned_runs.clear()

    # ---- Phase 2A: account locks, backend-scoped sync watermarks, origins, tombstones & search cursors ----

    def clear_mutes(self) -> None:
        """Invalidate cached group mute states (called when switching backends so stale caches cannot bypass fail-closed)."""
        self._tx(lambda db: db.execute("DELETE FROM mutes"), count=False)

    def backfill_blocked_tombstones(self, account_id: str, now: Optional[float] = None) -> int:
        """Promote legacy blocked=1 message rows into message_tombstones so pruning never loses their block state."""
        if not account_id:
            return 0
        ts = float(now if now is not None else time.time())

        def run(db):
            rows = db.execute("SELECT chat_id, id, type FROM messages WHERE blocked = 1").fetchall()
            added = 0
            for r in rows:
                state = "recalled" if str(r["type"] or "").upper() == "SYSTEM" else "restricted"
                cur = db.execute(
                    "INSERT OR IGNORE INTO message_tombstones "
                    "(account_id, chat_id, message_id, state, reason, marked_at) VALUES (?, ?, ?, ?, 'legacy_backfill', ?)",
                    (account_id, r["chat_id"], r["id"], state, ts),
                )
                if cur.rowcount == 1:
                    added += 1
            return added

        return self._tx(run, count=False)

    def account_lock_get(self, backend_id: str) -> Optional[dict]:
        r = self._one("SELECT * FROM account_locks WHERE backend_id = ?", (backend_id,))
        return dict(r) if r else None

    def account_locks_all(self) -> List[dict]:
        return [dict(r) for r in self._all("SELECT * FROM account_locks ORDER BY backend_id")]

    def strict_account_locks(self) -> List[dict]:
        return [dict(r) for r in self._all(
            "SELECT * FROM account_locks WHERE strict_no_wipe = 1 ORDER BY backend_id"
        )]

    def account_lock_set(
        self,
        backend_id: str,
        core_account_id: str,
        remote_user_id: str,
        *,
        hub_slot: str = "",
        remote_tenant_id: str = "",
        remote_account_id: str = "",
        session_fingerprint: str = "",
        strict_no_wipe: bool = True,
        now: Optional[float] = None,
    ) -> None:
        ts = float(now if now is not None else time.time())
        new_core = str(core_account_id or "").strip()
        new_remote = str(remote_user_id or "").strip()
        new_slot = str(hub_slot or "").strip()
        new_tenant = str(remote_tenant_id or "").strip()
        new_rem_acct = str(remote_account_id or "").strip()
        lock_dir = os.path.dirname(os.path.abspath(self.path)) if (self.path and self.path != ":memory:") else ""

        def run(db):
            cur = db.execute(
                "SELECT core_account_id, remote_user_id, hub_slot, remote_tenant_id, strict_no_wipe "
                "FROM account_locks WHERE backend_id = ?",
                (backend_id,),
            ).fetchone()
            if cur is not None:
                cur_slot = str(cur["hub_slot"] or "").strip()
                if cur_slot and new_slot and cur_slot != new_slot:
                    raise BackendError(
                        "核心库已锁定账号槽位（%s），禁止覆盖为不同槽位（%s）" % (cur_slot, new_slot),
                        "config",
                    )
                if int(cur["strict_no_wipe"] or 0) == 1:
                    cur_core = str(cur["core_account_id"] or "").strip()
                    if cur_core and new_core and cur_core != new_core:
                        raise BackendError(
                            "核心库已建立严格账号锁（已绑定 %s），禁止覆盖为 %s" % (cur_core, new_core),
                            "config",
                        )
                    cur_remote = str(cur["remote_user_id"] or "").strip()
                    if cur_remote and new_remote and cur_remote != new_remote:
                        raise BackendError(
                            "核心库已建立严格远端账号锁（已绑定 %s），禁止覆盖为 %s" % (cur_remote, new_remote),
                            "config",
                        )
                    cur_tenant = str(cur["remote_tenant_id"] or "").strip()
                    if cur_tenant and new_tenant and cur_tenant != new_tenant:
                        raise BackendError(
                            "核心库已锁定租户（%s），禁止覆盖为不同租户（%s）" % (cur_tenant, new_tenant),
                            "config",
                        )
            db.execute(
                """INSERT INTO account_locks
                   (backend_id, core_account_id, hub_slot, remote_user_id, remote_tenant_id,
                    remote_account_id, session_fingerprint, strict_no_wipe, locked_at, verified_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(backend_id) DO UPDATE SET
                     core_account_id = CASE WHEN account_locks.core_account_id != '' AND account_locks.strict_no_wipe = 1
                                            THEN account_locks.core_account_id ELSE excluded.core_account_id END,
                     hub_slot = CASE WHEN account_locks.hub_slot != '' THEN account_locks.hub_slot ELSE excluded.hub_slot END,
                     remote_user_id = CASE WHEN account_locks.remote_user_id != '' AND account_locks.strict_no_wipe = 1
                                           THEN account_locks.remote_user_id ELSE excluded.remote_user_id END,
                     remote_tenant_id = CASE WHEN account_locks.remote_tenant_id != '' THEN account_locks.remote_tenant_id ELSE excluded.remote_tenant_id END,
                     remote_account_id = CASE WHEN account_locks.remote_account_id != '' THEN account_locks.remote_account_id ELSE excluded.remote_account_id END,
                     session_fingerprint = CASE WHEN excluded.session_fingerprint != '' THEN excluded.session_fingerprint ELSE account_locks.session_fingerprint END,
                     strict_no_wipe = MAX(account_locks.strict_no_wipe, excluded.strict_no_wipe),
                     verified_at = excluded.verified_at""",
                (
                    backend_id, new_core, new_slot, new_remote, new_tenant,
                    new_rem_acct, session_fingerprint or "", int(bool(strict_no_wipe)), ts, ts,
                ),
            )

        with cross_db_lock(lock_dir):
            self._tx(run, count=False)

    def account_lock_delete(self, backend_id: str) -> None:
        self._tx(lambda db: db.execute("DELETE FROM account_locks WHERE backend_id = ?", (backend_id,)), count=False)

    def sync_state_get(self, backend_id: str, account_id: str, scope_type: str, scope_id: str) -> Optional[dict]:
        r = self._one(
            "SELECT backend_id, account_id, scope_type, scope_id, watermark_pos, watermark_at, cursor_json, updated "
            "FROM backend_sync_state WHERE backend_id = ? AND account_id = ? AND scope_type = ? AND scope_id = ?",
            (backend_id, account_id, scope_type, scope_id),
        )
        if not r:
            return None
        d = dict(r)
        try:
            d["cursor"] = json.loads(d.pop("cursor_json") or "{}")
        except ValueError:
            d["cursor"] = {}
        return d

    def sync_state_set(
        self,
        backend_id: str,
        account_id: str,
        scope_type: str,
        scope_id: str,
        *,
        watermark_pos: Optional[int] = None,
        watermark_at: Optional[float] = None,
        cursor: Optional[dict] = None,
        now: Optional[float] = None,
    ) -> None:
        ts = float(now if now is not None else time.time())

        def run(db):
            cur = db.execute(
                "SELECT watermark_pos, watermark_at, cursor_json FROM backend_sync_state "
                "WHERE backend_id = ? AND account_id = ? AND scope_type = ? AND scope_id = ?",
                (backend_id, account_id, scope_type, scope_id),
            ).fetchone()
            pos = int(watermark_pos) if watermark_pos is not None else (int(cur["watermark_pos"]) if cur else 0)
            wat = float(watermark_at) if watermark_at is not None else (float(cur["watermark_at"]) if cur else 0.0)
            cjson = (json.dumps(cursor, ensure_ascii=False, separators=(",", ":"))
                     if cursor is not None else (str(cur["cursor_json"]) if cur else "{}"))
            db.execute(
                """INSERT INTO backend_sync_state
                   (backend_id, account_id, scope_type, scope_id, watermark_pos, watermark_at, cursor_json, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(backend_id, account_id, scope_type, scope_id) DO UPDATE SET
                     watermark_pos = excluded.watermark_pos,
                     watermark_at = excluded.watermark_at,
                     cursor_json = excluded.cursor_json,
                     updated = excluded.updated""",
                (backend_id, account_id, scope_type, scope_id, pos, wat, cjson, ts),
            )

        self._tx(run, count=False)

    def sync_state_list(self, backend_id: str, account_id: str, scope_type: Optional[str] = None) -> List[dict]:
        if scope_type is None:
            rows = self._all(
                "SELECT backend_id, account_id, scope_type, scope_id, watermark_pos, watermark_at, cursor_json, updated "
                "FROM backend_sync_state WHERE backend_id = ? AND account_id = ? ORDER BY scope_type, scope_id",
                (backend_id, account_id),
            )
        else:
            rows = self._all(
                "SELECT backend_id, account_id, scope_type, scope_id, watermark_pos, watermark_at, cursor_json, updated "
                "FROM backend_sync_state WHERE backend_id = ? AND account_id = ? AND scope_type = ? ORDER BY scope_id",
                (backend_id, account_id, scope_type),
            )
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["cursor"] = json.loads(d.pop("cursor_json") or "{}")
            except ValueError:
                d["cursor"] = {}
            out.append(d)
        return out

    def message_origin_get(self, account_id: str, chat_id: str, message_id: str) -> Optional[dict]:
        r = self._one(
            "SELECT * FROM message_origins WHERE account_id = ? AND chat_id = ? AND message_id = ?",
            (account_id, chat_id, message_id),
        )
        return dict(r) if r else None

    def attach_message_origins(self, rows_by_chat: Dict[str, List[dict]], account_id: str = "") -> None:
        """Batch-attach persisted first_origin and security_state from message_origins onto message row dicts.

        Rows without a persisted message_origins entry get first_origin='' (fail-closed in strict own-reply mode).
        """
        acct = str(account_id or self.meta_get("account_id") or "").strip()
        pairs: List[Tuple[str, str]] = []
        row_map: Dict[Tuple[str, str], List[dict]] = {}
        for cid, rows in (rows_by_chat or {}).items():
            for r in rows or ():
                mid = str(r.get("id") or "").strip()
                rcid = str(r.get("chat_id") or cid or "").strip()
                if not rcid or not mid:
                    continue
                k = (rcid, mid)
                if k not in row_map:
                    row_map[k] = []
                    pairs.append(k)
                row_map[k].append(r)
        if not pairs:
            return
        found: Dict[Tuple[str, str], Tuple[str, str]] = {}
        # Query in bounded batches grouped by chat_id to stay well below SQLite variable limits.
        by_chat: Dict[str, List[str]] = {}
        for cid, mid in pairs:
            by_chat.setdefault(cid, []).append(mid)
        for cid, mids in by_chat.items():
            for i in range(0, len(mids), 400):
                part = mids[i:i + 400]
                q = (
                    "SELECT message_id, first_origin, security_state FROM message_origins "
                    "WHERE account_id = ? AND chat_id = ? AND message_id IN (%s)"
                    % ",".join("?" * len(part))
                )
                for rec in self._all(q, [acct, cid] + part):
                    found[(cid, str(rec["message_id"]))] = (
                        str(rec["first_origin"] or ""),
                        str(rec["security_state"] or "normal"),
                    )
        for k, targets in row_map.items():
            fo, sec = found.get(k, ("", "normal"))
            for r in targets:
                r["first_origin"] = fo
                r["security_state"] = sec

    def message_handled_claim(
        self, account_id: str, chat_id: str, message_id: str, purpose: str, outcome: str,
        now: Optional[float] = None,
    ) -> bool:
        ts = float(now if now is not None else time.time())
        return self._tx(
            lambda db: db.execute(
                "INSERT OR IGNORE INTO message_handled "
                "(account_id, chat_id, message_id, purpose, outcome, handled_at) VALUES (?, ?, ?, ?, ?, ?)",
                (account_id, chat_id, message_id, purpose, outcome, ts),
            ).rowcount == 1,
            count=False,
        )

    def message_handled_get(self, account_id: str, chat_id: str, message_id: str, purpose: str) -> Optional[dict]:
        r = self._one(
            "SELECT * FROM message_handled WHERE account_id = ? AND chat_id = ? AND message_id = ? AND purpose = ?",
            (account_id, chat_id, message_id, purpose),
        )
        return dict(r) if r else None

    @staticmethod
    def _recall_epoch_key(account_id: str, chat_id: str) -> str:
        return "recall_epoch:%s:%s" % (str(account_id or "").strip(), str(chat_id or "").strip())

    def _bump_recall_epoch_locked(self, db, account_id: str, chat_id: str) -> int:
        key = self._recall_epoch_key(account_id, chat_id)
        row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        cur = 0
        if row is not None and row[0]:
            try:
                cur = int(row[0])
            except ValueError:
                cur = 0
        nxt = cur + 1
        db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(nxt)))
        return nxt

    def chat_recall_epoch(self, account_id: str, chat_id: str) -> int:
        """Monotonic per-(account, chat) recall epoch incremented on every tombstone/recall."""
        raw = self.meta_get(self._recall_epoch_key(account_id, chat_id))
        try:
            return int(raw) if raw else 0
        except ValueError:
            return 0

    def any_tombstoned(self, account_id: str, chat_id: str, message_ids: Iterable[str]) -> bool:
        """True if any of message_ids in chat_id is tombstoned or blocked (recalled/deleted/restricted)."""
        mids = [str(m).strip() for m in message_ids if str(m or "").strip()]
        if not mids or not chat_id:
            return False
        acct = str(account_id or "").strip()
        for off in range(0, len(mids), 200):
            chunk = mids[off:off + 200]
            ph = ",".join("?" * len(chunk))
            if self._one(
                "SELECT 1 FROM message_tombstones WHERE (account_id = ? OR account_id = '') "
                "AND chat_id = ? AND message_id IN (" + ph + ") LIMIT 1",
                (acct, chat_id, *chunk),
            ) is not None:
                return True
            if self._one(
                "SELECT 1 FROM messages WHERE chat_id = ? AND blocked = 1 AND id IN (" + ph + ") LIMIT 1",
                (chat_id, *chunk),
            ) is not None:
                return True
        return False

    def mark_tombstone(
        self,
        account_id: str,
        chat_id: str,
        message_id: str,
        *,
        state: str = "recalled",
        reason: str = "",
        notice: str = "",
        now: Optional[float] = None,
        clear_message: bool = True,
    ) -> None:
        ts = float(now if now is not None else time.time())
        sec = state if state in _TOMBSTONE_STATES else "recalled"
        custom = str(notice or "").strip()
        eff_notice = custom or (_DELETE_NOTICE_TEXT if sec == "deleted" else (
            _RESTRICTED_NOTICE_TEXT if sec in ("restricted", "decrypt_failed", "ephemeral") else _RECALL_NOTICE_TEXT
        ))
        kind = "SYSTEM" if sec in ("recalled", "recalled_retained", "deleted") else "TEXT"

        def run(db):
            existing_tomb = db.execute(
                "SELECT 1 FROM message_tombstones WHERE account_id = ? AND chat_id = ? AND message_id = ?",
                (account_id, chat_id, message_id),
            ).fetchone()
            existing_unblocked = db.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? AND id = ? AND blocked = 0",
                (chat_id, message_id),
            ).fetchone()
            db.execute(
                "INSERT OR REPLACE INTO message_tombstones "
                "(account_id, chat_id, message_id, state, reason, marked_at, notice) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (account_id, chat_id, message_id, sec, reason or "", ts, custom),
            )
            if existing_tomb is None or existing_unblocked is not None:
                self._bump_recall_epoch_locked(db, account_id, chat_id)
            db.execute(
                "INSERT INTO message_origins "
                "(account_id, chat_id, message_id, first_origin, security_state, client_id, first_seen_at, recalled_at) "
                "VALUES (?, ?, ?, 'live_new', ?, '', ?, ?) "
                "ON CONFLICT(account_id, chat_id, message_id) DO UPDATE SET "
                "security_state = excluded.security_state, recalled_at = excluded.recalled_at",
                (account_id, chat_id, message_id, sec, ts, ts),
            )
            if clear_message:
                db.execute("DELETE FROM markdown WHERE chat_id = ? AND id = ?", (chat_id, message_id))
                db.execute(
                    "UPDATE messages SET text = ?, type = ?, media = '[]', parent_id = '', blocked = 1, "
                    "at_me = 0, at_all = 0, row_version = row_version + 1 "
                    "WHERE chat_id = ? AND id = ?",
                    (eff_notice, kind, chat_id, message_id),
                )

        self._tx(run, chat_ids=(chat_id,) if clear_message else ())
        from . import spill as _spill
        try:
            _spill.invalidate_chat_spills(account_id, chat_id, message_id=message_id)
        except Exception:
            pass

    def is_tombstoned(self, account_id: str, chat_id: str, message_id: str) -> Optional[dict]:
        r = self._one(
            "SELECT * FROM message_tombstones WHERE account_id = ? AND chat_id = ? AND message_id = ?",
            (account_id, chat_id, message_id),
        )
        return dict(r) if r else None

    def search_cursor_put(
        self,
        handle: str,
        account_id: str,
        backend_id: str,
        kind: str,
        scope_hash: str,
        raw_cursor: str,
        *,
        ttl: float = 1800.0,
        max_rows: int = 500,
        now: Optional[float] = None,
    ) -> None:
        ts = float(now if now is not None else time.time())
        exp = ts + float(ttl)

        def run(db):
            db.execute("DELETE FROM search_cursors WHERE expires_at <= ?", (ts,))
            db.execute(
                "INSERT OR REPLACE INTO search_cursors "
                "(handle, account_id, backend_id, kind, scope_hash, raw_cursor, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (handle, account_id, backend_id, kind, scope_hash, raw_cursor, ts, exp),
            )
            if max_rows > 0:
                db.execute(
                    "DELETE FROM search_cursors WHERE handle IN ("
                    "SELECT handle FROM search_cursors ORDER BY created_at DESC LIMIT -1 OFFSET ?)",
                    (int(max_rows),),
                )

        self._tx(run, count=False)

    def search_cursor_get(self, handle: str, *, now: Optional[float] = None) -> Optional[dict]:
        ts = float(now if now is not None else time.time())
        r = self._one("SELECT * FROM search_cursors WHERE handle = ? AND expires_at > ?", (handle, ts))
        return dict(r) if r else None

    def recent_active_threads(self, since: float, limit: int = 50) -> List[Tuple[str, str]]:
        """Distinct (chat_id, root_id) threads active since timestamp, newest first."""
        rows = self._all(
            f"SELECT chat_id, root_id, MAX({_WHEN}) AS last_when FROM messages "
            f"WHERE root_id != '' AND {_WHEN} >= ? "
            "GROUP BY chat_id, root_id ORDER BY last_when DESC LIMIT ?",
            (float(since), int(limit)),
        )
        return [(str(r["chat_id"]), str(r["root_id"])) for r in rows]

    def owed_chats(self, backend_id: str, account_id: str, since: float) -> List[str]:
        """The chats with something said since `since` whose last read of the main stream failed or stopped in the
        middle, the one tried longest ago first."""
        return [str(r["scope_id"]) for r in self._all(
            "SELECT scope_id FROM backend_sync_state WHERE backend_id = ? AND account_id = ? AND scope_type = 'chat_main' "
            "AND cursor_json LIKE '%\"owed\":true%' AND scope_id IN (SELECT id FROM chats WHERE last_at >= ?) "
            "ORDER BY updated",
            (backend_id, account_id, float(since)))]

    def owed_threads(self, backend_id: str, account_id: str, since: float, limit: int = 10) -> List[Tuple[str, str]]:
        """(chat_id, root_id) of the threads whose last read failed, or stopped with more of it to read (cursor "next"),
        the one tried longest ago first. One with no reply since `since` is let go: some can never be read."""
        rows = self._all(
            "SELECT scope_id, cursor_json FROM backend_sync_state WHERE backend_id = ? AND account_id = ? "
            "AND scope_type = 'chat_thread' AND (cursor_json LIKE '%\"reason\":\"fetch_failed\"%' "
            "OR cursor_json LIKE '%\"next\":%') ORDER BY updated",
            (backend_id, account_id),
        )
        out: List[Tuple[str, str]] = []
        for r in rows:
            chat_id, _, root_id = str(r["scope_id"]).rpartition(":")
            try:  # one the service said has something new, though nothing of it is here yet
                asked = float(json.loads(r["cursor_json"] or "{}").get("asked") or 0) >= since
            except (TypeError, ValueError):
                asked = False
            if chat_id and root_id and asked or chat_id and root_id and self._one(
                    f"SELECT 1 FROM messages INDEXED BY messages_chat_root_pos "
                    f"WHERE chat_id = ? AND root_id = ? AND {_WHEN} >= ? LIMIT 1",
                    (chat_id, root_id, float(since))):
                out.append((chat_id, root_id))
                if len(out) >= limit:
                    break
        return out

    def recent_key_messages(self, since: float, limit: int = 50) -> List[dict]:
        """Recent non-system messages eligible for periodic recall/edit audit."""
        rows = self._all(
            f"SELECT " + _MESSAGE_COLUMNS + f" FROM messages WHERE type != 'SYSTEM' AND {_WHEN} >= ? "
            f"ORDER BY {_WHEN} DESC, seq DESC LIMIT ?",
            (float(since), int(limit)),
        )
        return [_message_row(r) for r in rows]

    # ---- Phase 2B: unified per-part write_journal & confirm_scopes ----

    @staticmethod
    def _decode_write_journal_row(r: sqlite3.Row) -> dict:
        d = dict(r)
        try:
            res = json.loads(d.get("result_json") or "{}")
        except ValueError:
            res = {}
        if isinstance(res, dict):
            bhash = str(res.pop("_body_hash", "") or "")
        else:
            bhash = ""
        d["result"] = res
        d["body_hash"] = bhash
        return d

    def write_journal_get(self, op_key: str, part_index: int = 0) -> Optional[dict]:
        r = self._one(
            "SELECT * FROM write_journal WHERE op_key = ? AND part_index = ?",
            (str(op_key), int(part_index)),
        )
        return self._decode_write_journal_row(r) if r else None

    def write_journal_parts(self, op_key: str) -> List[dict]:
        rows = self._all(
            "SELECT * FROM write_journal WHERE op_key = ? ORDER BY part_index ASC",
            (str(op_key),),
        )
        return [self._decode_write_journal_row(r) for r in rows]

    def write_journal_has_blocking(self, op_key: str) -> Optional[dict]:
        """Return the first pending/uncertain part for op_key (across all backends and restarts), or None."""
        r = self._one(
            "SELECT * FROM write_journal WHERE op_key = ? AND state IN ('pending', 'uncertain') "
            "ORDER BY part_index ASC LIMIT 1",
            (str(op_key),),
        )
        return self._decode_write_journal_row(r) if r else None

    def write_journal_claim(
        self,
        op_key: str,
        part_index: int,
        *,
        account_id: str,
        tenant_id: str = "",
        backend_id: str = "",
        backend_gen: int = 0,
        op_kind: str,
        source: str = "",
        chat_id: str = "",
        target_id: str = "",
        client_id: str = "",
        request_digest: str = "",
        body_text: str = "",
        body_hash: str = "",
        allow_retry_definite: bool = True,
        now: Optional[float] = None,
    ) -> Tuple[str, dict]:
        """Atomically claim (op_key, part_index) before any remote write bytes leave the process.

        Returns (outcome, row):
        - ("claimed", row): caller owns the single attempt and must call write_journal_finish().
        - ("confirmed", row): already confirmed with matching digest; MUST NOT resend.
        - ("digest_mismatch", row): already confirmed under a different payload; MUST NOT resend.
        - ("uncertain", row): prior attempt outcome is uncertain; MUST NOT resend across restarts/backends.
        - ("pending", row): another attempt is currently in-flight; MUST NOT resend.
        - ("failed_definite" | "rejected", row): only when allow_retry_definite is False.
        """
        ts = float(now if now is not None else time.time())
        op_k = str(op_key)
        p_idx = int(part_index)
        cid = str(client_id or "").strip() or deterministic_client_id(account_id, op_k, p_idx)
        dig = str(request_digest or "")
        bhash = str(body_hash or "").strip() or normalized_body_hash(body_text)
        init_rjson = json.dumps({"_body_hash": bhash}, separators=(",", ":")) if bhash else "{}"

        def run(db):
            existing = db.execute(
                "SELECT * FROM write_journal WHERE op_key = ? AND part_index = ?",
                (op_k, p_idx),
            ).fetchone()
            if existing is not None:
                cur = self._decode_write_journal_row(existing)
                st = str(cur["state"])
                if st == "confirmed":
                    old_dig = str(cur.get("request_digest") or "")
                    if dig and old_dig and dig != old_dig:
                        return "digest_mismatch", cur
                    return "confirmed", cur
                if st in ("uncertain", "pending"):
                    return st, cur
                if st in ("failed_definite", "rejected"):
                    if not allow_retry_definite:
                        return st, cur
                    db.execute(
                        "UPDATE write_journal SET account_id = ?, tenant_id = ?, backend_id = ?, backend_gen = ?, "
                        "op_kind = ?, source = ?, chat_id = ?, target_id = ?, client_id = ?, request_digest = ?, "
                        "state = 'pending', result_message_id = '', http_status = 0, error_code = '', "
                        "result_json = ?, updated_at = ? "
                        "WHERE op_key = ? AND part_index = ? AND state IN ('failed_definite', 'rejected')",
                        (
                            str(account_id or ""), str(tenant_id or ""), str(backend_id or ""), int(backend_gen or 0),
                            str(op_kind), str(source or ""), str(chat_id or ""), str(target_id or ""),
                            cid, dig, init_rjson, ts, op_k, p_idx,
                        ),
                    )
                    fresh = db.execute(
                        "SELECT * FROM write_journal WHERE op_key = ? AND part_index = ?",
                        (op_k, p_idx),
                    ).fetchone()
                    return "claimed", self._decode_write_journal_row(fresh)
                return "uncertain", cur
            db.execute(
                """INSERT INTO write_journal
                   (op_key, part_index, account_id, tenant_id, backend_id, backend_gen, op_kind, source,
                    chat_id, target_id, client_id, request_digest, state, result_message_id,
                    http_status, error_code, result_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', 0, '', ?, ?, ?)""",
                (
                    op_k, p_idx, str(account_id or ""), str(tenant_id or ""), str(backend_id or ""),
                    int(backend_gen or 0), str(op_kind), str(source or ""), str(chat_id or ""),
                    str(target_id or ""), cid, dig, init_rjson, ts, ts,
                ),
            )
            fresh = db.execute(
                "SELECT * FROM write_journal WHERE op_key = ? AND part_index = ?",
                (op_k, p_idx),
            ).fetchone()
            return "claimed", self._decode_write_journal_row(fresh)

        return self._tx(run, count=False)

    def write_journal_finish(
        self,
        op_key: str,
        part_index: int,
        state: str,
        *,
        result_message_id: str = "",
        chat_id: Optional[str] = None,
        http_status: int = 0,
        error_code: str = "",
        result: Optional[dict] = None,
        mirror_legacy_key: str = "",
        mirror_legacy_result: Optional[dict] = None,
        now: Optional[float] = None,
    ) -> Optional[dict]:
        """Finalize a claimed write_journal part (and optional legacy sends mirror) atomically in one transaction.

        Invariants enforced in SQL transaction:
        - local:* message IDs are NEVER stored as confirmed; they are forced to 'uncertain' with empty message ID.
        - A row already in 'uncertain' or 'confirmed' NEVER downgrades back to 'failed_definite', 'rejected', or 'pending'.
        - A row already 'confirmed' (e.g. reconciled by an early live echo during 'pending') NEVER downgrades to
          'uncertain', and its legacy sends mirror is kept 'done' rather than overwritten back to 'uncertain'.
        """
        st = str(state or "")
        if st not in WRITE_JOURNAL_STATES or st == "pending":
            raise ValueError("invalid terminal write_journal state: %r" % (state,))
        mid = str(result_message_id or "").strip()
        err = str(error_code or "")
        if st == "confirmed" and mid and _is_synthetic_message_id(mid):
            st = "uncertain"
            mid = ""
            err = err or "SYNTHETIC_MESSAGE_ID"
        ts = float(now if now is not None else time.time())
        lres_dict = mirror_legacy_result if mirror_legacy_result is not None else (result or {})
        ljson = json.dumps(lres_dict, ensure_ascii=False, separators=(",", ":"))
        op_k = str(op_key)
        p_idx = int(part_index)
        mkey = str(mirror_legacy_key or "")

        def run(db):
            cur = db.execute(
                "SELECT * FROM write_journal WHERE op_key = ? AND part_index = ?",
                (op_k, p_idx),
            ).fetchone()
            if cur is None:
                return None
            cur_state = str(cur["state"])
            if cur_state in _WRITE_JOURNAL_FINAL_LOCK and st in ("failed_definite", "rejected"):
                return self._decode_write_journal_row(cur)
            if cur_state == "confirmed" and st != "confirmed":
                # Already confirmed (e.g., passive echo arrived while pending/uncertain): preserve confirmed & legacy done.
                if mkey:
                    confirmed_d = self._decode_write_journal_row(cur)
                    c_res = dict(confirmed_d.get("result") or {})
                    c_mid = str(confirmed_d.get("result_message_id") or "")
                    if c_mid:
                        if str(confirmed_d.get("source") or "") == "messaging_ui":
                            c_res.setdefault("message_id", c_mid)
                        else:
                            c_res.setdefault("message_ref", c_mid)
                            c_res.setdefault("text", "已发送")
                    db.execute(
                        "UPDATE sends SET state = 'done', result = ?, updated = ? "
                        "WHERE key = ? AND state != 'done'",
                        (json.dumps(c_res, ensure_ascii=False, separators=(",", ":")), ts, mkey),
                    )
                return self._decode_write_journal_row(cur)
            new_chat = str(chat_id) if chat_id is not None else str(cur["chat_id"] or "")
            # Preserve persisted _body_hash across terminal updates (e.g. pending -> uncertain) for echo fallback.
            stored_res = dict(result or {})
            try:
                prev_res = json.loads(cur["result_json"] or "{}")
            except ValueError:
                prev_res = {}
            if isinstance(prev_res, dict) and prev_res.get("_body_hash") and not stored_res.get("_body_hash"):
                stored_res["_body_hash"] = str(prev_res["_body_hash"])
            merged_rjson = json.dumps(stored_res, ensure_ascii=False, separators=(",", ":"))
            db.execute(
                "UPDATE write_journal SET state = ?, result_message_id = ?, chat_id = ?, "
                "http_status = ?, error_code = ?, result_json = ?, updated_at = ? "
                "WHERE op_key = ? AND part_index = ?",
                (st, mid if st == "confirmed" else "", new_chat, int(http_status or 0), err, merged_rjson, ts, op_k, p_idx),
            )
            if mkey:
                if st == "confirmed":
                    db.execute(
                        "UPDATE sends SET state = 'done', result = ?, updated = ? WHERE key = ?",
                        (ljson, ts, mkey),
                    )
                elif st == "uncertain":
                    db.execute(
                        "UPDATE sends SET state = 'uncertain', result = ?, updated = ? "
                        "WHERE key = ? AND state != 'done'",
                        (ljson, ts, mkey),
                    )
                elif st in ("failed_definite", "rejected"):
                    db.execute("DELETE FROM sends WHERE key = ? AND state = 'sending'", (mkey,))
            fresh = db.execute(
                "SELECT * FROM write_journal WHERE op_key = ? AND part_index = ?",
                (op_k, p_idx),
            ).fetchone()
            return self._decode_write_journal_row(fresh) if fresh else None

        return self._tx(run, count=False)

    def write_journal_interrupted(self, now: Optional[float] = None) -> int:
        """Promote any 'pending' write_journal parts left by a crash/restart to 'uncertain'."""
        ts = float(now if now is not None else time.time())
        return self._tx(
            lambda db: db.execute(
                "UPDATE write_journal SET state = 'uncertain', "
                "error_code = CASE WHEN error_code = '' THEN 'PROCESS_RESTART' ELSE error_code END, "
                "updated_at = ? WHERE state = 'pending'",
                (ts,),
            ).rowcount,
            count=False,
        )

    def write_journal_reconcile_echo(
        self,
        account_id: str,
        chat_id: str,
        client_id: str,
        server_message_id: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[dict]:
        """Passively converge an 'uncertain' write_journal row to 'confirmed' on exact real echo match."""
        acct_s = str(account_id or "").strip()
        chat_s = str(chat_id or "").strip()
        cid = str(client_id or "").strip()
        mid = str(server_message_id or "").strip()
        if not acct_s or not chat_s or not cid or _is_synthetic_message_id(mid):
            return None
        ts = float(now if now is not None else time.time())

        def run(db):
            row = db.execute(
                "SELECT * FROM write_journal WHERE account_id = ? AND client_id = ? "
                "AND (chat_id = '' OR chat_id = ?) AND state IN ('pending', 'uncertain') LIMIT 1",
                (acct_s, cid, chat_s),
            ).fetchone()
            if row is None:
                return None
            row_chat = str(row["chat_id"] or "")
            if row_chat and row_chat != chat_s:
                return None
            try:
                merged = json.loads(row["result_json"] or "{}")
                if not isinstance(merged, dict):
                    merged = {}
            except ValueError:
                merged = {}
            merged.pop("error", None)
            if str(row["source"] or "") == "messaging_ui":
                merged["message_id"] = mid
            else:
                merged["message_ref"] = mid
                merged.setdefault("text", "已发送")
            if chat_id:
                merged.setdefault("chat", str(chat_id))
                merged.setdefault("chat_id", str(chat_id))
            rjson = json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
            db.execute(
                "UPDATE write_journal SET state = 'confirmed', result_message_id = ?, "
                "chat_id = CASE WHEN chat_id = '' THEN ? ELSE chat_id END, "
                "result_json = ?, updated_at = ? "
                "WHERE op_key = ? AND part_index = ? AND state IN ('pending', 'uncertain')",
                (mid, str(chat_id or ""), rjson, ts, row["op_key"], int(row["part_index"])),
            )
            legacy_row = db.execute(
                "SELECT result FROM sends WHERE key = ? AND state IN ('uncertain', 'sending')",
                (row["op_key"],),
            ).fetchone()
            if legacy_row is not None:
                try:
                    lres = json.loads(legacy_row["result"] or "{}")
                    if not isinstance(lres, dict):
                        lres = {}
                except ValueError:
                    lres = {}
                lres.pop("error", None)
                if str(row["source"] or "") == "messaging_ui":
                    lres["message_id"] = mid
                else:
                    lres["message_ref"] = mid
                    lres.setdefault("text", "已发送")
                if chat_id:
                    lres.setdefault("chat", str(chat_id))
                db.execute(
                    "UPDATE sends SET state = 'done', result = ?, updated = ? "
                    "WHERE key = ? AND state IN ('uncertain', 'sending')",
                    (json.dumps(lres, ensure_ascii=False, separators=(",", ":")), ts, row["op_key"]),
                )
            fresh = db.execute(
                "SELECT * FROM write_journal WHERE op_key = ? AND part_index = ?",
                (row["op_key"], int(row["part_index"])),
            ).fetchone()
            return self._decode_write_journal_row(fresh) if fresh else None

        return self._tx(run, count=False)

    def write_journal_find_by_client(self, account_id: str, client_id: str) -> Optional[dict]:
        r = self._one(
            "SELECT * FROM write_journal WHERE account_id = ? AND client_id = ? LIMIT 1",
            (str(account_id or ""), str(client_id or "")),
        )
        return self._decode_write_journal_row(r) if r else None

    def write_journal_find_by_message(self, account_id: str, message_id: str) -> Optional[dict]:
        if not message_id:
            return None
        r = self._one(
            "SELECT * FROM write_journal WHERE account_id = ? AND result_message_id = ? LIMIT 1",
            (str(account_id or ""), str(message_id)),
        )
        return self._decode_write_journal_row(r) if r else None

    def confirm_scope_put(
        self,
        card_key: str,
        tool_name: str,
        args_digest: str,
        *,
        account_id: str,
        tenant_id: str = "",
        account_slot: str = "",
        backend_id: str = "",
        backend_gen: int = 0,
        policy_mode: str = "",
        expires_at: float,
        now: Optional[float] = None,
        host_card_id: str = "",
    ) -> None:
        ts = float(now if now is not None else time.time())

        def run(db):
            db.execute(
                """INSERT OR REPLACE INTO confirm_scopes
                   (card_key, tool_name, args_digest, account_id, tenant_id, account_slot,
                    backend_id, backend_gen, policy_mode, expires_at, created_at, consumed_by, consumed_at, host_card_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0, ?)""",
                (
                    str(card_key), str(tool_name), str(args_digest),
                    str(account_id or ""), str(tenant_id or ""), str(account_slot or ""),
                    str(backend_id or ""), int(backend_gen or 0),
                    str(policy_mode or ""), float(expires_at), ts, str(host_card_id or "").strip(),
                ),
            )

        self._tx(run, count=False)

    def confirm_scope_get(self, card_key: str) -> Optional[dict]:
        r = self._one("SELECT * FROM confirm_scopes WHERE card_key = ?", (str(card_key),))
        return dict(r) if r else None

    def confirm_scope_find(self, tool_name: str, args_digest: str) -> List[dict]:
        rows = self._all(
            "SELECT * FROM confirm_scopes WHERE tool_name = ? AND args_digest = ? ORDER BY created_at DESC",
            (str(tool_name), str(args_digest)),
        )
        return [dict(r) for r in rows]

    def confirm_scope_claim(
        self,
        tool_name: str,
        args_digest: str,
        *,
        account_id: str,
        tenant_id: str,
        account_slot: str = "",
        backend_id: str,
        backend_gen: int,
        policy_mode: str = "",
        request_id: str,
        card_id: str = "",
        require_exact_card: bool = False,
        now: Optional[float] = None,
    ) -> Tuple[str, Optional[dict], List[str]]:
        """Atomically verify and consume one confirmation card bound to card_id / request_id.

        Rules:
        - When card_id is given (or matches a card's card_key / host_card_id): ONLY that exact card is eligible.
          A stale/consumed/mismatched request bound to card A can NEVER steal an unrelated card B with identical args.
        - Otherwise, if a card was recorded with host_card_id == request_id, ONLY that card is eligible.
        - Otherwise (legacy host calling describe/do without card_id): reuse a card already bound to request_id,
          or atomically claim the oldest unconsumed, unexpired card matching the full scope tuple
          (account_id, tenant_id, account_slot, backend_id, backend_gen, policy_mode, tool_name, args_digest).
        - Returns (status, card_row, mismatch_reasons) where status is one of:
          'ok' | 'missing' | 'mismatch' | 'consumed' | 'expired'.
        """
        ts = float(now if now is not None else time.time())
        req = str(request_id or "").strip()
        cid = str(card_id or "").strip()

        def run(db):
            def _matches(r) -> Tuple[bool, List[str]]:
                reasons = []
                if str(r["tool_name"] or "") != str(tool_name):
                    reasons.append("工具名不一致")
                if str(r["args_digest"] or "") != str(args_digest):
                    reasons.append("请求内容已篡改")
                if str(r["account_id"] or "") != str(account_id or ""):
                    reasons.append("账号已变更")
                if str(r["tenant_id"] or "") != str(tenant_id or ""):
                    reasons.append("租户已变更")
                stored_slot = str(r["account_slot"] or "") if "account_slot" in r.keys() else ""
                if stored_slot != str(account_slot or ""):
                    reasons.append("账号槽位已变更")
                if str(r["backend_id"] or "") != str(backend_id or ""):
                    reasons.append("后端已切换")
                if int(r["backend_gen"] or 0) != int(backend_gen or 0):
                    reasons.append("后端代际已更新")
                stored_mode = str(r["policy_mode"] or "")
                if policy_mode and stored_mode and stored_mode != str(policy_mode):
                    reasons.append("写入模式已变更")
                return (len(reasons) == 0), reasons

            def _claim_exact(target) -> Tuple[str, Optional[dict], List[str]]:
                ok, reasons = _matches(target)
                exp = float(target["expires_at"] or 0)
                cby = str(target["consumed_by"] or "")
                if not ok:
                    return "mismatch", dict(target), reasons
                if exp <= ts:
                    return "expired", dict(target), []
                if cby:
                    if req and cby == req:
                        return "ok", dict(target), []
                    return "consumed", dict(target), []
                if req:
                    cur = db.execute(
                        "UPDATE confirm_scopes SET consumed_by = ?, consumed_at = ? "
                        "WHERE card_key = ? AND consumed_by = ''",
                        (req, ts, target["card_key"]),
                    )
                    if cur.rowcount == 1:
                        fresh = db.execute(
                            "SELECT * FROM confirm_scopes WHERE card_key = ?", (target["card_key"],)
                        ).fetchone()
                        return "ok", dict(fresh) if fresh else dict(target), []
                    return "consumed", dict(target), []
                return "ok", dict(target), []

            # 0. Exact card binding when explicit card_id is provided (NEVER falls back to stealing another card).
            if cid:
                target = db.execute(
                    "SELECT * FROM confirm_scopes WHERE card_key = ? OR host_card_id = ? ORDER BY created_at ASC LIMIT 1",
                    (cid, cid),
                ).fetchone()
                if target is None:
                    return "missing", None, []
                return _claim_exact(target)

            # 0b. Implicit exact binding if the host passed request_id during describe (stored as host_card_id).
            if req:
                by_req_host = db.execute(
                    "SELECT * FROM confirm_scopes WHERE host_card_id = ? ORDER BY created_at ASC LIMIT 1",
                    (req,),
                ).fetchone()
                if by_req_host is not None:
                    return _claim_exact(by_req_host)

            rows = db.execute(
                "SELECT * FROM confirm_scopes WHERE tool_name = ? AND args_digest = ? ORDER BY created_at ASC",
                (str(tool_name), str(args_digest)),
            ).fetchall()
            if not rows:
                return "missing", None, []

            # 1. Reuse card already bound to this exact request_id (allows retry after definite failure).
            if req:
                for r in rows:
                    if str(r["consumed_by"] or "") == req:
                        ok, reasons = _matches(r)
                        if ok and float(r["expires_at"] or 0) > ts:
                            return "ok", dict(r), []
                        if not ok and float(r["expires_at"] or 0) > ts:
                            return "mismatch", dict(r), reasons
                        return "expired", dict(r), []

            # Strict exact-card binding mode: NEVER fall back to stealing an unrelated card by args_digest alone!
            if require_exact_card:
                return "missing", None, []

            # 2. Legacy host fallback (require_exact_card=False): atomically claim one unconsumed, unexpired card matching scope.
            unconsumed_mismatch: List[str] = []
            any_unconsumed_mismatch = False
            any_consumed_matching = False
            for r in rows:
                exp = float(r["expires_at"] or 0)
                cby = str(r["consumed_by"] or "")
                ok, reasons = _matches(r)
                if not cby:
                    if ok and exp > ts:
                        if req:
                            cur = db.execute(
                                "UPDATE confirm_scopes SET consumed_by = ?, consumed_at = ? "
                                "WHERE card_key = ? AND consumed_by = ''",
                                (req, ts, r["card_key"]),
                            )
                            if cur.rowcount == 1:
                                fresh = db.execute(
                                    "SELECT * FROM confirm_scopes WHERE card_key = ?", (r["card_key"],)
                                ).fetchone()
                                return "ok", dict(fresh) if fresh else dict(r), []
                        else:
                            return "ok", dict(r), []
                    elif not ok and exp > ts:
                        any_unconsumed_mismatch = True
                        unconsumed_mismatch.extend(reasons)
                else:
                    if ok and exp > ts:
                        any_consumed_matching = True

            if any_consumed_matching:
                return "consumed", None, []
            if any_unconsumed_mismatch:
                return "mismatch", None, list(dict.fromkeys(unconsumed_mismatch))
            for r in rows:
                ok, reasons = _matches(r)
                if not ok and float(r["expires_at"] or 0) > ts:
                    return "mismatch", None, reasons
            return "expired", None, []

        return self._tx(run, count=False)

    def confirm_scope_prune(self, before: Optional[float] = None) -> int:
        cutoff = float(before if before is not None else (time.time() - 7 * _DAY))
        return self._tx(
            lambda db: db.execute("DELETE FROM confirm_scopes WHERE expires_at < ?", (cutoff,)).rowcount,
            count=False,
        )

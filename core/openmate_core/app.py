"""The connector program: Persona's process protocol (initialize, ping, manifest) and the connector namespace
(docs/protocol/connector-protocol.md) over one platform Backend.

Threads: the reader (wire.Peer) answers initialize in order and everything else on a pool; the link thread runs
Backend.listen with the reconnect policy; a catch-up thread reads history after each link up; the debouncer sends
connector.changed; the /agent runner has its own (agent.py). The store is the one shared state.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from threading import Timer
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from . import archive_reactions
from . import markup
from . import paging
from . import spill
from . import tools as toolmod
from . import views
from . import write_gate
from .agent import AgentRunner, settle_cut_off
from .channel import ChannelBridge
from .ui import UI, ChatsToday
from .backend import (Account, Backend, BackendError, Chat, CredentialsExpired, IdentityProof, IngestResult, Message,
                      RecentChatsPage, SendRejected, SignInRefused, UncertainWriteError)
from .events import Changed
from .hub import HubAPI, HubError
from .linkwatch import NOTIFY_WAIT, LinkWatch
from .outbound import CAPABILITY as OUTBOUND, Outbound
from .people import People
from .platform import Platform, Timing
from .store import SENDS_KEEP, Store, deterministic_client_id
from .textutil import one_line, rfc3339, zone
from .wire import Peer, RPCError

log = logging.getLogger("openmate")


READS_ASK_MOST = 50  # messages one read-state ask covers at most (inbox_read_reply)


class _InboxCollection(NamedTuple):
    key: tuple
    at: float
    oldest: float  # an included chat or topic expires when the window moves past this
    result: dict
    mutes: Dict[str, Tuple[str, float]]
    avatars: Dict[str, Tuple[str, float]]
    wants: Tuple[Tuple[str, str], ...] = ()  # (chat id, message id) to ask whether the user read it (inbox_read_reply)
    ripe: float = float("inf")  # when an unreadable @ or direct message becomes a placeholder line (views.unreadable)


@dataclass
class _CatchUp:
    gen: int
    link: int
    epoch: int
    started: float
    before: Optional[float]  # local receipt time before this outage
    since: float  # activity cutoff for the list and for chats without a stored position
    list_cutoff: float  # the lower bound left by a previous truncated feed scan
    first: bool
    listed: bool = False
    list_received: bool = False
    list_end: str = "none"
    local_listed: bool = False
    cursor: Optional[str] = None
    head: Optional[RecentChatsPage] = None
    pending: Dict[str, Optional[int]] = field(default_factory=dict)  # chat → next history cursor
    done: set = field(default_factory=set)
    mode: str = "time"
    checkpoints: Dict[str, float] = field(default_factory=dict)
    debts: Dict[str, Tuple[Optional[float], float, int]] = field(default_factory=dict)  # before, since, rounds
    discarded: set = field(default_factory=set)
    feed_chats: set = field(default_factory=set)
    one_page: set = field(default_factory=set)
    pages: Dict[str, int] = field(default_factory=dict)
    tried: set = field(default_factory=set)
    priority: set = field(default_factory=set)  # direct chats and chats that mentioned the account
    failed: set = field(default_factory=set)  # yield to other chats after a failed history read
    retries: int = 0  # retries scheduled on this connection (catchup_retries bounds them)
    failures: int = 0  # of them, those after a round that failed or added nothing: they alone back off
    complete: bool = False
    bounds: Dict[str, Tuple[Optional[int], float]] = field(default_factory=dict)  # chat → (stored position, cutoff)
    owed_out: bool = False  # its chats read part way are owed their rest already (_owe_unfinished)


@dataclass
class _CatchUpAttempt:
    budget: int
    chats_read: set = field(default_factory=set)
    messages_added: int = 0
    abandoned: int = 0
    reasons: set = field(default_factory=set)
    feed_pages: List[dict] = field(default_factory=list)


class _CatchUpInterrupted(Exception):
    pass


_RUN = re.compile(r"[A-Za-z0-9+/=_.-]{16,}")
# words a long run may be and still be logged: an error code (event_cursor_expired) or an exception's name
# (SSLCertVerificationError); anything else that long (a key, a signature, a random id) is left out
ERROR_CODE = re.compile(r"[a-z]{1,12}(?:_[a-z]{1,12})+")
_CLASS_NAME = re.compile(r"[A-Z]*(?:[A-Z][a-z]{2,12})+")


def loggable(reason: str) -> str:
    """A link's why as the log may keep it: one line, at most 200 characters, and every run of 16 or more key-like
    characters that is not an error code or an exception's name replaced (a why can carry a service's own error
    text, an echoed key)."""
    one = " ".join(str(reason).split())
    keep = lambda m: m.group(0) if ERROR_CODE.fullmatch(m.group(0)) or _CLASS_NAME.fullmatch(m.group(0)) else "…"
    return _RUN.sub(keep, one)[:200]

EMPTY_PAGES = 6  # a re-read of the messages stored with no text: at most this many pages per chat
BLANK_MOST = 10  # at every catch-up and done round, this many messages of the last day still empty are read again
OWED = "catchup_owed"  # meta: chats whose live messages the store did not take, read again as history (_owe)
OWED_MOST = 500  # chats kept owed at most
# what made a chat owe a read back: a live message the store did not take, the page before a new chat's first live
# message, a catch-up's gap (its rest past the page cap or this connection's rounds). Over OWED_MOST, the least of
# them goes first (_owed_prune): a page before, then a gap, a live message lost last
OWED_LIVE, OWED_PAGE, OWED_GAP = 0, 1, 2
_OWED_RANK = {OWED_LIVE: 2, OWED_GAP: 1, OWED_PAGE: 0}
TAIL_SWEEP_CHATS = 5  # a tail sweep reads this many chats at most (Timing.tail_sweep)…
TAIL_SWEEP_PAGES = 3  # …each back to what the store had, this many pages at most
TAIL_SWEEP_WAIT = 300.0  # a chat a sweep could not read waits this long before the next try (doubling, an hour at most)
MISSED = "missed_ats"  # meta: @s a catch-up read in that 自动代答 never saw, waiting to be told (_missed_flush)
UNFINISHED = "catchup_unfinished"  # meta: the chats a catch-up not over read part way, bounds and cursor (_keep_unfinished)
MISSED_AT_EVERY = 3600.0  # one notice of them an hour at most
SIGNED_OUT_WAIT = 5.0  # a local service whose own client is signed out for now is asked again this often at least
FULL_ROUND_EVERY = 6  # rounds of reading back (tail_sweep apart) from one that reads every recent chat and thread to the next
THREADS_A_ROUND = 10  # the newest threads one in between reads
THREADS_TOGETHER = 1.0  # seconds a changed thread waits for others said with it
CHATS_AT_ONCE = 20  # chats of the list written in one transaction
OWED_CHATS_A_ROUND = 5  # chats a read failed for that are not among the recent ones any more
OWED_THREADS_A_ROUND = 10  # threads a read failed for, tried again beside a round's most recent ones
MISSED_MOST = 200  # kept at most
MISSED_TRIES = 3  # a notice the hub did not deliver is tried this many times, then let go


def _owed_merge(cur: list, new: list) -> None:
    """Two read backs owed by one chat made one (cur takes new in): the earliest place; the earlier of their floors
    (one without a floor never lifts the other's); every position one without a floor must reach (reach: a lost live
    message or a new chat's page is read to by its place, never cut short by the other's floor, whatever its time,
    known or not); the kind that is kept longest (_OWED_RANK); and whether a catch-up's gap is in it (gap: its @s are
    noted, _missed_note), apart from that kind. Read from the newest again."""
    if new[0] < cur[0]:  # each chat's earliest: what is read back to it covers the later ones too
        cur[0], cur[1] = new[0], new[1]
    cur[5] = min(f for f in (cur[5], new[5]) if f) if (cur[5] or new[5]) else 0.0
    cur[7] = max(cur[7], new[7])
    cur[6] = max((cur[6], new[6]), key=lambda k: _OWED_RANK.get(k, 0))
    cur[8] = int(bool(cur[8] or new[8]))
    cur[3] = 0  # one newer than any read back so far: the next read back begins at the newest again


PROTOCOL = 1
THREAD_MOST = 50
FILL_ROUNDS = 5  # pages one read of older messages asks a service for that says itself whether more is older
FILL_LEAST, FILL_MOST = 50, 100  # messages asked of it a page
THREAD_FILL_MOST = 50  # a thread's newest messages read back from the service at once (fill_thread)
THREAD_FILL_AGAIN = 120.0  # …at most this often a thread
# a thread's cards read for one request's context (read_topic_cards): at most this many, each at most this long, all of
# them at most this long (after nwverse/persona-extensions extensions/larkx/src/larkx_persona/topic_cards.py, PR #2037,
# merged as 41a69e18c4a7c4bda3d1c9d0c0168e0460631c8e)
TOPIC_CARDS_MOST = 8
TOPIC_CARD_TEXT_MOST = 12000
TOPIC_CARDS_TEXT_MOST = 24000
THREAD_MEDIA_MOST = 4 << 20
ARCHIVE_MEDIA_MOST = 20 << 20
ARCHIVE_ROWS_MOST = 2000
ARCHIVE_UNDECIDED_HOURS = 6  # a message of a chat the archive rule cannot decide on waits this long at most
ARCHIVE_ASK_MOST = 3  # undecided chats the backend is asked about per archive read
RETENTION_DAYS_MOST = 3650  # message_retention_days: 0 keeps every message (the default), else 1 to this
ARCHIVE_MUTE_MOST = 8  # groups whose mute state an archive read asks the service about, at most (larkx #1626)…
ARCHIVE_MUTE_SECONDS = 8.0  # …and for this long at most (the hub waits for the answer)
STARTUP_WAIT = 20.0  # a call that arrives while the program starts (store, backend, saved sign-in) waits this long
PREPARE_STARTUP_WAIT = 1.0  # …and outbound.prepare this long (the hub gives every sender 4 seconds in all)
SNAPSHOT_STARTUP_WAIT = 1.0  # …and snapshot.get this long (the hub waits 3 seconds for it, then leaves it out)
SNAPSHOT_CHATS_MOST = 10  # snapshot.get: unread chats of each kind (at_me, other) at most
SNAPSHOT_PREVIEW_MOST = 120  # …and an at_me chat's newest unread line, this many characters at most
SETTLE_ASK_MOST = 200  # inbox.settle: chats whose read state the service is asked about per call, at most
EXCLUDE_MOST = 100  # inbox_exclude_chats: chat ids taken at most (larkx 0.6.0)
ANCHORS_MOST = 50  # history.anchors: anchors per page at most
SENT_TEXT_MOST = 4000  # sent.record keeps this many characters of what was said
# History (capability "history": history.chats, archive.history), read from the store: what the program has stored of
# a chat since it signed in (live messages, catch-ups, history reads). Pages are hints of HISTORY_PAGE messages, at most
# HISTORY_MOST (the hub's own cap); history.chats lists every chat (the cap only guards the query). The store is read
# HISTORY_STEP lines at a time at least.
# What a failed media() is for the caller (connector protocol codes; Persona's history import reads them): gone or not
# handed over (kept as a placeholder, the import goes on), a moment's trouble (it waits and asks again), or signed out.
# Any other kind (proxy, config, a bug) has no code: the import stops for a person to look.
MEDIA_CODES = {"not_found": "not_found", "rejected": "forbidden", "too_large": "forbidden", "unsupported": "forbidden",
               "unreachable": "busy", "expired": "not_signed_in"}
HISTORY_PAGE = 50
HISTORY_MOST = 200
HISTORY_STEP = 200
HISTORY_CHATS_MOST = 1000000

# Connector methods of capabilities this connector does not declare: answered no_capability (unknown ones are
# unknown_method).
UNDECLARED = frozenset({
    "catalog.list", "catalog.call", "recall", "recall.can", "recall.do", "inbox.settle", "history.chats",
    "archive.history", "history.anchors", "items.list", "items.doc_title", "snapshot.get", "group.tool",
    "group.append", "group.fallback", "options.get", "options.set", "machines.online", "auth.get", "auth.set",
})


def load_manifest(path: str) -> dict:
    with open(path, "rb") as f:
        return json.loads(f.read().decode("utf-8"))


def packaged_manifest(m: dict) -> dict:
    """The manifest as packages, indexes and the manifest method carry it: without the source-only tags and icon."""
    return {k: v for k, v in m.items() if k not in ("tags", "icon")}


def config_defaults(m: dict) -> dict:
    props = ((m.get("configuration") or {}).get("properties") or {})
    return {k: v["default"] for k, v in props.items() if isinstance(v, dict) and "default" in v}


class ConnectorApp:
    def __init__(self, platform: Platform, timing: Optional[Timing] = None, backend_factory=None, env=None):
        self.platform = platform
        self.cid = platform.connector_id
        self.timing = timing or Timing()
        self.env = env if env is not None else os.environ
        self._make_backend = backend_factory or platform.make_backend
        self.manifest = load_manifest(platform.manifest_path)
        self.peer: Optional[Peer] = None
        self.lock = threading.RLock()
        self.initialized = False
        self._started = False
        self.config: Dict[str, Any] = {}
        self.secrets: Dict[str, str] = {}
        self.hub = HubAPI("", "")
        self.tz = None
        self.data_dir = ""
        self.store: Optional[Store] = None
        self.backend = None
        self.setup_error = ""
        self.setup_kind = ""  # the BackendError kind make_backend raised: config is not_configured, others error
        self.creds = "loading"  # loading | none | present | error
        self.creds_error = ""
        self._credentials: Optional[dict] = None
        # Every write of the sealed credentials holds _creds_mu, so they land in order. _creds_gen moves on at each
        # sign-in and logout: a rotation handed over before one is never written after it. From a logout until the
        # next sign-in starts (_creds_out) none is written at all, so logout's delete stays the last write.
        # _creds_seq numbers rotations as they are handed over: an older one never overwrites a newer.
        self._creds_mu = threading.Lock()
        self._creds_gen = 0
        self._creds_out = False
        self._creds_hold = False  # a sign-in is being taken in and sealed: rotations handed over meanwhile wait
        self._login_gen = 0  # the credentials generation the QR sign-in under way started in
        self._creds_seq = 0
        self._creds_sealed_seq = 0
        self._creds_cv = threading.Condition()
        self._creds_next: Optional[tuple] = None  # (gen, seq, creds): the newest rotation the writer has not taken
        self._creds_writer: Optional[threading.Thread] = None
        self._cred_vault: Optional[dict] = None  # v2 per-backend credential envelope (keeps other backends intact)
        self._switching = False  # True while switching backends: freezes in-flight/new writes
        self.backend_generation = 0
        self._reconcile_mu = threading.Lock()
        self._reconcile_lock = threading.Lock()  # held through a round: two at once asked the service everything twice
        self._reconcile_full = False  # the next round reads everything
        self._reconcile_rounds = 0
        self._full_round_at = -1.0  # when the last round that reads everything began (time.monotonic)
        self._threads_due: Dict[Tuple[str, str], None] = {}  # threads said to have changed, still to be read
        self._threads_running = False
        self._reconcile_running = False
        self._reconcile_pending = False
        self.account: Optional[Account] = None
        self.link = "idle"  # idle | connecting | up | down | expired | error
        self.link_reason = ""
        self._link_line = ""  # the link's last line in the log
        self.last_sync = 0.0
        self.last_event = 0.0
        self._last_live_checkpoint = 0.0
        self._last_live_sent_at = 0.0
        self._gen = 0
        self._link_stop = threading.Event()
        # a refused sign-in waiting for its next restore (SignInRefused): when (wall clock), None when none waits
        self.signin_recheck_at: Optional[float] = None
        self._login_lock = threading.Lock()
        self._login: Optional[dict] = None
        self._catchup_pending: Optional[Tuple[int, int, bool]] = None  # listener, connection, resume
        self._catchup_running = False
        self._catchup_done = threading.Event()
        self._catchup_link = 0  # changes on a disconnect even when _gen (the listener) stays the same
        self._catchup_work: Optional[_CatchUp] = None
        self._catchup_timer: Optional[Timer] = None
        # live messages the store could not take, which the service will not deliver again (Backend.live_redelivered
        # false): chat → [the earliest such position, its time, when the last of them came (wall clock), the position a
        # read back that ended short of it reached (0: none, the next read begins at the newest), the last change that
        # made it owe more (_owed_n; in memory only), the time a read back stops at (0: none; a catch-up's gap, which
        # never reads past the Inbox window or, in a chat new to the store, its cutoff)], of the account generation
        # _owed_epoch; kept in the store's meta too (OWED). Read again as history (_settle_owed)
        self._owed: Dict[str, list] = {}
        # counts the changes that make a chat owe more (a failure, the store's merged in): a read back writes a chat off
        # only if none came after the snapshot it read from
        self._owed_n = 0
        self._owed_epoch = -1
        # the account generation whose owed chats kept in the store (a run before this one's) are merged into _owed:
        # until then nothing is written over them (_owed_keep)
        self._owed_synced = -1
        self._owed_mu = threading.Lock()  # one write of what is owed at a time (before _wipe_mu and self.lock)
        self._owed_due = False  # the catch-up thread reads them again next
        self._owed_timer: Optional[Timer] = None  # always the link's now (_gen): _next_link cancels the one before's
        self._owed_tries = 0  # reads again that failed in a row, on this link (_next_link starts it over)
        # chat → (reads failed in a row on the link, monotonic time of the next, that link's _gen)
        self._owed_wait: Dict[str, Tuple[int, float, int]] = {}
        # chats known to have messages in the store, of the account generation _stored_epoch: a live message in one
        # that has none has the page before it read as history (_new_in_store)
        self._stored_chats: set = set()
        self._stored_epoch = -1
        self._tail_seen: Dict[str, int] = {}  # chat → the newest position a tail sweep read for (_tail_sweep)
        self._tail_epoch = -1
        self._tail_running = False
        self._missed_mu = threading.Lock()  # one weighing of the @s to tell at a time (_missed_flush)
        self._tail_wait: Dict[str, Tuple[int, float]] = {}  # chat → (sweep reads failed in a row, monotonic time of the next)
        self._link_up = threading.Event()
        # cleared from a start with a saved sign-in until the adapter took it, or it is given up: a send before that is
        # refused there, before it leaves (AgentRunner._sign_in_back waits for it)
        self.restored = threading.Event()
        self.restored.set()
        self._done_heard: set = set()  # chats the live link heard marked done in the service's client: ask about them
        self._done_ask = False  # ask the service about every chat that needs the user (after a catch-up)
        self._done_wake = threading.Event()
        self._done_mu = threading.Lock()  # a round's store reads and writes; shutdown and an account switch wait for it
        # An account switch's wipe (and the store's close), and every write of what an account's read or live link
        # brought (owned): never one between the wipe and the next account. Taken after _done_mu and /agent's own
        # locks, before self.lock and the store's lock; never held while waiting on the network.
        self._wipe_mu = threading.Lock()
        self._account_epoch = 0  # bumped when another account's sign-in wiped the store (account_epoch)
        # A sign-in's account is being taken in (the adapter may answer as it already): an account's work waits for
        # it (settle), then its generation decides. _owner: the account the store is bound to ("" before any).
        self._handoff = False
        self._handoff_by: Optional[threading.Thread] = None
        self._handed = threading.Event()
        self._handed.set()
        self._owner = ""
        self.done_rounds = 0  # finished rounds (tests wait on it)
        self.ready = threading.Event()
        self.closing = threading.Event()
        self._aux_stop = threading.Event()  # independent stop signal for spill & backend-retention sweeps
        self.reaction_archive = archive_reactions.ReactionArchive(self)  # (Platform.archive_reactions only)
        self._inflight: set = set()
        self._names: Dict[Tuple[str, str], str] = {}  # (the chat where names are its own, else "", user id) → name
        self.changed: Optional[Changed] = None
        self.agent: Optional[AgentRunner] = None
        self.channel: Optional[ChannelBridge] = None  # Persona's 渠道 (channel.py), made at the start with the agent
        self.people: Optional[People] = None  # who is a bot (made at the start, with the store)
        self._avatars_by: Optional[threading.Thread] = None  # the round asking the service for chats' pictures
        self._avatars_tried: Dict[str, float] = {}  # chat id → when its picture was last asked for (monotonic)
        self._mutes_by: Optional[threading.Thread] = None  # the round asking the service whether groups are muted
        self._mutes_tried: Dict[str, float] = {}  # chat id → when its mute state was last asked for (monotonic)
        self._inbox_mu = threading.Lock()
        self._inbox_cache: Optional[_InboxCollection] = None
        self._inbox_chats: Dict[str, tuple] = {}
        self._methods = {
            "status": self.m_status,
            "tools.list": lambda p: {"tools": toolmod.read_tools(self)},
            "tools.call": lambda p: toolmod.call_tool(self, p),
            "actions.list": lambda p: {"tools": toolmod.write_tools(self)},
            "actions.describe": lambda p: toolmod.describe(self, p),
            "actions.do": lambda p: toolmod.do(self, p),
            "inbox.collect": self.m_inbox_collect,
            "inbox.reply": self.m_inbox_reply,
            "thread.page": self.m_thread_page,
            "thread.media": lambda p: self._media(p, THREAD_MEDIA_MOST),
            "archive.changes": self.m_archive_changes,
            "archive.media": lambda p: self._media(p, ARCHIVE_MEDIA_MOST),
            "login.step": self.m_login_step,
            "logout": self.m_logout,
        }
        if "history" in self._capabilities():
            # only for a connector whose manifest declares it (the hub asks no other, and the method stays off then)
            self._methods["history.chats"] = self.m_history_chats
            self._methods["archive.history"] = self.m_archive_history
        caps = self._capabilities()
        if "settle" in caps:  # the Inbox's items read, done, answered or kept out in the service: the hub ends them
            self._methods["inbox.settle"] = self.m_inbox_settle
        if "snapshot" in caps:  # the assistant's live snapshot: the unread chats, from the store alone
            self._methods["snapshot.get"] = self.m_snapshot_get
        if "history_anchors" in caps and "history" in caps:  # the owner's own and @ lines, to import around them
            self._methods["history.anchors"] = self.m_history_anchors
        if "items" in self._capabilities():
            if platform.items_list is not None:
                self._methods["items.list"] = lambda p: platform.items_list(self, p)
            if platform.items_doc_title is not None:
                self._methods["items.doc_title"] = lambda p: platform.items_doc_title(self, p)
        self.outbound: Optional[Outbound] = None
        if OUTBOUND in self._capabilities():  # Persona's outbound sends (outbound.py): declared ones only, as history
            self.outbound = Outbound(self)
            self._methods["outbound.prepare"] = self.outbound.prepare
            self._methods["outbound.send"] = self.outbound.send
        for m in getattr(platform, "methods_off", ()) or ():
            self._methods.pop(m, None)
        self.ui: Optional[UI] = None
        self.today_api = None  # todayapi.TodayAPI, for a platform with today_api_callers and a socket from the host
        self.connector_on = True  # initialize's active.connectors names this connector (off: no link, no /agent)
        self.hub_role = "center"  # "member": another hub is primary, the chat-driven work (/agent, 代答) is its own
        self.hub_capabilities: frozenset = frozenset()  # initialize's hub.capabilities
        self.hub_scopes: Optional[frozenset] = None  # initialize's hub.scopes (None: a hub that does not say)
        self.link_watch = LinkWatch(self)  # tells the user when the live link stays down (linkwatch.py)

    # ------------------------------------------------------------------ the protocol

    def attach(self, peer: Peer) -> None:
        self.peer = peer

    def handle(self, method: str, params: Any) -> Any:
        params = params if isinstance(params, dict) else {}
        if method == "initialize":
            return self._initialize(params)
        if method == "manifest":
            return packaged_manifest(self.manifest)
        if not self.initialized:
            raise RPCError("还没有 initialize", "not_initialized")
        if method == "ping":
            return {}
        if method in ("ui.render", "ui.action"):  # the extension's pages and cards (ui.py), not the connector's
            if not self.ready.wait(STARTUP_WAIT):
                raise RPCError("扩展还在启动，请稍后再试")
            ui = self._ui()
            return ui.render(params) if method == "ui.render" else ui.action(params)
        if method == "usage.query":  # the sidebar's usage bars (contributes.usage): the platform's usage_query answers
            answer = getattr(self.platform, "usage_query", None)
            if answer is None:
                raise RPCError("未知方法 %s" % method, "unknown_method")
            if not self.ready.wait(STARTUP_WAIT):
                raise RPCError("扩展还在启动，请稍后再试", "busy")
            return answer(self._ui(), params)
        if method.startswith("channel."):  # Persona's 渠道 (channel.py)
            if not self.ready.wait(STARTUP_WAIT):
                raise RPCError("扩展还在启动，请稍后再试", "busy")
            if self.channel is None:
                raise RPCError("扩展没有启动起来，渠道不可用", "unavailable")
            return self.channel.handle(method[len("channel."):], params)
        if method.startswith("connector."):
            rest = method[len("connector."):]
            contribution = params.get("contribution")
            if contribution and contribution != self.cid:
                raise RPCError("没有连接器 %s" % contribution, "no_contribution")
            fn = self._methods.get(rest)
            if fn is not None:
                # (outbound.prepare: the hub gives all senders 4 seconds; one still starting is degraded, not waited for)
                wait = PREPARE_STARTUP_WAIT if rest == "outbound.prepare" else \
                    SNAPSHOT_STARTUP_WAIT if rest == "snapshot.get" else STARTUP_WAIT
                if rest != "status" and not self.ready.wait(wait):
                    raise RPCError("扩展还在启动，请稍后再试", "busy")
                return fn(params)
            if rest in UNDECLARED:
                raise RPCError("连接器 %s 没有声明这项能力：%s" % (self.cid, rest), "no_capability")
        raise RPCError("未知方法 %s" % method, "unknown_method")

    def on_event(self, name: str, params: Any) -> None:
        """Hub events: none subscribed; ignored."""

    def after(self, method: str, result: Any) -> None:
        if method == "initialize" and not self._started:
            self._started = True
            threading.Thread(target=self._startup, name="openmate-startup", daemon=True).start()

    def _initialize(self, params: dict) -> dict:
        if params.get("protocol") != PROTOCOL:
            raise RPCError("只支持扩展协议 %d" % PROTOCOL, "wrong_protocol")
        with self.lock:
            if not self.initialized:
                ext = params.get("extension") or params.get("plugin") or {}
                hub = params.get("hub") or {}
                config = params.get("config")
                self.config = dict(config_defaults(self.manifest))
                if isinstance(config, dict):
                    self.config.update({k: v for k, v in config.items() if v is not None})
                sec = params.get("secrets")  # the manifest's secrets the user set (never logged, never shown)
                self.secrets = {str(k): str(v) for k, v in sec.items() if v} if isinstance(sec, dict) else {}
                self.data_dir = (ext.get("data_dir") or self.env.get("PERSONA_EXTENSION_DATA")
                                 or self.env.get("PERSONA_PLUGIN_DATA")
                                 or os.path.join(os.path.expanduser("~"), ".openmate", self.manifest["id"]))
                self.hub = HubAPI(hub.get("url") or self.env.get("PERSONA_HUB_URL", ""),
                                  hub.get("token") or self.env.get("PERSONA_HUB_TOKEN", ""))
                self.tz = zone(hub.get("timezone") or "")
                active = params.get("active")
                if isinstance(active, dict):
                    # Persona lists the contributions that are on, and leaves an extension point out when none of
                    # its own is: no "connectors" key is this connector off. Only an older hub sends no active (on).
                    self.connector_on = self.cid in [str(c) for c in active.get("connectors") or []]
                self.hub_role = str(hub.get("role") or "center")
                caps = hub.get("capabilities")  # what this hub can do (tool_images: pictures in a tool's answer)
                self.hub_capabilities = frozenset(str(c) for c in caps) if isinstance(caps, list) else frozenset()
                scopes = hub.get("scopes")  # the hub API scopes this start's token was granted
                self.hub_scopes = frozenset(str(c) for c in scopes) if isinstance(scopes, list) else None
                self.initialized = True
                self._start_today_api()  # /health answers from now on: the host checks it as soon as this returns
        out = {"protocol": PROTOCOL, "id": self.manifest["id"], "version": self.manifest["version"]}
        contributes = self.manifest.get("contributes") or {}
        said = {k: contributes[k] for k in ("connectors", "channel") if contributes.get(k)}
        if said:
            out["contributes"] = said
        return out

    # ------------------------------------------------------------------ startup and shutdown

    def _startup(self) -> None:
        try:
            self.store = Store(os.path.join(self.data_dir, "openmate.db"),
                               legacy_blocked_texts=getattr(self.platform, "legacy_blocked_texts", ()) or ())
            cut = self.store.sends_interrupted()
            if cut:
                log.warning("%d send(s) were cut off by a restart: marked uncertain", cut)
            wcut = self.store.write_journal_interrupted()
            if wcut:
                log.warning("%d write_journal part(s) were cut off by a restart: marked uncertain", wcut)
            self.store.confirm_scope_prune()
            # what a stop left held in the middle of a send (a reply's place, a claimed fallback or timeout notice),
            # settled by the send journal (nothing is sent for it): all of it before the journal is pruned and before
            # the backend, the live link or the runner start. No message is taken in while a run is unsettled: a
            # /stop, an automatic answer's check of a quote, a bot's thread find a run by its replies' messages,
            # recorded here. Tried again (waiting longer each time) for as long as it takes; told once it takes long
            if not self._settle_cut_off():
                return  # (stopped meanwhile)
            self.store.sends_prune(time.time() - SENDS_KEEP)
            self.changed = Changed(self._emit_changed, self.timing.debounce)
            try:
                self.backend = self._make_backend(self.config, self.data_dir)
                self.backend.secrets = dict(self.secrets)  # the manifest's secrets the user set, for the adapter
                self.backend.on_credentials = self._credentials_rotated
                self.backend.on_credentials_sync = self._credentials_rotated_now
                self.backend.on_history = self._history_from_backend
                self.backend.on_history_for = self._history_for_account
                self.backend.on_history_checked = self.ingest_checked
                self.backend.on_projection_update = self._projection_update_from_backend
                self.backend.on_resync_required = self._on_resync_required
                self.backend.on_threads_changed = self._on_threads_changed
                self.backend.on_people_kinds = self._people_kinds_from_backend
                self.backend.on_chat_gone = self._chat_gone
                self.backend.on_doc_mention = self._doc_mention
                self.backend.on_chats_done = self._chats_done
                self.backend.on_reacted = self._reacted
                if self.platform.archive_reactions:
                    self.backend.on_own_reactions = self.reaction_archive.heard
                attach = getattr(self.backend, "attach_store", None)
                if callable(attach):
                    attach(self.store)
                self._note_backend_generation()
            except BackendError as e:
                self.setup_error = e.message
                self.setup_kind = e.kind
                log.warning("backend not available: %s", e.kind)
            if self.platform.start_services is not None:
                try:
                    self.platform.start_services(self)
                except Exception:
                    log.exception("the platform's optional services could not start")
            self.agent = AgentRunner(self)
            if not self.connector_on or self.hub_role == "member":
                # the user turned the connector off, or another hub does the chat-driven work: nothing answers or
                # reacts as the user from here (the pages still show what is stored)
                self.agent.enabled = False
                log.info("/agent and 代答 are off here (%s)", "the connector is off" if not self.connector_on else "a member hub")
            self.channel = ChannelBridge(self)
            self.people = People(self)
            self._owner = self.store.meta_get("account_id") or ""  # whose this store is
            if self.backend is not None:
                self.backend.core_account = self._owner
            creds = self._load_credentials()
            if self.creds == "error":
                self.restored.clear()  # saved, and not readable now: the next start may read it
            if creds is not None:
                self._credentials = creds
                if self.backend is not None:
                    self.backend.saved_credentials = dict(creds)  # before any sign-in step can reach the adapter
                self.creds = "present"
                name = self.store.meta_get("account_name")
                if name:
                    self.account = Account(self.store.meta_get("account_id"), name)
                if self.backend is not None and self.connector_on:
                    self._start_link(restore=True)  # off: no link, nothing received or sent in the user's name
            self.agent.start()
            self.channel.start()
            if self.backend is not None:  # the done marks, and the live link's watch (linkwatch.py)
                threading.Thread(target=self._done_loop, name="openmate-done", daemon=True).start()
            has_backend_retention = bool(
                self.backend is not None and getattr(self.backend, "has_retention_store", False)
            )
            if self.platform.message_retention and self._retention_days():
                self.store.observe_message_retention()
                threading.Thread(target=self._prune_loop, name="openmate-prune", daemon=True).start()
            elif self.platform.message_retention:
                self.store.reset_message_retention()
            if has_backend_retention:
                try:
                    self.backend.prune_retention()
                except Exception:
                    log.debug("startup backend retention prune deferred", exc_info=True)
                threading.Thread(target=self._backend_retention_loop, name="openmate-backend-prune", daemon=True).start()
            spill.start_spill_cleaner(stop_event=self._aux_stop)
            self._ui().update_badge()  # the hub forgets an extension's badges when it restarts
            if self.timing.warm_pages:
                self._ui().warm()
        except Exception:
            log.exception("startup failed")
            if not self.setup_error:
                self.setup_error = "扩展启动失败，详情见扩展日志"
        finally:
            self.ready.set()

    def _settle_cut_off(self) -> bool:
        """What a stop left held (agent.settle_cut_off), settled before anything else starts: tried again, each wait
        twice the one before (at most 5 s), until it is all settled; once that has taken cut_off_alert_after, the user
        is told (_cut_off_alert). False when the extension stops meanwhile."""
        began, wait, told = time.monotonic(), 0.05, False
        left = settle_cut_off(self.store)
        while left is None or left:
            if not told and time.monotonic() - began >= self.timing.cut_off_alert_after:
                told = True
                self._cut_off_alert(time.monotonic() - began)
            if self.closing.wait(wait):
                return False
            wait = min(wait * 2, 5.0)
            left = settle_cut_off(self.store, left)
        if told:
            log.warning("what a stop left held is settled after %ds: starting", int(time.monotonic() - began))
        return True

    def _cut_off_alert(self, waited: float) -> None:
        """The start is held by what a stop left held that the store will not let be settled: the user is told once,
        through the notice the link alerts use (linkwatch.py, its permission); the log says it either way."""
        log.warning("what a stop left held is still not settled after %ds: nothing is taken in until it is",
                    int(waited))
        watch = getattr(self, "link_watch", None)
        if watch is None or not watch.can_notify():
            return
        name = self.platform.name
        try:
            self.hub.request("POST", "/api/v1/notify", {
                "id": ("openmate-start-" + self.cid)[:56], "title": "%s扩展还没启动完" % name,
                "body": ("%s扩展启动时要先整理上次停下时没发完的回复，已经约 %d 秒没有整理完（扩展的本地数据出错了）。"
                         "整理完之前收不到新消息，「！」请求和自动代答也不工作；扩展会一直重试。") % (name, max(1, int(waited))),
                "push_level": "P1"}, timeout=NOTIFY_WAIT)
        except Exception as e:  # noqa: BLE001 (the start goes on waiting either way)
            log.info("the start's alert was not sent (%s)", type(e).__name__)

    def shutdown(self) -> None:
        self.closing.set()
        self._aux_stop.set()
        if self.agent is not None:
            self.agent._stop.set()  # first: what waits for the sign-in ends as stopped, kept for the next start
        self.restored.set()
        self._done_wake.set()
        with self.lock:  # no hand-over begins after this (_take_in checks closing under this lock)
            self._handed.set()  # nothing waits on a sign-in's hand-over any more (closing says no to all of it)
            ui = self.ui
        if ui is not None:
            ui.close()
        held = self._done_mu.acquire(timeout=5.0)  # a round touching the store finishes first
        if self.today_api is not None:
            try:
                self.today_api.stop()  # no new requests; those in flight finish (bounded) before the store closes
            except Exception:
                log.exception("stopping the 今天 API failed")
        with self.lock:
            self._next_link()
        if self.agent is not None:
            self.agent.stop()
        if self.channel is not None:
            self.channel.stop()
        if self.changed is not None:
            self.changed.stop()
        if self.backend is not None:
            try:
                self.backend.close()
            except Exception:
                pass
        if self.store is not None:
            with self._wipe_mu:  # after an ingest's last write, and none after it (it checks closing)
                self.store.close()
        if held:
            self._done_mu.release()

    # ------------------------------------------------------------------ calls to the hub over stdio

    def hub_call(self, method: str, params: dict, timeout: float = 30.0) -> Any:
        if self.peer is None:
            raise RPCError("没有和 hub 的连接", "closed")
        return self.peer.call(method, params, timeout)

    def _backend_id(self) -> str:
        return str(getattr(self.backend, "backend_id", "") or "default")

    def _read_states_active(self) -> bool:
        if not self.platform.read_states:
            return False
        if getattr(self.platform, "read_states_enabled", None) is False:
            return False
        if self.backend is not None and getattr(self.backend, "read_states_enabled", None) is False:
            return False
        return True

    def _settle_remote_read_active(self) -> bool:
        """Dimension 1: settle Inbox/snapshot by verified remote read_position."""
        if not self.platform.read_states or getattr(self.platform, "read_states_enabled", None) is False:
            return False
        if self.backend is not None:
            explicit = getattr(self.backend, "settle_remote_read", None)
            if explicit is not None:
                return bool(explicit)
            if getattr(self.backend, "read_states_enabled", None) is False:
                return False
        return True

    def _settle_own_reply_mode(self) -> str:
        """Dimension 2: 'legacy' (default for legacy backends), 'disabled', or 'strict' (live_new/messaging_manual only)."""
        if self.backend is not None:
            explicit = getattr(self.backend, "settle_own_reply", None)
            if explicit is False:
                return "disabled"
            if explicit is True:
                return "strict" if getattr(self.backend, "strict_origin", False) else "legacy"
        return "legacy"

    def _own_reply_settler(self) -> Optional[Callable[[dict], bool]]:
        mode = self._settle_own_reply_mode()
        if mode == "disabled":
            return lambda _r: False
        if mode == "strict":
            return views.strict_own_reply_settles
        return None

    def _settle_done_mark_active(self) -> bool:
        """Dimension 3 (Inbox / read_states / snapshot): settle by explicitly verified done_at.
        Legacy platforms with Platform.read_states=False (e.g. WeChat) remain False here so their
        done_marks continue to affect only ChatsToday.service_done."""
        if not self.platform.read_states or getattr(self.platform, "read_states_enabled", None) is False:
            return False
        if self.backend is not None:
            explicit = getattr(self.backend, "settle_done_mark", None)
            if explicit is not None:
                return bool(explicit)
            if getattr(self.backend, "read_states_enabled", None) is False:
                return False
        return True

    def _settle_done_poll_active(self) -> bool:
        """Whether the background done loop polls chat_done_states."""
        if self.backend is None:
            return False
        explicit = getattr(self.backend, "settle_done_mark", None)
        if explicit is not None:
            return bool(explicit)
        return bool(getattr(self.backend, "done_marks", False))

    def _settle_own_reaction_active(self) -> bool:
        """Dimension 4: settle needs / owner_response by own reaction (with strict timestamp enforcement when configured)."""
        if self.backend is not None:
            explicit = getattr(self.backend, "settle_own_reaction", None)
            if explicit is not None:
                return bool(explicit)
            return bool(getattr(self.backend, "done_marks", False))
        return False

    def _auto_settle_by_own_msg(self) -> bool:
        # Strict-origin external backends never advance read_states optimistically from local own messages;
        # own-reply settlement is controlled explicitly by settle_own_reply via first_origin filtering.
        if self.backend is not None and getattr(self.backend, "strict_origin", False):
            return False
        return (self._read_states_active()
                and bool(getattr(self.platform, "auto_settle_by_own_msg", True))
                and bool(getattr(self.backend, "auto_settle_by_own_msg", True)))

    def _is_readonly(self) -> bool:
        return bool(getattr(self.platform, "readonly_mode", False)) or bool(getattr(self.backend, "readonly_mode", False))

    def _note_backend_generation(self) -> None:
        """Track backend switches across restarts, bump backend_gen, and keep catch-up overlap safe on rollback."""
        if self.store is None:
            return
        bid = self._backend_id()
        prev = self.store.meta_get("active_backend")
        try:
            gen = int(self.store.meta_get("backend_gen") or 0)
        except ValueError:
            gen = 0
        owner = self.store.meta_get("account_id")
        if prev != bid:
            if prev:
                gen += 1
                self.store.meta_set("backend_gen", str(gen))
            if prev or getattr(self.backend, "archive_mute_fail_closed", False):
                # Clear stale cached mute states (including first-time upgrade from legacy store without active_backend).
                self.store.clear_mutes()
                with self.lock:
                    self._mutes_tried.clear()
            if prev and owner:
                row = self.store.sync_state_get(bid, owner, "global", "")
                if row and float(row.get("watermark_at") or 0) > 0:
                    safe = min(float(row["watermark_at"]), time.time() - self.timing.catchup_margin)
                    if safe > 0:
                        self.store.meta_set("last_live_at", str(safe))
        if owner and getattr(self.backend, "strict_origin", False):
            self.store.backfill_blocked_tombstones(owner)
        self.backend_generation = gen
        self.store.meta_set("active_backend", bid)

    def begin_backend_switch(self) -> int:
        """Freeze new writes, stop active links, and bump backend_generation while switching backends."""
        with self.lock:
            self._switching = True
            self._next_link()
            self.link, self.link_reason = "idle", ""
            self._link_up.clear()
        self.backend_generation += 1
        if self.store is not None:
            self.store.meta_set("backend_gen", str(self.backend_generation))
        return self.backend_generation

    def finish_backend_switch(self) -> None:
        with self.lock:
            self._switching = False

    def _known_accounts(self) -> set:
        """All account IDs known to belong to this local store or sealed credential buckets."""
        ids = set()
        if self._owner:
            ids.add(str(self._owner))
        if self.store is not None:
            aid = self.store.meta_get("account_id")
            if aid:
                ids.add(str(aid))
            for lock in self.store.account_locks_all():
                for k in ("core_account_id", "remote_user_id"):
                    v = str(lock.get(k) or "")
                    if v:
                        ids.add(v)
        buckets = []
        if isinstance(self._cred_vault, dict) and isinstance(self._cred_vault.get("backends"), dict):
            buckets.extend(v for v in self._cred_vault["backends"].values() if isinstance(v, dict))
        if isinstance(self._credentials, dict):
            buckets.append(self._credentials)
        for b in buckets:
            for k in ("user_id", "account_id", "account"):
                v = str(b.get(k) or "")
                if v:
                    ids.add(v)
        return ids

    def _verify_external_identity(self, acct: Account, proof: Optional[IdentityProof] = None) -> Optional[IdentityProof]:
        """Enforce strict four-tuple account lock across Hub/external modes AND cross-mode native fallback."""
        strict_locks = (
            self.store.strict_account_locks()
            if (self.store is not None and hasattr(self.store, "strict_account_locks"))
            else []
        )
        forbid = bool(self.backend is not None and getattr(self.backend, "forbids_account_switch", False))
        if not forbid and not strict_locks:
            return proof
        if forbid and proof is None and self.backend is not None:
            proof = self.backend.verify_identity()
        if proof is not None and forbid:
            if not proof.user_id:
                raise BackendError("外部服务未返回有效账号身份，暂未接管", "unreachable")
            if not proof.bootstrapped:
                raise BackendError("外部服务正在同步账号身份，暂未接管", "unreachable")
            if proof.session_user_id and proof.session_user_id != proof.user_id:
                raise BackendError("外部服务会话账号与缓存身份不一致，已拒绝接管", "config")
            if acct.id and proof.user_id != acct.id:
                raise BackendError("外部服务身份核验不一致，已拒绝接管", "config")
            if bool(getattr(self.backend, "hub_url", "")) and not str(proof.account_slot or "").strip():
                raise BackendError("外部服务未返回有效账号槽位，已拒绝接管", "config")
        target_uid = (proof.user_id if proof is not None and proof.user_id else "") or acct.id
        if not target_uid:
            raise BackendError("外部服务缺少账号 ID，已拒绝接管", "config")
        known = self._known_accounts()
        if known and target_uid not in known:
            raise BackendError("当前账号与本地已绑定账号不一致，已拒绝接管以保护本地数据（请换用独立数据目录或显式迁移）", "config")
        if self.store is not None:
            existing = self.store.meta_get("account_id")
            if existing and existing != target_uid:
                raise BackendError("当前共享数据目录已建立严格账号锁，禁止隐式换号清库（请换用独立数据目录或显式迁移）", "config")
            for slock in strict_locks:
                if slock.get("core_account_id") and slock["core_account_id"] != target_uid:
                    raise BackendError("当前共享数据目录已锁定账号 %s，禁止跨模式隐式换号清库（请换用独立数据目录或显式迁移）" % slock["core_account_id"], "config")
                if slock.get("remote_user_id") and slock["remote_user_id"] != target_uid:
                    raise BackendError("当前共享数据目录已锁定远端账号 %s，禁止隐式换号清库（请换用独立数据目录或显式迁移）" % slock["remote_user_id"], "config")
            if forbid:
                lock = self.store.account_lock_get(self._backend_id())
                if lock is not None:
                    if lock.get("core_account_id") and lock["core_account_id"] != target_uid:
                        raise BackendError("外部服务账号与已锁定核心账号不一致，已拒绝接管", "config")
                    if lock.get("remote_user_id") and lock["remote_user_id"] != target_uid:
                        raise BackendError("外部服务远端用户与已锁定账号不一致，已拒绝接管", "config")
                    if lock.get("remote_tenant_id"):
                        if proof is None or not proof.tenant_id or lock["remote_tenant_id"] != proof.tenant_id:
                            raise BackendError("外部服务租户缺失或与本地绑定租户不一致，已拒绝接管", "config")
                    if lock.get("hub_slot"):
                        if proof is None or not proof.account_slot or lock["hub_slot"] != proof.account_slot:
                            raise BackendError("外部服务账号槽位缺失或与本地绑定槽位不一致，已拒绝接管", "config")
        return proof

    def _record_account_lock(self, acct: Account, proof: Optional[IdentityProof] = None) -> None:
        if self.store is None or not acct.id or self.backend is None:
            return
        if not getattr(self.backend, "forbids_account_switch", False):
            return
        self.store.account_lock_set(
            self._backend_id(),
            acct.id,
            (proof.user_id if proof is not None and proof.user_id else acct.id),
            hub_slot=(proof.account_slot if proof is not None else ""),
            remote_tenant_id=(proof.tenant_id if proof is not None else ""),
            remote_account_id=(proof.account_slot if proof is not None else ""),
            session_fingerprint=(proof.session_user_id if proof is not None else ""),
            strict_no_wipe=True,
        )

    def _load_credentials(self) -> Optional[dict]:
        for attempt in range(3):
            try:
                res = self.hub_call("connector.secrets.load", {"contribution": self.cid}) or {}
                data = res.get("data") if isinstance(res, dict) else None
                if not data:
                    self._cred_vault = None
                    self.creds = "none"
                    return None
                raw = json.loads(base64.b64decode(data).decode("utf-8"))
                if not isinstance(raw, dict):
                    self._cred_vault = None
                    self.creds = "none"
                    return None
                bid = self._backend_id()
                if raw.get("_vault_version") == 2 and isinstance(raw.get("backends"), dict):
                    self._cred_vault = raw
                    bucket = raw["backends"].get(bid)
                    if isinstance(bucket, dict) and bucket:
                        return dict(bucket)
                    self.creds = "none"
                    return None
                if bid == "external":
                    # Preserve legacy bare LarkAgentX credentials in their own sealed bucket so switching back needs no QR.
                    self._cred_vault = {
                        "_vault_version": 2,
                        "active_backend": "external",
                        "backends": {"larkagentx": dict(raw)},
                    }
                    self.creds = "none"
                    return None
                self._cred_vault = None
                return raw
            except (ValueError, TypeError):
                log.warning("stored credentials are unreadable: treated as signed out")
                self.creds = "none"
                return None
            except RPCError as e:
                log.warning("secrets.load failed (%s), attempt %d", e.code or "error", attempt + 1)
                time.sleep(self.timing.secrets_retry)
        self.creds = "error"
        self.creds_error = "读取保存的登录信息失败，请重启扩展"
        return None

    def _save_credentials(self, creds: dict) -> None:
        bid = self._backend_id()
        if self._cred_vault is not None or bid == "external":
            base = dict(self._cred_vault) if isinstance(self._cred_vault, dict) else {"_vault_version": 2, "backends": {}}
            backends = dict(base.get("backends") or {})
            backends[bid] = dict(creds)
            payload = {"_vault_version": 2, "active_backend": bid, "backends": backends}
            self._cred_vault = payload
        else:
            payload = creds
        data = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
        self.hub_call("connector.secrets.save", {"contribution": self.cid, "data": data})

    def _rotation(self, creds: dict) -> tuple:
        with self._creds_cv:
            self._creds_seq += 1
            return self._creds_gen, self._creds_seq, dict(creds)

    def _credentials_rotated(self, creds: dict) -> None:
        """The adapter's session was refreshed: seal the new credentials in the background. One writer takes the
        newest handed over (older ones it has not started are skipped), so the hub never ends on stale ones; a write
        that failed is tried again (a few times) unless newer ones came meanwhile."""
        with self._creds_cv:  # numbered and queued at once: an older one can never take the place of a newer
            self._creds_seq += 1
            self._creds_next = (self._creds_gen, self._creds_seq, dict(creds))
            if self._creds_writer is None:
                self._creds_writer = threading.Thread(target=self._creds_write_loop, name="openmate-creds",
                                                      daemon=True)
                self._creds_writer.start()

    def _creds_write_loop(self) -> None:
        tries, last = 0, 0
        while True:
            with self._creds_cv:
                rot, self._creds_next = self._creds_next, None
                if rot is None:
                    self._creds_writer = None
                    return
            ok = False
            try:
                ok = self._seal_rotation(*rot, held=True)
            except Exception:
                log.exception("saving refreshed credentials failed")
            tries = 0 if ok else (tries + 1 if rot[1] == last else 1)  # counted per rotation
            last = rot[1]
            if not ok and tries < 4 and not self.closing.is_set():
                with self._creds_cv:
                    if self._creds_next is None and rot[0] == self._creds_gen and not self._creds_out:
                        self._creds_next = rot  # nothing newer: the same again, a little later
                self.closing.wait(self.timing.secrets_retry * tries)

    def _seal_rotation(self, gen: int, seq: int, creds: dict, held: bool = False) -> bool:
        """Write rotated credentials unless a sign-in or logout came after they were handed over, or newer ones are
        already written. held: one handed over in the background, which waits while a sign-in is being sealed (it
        is written after a sealed one only if no sign-in came between, never after one that failed)."""
        with self._creds_mu:
            if gen != self._creds_gen or self._creds_out:
                log.info("rotated credentials from a session that ended: not saved")
                return False
            if held and self._creds_hold:
                return False  # a sign-in is being sealed: tried again after it (or dropped when it moved gen on)
            if seq <= self._creds_sealed_seq:
                return True  # newer ones are sealed already
            if self.store is not None and isinstance(creds, dict):
                strict_locks = (
                    self.store.strict_account_locks()
                    if hasattr(self.store, "strict_account_locks")
                    else []
                )
                forbid = bool(self.backend is not None and getattr(self.backend, "forbids_account_switch", False))
                if strict_locks or forbid:
                    st = creds.get("state") if isinstance(creds.get("state"), dict) else {}
                    cand_ids = {
                        str(x).strip()
                        for x in (creds.get("account"), st.get("own_username"), st.get("username"))
                        if str(x or "").strip()
                    }
                    locked_ids = {
                        str(r.get("core_account_id") or "").strip()
                        for r in strict_locks if str(r.get("core_account_id") or "").strip()
                    } | {
                        str(r.get("remote_user_id") or "").strip()
                        for r in strict_locks if str(r.get("remote_user_id") or "").strip()
                    }
                    existing_acct = str(self.store.meta_get("account_id") or "").strip()
                    if existing_acct:
                        locked_ids.add(existing_acct)
                    if cand_ids and locked_ids and not cand_ids.issubset(locked_ids):
                        log.warning("rotated credentials conflict with strict account lock: not saved")
                        return False
            try:
                self._save_credentials(creds)
            except RPCError as e:
                log.warning("saving rotated credentials failed (%s)", e.code or "error")
                return False
            self._creds_sealed_seq = seq
            self._credentials = creds
            if self.backend is not None:
                self.backend.saved_credentials = dict(creds)
            return True

    def _history_from_backend(self, msgs: list) -> None:
        """Messages the adapter hands over as history: kept like a catch-up read, never acted on."""
        try:
            self.ingest(list(msgs), live=False)
        except Exception:
            if not self.closing.is_set():
                log.exception("the adapter's history could not be kept")

    def _history_for_account(self, msgs: list, account: str) -> None:
        """History the adapter says is this account's: kept only while it is the one signed in here."""
        try:
            epoch = self.account_epoch()
            new = self.ingest(list(msgs), live=False, account=account, epoch=epoch)
            if new and self.store.meta_get("initial_history_done") == "1":
                self._missed_note(new, time.time(), epoch)  # an @ that came while this was away: 自动代答 never saw it
        except Exception:
            if not self.closing.is_set():
                log.exception("the adapter's history could not be kept")

    def _projection_update_from_backend(
        self,
        msgs: list,
        account: str = "",
        *,
        auth_gen: Optional[int] = None,
        expected_versions: Optional[Dict[Tuple[str, str], int]] = None,
    ) -> None:
        """In-place reprojection / media-text enrichment update: never changes archive seq, handled marks, or origins.
        Strictly validates (account, auth_gen) under the owner lock and passes version guards to core store."""
        if self.store is None or not msgs:
            return
        try:
            with self.owned(None, account=account) as ok:
                if not ok:
                    return
                if auth_gen is not None and self.backend is not None and hasattr(self.backend, "_auth_generation"):
                    if int(getattr(self.backend, "_auth_generation")) != int(auth_gen):
                        return
                cur_acct = self.store.meta_get("account_id") or self._owner
                if account and cur_acct and cur_acct != account:
                    return
                acct_id = account or cur_acct
                updated = self.store.reproject_messages_in_place(
                    list(msgs),
                    account_id=acct_id,
                    expected_versions=expected_versions,
                )
            if updated:
                self.mark_changed("inbox", "chats")
        except Exception:
            if not self.closing.is_set():
                log.exception("the adapter's projection update could not be kept")

    def _credentials_rotated_now(self, creds: dict) -> bool:
        """Seal rotated credentials before the adapter uses them: in the caller's thread, in order with every other
        write. False when they were not written (a failure, or a logout or sign-in came first)."""
        return self._seal_rotation(*self._rotation(creds))

    # ------------------------------------------------------------------ the sent-as-user ledger

    def record_sent(self, chat_id: str, text: str, message_ref: str, reply_to: str = "", root: str = "",
                    session_id: str = "", machine_id: str = "", setting: str = "", summary: str = "",
                    target: Optional[Dict[str, Any]] = None, *, authored: str = "", tone_card: str = "",
                    tone_card_version: int = 0) -> None:
        """Tell the hub about a message sent in the user's name without the hub's gate (sent.record, which the
        manifest's sends_as_user allows), in the background: the send happened, so a failed record never undoes it.
        A gated write (actions.do) and the user's own Inbox Send are recorded by the hub, never here."""
        if target is None:  # a chat's message; a document's comment says its own target
            target = {"chat": chat_id}
            if root:
                target["thread"] = root
            if reply_to:
                target["reply_to"] = reply_to
        params: Dict[str, Any] = {"contribution": self.cid, "target": target, "text": (text or "")[:SENT_TEXT_MOST]}
        for k, v in (("summary", summary), ("message_ref", message_ref), ("session_id", session_id),
                     ("machine_id", machine_id), ("setting", setting)):
            if v:
                params[k] = v
        # who wrote the text and with which tone card (nwverse/persona#28377): only when the caller says so; a hub
        # from before these fields ignores them. A version goes only beside its card
        if authored:
            params["authored"] = authored
        if tone_card:
            params["tone_card"] = tone_card
            if tone_card_version:
                params["tone_card_version"] = int(tone_card_version)
        threading.Thread(target=self._record_sent, args=(params,), name="openmate-sent", daemon=True).start()

    def _record_sent(self, params: dict) -> None:
        waits = list(self.timing.sent_retry)
        while True:
            try:
                self.hub_call("sent.record", params)
                return
            except RPCError as e:
                code = e.code or ""
                retry_after = (e.data or {}).get("retry_after") if isinstance(e.data, dict) else None
                if code == "rate_limited" and waits:
                    try:
                        wait = min(60.0, max(0.0, float(retry_after)))
                    except (TypeError, ValueError):
                        wait = waits[0]
                elif code == "" and waits:  # the ledger could not be written: worth another try later
                    wait = waits[0]
                else:  # permission_denied, invalid_params, no_database, unknown_method (an older hub), closed, timeout
                    log.warning("sent.record failed (%s): the send is not in the hub's ledger", code or "error")
                    return
                waits.pop(0)
                if self.closing.wait(wait):
                    return

    def _emit_changed(self, scope: str) -> None:
        if self.peer is not None:
            self.peer.notify("connector.changed", {"contribution": self.cid, "scope": scope})
        if scope == "inbox":
            self._ui().update_badge()

    def _doc_mention(self, mention, account: str = "") -> None:
        """account: the account whose live link heard it, when the adapter says: one heard for an account signed out
        meanwhile is not taken."""
        if self.agent is not None:
            self.settle()
            with self.lock:
                if account and account != self._owner:
                    return
                epoch = self._account_epoch  # that account's store: claimed for it only (AgentRunner)
            try:
                self.agent.on_doc_mention(mention, epoch)
            except Exception:
                log.exception("a document mention was not taken")

    def _start_today_api(self) -> None:
        callers = tuple(getattr(self.platform, "today_api_callers", ()) or ())
        path = self.env.get("PERSONA_EXTENSION_SOCKET") or ""
        if not callers or not path:
            return
        from .todayapi import TodayAPI

        api = TodayAPI(self, path, callers)
        try:
            api.start()
        except OSError as e:
            log.warning("the 今天 API could not listen on the extension's socket (%s)", e.__class__.__name__)
            return
        self.today_api = api

    # ------------------------------------------------------------------ the service's done mark (Feishu's 完成)

    def _ask_kind(self, chat_id: str) -> bool:
        """Ask the backend now what the account of a direct chat is (WeChat looks it up), for the archive rule.
        Whether it was asked (False: signed out, or the request failed)."""
        if self.backend is None or self.store is None or not self.signed_in:
            return False
        chat = self.store.get_chat(chat_id) or {}
        # a backend's ask_kinds raises when the request failed (WeChat); people_kinds otherwise
        ask = getattr(self.backend, "ask_kinds", None) or self.backend.people_kinds
        try:
            ask([chat.get("peer_id") or chat_id])
            return True
        except Exception as e:
            log.info("an account could not be looked up for the archive (%s)", e.__class__.__name__)
            return False

    def _chat_gone(self, chat_id: str, account: str = "") -> None:
        """The account left or deleted a chat in the service: out of the lists until a newer message. account: whose
        link heard it, when the adapter says (one heard for an account signed out meanwhile is not kept)."""
        if self.store is None or self.closing.is_set() or not chat_id:
            return
        try:
            with self.owned(None, owner=account) as ok:
                if not ok:
                    return
                self.store.chat_gone(str(chat_id))
            self.mark_changed("inbox")
        except Exception:
            if not self.closing.is_set():
                log.exception("a chat gone could not be kept")

    def _people_kinds_from_backend(self, kinds: Dict[str, str]) -> None:
        """The backend learnt what someone is after it was asked (an official account found later): kept, and the
        pages and the badge count them again."""
        if self.store is None or self.closing.is_set():
            return
        try:
            kinds = {str(i): k for i, k in (kinds or {}).items() if i and k in ("bot", "user")}
            if kinds:
                self.store.set_people_kinds(kinds)
                self.mark_changed("inbox")
        except Exception:
            if not self.closing.is_set():
                log.exception("kinds from the backend could not be kept")

    def _chats_done(self, done: Dict[str, float]) -> None:
        """The live link heard chats marked done in the service's own client: ask about them (off its thread). A push
        says neither which message it covers nor whether one came after, so only the answer to a question counts."""
        self.ask_done(list(done or {}))

    def _reacted(self, message_ids: List[str]) -> None:
        """The live link heard the account react to messages: ask about their chats (off its thread)."""
        if self.store is None or self.closing.is_set():
            return
        try:
            self.ask_done(self.store.chats_of_messages(message_ids))
        except Exception:
            if not self.closing.is_set():
                log.exception("a reaction could not be taken")

    def ask_done(self, chat_ids: List[str]) -> None:
        """Ask the service soon whether these chats are done there (a backend with done_marks; others: nothing)."""
        if self.backend is None or not (self._settle_done_poll_active() or self._settle_own_reaction_active()):
            return
        with self.lock:
            self._done_heard.update(str(c) for c in chat_ids if c)
        self._done_wake.set()

    def _ask_done(self) -> None:
        with self.lock:
            self._done_ask = True
        self._done_wake.set()

    def _retention_days(self) -> int:
        """message_retention_days, where the platform supports main-cache pruning (Feishu): 0 keeps every message."""
        if not self.platform.message_retention:
            return 0
        return _int(self._declared("message_retention_days"), 0, 0, RETENTION_DAYS_MOST)

    def _backend_retention_loop(self) -> None:
        self.ready.wait()
        interval = max(60.0, float(self.timing.prune_every or 6 * 3600.0))
        while not self._aux_stop.wait(interval):
            if self.closing.is_set() or self.backend is None:
                return
            try:
                self.backend.prune_retention()
            except Exception:
                if not self.closing.is_set():
                    log.exception("pruning backend retention data failed")

    def _prune_loop(self) -> None:
        self.ready.wait()
        wait = self.timing.prune_first
        while not self.closing.wait(wait):
            wait = self.timing.prune_every
            try:
                self.prune_messages()
            except Exception:
                if not self.closing.is_set():
                    log.exception("pruning the local messages failed")

    def prune_messages(self, now: Optional[float] = None) -> int:
        """Prune local message cache (Feishu opt-in) and backend retention stores independently."""
        gone = 0
        days = self._retention_days()
        if self.platform.message_retention and days and self.store is not None:
            with self._done_mu:  # finish before the account's store is wiped or closed
                if self.closing.is_set():
                    return 0
                gone = self.store.prune_messages(days, now=now, stopping=self.closing.is_set)
            if gone:
                log.info("%d local message(s) older than %d day(s) deleted", gone, days)
        if self.backend is not None and hasattr(self.backend, "prune_retention"):
            try:
                if getattr(self.backend, "has_retention_store", False):
                    self.backend.prune_retention(now=now)
                elif days:
                    self.backend.prune_retention(days, now=now)
            except Exception:
                log.exception("pruning backend retention data failed")
        return gone

    def _done_loop(self) -> None:
        """The service's done mark as 处理完: the chats the live link heard about, at once; every chat that needs the
        user after each catch-up and every done_check (marks made while the link was down, or never pushed). While
        the link is not up nothing is asked: the catch-up after it comes back asks. Each turn first looks at the live
        link itself (link_watch: a link that stays down is told), whether it is up or not."""
        t = self.timing
        next_check = time.monotonic() + t.done_check
        next_tail = time.monotonic() + t.tail_sweep
        tails = t.tail_sweep > 0 and (getattr(self.backend, "feed_positions", False)
                                      or getattr(self.backend, "reconcile_provider", False))  # (_tail_sweep / three-chain)
        while not self.closing.is_set():
            done_marks = self._settle_done_poll_active() or self._settle_own_reaction_active()
            # without done marks only the link's watch has a time of its own (none: a change of the link wakes it)
            waits = [w for w in (max(0.0, next_check - time.monotonic()) if done_marks else None,
                                 max(0.0, next_tail - time.monotonic()) if tails else None,
                                 self.link_watch.due()) if w is not None]
            self._done_wake.wait(min(waits) if waits else None)
            self._done_wake.clear()
            if self.closing.is_set():
                return
            try:  # before the skip below: a link that is not up is just what it looks at
                self.link_watch.tick()
            except Exception:
                self.link_watch.rest()  # its next look after a check period, never at once again
                if not self.closing.is_set():
                    log.exception("the live link's watch failed")
            if tails and time.monotonic() >= next_tail:
                next_tail = time.monotonic() + t.tail_sweep
                if self.link == "up":
                    if getattr(self.backend, "reconcile_provider", False):
                        self._reconcile_soon()
                    else:
                        self._tail_sweep_soon()  # beside the done round, never in its way
            if not done_marks:
                continue
            with self.lock:
                heard, self._done_heard = self._done_heard, set()
                ask, self._done_ask = self._done_ask, False
            if time.monotonic() >= next_check:
                ask = True
            if ask:
                next_check = time.monotonic() + t.done_check
            if not (ask or heard) or self.link != "up":
                continue
            if ask:
                self._read_blank_soon()  # beside the done round, never in its way
                work = self._catchup_work
                if not self._catchup_running and (work is None or work.complete):
                    self._missed_flush()  # @s kept for later (the hour not over, a send to try again)
            try:
                n = self._done_round(None if ask else heard)
                if n:
                    log.info("%d need(s) marked done in the service's client: 处理完", n)
            except CredentialsExpired:
                log.info("could not ask which chats are done: the sign-in is gone")
            except BackendError as e:
                log.info("could not ask which chats are done: %s", e.kind)
            except Exception:
                if not self.closing.is_set():
                    log.exception("the done marks could not be applied")
            finally:
                self.done_rounds += 1

    def _done_round(self, only: Optional[set]) -> int:
        """One question to the service about the needs (those of only, or all) as they stand now; the answer is put
        on exactly those, unless the link, the account or the extension changed while it was out."""
        with self.lock:
            gen, epoch = self._gen, self._account_epoch
        with self._done_mu:
            if self.closing.is_set() or self.store is None:
                return 0
            today = ChatsToday(self)
            needs, marked = today.done_snapshot(only)
        if not needs:
            return 0
        done_active = self._settle_done_poll_active()
        react_active = self._settle_own_reaction_active()
        if not (done_active or react_active):
            return 0
        states: Dict[str, Optional[float]] = {}
        reacted: Dict[str, float] = {}
        failed: Optional[BackendError] = None
        if done_active:
            try:
                states = self.backend.chat_done_states([t["_chat"]["id"] for t in needs])
            except CredentialsExpired:
                raise
            except BackendError as e:
                failed = e
            if states and self._settle_done_mark_active():
                try:
                    self._note_done_states(dict(states), epoch)
                except Exception:
                    log.exception("the 完成 marks were not kept beside the read positions")
        agent = self.agent
        ignore = tuple(r for r in (getattr(agent, "ack", ""), getattr(agent, "fail_reaction", "")) if r)
        require_react_ts = bool(getattr(self.backend, "require_reaction_timestamp", False))
        unasked: set = set()
        if react_active:
            try:  # a reaction of the account's on the message that made the need: answered without words
                raw_reacted = self.backend.my_reactions([t["_version"] for t in needs], ignore)
            except CredentialsExpired:
                raise
            except BackendError as e:
                failed = failed or e
                states = {c: w for c, w in states.items() if w is not None}  # not known not to be answered: 恢复 marks stay
                raw_reacted = {}
            unasked = set(getattr(raw_reacted, "unasked", ()) or ())
            raw_types = getattr(raw_reacted, "types", None) or {}
            if require_react_ts:
                # Strict fallback rule: refuse to auto-settle from mine/is_mine without a positive reaction timestamp.
                reacted = {
                    mid: float(ts)
                    for mid, ts in (raw_reacted or {}).items()
                    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and float(ts) > 0.0
                }
                types = {mid: raw_types[mid] for mid in reacted if mid in raw_types}
            else:
                reacted = dict(raw_reacted or {})
                types = dict(raw_types)
            if failed is None or reacted:  # the Inbox's evidence of what the user did (owner_response): as read now
                try:
                    with self.owned(epoch) as ok:
                        if ok:
                            self.store.set_owner_reactions([
                                (t["_chat"]["id"], t["_version"],
                                 (types.get(t["_version"]) or "") if t["_version"] in reacted else None)
                                for t in needs if t["_version"] not in unasked])
                except Exception:
                    log.exception("keeping the reactions read failed")
        if failed is not None and not states and not reacted:
            raise failed
        if react_active:
            for t in needs:
                ver = t["_version"]
                if ver in reacted:
                    if require_react_ts:
                        states[t["_chat"]["id"]] = float(reacted[ver])
                    else:
                        states[t["_chat"]["id"]] = 0.0  # legacy: its version (no time to weigh), whatever 完成 said
                elif ver in unasked and states.get(t["_chat"]["id"]) is None:
                    states.pop(t["_chat"]["id"], None)  # its reactions are not known: a 恢复 mark stays
        with self._done_mu:
            with self.lock:
                same = gen == self._gen and epoch == self._account_epoch
            if not same or self.closing.is_set():
                return 0
            return today.service_done(needs, marked, states)

    def _ui(self) -> "UI":
        if self.ui is not None:
            return self.ui
        with self.lock:
            if self.ui is None:
                self.ui = UI(self, self.platform.ui_pages)
                if self.closing.is_set():
                    self.ui.close()
            return self.ui

    def mark_changed(self, *scopes: str) -> None:
        if self.changed is not None:
            for s in scopes:
                self.changed.mark(s)

    # ------------------------------------------------------------------ the live link

    @property
    def signed_in(self) -> bool:
        return self.creds == "present" and self.backend is not None

    def _start_link(self, restore: bool) -> None:
        started = time.time()
        with self._wipe_mu:
            with self.lock:  # a logout sets _creds_out first, then stops links under this lock
                if self.closing.is_set():
                    return
                if not restore and self._creds_out:
                    raise RPCError("登录过程中退出了登录，这次扫码作废，请重新扫码")
                gen = self._next_link()
                stop = threading.Event()
                self._link_stop = stop
                self.link, self.link_reason = "connecting", ""
                self.link_watch.saw("connecting")
                self._link_up.clear()
            self._record_catch_up_boundary(started)
        if restore:
            self.restored.clear()
        else:
            self.restored.set()
        threading.Thread(target=self._link_loop, args=(gen, stop, restore), name="openmate-link", daemon=True).start()

    def _record_catch_up_boundary(self, at: float, only_if_missing: bool = False) -> None:
        # The caller holds _wipe_mu. A failed checkpoint must never stop the listener.
        try:
            if not only_if_missing or not self.store.meta_get("catchup_before"):
                self.store.begin_catch_up(at, self._last_live_sent_at)
        except Exception as e:
            log.warning("catch-up: could not record the outage boundary (%s)", loggable(e))

    def _set_link(self, gen: int, state: str, reason: str = "") -> None:
        at = time.time()
        with self._wipe_mu:
            with self.lock:
                if gen != self._gen or self.closing.is_set():
                    return
                was_up = self.link == "up"
                if was_up:  # WeChat can also open a replacement event stream without a preceding down.
                    self._catchup_link += 1
                    self._cancel_catch_up_retry()
            # Serialize with a catch-up's completion and an account wipe. The app lock is free during SQLite writes.
            if was_up or state == "up":
                self._record_catch_up_boundary(at, only_if_missing=not was_up)
            with self.lock:
                if gen != self._gen or self.closing.is_set():
                    return
                line = "link %s: %s" % (state, loggable(reason)) if reason and state != "up" else "link %s" % state
                changed = state != self.link or line != self._link_line
                self._link_line = line
                self.link, self.link_reason = state, reason
                self.link_watch.saw(state)  # as it happens: the watch's looks may come later than the next change
                if state == "up":
                    self._link_up.set()
                else:
                    self._link_up.clear()
        if changed:
            log.info("%s", line)
            self._done_wake.set()  # the link's watch looks at the change (linkwatch.py)

    def _link_loop(self, gen: int, stop: threading.Event, restore: bool) -> None:
        t = self.timing
        backoff = t.backoff_min
        rechecks = 0  # restores after a refused sign-in (SignInRefused), since the link was last up
        recheck: Optional[Tuple[str, int]] = None  # the account and generation such a restore must find
        # the signin_recheck_at of the restore a refused sign-in waited for: it stays until that restore has a result
        # (taken, refused again or for good, failed otherwise, or this link's end), so the link's watch never takes
        # the moments the restore is out for a sign-in nothing tries again
        marker: Optional[float] = None
        try:
            while not stop.is_set() and gen == self._gen:
                kind, reason = "down", "连接断开了"
                if restore:
                    try:
                        # asked of the service, nothing taken yet: the adapter's session and any renewed credentials
                        # wait for the checks below (a refused sign-in's check must find the same account)
                        ready = self.backend.prepare_restore(dict(self._credentials or {}))
                        # checked and kept at once, never between a sign-in's (or a logout's) steps: one that came
                        # while this restore asked the service starts its own link (gen), and this one leaves the
                        # store alone
                        with self._login_lock:
                            if stop.is_set() or gen != self._gen:
                                self._drop_restore(ready)
                                return  # signed out or in again meanwhile: this restore is not the account's any more
                            if recheck is not None and (ready.account.id != recheck[0]
                                                        or self._account_epoch != recheck[1]):
                                # the saved sign-in tried again is not the account the link was for: never taken
                                self._drop_restore(ready)
                                log.warning("a refused sign-in tried again came back as another account: left expired")
                                self._set_link(gen, "expired", CredentialsExpired().message)
                                return
                            proof = getattr(ready, "proof", None)
                            strict_locks = (
                                self.store.strict_account_locks()
                                if (self.store is not None and hasattr(self.store, "strict_account_locks"))
                                else []
                            )
                            if getattr(self.backend, "forbids_account_switch", False) or strict_locks:
                                try:
                                    proof = self._verify_external_identity(ready.account, proof)
                                except BackendError as e:
                                    self._drop_restore(ready)
                                    if e.kind == "config":
                                        log.warning("external identity mismatch: refused restore without wiping store")
                                        self._set_link(gen, "error", e.message)
                                        self._recheck_over(marker)
                                        marker = None
                                        return
                                    raise
                            try:
                                acct = ready.take()  # the adapter's from now on (BackendError: its session moved on)
                            except BackendError as e:
                                self._drop_restore(ready)
                                if e.kind == "config":
                                    log.warning("restore adoption refused by config/lock check: %s", e.message)
                                    self._set_link(gen, "error", e.message)
                                    self._recheck_over(marker)
                                    marker = None
                                    return
                                raise
                            if proof is not None:
                                self._bind_account(acct, proof=proof)  # a sign-in stopped half-way may have left another account's store
                            else:
                                self._bind_account(acct)
                            self._remember_account(acct)
                        if recheck is not None:
                            log.info("a refused sign-in was taken again after %d check(s)", rechecks)
                        restore, recheck = False, None
                    except CredentialsExpired as e:
                        nxt = self._sign_in_recheck(gen, stop, e, rechecks)  # the next wait's marker, or expired for good
                        self._recheck_over(marker)  # (after the link says which)
                        marker = None
                        if nxt is None:
                            return
                        recheck, marker = nxt[:2], nxt[2]
                        rechecks += 1
                        continue
                    except BackendError as e:
                        kind = "error" if e.kind in ("proxy", "config") else "down"
                        self._set_link(gen, kind, e.message)
                        self._recheck_over(marker)  # a link down now; the next restore still checks the account
                        marker = None
                        self._rest(stop, min(backoff, SIGNED_OUT_WAIT) if e.kind == "hub_signed_out" else backoff)
                        backoff = min(backoff * 2, t.backoff_max)
                        continue
                    except Exception:
                        log.exception("restore failed")
                        self._set_link(gen, "down", "恢复登录时出错")
                        self._recheck_over(marker)
                        marker = None
                        self._rest(stop, backoff)
                        backoff = min(backoff * 2, t.backoff_max)
                        continue
                self._set_link(gen, "connecting")
                self.restored.set()  # not before: a send is refused while the link still says expired
                self._recheck_over(marker)  # the restore it waited for was taken
                marker = None
                up_at = [0.0]
                epoch = self.account_epoch()  # whose this connection is: what it hears is kept for that account only

                def on_link(state: str, why: str = "") -> None:
                    nonlocal rechecks
                    if gen != self._gen:
                        return
                    if state == "up":
                        up_at[0] = time.monotonic()
                        rechecks = 0
                        self._set_link(gen, "up")
                        self._request_catch_up(gen)
                    elif state == "expired":
                        self._set_link(gen, "expired", why or CredentialsExpired().message)
                    else:
                        self._set_link(gen, "down", why or "连接断开了")

                try:
                    self.backend.listen_with_recall(
                        lambda m, epoch=epoch: self._on_live(gen, m, epoch), on_link, stop,
                        lambda chat, mid, epoch=epoch: self._on_live_recalled(gen, chat, mid, epoch))
                except CredentialsExpired as e:
                    nxt = self._sign_in_recheck(gen, stop, e, rechecks)
                    if nxt is None:
                        return
                    recheck, marker = nxt[:2], nxt[2]
                    rechecks += 1
                    restore = True  # the saved sign-in, once more
                    continue
                except BackendError as e:
                    kind, reason = ("error" if e.kind in ("proxy", "config") else "down"), e.message
                except Exception:
                    log.exception("listen failed")
                    reason = "连接出错了"
                if stop.is_set() or gen != self._gen:
                    return
                if up_at[0] and time.monotonic() - up_at[0] >= t.stable_after:
                    backoff = t.backoff_min  # it was stable: start over
                with self.lock:
                    expired = self.link == "expired" and gen == self._gen
                if expired:
                    return
                self._set_link(gen, kind, reason)
                self._rest(stop, backoff)
                backoff = min(backoff * 2, t.backoff_max)
        finally:
            self.restored.set()  # taken above, or given up (an expired sign-in, another link's now)
            self._recheck_over(marker)

    @staticmethod
    def _rest(stop: threading.Event, seconds: float) -> None:
        """Wait before the next try to connect; no longer once this computer slept meanwhile (its clock went on, the
        program did not): awake for a few seconds only, it would be asleep again before the wait was over."""
        wall, ran = time.time(), time.monotonic()
        while not stop.is_set():
            left = seconds - (time.monotonic() - ran)
            if left <= 0 or (time.time() - wall) - (time.monotonic() - ran) > 10.0:
                return
            stop.wait(min(left, 1.0))

    @staticmethod
    def _drop_restore(ready) -> None:
        try:
            ready.drop()
        except Exception:
            log.exception("letting go of a restore not taken failed")

    def _recheck_over(self, at: Optional[float]) -> None:
        """The restore a refused sign-in waited for (signin_recheck_at, at) has its result: the mark goes, unless a newer
        wait's took its place; the link's watch looks again."""
        if at is None:
            return
        with self.lock:
            if self.signin_recheck_at != at:
                return
            self.signin_recheck_at = None
        self._done_wake.set()

    def _sign_in_recheck(self, gen: int, stop: threading.Event, e: CredentialsExpired,
                         done: int) -> Optional[Tuple[str, int, float]]:
        """The link's sign-in expired (e). A refusal (SignInRefused) of an account the store is bound to, with a check
        left in Timing.signin_rechecks: shown as expired, waited for here (a logout, a sign-in or the extension's end
        cancels the wait), then (account, generation) the next restore must find, and the signin_recheck_at it set,
        which stays until that restore has a result (_recheck_over). Anything else: expired for good (None), until
        the user signs in again."""
        waits = self.timing.signin_rechecks
        with self.lock:
            owner, epoch = self._owner, self._account_epoch
        if not isinstance(e, SignInRefused) or not owner or done >= len(waits):
            if isinstance(e, SignInRefused) and done:
                log.warning("the sign-in was still refused after %d check(s): left expired", done)
            self._set_link(gen, "expired", e.message)
            return None
        wait = float(waits[done])
        with self.lock:
            if gen != self._gen or stop.is_set():
                return None
            self.signin_recheck_at = at = time.time() + wait
        self._set_link(gen, "expired", "%s（%d 分钟后自动再确认一次；也可以退出后重新扫码）" % (e.message, max(1, round(wait / 60))))
        log.info("the sign-in was refused: checked again in %gs (%d of %d)", wait, done + 1, len(waits))
        if stop.wait(wait) or gen != self._gen:
            self._recheck_over(at)  # cancelled: signed out or in here, or the extension's end
            return None
        return owner, epoch, at

    # ------------------------------------------------------------------ whose the store is

    def account_epoch(self) -> int:
        """The account generation: it moves on when another account's sign-in wipes the store. Taken just before the
        service is asked (a read) or listened to (the live link), it says whose the answer is: the adapter takes the
        next account's session before the store is wiped for it, so what was asked under one generation is never the
        next account's own."""
        return self._account_epoch

    def settle(self) -> bool:
        """While a sign-in's account is being taken in (the adapter may answer as it already), wait until the store is
        bound to it (local store work under the switch's locks only): what an account's work does next is decided
        then, by its generation. False when the extension closes meanwhile (nothing goes on). Never under _wipe_mu or
        a lock the binding takes (People's, /agent's _mu); the binding itself never waits."""
        while self._handoff and self._handoff_by is not threading.current_thread():
            if self.closing.is_set():
                return False
            self._handed.wait()  # set when it is bound, or at shutdown (another hand-over may begin meanwhile)
        return not self.closing.is_set()

    def handing_off(self) -> bool:
        """A sign-in is being taken in right now (no wait): a check made meanwhile is made again after it."""
        return self._handoff and self._handoff_by is not threading.current_thread()

    def owns(self, epoch: Optional[int], account: str = "", owner: str = "", settle: bool = True) -> bool:
        """The store is still that of the account of epoch (None: whichever is signed in now), of account (the one
        signed in, when the adapter says whose) and of owner (the one the store is bound to), and it is open. A
        check alone, before work that would be wasted (after settle); a write takes owned."""
        if settle and not self.settle():
            return False
        with self.lock:
            return (epoch is None or epoch == self._account_epoch) and not self.closing.is_set() and (
                not account or (self.account is not None and self.account.id == account)) and (
                not owner or owner == self._owner)

    @contextlib.contextmanager
    def owned(self, epoch: Optional[int], account: str = "", owner: str = ""):
        """Hold off an account switch's wipe (and the store's close) while writing down what a read or a live line of
        one account brought: yields owns(epoch, account, owner). Only store work under it, nothing that waits on the
        network. A sign-in's hand-over is waited for first (settle)."""
        if not self.settle():
            yield False  # closing: no write, and no wait for the lock either
            return
        with self._wipe_mu:
            yield self.owns(epoch, account, owner, settle=False)

    def _bind_account(self, acct: Account, *, proof: Optional[IdentityProof] = None) -> None:
        """The store belongs to this account from now on: another account's chats and marks are forgotten first, in
        one transaction with the store's new owner; a store nobody had yet is this account's at once.
        When backend.forbids_account_switch is True, a mismatch raises BackendError and NEVER wipes the store."""
        if self.store is None or not acct.id:
            return
        existing = self.store.meta_get("account_id")
        forbid = bool(getattr(self.backend, "forbids_account_switch", False))
        strict_locks = self.store.strict_account_locks() if hasattr(self.store, "strict_account_locks") else []
        if forbid or strict_locks:
            known = self._known_accounts()
            locked_ids = {
                str(r.get("core_account_id") or "") for r in strict_locks if str(r.get("core_account_id") or "")
            } | {
                str(r.get("remote_user_id") or "") for r in strict_locks if str(r.get("remote_user_id") or "")
            }
            if ((existing and existing != acct.id)
                    or (known and acct.id not in known)
                    or (locked_ids and acct.id not in locked_ids)):
                raise BackendError(
                    "当前共享数据目录已建立严格账号锁，禁止隐式换号清库（请换用独立数据目录或显式迁移）",
                    "config",
                )
            if existing == acct.id:
                if forbid:
                    self._record_account_lock(acct, proof)
                return
            with self._done_mu:
                with self._wipe_mu:
                    self.store.meta_set("account_id", acct.id)
                    if forbid:
                        self._record_account_lock(acct, proof)
                    with self.lock:
                        self._owner = acct.id
            return
        if existing == acct.id:
            return
        # another account's, or nobody's yet (whatever a session not bound read into it is let go too: every store
        # has been bound at its first sign-in or restore since the first version)
        with self._done_mu:  # a done round of the account before must not write into this one's
            with self._wipe_mu:  # nor an ingest that asked the service before the switch
                self.store.wipe_account_data(acct.id)  # another account: the previous one's chats forgotten
                with self.lock:
                    self._mutes_tried.clear()  # its groups are asked about for the new account at once
                self._names.clear()  # and the names it looked up
                with self.lock:
                    self._account_epoch += 1
                    self.last_event = self._last_live_checkpoint = self._last_live_sent_at = 0.0
                    self._owner = acct.id
                    self.account = None  # until this one is remembered: nothing said to be the other's is kept
                    self._blank_tried = {}  # when the one before last tried an empty message is not this one's
                # after the generation moved on (what was on its way checks it again under their own locks)
                if self.people is not None:
                    self.people.forget()  # whom the one before was to ask about
                if self.agent is not None:
                    self.agent.forget()  # and what /agent posted for it (its echoes)

    def _remember_account(self, acct: Account) -> None:
        self.account = acct
        if acct.id:
            self._owner = acct.id
        if self.backend is not None and acct.id:
            self.backend.core_account = acct.id
        if self.store is not None:
            if acct.id:
                self.store.meta_set("account_id", acct.id)
            if acct.name:
                self.store.meta_set("account_name", acct.name)

    def _on_live(self, gen: int, msg: Message, epoch: Optional[int] = None) -> None:
        if gen != self._gen:
            return
        try:
            now = time.time()
            sent = float(msg.at or 0)
            sent_at = min(now, sent) if sent > 0 else 0.0
            new_chat = self._new_in_store(msg, epoch)
            self.ingest([msg], live=True, epoch=epoch, live_receipt=(gen, now, sent_at))
            if new_chat:
                self._read_page_before(msg, epoch)
        except Exception:
            if not self.closing.is_set():
                log.exception("a live message could not be stored")
                self._owe(msg, epoch)
            raise  # not taken: the backend must not count it delivered (it is delivered again, or read as history)

    # ------------------------------------------------------------------ live messages not stored, read again

    def _owe(self, msg: Message, epoch: Optional[int]) -> None:
        """A live message the store did not take, which the service will not deliver again (acked already): its chat's
        earliest such position is kept, and soon (catchup_retry_min) the chat is read back past it, as history: what
        came after it and was stored never hides it, and nothing in it is acted on again (/agent, 自动代答). Owed by the
        account, it is read on the link there is now: one signed in again since it was heard (its write failing only
        after) does not leave it to that link's next catch-up."""
        if getattr(self.backend, "live_redelivered", False):
            return  # delivered again by the backend itself (WeChat's cursor stays before it)
        if msg.position <= 0 or not msg.chat_id:
            log.warning("a live message not stored has no place in its chat's history: it cannot be read again")
            return
        n, _ = self._owe_at(msg.chat_id, int(msg.position), float(msg.at or 0.0), epoch)
        if n is not None:
            log.warning("a live message was not stored: its chat is read again as history from its place "
                        "(%d chat(s) owed)", n)

    def _owe_at(self, chat_id: str, pos: int, at: float, epoch: Optional[int], start: int = 0,
                floor: float = 0.0, kind: int = OWED_LIVE, gap: Optional[bool] = None) -> Tuple[Optional[int], bool]:
        """The chat owes a read back to pos (its message at that time), from before start (0: from the newest), never
        past floor (a time; 0: none) once pos is passed, for kind (OWED_LIVE, OWED_PAGE, OWED_GAP): kept (in memory and
        the store's meta) and read soon; gap: a catch-up's (its @s noted: _missed_note; by default a gap's kind is). A
        chat owed already takes it in (_owed_merge). (the chats owed now, None when
        not owed: another account's by now, or dropped at the cap; whether it is written down in the store as owed,
        merged and capped, which a catch-up waits for before it takes the chat as read)."""
        with self.lock:
            now_epoch, now_gen = self._account_epoch, self._gen
            if epoch is not None and epoch != now_epoch:
                return None, False  # another account's by now
            if self._owed_epoch != now_epoch:
                self._owed, self._owed_epoch, self._owed_wait = {}, now_epoch, {}
            entry = [int(pos), float(at), 0.0, int(start), 0, float(floor), int(kind),
                     0 if floor else int(pos), int(kind == OWED_GAP if gap is None else gap)]
            cur = self._owed.get(chat_id)
            if cur is None:
                cur = self._owed[chat_id] = entry
            else:
                _owed_merge(cur, entry)
            cur[2] = time.time()
            self._owed_n += 1
            cur[4] = self._owed_n  # a read back under way, from a snapshot before it, writes nothing off
            self._owed_prune()
        kept = self._owed_keep(now_epoch)  # (merged with the store's and capped there too)
        with self.lock:  # still owed once merged and capped: written down so (kept), or kept in memory meanwhile
            here = self._owed_epoch == now_epoch and chat_id in self._owed
            n = len(self._owed)
        self._owed_soon(now_gen, self.timing.catchup_retry_min)
        return (n if here else None), kept and here

    def _owed_prune(self) -> None:
        """Over OWED_MOST (self.lock held): the least kind goes first (_OWED_RANK), the one owed longest of it."""
        while len(self._owed) > OWED_MOST:
            self._owed.pop(min(self._owed, key=lambda c: (_OWED_RANK.get(self._owed[c][6], 0), self._owed[c][2])))

    def _new_in_store(self, msg: Message, epoch: Optional[int]) -> bool:
        """Whether a live message is the first the store has of its chat (and the chat has messages before it): a
        chat joined after someone @-ed the user there, or whose first push came late (12-10: an @ read 13 hours on)."""
        if (msg.position <= 1 or not msg.chat_id or self.store is None
                or getattr(self.backend, "live_redelivered", False)):
            return False
        with self.lock:
            if self._stored_epoch != self._account_epoch:
                self._stored_chats, self._stored_epoch = set(), self._account_epoch
            if msg.chat_id in self._stored_chats or (epoch is not None and epoch != self._account_epoch):
                return False
        try:
            new = self.store.newest_position(msg.chat_id) is None
        except Exception as e:  # the message itself is stored either way
            log.info("whether a chat is new to the store could not be read (%s)", type(e).__name__)
            return False
        with self.lock:
            if self._stored_epoch == self._account_epoch:
                self._stored_chats.add(msg.chat_id)
        return new

    def _read_page_before(self, msg: Message, epoch: Optional[int]) -> None:
        """The page before a chat's first live message, read soon as history (owed: _owe_at), so what was said there
        before it (an @ of the user too) is in the Inbox, not only once a catch-up happens to read the chat."""
        try:
            n, _ = self._owe_at(msg.chat_id, max(1, int(msg.position) - max(1, self.timing.catchup_messages)),
                                float(msg.at or 0.0), epoch, start=int(msg.position), kind=OWED_PAGE)
        except Exception as e:  # (the live message itself is stored: never owed or raised again for this)
            log.info("the page before a chat's first live message could not be owed (%s)", type(e).__name__)
            return
        if n is not None:
            log.info("a chat new to the store: the page before its first live message is read as history soon")

    def _owed_keep(self, epoch: int) -> bool:
        """What is owed now, written to the store: only once what the store kept from before (a run before this one)
        is merged in (_owed_sync), so a new gap never writes over an older one not read back yet. False when it was
        not written (kept in memory meanwhile)."""
        with self._owed_mu:
            if not self._owed_sync(epoch):
                log.info("the chats owed a read again were not written: what the store kept could not be read first")
                return False
            with self.lock:
                if epoch != self._account_epoch:
                    return False
                owed = {c: v[:4] if not v[5] and v[6] == OWED_LIVE and not v[8] else v[:4] + [v[5], v[6], v[7], v[8]]
                        for c, v in self._owed.items()}
            try:
                with self.owned(epoch) as ok:
                    if not ok:
                        return False
                    if owed:
                        self.store.meta_set(OWED, json.dumps(owed, separators=(",", ":")))
                    else:
                        self.store.meta_delete(OWED)
            except Exception as e:  # the store failing is why most are owed: kept in memory meanwhile
                log.info("the chats owed a read again could not be kept in the store (%s)", type(e).__name__)
                return False
        return True

    def _owed_sync(self, epoch: int) -> bool:
        """The owed chats the store kept (runs before this one's) merged into this run's, once per account generation:
        each chat's earliest place is kept. False when the store cannot be read (nothing may be written over it)."""
        with self.lock:
            if epoch != self._account_epoch:
                return False
            if self._owed_synced == epoch:
                return True
        kept: Dict[str, list] = {}
        try:
            with self.owned(epoch) as ok:
                if not ok:
                    return False
                raw = self.store.meta_get(OWED)
            doc = json.loads(raw) if raw else {}
            if isinstance(doc, dict):
                for c, v in doc.items():
                    if (isinstance(v, list) and 3 <= len(v) <= 8 and all(isinstance(x, (int, float)) for x in v)
                            and int(v[0]) > 0):
                        floor = float(v[4]) if len(v) >= 5 else 0.0
                        kind = int(v[5]) if len(v) >= 6 and int(v[5]) in _OWED_RANK else (
                            OWED_GAP if floor else OWED_LIVE)
                        reach = int(v[6]) if len(v) >= 7 else (0 if floor else int(v[0]))
                        gap = int(bool(v[7])) if len(v) >= 8 else int(kind == OWED_GAP)
                        kept[str(c)] = [int(v[0]), float(v[1]), float(v[2]), int(v[3]) if len(v) >= 4 else 0, 0,
                                        floor, kind, reach, gap]
        except Exception as e:
            log.info("the chats owed a read again could not be read from the store (%s)", type(e).__name__)
            return False
        with self.lock:
            if epoch != self._account_epoch:
                return False
            if self._owed_epoch != epoch:
                self._owed, self._owed_epoch = {}, epoch
            if self._owed_synced != epoch:
                for c, v in kept.items():
                    self._owed_n += 1
                    cur = self._owed.get(c)
                    if cur is None:
                        v[4] = self._owed_n
                        self._owed[c] = v
                        continue
                    _owed_merge(cur, v)  # (failed again in this run: read back from the newest)
                    cur[2] = max(cur[2], v[2])
                    cur[4] = self._owed_n  # a read back from a snapshot before this merge writes nothing off
                self._owed_prune()  # the store's and this run's together, then the cap
                self._owed_synced = epoch
            return True

    def _owed_load(self, epoch: int) -> Dict[str, list]:
        """What is owed (this run's, and the store's from runs before, merged into this run's once)."""
        self._owed_sync(epoch)
        with self.lock:
            if epoch != self._account_epoch or self._owed_epoch != epoch:
                return {}
            return {c: list(v) for c, v in self._owed.items()}

    def _owed_soon(self, gen: int, delay: float) -> None:
        with self.lock:
            if gen != self._gen or self.closing.is_set() or self._owed_timer is not None:
                return  # gone, or due on this link already (one pending is always this link's: _next_link)

            def due():
                with self.lock:
                    if self._owed_timer is timer:
                        self._owed_timer = None
                self._request_owed(gen)

            timer = Timer(delay, due)
            timer.daemon = True
            self._owed_timer = timer
            timer.start()

    def _request_owed(self, gen: int) -> None:
        """Read the owed chats again on the catch-up thread (after any catch-up queued there)."""
        with self.lock:
            if gen != self._gen or self.closing.is_set():
                return
            self._owed_due = True
            if self._catchup_running:
                return
            self._catchup_running = True
            self._catchup_done.clear()
        threading.Thread(target=self._catch_up_loop, name="openmate-catchup", daemon=True).start()

    def _settle_owed(self) -> None:
        """Each owed chat read back, from its newest message (or where the read before stopped) to its earliest
        position owed (catchup_max_pages pages at a time), as history; once reached, no longer owed, unless it came to
        owe more after this round's snapshot (another of its live messages failed, or the store's older gap was merged
        in): then it stays owed, its earliest place read from the newest. A chat deeper than that is read on from where
        it stopped soon after (catchup_retry_min), never dropped before its place is reached. A round reads
        catchup_budget messages at most (the rest goes on in the next). A chat that cannot be read now stays owed and
        waits a doubling time before it is tried again (the others go on meanwhile); one the service says is gone
        (not_found) is owed no more."""
        with self.lock:
            gen, epoch = self._gen, self._account_epoch
            if self.link != "up" or self.closing.is_set() or self.store is None:
                return
        owed = self._owed_load(epoch)
        if not owed:
            return
        t = self.timing
        failed = 0
        short = False  # a chat read back as far as one read (or the round's budget) goes, not to its place yet
        # a round's messages, and its requests apart (one that fails counts too): catchup_budget, a page a request
        budget = [max(1, t.catchup_budget), max(1, -(-t.catchup_budget // max(1, t.catchup_messages)))]
        for chat_id, (pos, _, _, start, mark, floor, kind, reach, gap) in owed.items():
            with self.lock:
                if gen != self._gen or epoch != self._account_epoch or self.link != "up" or self.closing.is_set():
                    return
                wait = self._owed_wait.get(chat_id)
            if budget[0] <= 0 or budget[1] <= 0:
                short = True  # the round's budget is spent: the rest in the next round
                break
            if wait is not None and wait[2] == gen and wait[0] >= 2 and wait[1] > time.monotonic():
                # failing again and again: it waits its own doubling time (the link's retries still count it), the
                # others are read meanwhile
                failed += 1
                continue
            try:
                got = self._read_owed(chat_id, pos, start, gen, epoch, floor, budget, reach, gap)
            except CredentialsExpired:
                return
            except BackendError as e:
                if e.kind == "not_found":  # the chat is gone (left, dissolved): nothing to read back any more
                    with self.lock:
                        cur = self._owed.get(chat_id)
                        if cur is not None and cur[4] == mark:
                            del self._owed[chat_id]
                        self._owed_wait.pop(chat_id, None)
                    self._owed_keep(epoch)
                    log.info("a chat owed a read again is gone (not_found): owed no more")
                    continue
                failed += 1
                with self.lock:
                    if gen == self._gen:  # (a failure of the link before counts on that link only)
                        tries = (wait[0] if wait and wait[2] == gen else 0) + 1
                        self._owed_wait[chat_id] = (tries, time.monotonic() + min(
                            t.catchup_retry_min * 2 ** (tries - 1), t.catchup_retry_max), gen)
                log.info("a chat owed a read again could not be read (%s): later", e.kind)
                continue
            except Exception:
                failed += 1
                if not self.closing.is_set():
                    log.exception("reading again a chat owed failed")
                continue
            if got is None:
                return  # the link or the account changed meanwhile
            reached, deepest = got
            with self.lock:
                if epoch != self._account_epoch:
                    return
                self._owed_wait.pop(chat_id, None)
                cur = self._owed.get(chat_id)
                if cur is not None and cur[4] == mark:  # it owes no more than in the snapshot read from (_owed_n)
                    if reached:
                        del self._owed[chat_id]
                    elif deepest:
                        cur[3] = deepest  # read back this far: the next read goes on from here
                left = len(self._owed)
            self._owed_keep(epoch)
            if reached:
                log.info("a chat owed a read again was read back to its place (%d chat(s) still owed)", left)
            else:
                short = True
                log.info("a chat owed a read again was read back as far as this round goes, not to its place yet: "
                         "read on soon")
        with self.lock:
            if gen != self._gen:
                return  # the link before's round: its failures and its next read were its own
            self._owed_tries = self._owed_tries + 1 if failed else 0
            tries = self._owed_tries
        if short:  # going deeper each time (the read stops when its cursor does not): on soon
            self._owed_soon(gen, t.catchup_retry_min)
        elif failed and tries <= t.catchup_retries:
            self._owed_soon(gen, min(t.catchup_retry_min * 2 ** (tries - 1), t.catchup_retry_max))

    def _read_owed(self, chat_id: str, pos: int, start: int, gen: int, epoch: int, floor: float = 0.0,
                   budget: Optional[List[int]] = None, reach: int = 0, gap: int = 0) -> Optional[Tuple[bool, int]]:
        """Read back from before start (0: the newest) toward pos, catchup_max_pages pages at most and while budget
        ([messages, requests], spent here; a page takes at most the messages left) lasts: (True, _) once pos was
        reached (or nothing is older, or a page past reach reached floor, a time: a catch-up's gap), (False, the
        oldest position read) at the page limit or the budget's end, None when the link or the account changed
        meanwhile. Nothing from before floor is kept, but at reach or above (a lost message whose time may be
        unknown). One with a catch-up's gap in it (gap) notes the @s it reads in (_missed_note)."""
        t = self.timing
        before: Optional[int] = start if start > 0 else None
        for _ in range(max(1, t.catchup_max_pages)):
            limit = t.catchup_messages
            if budget is not None:
                if budget[0] <= 0 or budget[1] <= 0:
                    break  # the round's budget is spent: on from here in the next
                limit = max(1, min(limit, budget[0]))
                budget[1] -= 1  # (a request, whatever comes of it)
            got = self.backend.history(chat_id, before, limit)
            if gen != self._gen or epoch != self._account_epoch:
                return None
            if budget is not None:
                budget[0] -= max(1, len(got))
            # a catch-up's gap keeps nothing from before its floor (as the catch-up itself would not have)
            keep = [m for m in got if not 0 < m.at < floor or (reach and m.position >= reach)] if floor else got
            added = self.ingest(keep, live=False, epoch=epoch, catchup=True)
            if gap:
                self._missed_note(added, time.time(), epoch)  # (all said before this read: none came live)
            if not got:
                return True, 0
            oldest = paging.oldest_place([m.position for m in got])
            if oldest <= pos:
                return True, 0
            if floor and (not reach or oldest <= reach) and any(0 < m.at < floor for m in got):
                return True, 0  # a gap read back as far as its catch-up would have (past what must be reached)
            if before is not None and oldest >= before:
                raise BackendError("历史消息的游标没有前进", "unreachable")
            before = oldest
        return False, int(before or 0)

    def _record_live_receipt(self, gen: int, at: float, sent_at: float) -> None:
        # Called under the ingest's account lock before the message is handed to /agent.
        with self.lock:
            if gen != self._gen or self.closing.is_set():
                return
            self.last_event = max(self.last_event, at)
            if sent_at <= self._last_live_sent_at:
                return
            self._last_live_sent_at = sent_at
            if sent_at < self._last_live_checkpoint + 60:
                return
            self._last_live_checkpoint = sent_at
        try:
            self.store.meta_set("last_live_at", str(sent_at))
        except Exception as e:
            log.warning("catch-up: could not save the last live receipt (%s)", loggable(e))

    def _on_live_recalled(self, gen: int, chat_id: str, message_id: str, epoch: int) -> None:
        if gen != self._gen:
            return
        if self.store is not None and chat_id and message_id:
            try:
                with self.owned(epoch) as ok:
                    if ok:
                        owner = self.store.meta_get("account_id") or self._owner
                        notice = "[撤回了一条消息]" if getattr(self.platform, "connector_id", "") == "matewechat" else ""
                        self.store.mark_tombstone(
                            owner, chat_id, message_id, state="recalled", reason="live_event", notice=notice
                        )
            except Exception:
                log.exception("could not persist recall tombstone")
        if self.agent is not None:
            self.agent.on_recalled(chat_id, message_id, epoch)

    def _next_link(self) -> int:
        """A new generation of the link (call with self.lock held): signed in again, signed out, given up or closing.
        What the one before had going stops with it: its link, its catch-up's retry and its read again of the owed
        chats. That timer would only be refused when it went off (another link's), and while it was pending the next
        link could not have its own (_owed_soon), its gaps waiting for its next catch-up."""
        self._gen += 1
        self._link_stop.set()
        self._cancel_catch_up_retry()
        if self._owed_timer is not None:
            self._owed_timer.cancel()
            self._owed_timer = None
        self._owed_tries = 0  # a few times on each link: the one before giving up does not stop this one's
        self._owed_wait = {}  # and each chat is tried afresh on it
        self._tail_wait = {}
        return self._gen

    def _cancel_catch_up_retry(self) -> None:
        # Call with self.lock held.
        if self._catchup_timer is not None:
            self._catchup_timer.cancel()
            self._catchup_timer = None

    def _request_catch_up(self, gen: int, resume: bool = False) -> None:
        """Queue a link-up or a retry behind any history read already in flight."""
        with self.lock:
            if gen != self._gen or self.closing.is_set():
                return
            self._cancel_catch_up_retry()
            self._catchup_pending = (gen, self._catchup_link, resume)
            self._catchup_done.clear()
            if self._catchup_running:
                return
            self._catchup_running = True
        threading.Thread(target=self._catch_up_loop, name="openmate-catchup", daemon=True).start()

    def _catch_up_loop(self) -> None:
        while True:
            with self.lock:
                request, self._catchup_pending = self._catchup_pending, None
                owed, self._owed_due = self._owed_due, False
                if request is None and not owed:
                    self._catchup_running = False
                    self._catchup_done.set()
                    return
            if request is not None:
                self._catch_up(*request)
            try:  # after each catch-up too: what is owed from before (a run before this one, a read that failed)
                self._settle_owed()
            except Exception:
                if not self.closing.is_set():
                    log.exception("reading again the chats owed failed")
            work = self._catchup_work
            if work is not None and work.complete:
                self._missed_flush()  # what a gap read back brought in too

    def _new_catch_up(self, gen: int, link: Optional[int] = None) -> _CatchUp:
        with self._wipe_mu:
            with self.lock:
                epoch = self._account_epoch
                if link is None:
                    link = self._catchup_link
                elif gen != self._gen or link != self._catchup_link or self.link != "up" or self.closing.is_set():
                    raise _CatchUpInterrupted
            started = time.time()
            first = self.store.meta_get("initial_history_done") != "1"

            def mark(key: str) -> float:
                try:
                    return float(self.store.meta_get(key) or 0)
                except ValueError:
                    return 0.0

            caught_up_at = mark("caught_up_at")
            before = mark("catchup_before") or caught_up_at or None
            alive = max(caught_up_at, mark("catchup_alive"))
            oldest = started - self.timing.inbox_window
            since = max(oldest, alive - self.timing.catchup_margin) if alive else oldest
            list_cutoff = max(since, mark("catchup_list_cutoff"))
            progress = self.store.catchup_progress()
        return _CatchUp(gen, link, epoch, started, before, since, list_cutoff, first,
                        mode="count" if first or self.timing.catchup_chats <= 0 else "time",
                        checkpoints={cid: row[0] for cid, row in progress.items() if row[2] is None},
                        debts={cid: row for cid, row in progress.items() if row[2] is not None})

    def _check_catch_up_link(self, cycle: _CatchUp) -> None:
        if (cycle.gen != self._gen or cycle.link != self._catchup_link or self.link != "up"
                or self.closing.is_set() or cycle.epoch != self._account_epoch):
            raise _CatchUpInterrupted

    def _schedule_catch_up_retry(self, cycle: _CatchUp, attempt: _CatchUpAttempt) -> str:
        """The next round on this connection. A round that failed nowhere and added messages (it stopped at the page or
        message cap with more to read) goes on after catchup_retry_min; one that failed, or added nothing, waits twice
        as long as the one that failed before it, up to catchup_retry_max. Paging that makes progress never pushes the
        wait of a later failure up."""
        t = self.timing
        with self.lock:
            if cycle.complete or cycle.gen != self._gen or cycle.epoch != self._account_epoch or self.closing.is_set():
                return "none"
            if cycle.link != self._catchup_link or self.link != "up":
                return "on reconnect"
            if cycle.first or self._catchup_pending:
                return "none"
            if cycle.retries >= t.catchup_retries:
                return "on reconnect"
            if "failed" not in attempt.reasons and attempt.messages_added > 0:
                delay = t.catchup_retry_min
            else:
                delay = min(t.catchup_retry_min * 2 ** cycle.failures, t.catchup_retry_max)
                cycle.failures += 1
            cycle.retries += 1

            def retry():
                with self.lock:
                    if self._catchup_timer is timer and cycle.gen == self._gen:
                        self._request_catch_up(cycle.gen, resume=True)

            timer = Timer(delay, retry)
            timer.daemon = True
            self._catchup_timer = timer
            timer.start()
            return rfc3339(time.time() + delay) + " (in %gs)" % delay

    def _catch_up_add(self, cycle: _CatchUp, chat_id: str, one_page: bool = False) -> None:
        if chat_id in cycle.done or chat_id in cycle.pending:
            return
        cycle.pending[chat_id] = None
        if one_page and chat_id not in cycle.debts:
            cycle.one_page.add(chat_id)

    def _read_recent_page(self, cycle: _CatchUp, attempt: _CatchUpAttempt, limit: int,
                          cursor: Optional[str]) -> Optional[RecentChatsPage]:
        try:
            page = self.backend.recent_chats_page(limit, cursor)
        except BackendError:
            raise
        except Exception as e:
            log.exception("catch-up: unexpected error reading a recent chat page")
            raise BackendError("读取最近的会话时出错", "unknown") from e
        self._check_catch_up_link(cycle)
        if page is not None:
            attempt.feed_pages.append({"cards": sum(page.card_types.values()), "types": page.card_types})
        return page

    def _catch_up_plan(self, cycle: _CatchUp, attempt: _CatchUpAttempt, resume: bool, last_try: bool) -> None:
        """Add a bounded batch of chats, retaining the feed cursor when a later page fails."""
        t = self.timing
        n = _int(self.config.get("history_chats"), 20, 0, 50) if cycle.first else t.catchup_chats
        listed: List[Chat] = []
        temporary_fallback = False
        if cycle.mode == "time" and resume and not cycle.listed and cycle.cursor is not None:
            try:
                top = self._read_recent_page(cycle, attempt, n, None)
                if top is None:
                    raise BackendError("最近会话的分页不可用", "unsupported")
                listed.extend(c for c in top.chats if c.last_active_at is not None and c.last_active_at > cycle.started
                              and c.id not in cycle.done and c.id not in cycle.pending)
            except CredentialsExpired:
                raise
            except BackendError as e:
                attempt.reasons.add("failed")
                log.warning("catch-up: the top of the recent chats could not be read (%s)", e.kind)
        if cycle.mode == "time" and not cycle.listed:
            left = t.catchup_max_chats - len(cycle.pending)
            while left > 0:
                try:
                    page = self._read_recent_page(cycle, attempt, min(n, left), cycle.cursor)
                    if page is None:
                        if cycle.cursor is None:
                            cycle.mode = "count"
                            break
                        raise BackendError("最近会话的分页不可用", "unsupported")
                except CredentialsExpired:
                    raise
                except BackendError as e:
                    attempt.reasons.add("failed")
                    cycle.list_end = "failed"
                    if cycle.cursor is None and last_try:
                        cycle.mode = "fallback"
                        attempt.reasons.add("first_page_" + e.kind)
                        break
                    log.warning("catch-up: a recent chat page could not be read (%s)", e.kind)
                    temporary_fallback = cycle.cursor is None  # try the first page again at the next attempt
                    break
                cards = sum(page.card_types.values())
                if cycle.cursor is None:
                    if not cards:
                        cycle.mode = "fallback"
                        attempt.reasons.add("empty_first_page")
                        break
                    cycle.head = page
                elif (cycle.head is not None and page.chats and page.cursor == cycle.cursor == cycle.head.cursor
                      and {c.id for c in page.chats} == {c.id for c in cycle.head.chats}):
                    # A server ignoring the cursor returns the first page again.
                    listed.clear()
                    cycle.mode = "fallback"
                    attempt.reasons.add("first_cursor_stalled")
                    break
                cycle.list_received = True
                fresh = [c for c in page.chats if c.last_active_at is None or c.last_active_at >= cycle.list_cutoff]
                listed.extend(fresh)
                if not cards or not page.cursor or page.cursor == cycle.cursor or (page.chats and not fresh):
                    cycle.listed = True
                    cycle.list_end = "cursor_stalled" if page.cursor and page.cursor == cycle.cursor else "end"
                    break
                cycle.cursor = page.cursor
                left -= cards
            if left <= 0:
                attempt.reasons.add("cap")
                cycle.list_end = "cap"
            cycle.feed_chats.update(c.id for c in listed)
        use_counted = temporary_fallback or (cycle.mode != "time" and not cycle.listed)
        if use_counted:
            cycle.list_end = "end" if cycle.mode == "count" else "fallback"
            try:
                if n > 0:
                    listed.extend(self.backend.recent_chats(n)[:n])
                cycle.list_received = True
                if not temporary_fallback:
                    cycle.listed = True
            except CredentialsExpired:
                raise
            except BackendError as e:
                attempt.reasons.add("failed")
                if cycle.mode == "count":
                    cycle.list_end = "failed"
                log.warning("the recent chats could not be read (%s): only the known ones are read", e.kind)

        self._check_catch_up_link(cycle)
        local = []
        if not cycle.local_listed or listed:
            with self.owned(cycle.epoch) as ok:
                if not ok:
                    raise _CatchUpInterrupted
                if not cycle.local_listed:
                    local = self.store.chats_since(cycle.started - t.inbox_window, t.catchup_chats)
                    cycle.local_listed = True
                for chat in listed:
                    self.store.upsert_chat(chat)
        self._note_feed_reads(listed, cycle.epoch)  # (after owned: it takes it itself)
        for chat in listed:
            if chat.kind == "dm" or chat.at_me:
                cycle.priority.add(chat.id)
            self._catch_up_add(cycle, chat.id, one_page=not use_counted and chat.last_active_at is None)
        for row in local:
            if row["kind"] == "dm":
                cycle.priority.add(row["id"])
            self._catch_up_add(cycle, row["id"])
        if listed and self.outbound is not None:
            log.info("outbound: %d of %d recent chats say their open-platform id (%d known)",
                     sum(1 for c in listed if c.open_id), len(listed), self.store.open_ids_known())

    def _catch_up_expire_debts(self, cycle: _CatchUp, attempt: _CatchUpAttempt) -> None:
        cutoff = cycle.started - self.timing.inbox_window
        for chat_id, (before, since, _) in list(cycle.debts.items()):
            if (before if before is not None else since) < cutoff:
                del cycle.debts[chat_id]
                cycle.discarded.add(chat_id)
                attempt.abandoned += 1
                log.warning("catch-up: abandoned a chat's old debt (window)")

    def _catch_up_defer(self, cycle: _CatchUp, attempt: _CatchUpAttempt) -> None:
        """The chats this connection's rounds left unread. One read part way (its cursor is a position) is owed the
        rest from where it stopped (_owe_rest: past a restart too); a debt, read again from the newest by the next
        catch-up, only for one not read at all, or whose rest could not be written down."""
        for chat_id in list(cycle.pending):
            cursor = cycle.pending.get(chat_id)
            bounds = cycle.bounds.get(chat_id)
            if cursor is not None and bounds is not None and not cycle.first and self._owe_rest(
                    chat_id, cycle, bounds[0], bounds[1], cursor, "this connection's rounds"):
                cycle.debts.pop(chat_id, None)
                cycle.discarded.add(chat_id)  # (no debt row: it is owed)
                continue
            debt = cycle.debts.get(chat_id)
            if debt is None:
                cycle.debts[chat_id] = (cycle.checkpoints.get(chat_id, cycle.before), cycle.since, 0)
            elif chat_id in cycle.tried:
                before, since, rounds = debt
                if rounds + 1 >= self.timing.catchup_debt_rounds:
                    del cycle.debts[chat_id]
                    cycle.discarded.add(chat_id)
                    attempt.abandoned += 1
                    log.warning("catch-up: abandoned a chat (retries)")
                else:
                    cycle.debts[chat_id] = (before, since, rounds + 1)

    def _catch_up(self, gen: int, link: int, resume: bool) -> None:
        if getattr(self.backend, "reconcile_provider", False):
            try:
                with self._reconcile_lock:
                    self.reconcile_now(gen=gen, epoch=self.account_epoch(), include_audit=True)
            except CredentialsExpired as e:
                self._set_link(gen, "expired", e.message)
            except Exception:
                if not self.closing.is_set():
                    log.exception("three-chain reconcile failed")
            return
        cycle = self._catchup_work if resume else None
        attempt = _CatchUpAttempt(self.timing.catchup_budget)
        expired = False
        try:
            if cycle is None:
                old = self._catchup_work
                if old is not None and not old.complete and not old.first and old.epoch == self._account_epoch:
                    self._owe_unfinished(old)  # a new list now: what the one before read part way, owed from there
                elif old is None:
                    self._owe_unfinished_kept()  # the first since a start: what the run before read part way
                cycle = self._new_catch_up(gen, link)
            self._check_catch_up_link(cycle)
            self._catchup_work = cycle
            if not resume:
                self._catch_up_expire_debts(cycle, attempt)
            last_try = cycle.retries >= self.timing.catchup_retries
            self._catch_up_plan(cycle, attempt, resume, last_try)
            if not resume:
                for chat_id in cycle.debts:
                    self._catch_up_add(cycle, chat_id)

            def priority(chat_id: str) -> int:
                if chat_id in cycle.failed:
                    return 3
                if chat_id in cycle.priority:
                    return 0
                return 1 if chat_id in cycle.debts else 2

            if cycle.first:
                attempt.budget += len(cycle.pending) * self.timing.initial_messages
            failed = 0
            # First sign-in keeps the service order for the initial archive import.
            order = list(cycle.pending) if cycle.first else sorted(cycle.pending, key=priority)
            for chat_id in order:
                self._check_catch_up_link(cycle)
                if attempt.budget <= 0:
                    attempt.reasons.add("budget")
                    log.info("catch-up: the message budget is spent, %d chat(s) left", len(cycle.pending))
                    break
                cycle.tried.add(chat_id)
                try:
                    finished = self._catch_up_chat(chat_id, cycle, attempt)
                    cycle.failed.discard(chat_id)
                    if not finished:
                        failed = 0
                        continue
                except CredentialsExpired:
                    raise
                except BackendError as e:
                    attempt.reasons.add("failed")
                    if cycle.first or e.kind != "not_found":
                        cycle.failed.add(chat_id)
                        cycle.pending[chat_id] = cycle.pending.pop(chat_id)  # give other chats the next turn
                        failed += 1
                        log.warning("catch-up: a chat could not be read (%s)", e.kind)
                        if failed >= 3:
                            log.warning("catch-up stopped after %d failed chats in a row", failed)
                            break
                        continue
                    attempt.abandoned += 1
                    log.warning("catch-up: abandoned a chat (not_found)")
                    cycle.discarded.add(chat_id)
                else:
                    if not cycle.first:
                        with self.owned(cycle.epoch) as ok:
                            if not ok:
                                raise _CatchUpInterrupted
                            self._check_catch_up_link(cycle)
                            self.store.mark_catchup_chat(chat_id)
                failed = 0
                cycle.done.add(chat_id)
                del cycle.pending[chat_id]
                cycle.debts.pop(chat_id, None)
            self._check_catch_up_link(cycle)
            if cycle.pending and not attempt.reasons:
                attempt.reasons.add("budget" if attempt.budget <= 0 else "cap")
            if last_try and not cycle.first and not cycle.listed:
                log.warning("catch-up: recent chat list incomplete after the last attempt (%d feed chats listed)",
                            len(cycle.feed_chats))
            if (cycle.listed and not cycle.pending) or (last_try and not cycle.first and cycle.list_received):
                self._catch_up_defer(cycle, attempt)
                with self.owned(cycle.epoch) as ok:
                    if not ok:
                        raise _CatchUpInterrupted
                    self._check_catch_up_link(cycle)
                    self.store.finish_catch_up(cycle.started, cycle.first, cycle.debts, cycle.discarded,
                                               limited_feed=cycle.mode == "time" and not cycle.listed)
                    cycle.complete = True
                    cycle.pending.clear()
            if not resume:
                self._refresh_history_rendering(cycle)
            self.last_sync = time.time()
            self.mark_changed("inbox", "chats")
            self._ask_done()
        except _CatchUpInterrupted:
            log.info("catch-up interrupted: the connection changed")
        except BackendError as e:
            expired = isinstance(e, CredentialsExpired)
            attempt.reasons.add("failed")
            log.warning("history catch-up stopped: %s", e.kind)
        except Exception:
            attempt.reasons.add("failed")
            if not self.closing.is_set():
                log.exception("history catch-up failed")
        finally:
            retry_at = self._schedule_catch_up_retry(cycle, attempt) if cycle is not None and not expired else "none"
            if cycle is not None and not expired and not cycle.first:
                if cycle.complete:
                    self._keep_unfinished(cycle, clear=True)
                elif retry_at == "on reconnect":
                    self._owe_unfinished(cycle)
                elif not cycle.owed_out:
                    # its next round put off (or none on this link): what it read part way written down first, so a
                    # restart meanwhile owes it too
                    self._keep_unfinished(cycle)
            if cycle is not None and not expired and cycle.complete:
                self._missed_flush()  # read through: the @s it read in that 自动代答 never saw, told (a round cut short
                # keeps them for the one that reads through)
            log.info("catch-up: chats_read=%d messages_added=%d complete=%s next_retry=%s "
                     "pending=%d mode=%s reason=%s abandoned=%d debt=%d lookback=%s list_end=%s feed_pages=%s",
                     len(attempt.chats_read), attempt.messages_added, bool(cycle and cycle.complete), retry_at,
                     len(cycle.pending) if cycle else 0, cycle.mode if cycle else "none",
                     ",".join(sorted(attempt.reasons)) or "none", attempt.abandoned,
                     len(cycle.debts) if cycle else 0,
                     "%.0f" % (cycle.started - cycle.since) if cycle else "none", cycle.list_end if cycle else "none",
                     json.dumps(attempt.feed_pages, separators=(",", ":")))

    def _refresh_history_rendering(self, cycle: _CatchUp) -> None:
        t = self.timing
        # a newer backend reads some messages better: their recent chats once more, so the stored text is renewed
        version = str(getattr(self.backend, "render_version", "") or "")
        kinds = tuple(getattr(self.backend, "rerender_types", ()) or ())
        if version and self.store.meta_get("render_version") != version:
            if kinds and not cycle.first:  # a first history was just read this way
                for chat_id in self.store.chats_with_types(kinds, time.time() - t.rerender_window, t.rerender_chats):
                    self._check_catch_up_link(cycle)
                    if chat_id not in cycle.done:
                        got = self.backend.history(chat_id, None, t.rerender_messages)
                        self._check_catch_up_link(cycle)
                        self.ingest(got, live=False, epoch=cycle.epoch, catchup=True)
            empty = tuple(getattr(self.backend, "rerender_empty", ()) or ())
            again = False
            if empty:  # a new reading: every one of the window
                # messages stored with no text (an older reading, also from a first sync cut short): read again
                # where they are, from right after the newest back to the oldest (bounded); a chat that cannot be
                # read is passed over, and the whole re-read is tried again next time only for a network failure
                gaps = self.store.empty_positions(empty, time.time() - t.rerender_window, t.rerender_chats)
                for chat_id, (lo, hi, _) in gaps.items():
                    before = hi + 1
                    try:
                        for _ in range(EMPTY_PAGES):
                            self._check_catch_up_link(cycle)
                            got = self.backend.history(chat_id, before, t.rerender_messages)
                            self._check_catch_up_link(cycle)
                            self.ingest(got, live=False, epoch=cycle.epoch, catchup=True)
                            if not got:
                                break
                            before = min(m.position for m in got)
                            if before <= lo:
                                break
                    except CredentialsExpired:
                        raise
                    except BackendError as e:
                        log.info("re-reading messages stored empty: a chat could not be read (%s)", e.kind)
                        again = again or e.kind in ("unreachable", "unknown", "proxy")
            if not again:
                with self.owned(cycle.epoch) as ok:
                    if ok:
                        self.store.meta_set("render_version", version)
        elif tuple(getattr(self.backend, "rerender_empty", ()) or ()):
            # the same reading: the messages of the last day still empty (held for review, or read too soon)
            self._read_blank_again(cycle.gen)

    def _read_blank_soon(self) -> None:
        with self.lock:
            if getattr(self, "_blank_running", False):
                return
            self._blank_running = True
            gen = self._gen

        def run():
            try:
                self._read_blank_again(gen)
            except Exception as e:
                log.info("reading again the messages stored empty failed (%s)", type(e).__name__)
            finally:
                with self.lock:
                    self._blank_running = False

        threading.Thread(target=run, name="openmate-blank", daemon=True).start()

    def _read_blank_again(self, gen: int) -> None:
        """Read again, each where it is, BLANK_MOST messages of the last day stored with no text (held for review, or
        a link only a newer read shows): the newest not tried in the last half hour, so every one has its turns; one
        that cannot be read is passed over. The pages are told when one reads."""
        empty = tuple(getattr(self.backend, "rerender_empty", ()) or ())
        if not empty or self.store is None:
            return
        now = time.time()
        tried = getattr(self, "_blank_tried", None)
        if tried is None:
            tried = self._blank_tried = {}
        for k in [k for k, at in tried.items() if now - at > 86400.0]:
            tried.pop(k, None)
        rows = [r for r in self.store.blank_rows(empty, now - 86400.0, BLANK_MOST * 10) if now - tried.get(r, 0) > 1800.0]
        filled = False
        for chat_id, pos in rows[:BLANK_MOST]:
            if gen != self._gen or self.link != "up" or self.closing.is_set():
                break
            tried[(chat_id, pos)] = now
            try:
                epoch = self.account_epoch()
                got = self.backend.history(chat_id, pos + 1, 2)
            except CredentialsExpired:
                raise
            except BackendError as e:
                log.info("reading again a message stored empty: it could not be read (%s)", e.kind)
                continue
            if gen != self._gen:
                break
            self.ingest(got, live=False, epoch=epoch, catchup=True)
            filled = filled or any((m.text or "").strip() for m in got)
        if filled:
            self.mark_changed("inbox", "chats")

    def _catch_up_chat(self, chat_id: str, cycle: _CatchUp, attempt: _CatchUpAttempt) -> bool:
        """Read back to what was already stored before the outage, or to the time cutoff for a new chat."""
        t = self.timing
        known = None
        before_at = cycle.checkpoints.get(chat_id, cycle.before)
        since = cycle.since
        debt = cycle.debts.get(chat_id)
        if debt is not None:
            debt_before, debt_since, _ = debt
            if debt_before is not None:
                before_at = debt_before if before_at is None else min(before_at, debt_before)
            since = min(since, debt_since)
        oldest_at = cycle.started - t.inbox_window
        since = max(oldest_at, since)
        if cycle.first:
            known = self.store.newest_position(chat_id)
        elif before_at is not None:
            known = self.store.newest_position_before(chat_id, before_at)
        if not cycle.first:
            cycle.bounds[chat_id] = (known, since)  # (what its rest, owed, is read back to: _catch_up_defer)
        initial = cycle.first and known is None
        before = cycle.pending[chat_id]
        pages = 1 if initial else max(1, t.catchup_pages)
        for _ in range(pages):
            self._check_catch_up_link(cycle)
            want = t.initial_messages if initial else t.catchup_messages
            limit = min(want, attempt.budget)
            if limit <= 0:
                attempt.reasons.add("budget")
                return False
            got = self.backend.history(chat_id, before, limit)
            self._check_catch_up_link(cycle)
            attempt.budget -= len(got)
            attempt.chats_read.add(chat_id)
            keep = [m for m in got if m.at >= since] if known is None and not initial else got
            added = self.ingest(keep, live=False, epoch=cycle.epoch, catchup=True)
            attempt.messages_added += len(added)
            if not cycle.first:
                # said before this catch-up began, so no push brings it: 自动代答 never sees it (_missed_flush)
                self._missed_note(added, cycle.started, cycle.epoch)
            if not got:
                return not cycle.first or limit == want
            oldest = min([m for m in got if m.position > 0] or got, key=lambda m: m.position)  # (page by the main stream)
            if not cycle.first and 0 < oldest.at < oldest_at:
                log.info("catch-up: reached a chat's history depth limit (window)")
                return True
            if len(got) < limit and (cycle.first or known is None):
                return not cycle.first or limit == want
            if known is not None and oldest.position <= known:
                return True
            if not cycle.first and (chat_id in cycle.one_page or (known is None and oldest.at < since)):
                return True
            if before is not None and oldest.position >= before:
                raise BackendError("历史消息的游标没有前进", "unreachable")
            before = oldest.position
            if not cycle.first:
                cycle.pending[chat_id] = before
                cycle.pages[chat_id] = cycle.pages.get(chat_id, 0) + 1
                # a direct chat, or one the feed says @s the account, reads on as far as this connection's rounds go
                # (then its rest is owed: _catch_up_defer); any other stops at catchup_max_pages, its rest owed now.
                # Not written down as owed: not taken as read (read on, or a debt at the end)
                if chat_id not in cycle.priority and cycle.pages[chat_id] >= max(1, t.catchup_max_pages):
                    return self._owe_rest(chat_id, cycle, known, since, before, "pages: %d" % t.catchup_max_pages)
            if limit < want:
                attempt.reasons.add("budget")
                return False
        if not cycle.first:
            attempt.reasons.add("budget" if attempt.budget <= 0 else "cap")
        return cycle.first

    def _owe_unfinished(self, cycle: _CatchUp) -> None:
        """A catch-up the link's drop ended before it read through: each chat it read part way (a cursor) is owed the
        rest from there (_owe_rest), so the next connection's catch-up, which starts a new list (its feed may say no
        times: one page a chat then), never takes such a chat as read with its gap still behind; one whose rest cannot
        be written down as owed (the cap, the store) is kept as a debt from its bounds. Once a cycle."""
        if cycle.owed_out:
            return
        cycle.owed_out = True
        for chat_id, cursor in list(cycle.pending.items()):
            bounds = cycle.bounds.get(chat_id)
            if cursor is not None and bounds is not None:
                self._owe_or_keep(chat_id, cycle.epoch, cycle.started, bounds[0], bounds[1], cursor,
                                  cycle.checkpoints.get(chat_id, cycle.before), "the connection dropped")
        self._keep_unfinished(cycle, clear=True)

    def _owe_or_keep(self, chat_id: str, epoch: int, started: float, known: Optional[int], since: float, cursor: int,
                     before_at: Optional[float], why: str) -> None:
        try:
            if self._owe_gap(chat_id, epoch, started, known, since, cursor, why):
                return
        except Exception as e:  # noqa: BLE001
            log.info("catch-up: a chat read part way could not be owed its rest (%s)", type(e).__name__)
        try:
            with self.owned(epoch) as ok:
                if ok:
                    self.store.keep_debt(chat_id, before_at, since)  # read again from the newest by the next one
                    log.warning("catch-up: a chat read part way is kept as a debt (its rest could not be owed)")
        except Exception as e:  # noqa: BLE001
            log.warning("catch-up: a chat read part way could not be kept as a debt either (%s)", type(e).__name__)

    def _keep_unfinished(self, cycle: _CatchUp, clear: bool = False) -> None:
        """What a catch-up not over yet read part way, written down (UNFINISHED: each chat's stored position, cutoff,
        cursor and outage boundary) before its next round is put off, so a restart meanwhile still owes their rest
        (_owe_unfinished_kept); cleared once it read through or owed them (clear)."""
        chats = {}
        if not clear:
            for chat_id, cursor in cycle.pending.items():
                bounds = cycle.bounds.get(chat_id)
                if cursor is not None and bounds is not None:
                    before_at = cycle.checkpoints.get(chat_id, cycle.before)
                    chats[chat_id] = [-1 if bounds[0] is None else int(bounds[0]), float(bounds[1]), int(cursor),
                                      -1.0 if before_at is None else float(before_at)]
        try:
            with self.owned(cycle.epoch) as ok:
                if not ok:
                    return
                if chats:
                    self.store.meta_set(UNFINISHED, json.dumps({"v": 1, "account": self._owner, "started": cycle.started,
                                                                "chats": chats}, separators=(",", ":")))
                elif self.store.meta_get(UNFINISHED):
                    self.store.meta_delete(UNFINISHED)
        except Exception as e:  # noqa: BLE001 (kept in memory: the next list in this run owes them as ever)
            log.info("catch-up: what it read part way could not be written down (%s)", type(e).__name__)

    def _owe_unfinished_kept(self) -> None:
        """At the first catch-up since a start: the chats the run before read part way (UNFINISHED), owed their rest
        (or kept as debts), and the record cleared."""
        try:
            epoch = self.account_epoch()
            with self.owned(epoch) as ok:
                if not ok:
                    return
                raw = self.store.meta_get(UNFINISHED)
            doc = json.loads(raw) if raw else {}
            if not isinstance(doc, dict) or doc.get("v") != 1 or doc.get("account") != self._owner:
                doc = {}
            started = doc.get("started")
            for chat_id, v in (doc.get("chats") or {}).items():
                if (type(started) in (int, float) and isinstance(v, list) and len(v) == 4
                        and all(type(x) in (int, float) for x in v) and int(v[2]) > 0):
                    self._owe_or_keep(str(chat_id), epoch, float(started), None if v[0] < 0 else int(v[0]),
                                      float(v[1]), int(v[2]), None if v[3] < 0 else float(v[3]),
                                      "a restart before it read through")
            if raw:
                with self.owned(epoch) as ok:
                    if ok:
                        self.store.meta_delete(UNFINISHED)
        except Exception as e:  # noqa: BLE001 (the boundary kept for the catch-up reads them from the newest)
            log.info("catch-up: what the run before read part way could not be owed (%s)", type(e).__name__)

    def _owe_rest(self, chat_id: str, cycle: _CatchUp, known: Optional[int], since: float, before: int,
                  why: str) -> bool:
        """A chat this connection stopped reading (at catchup_max_pages, or at the end of its rounds) before it reached
        what was stored before: the rest is owed (_owe_at), read on as history soon from where this stopped, past a
        restart too, down to the stored position or, in a chat new to the store, to this catch-up's cutoff, and never
        past the Inbox window. It used to be taken as read through (12-11: five busy groups after a five-hour sleep),
        or kept as a debt read from the newest again, never getting deeper. True once the rest is written down as owed
        (only then is the chat taken as read)."""
        return self._owe_gap(chat_id, cycle.epoch, cycle.started, known, since, before, why)

    def _owe_gap(self, chat_id: str, epoch: int, started: float, known: Optional[int], since: float, before: int,
                 why: str) -> bool:
        """_owe_rest from its parts (the catch-up's account generation and start, the chat's bounds and cursor)."""
        if getattr(self.backend, "live_redelivered", False):
            log.info("catch-up: reached a chat's history depth limit (%s)", why)
            return True
        floor = started - self.timing.inbox_window
        pos = known if known is not None else 1
        if known is None:
            floor = max(floor, since)
        n, kept = self._owe_at(chat_id, max(1, pos), floor, epoch, start=before, floor=floor, kind=OWED_GAP)
        if n is None:
            return False
        if not kept:
            log.warning("catch-up: a chat's rest could not be written down as owed: not taken as read (read on later)")
            return False
        log.warning("catch-up: reached a chat's history depth limit (%s): the rest is read on as history soon "
                    "(%d chat(s) owed)", why, n)
        return True

    # ------------------------------------------------------------------ @s 自动代答 never saw

    def _missed_doc(self) -> dict:
        """The @s waiting to be told (MISSED), this account's (another's are let go): items [chat, message id]; batch
        (the notice's own id: a retry keeps it, the next batch gets another); tries of this batch; retry_at, last_sent
        (wall clock); sending (asked of the hub, the answer not in: a restart takes them as told)."""
        doc: dict = {}
        try:
            raw = self.store.meta_get(MISSED)
            doc = json.loads(raw) if raw else {}
        except Exception as e:  # noqa: BLE001
            log.info("the @s to tell could not be read (%s)", type(e).__name__)
        if not isinstance(doc, dict) or doc.get("v") != 1 or doc.get("account") != self._owner:
            doc = {}
        items = [list(i) for i in doc.get("items") or [] if isinstance(i, list) and len(i) == 2
                 and all(isinstance(x, str) and x for x in i)]
        sending = [list(i) for i in doc.get("sending") or [] if isinstance(i, list) and len(i) == 2]
        number = lambda k: float(doc.get(k)) if type(doc.get(k)) in (int, float) else 0.0  # noqa: E731
        return {"v": 1, "account": self._owner, "items": items, "sending": sending,
                "batch": int(number("batch")), "tries": int(number("tries")),
                "retry_at": number("retry_at"), "last_sent": number("last_sent")}

    def _missed_save(self, doc: dict) -> bool:
        try:
            self.store.meta_set(MISSED, json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
        except Exception as e:  # noqa: BLE001
            log.info("the @s to tell could not be written down (%s)", type(e).__name__)
            return False
        return True

    def _missed_note(self, rows: List[dict], ref: float, epoch: Optional[int]) -> None:
        """@s of the user a catch-up (or its gap's read back) took in that were said before ref (that catch-up's start:
        no push brings them, so 自动代答 never sees them): kept in the store till they are told or no longer to be
        (_missed_flush), a catch-up cut short, a restart or a reconnect in between, so none is lost to a read again
        that finds them stored already."""
        items = [[r["chat_id"], r["id"]] for r in rows if r.get("at_me") and not r.get("mine")
                 and not views.is_system(r) and 0 < float(r.get("at") or 0) < ref]
        if not items or self.store is None:
            return
        try:
            with self._missed_mu:
                with self.owned(epoch) as ok:
                    if not ok:
                        return
                    doc = self._missed_doc()
                    have = {tuple(i) for i in doc["items"]}
                    doc["items"] = (doc["items"] + [i for i in items if tuple(i) not in have])[-MISSED_MOST:]
                    self._missed_save(doc)
        except Exception as e:  # noqa: BLE001 (the messages are stored either way)
            log.info("the @s to tell could not be noted (%s)", type(e).__name__)

    def _missed_flush(self) -> None:
        """The @s noted (_missed_note) told in one notice (P1, through the notice the link alerts use), MISSED_AT_EVERY
        apart at most, those still to tell kept for the next: each one, weighed now, someone else's, a person's (a
        sender the store does not know is asked of the service, a few at a time, outside the store's lock; one still
        unknown waits), in a group with 自动代答 on, still a history row nobody answered (its push may have come after
        all: then 自动代答 had it), within the Inbox window, with no word of the user's in that group since. A notice
        the hub certainly did not deliver (it never got it, or said it was not sent) costs no hour: tried again after a
        doubling wait, MISSED_TRIES times. Called once a catch-up read through, after what is owed was read, and at
        each done check."""
        if self.store is None:
            return
        try:
            self._missed_flush_now()
        except Exception as e:  # noqa: BLE001 (what is noted stays for the next time)
            if not self.closing.is_set():
                log.info("the @s that 自动代答 never saw could not be weighed (%s)", type(e).__name__)

    def _missed_flush_now(self) -> None:
        epoch = self.account_epoch()
        now = time.time()
        agent = self.agent
        with self._missed_mu:
            with self.owned(epoch) as ok:
                if not ok:
                    return
                doc = self._missed_doc()
                if doc["sending"]:  # asked of the hub when this stopped, its answer never read: taken as told
                    gone = {tuple(i) for i in doc["sending"]}
                    doc["items"] = [i for i in doc["items"] if tuple(i) not in gone]
                    doc.update(sending=[], batch=doc["batch"] + 1, tries=0, retry_at=0.0, last_sent=now)
                    self._missed_save(doc)
                if not doc["items"] or now < doc["retry_at"] or 0 <= now - doc["last_sent"] < MISSED_AT_EVERY:
                    return
                if agent is None or not (agent.enabled and agent.auto):
                    doc["items"] = []  # 自动代答 off: nothing it should have answered
                    self._missed_save(doc)
                    return
                auto = set(self.store.autoreply_chats())
                keep, rows = [], []
                for chat_id, mid in doc["items"]:
                    row = self.store.message(chat_id, mid)
                    chat = self.store.get_chat(chat_id) if row is not None else None
                    if (row is None or chat is None or views.chat_kind(chat) == "dm" or chat_id not in auto
                            or not row.get("from_history") or row.get("mine") or not row.get("at_me")
                            or now - float(row.get("at") or 0) > self.timing.inbox_window
                            or self.store.runs_for_request(chat_id, mid)
                            or self.store.recent_own_messages(chat_id, float(row.get("at") or 0), now)):
                        continue  # no longer to tell (answered after all, the user spoke there, too old, off…)
                    keep.append([chat_id, mid])
                    rows.append(row)
                senders = sorted({str(r.get("sender_id") or "") for r in rows} - {""})
                kinds = self.store.people_kinds(senders)
            people = getattr(self, "people", None)
            for sender in [s for s in senders if s not in kinds][:10]:  # asked of the service, outside the lock
                try:
                    kind = people.kind_now(sender, epoch) if people is not None else ""
                except Exception:  # noqa: BLE001 (asked again next time)
                    kind = ""
                if kind:
                    kinds[sender] = kind
            told = [i for i, r in zip(keep, rows) if kinds.get(str(r.get("sender_id") or "")) == "user"]
            keep = [i for i, r in zip(keep, rows) if kinds.get(str(r.get("sender_id") or "")) != "bot"]
            watch = getattr(self, "link_watch", None)
            if told and (watch is None or not watch.can_notify()):
                log.info("%d @(s) 自动代答 never saw: not told (no notify permission)", len(told))
                keep = [i for i in keep if i not in told]
                told = []
            with self.owned(epoch) as ok:
                if not ok:
                    return
                doc["items"] = keep
                if not told:
                    self._missed_save(doc)
                    return
                doc["sending"], doc["tries"] = told, doc["tries"] + 1
                if not self._missed_save(doc):
                    return  # not written down as being sent: not asked (a restart would ask again)
            groups = len({c for c, _ in told})
            name = self.platform.name
            outcome = self._missed_ask("%s：合盖或断线期间有 %d 条 @ 没有自动代答" % (name, len(told)), (
                "合盖或断线期间，开了自动代答的 %d 个群里有 %d 条 @ 我的消息，是连上后才补读进来的，没有自动代答，"
                "你之后也没在这些群里说过话。可以在收件箱里看。") % (groups, len(told)), doc["batch"])
            with self.owned(epoch) as ok:
                if not ok:
                    return
                doc["sending"] = []
                if outcome in ("sent", "held", "unknown", "refused") or doc["tries"] >= MISSED_TRIES:
                    gone = {tuple(i) for i in told}
                    doc["items"] = [i for i in doc["items"] if tuple(i) not in gone]
                    doc.update(batch=doc["batch"] + 1, tries=0, retry_at=0.0)
                    if outcome in ("sent", "held", "unknown"):
                        doc["last_sent"] = now
                        log.info("%d @(s) in %d group(s) 自动代答 never saw: the user was told (%s)", len(told), groups,
                                 outcome)
                    else:
                        log.info("%d @(s) 自动代答 never saw: let go (%s)", len(told), outcome)
                else:  # certainly not delivered: no hour from it, tried again after a wait
                    doc["retry_at"] = now + min(120.0 * 2 ** (doc["tries"] - 1), 1800.0)
                self._missed_save(doc)

    def _missed_ask(self, title: str, body: str, batch: int) -> str:
        """POST /api/v1/notify: 'sent', 'held', 'unknown' (it may have gone), 'refused' (the hub will never take it),
        'declined' (not delivered: muted, no device) or 'failed' (the hub never got it)."""
        try:
            result = self.hub.request("POST", "/api/v1/notify", {
                "id": ("openmate-missed-at-%s-%d" % (self.cid, batch))[:56], "title": title[:120], "body": body[:1000],
                "push_level": "P1"}, timeout=NOTIFY_WAIT)
        except HubError as e:
            if e.status in (400, 401, 403, 404, 405, 422):
                return "refused"
            return "failed" if e.unsent else "unknown"
        except Exception:  # noqa: BLE001 (it may have gone: never sent twice)
            return "unknown"
        if isinstance(result, dict) and result.get("sent") is False:
            return "held" if result.get("held") is True else "declined"
        return "sent" if isinstance(result, dict) and result.get("sent") is True else "unknown"

    # ------------------------------------------------------------------ the tail sweep

    def _tail_sweep_soon(self) -> None:
        with self.lock:
            if self._tail_running or self.closing.is_set():
                return
            self._tail_running = True
            gen = self._gen

        def run():
            try:
                self._tail_sweep(gen)
            except CredentialsExpired:
                log.info("tail sweep: the sign-in is gone")
            except BackendError as e:
                log.info("tail sweep: could not read (%s)", e.kind)
            except Exception as e:
                if not self.closing.is_set():
                    log.warning("tail sweep failed (%s)", type(e).__name__)
            finally:
                with self.lock:
                    self._tail_running = False

        threading.Thread(target=run, name="openmate-tail", daemon=True).start()

    def _tail_sweep(self, gen: int) -> None:
        """While the link is up, every Timing.tail_sweep (the done loop): the top of the recent-chat feed against the
        store. A chat whose newest message the service places after the store's newest main-stream message (a push
        that never came: most top-level cards never come live, 2026-12-14; a thread's reply takes the main stream's
        newest position when it is stored, so it never hides one) is read as history, from its newest back to what the
        store had, TAIL_SWEEP_PAGES pages at most: in the Inbox within minutes, nothing in it acted on (/agent and
        自动代答 take what comes live). A position read for (once stored) is not read for again; TAIL_SWEEP_CHATS chats a
        sweep at most. A chat that cannot be read is passed over (the others go on) and waits a doubling time before
        the next try; a gone sign-in ends the sweep. Not while a catch-up runs (it reads them itself)."""
        t = self.timing

        def going(epoch: Optional[int] = None) -> bool:
            with self.lock:
                return (gen == self._gen and self.link == "up" and not self.closing.is_set()
                        and not self._catchup_running and self.store is not None and self.backend is not None
                        and (epoch is None or epoch == self._account_epoch))

        if t.tail_sweep <= 0 or not going() or not getattr(self.backend, "feed_positions", False):
            return
        epoch = self.account_epoch()
        page = self.backend.recent_chats_page(max(1, t.catchup_chats), None)
        if page is None or not going(epoch):
            return
        self._note_feed_reads(page.chats, epoch)
        with self.lock:
            if self._tail_epoch != epoch:
                self._tail_seen, self._tail_epoch, self._tail_wait = {}, epoch, {}
            seen = self._tail_seen
        due = []
        for chat in page.chats:
            pos = chat.last_position
            if type(pos) is not int or pos <= 0 or seen.get(chat.id, 0) >= pos:
                continue
            newest = self.store.newest_main_position(chat.id)
            if newest is not None and newest >= pos:
                seen[chat.id] = pos
                continue
            due.append((chat, pos, newest))
        read = added = 0
        for chat, pos, newest in due:
            if read >= TAIL_SWEEP_CHATS or not going(epoch):
                break
            with self.lock:
                wait = self._tail_wait.get(chat.id)
            if wait is not None and wait[1] > time.monotonic():
                continue  # it failed lately: its turn after its wait
            read += 1
            try:
                got = self._tail_read(chat, newest, epoch)
            except CredentialsExpired:
                raise
            except BackendError as e:
                with self.lock:
                    tries = (wait[0] if wait else 0) + 1
                    self._tail_wait[chat.id] = (tries, time.monotonic() + min(TAIL_SWEEP_WAIT * 2 ** (tries - 1),
                                                                             3600.0))
                log.info("tail sweep: a chat could not be read (%s): passed over for now", e.kind)
                continue
            if got is None:
                return  # the link or the account changed meanwhile
            with self.lock:
                self._tail_wait.pop(chat.id, None)
            seen[chat.id] = pos  # read and stored: this position is not read for again
            added += got
        if added:
            log.info("tail sweep: %d message(s) the live link did not bring", added)
            self.mark_changed("inbox", "chats")

    def _tail_read(self, chat: Chat, newest: Optional[int], epoch: int) -> Optional[int]:
        """A chat the tail sweep found behind: read from its newest back to newest (the store's main-stream newest; a
        chat new to the store, one page), TAIL_SWEEP_PAGES pages at most, all read before any is stored (a read or a
        store that fails part way leaves the store's newest where it was, so the next sweep reads it all again); what
        three pages do not reach is owed (a catch-up's gap, _owe_at). The messages stored, None when the link or the
        account changed meanwhile."""
        t = self.timing
        with self.owned(epoch) as ok:
            if not ok:
                return None
            if self.store.get_chat(chat.id) is None:
                self.store.upsert_chat(chat)
        before: Optional[int] = None
        got_all: List[Message] = []
        reached = newest is None
        for _ in range(TAIL_SWEEP_PAGES):
            got = self.backend.history(chat.id, before, max(1, t.catchup_messages))
            if epoch != self.account_epoch():
                return None
            got_all += got
            if not got or newest is None:
                reached = True
                break
            oldest = paging.oldest_place([m.position for m in got])
            if oldest <= newest or (before is not None and oldest >= before):
                reached = True
                break
            before = oldest
        added = len(self.ingest(got_all, live=False, epoch=epoch, catchup=True))
        if not reached and before is not None:
            n, _ = self._owe_at(chat.id, int(newest), time.time() - t.inbox_window, epoch, start=before,
                                floor=time.time() - t.inbox_window, kind=OWED_GAP, gap=False)  # (not an outage's)
            if n is not None:
                log.info("tail sweep: a chat is further behind than %d pages: the rest is read on as history soon",
                         TAIL_SWEEP_PAGES)
        return added

    # ------------------------------------------------------------------ three-chain reconcile (external backends)

    def _on_resync_required(self, reason: str = "") -> None:
        """Called by an external event stream on resync_required: schedule full three-chain reconcile (live=False)."""
        log.info("external stream requested resync (%s)", reason or "unspecified")
        if reason == "upstream_reconnected":
            return  # the link that came up with it reads everything back already (_catch_up): once, not twice at once
        self._reconcile_soon(full=True)

    def _newest_place(self, chat: Chat) -> int:
        """The position of the chat's newest message as the list of chats tells it: itself, or by the message's id when
        that one is stored. 0 when it cannot be told. (Stored is not enough: a push may have come past a gap.)"""
        if chat.last_position:
            return int(chat.last_position)
        row = self.store.message(chat.id, chat.last_message_id) if chat.last_message_id else None
        return int(row["position"]) if row is not None else 0

    def _on_threads_changed(self, targets: List[Tuple[str, str]], unknown: Sequence[str] = ()) -> None:
        """The external stream says these threads ((chat id, root id); unknown: root ids alone) have something new:
        they are read, a moment later and each once however often it is said, never the whole of every chat."""
        found = [(str(c), str(r)) for c, r in targets or () if c and r]
        lost = False
        for name in dict.fromkeys(str(r) for r in unknown or () if r):
            place = self.store.thread_place(name) if self.store is not None else None
            if place is not None:
                found.append(place)
            else:
                lost = True
        if lost:
            self._reconcile_soon()  # which one it is cannot be told here: the newest are looked at
        with self._reconcile_mu:
            if self.closing.is_set() or not found:
                return
            self._threads_due.update(dict.fromkeys(found))
            if self._threads_running:
                return
            self._threads_running = True
            gen = self._gen
        threading.Thread(target=self._read_threads_due, args=(gen,), name="openmate-threads", daemon=True).start()

    def _read_threads_due(self, gen: int) -> None:
        while True:
            self.closing.wait(THREADS_TOGETHER)  # a burst says the same thread several times
            with self._reconcile_mu:
                due, self._threads_due = list(self._threads_due), {}
                if not due or self.closing.is_set():
                    self._threads_running = False
                    return
            try:
                epoch = self.account_epoch()
                self._owe_threads(due, epoch)
                with self._reconcile_lock:
                    for i in range(0, len(due), 50):
                        self.reconcile_now(gen=gen, epoch=epoch, include_audit=False, only_threads=due[i:i + 50])
            except CredentialsExpired as e:
                self._set_link(gen, "expired", e.message)
            except Exception:
                if not self.closing.is_set():
                    log.exception("reading the threads that changed failed")

    def _owe_threads(self, threads: List[Tuple[str, str]], epoch: int) -> None:
        """Written down before they are read: one that cannot be now (the link, a restart) is read by a later round,
        though the store holds nothing of it yet that would name it."""
        bid = self._backend_id()
        with self.owned(epoch) as ok:
            if not ok:
                return
            owner, now = self.store.meta_get("account_id") or self._owner, time.time()
            for chat_id, root_id in threads:
                scope = "%s:%s" % (chat_id, root_id)
                left = dict((self.store.sync_state_get(bid, owner, "chat_thread", scope) or {}).get("cursor") or {})
                left.update({"owed": True, "asked": now})
                left.setdefault("reason", "fetch_failed")
                self.store.sync_state_set(bid, owner, "chat_thread", scope, cursor=left, now=now)

    def _reconcile_soon(self, full: bool = False) -> None:
        """A round of reading back what the service has and the store lacks, on its own thread. full: every recent chat
        and thread; else those with something new, and everything each FULL_ROUND_EVERY rounds."""
        with self._reconcile_mu:
            if self.closing.is_set():
                return
            self._reconcile_full = self._reconcile_full or full
            if self._reconcile_running:
                self._reconcile_pending = True
                return
            self._reconcile_running = True
            gen, asked = self._gen, time.monotonic()

        def run():
            cur_gen, since = gen, asked
            while True:
                try:
                    with self._reconcile_lock:  # never beside a catch-up's
                        with self._reconcile_mu:
                            self._reconcile_rounds += 1
                            whole = self._reconcile_full or self._reconcile_rounds % FULL_ROUND_EVERY == 1
                            self._reconcile_full = False
                        if self._full_round_at < since:  # (else one that read everything began since this was asked for)
                            self.reconcile_now(gen=cur_gen, epoch=self.account_epoch(), include_audit=True, full=whole)
                except CredentialsExpired as e:
                    self._set_link(cur_gen, "expired", e.message)
                except Exception:
                    if not self.closing.is_set():
                        log.exception("scheduled three-chain reconcile failed")
                with self._reconcile_mu:
                    if self._reconcile_pending and not self.closing.is_set():
                        self._reconcile_pending = False
                        cur_gen, since = self._gen, time.monotonic()
                        continue
                    self._reconcile_running = False
                    return

        threading.Thread(target=run, name="openmate-reconcile", daemon=True).start()

    def reconcile_now(
        self,
        *,
        gen: Optional[int] = None,
        epoch: Optional[int] = None,
        include_audit: bool = True,
        chat_limit: int = 100,
        thread_limit: int = 50,
        audit_chat_limit: int = 20,
        audit_msg_limit: int = 50,
        full: bool = True,
        only_threads: Optional[List[Tuple[str, str]]] = None,
    ) -> dict:
        """Unified three-chain reconcile (live=False) driven by core:
        Chain 1 (chat_main): main-stream paged watermarks with overlap, advancing only after confirmed ingest + sync_state=='ready'.
        Chain 2 (chat_thread): active/known threads paged independently by thread_position watermark.
        Chain 3 (audit): periodic recall/edit/metadata verification within bounded budget.
        Not full: a chat whose newest message (as the list says it) is in already is not read, and of the threads the
        newest THREADS_A_ROUND. only_threads: those threads alone."""
        stats = {"chats": 0, "main_stored": 0, "threads": 0, "thread_stored": 0, "audited_msgs": 0, "recalled": 0, "owed": 0}
        if self.store is None or self.backend is None or self.closing.is_set():
            return stats
        if epoch is None:
            epoch = self.account_epoch()
        if gen is None:
            gen = self._gen
        owner = self.store.meta_get("account_id") or self._owner
        bid = self._backend_id()
        now = time.time()
        t = self.timing
        overlap = 5

        link = self._catchup_link  # a round of a link that went down ends: the next link's reads what it did not

        def still_valid() -> bool:
            return (not self.closing.is_set() and self.owns(epoch) and gen == self._gen and link == self._catchup_link)

        if full and only_threads is None:
            self._full_round_at = time.monotonic()
        missed: List[dict] = []  # what came in and no push brought (_missed_note)
        first = self.store.sync_state_get(bid, owner, "global", "") is None  # (its history is no gap)

        # ---- Chain 1: main stream ----
        chats: List[Chat] = []
        cursor: Optional[str] = None
        seen_cursors = set()
        while only_threads is None and len(chats) < chat_limit and still_valid():
            page = self.backend.recent_chats_page(min(100, chat_limit - len(chats)), cursor)
            if page is None:
                chats = self.backend.recent_chats(chat_limit)[:chat_limit]
                break
            chats.extend(page.chats)
            if not page.cursor or page.cursor in seen_cursors:
                break
            seen_cursors.add(page.cursor)
            cursor = page.cursor
        said_mutes = getattr(self.backend, "archive_mute_fail_closed", False)
        for i in range(0, len(chats), CHATS_AT_ONCE):  # (a new message waits for one part at most, not for the list)
            part = chats[i:i + CHATS_AT_ONCE]
            with self.owned(epoch) as ok:
                if not ok:
                    return stats
                self.store.upsert_chats(part, {
                    c.id: "unknown" if not getattr(c, "muted_known", True) else "muted" if c.muted else "normal"
                    for c in part if said_mutes and (c.kind or "group") == "group"}, owner)

        if only_threads is None:
            # those a read failed for (or stopped in the middle of) that others pushed off the list since
            listed = {c.id for c in chats}
            chats += [Chat(id=cid, kind="group") for cid in self.store.owed_chats(bid, owner, now - 7 * 86400)
                      if cid not in listed][:OWED_CHATS_A_ROUND]
        for chat in chats:
            if not still_valid():
                return stats
            st = self.store.sync_state_get(bid, owner, "chat_main", chat.id) or {}
            prev_wm = int(st.get("watermark_pos") or 0)
            if (not full and prev_wm > 0 and not (st.get("cursor") or {}).get("owed")
                    and 0 < self._newest_place(chat) <= prev_wm):
                stats["unchanged"] = stats.get("unchanged", 0) + 1
                continue
            target_floor = max(1, prev_wm - overlap) if prev_wm > 0 else 0
            before: Optional[int] = None
            highest_pos = prev_wm
            # a gap the last round's pages did not get through: read from the newest down to what that round began
            # with, then on from where it stopped
            left = st.get("cursor") or {}
            gap_top, gap_next = int(left.get("top") or 0), int(left.get("next") or 0)
            sync_ready = True
            covered = False  # (one never read before is read back to the Inbox window, over several rounds if it must)
            pages_read = 0
            failed_chat = False
            while pages_read < max(1, t.catchup_pages) and still_valid():
                pages_read += 1
                try:
                    hp = self.backend.history_page(chat.id, before_position=before, tail=(before is None),
                                                   limit=max(1, min(100, t.catchup_messages)))
                except CredentialsExpired:
                    raise
                except BackendError:
                    failed_chat = True
                    break
                if hp is None:
                    msgs = self.backend.history(chat.id, before, max(1, t.catchup_messages))
                    hp = {"items": msgs, "sync_state": "ready", "has_older": False}
                    sync_state = "ready"
                else:
                    sync_state = str(hp.get("sync_state") or "").strip()
                items = list(hp.get("items") or [])
                if sync_state != "ready":
                    sync_ready = False
                # Confirmed ingest: raises on DB error, so watermark never advances if storage fails.
                res = self.ingest_checked(items, live=False, epoch=epoch, catchup=True, origin="history_backfill")
                if not res.accepted:
                    return stats
                stats["main_stored"] += res.stored_count
                missed.extend(res.new_rows)
                if res.max_main_pos > highest_pos:
                    highest_pos = res.max_main_pos
                if not hp.get("has_older"):
                    covered = True
                    break
                oldest = paging.page_floor(hp, before)
                if oldest is None:
                    # has_older is True, yet no usable main-stream position to page safely further: do not advance watermark.
                    covered = False
                    sync_ready = False
                    break
                if prev_wm > 0 and oldest <= target_floor:
                    covered = True
                    break
                if prev_wm == 0 and any(0 < float(m.at or 0) < now - t.inbox_window for m in items):
                    covered = True
                    break
                # (past what that round began with, not up to it: a reply said after that message came along since)
                before = gap_next if gap_next and gap_next < oldest <= max(1, gap_top - overlap) else oldest
            if failed_chat:
                stats["owed"] += 1
                self.store.sync_state_set(
                    bid, owner, "chat_main", chat.id,
                    watermark_pos=prev_wm,
                    watermark_at=float(st.get("watermark_at") or 0),
                    cursor={"owed": True, "reason": "fetch_failed",
                            **({"top": gap_top, "next": gap_next} if gap_next else {})},
                    now=now,
                )
                continue
            stats["chats"] += 1
            if sync_ready and covered:
                self.store.sync_state_set(
                    bid, owner, "chat_main", chat.id,
                    watermark_pos=highest_pos,
                    watermark_at=now,
                    cursor={"owed": False, "sync_state": "ready"},
                    now=now,
                )
            else:
                stats["owed"] += 1
                self.store.sync_state_set(
                    bid, owner, "chat_main", chat.id,
                    watermark_pos=prev_wm,  # do NOT advance contiguous watermark while incomplete
                    watermark_at=float(st.get("watermark_at") or 0),
                    cursor={"owed": True, "sync_state": "more_pages", "top": highest_pos, "next": before}
                    if sync_ready and before else {"owed": True, "sync_state": "partial"},
                    now=now,
                )

        # ---- Chain 2: active & known threads ----
        thread_targets: List[Tuple[str, str]] = []
        seen_threads = set()
        if not full:
            thread_limit = min(thread_limit, THREADS_A_ROUND)
        for pair in (self.store.recent_active_threads(now - 7 * 86400, limit=thread_limit) if only_threads is None
                     else only_threads):
            if pair not in seen_threads:
                seen_threads.add(pair)
                thread_targets.append(pair)
        try:
            extra_threads = (self.backend.active_thread_targets() or []) if only_threads is None else []
        except CredentialsExpired:
            raise
        except BackendError:
            extra_threads = []
        for pair in extra_threads:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                key_pair = (str(pair[0]), str(pair[1]))
                if key_pair[0] and key_pair[1] and key_pair not in seen_threads:
                    seen_threads.add(key_pair)
                    thread_targets.append(key_pair)

        # first those a read failed for: once others are more recent, nothing else would come back to them
        owed_threads = (self.store.owed_threads(bid, owner, now - 7 * 86400, limit=OWED_THREADS_A_ROUND)
                        if only_threads is None else [])
        for chat_id, root_id in owed_threads + [p for p in thread_targets[:thread_limit] if p not in owed_threads]:
            if not still_valid():
                return stats
            scope_id = "%s:%s" % (chat_id, root_id)
            st = self.store.sync_state_get(bid, owner, "chat_thread", scope_id) or {}
            began = time.time()
            prev_twm = int(st.get("watermark_pos") or 0)
            highest_tpos = prev_twm
            before_tp: Optional[int] = None
            # as for a chat: the gap the last round's pages did not get through is gone on with from where it stopped
            left = st.get("cursor") or {}
            gap_top, gap_next = int(left.get("top") or 0), int(left.get("next") or 0)
            t_pages = 0
            t_ok = True
            thread_complete = False
            while t_pages < 3 and still_valid():
                t_pages += 1
                try:
                    tp = self.backend.thread_history_page(chat_id, root_id, before_thread_position=before_tp, limit=100)
                except CredentialsExpired:
                    raise
                except BackendError:
                    t_ok = False
                    break
                if tp is None:
                    replies = self.backend.thread_history(chat_id, root_id, 100)
                    if replies is None:
                        thread_complete = True
                        break
                    tp = {"root": None, "items": replies, "has_older": False}
                if str(tp.get("sync_state") or "ready") != "ready":
                    t_ok = False  # what the external service had kept, not what the thread holds now: read again later
                batch: List[Message] = []
                root_msg = tp.get("root")
                if isinstance(root_msg, Message):
                    batch.append(root_msg)
                # (named by one of its replies, the thread has that one too: it is no first message)
                t_items = [m for m in (tp.get("items") or []) if isinstance(m, Message)
                           and (m.id != root_id or m.root_id not in ("", m.id))]
                batch.extend(t_items)
                res = self.ingest_checked(batch, live=False, epoch=epoch, catchup=True, thread_history=True,
                                          origin="history_backfill")
                if not res.accepted:
                    return stats
                stats["thread_stored"] += res.stored_count
                missed.extend(res.new_rows)
                if not t_ok:
                    break
                if res.max_thread_pos > highest_tpos:
                    highest_tpos = res.max_thread_pos
                t_positions = [int(m.thread_position) for m in t_items if isinstance(m.thread_position, int) and m.thread_position > 0]
                if not tp.get("has_older"):
                    thread_complete = True
                    break
                if not t_items or not t_positions:
                    # More older pages exist, yet no usable replies/thread_position to page further safely.
                    break
                oldest_tp = min(t_positions)
                if prev_twm > 0 and oldest_tp <= max(1, prev_twm - 2):
                    thread_complete = True
                    break
                if before_tp is not None and oldest_tp >= before_tp:
                    # Cursor stalled without reaching older replies: mark owed instead of advancing watermark.
                    break
                before_tp = gap_next if gap_next and gap_next < oldest_tp <= max(1, gap_top - 2) else oldest_tp
            with self.owned(epoch) as ok:  # (as in _owe_threads: neither writes over what the other just did)
                if not ok:
                    return stats
                # said to have something new since this read began (_owe_threads): that is still to be read
                asked = ((self.store.sync_state_get(bid, owner, "chat_thread", scope_id) or {}).get("cursor")
                         or {}).get("asked")
                if t_ok and thread_complete and float(asked or 0) < began:
                    stats["threads"] += 1
                    self.store.sync_state_set(
                        bid, owner, "chat_thread", scope_id,
                        watermark_pos=highest_tpos,
                        watermark_at=now,
                        cursor={"owed": False},
                        now=now,
                    )
                else:
                    stats["owed"] += 1
                    self.store.sync_state_set(
                        bid, owner, "chat_thread", scope_id,
                        watermark_pos=prev_twm,
                        watermark_at=float(st.get("watermark_at") or 0),
                        cursor=dict({"owed": True,
                                     "reason": "fetch_failed" if not t_ok or thread_complete else "incomplete"},
                                    **({"asked": asked} if asked else {}),
                                    **({"top": highest_tpos, "next": before_tp} if t_ok and before_tp
                                       else {"top": gap_top, "next": gap_next} if gap_next else {})),
                        now=now,
                    )

        # ---- Chain 3: periodic audit (recalls, edits, conversation metadata) ----
        if include_audit and still_valid():
            audit_prev = self.store.sync_state_get(bid, owner, "audit", "global") or {}
            failed_chats: List[str] = []
            failed_msgs: List[str] = []
            for chat in chats[:audit_chat_limit]:
                if not still_valid():
                    return stats
                try:
                    fresh = self.backend.chat_info(chat.id)
                except CredentialsExpired:
                    raise
                except BackendError:
                    failed_chats.append(chat.id)
                    continue
                with self.owned(epoch) as ok:
                    if not ok:
                        return stats
                    self.store.upsert_chat(fresh)
                    if getattr(self.backend, "archive_mute_fail_closed", False) and (fresh.kind or "group") == "group":
                        mstate = "unknown" if not getattr(fresh, "muted_known", True) else ("muted" if fresh.muted else "normal")
                        self.store.set_mute(fresh.id, mstate, owner)
            recent_msgs = self.store.recent_key_messages(now - 86400, limit=audit_msg_limit)
            for row in recent_msgs:
                if not still_valid():
                    return stats
                cid, mid = row["chat_id"], row["id"]
                try:
                    detail = self.backend.message_detail(cid, mid)
                except CredentialsExpired:
                    raise
                except BackendError:
                    failed_msgs.append("%s:%s" % (cid, mid))
                    continue
                stats["audited_msgs"] += 1
                if detail is None:
                    continue
                sec = str(getattr(detail, "security_state", "") or "normal").lower()
                if sec in ("recalled", "recalled_retained", "deleted", "dlp_blocked", "restricted"):
                    with self.owned(epoch) as ok:
                        if not ok:
                            return stats
                        self.store.mark_tombstone(owner, cid, mid, state=sec, reason="audit")
                    stats["recalled"] += 1
                    if sec in ("recalled", "recalled_retained") and self.agent is not None:
                        self.agent.on_recalled(cid, mid, epoch)
                elif detail.edited or (detail.text and detail.text != row.get("text")):
                    self.ingest_checked([detail], live=False, epoch=epoch, origin="edit_update")
            audit_incomplete = bool(failed_chats or failed_msgs)
            if audit_incomplete:
                stats["owed"] += 1
                self.store.sync_state_set(
                    bid, owner, "audit", "global",
                    watermark_at=float(audit_prev.get("watermark_at") or 0),
                    cursor={"owed": True, "audited": stats["audited_msgs"],
                            "failed_chats": failed_chats[:20], "failed_msgs": failed_msgs[:50]},
                    now=now,
                )
            else:
                self.store.sync_state_set(
                    bid, owner, "audit", "global",
                    watermark_at=now,
                    cursor={"owed": False, "audited": stats["audited_msgs"]},
                    now=now,
                )

        if not first and any(r.get("at_me") for r in missed):
            self._missed_note(missed, now, epoch)  # an @ no push brought: 自动代答 never saw it, so the user is told
            self._missed_flush()
        if only_threads is None:
            self.store.sync_state_set(bid, owner, "global", "", watermark_at=now, cursor={"stats": stats}, now=now)
            self.last_sync = now
        if stats["main_stored"] or stats["thread_stored"] or stats["recalled"]:
            self.mark_changed("inbox", "chats")
        return stats

    def ingest_checked(self, msgs: List[Message], *, live: bool = False, account: str = "",
                       epoch: Optional[int] = None, catchup: bool = False, thread_history: bool = False,
                       origin: str = "") -> IngestResult:
        """Checked persistence that never swallows storage errors. Watermarks must advance only after accepted==True."""
        if self.store is None:
            raise BackendError("本地数据库尚未初始化", "unreachable")
        if epoch is None:
            epoch = self.account_epoch()
        if not self.owns(epoch) or (account and not self.owns(epoch, account)):
            return IngestResult(0, [], 0, 0, accepted=False)
        new_rows = self.ingest(list(msgs), live=live, account=account, epoch=epoch,
                               catchup=catchup, thread_history=thread_history, origin=origin)
        # (a topic chat's replies have their places in it too: it is read up to the newest of any)
        max_main = max((int(m.position) for m in msgs if int(m.position or 0) > 0), default=0)
        max_thread = max((int(m.thread_position) for m in msgs
                          if isinstance(getattr(m, "thread_position", None), int) and m.thread_position > 0), default=0)
        return IngestResult(len(new_rows), new_rows, max_main, max_thread, accepted=True)

    # ------------------------------------------------------------------ storing messages

    def ingest(self, msgs: List[Message], live: bool, account: str = "", epoch: Optional[int] = None, *,
               catchup: bool = False, thread_history: bool = False,
               live_receipt: Optional[Tuple[int, float, float]] = None, origin: str = "") -> List[dict]:
        """account: whose the messages are, when the adapter says (another account's are never kept). epoch: the
        account generation (account_epoch) when they were asked for or heard (None: now); none of them, nor anything
        they bring (the chat, the names, a chat back from gone, an /agent request), is kept once another account's
        sign-in took the store since. Every write is made under owned, never while the service is asked."""
        if not msgs or self.store is None:
            return []
        if epoch is None:
            epoch = self.account_epoch()

        def stale() -> List[dict]:
            log.info("%d message(s) read for an account signed out meanwhile (or while closing): not stored", len(msgs))
            return []
        if not self.owns(epoch):
            return stale()
        if account and not self.owns(epoch, account):
            return []  # another account's, as the adapter says
        for chat_id in {m.chat_id for m in msgs}:
            known = self.store.get_chat(chat_id)
            # no name, or only the id as a stand-in (kept by older versions): ask the backend again
            if known is None or not known.get("name") or known.get("name") == chat_id:
                try:
                    info = self.backend.chat_info(chat_id)
                    with self.owned(epoch, account) as ok:
                        if not ok:
                            return stale()
                        self.store.upsert_chat(info)
                except BackendError:
                    pass
                except Exception:
                    log.exception("chat_info failed")
        me = self.account
        per_chat = bool(getattr(self.backend, "names_per_chat", False))  # a person has another name in each group
        where = lambda m: m.chat_id if per_chat else ""  # noqa: E731

        def learn(m: Message, looked_up: bool = False) -> bool:
            """A name, as it is learnt (a newer one learnt meanwhile is not undone later). looked_up: asked of the
            service because none was known; one learnt while it was asked is newer, and the message takes it."""
            with self.owned(epoch, account) as ok:
                if ok:
                    key = (where(m), m.sender_id)
                    newer = self._names.get(key) if looked_up else None
                    if newer:
                        m.sender_name = newer
                    else:
                        self._names[key] = m.sender_name
                        self.store.put_name(m.sender_id, m.sender_name, where(m))
                return ok
        for m in msgs:
            if m.mine:
                if not m.sender_name and me is not None:
                    m.sender_name = me.name
                continue
            if not m.sender_id:
                continue
            if m.sender_name:
                if self._names.get((where(m), m.sender_id)) != m.sender_name and not learn(m):
                    return stale()
                continue
            m.sender_name = (self._names.get((where(m), m.sender_id))
                             or self.store.name(m.sender_id, m.chat_id, here_only=per_chat))
            if not m.sender_name and self.backend is not None:
                try:
                    m.sender_name = self.backend.user_name(m.sender_id, m.chat_id) or ""
                except Exception:
                    m.sender_name = ""
                if m.sender_name and not learn(m, looked_up=True):
                    return stale()
        latest: Dict[str, float] = {}
        for m in msgs:  # a chat gone comes back with a newer message of someone's (joined again)
            if (m.type or "") != "SYSTEM" and (m.at or 0) > latest.get(m.chat_id, 0):
                latest[m.chat_id] = float(m.at or 0)
        strict_origin = bool(getattr(self.backend, "strict_origin", False))
        chat_ids = sorted({m.chat_id for m in msgs})
        kept = self.store.chat_versions(chat_ids)
        with self.owned(epoch, account) as ok:
            if not ok:
                return stale()
            if latest:
                self.store.chats_back(latest)
            acct_id = account or self.store.meta_get("account_id") or self._owner
            new = self.store.add_messages(msgs, from_history=not live,
                                          catchup=catchup and self.platform.message_retention,
                                          thread_history=thread_history and self.platform.message_retention,
                                          strict_origin=strict_origin, account_id=acct_id, origin=origin,
                                          claim_fresh=self.timing.agent_fresh if strict_origin else 0.0)
            if live_receipt is not None:
                self._record_live_receipt(*live_receipt)
            if new and self._auto_settle_by_own_msg():
                # the account's own line in the main stream: the service has the chat read up to it
                own: Dict[str, int] = {}
                for row in new:
                    pos = int(row.get("position") or 0)
                    if row.get("mine") and not row.get("root_id") and pos > 0 and not views.is_system(row):
                        own[row["chat_id"]] = max(own.get(row["chat_id"], 0), pos)
                if own:
                    self.store.note_read_states({c: {"read_position": p} for c, p in own.items()},
                                                self.store.meta_get("account_id"))
        if new or self.store.chat_versions(chat_ids) != kept:  # (an edit, a recall: a kept line reads otherwise now)
            self.mark_changed("inbox", "chats")
        if new:
            if live and self.agent is not None:
                for row in new:
                    if strict_origin:
                        if row.get("from_history"):
                            continue
                        if row.get("security_state", "normal") != "normal":
                            continue
                        if row.get("first_origin", "live_new") not in ("", "live_new", "messaging_manual"):
                            continue
                    try:
                        self.agent.on_message(row, epoch)  # claimed under owned(epoch) there
                    except Exception:
                        log.exception("/agent could not look at a message")
        return new

    def me_name(self) -> str:
        account = self.account
        return account.name if account is not None and account.name else "我"

    def mark_senders(self, rows: Iterable[Optional[dict]], epoch: Optional[int] = None) -> None:
        """sender_kinds (Feishu, off by default): each row's sender as "self", "bot" (a program, as the service told
        it: People) or "other" (anyone else, a sender not known to be a program yet too), in row["sender_kind"], for
        what hands it over (views: the archive, a thread's page, the Inbox's tags, the context lines). Off: nothing."""
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows or not self._declared("sender_kinds"):
            return
        others = {str(r.get("sender_id") or "") for r in rows if not r.get("mine")} - {""}
        bots: set = set()
        if others and self.people is not None:
            try:
                bots = self.people.bots(others, epoch)
            except Exception:
                log.exception("the senders' kinds were not read")
        for r in rows:
            if views.is_system(r):
                continue
            r["sender_kind"] = "self" if r.get("mine") else "bot" if str(r.get("sender_id") or "") in bots else "other"

    # ------------------------------------------------------------------ status

    def m_status(self, params: dict) -> dict:
        pname = self.platform.name
        out: Dict[str, Any] = {}
        if self.account and self.account.name:
            out["account"] = self.account.name
        if self.last_sync:
            out["last_sync"] = rfc3339(self.last_sync)
        if self.last_event:
            out["last_event"] = rfc3339(self.last_event)
        if self.setup_error:
            if self.setup_kind in ("", "config"):
                out.update(state="not_configured", error=self.setup_error,
                           guide=["在 设置 › 扩展 › %s 里把设置填好，扩展会自动重启" % self.manifest.get("name", "")])
            else:
                out.update(state="error", error=self.setup_error)
            return out
        starting = "starting" if self.platform.status_starting else "error"
        if not self.ready.is_set() or self.creds == "loading":
            out.update(state=starting, error="正在启动，读取登录信息…")
            return out
        if self.creds == "error":
            out.update(state="error", error=self.creds_error)
            return out
        if self.creds == "none":
            out.pop("account", None)
            out.update(state="not_signed_in", error="还没有登录%s" % pname,
                       guide=["在连接器设置里点“登录”，用%s手机 App 扫码" % pname])
            return out
        link, reason = self.link, self.link_reason
        if link == "up":
            out["state"] = "ok"
        elif link == "expired":
            out.update(state="error", error=reason or CredentialsExpired().message,
                       guide=["先退出登录，再点“登录”重新扫码"])
        elif link == "error":
            out.update(state="error", error=(reason or "连接%s出错了" % pname) + self._down_for())
        elif link == "down":
            out.update(state="error", error="连不上%s：%s，正在自动重连%s" % (pname, reason or "连接断开了", self._down_for()))
        else:
            out.update(state=starting, error="正在连接%s…" % pname)
        return out

    def _down_for(self) -> str:
        """How long the link has been down, said once that is long (link_alert_after), else nothing."""
        down = self.link_watch.down_for()
        return "（已断开约 %d 分钟）" % max(1, int(down // 60)) if down and down >= self.timing.link_alert_after else ""

    # ------------------------------------------------------------------ sign-in

    def _qr_prompt(self, url: str, hint: str, error: str = "") -> dict:
        out = {"step": "qr", "kind": "qr", "url": url, "interval": 2, "hint": hint}
        if error:
            out["error"] = error
        return out

    def _login_register(self, renew: bool) -> None:
        """A sign-in starts: from here the adapter's rotations are written again (WeChat seals the accepted sign-in
        before login_finish answers). The flow keeps the credentials generation it started in: a logout meanwhile
        ends it. renew: a QR the flow renews by itself, which never reopens what a logout closed."""
        with self._creds_mu:
            if renew:
                if self._creds_out and self._login_gen != self._creds_gen:
                    self._login = None
                    raise RPCError("已经退出登录了，请重新扫码登录")
                self._login_gen = self._creds_gen  # no logout since: the renewed QR is this generation's
            else:
                self._creds_out = False
                self._login_gen = self._creds_gen

    def _login_start(self, renew: bool = False, registered: bool = False):
        """A new QR sign-in (see _login_register; registered: done already for this step)."""
        if not registered:
            self._login_register(renew)
        return self.backend.login_start()

    def _login_direct(self):
        """A sign-in with nothing to scan (the adapter's account is signed in where it connects: AgentWechat): its
        LoginDone, or None for a QR. The step registered the sign-in first (_login_register), once for both."""
        direct = getattr(self.backend, "prepare_login_direct", None) or getattr(self.backend, "login_direct", None)
        if direct is None:
            return None
        if self.creds == "error" and getattr(self.backend, "signs_in_elsewhere", False):
            # the saved sign-in could not be read at start: read again first (a sign-in with nothing to scan takes
            # whatever account is there; it must not take the place of one saved and unread). A QR sign-in is the
            # user's own choice of account: it goes on as before
            creds = self._load_credentials()
            if creds is None and self.creds == "error":
                raise RPCError("读取保存的登录信息失败，稍后再试（没有登录，以免换成别的账号）")
            if creds is not None:
                self._credentials = creds
                self.backend.saved_credentials = dict(creds)
                self.creds = "present"
        done = None
        try:
            done = direct()
            if done is not None:
                strict_locks = (
                    self.store.strict_account_locks()
                    if (self.store is not None and hasattr(self.store, "strict_account_locks"))
                    else []
                )
                if getattr(self.backend, "forbids_account_switch", False) or strict_locks:
                    verified = self._verify_external_identity(done.account, getattr(done, "proof", None))
                    if verified is not None:
                        done.proof = verified
            return done
        except BackendError as e:
            if done is not None and callable(getattr(done, "drop", None)):
                try:
                    done.drop()
                except Exception:
                    log.exception("could not drop refused direct-login candidate")
            raise RPCError("没能登录：%s" % e.message)
        except Exception:
            if done is not None and callable(getattr(done, "drop", None)):
                try:
                    done.drop()
                except Exception:
                    log.exception("could not drop failed direct-login candidate")
            raise

    def m_login_step(self, params: dict) -> dict:
        if self.backend is None or self.store is None:
            raise RPCError(self.setup_error or "扩展还没准备好，请稍后再试")
        step = params.get("step") or ""
        p = self.platform
        with self._login_lock:
            if step and self._login is None and self.creds == "present" and self.link == "up":
                # a poll that arrives after the sign-in finished: still done (an empty step starts over)
                return {"done": True, "account": self.me_name()}
            if not step or self._login is None:
                self._login_register(renew=bool(step))  # a poll of a flow that ended: never past a logout
                direct = self._login_direct()
                if direct is not None:
                    return self._signed_in(direct)
                try:
                    qr = self._login_start(renew=bool(step), registered=True)
                except BackendError as e:
                    raise RPCError("没能开始登录：%s" % e.message)
                self._login = {"state": qr.state, "url": qr.url}
                return self._qr_prompt(qr.url, p.login_hint)
            flow = self._login
            try:
                status = self.backend.login_poll(flow["state"])
            except BackendError as e:
                if e.kind != "login":
                    return self._qr_prompt(flow["url"], p.login_hint, "暂时查不到扫码结果：%s" % e.message)
                # this attempt failed for a reason the user can act on (WeChat: confirm on the same LAN): a new QR
                # with the reason, not "expired"
                try:
                    qr = self._login_start(renew=True)
                except BackendError as e2:
                    self._login = None
                    cancel = getattr(self.backend, "login_cancel", None)
                    if callable(cancel):
                        try:
                            cancel(flow["state"])
                        except Exception:
                            pass
                    raise RPCError("扫码没成功（%s），换新二维码时出错：%s" % (e.message, e2.message))
                self._login = {"state": qr.state, "url": qr.url}
                return self._qr_prompt(qr.url, p.login_hint, "上次扫码没成功：%s。请按提示再扫一次" % e.message)
            if status == "scanned":
                return self._qr_prompt(flow["url"], p.login_hint_scanned)
            if status == "expired":
                try:
                    qr = self._login_start(renew=True)
                except BackendError as e:
                    self._login = None
                    cancel = getattr(self.backend, "login_cancel", None)
                    if callable(cancel):
                        try:
                            cancel(flow["state"])
                        except Exception:
                            pass
                    raise RPCError("二维码过期了，换新的时出错：%s" % e.message)
                self._login = {"state": qr.state, "url": qr.url}
                return self._qr_prompt(qr.url, p.login_hint_expired)
            if status != "confirmed":
                return self._qr_prompt(flow["url"], p.login_hint)
            done = None
            try:
                done = self.backend.login_finish(flow["state"])
                strict_locks = (
                    self.store.strict_account_locks()
                    if (self.store is not None and hasattr(self.store, "strict_account_locks"))
                    else []
                )
                if getattr(self.backend, "forbids_account_switch", False) or strict_locks:
                    verified = self._verify_external_identity(done.account, getattr(done, "proof", None))
                    if verified is not None:
                        done.proof = verified
            except BackendError as e:
                if done is not None and callable(getattr(done, "drop", None)):
                    try:
                        done.drop()
                    except Exception:
                        log.exception("could not drop refused QR login candidate")
                self._login = None
                raise RPCError("登录没有完成：%s" % e.message)
            except Exception:
                if done is not None and callable(getattr(done, "drop", None)):
                    try:
                        done.drop()
                    except Exception:
                        log.exception("could not drop failed QR login candidate")
                self._login = None
                raise
            return self._signed_in(done)

    def _signed_in(self, done) -> dict:
        """A sign-in finished (a QR scanned, or one with nothing to scan): seal it and start the link. Under
        _login_lock.
        The adapter answers as the new account from now on: the store is that account's at once (another account's
        wiped, the generation moved on), before anything here waits (a rotation being sealed holds _creds_mu), so
        nothing read meanwhile is kept for the account before; an account's work waits until it is bound (settle)
        and goes on only if it is still its store. A sign-in voided or not sealed leaves the store the new account's:
        it is signed out here then, and the next sign-in or restore binds again."""
        # signed in here (again): a fault of the link before it is over, untold; until this sign-in's link starts (a new
        # _gen), the link before it, still showing expired say, begins no new one
        with self.lock:
            link_gen = self._gen
        self.link_watch.session_over(hold=link_gen)
        with self._creds_cv:
            self._creds_hold = True  # until this sign-in is sealed (or not): background rotations wait
        try:
            voided, unsaved = self._take_in(done)
        finally:
            with self._creds_cv:
                self._creds_hold = False
        return self._after_take_in(done, voided, unsaved)

    def _take_in(self, done) -> tuple:
        """Bind the store to the account and seal its sign-in: (voided, unsaved)."""
        voided = unsaved = False
        with self.lock:
            if self.closing.is_set():
                raise RPCError("扩展正在关闭，这次登录没有完成，请稍后重新扫码")
            self._handed.clear()
            self._handoff_by = threading.current_thread()
            self._handoff = True
        try:
            proof = getattr(done, "proof", None)
            if proof is not None:
                self._bind_account(done.account, proof=proof)
            else:
                self._bind_account(done.account)
            take_fn = getattr(done, "take", None)
            if callable(take_fn):
                adopted = take_fn()
                if adopted is not None:
                    done.account = adopted
            self.account = done.account  # the store is its: what is said of the account now is this one's (the name
            # kept for a start, and the adapter's word, wait for the seal: _remember_account)
        except Exception:
            drop_fn = getattr(done, "drop", None)
            if callable(drop_fn):
                try:
                    drop_fn()
                except Exception:
                    log.exception("could not drop failed sign-in candidate")
            log.exception("the store could not be taken over by the account signed in")
            self._abandon_sign_in("登录没有完成，请重新扫码登录")
            raise RPCError("登录没有完成：本地数据没能换到这个账号，请重新扫码")
        finally:
            self._handoff = False
            self._handoff_by = None
            self._handed.set()
        with self._creds_mu:
            if self._creds_out or self._login_gen != self._creds_gen:
                voided = True  # a logout came while this QR was scanned: it stays signed out
            else:
                # a rotation handed over before this sign-in is never written after it
                with self._creds_cv:
                    self._creds_gen += 1
                try:
                    self._save_credentials(done.credentials)
                    self._credentials = done.credentials
                    self.backend.saved_credentials = dict(done.credentials)
                    self._creds_out = False
                except RPCError:
                    self._login = None
                    unsaved = True
                    with self._creds_cv:  # a rotation of this sign-in's session handed over meanwhile is not written
                        self._creds_gen += 1
        return voided, unsaved

    def _after_take_in(self, done, voided: bool, unsaved: bool) -> dict:
        if unsaved:
            # the adapter took this sign-in, the core keeps the one before: the adapter lets it go (outside
            # _creds_mu, as for a voided one), so nothing is sent as an account the core does not know it has
            self._abandon_sign_in("登录成功了，但保存登录信息失败，请重新登录")
            raise RPCError("登录成功了，但保存登录信息失败，请重新登录")
        if voided:
            # the logout stops the links itself (and says so); outside _creds_mu: the adapter may be sealing under its
            # own lock and waiting for it
            self._login = None
            self.account = None
            try:
                self.backend.logout()
            except Exception:
                log.exception("backend logout failed")
            raise RPCError("登录过程中退出了登录，这次扫码作废，请重新扫码")
        self._login = None
        acct = done.account
        self.creds = "present"
        try:
            self._remember_account(acct)  # the name a start shows: it is sealed now
        except Exception:
            log.exception("the account's name could not be kept (the sign-in goes on)")
        self._catchup_done.clear()
        if not self.connector_on:
            # signed in, but the user turned the connector off in Persona: nothing is received or sent
            self.mark_changed("inbox", "chats")
            return {"done": True, "account": acct.name or acct.id}
        self._start_link(restore=False)
        # Report done once the link is really up and the first history is in (bounded); polls meanwhile wait.
        deadline = time.monotonic() + self.timing.login_wait
        if self._link_up.wait(max(0.0, deadline - time.monotonic())):
            self._catchup_done.wait(max(0.0, deadline - time.monotonic()))
        self.mark_changed("inbox", "chats")
        return {"done": True, "account": acct.name or acct.id}

    def _abandon_sign_in(self, why: str) -> None:
        """A sign-in the adapter took and the core does not keep (voided, not sealed, not bound): every link stops (one
        may have reconnected as the new account meanwhile), the status says why, and the adapter lets it go."""
        self._login = None
        self.account = None  # not signed in as it here
        with self._creds_cv:
            self._creds_gen += 1  # what its session handed over is never written (after the hold is let go)
        with self.lock:
            self._next_link()
            self.link, self.link_reason = "expired", why
            self.link_watch.saw("expired")
            self._link_up.clear()
        self.link_watch.session_over()  # a fault of the link before it is over, untold
        self._done_wake.set()
        try:
            self.backend.logout()
        except Exception:
            log.exception("backend logout failed")

    def m_logout(self, params: dict) -> dict:
        with self._creds_mu:
            # from here no rotation is written: the delete below is the last write of the credentials
            with self._creds_cv:
                self._creds_gen += 1
            self._creds_out = True
            self._credentials = None
        with self.lock:
            self._next_link()
            self.link, self.link_reason = "idle", ""
            self.link_watch.saw("idle")
            self._link_up.clear()
        # signing out here ends a fault of the link untold, even if the same account signs in before the watch looks
        self.link_watch.session_over()
        self._done_wake.set()
        with self._login_lock:
            self._login = None
        if self.channel is not None:
            self.channel.forget_pending()  # signing out: nothing said before goes to Persona's 渠道 after it
        if self.backend is not None:
            try:
                self.backend.logout()
            except Exception:
                log.exception("backend logout failed")
        with self._creds_mu:  # after any write in flight; none comes after it
            try:
                clear_all = bool((params or {}).get("clear_all"))
                bid = self._backend_id()
                isolated = (bid == "external") or bool(getattr(self.backend, "isolated_credentials", False))
                vault_doc = self._cred_vault
                if not clear_all and isolated and not (isinstance(vault_doc, dict) and isinstance(vault_doc.get("backends"), dict)):
                    # Re-inspect stored secrets before touching them so we NEVER wipe another backend's bucket.
                    res = self.hub_call("connector.secrets.load", {"contribution": self.cid}) or {}
                    raw_b64 = res.get("data") if isinstance(res, dict) else None
                    if not raw_b64:
                        vault_doc = None
                        self._cred_vault = None
                    else:
                        try:
                            raw_obj = json.loads(base64.b64decode(raw_b64).decode("utf-8"))
                        except (ValueError, TypeError):
                            raise RPCError("共享凭据暂时无法解析，为保护旧后端封存凭据未删除保存的登录信息，请重试或显式清除全部凭据")
                        if not isinstance(raw_obj, dict):
                            raise RPCError("共享凭据格式异常，为保护旧后端封存凭据未删除保存的登录信息，请重试或显式清除全部凭据")
                        if raw_obj.get("_vault_version") == 2 and isinstance(raw_obj.get("backends"), dict):
                            vault_doc = raw_obj
                            self._cred_vault = raw_obj
                        else:
                            # Legacy bare credentials belong to larkagentx; leave them completely untouched!
                            self._cred_vault = {
                                "_vault_version": 2,
                                "active_backend": "larkagentx",
                                "backends": {"larkagentx": dict(raw_obj)},
                            }
                            vault_doc = self._cred_vault
                if not clear_all and isinstance(vault_doc, dict) and isinstance(vault_doc.get("backends"), dict):
                    remaining = {k: v for k, v in vault_doc["backends"].items() if k != bid}
                    if remaining:
                        if bid in vault_doc["backends"]:
                            vault = {"_vault_version": 2, "active_backend": next(iter(remaining)), "backends": remaining}
                            data = base64.b64encode(json.dumps(vault, ensure_ascii=False).encode("utf-8")).decode("ascii")
                            self.hub_call("connector.secrets.save", {"contribution": self.cid, "data": data})
                            self._cred_vault = vault
                    else:
                        self.hub_call("connector.secrets.delete", {"contribution": self.cid})
                        self._cred_vault = None
                elif clear_all or not isolated:
                    self.hub_call("connector.secrets.delete", {"contribution": self.cid})
                    self._cred_vault = None
            except RPCError as e:
                if "共享凭据" in (e.args[0] if e.args else ""):
                    raise
                raise RPCError("退出登录时删除保存的登录信息失败（%s），请再试一次" % (e.code or "error"))
            if self.backend is not None:
                self.backend.saved_credentials = None  # gone for good now (a failed delete keeps it, for the checks)
        self.creds = "none"
        self.restored.set()
        self.account = None
        self.mark_changed("inbox")
        return {}

    # ------------------------------------------------------------------ sends (journal: each key once)

    @staticmethod
    def _accepts_kw(fn: Any, name: str, *, allow_var_kw: bool = False) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        for p in sig.parameters.values():
            if allow_var_kw and p.kind == inspect.Parameter.VAR_KEYWORD:
                return True
            if p.name == name and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                return True
        return False

    def send_known(self, key: str) -> Optional[dict]:
        """What the journal says of key without taking it: the first result when it went out, an RPCError (in the
        words send_once uses) when it is still going or may have gone, None when it does not know the key."""
        blocking = self.store.write_journal_has_blocking(key) if hasattr(self.store, "write_journal_has_blocking") else None
        if blocking is not None:
            if key in self._inflight or ("%s:%d" % (key, int(blocking.get("part_index") or 0))) in self._inflight:
                raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
            raise RPCError("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里确认是否已发出。" % self.platform.name)
        row = self.store.send_get(key)
        if row is not None:
            if row["state"] == "done":
                return row["result"]
            # If passive echo reconciliation already confirmed the unified write_journal part, honor it.
            if hasattr(self.store, "write_journal_parts"):
                parts = self.store.write_journal_parts(key)
                confirmed_msg_parts = [
                    p for p in parts
                    if str(p.get("state") or "") == "confirmed"
                    and str(p.get("op_kind") or "") != "create_dm"
                ]
                if parts and all(str(p.get("state") or "") == "confirmed" for p in parts) and confirmed_msg_parts:
                    res = dict(confirmed_msg_parts[-1].get("result") or {})
                    mid = str(confirmed_msg_parts[-1].get("result_message_id") or "")
                    if mid and not res.get("message_ref") and not res.get("message_id"):
                        res["message_ref"] = mid
                    res.setdefault("text", "已发送")
                    return res
            if key in self._inflight:
                raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
            raise RPCError("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里确认是否已发出。" % self.platform.name)
        return None

    def send_once(self, key: str, kind: str, send) -> dict:
        """Run send() once for key. A key that went out answers its first result again; one whose earlier attempt has
        an unknown outcome is refused, never sent again; one that surely failed may try again."""
        blocking = self.store.write_journal_has_blocking(key) if hasattr(self.store, "write_journal_has_blocking") else None
        if blocking is not None:
            if key in self._inflight or ("%s:%d" % (key, int(blocking.get("part_index") or 0))) in self._inflight:
                raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
            raise RPCError("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里确认是否已发出。" % self.platform.name)
        row = self.store.send_get(key)
        if row is not None:
            if row["state"] == "done":
                return row["result"]
            if key in self._inflight:
                raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
            raise RPCError("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里确认是否已发出。" % self.platform.name)
        if not self.store.send_claim(key, kind):
            raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
        self._inflight.add(key)
        try:
            try:
                result = send()
            except SendRejected as e:
                self.store.send_release(key)
                status = getattr(e, "status", 0)  # only a status: a reason may quote the text
                log.info("a %s send was refused, nothing went out%s", kind, " (HTTP %d)" % status if status else "")
                refused = RPCError("没有发出去：%s" % e.message)
                refused.unsent = getattr(e, "unsent", False) is True and getattr(e, "transient", True) is not False
                raise refused
            except RPCError:
                self.store.send_release(key)
                raise
            except Exception as e:
                msg = e.message if isinstance(e, BackendError) else "发送时出错"
                self.store.send_finish(key, "uncertain", {"error": msg})
                if hasattr(self.store, "write_journal_claim") and self.store.write_journal_get(key, 0) is None:
                    sc = write_gate.current_scope(self)
                    status_s, _ = self.store.write_journal_claim(
                        key, 0,
                        account_id=sc.account_id,
                        tenant_id=sc.tenant_id,
                        backend_id=sc.backend_id,
                        backend_gen=sc.backend_gen,
                        op_kind=kind,
                        source=kind,
                    )
                    if status_s == "claimed":
                        self.store.write_journal_finish(
                            key, 0, "uncertain",
                            http_status=int(getattr(e, "status", 0) or 0),
                            error_code=str(getattr(e, "code", "") or type(e).__name__),
                            result={"error": msg},
                        )
                log.warning("a send ended with an unknown outcome (%s)", type(e).__name__)
                raise RPCError("发送结果不确定（%s），可能已经发出去了。不会自动重发，请先在%s里确认。" % (msg, self.platform.name))
            self.store.send_finish(key, "done", result)
            return result
        finally:
            self._inflight.discard(key)

    def journaled_write(
        self,
        op_key: str,
        part_index: int,
        op_kind: str,
        source: str,
        fn: Callable[[str], dict],
        *,
        chat_id: str = "",
        target_id: str = "",
        request_digest: str = "",
        body_text: str = "",
        mirror_legacy_key: str = "",
        legacy_kind: str = "",
        tool_name: str = "",
        tool_args: Optional[Dict[str, Any]] = None,
        has_user_confirmation: bool = False,
        gate_checked: bool = False,
    ) -> dict:
        """Execute one sharded write part through the unified write_journal and write_gate.

        Guarantees:
        - Parts already recorded as 'uncertain' or 'confirmed' NEVER resend (even across restarts or backend switches).
        - Deterministic UUIDv5 client_id per (account_id, op_key, part_index) is passed into fn(client_id).
        - Empty or local:* message IDs on message-producing ops are forced to 'uncertain' and NEVER retried.
        - Definite failures (SendRejected / pre-flight RPCError) record 'rejected' or 'failed_definite'.
        """
        part_inflight = "%s:%d" % (op_key, int(part_index))
        existing = self.store.write_journal_get(op_key, part_index)
        if existing is not None:
            st = str(existing.get("state") or "")
            if st == "confirmed":
                old_dig = str(existing.get("request_digest") or "")
                if request_digest and old_dig and request_digest != old_dig:
                    raise RPCError("这个请求标识已经用来发过另一条内容了", "op_id_reused")
                return dict(existing.get("result") or {})
            if st == "pending" and part_inflight in self._inflight:
                raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
            if st in ("uncertain", "pending"):
                raise RPCError("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里核对是否已发出。" % self.platform.name, "uncertain")
        if mirror_legacy_key:
            legacy_row = self.store.send_get(mirror_legacy_key)
            if legacy_row is not None:
                if legacy_row["state"] == "done":
                    return dict(legacy_row.get("result") or {})
                if mirror_legacy_key in self._inflight:
                    raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
                raise RPCError("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里核对是否已发出。" % self.platform.name, "uncertain")

        if gate_checked:
            sc = write_gate.current_scope(self)
        else:
            sc = write_gate.WriteGate.check_execute(
                self,
                op_kinds=op_kind,
                source=source,
                tool_name=tool_name,
                args=tool_args,
                request_id=op_key,
                chat_id=chat_id,
                has_user_confirmation=has_user_confirmation,
            )

        client_id = deterministic_client_id(sc.account_id, op_key, part_index)
        outcome, row = self.store.write_journal_claim(
            op_key,
            part_index,
            account_id=sc.account_id,
            tenant_id=sc.tenant_id,
            backend_id=sc.backend_id,
            backend_gen=sc.backend_gen,
            op_kind=op_kind,
            source=source,
            chat_id=chat_id,
            target_id=target_id,
            client_id=client_id,
            request_digest=request_digest,
            body_text=body_text,
            allow_retry_definite=True,
        )
        if outcome == "confirmed":
            return dict(row.get("result") or {})
        if outcome == "digest_mismatch":
            raise RPCError("这个请求标识已经用来发过另一条内容了", "op_id_reused")
        if outcome != "claimed":
            if outcome == "pending" and part_inflight in self._inflight:
                raise RPCError("同一个请求正在发送，请稍等，不会重复发送")
            raise RPCError("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里核对是否已发出。" % self.platform.name, "uncertain")

        legacy_claimed = False
        if mirror_legacy_key:
            legacy_claimed = self.store.send_claim(mirror_legacy_key, legacy_kind or op_kind)
            if not legacy_claimed:
                self.store.write_journal_finish(op_key, part_index, "failed_definite", error_code="LEGACY_INFLIGHT")
                legacy_row = self.store.send_get(mirror_legacy_key)
                if legacy_row is not None and legacy_row["state"] == "done":
                    return dict(legacy_row.get("result") or {})
                raise RPCError("同一个请求正在发送，请稍等，不会重复发送")

        self._inflight.add(part_inflight)
        if mirror_legacy_key:
            self._inflight.add(mirror_legacy_key)
        mkey = mirror_legacy_key if legacy_claimed else ""
        try:
            try:
                result = fn(client_id)
            except SendRejected as e:
                status = int(getattr(e, "status", 0) or 0)
                code = str(getattr(e, "code", "") or "")
                # Definite-failure HTTP status whitelist: HTTP 408 / 429 / 5xx / unknown statuses after dispatch
                # MUST NEVER be downgraded to failed_definite (which would permit retries/resends).
                definite_statuses = (0, 400, 401, 403, 404, 405, 409, 410, 413, 415, 422)
                unsent = getattr(e, "unsent", False) is True  # a check before the write failed: nothing was handed over
                if status not in definite_statuses and not unsent:
                    fin = self.store.write_journal_finish(
                        op_key, part_index, "uncertain",
                        http_status=status, error_code=code or ("HTTP_%d" % status),
                        result={"error": e.message},
                        mirror_legacy_key=mkey,
                    )
                    if fin is not None and str(fin.get("state") or "") == "confirmed":
                        res_ok = dict(fin.get("result") or {})
                        if fin.get("result_message_id") and not res_ok.get("message_ref"):
                            res_ok["message_ref"] = str(fin["result_message_id"])
                        res_ok.setdefault("text", "已发送")
                        return res_ok
                    log.warning("a %s write returned non-definite HTTP %d (%s): marked uncertain", op_kind, status, code)
                    raise RPCError("发送结果不确定（%s），可能已经发出去了。请先在%s里核对，不会自动重发。" % (e.message, self.platform.name), "uncertain")
                jstate = "rejected" if status == 403 or code in ("READ_ONLY_FORBIDDEN", "WRITE_POLICY_FORBIDDEN", "REJECTED") else "failed_definite"
                self.store.write_journal_finish(
                    op_key, part_index, jstate,
                    http_status=status, error_code=code or "SEND_REJECTED",
                    result={"error": e.message},
                    mirror_legacy_key=mkey,
                )
                log.info("a %s write was refused, nothing went out%s", op_kind, " (HTTP %d)" % status if status else "")
                refused = RPCError("没有发出去：%s" % e.message, code or "rejected")
                refused.unsent = unsent and getattr(e, "transient", True) is not False
                raise refused
            except RPCError as e:
                err_code = str(getattr(e, "code", "") or "RPC_ERROR")
                j_st = "uncertain" if err_code == "uncertain" else "failed_definite"
                self.store.write_journal_finish(
                    op_key, part_index, j_st,
                    error_code=err_code,
                    result={"error": e.args[0] if e.args else "出错了"},
                    mirror_legacy_key=mkey,
                )
                raise
            except Exception as e:
                msg = e.message if isinstance(e, BackendError) else "发送时出错"
                status = int(getattr(e, "status", 0) or 0)
                code = str(getattr(e, "code", "") or type(e).__name__)
                fin = self.store.write_journal_finish(
                    op_key, part_index, "uncertain",
                    http_status=status, error_code=code,
                    result={"error": msg},
                    mirror_legacy_key=mkey,
                )
                if fin is not None and str(fin.get("state") or "") == "confirmed":
                    # An exact live echo already confirmed this write while the response was in flight.
                    res_ok = dict(fin.get("result") or {})
                    if fin.get("result_message_id") and not res_ok.get("message_ref"):
                        res_ok["message_ref"] = str(fin["result_message_id"])
                    res_ok.setdefault("text", "已发送")
                    return res_ok
                log.warning("a %s write ended with an unknown outcome (%s)", op_kind, type(e).__name__)
                raise RPCError("发送结果不确定（%s），可能已经发出去了。请先在%s里核对，不会自动重发。" % (msg, self.platform.name), "uncertain")

            res_dict = dict(result or {})
            mid = str(res_dict.get("message_ref") or res_dict.get("message_id") or "").strip()
            res_chat = str(res_dict.get("chat_id") or chat_id or "").strip()
            msg_producing = op_kind in ("send_text", "send_reply", "send_thread_reply", "send_image", "send_file")
            strict_mid = bool(getattr(self.backend, "forbids_account_switch", False) or getattr(self.backend, "strict_origin", False))
            if msg_producing and (mid.startswith(("local:", "hub-", "tmp:", "pending:")) or (strict_mid and not mid)):
                err_code = "SYNTHETIC_MESSAGE_ID" if mid.startswith(("local:", "hub-", "tmp:", "pending:")) else "MISSING_MESSAGE_ID"
                fin = self.store.write_journal_finish(
                    op_key, part_index, "uncertain",
                    chat_id=res_chat, error_code=err_code,
                    result={"error": "服务未返回正式消息 ID"},
                    mirror_legacy_key=mkey,
                )
                if fin is not None and str(fin.get("state") or "") == "confirmed":
                    res_ok = dict(fin.get("result") or {})
                    if fin.get("result_message_id") and not res_ok.get("message_ref"):
                        res_ok["message_ref"] = str(fin["result_message_id"])
                    res_ok.setdefault("text", "已发送")
                    return res_ok
                raise RPCError("发送结果不确定（服务未返回正式消息 ID），可能已经发出去了。请先在%s里核对，不会自动重发。" % self.platform.name, "uncertain")

            self.store.write_journal_finish(
                op_key, part_index, "confirmed",
                result_message_id=mid,
                chat_id=res_chat,
                http_status=200,
                result=res_dict,
                mirror_legacy_key=mkey,
            )
            return res_dict
        finally:
            self._inflight.discard(part_inflight)
            if mirror_legacy_key:
                self._inflight.discard(mirror_legacy_key)

    def _not_handing_off(self) -> None:
        """A send that reaches the adapter while a sign-in is being taken in is refused: whoever asked for it checked
        whose it was before that began (the adapter may answer as the new account already)."""
        if self._handoff and self._handoff_by is not threading.current_thread():
            raise SendRejected("正在换%s账号，这条没有发出，请稍后再发" % self.platform.name)

    def create_chat_as_user(
        self,
        user_id: str,
        *,
        client_id: str = "",
        source: str = "tool",
        gate_checked: bool = False,
    ) -> str:
        """Open or create a direct chat through write_gate with optional deterministic client_id."""
        if self._switching:
            raise SendRejected("正在切换%s后端，没有创建私聊，请稍后再试" % self.platform.name, status=409, code="BACKEND_SWITCHING")
        if self._is_readonly():
            raise SendRejected("当前%s外部后端处于只读模式，禁止创建私聊" % self.platform.name, status=403, code="READ_ONLY_FORBIDDEN")
        if not self.signed_in:
            raise SendRejected("还没有登录%s" % self.platform.name)
        self._not_handing_off()
        if self.link == "expired":
            raise SendRejected("%s登录已失效，请重新扫码登录" % self.platform.name)
        if not gate_checked:
            write_gate.WriteGate.check_execute(
                self,
                op_kinds="create_dm",
                source=source or "tool",
                has_user_confirmation=(source in ("", "tool", "messaging_ui")),
                verify_scope=False,
            )
        extra: Dict[str, Any] = {}
        fn = self.backend.create_chat
        allow_var = bool(getattr(self.backend, "supports_client_id", False))
        if client_id and self._accepts_kw(fn, "client_id", allow_var_kw=allow_var):
            extra["client_id"] = client_id
        sc = write_gate.current_scope(self)
        if sc.account_id and self._accepts_kw(fn, "expected_user", allow_var_kw=allow_var):
            extra["expected_user"] = sc.account_id
        if sc.tenant_id and self._accepts_kw(fn, "expected_tenant", allow_var_kw=allow_var):
            extra["expected_tenant"] = sc.tenant_id
        return str(fn(user_id, **extra) or "")

    def words_read_back(self, text: str, mentions=None, rich: bool = False) -> str:
        """A send's words as its echo has them: a formatted one's without the markup (Backend.formatted_words)."""
        if not rich:
            return text
        try:
            return self.backend.formatted_words(text, list(mentions or ())) or text
        except Exception:
            return text

    def send_as_user(self, chat_id: str, text: str, reply_to: Optional[str] = None, root: Optional[str] = None,
                     to_chat: bool = False, mentions: Optional[List[Tuple[str, str, int]]] = None,
                     rich: bool = False, account: str = "", in_thread: bool = False,
                     client_id: str = "", source: str = "", gate_checked: bool = False,
                     before_send: Optional[Callable[[], None]] = None) -> str:
        """before_send: called by a backend that takes it once everything it asks the service first is answered, right
        before the message goes; what it raises (SendRejected) is a send that surely did not go out. mentions [(user id, name, offset)] (textutil.mention_spans): real @s, each "@name" at offset in text, only
        where the backend can_mention (SendRejected else). rich: the text is in the Markdown subset (markup) and goes
        formatted, only where the backend can_format (SendRejected else). account: sent only as this account (the
        backend checks it where it takes the session that sends; SendRejected else). in_thread: into root's thread or
        not at all (SendRejected where the chat has no threads). Both only for a backend that takes them (outbound
        sends, outbound.py): passed on only when given."""
        if self._switching:
            raise SendRejected("正在切换%s后端，这条没有发出，请稍后再试" % self.platform.name, status=409, code="BACKEND_SWITCHING")
        if self._is_readonly():
            raise SendRejected("当前%s外部后端处于只读模式，禁止发送消息" % self.platform.name, status=403, code="READ_ONLY_FORBIDDEN")
        if not self.signed_in:
            raise SendRejected("还没有登录%s" % self.platform.name)
        self._not_handing_off()
        if self.link == "expired":
            raise SendRejected("%s登录已失效，请重新扫码登录" % self.platform.name)
        if not gate_checked:
            op_kind = "send_thread_reply" if (root or in_thread) else ("send_reply" if reply_to else "send_text")
            eff_source = source or "tool"
            write_gate.WriteGate.check_execute(
                self,
                op_kinds=op_kind,
                source=eff_source,
                chat_id=chat_id,
                has_user_confirmation=(eff_source in ("tool", "messaging_ui", "inbox")),
                verify_scope=False,
            )
        if mentions and not getattr(self.backend, "can_mention", False):
            raise SendRejected("%s这里不能 @人" % self.platform.name)
        if rich and not getattr(self.backend, "can_format", False):
            raise SendRejected("%s这里不能发带格式的消息" % self.platform.name)
        # Register before the backend sends: the live echo can reach us before the backend returns its message ID.
        heard = self.words_read_back(text, mentions, rich)
        agent = self.agent
        kind = "POST" if rich else "TEXT"
        gen = agent.own_send(chat_id, heard, kind=kind) if agent is not None else None
        if self.channel is not None:  # its echo in the 渠道's chat is no line of the user's (a formatted one: a POST)
            self.channel.outgoing(chat_id, heard, post=rich)
        # only when set: a backend that never reads "thread_chat" or takes no @s need not know the words
        extra: Dict[str, Any] = {}
        if to_chat and (root or getattr(self.backend, "forbids_account_switch", False)
                        or getattr(self.backend, "supports_client_id", False)):
            extra["to_chat"] = True
        if mentions:
            extra["mentions"] = list(mentions)
        if rich:
            extra["rich"] = True
        if account:
            extra["account"] = account
        if in_thread:
            extra["in_thread"] = True
        send_fn = self.backend.send
        allow_var = bool(getattr(self.backend, "supports_client_id", False))
        if client_id and self._accepts_kw(send_fn, "client_id", allow_var_kw=allow_var):
            extra["client_id"] = client_id
        if before_send is not None and self._accepts_kw(send_fn, "before_send", allow_var_kw=False):
            extra["before_send"], before_send = before_send, None
        sc = write_gate.current_scope(self)
        if sc.account_id and self._accepts_kw(send_fn, "expected_user", allow_var_kw=allow_var):
            extra["expected_user"] = sc.account_id
        if sc.tenant_id and self._accepts_kw(send_fn, "expected_tenant", allow_var_kw=allow_var):
            extra["expected_tenant"] = sc.tenant_id
        try:
            if before_send is not None:  # (a backend that does not take it: right before it is handed the message)
                before_send()
            mid = send_fn(chat_id, text, reply_to or None, root or None, **extra)
        except SendRejected:
            if self.channel is not None:
                self.channel.outgoing(chat_id, heard, failed=True, post=rich)  # surely not sent: it stands for nothing
            if agent is not None:
                agent.own_send(chat_id, heard, failed=True, gen=gen, kind=kind)
            raise
        if self.channel is not None:
            self.channel.outgoing(chat_id, heard, str(mid or ""), post=rich)  # known by its id from now on
        if agent is not None and mid:
            agent.own_send(chat_id, heard, str(mid), gen=gen, kind=kind)
        return mid

    def send_image_as_user(self, chat_id: str, path: str, reply_to: str = "", root: str = "",
                           to_chat: bool = False, source: str = "", gate_checked: bool = False,
                           client_id: str = "", in_thread: bool = False) -> str:
        """A picture (checked and copied by images.take) into the chat as the user; refuses to downgrade a threaded or
        quoted image into the main stream when backend.image_threads is False."""
        if self._switching:
            raise SendRejected("正在切换%s后端，这张图片没有发出，请稍后再试" % self.platform.name, status=409, code="BACKEND_SWITCHING")
        if self._is_readonly():
            raise SendRejected("当前%s外部后端处于只读模式，禁止发送图片" % self.platform.name, status=403, code="READ_ONLY_FORBIDDEN")
        if not self.signed_in:
            raise SendRejected("还没有登录%s" % self.platform.name)
        self._not_handing_off()
        if self.link == "expired":
            raise SendRejected("%s登录已失效，请重新扫码登录" % self.platform.name)
        if not gate_checked:
            eff_source = source or "tool"
            write_gate.WriteGate.check_execute(
                self,
                op_kinds="send_image",
                source=eff_source,
                has_user_confirmation=(eff_source in ("tool", "messaging_ui")),
                verify_scope=False,
            )
        if not getattr(self.backend, "can_send_images", False):
            raise SendRejected("%s这里现在不能发图片" % self.platform.name)
        if (reply_to or root or in_thread) and not getattr(self.backend, "image_threads", False):
            raise SendRejected(
                "当前后端不支持把图片发到指定话题或引用位置，已拒绝降级发到群主流",
                status=400,
                code="IMAGE_THREADS_UNSUPPORTED",
            )
        agent = self.agent
        target = root or reply_to
        gen = agent.own_send(chat_id, target, kind="IMAGE") if agent is not None else None
        if self.channel is not None:
            # its echo in the 渠道's chat (it may come before its id is known) is no line of the user's
            self.channel.outgoing(chat_id, "", picture=True)
        img_fn = self.backend.send_image
        allow_var = bool(getattr(self.backend, "supports_client_id", False))
        extra: Dict[str, Any] = {}
        if (reply_to or root) and getattr(self.backend, "image_threads", False):
            extra["reply_to"] = reply_to or None
            extra["root"] = root or None
            extra["to_chat"] = bool(to_chat)
        elif to_chat and self._accepts_kw(img_fn, "to_chat", allow_var_kw=allow_var):
            extra["to_chat"] = True
        if in_thread and self._accepts_kw(img_fn, "in_thread", allow_var_kw=allow_var):
            extra["in_thread"] = True
        if client_id and self._accepts_kw(img_fn, "client_id", allow_var_kw=allow_var):
            extra["client_id"] = client_id
        sc = write_gate.current_scope(self)
        if sc.account_id and self._accepts_kw(img_fn, "expected_user", allow_var_kw=allow_var):
            extra["expected_user"] = sc.account_id
        if sc.tenant_id and self._accepts_kw(img_fn, "expected_tenant", allow_var_kw=allow_var):
            extra["expected_tenant"] = sc.tenant_id
        try:
            mid = img_fn(chat_id, path, **extra)
        except SendRejected:
            if self.channel is not None:
                self.channel.outgoing(chat_id, "", failed=True, picture=True)  # surely not sent: no picture stands
            if agent is not None:
                agent.own_send(chat_id, target, failed=True, gen=gen, kind="IMAGE")
            raise
        if self.channel is not None:
            self.channel.outgoing(chat_id, "", str(mid or ""), picture=True)  # known by its id from now on
        if agent is not None and mid:
            agent.own_send(chat_id, target, str(mid), gen=gen, kind="IMAGE")
        return mid

    # ------------------------------------------------------------------ inbox

    def m_inbox_collect(self, params: dict) -> dict:
        store = self.store
        if store is None:
            return {"things": []}
        t = self.timing
        epoch = self.account_epoch()  # one account's store: another's sign-in while it reads ends this read
        with self._inbox_mu:
            now = time.time()
            since = now - t.inbox_window
            rules = str(self.config.get("triage_rules") or "").strip()[:4000]
            triage = frozenset(_id_list(self._declared("inbox_triage_chats")))
            private = frozenset(_id_list(self._declared("inbox_private_dms")))
            me, can_reply = self.me_name(), self.signed_in
            has_mute = getattr(self.backend, "has_mute", False)
            has_avatars = getattr(self.backend, "has_avatars", False)
            # Effective Inbox settings, including presentation and sign-in state.
            # inbox_read_reply (Feishu, off by default): the read-then-replied evidence, where the backend can tell
            # (no backend yet, or none could be made: the Inbox still reads what is kept, without it)
            read_reply = bool(self._declared("inbox_read_reply")) and bool(self.platform.owner_response) and \
                self.backend is not None and type(self.backend).my_reads is not Backend.my_reads
            # privacy exclusions (inbox_exclude_chats / _direct_chats), four-dimension settle switches, programs' chats
            settle_remote = self._settle_remote_read_active()
            settle_done = self._settle_done_mark_active()
            own_mode = self._settle_own_reply_mode()
            settle_react = self._settle_own_reaction_active()
            settings = (rules, triage, private, me, can_reply, self.tz, has_mute, has_avatars,
                        self.platform.name, self.platform.inbox_topics, read_reply, self._exclusions(),
                        (settle_remote, settle_done, own_mode, settle_react), self._declared("inbox_bot_kind") is True)
            key = (store, store.snapshot_scope, epoch, store.changes, settings,
                   t.inbox_most, t.inbox_window, int(now // 60))
            cached = self._inbox_cache
            # Refresh decisions need the current check times, even when no chat or message changed. These small
            # batched reads also cover values changed without going through the Store's write methods.
            if (cached is None or cached.key != key or cached.at > now or cached.oldest < since or now >= cached.ripe
                    or cached.mutes != self._inbox_mutes(store, cached.mutes)
                    or cached.avatars != self._inbox_avatars(store, cached.avatars)):
                cached = self._collect_chat_inbox(store, key, now, since, settings)
                self._inbox_cache = cached
        if cached.mutes:
            self._ask_mutes([cid for cid, (_, at) in cached.mutes.items() if at < now - t.mute_ttl], epoch=epoch)
        if cached.avatars:
            self._ask_avatars([cid for cid, (_, at) in cached.avatars.items() if at < now - t.avatar_ttl], epoch=epoch)
        if cached.wants:
            self._ask_reads(list(cached.wants), epoch=epoch)
        # Cached inbox.collect results share their dictionaries across calls. Treat them as read-only.
        result = cached.result
        if self.platform.inbox_extra is not None:
            try:
                extra = self.platform.inbox_extra(self)  # mail has its own owner, settings and time window
                if extra:
                    result = {"things": [*result["things"], *extra]}
            except Exception as e:
                log.warning("the platform Inbox source failed (%s)", type(e).__name__)
        if epoch != self.account_epoch():
            return {"things": []}  # read partly for another account: none of it is handed over
        return result

    def _collect_chat_inbox(self, store: Store, key: tuple, now: float, since: float,
                            settings: tuple) -> _InboxCollection:
        (rules, triage, private, me, can_reply, tz, has_mute, has_avatars, platform, inbox_topics, read_reply, ex,
         settle_flags, _) = settings
        settle_remote, settle_done, own_mode, settle_react = settle_flags
        allow_read_or_done = bool(settle_remote or settle_done)
        can_settle = (
            (lambda _r: False) if own_mode == "disabled"
            else (views.strict_own_reply_settles if own_mode == "strict" else None)
        )
        owner = store.meta_get("account_id")
        chats = [c for c in store.chats_since(since, self.timing.inbox_most) if not self._excluded(c["id"], c, ex)]
        positions = store.read_states([c["id"] for c in chats], owner) if allow_read_or_done else {}
        bots = self._bot_chats(chats, key[2])
        groups = [c["id"] for c in chats if views.chat_kind(c) == "group"]
        mutes = self._inbox_mutes(store, groups) if has_mute else {}
        topics_from = 0.0
        if inbox_topics:
            # when a group's topics first became items of their own here: what a topic group said before then was its
            # one item, which is handed over done (views.inbox_things) so no item of the version before stays open
            try:
                topics_from = float(store.meta_get("inbox_topics_at") or 0)
            except ValueError:
                pass
            if not topics_from:
                topics_from = now
                store.meta_set("inbox_topics_at", repr(topics_from))

        generation, versions = store.chat_versions(c["id"] for c in chats)
        scope = (store, store.snapshot_scope, generation, me, can_reply, tz, rules, platform, settle_flags)
        entries = {}
        missing = {60: {}, TOPIC_ROWS: {}}
        for chat in chats:
            cid = chat["id"]
            topics = inbox_topics and views.chat_kind(chat) == "group"
            mute, _ = mutes.get(cid, ("", 0.0))
            read = positions.get(cid)
            chat_key = (scope, versions[cid], chat, topics, topics_from, mute, cid in triage, private,
                        (read["read_position"], read["done_at"]) if read else None, cid in bots)
            hit = self._inbox_chats.get(cid)
            # (its fourth: when an unreadable @ or direct message in it becomes a placeholder line: drawn again then)
            if hit is not None and hit[0] == chat_key and (len(hit) < 4 or now < hit[3]):
                entries[cid] = hit  # (its wants, the third: asked about again, at most once per read_retry)
            else:
                missing[TOPIC_ROWS if topics else 60][cid] = chat_key
        wants: List[Tuple[str, str]] = []  # one chat's at a time (views.inbox_thing fills it)
        for limit, pending in missing.items():
            if not pending:
                continue
            reacted = store.owner_reactions(pending) if settle_react else {}
            reads = store.owner_reads(pending) if read_reply else {}
            rows_by_chat = store.inbox_rows_many(pending, limit)
            if own_mode == "strict" and hasattr(store, "attach_message_origins"):
                store.attach_message_origins(rows_by_chat, owner)
            for cid, rows in rows_by_chat.items():
                chat_key = pending[cid]
                self.mark_senders(rows)  # sender_kinds: the context's lines and the item's tags say who wrote
                _, _, chat, topics, _, mute, sort_by_model, _, _, bot = chat_key
                # A setting may name a chat by id or, in a DM, by the other person.
                hidden = cid in private or (bool(private) and views.chat_kind(chat) == "dm"
                                            and (chat.get("peer_id") or store.dm_peer(cid)) in private)
                topic_times: Dict[str, float] = {}
                ripening: List[float] = []
                items = views.inbox_things(chat, rows, topics=topics, since=float("-inf"), until=topics_from,
                                           topic_times=topic_times, platform=platform, tz=tz, me=me, rules=rules,
                                           can_reply=can_reply, mute=mute, triage=sort_by_model, private=hidden,
                                           reactions=reacted.get(cid) or {}, evidence=self.platform.owner_response,
                                           reads=reads.get(cid, set()) if read_reply else None, wants=wants,
                                           now=now, ripening=ripening,
                                           last_text=self.platform.inbox_last_text,
                                           read_state=positions.get(cid), bot=bot,
                                           can_settle=can_settle,
                                           allow_read_pos=settle_remote,
                                           allow_done_mark=settle_done)
                entries[cid] = (chat_key, [(topic_times.get(item["thread"], float("inf")), item) for item in items],
                                tuple(wants), min(ripening, default=float("inf")))
                wants.clear()
        self._inbox_chats = entries

        oldest = min((chat["last_at"] for chat in chats), default=float("inf"))
        visible = {}
        for chat in chats:
            cid = chat["id"]
            for at, item in entries[cid][1]:
                if at >= since:
                    oldest = min(oldest, at)
                    visible.setdefault(cid, []).append(item)
        avatars = self._inbox_avatars(store, visible) if has_avatars else {}
        things = []
        for cid, items in visible.items():
            avatar = avatars.get(cid, ("", 0.0))[0]
            things.extend(dict(item, avatar=avatar) if avatar else item for item in items)
        wanted = tuple(w for cid in visible for w in (entries[cid][2] if len(entries[cid]) > 2 else ()))
        ripe = min((e[3] for e in entries.values() if len(e) > 3), default=float("inf"))
        return _InboxCollection(key, now, oldest, {"things": things}, mutes, avatars, wanted, ripe)

    @staticmethod
    def _inbox_mutes(store: Store, groups: Iterable[str]) -> Dict[str, Tuple[str, float]]:
        checks = dict.fromkeys(groups, ("", float("-inf")))
        if checks:
            checks.update(store.mutes(checks, store.meta_get("account_id")))
        return checks

    @staticmethod
    def _inbox_avatars(store: Store, chats: Iterable[str]) -> Dict[str, Tuple[str, float]]:
        checks = dict.fromkeys(chats, ("", float("-inf")))
        checks.update(store.avatars(checks))
        return checks

    def _declared(self, name: str) -> Any:
        """A setting's value, only where this extension's manifest has the setting (None else): a platform without it
        never acts on one a config may carry."""
        props = ((self.manifest.get("configuration") or {}).get("properties") or {})
        return self.config.get(name) if name in props else None

    def _ask_mutes(self, chat_ids: List[str], *, epoch: int) -> None:
        """Ask the service, in the background, whether these groups are muted (none known, or an hour old), each at
        most once per mute_retry; when one changed, the Inbox is told (connector.changed) to read the rows again."""
        t = self.timing
        now = time.monotonic()
        with self.lock:
            if (not chat_ids or epoch != self.account_epoch() or self._mutes_by is not None
                    or not self.signed_in or self.link != "up"):
                return
            due = [c for c in chat_ids if self._mutes_tried.get(c, -1e18) <= now - t.mute_retry][:t.mute_batch]
            if not due:
                return
            for c in due:
                self._mutes_tried[c] = now
            if len(self._mutes_tried) > 4 * t.inbox_most:  # the ones asked about longest ago go first
                for c, _ in sorted(self._mutes_tried.items(), key=lambda kv: kv[1])[:len(self._mutes_tried) // 2]:
                    del self._mutes_tried[c]
            self._mutes_by = threading.Thread(target=self._mutes_round, args=(due, epoch), name="openmate-mutes",
                                              daemon=True)
            self._mutes_by.start()

    def _mutes_round(self, due: List[str], epoch: int) -> None:
        changed = False
        try:
            owner = self.store.meta_get("account_id")
            before = self.store.mutes(due, owner)
            for chat_id in due:
                if self.closing.is_set() or not self.owns(epoch):
                    return
                try:
                    muted = self.backend.chat_mute(chat_id)
                except BackendError as e:
                    log.info("a group's mute state was not read: %s", e.kind)
                    muted = None  # not known now: the Inbox goes the old way until it is read again (mute_ttl)
                except Exception:
                    log.exception("chat_mute failed")
                    muted = None
                state = "unknown" if muted is None else ("muted" if muted else "normal")
                with self.owned(epoch) as ok:  # another account's sign-in meanwhile: its store is not written
                    if not ok:
                        return
                    if self.store.get_chat(chat_id) is None:
                        continue
                    self.store.set_mute(chat_id, state, owner)
                if state != before.get(chat_id, ("", 0.0))[0]:
                    changed = True
        finally:
            with self.lock:
                self._mutes_by = None
            if changed and self.changed is not None:
                self.changed.mark("inbox")

    def _ask_reads(self, wants: List[Tuple[str, str]], *, epoch: int) -> None:
        """Ask the service, in the background, whether the user has read these messages (inbox_read_reply: the newest
        lines of Inbox items the user spoke after in the same chat), each at most once per read_retry; one found read
        is kept, and its chat read again by the Inbox (connector.changed)."""
        now = time.monotonic()
        retry = self.timing.read_retry
        with self.lock:
            tried = self.__dict__.setdefault("_reads_tried", {})
            if (not wants or epoch != self.account_epoch() or self.__dict__.get("_reads_by") is not None
                    or not self.signed_in or self.link != "up"):
                return
            due = [w for w in dict.fromkeys(wants) if tried.get(w, -1e18) <= now - retry][:READS_ASK_MOST]
            if not due:
                return
            for w in due:
                tried[w] = now
            if len(tried) > 4 * self.timing.inbox_most:  # the ones asked about longest ago go first
                for w, _ in sorted(tried.items(), key=lambda kv: kv[1])[:len(tried) // 2]:
                    del tried[w]
            self._reads_by = threading.Thread(target=self._reads_round, args=(due, epoch), name="openmate-reads",
                                              daemon=True)
            self._reads_by.start()

    def _reads_round(self, due: List[Tuple[str, str]], epoch: int) -> None:
        found: List[Tuple[str, str]] = []
        try:
            if self.closing.is_set() or not self.owns(epoch):
                return
            backend = self.backend
            if backend is None:
                return
            try:
                read = backend.my_reads([m for _, m in due]) or {}
            except BackendError as e:
                log.info("whether messages were read was not asked: %s", e.kind)
                return
            except Exception:
                log.exception("my_reads failed")
                return
            found = [(c, m) for c, m in due if read.get(m) is True]
            with self.owned(epoch) as ok:  # another account's sign-in meanwhile: its store is not written
                if ok and found:
                    self.store.set_owner_reads(found)
        finally:
            with self.lock:
                self._reads_by = None
            if found and self.changed is not None:
                self.changed.mark("inbox")

    def _ask_avatars(self, chat_ids: List[str], *, epoch: Optional[int] = None) -> None:
        """Ask the service, in the background, for the pictures of these chats (none, or a day old), each at most once
        per avatar_retry; when one changed, the Inbox is told (connector.changed) to read the rows again."""
        t = self.timing
        now = time.monotonic()
        with self.lock:
            if (not chat_ids or (epoch is not None and epoch != self.account_epoch()) or self._avatars_by is not None
                    or not self.signed_in or self.link != "up"):
                return
            due = [c for c in chat_ids if self._avatars_tried.get(c, -1e18) <= now - t.avatar_retry][:t.avatar_batch]
            if not due:
                return
            for c in due:
                self._avatars_tried[c] = now
            if len(self._avatars_tried) > 4 * t.inbox_most:  # the ones asked about longest ago go first
                for c, _ in sorted(self._avatars_tried.items(), key=lambda kv: kv[1])[:len(self._avatars_tried) // 2]:
                    del self._avatars_tried[c]
            epoch = self.account_epoch()
            self._avatars_by = threading.Thread(target=self._avatars_round, args=(due, epoch), name="openmate-avatars",
                                                daemon=True)
            self._avatars_by.start()

    def _avatars_round(self, due: List[str], epoch: int) -> None:
        changed = False
        try:
            before = self.store.avatars(due)
            for chat_id in due:
                if self.closing.is_set() or not self.owns(epoch):
                    return
                with self.owned(epoch) as ok:  # (this account's store: its own people)
                    if not ok:
                        return
                    peer = self.store.dm_peer(chat_id)
                try:
                    fresh = getattr(self.backend, "chat_picture", None)  # the service asked now, not a kept row
                    # (with the other person of a direct chat as the store knows them: the backend may not, yet)
                    info = fresh(chat_id, peer) if callable(fresh) else self.backend.chat_info(chat_id)
                except BackendError as e:
                    log.info("a chat's picture was not read: %s", e.kind)
                    continue
                except Exception:
                    log.exception("chat_info failed (a chat's picture)")
                    continue
                if getattr(info, "avatar", None) is None or info.id != chat_id:
                    continue
                with self.owned(epoch) as ok:  # another account's sign-in meanwhile: its store is not written
                    if not ok:
                        return
                    if self.store.get_chat(chat_id) is None:
                        continue  # (gone meanwhile: nothing to draw it for)
                    self.store.set_avatar(chat_id, info.avatar)  # only the picture: the rest is the chat's own
                if info.avatar != before.get(chat_id, ("", 0.0))[0]:
                    changed = True
        finally:
            with self.lock:
                self._avatars_by = None
            if changed and self.changed is not None:
                self.changed.mark("inbox")

    def m_inbox_reply(self, params: dict) -> dict:
        if params.get("changes"):
            raise RPCError("%s会话不支持修改状态，只能回复文字" % self.platform.name)
        thread = str(params.get("thread") or "")
        chat_id, topic = self._thread_of(thread)
        text = str(params.get("text") or "")
        epoch = self.account_epoch()  # the inbox it was asked from is this account's
        if not text.strip():
            raise RPCError("回复内容是空的")
        if not chat_id or self.store is None:
            raise RPCError("缺少要回复的会话")
        last = str(params.get("last") or "")
        chat = self.store.get_chat(chat_id)
        if chat is None:
            raise RPCError("本地没有这个%s会话" % self.platform.name)
        reply_to, root = None, None
        last_row = self.store.message(chat_id, last) if last else None
        if topic:
            # a topic's item: the reply goes into that topic, under its last line of someone else's (else its root)
            if last_row is not None and not last_row.get("mine") and (last_row.get("root_id") or last_row["id"]) == topic:
                reply_to = last_row["id"]
            else:
                reply_to = topic
            root = topic
        elif last_row is not None and not last_row.get("mine"):
            if last_row.get("root_id"):
                reply_to, root = last_row["id"], last_row["root_id"]
            elif chat.get("kind") != "dm":
                reply_to = last_row["id"]
        # the reply's @s ([{"id", "name"}], as the Inbox's suggestion gives them, larkx #1262) as real @s, and its
        # Markdown as formatted text, where the backend can (Feishu); elsewhere the text goes plain, as before
        raw = params.get("mentions") if getattr(self.backend, "can_mention", False) else None
        named: Dict[str, str] = {}  # id → the name the suggestion gave it
        for m in raw if isinstance(raw, list) else []:
            uid = str(m.get("id") or "").strip() if isinstance(m, dict) else ""
            name = str(m.get("name") or "").strip().lstrip("@").strip() if uid else ""
            if uid and uid in named and named[uid] != name:
                raise RPCError("要 @ 的人 %s 给了两个名字（%s、%s），这条回复没有发出" % (uid, named[uid], name))
            if uid:
                named[uid] = name
        ids = list(named)
        client_id = str(params.get("client_id") or "")
        if client_id:
            key = "inbox:" + client_id
        else:
            key = "inbox:" + hashlib.sha256("\x00".join([thread, last, text] + (
                [json.dumps(sorted(ids))] if ids else [])).encode("utf-8")).hexdigest()
        sent = self.send_known(key)
        if sent is not None:
            return {}  # asked before: answered from the journal (send_once), whatever the names read now
        me = getattr(self, "account", None)
        if me is not None and me.id in named:  # sent as you, an @ of you reads as an @自己 request
            raise RPCError("要 @ 的人里不能有你自己，这条回复没有发出")
        for uid in ids:  # one given without a name: the name this chat's list is checked by is the one known for it
            named[uid] = named[uid] or (self.store.name(uid) if self.store is not None else "")
        given = [n for n in named.values() if n]  # (a name not known yet is no name another one shares)
        if len(set(given)) < len(given):
            raise RPCError("要 @ 的人里有两个同名的，分不清，这条回复没有发出")
        verify = getattr(self.platform, "verify_at", None)
        if ids and verify is not None and all(named.values()):
            # each id a member of this chat by the name given (its name there or its own), as an /agent reply's `at`
            try:
                people = list(verify(self, chat_id, [{"id": u, "name": named[u]} for u in ids]))
            except RPCError:
                raise
            except Exception as e:
                raise RPCError("要 @ 的人对不上：%s，这条回复没有发出" % (getattr(e, "message", "") or e))
        else:
            people = toolmod._mentions(self, {"at": ids}, chat_id) if ids else []
            for uid, name in people:  # the suggestion's name is the one this id has: else it might @ someone else
                if named.get(uid) and named[uid] != name:
                    raise RPCError("要 @ 的人对不上：%s 是「%s」，不是「%s」，这条回复没有发出" % (uid, name, named[uid]))
        plain = text
        typed = (not ids and getattr(self.backend, "can_mention", False) and "@" in text and chat.get("kind") != "dm"
                 and bool(self._declared("inbox_reply_text_ats")))
        if typed:  # inbox_reply_text_ats: an "@name" only typed in the words, a real @ where one member has that name
            # (a formatted one's code and links hold no @: one written there is words, and those beside it stay real)
            people = self._typed_ats(chat_id, text, markup.no_mentions(text) if toolmod._rich(self, text) else ())
        text, spans, rich = toolmod.shaped(self, text, people)
        if typed and people and text != plain:  # one could not be where it was typed: none, the words as written
            log.info("an Inbox reply's typed @s were not all where they were written: sent as words")
            text, spans, rich = toolmod.shaped(self, plain, [])

        op_kind = "send_reply" if (reply_to or root) else "send_text"
        req_digest = write_gate.canonical_digest({
            "op": op_kind, "chat": chat_id, "reply_to": reply_to or "", "root": root or "",
            "text": text, "mentions": spans or [], "rich": bool(rich),
        })

        def send(cid: str):
            if not self.owns(epoch):  # another account signed in since it was asked: not said as that one
                raise RPCError("刚换了%s账号，这条回复没有发出" % self.platform.name)
            mid = self.send_as_user(
                chat_id, text, reply_to, root, mentions=spans or None, rich=rich,
                client_id=cid, source="inbox", gate_checked=True,
                # a topic's item is answered in that topic or not at all, behind a backend that checks it
                in_thread=bool(topic and getattr(self.backend, "strict_origin", False)),
            )
            return {"text": "已发送", "message_ref": mid}

        try:
            self.journaled_write(
                key, 0, op_kind, "inbox", send,
                chat_id=chat_id, target_id=reply_to or root or "",
                request_digest=req_digest, body_text=self.words_read_back(text, spans, rich),
                mirror_legacy_key=key, legacy_kind="inbox",
                has_user_confirmation=True,
            )
        except SendRejected as e:
            raise RPCError("没有发出去：%s" % e.message, e.code or "rejected")
        return {}

    def _typed_ats(self, chat_id: str, text: str, words=()) -> List[Tuple[str, str]]:
        """[(user id, name)] of the "@name"s typed in an Inbox reply's words (inbox_reply_text_ats) that name exactly
        one member of the group: their shown name or their own, written whole (an end, a space or a punctuation mark
        after it; the longest name there; no letter right before the @), never the user. Any other @ stays words, and so does every one when the
        list cannot be read or is not whole (a big group), or that is in one of the places that are only words: an @
        is never a guess."""
        lister = getattr(self.backend, "chat_members", None)
        if not callable(lister):
            return []
        try:
            members = list(lister(chat_id) or [])
        except BackendError as e:
            log.info("an Inbox reply's typed @s stay words: the members were not read (%s)", e.kind)
            return []
        except Exception:
            log.exception("chat_members failed (an Inbox reply's typed @s)")
            return []
        if not members or any(m.get("partial") for m in members if isinstance(m, dict)):
            return []
        me = getattr(getattr(self, "account", None), "id", "") or ""
        by_name: Dict[str, set] = {}
        for m in members:
            uid = str((m or {}).get("id") or "") if isinstance(m, dict) else ""
            for n in {str(m.get("name") or "").strip(), str(m.get("real_name") or "").strip()} if uid else ():
                if n:
                    by_name.setdefault(n, set()).add(uid)
        out: List[Tuple[str, str]] = []
        i = text.find("@")
        while i >= 0:
            if (i and text[i - 1].isalnum()) or any(a <= i < b for a, b in words):  # "a@b": an address, not an @
                i = text.find("@", i + 1)
                continue
            best = ""
            for n in by_name:
                if len(n) > len(best) and text.startswith(n, i + 1):
                    after = text[i + 1 + len(n):i + 2 + len(n)]
                    if not after or after.isspace() or unicodedata.category(after)[0] in "PSZ":
                        best = n
            uids = by_name.get(best) or set()
            if best and len(uids) == 1:
                uid = next(iter(uids))
                if uid != me and (uid, best) not in out:
                    out.append((uid, best))
            i = text.find("@", i + 1)
        return out

    # ------------------------------------------------------------------ threads

    def read_quoted_message(self, chat_id: str, message_id: str, epoch: Optional[int] = None) -> Optional[Message]:
        """Read one message for immediate use without putting an isolated old row back into history."""
        if epoch is None:
            epoch = self.account_epoch()
        if not self.platform.message_retention or self.backend is None or not self.owns(epoch):
            return None
        message = self.backend.quoted_message(chat_id, message_id)
        if message is not None and message.chat_id == chat_id and message.id == message_id:
            with self.owned(epoch) as ok:
                if ok and not self.store.seen_has("recalled:%s:%s" % (chat_id, message_id)):
                    return message
        return None

    def read_topic_cards(self, chat_id: str, root_id: str, before: float, exclude_id: str = "",
                         epoch: Optional[int] = None) -> List[Message]:
        """A thread's cards read from the service with their text, for one request's context, never put into the store
        (backend.topic_cards): only this chat's cards, none recalled, read for the account that asks (epoch); the root
        first, then the newest, TOPIC_CARDS_MOST at most, each TOPIC_CARD_TEXT_MOST and all TOPIC_CARDS_TEXT_MOST
        characters at most; oldest first. [] when they cannot be read."""
        if epoch is None:
            epoch = self.account_epoch()
        if not self.platform.message_retention or self.backend is None or not self.owns(epoch) or not root_id:
            return []
        try:
            got = self.backend.topic_cards(chat_id, root_id, before, exclude_id, TOPIC_CARDS_MOST) or []
        except BackendError as e:
            log.info("a thread's cards could not be read (%s)", e.kind)
            return []
        except Exception as e:  # the request goes on with what the store has
            log.info("a thread's cards could not be read (%s)", type(e).__name__)
            return []
        got = [m for m in got if isinstance(m, Message) and m.chat_id == chat_id and m.type == "CARD"
               and m.id != exclude_id and 0 < (m.at or 0) <= before and (m.text or "").strip()]
        with self.owned(epoch) as ok:
            if not ok:
                return []
            got = [m for m in got if not self.store.seen_has("recalled:%s:%s" % (chat_id, m.id))]
        got.sort(key=lambda m: (m.id != root_id, -m.at))
        out: List[Message] = []
        left = TOPIC_CARDS_TEXT_MOST
        for m in got[:TOPIC_CARDS_MOST]:
            size = len(m.text)
            if size <= TOPIC_CARD_TEXT_MOST and size <= left:
                out.append(m)
                left -= size
        out.sort(key=lambda m: (m.at, m.id))
        return out

    def caught_up(self) -> bool:
        """The read back that follows each link-up is done: what the store holds of a chat goes up to its newest."""
        return self._catchup_done.is_set()

    def fill_older(self, chat_id: str, before: Optional[int], want: int, epoch: Optional[int] = None) -> Optional[bool]:
        """Read older messages into the store. True at the start of history, None when the read is unavailable."""
        return self._fill_back(chat_id, before, want, epoch)[0]

    def _fill_back(self, chat_id: str, before: Optional[int], want: int, epoch: Optional[int] = None,
                   enough: Optional[Callable[[int], bool]] = None,
                   heads: bool = False) -> Tuple[Optional[bool], Optional[int]]:
        """Read the want main-stream messages before before into the store. (True at the start of history, False when
        there is more, None when nothing could be read; the position read back to.) A service that says itself whether
        more is older (history_page) is read on until want came (enough: until it says so of the position reached),
        FILL_ROUNDS pages at most: a page of it may hold fewer than asked for with much more behind it."""
        want = max(want, 1)
        reached, came, read = before, 0, False
        if epoch is None:
            epoch = self.account_epoch()
        try:
            for _ in range(FILL_ROUNDS):
                if not self.signed_in or self.link == "expired" or not self.owns(epoch):
                    break
                size = FILL_MOST if read else min(FILL_MOST, max(want, FILL_LEAST))  # (few came: more at a time)
                page = self.backend.history_page(chat_id, before_position=reached, tail=reached is None, limit=size)
                if page is None:
                    got = self.backend.history(chat_id, reached, want)
                    self.ingest(got, live=False, epoch=epoch)
                    low = min((int(m.position) for m in got if int(m.position or 0) > 0), default=None)
                    if heads and not got and want < 200:
                        want = 200  # (it looks through so many positions a read: once more, further back)
                        continue
                    if not heads or low is None or (reached is not None and low >= reached):
                        return len(got) < want, low
                    # the chat's start is told from fewer than asked for: not where a thread's replies are among them
                    if low <= 1:
                        return True, low
                    read, reached, want = True, low, max(want, FILL_LEAST)
                    if enough is not None and enough(low):
                        break
                    continue
                got = list(page.get("items") or [])
                self.ingest(got, live=False, epoch=epoch)
                if not page.get("has_older"):
                    return True, reached
                low = paging.page_floor(page, reached)
                if low is None:
                    break  # more is older, and no way to it
                read, reached = True, low
                came += sum(1 for m in got if int(m.position or 0) > 0)
                if enough(low) if enough is not None else came >= want:
                    break
        except BackendError as e:
            log.info("history for a thread page failed: %s", e.kind)
        return (False, reached) if read else (None, None)

    def read_history_page(self, chat_id: str, before: Optional[paging.Place], limit: int, epoch: Optional[int],
                          *, content_only: bool = False, heads: bool = False,
                          known_start: bool = False) -> paging.HistoryPage:
        """The limit messages before a place in the chat, from the store, and from the service first where the store has
        fewer or some were pruned. content_only: those with something to show. heads: the main stream alone, without
        any thread's reply. known_start: the store has the chat's start, the service is not asked."""
        topic = bool((self.store.get_chat(chat_id) or {}).get("topic"))
        own = lambda r: topic or not r.get("root_id")  # noqa: E731
        keep = views.has_content if content_only else None
        start = before or paging.Place()
        if start.at is None and start.position is not None and not heads:
            at = self.store.main_time(chat_id, start.position, topic)
            start = start._replace(at=paging.LATEST if at is None else at)

        def stored(low: int = 1) -> Tuple[List[dict], tuple, bool, List[dict]]:
            """The main stream down to low, newest first; the place looked through to; whether that is all of it; the
            replies without a place."""
            main, looked, all_of_it = paging.take(
                lambda at, n: self.store.main_before(chat_id, at[0], at[1], n, low=low, heads=heads),
                (start.position, start.seq), limit + 1, keep, lambda r: (r["position"], r["seq"]))
            said = [] if heads else paging.take(
                lambda at, n: self.store.placeless_before(chat_id, at[0], at[1], n),
                (start.at, start.at_seq), limit + 1, keep, lambda r: (float(r["at"] or 0), r["seq"]))[0]
            return main, looked, all_of_it, said

        def enough(low: int) -> bool:
            main, _, _, said = stored(low)
            return paging.placed(main, said, own) >= limit

        main, looked, all_of_it, replies = stored()
        at_start: Optional[bool] = False
        floor = self.store.pruned_position(chat_id) if self.platform.message_retention else None
        bound: Optional[int] = None
        ask = pruned = False
        if known_start:
            at_start = all_of_it
        elif floor is not None and floor > 0 and (len(main) < limit or main[limit - 1]["position"] <= floor):
            # history() reads backwards from an exclusive bound. Start with the newest deleted position,
            # or the caller's bound if it is already inside the pruned range.
            ask = pruned = True
            bound = floor + 1 if start.position is None else min(start.position, floor + 1)
            want = limit - sum(r["position"] > floor for r in main[:limit])
        elif all_of_it and paging.placed(main, replies, own) < limit:
            ask, bound = True, looked[0]
            want = (min(limit * 2, 200) if heads else limit) - len(main)  # (threads' replies come among them)
        if ask:
            at_start, reached = self._fill_back(chat_id, bound, want, epoch, enough, heads)
            if at_start is None and pruned:
                raise RPCError("暂时无法读取已清理的%s历史消息，请稍后再试" % self.platform.name)
            # what is older than the place read back to may be here with a gap before it: it waits for its page
            low = reached if at_start is False and reached is not None else 1
            main, looked, all_of_it, replies = stored(low)
            if all_of_it and low > 1:
                looked = (low, 0)
        if len(main) > limit or not all_of_it:
            at_start = False
        fresh = start.position is None
        if fresh:  # what comes in from here on is newer than this page
            newest = max([time.time()] + [float(r["at"] or 0) for r in replies[:1] + main])
            start = paging.Place(int(main[0]["position"]) + 1 if main else looked[0] or 1, 0, newest, paging.LATEST_SEQ)
        nothing_known = at_start is None and fresh and not main  # (replies alone, and no page before them for now)
        taken, used = paging.merge(main, replies, start, limit, at_start is True or nothing_known, own)
        plain = heads or not (replies or self.store.placeless_before(chat_id, None, 0, 1))

        def text(place: paging.Place, nxt: Optional[dict]) -> str:
            if not plain:
                return place.text()
            shared = nxt is not None and nxt["position"] == place.position
            return paging.Place(place.position, place.seq if shared else 0).text()

        befores, k = [], 0
        for r, place in taken:
            k += r["position"] > 0
            befores.append(text(place, main[k] if k < len(main) else None))
        older = ""
        if (used < len(main) or len(taken) - used < len(replies) or at_start is not True) and not nothing_known:
            end = taken[-1][1] if taken else start
            if used == len(main) and looked[0] is not None and tuple(looked) < (end.position, end.seq):
                end = end._replace(position=int(looked[0]), seq=int(looked[1]))
            if taken or (at_start is False and (fresh or end != start)):
                older = text(end, main[used] if used < len(main) else None)
        return paging.HistoryPage([r for r, _ in reversed(taken)], befores[::-1], older, at_start)

    def fill_thread(self, chat_id: str, root_id: str, epoch: Optional[int] = None) -> int:
        """Read a thread's newest messages from the service into the store (a reply no push brought): at most once
        every THREAD_FILL_AGAIN seconds a thread; how many new ones came. Kept as history: never acted on."""
        if not self.signed_in or self.link == "expired" or not chat_id or not root_id:
            return 0
        now = time.time()
        with self.lock:
            filled = self.__dict__.setdefault("_threads_filled", {})
            for k in [k for k, at in filled.items() if now - at > THREAD_FILL_AGAIN]:
                del filled[k]
            if (chat_id, root_id) in filled:
                return 0
            filled[(chat_id, root_id)] = now
        try:
            if epoch is None:
                epoch = self.account_epoch()
            got = self.backend.thread_history(chat_id, root_id, THREAD_FILL_MOST)
        except BackendError as e:
            log.info("a thread could not be read back: %s", e.kind)
            with self.lock:  # not read: the next read tries again
                self.__dict__.get("_threads_filled", {}).pop((chat_id, root_id), None)
            return 0
        if not got:
            return 0
        new = self.ingest([m for m in got if m.chat_id == chat_id], live=False, epoch=epoch, thread_history=True)
        if new:
            log.info("a thread read back: %d message(s) new here", len(new))
        return len(new)

    def fill_thread_back(self, chat_id: str, root_id: str, before: float, want: int,
                         epoch: Optional[int] = None) -> int:
        """Read a thread's older messages, said before `before`, from the service into the store: from its newest page
        back until want of them came, FILL_ROUNDS pages at most; how many new ones came. History, never acted on."""
        read = getattr(self.backend, "thread_history_page", None)
        if read is None or not self.signed_in or self.link == "expired" or not chat_id or not root_id:
            return 0
        if epoch is None:
            epoch = self.account_epoch()
        came, older, at = 0, 0, None
        try:
            for _ in range(FILL_ROUNDS):
                page = read(chat_id, root_id, before_thread_position=at, limit=100)
                items = [m for m in (page or {}).get("items") or [] if isinstance(m, Message) and m.chat_id == chat_id]
                if not items or not self.owns(epoch):
                    break
                came += len(self.ingest(items, live=False, epoch=epoch, thread_history=True))
                older += sum(1 for m in items if 0 < float(m.at or 0) < before)
                low = min((int(m.thread_position) for m in items if int(m.thread_position or 0) > 0), default=None)
                if not page.get("has_older") or low is None or (at is not None and low >= at) or older > want:
                    break
                at = low
        except BackendError as e:
            log.info("a thread's older messages could not be read: %s", e.kind)
        return came

    def chat_from_service(self, chat_id: str, epoch: Optional[int] = None) -> Optional[dict]:
        """A chat the store does not have: asked of the service (BackendError when it cannot say) and kept. epoch: the
        account generation the caller reads for (None: now); another account's sign-in since then is an RPCError
        (switched), never the next account's store read as if it were the one asked about."""
        if epoch is None:
            epoch = self.account_epoch()
        info = self.backend.chat_info(chat_id)
        with self.owned(epoch) as ok:
            if not ok:
                raise RPCError("刚换了%s账号，请重新打开这个会话" % self.platform.name)
            self.store.upsert_chat(info)
        return self.store.get_chat(chat_id)

    def _thread_of(self, thread: str) -> Tuple[str, str]:
        """(chat id, topic root) an Inbox thread names: "<chat>:<root>" is a group topic's (inbox_topics), anything
        else the whole chat's ("" root)."""
        if self.platform.inbox_topics and ":" in thread:
            chat_id, _, root = thread.partition(":")
            if chat_id and root:
                return chat_id, root
        return thread, ""

    def m_thread_page(self, params: dict) -> dict:
        thread = str(params.get("thread") or "")
        chat_id, topic = self._thread_of(thread)
        if not chat_id or self.store is None:
            raise RPCError("缺少会话")
        epoch = self.account_epoch()  # the page is of one account's store: another's sign-in meanwhile ends it
        limit = _int(params.get("limit"), 20, 1, THREAD_MOST)
        before = params.get("before") or ""
        place: Optional[paging.Place] = None
        if before and not topic:
            try:
                place = paging.parse(before)
            except ValueError:
                raise RPCError("before 不是这个连接器给出的位置")
        chat = self.store.get_chat(chat_id)
        if chat is None and self.signed_in:
            try:
                chat = self.chat_from_service(chat_id, epoch)
            except BackendError:
                chat = None
        if chat is None:
            if epoch != self.account_epoch():
                raise RPCError("刚换了%s账号，请重新打开这个会话" % self.platform.name)
            raise RPCError("本地没有这个%s会话" % self.platform.name)
        if topic:
            return self._topic_page(chat, chat_id, topic, thread, limit, str(before), epoch)
        got = self.read_history_page(chat_id, place, limit, epoch, content_only=True)
        rows = sorted(got.rows, key=lambda r: r.get("at") or 0)  # (as they are where the time is the same)
        me = self.me_name()
        messages = []
        md = self.store.markdowns(chat_id, [r["id"] for r in rows])
        self.mark_senders(rows)
        for r in rows:
            parent = self.store.message(chat_id, r["parent_id"]) if r.get("parent_id") else None
            messages.append(views.thread_message(r, me, parent, md.get(r["id"], "")))
        page = {
            "chat": {"id": chat_id, "name": views.chat_name(chat, chat_id), "kind": views.chat_kind(chat),
                     "reply": self.cid + "_send"},
            "messages": messages,
        }
        if chat.get("members"):
            page["chat"]["members"] = int(chat["members"])
        if getattr(self.backend, "has_avatars", False):
            known = self.store.avatars([chat_id]).get(chat_id)
            if known is not None and known[0]:
                page["chat"]["avatar"] = known[0]
            if known is None or known[1] < time.time() - self.timing.avatar_ttl:
                self._ask_avatars([chat_id])  # (a chat outside the Inbox's days too: in the background)
        if got.older:
            page["before"] = got.older
        if epoch != self.account_epoch():
            raise RPCError("刚换了%s账号，请重新打开这个会话" % self.platform.name)
        return page

    def _topic_page(self, chat: dict, chat_id: str, topic: str, thread: str, limit: int, before: str,
                    epoch: int) -> dict:
        """One topic's page (an Inbox item of inbox_topics): the messages kept here of that topic, its root first,
        oldest first, a page of limit at a time (before: where the page after it began). Its reply action is the send
        tool's, into the topic (the tool reads "<chat>:<root>" as that)."""
        rows = [r for r in self.store.thread_messages(chat_id, topic, TOPIC_PAGE_MOST) if views.has_content(r)]
        place = lambda r: (int(r["position"]), float(r.get("at") or 0), int(r.get("seq") or 0))  # noqa: E731
        rows.sort(key=place)
        if before:  # "t<position>:<at>:<seq>" of the oldest line of the page after this one
            try:
                p, a, q = before[1:].split(":") if before.startswith("t") else ("", "", "")
                bound = (int(p), float(a), int(q))
            except ValueError:
                raise RPCError("before 不是这个连接器给出的位置")
            rows = [r for r in rows if place(r) < bound]
        page_rows = rows[-limit:]
        me = self.me_name()
        messages = []
        md = self.store.markdowns(chat_id, [r["id"] for r in page_rows])
        self.mark_senders(page_rows)
        for r in page_rows:
            parent = self.store.message(chat_id, r["parent_id"]) if r.get("parent_id") else None
            messages.append(views.thread_message(r, me, parent, md.get(r["id"], "")))
        page = {"chat": {"id": thread, "name": views.chat_name(chat, chat_id), "kind": views.chat_kind(chat),
                         "reply": self.cid + "_send"},
                "messages": messages}
        if len(rows) > len(page_rows):
            p, a, q = place(page_rows[0])
            page["before"] = "t%d:%r:%d" % (p, a, q)
        if chat.get("members"):
            page["chat"]["members"] = int(chat["members"])
        if getattr(self.backend, "has_avatars", False):
            known = self.store.avatars([chat_id]).get(chat_id)
            if known is not None and known[0]:
                page["chat"]["avatar"] = known[0]
        if epoch != self.account_epoch():
            raise RPCError("刚换了%s账号，请重新打开这个会话" % self.platform.name)
        return page

    def _media(self, params: dict, most: int) -> dict:
        ref = str(params.get("ref") or "")
        if not ref:
            raise RPCError("缺少 ref")
        if self.backend is None or not self.signed_in:
            if self.creds == "none":
                raise RPCError("还没有登录%s" % self.platform.name, "not_signed_in")
            if self.setup_error or self.creds == "error":  # not a sign-in matter: a person looks
                raise RPCError(self.setup_error or self.creds_error or "读取保存的登录信息失败，请重启扩展")
            raise RPCError("扩展还在启动，请稍后再试", "busy")  # loading, or the adapter is on its way
        try:
            mime, data = self.backend.media(ref, most)
        except BackendError as e:
            code = MEDIA_CODES.get(e.kind, "")
            if self.link == "expired":  # the session is gone (perhaps while this was on its way): never skip a file for it
                code = "not_signed_in"
            elif e.kind == "expired" and self.link in ("idle", "connecting", "down"):
                code = "busy"  # the session is still being restored after a start or a drop: a moment
            raise RPCError(e.message, code)
        if len(data) > most:
            raise RPCError("附件超过 %d MB" % (most >> 20), "forbidden")
        return {"mime": mime or "application/octet-stream", "data": base64.b64encode(data).decode("ascii")}

    # ------------------------------------------------------------------ archive

    def m_archive_changes(self, params: dict) -> dict:
        cursor = str(params.get("cursor") or "")
        feeds = self.platform.archive_feeds
        after, checkpoints = _archive_cursor(cursor, bool(feeds))
        most_chats = _int(params.get("limit"), 100, 1, 500)
        if self.store is None:
            return {"batches": [], "next": cursor, "more": False}
        epoch = self.account_epoch()  # the rows and the mute states are one account's, or nothing goes
        if self.platform.message_retention:
            with self.owned(epoch) as ok:
                if not ok:
                    return {"batches": [], "next": cursor, "more": False}
                self.store.acknowledge_message_archive(after)
        rows = self.store.archive_rows(after, ARCHIVE_ROWS_MOST)
        batches: Dict[str, List[dict]] = {}
        scanned = after
        more = len(rows) == ARCHIVE_ROWS_MOST
        keep = getattr(self.platform, "archive_chat", None)
        ex = self._exclusions()  # chats the user keeps out of the knowledge base: passed over (the cursor goes on)
        excluded: Dict[str, bool] = {}
        kept: Dict[str, Optional[bool]] = {}
        tried: set = set()  # undecided chats this read tried to ask about (ARCHIVE_ASK_MOST)
        asked: set = set()  # of those, the ones the service was really asked about

        def rule(cid: str) -> Optional[bool]:
            if cid not in kept:
                try:
                    v = keep(cid, self.store.get_chat(cid), self.config or {})
                    kept[cid] = None if v is None else bool(v)
                except Exception:
                    log.exception("the archive rule failed: the chat is left out")
                    kept[cid] = False
            if kept[cid] is None and cid not in tried and len(tried) < ARCHIVE_ASK_MOST:
                tried.add(cid)  # undecided: ask the service about the account now, then the rule again
                if self._ask_kind(cid):
                    asked.add(cid)
                del kept[cid]
                return rule(cid)
            return kept[cid]

        for r in rows:
            if r["chat_id"] not in batches and len(batches) >= most_chats:
                more = True
                break
            if ex[0] or ex[1]:
                if r["chat_id"] not in excluded:
                    excluded[r["chat_id"]] = self._excluded(r["chat_id"], None, ex)
                if excluded[r["chat_id"]]:
                    scanned = r["seq"]
                    continue
            if not views.is_system(r) and views.has_content(r) and keep is not None:
                # the platform's rule (WeChat: no groups unless turned on, no official accounts)
                decided = rule(r["chat_id"])
                if decided is None:
                    if r["chat_id"] not in tried:
                        more = True  # not asked about in this read (its asks are used up): the next read does
                        break
                    age = time.time() - float(r.get("received") or r.get("at") or 0)
                    if r["chat_id"] not in asked and age < ARCHIVE_UNDECIDED_HOURS * 4 * 3600:
                        more = False  # could not be asked (signed out, a failed request): read again later
                        break
                    if r["chat_id"] in asked and age < ARCHIVE_UNDECIDED_HOURS * 3600:
                        more = False  # the cursor stops before it: a later read goes on from this message
                        break
                    decided = False  # asked, and long undecided: left out (an official account's must not get in)
                if not decided:
                    scanned = r["seq"]
                    continue
            scanned = r["seq"]
            if views.is_system(r) or not views.has_content(r) or r.get("blocked"):
                continue  # a message the service kept from this client (blocked) is never the knowledge base's
            batches.setdefault(r["chat_id"], []).append(r)
        me = self.me_name()
        out = []
        chats = {chat_id: self.store.get_chat(chat_id) for chat_id in batches}
        mutes, waiting, asked = self._archive_mutes([c for c, chat in chats.items() if views.chat_kind(chat) == "group"],
                                                    epoch)
        if not self.owns(epoch):  # another account signed in during the read: nothing of it goes, read again later
            return {"batches": [], "next": cursor, "more": False}
        if waiting:
            # a group whose mute state is not known yet: its messages and every later one wait for a later read
            cut = min(r["seq"] for c in waiting for r in batches[c])
            for c in list(batches):
                batches[c] = [r for r in batches[c] if r["seq"] < cut]
                if not batches[c]:
                    del batches[c]
            scanned = min(scanned, cut - 1)
            more = asked  # asked about some now: the next read goes on at once; else later (offline, say)
        for chat_id, msgs in batches.items():
            msgs.sort(key=lambda r: (r.get("at") or 0, r["position"]))
            chat = chats[chat_id]
            info = views.archive_chat(chat, chat_id)
            if chat_id in mutes:
                info["muted"] = mutes[chat_id]
            self.mark_senders(msgs)
            lines = [views.archive_message(r, me, self.platform.handle_kind) for r in msgs]
            if self.platform.archive_reactions:  # each with the reactions last read for it (nwverse/persona #35858)
                lines = archive_reactions.with_reactions(self, chat_id, lines)
            out.append({"chat": info, "messages": lines})
        next_cursor = str(scanned)
        if feeds:
            for name, read in feeds.items():
                extra, checkpoints[name], pending = read(self, checkpoints.get(name, 0), most_chats - len(out))
                out.extend(extra)
                more = more or pending
            next_cursor = "v1:" + next_cursor + "".join(":%s=%d" % entry for entry in sorted(checkpoints.items()))
        if not self.owns(epoch):  # another account signed in during the read (its feeds too): nothing goes
            return {"batches": [], "next": cursor, "more": False}
        return {"batches": out, "next": next_cursor, "more": more}

    def _archive_mutes(self, groups: List[str], epoch: int) -> Tuple[Dict[str, bool], set, bool]:
        """({group id: muted}, the groups that wait, whether the service was asked) for the archive's batches
        (Platform.archive_mutes; elsewhere, or a backend that reads no mute states: nothing). The hub keeps a muted
        group's messages only by the owner's own rules (mentions, mine) and a group with no muted at all as a normal
        one, so a group not surely "normal" goes as muted (fail closed, as larkx #1626): one whose read failed (within
        mute_retry) is muted. A state never read or older than mute_ttl is read first, ARCHIVE_MUTE_MOST in
        ARCHIVE_MUTE_SECONDS at most, the never read first; one not read now (no time left, offline) waits; without a
        backend at all (it could not be made) it goes as muted."""
        backend = self.backend
        fail_closed = bool(backend is not None and getattr(backend, "archive_mute_fail_closed", False))
        if not groups or self.store is None or not getattr(self.platform, "archive_mutes", False):
            return {}, set(), False
        if backend is not None and not getattr(backend, "has_mute", False):
            if fail_closed:
                # Fail closed: never allow unverified ordinary groups into the archive when mute cannot be read.
                return {}, set(groups), False
            return {}, set(), False
        t = self.timing
        owner = self.store.meta_get("account_id")  # (epoch: taken before the rows were read)
        known = self.store.mutes(groups, owner)
        now = time.time()

        def decided(c: str) -> bool:
            if c not in known or known[c][1] < now - t.mute_ttl:
                return False
            return known[c][0] != "unknown" or known[c][1] >= now - t.mute_retry  # (a failed read: muted for now)
        due = [c for c in groups if not decided(c)]
        due.sort(key=lambda c: (c in known, known.get(c, ("", 0.0))[1]))
        asked: set = set()
        started = time.monotonic()
        if due and backend is not None and self.signed_in and self.link == "up":
            for chat_id in due[:ARCHIVE_MUTE_MOST]:
                if self.closing.is_set() or time.monotonic() - started > ARCHIVE_MUTE_SECONDS:
                    break
                asked.add(chat_id)
                try:
                    muted = self.backend.chat_mute(chat_id)
                except BackendError as e:
                    log.info("a group's mute state was not read for the archive: %s", e.kind)
                    muted = None
                except Exception:
                    log.exception("chat_mute failed")
                    muted = None
                if muted is None and not (self.signed_in and self.link == "up"):
                    asked.discard(chat_id)  # signed out or offline meanwhile: it and the rest wait, not muted
                    break
                state = "unknown" if muted is None else ("muted" if muted else "normal")
                with self.owned(epoch) as ok:
                    if not ok:
                        break
                    self.store.set_mute(chat_id, state, owner)
                known[chat_id] = (state, now)
        if not self.owns(epoch):
            return {}, set(groups), False  # another account signed in meanwhile: every group waits
        # no backend at all (it could not be made: that lasts): fail closed rather than hold the archive for ever
        waiting = {c for c in due if c not in asked} if backend is not None else set()
        if fail_closed:
            # Strict fail-closed gate: any group whose mute state is still unknown (muted_known=False) pauses archiving.
            for c in groups:
                if known.get(c, ("unknown", 0.0))[0] not in ("normal", "muted"):
                    waiting.add(c)
        unread = set(due) - asked  # not read now: without a backend at all, muted (a stale "normal" is not trusted)
        return ({c: c in unread or known.get(c, ("unknown", 0.0))[0] != "normal" for c in groups if c not in waiting},
                waiting, bool(asked))

    # ------------------------------------------------------------------ history (the knowledge base's import and its
    # per-chat settings: Persona lists history.chats in 设置 → 知识库选择 → 添加聊天)

    def _capabilities(self) -> List[str]:
        for c in ((self.manifest.get("contributes") or {}).get("connectors") or []):
            if isinstance(c, dict) and c.get("id") == self.cid:
                return [str(x) for x in (c.get("capabilities") or [])]
        return []

    def _history_open(self, chat_id: str, chat: Optional[dict]) -> bool:
        """The archive would hand this chat over: not one the user keeps out (_excluded), and no platform rule, or the
        rule says yes (undecided is no)."""
        if self._excluded(chat_id, chat):
            return False
        keep = getattr(self.platform, "archive_chat", None)
        if keep is None:
            return True
        try:
            return keep(chat_id, chat, self.config or {}) is True
        except Exception:
            log.exception("the archive rule failed: the chat is left out of the history")
            return False

    # ------------------------------------------------------------------ privacy, read states, settle, snapshot and
    # anchors (larkx 0.5.0 and 0.6.0: nwverse/persona-extensions PR #2126 at 6e6fcc725e, PR #2129 at e28576d41a; the
    # rules follow its connector.py inbox_settle / snapshot_get / history_anchors / _is_excluded, written here anew)

    def _exclusions(self) -> Tuple[frozenset, bool]:
        """(chat ids, every direct chat) the user keeps out of the Inbox, the snapshot and the knowledge base
        (inbox_exclude_chats, at most EXCLUDE_MOST of them, and inbox_exclude_direct_chats): the manifest's
        settings; a platform without them excludes nothing."""
        ids = frozenset(list(dict.fromkeys(_id_list(self._declared("inbox_exclude_chats"))))[:EXCLUDE_MOST])
        return ids, self._declared("inbox_exclude_direct_chats") is True

    def _excluded(self, chat_id: str, chat: Optional[dict] = None, ex: Optional[tuple] = None, *,
                  unknown: bool = True) -> bool:
        """Whether the user keeps this chat out (_exclusions). With every direct chat kept out, a chat whose kind the
        store does not surely know yet (views.known_kind: never stored, or stored before its details could be read,
        which the store keeps as a nameless group) counts as kept out too (unknown), until its details say: it may be a
        direct chat, and what goes out to the hub cannot be taken back. inbox.settle passes unknown=False: an item is
        not ended on a guess."""
        ids, dms = ex if ex is not None else self._exclusions()
        if chat_id in ids:
            return True
        if not dms:
            return False
        if chat is None and self.store is not None:
            chat = self.store.get_chat(chat_id)
        kind = views.known_kind(chat, chat_id)
        return kind == "dm" or (not kind and unknown)

    def _note_feed_reads(self, chats: Iterable[Chat], epoch: Optional[int]) -> None:
        """The read positions a page of the recent-chat feed said (Chat.read_position), kept (read_states)."""
        allow_read = self._settle_remote_read_active() and bool(getattr(self.backend, "read_states", False))
        allow_done = self._settle_done_mark_active()
        if not (allow_read or allow_done) or self.store is None:
            return
        strict = bool(getattr(self.backend, "strict_origin", False))
        states: Dict[str, dict] = {}
        for c in chats:
            if getattr(c, "marked_unread", False):
                states[c.id] = {"marked_unread": True}
            elif allow_read and type(getattr(c, "read_position", None)) is int:
                if strict and not getattr(c, "remote_read_verified", False):
                    continue
                states[c.id] = {"read_position": c.read_position, "last_position": c.last_position}
        if not states:
            return
        changed: List[str] = []
        try:
            with self.owned(epoch) as ok:
                if ok:
                    changed = self.store.note_read_states(states, self.store.meta_get("account_id"))
        except Exception:
            log.exception("the read positions of the feed were not kept")
        if changed:
            self.mark_changed("inbox")

    def _note_done_states(self, states: Dict[str, Optional[float]], epoch: Optional[int]) -> None:
        """What chat_done_states said, kept beside the read positions: a chat in 完成 covers its lines up to when
        it went there (a time the service did not say: its newest line the store has)."""
        if not self._settle_done_mark_active() or self.store is None or not states:
            return
        strict = bool(getattr(self.backend, "strict_origin", False))
        notes = {}
        for cid, when in states.items():
            if when is None:
                notes[cid] = {"done_at": 0.0}
            else:
                if strict and not (isinstance(when, (int, float)) and not isinstance(when, bool) and float(when) > 0):
                    # External backends require an explicit positive completion timestamp boundary.
                    continue
                chat = self.store.get_chat(cid)
                notes[cid] = {"done_at": float(when or (chat or {}).get("last_at") or time.time())}
        if not notes:
            return
        changed: List[str] = []
        with self.owned(epoch) as ok:
            if ok:
                changed = self.store.note_read_states(notes, self.store.meta_get("account_id"))
        if changed:
            self.mark_changed("inbox")

    def _bot_chats(self, chats: Iterable[dict], epoch: Optional[int] = None) -> set:
        """inbox_bot_kind (Feishu, off by default; larkx 0.6.0): the direct chats whose other side is a program (a
        bot, an app, an AI assistant) as the service told it (People; one not known yet is asked about behind, and
        is a person till then): their Inbox items are kind "bot", for reference."""
        if self._declared("inbox_bot_kind") is not True or self.people is None or self.store is None:
            return set()
        peers: Dict[str, str] = {}
        for c in chats:
            if views.chat_kind(c) == "dm":
                peer = c.get("peer_id") or self.store.dm_peer(c["id"])
                if peer:
                    peers[c["id"]] = str(peer)
        if not peers:
            return set()
        try:
            bots = self.people.bots(set(peers.values()), epoch)
        except Exception:
            log.exception("who is a program was not read for the Inbox")
            return set()
        return {cid for cid, peer in peers.items() if peer in bots}

    def _private_dm(self, chat: dict, private: Optional[frozenset] = None) -> bool:
        """The user listed the chat (by its id or, a direct chat, by the other person) as one not handed to the Inbox's
        AI (setting inbox_private_dms; private: the setting read already): no words of it go to the hub."""
        if private is None:
            private = frozenset(_id_list(self._declared("inbox_private_dms")))
        cid = chat["id"]
        return cid in private or (bool(private) and views.chat_kind(chat) == "dm"
                                  and (chat.get("peer_id") or self.store.dm_peer(cid)) in private)

    def _settle_things(self, chat: dict, mute: str, triage: bool, read_state: Optional[dict]) -> Dict[str, dict]:
        """The chat's Inbox things now as inbox.collect makes them ({thread: thing}): _inbox_view's."""
        return self._inbox_view(chat, mute, triage, read_state)[2]

    def _inbox_view(self, chat: dict, mute: str, triage: bool,
                    read_state: Optional[dict]) -> Tuple[List[dict], bool, Dict[str, dict]]:
        """The chat's Inbox now as inbox.collect makes it: (its rows, whether a group's topics are items of their own,
        its things {thread: thing}): the same rows (inbox_rows_many, an older @ of the user brought back) through the
        same views.inbox_things, so a thing's done (and why) here is the one inbox.collect hands over."""
        store = self.store
        cid = chat["id"]
        topics = bool(self.platform.inbox_topics) and views.chat_kind(chat) == "group"
        topics_from = 0.0
        if topics:
            try:
                topics_from = float(store.meta_get("inbox_topics_at") or 0)
            except ValueError:
                pass
        hidden = self._private_dm(chat)
        own_mode = self._settle_own_reply_mode()
        can_settle = self._own_reply_settler()
        allow_read_pos = self._settle_remote_read_active()
        allow_done_mark = self._settle_done_mark_active()
        rows_by_chat = store.inbox_rows_many([cid], TOPIC_ROWS if topics else 60)
        if own_mode == "strict" and hasattr(store, "attach_message_origins"):
            store.attach_message_origins(rows_by_chat, store.meta_get("account_id"))
        rows = rows_by_chat.get(cid) or []
        things = views.inbox_things(chat, rows, topics=topics, since=float("-inf"), until=topics_from,
                                    platform=self.platform.name, tz=self.tz, me=self.me_name(), rules="",
                                    can_reply=False, mute=mute, triage=triage, private=hidden, read_state=read_state,
                                    can_settle=can_settle, allow_read_pos=allow_read_pos,
                                    allow_done_mark=allow_done_mark)
        return rows, topics, {t["thread"]: t for t in things}

    def m_inbox_settle(self, params: dict) -> dict:
        """inbox.settle: of the hub's still-open items, those already settled under the rules now, with why:
        "excluded" (the user keeps the chat out now), "gone" (left, dissolved, unreadable), "replied" (the newest line
        is the user's), "read" (read or put in 完成 in the service's own client: its read position past the newest
        line), "muted" (a muted group's item that does not @ the user, not listed for triage). The read positions of
        the chats asked about are read from the service first, when it can be asked. A mail item, or a chat this
        store does not know, is not decided here."""
        threads = params.get("threads")
        store = self.store
        if not isinstance(threads, list) or store is None:
            return {"settled": {}}
        epoch = self.account_epoch()
        owner = store.meta_get("account_id")
        ex = self._exclusions()
        parsed: List[Tuple[str, str, str]] = []
        for raw in threads:
            if not isinstance(raw, str) or not raw.strip() or raw.startswith("mail:"):
                continue
            cid, _, root = raw.partition(":")
            if cid:
                parsed.append((raw, cid, root))
        chats = {cid: store.get_chat(cid) for cid in dict.fromkeys(c for _, c, _ in parsed)}
        settled: Dict[str, str] = {}
        ask: List[str] = []
        for raw, cid, root in parsed:
            if self._excluded(cid, chats.get(cid), ex, unknown=False):
                settled[raw] = "excluded"
            elif chats.get(cid) is not None:
                ask.append(cid)
        states: Dict[str, dict] = {}
        backend = self.backend
        allow_read_pos = self._settle_remote_read_active()
        allow_done_mark = self._settle_done_mark_active()
        if ((allow_read_pos or allow_done_mark) and ask and backend is not None
                and (getattr(backend, "read_states", False) or getattr(backend, "settle_done_mark", None) is True)
                and self.signed_in and self.link == "up"):
            ask = list(dict.fromkeys(ask))[:SETTLE_ASK_MOST]
            try:
                states = {str(c): st for c, st in (backend.chat_read_states(ask) or {}).items() if isinstance(st, dict)}
            except CredentialsExpired:
                log.info("inbox.settle: the sign-in is gone, the read states kept are used")
            except BackendError as e:
                log.info("inbox.settle: the read states were not read (%s), the ones kept are used", e.kind)
            except Exception:
                log.exception("inbox.settle: reading the read states failed")
            notes: Dict[str, dict] = {}
            for c, st in states.items():
                if st.get("unreadable"):
                    continue
                if st.get("marked_unread"):
                    # Manual mark-unread atomically resets BOTH read_position and done_at in store.note_read_states.
                    notes[c] = {"marked_unread": True}
                elif allow_read_pos:
                    part = {k: st[k] for k in ("read_position", "last_position") if k in st}
                    if part:
                        notes[c] = part
            if notes:
                changed: List[str] = []
                with self.owned(epoch) as ok:
                    if not ok:
                        return {"settled": {}}
                    changed = store.note_read_states(notes, owner)
                if changed:
                    self.mark_changed("inbox")
            if allow_done_mark:
                dones = {c: (float(st.get("done_at") or 0) if st.get("done") else None) for c, st in states.items()
                         if "done" in st and not st.get("unreadable") and not st.get("marked_unread")}
                if dones:
                    self._note_done_states(dones, epoch)
        reads = store.read_states(list(chats), owner) if (allow_read_pos or allow_done_mark) else {}
        groups = [c for c, chat in chats.items() if chat is not None and views.chat_kind(chat) == "group"]
        # as inbox.collect reads them
        mutes = self._inbox_mutes(store, groups) if getattr(backend, "has_mute", False) and groups else {}
        triage = frozenset(_id_list(self._declared("inbox_triage_chats")))
        things: Dict[str, Dict[str, dict]] = {}
        for raw, cid, root in parsed:
            chat = chats.get(cid)
            if raw in settled or chat is None:
                continue
            st = states.get(cid) or {}
            if st.get("unreadable") or store.is_gone(cid):
                settled[raw] = "gone"
                continue
            if cid not in things:
                things[cid] = self._settle_things(chat, mutes.get(cid, ("", 0.0))[0], cid in triage, reads.get(cid))
            thing = things[cid].get(raw)
            if thing is None or not thing.get("done"):
                continue  # open as inbox.collect has it, or not one of its things now: not decided here
            if thing["done"] == "replied":
                settled[raw] = "replied"
            elif thing.get("why") == views.MUTED_WHY:
                settled[raw] = "muted"
            else:
                settled[raw] = "read"
        if epoch != self.account_epoch():
            return {"settled": {}}  # another account signed in meanwhile: none of it is this one's
        return {"settled": settled}

    def unread_lines(self, chat_id: str, read_state: Optional[dict]) -> List[dict]:
        """A chat's lines not read yet, oldest first: of each Inbox thing inbox.collect hands open now (_inbox_view: the
        same rows, things and done: muted, triage, topics, read in the service as there; read_state, Platform.read_states,
        the service's), the lines it is about: the others' after the user's own last one there (with an @ or a direct
        message whose body could not be read once old enough, views.unreadable, its text UNREADABLE), of the chat's
        own thing less the main-stream lines the chat's read position covers (views.read_covers). Only in the rows
        inbox.collect reads: a chat's newest 60, a group's TOPIC_ROWS when its topics are items."""
        store = self.store
        chat = store.get_chat(chat_id) or {"id": chat_id}
        mute = ""
        if views.chat_kind(chat) == "group" and getattr(self.backend, "has_mute", False):
            mute = self._inbox_mutes(store, [chat_id]).get(chat_id, ("", 0.0))[0]
        triage = chat_id in frozenset(_id_list(self._declared("inbox_triage_chats")))
        can_settle = self._own_reply_settler()
        allow_read_pos = self._settle_remote_read_active()
        allow_done_mark = self._settle_done_mark_active()
        rows, topics, things = self._inbox_view(chat, mute, triage, read_state)
        dm = views.chat_kind(chat) == "dm"
        now = time.time()
        out: List[dict] = []
        for root, part, _, _ in views.inbox_scopes(chat, rows, topics=topics, can_settle=can_settle):
            thing = things.get("%s:%s" % (chat_id, root) if root else chat_id)
            if thing is None or thing.get("done"):
                continue  # (none of it, or handed as done: replied, read there, a muted group's chatter)
            # (as views.inbox_thing takes its rows)
            shown = [r for r in part if not views.is_system(r) and (views.has_content(r) or views.unreadable(r, dm, now))]
            for r in views.unanswered_run(shown, can_settle=can_settle):
                if r.get("mine") or (not root and views.read_covers(
                        read_state, r, allow_read_pos=allow_read_pos, allow_done_mark=allow_done_mark)):
                    continue
                out.append(r if views.has_content(r) else dict(r, text=views.UNREADABLE % self.platform.name))
        return sorted(out, key=views.place)

    def m_snapshot_get(self, params: dict) -> dict:
        """snapshot.get: the chats with unread lines now, from the store alone (the hub waits 3 seconds): at_me the
        direct chats and the chats that @ the user among their unread lines (with the newest such line's first
        words), other the rest but muted groups. Unread: unread_lines (by the read position the service said,
        read_states; a chat it said nothing of yet: the others' lines after the user's own last one in each of its
        Inbox things). Excluded chats are never in it."""
        store = self.store
        if store is None:
            return {}
        epoch = self.account_epoch()
        owner = store.meta_get("account_id")
        ex = self._exclusions()
        now = time.time()
        chats = store.chats_since(now - self.timing.inbox_window, self.timing.inbox_most)
        reads = (store.read_states([c["id"] for c in chats], owner)
                 if (self._settle_remote_read_active() or self._settle_done_mark_active()) else {})
        groups = [c["id"] for c in chats if views.chat_kind(c) == "group"]
        mutes = store.mutes(groups, owner) if groups else {}
        private = frozenset(_id_list(self._declared("inbox_private_dms")))
        at_me: List[dict] = []
        other: List[dict] = []
        for chat in chats:
            if len(at_me) >= SNAPSHOT_CHATS_MOST and len(other) >= SNAPSHOT_CHATS_MOST:
                break
            cid = chat["id"]
            if self._excluded(cid, chat, ex) or store.is_gone(cid):
                continue
            unread = self.unread_lines(cid, reads.get(cid))
            if not unread:
                continue
            entry: Dict[str, Any] = {"name": views.chat_name(chat, cid), "unread": len(unread)}
            ats = [r for r in unread if r.get("at_me")]
            if views.chat_kind(chat) == "dm" or ats:
                if len(at_me) >= SNAPSHOT_CHATS_MOST:
                    continue
                text = one_line(views.text_of((ats or unread)[-1]), SNAPSHOT_PREVIEW_MOST)
                if text and not self._private_dm(chat, private):  # (inbox_private_dms: no words of it to the hub)
                    entry["preview"] = text
                at_me.append(entry)
            elif mutes.get(cid, ("", 0.0))[0] != "muted" and len(other) < SNAPSHOT_CHATS_MOST:
                other.append(entry)
        if epoch != self.account_epoch():
            return {}
        return {"chats": {"at_me": at_me, "other": other}}

    def m_history_anchors(self, params: dict) -> dict:
        """history.anchors: the user's own lines (mine) and the lines that @ the user (mention) in one chat or all,
        between since and until, so the knowledge base imports the windows around them. The service's own search
        first (all its history), the store's lines when it cannot be asked; fill "local" (history_local_anchors) pages
        the store alone, with no request, and says fill "local" on every answer. A cursor (_anchor_cursor) carries the
        phase ("mine", "mention", "local:mine", "local:mention"), where in it, and the first request's chat, since and
        until, which the pages after it keep. Only lines the store has (archive.history pages from the store alone), and
        none of an excluded chat or of a chat the archive does not hand over."""
        local = str(params.get("fill") or "") == "local"
        out: Dict[str, Any] = {"anchors": [], "more": False}
        if local:
            out["fill"] = "local"
        store = self.store
        if store is None:
            if local:
                return out
            return {"pace": {"stop": True, "reason": "扩展的本地存储没有打开（没有登录或设置有误），请先在连接器设置里处理"}}
        cursor = str(params.get("cursor") or "")
        if cursor:
            phase, sub, chat, since, until = _anchor_cursor_read(cursor)
        else:
            phase, sub = "mine", ""
            chat = str(params.get("chat") or "").strip()
            since = _rfc3339_seconds(params.get("since"))
            until = _rfc3339_seconds(params.get("until"))
        ex = self._exclusions()
        if chat and (self._excluded(chat, None, ex) or not self._history_open(chat, store.get_chat(chat))):
            return out
        limit = _int(params.get("limit"), 20, 1, ANCHORS_MOST)
        epoch = self.account_epoch()
        me_id = store.meta_get("account_id")
        me = self.me_name()
        backend = self.backend
        remote = (not local and not phase.startswith("local:") and backend is not None and self.signed_in
                  and me_id and type(backend).search_messages is not Backend.search_messages)
        kept: Dict[str, bool] = {}

        def open_chat(cid: str) -> bool:
            if cid not in kept:
                kept[cid] = not self._excluded(cid, None, ex) and self._history_open(cid, store.get_chat(cid))
            return kept[cid]

        if remote:
            try:
                res = backend.search_messages("", chat=chat, sender=me_id if phase == "mine" else "",
                                              at_user=me_id if phase == "mention" else "", since=since or 0,
                                              until=until or 0, cursor=sub, limit=limit, all_history=True)
            except CredentialsExpired:
                return {"pace": {"stop": True, "reason": "%s登录已失效，请重新扫码登录" % self.platform.name}}
            except BackendError as e:
                if e.kind == "rate_limited":
                    return {"pace": {"retry_after_ms": 30000, "reason": "%s搜索接口限流，稍后继续" % self.platform.name}}
                log.info("history.anchors: the service's search failed (%s): the store's lines instead", e.kind)
                res = None
            if res is not None:
                anchors = []
                for h in res.get("hits") or []:
                    cid, mid = str(h.get("chat") or ""), str(h.get("id") or "")
                    if not cid or not mid or (h.get("dm") and ex[1]) or not open_chat(cid):
                        continue
                    # only a line the store has, at its stored place (the search may say none for a topic's reply):
                    # archive.history pages from the store, and a line it keeps out (blocked, or nothing to hand
                    # over) is no anchor either; with a position, as the store's own anchors
                    row = store.message(cid, mid)
                    if row is None or row.get("blocked") or not views.has_content(row):
                        continue
                    pos = _int(row.get("position"), 0, 0, _SEQ_MOST)
                    if pos <= 0:
                        continue
                    msg = views.archive_message(dict(row, at=float(row.get("at") or 0)), me, self.platform.handle_kind)
                    if phase == "mine":
                        msg["mine"] = True
                    else:
                        msg["mentioned"] = True
                    anchor: Dict[str, Any] = {"chat": cid, "position": str(pos), "message": msg}
                    if msg.get("at"):
                        anchor["at"] = msg["at"]
                    anchor["mine" if phase == "mine" else "mention"] = True
                    anchors.append(anchor)
                page: Dict[str, Any] = {"anchors": anchors}
                if res.get("more") and res.get("next"):
                    page.update(more=True, next=_anchor_cursor(phase, str(res["next"]), chat, since, until))
                elif phase == "mine":
                    page.update(more=True, next=_anchor_cursor("mention", "", chat, since, until))
                else:
                    page["more"] = False
                if epoch != self.account_epoch():
                    return {"pace": {"retry_after_ms": 2000}}
                return page
        # the store's lines: from where a local cursor left off, else (the search could not be asked) from the start
        # of the phase the search was in
        phase, offset = (phase[len("local:"):], int(sub or 0)) if phase.startswith("local:") else (phase, 0)
        rows = store.anchor_rows(mine=phase == "mine", chat=chat, since=since or 0, until=until or 0, offset=offset,
                                 limit=limit + 1)
        more = len(rows) > limit
        anchors = []
        for r in rows[:limit]:
            if not open_chat(r["chat_id"]) or r.get("blocked") or not views.has_content(r):
                continue
            r = dict(r, at=float(r.get("_when") or r.get("at") or 0))
            msg = views.archive_message(r, me, self.platform.handle_kind)
            anchor = {"chat": r["chat_id"], "position": str(r["position"]), "at": msg["at"], "message": msg}
            anchor["mine" if phase == "mine" else "mention"] = True
            anchors.append(anchor)
        out["anchors"] = anchors
        if more:
            out.update(more=True, next=_anchor_cursor("local:" + phase, str(offset + limit), chat, since, until))
        elif phase == "mine":
            out.update(more=True, next=_anchor_cursor("local:mention", "0", chat, since, until))
        else:
            out["more"] = False
        if epoch != self.account_epoch():
            return {"pace": {"retry_after_ms": 2000}} if not local else dict(out, anchors=[], more=False)
        return out

    def m_history_chats(self, params: dict) -> dict:
        if self.store is None:
            raise RPCError("扩展的本地存储没有打开，列不出会话：%s" % (self.setup_error or "请看扩展日志"))
        counts = self.store.message_counts()
        out = []
        for chat in self.store.chats_recent(HISTORY_CHATS_MOST):  # the newest first, without the chats gone
            cid = chat.get("id") or ""
            if not cid or not self._history_open(cid, chat):
                continue
            item: Dict[str, Any] = {"id": cid, "name": views.chat_name(chat, cid), "kind": views.chat_kind(chat)}
            if chat.get("muted"):
                item["muted"] = True
            if counts.get(cid):
                item["estimate"] = counts[cid]
            out.append(item)
        return {"chats": out}

    def _history_take(self, chat_id: str, want: int, older_than=None, newer_than=None, inclusive=False) -> List[dict]:
        """Up to want lines archive.changes would hand over (views.has_content decides, as there), oldest first: the
        store picks by a slightly wider rule (other Unicode blanks), so a line it let through is passed over here.
        The store is read HISTORY_STEP lines at a time at least, so a long run of such lines costs few queries."""
        got: List[dict] = []  # newer_than: oldest first; else newest first (turned round at the end)
        while len(got) < want:
            step = max(want - len(got), HISTORY_STEP)
            rows = self.store.history_rows(chat_id, older_than=older_than, newer_than=newer_than, inclusive=inclusive,
                                           limit=step)
            inclusive = False  # only the first read includes the bound itself
            for r in (rows if newer_than is not None else reversed(rows)):
                if newer_than is not None:
                    newer_than = r["_key"]
                else:
                    older_than = r["_key"]
                if views.has_content(r) and not r.get("blocked"):  # as archive.changes
                    got.append(r)
                    if len(got) >= want:
                        break
            if len(rows) < step:
                break
        return got if newer_than is not None else got[::-1]

    def _position_bound(self, chat_id: str, raw: str, mark: str) -> tuple:
        """A message's own position (SourceMessage.position) as a (when, seq) bound: before it is older than its oldest
        line, after it newer than its newest, around it up to its newest (lines can share a Feishu position)."""
        try:
            p = int(raw)
        except ValueError:
            raise RPCError("位置不是这个连接器给出的：%s" % raw[:40])
        if not (-_SEQ_MOST - 1 <= p <= _SEQ_MOST):
            raise RPCError("位置超出范围：%s" % raw[:40])
        rows = self.store.position_rows(chat_id, p)
        # the lines a page can hold decide (a blank or system line sharing the position must not move the bound past
        # a line between them); a position holding none of those still names a place
        shown = [r for r in rows if not views.is_system(r) and views.has_content(r) and not r.get("blocked")] or rows
        if not shown:
            if self.platform.message_retention:
                key = self.store.position_after_prune(chat_id, p)
                if key is not None:
                    return key
            raise RPCError("这个会话里没有位置 %s 的消息" % raw[:40])
        return shown[0]["_key"] if mark == "before" else shown[-1]["_key"]

    def m_archive_history(self, params: dict) -> dict:
        """One page of a chat's stored messages, the lines archive.changes hands over only, walked by when they were
        said (a Feishu topic reply can share its group's position, and Persona's import stops at the first line past
        its cutoff, so the order must be time's). Cursors are "when:seq"; around reads the line at the cursor and
        older ones, then newer ones."""
        chat_id = str(params.get("chat") or "")
        if not chat_id:
            raise RPCError("archive.history 没有 chat")
        marks = {k: str(params[k]) for k in ("before", "after", "around") if params.get(k) not in (None, "")}
        if len(marks) > 1:
            raise RPCError("before、after、around 最多给一个")
        want = _int(params.get("limit"), HISTORY_PAGE, 1, HISTORY_MOST)
        mark, key = "", None
        if marks:
            (mark, raw), = marks.items()
            key = _history_key(raw) if ":" in raw else None  # a bare position is looked up below
        if self.store is None:
            return {"pace": {"stop": True, "reason": "扩展的本地存储没有打开（没有登录或设置有误），请先在连接器设置里处理"}}
        epoch = self._account_epoch
        me = self.me_name()
        chat = self.store.get_chat(chat_id)
        if chat is None or self.store.is_gone(chat_id) or not self._history_open(chat_id, chat):
            if epoch != self._account_epoch:
                return {"pace": {"retry_after_ms": 2000}}  # another account signing in: not a verdict on the chat
            return {"unreadable": True}  # never seen here, left, or kept out of the archive: skip it for good
        if mark and key is None:
            key = self._position_bound(chat_id, raw, mark)
        back: List[dict] = []
        fwd: List[dict] = []
        if mark == "after":
            fwd = self._history_take(chat_id, want, newer_than=key)
        elif mark == "around":
            back = self._history_take(chat_id, (want + 1) // 2, older_than=key, inclusive=True)
            fwd = self._history_take(chat_id, want - len(back), newer_than=key) if want > len(back) else []
        else:
            back = self._history_take(chat_id, want, older_than=key)
        rows = back + fwd  # oldest first
        page: Dict[str, Any] = {}
        if rows:
            low, high = rows[0]["_key"], rows[-1]["_key"]
            if self._history_take(chat_id, 1, older_than=low):
                page["more"] = True
                page["older"] = _cursor(low)
            if self._history_take(chat_id, 1, newer_than=high):
                page["newer"] = _cursor(high)
            shown = [dict(r, at=r["_key"][0]) for r in rows]
            self.mark_senders(shown)
            page["messages"] = [views.archive_message(r, me, self.platform.handle_kind) for r in shown]
        if epoch != self._account_epoch:
            return {"pace": {"retry_after_ms": 2000}}  # another account signed in meanwhile: read this place again
        return page


_SEQ_MOST = (1 << 63) - 1  # SQLite's integers


# 飞书从此版本开始使用 v1: 组合游标，手动回滚后旧程序会拒绝这个游标，须在 Persona 删除此连接器的知识库内容后重新归档。
# 自动回滚只在新版未能启动时发生，此时尚未发出组合游标。
def _archive_cursor(raw: str, compound: bool) -> tuple:
    def seq(value):
        if not (len(value) <= 19 and value.isascii() and value.isdigit()) or int(value) > _SEQ_MOST:
            raise RPCError("cursor 不是这个连接器给出的")
        return int(value)

    if not compound or not raw.startswith("v1:"):
        return seq(raw) if raw else 0, {}
    _, first, *feeds = raw.split(":")
    checkpoints = {}
    for feed in feeds:
        key, _, value = feed.partition("=")
        if not (key.isascii() and key.isidentifier()) or key in checkpoints:
            raise RPCError("cursor 不是这个连接器给出的")
        checkpoints[key] = seq(value)
    return seq(first), checkpoints


def _cursor(key: tuple) -> str:
    return "%r:%d" % (float(key[0]), int(key[1]))  # repr: the time reads back exactly


_ANCHOR_PHASES = ("mine", "mention", "local:mine", "local:mention")


def _anchor_cursor(phase: str, sub: str, chat: str, since: Optional[float], until: Optional[float]) -> str:
    """history.anchors' next: "a1." and the phase, where in it (the search's cursor, or the store's offset), and the
    first request's chat, since and until, so the pages after it stay in that scope."""
    state = [phase, sub, chat, since or 0, until or 0]
    raw = json.dumps(state, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "a1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _anchor_cursor_read(cursor: str) -> Tuple[str, str, str, Optional[float], Optional[float]]:
    """(phase, sub, chat, since, until) of a cursor _anchor_cursor made; RPCError for any other."""
    state = None
    if cursor.startswith("a1.") and len(cursor) <= 8192:
        body = cursor[3:]
        try:
            state = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            state = None
    if (isinstance(state, list) and len(state) == 5 and state[0] in _ANCHOR_PHASES
            and all(isinstance(v, str) for v in state[1:3])
            and all(type(v) in (int, float) and v >= 0 for v in state[3:])
            and (not state[0].startswith("local:") or state[1].isdigit())):
        return state[0], state[1], state[2], float(state[3]) or None, float(state[4]) or None
    raise RPCError("cursor 不是这个连接器给出的")


def _rfc3339_seconds(v: Any) -> Optional[float]:
    """An RFC 3339 time the hub sent (history.anchors' since / until) as Unix seconds; None when absent or unreadable."""
    if not isinstance(v, str) or not v.strip():
        return None
    import datetime
    raw = v.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        at = datetime.datetime.fromisoformat(raw)
    except ValueError:
        m = re.fullmatch(r"(.*T\d\d:\d\d:\d\d)\.(\d+)([+-]\d\d:\d\d)", raw)  # (3.9's fromisoformat: 3 or 6 digits)
        if not m:
            return None
        try:
            at = datetime.datetime.fromisoformat("%s.%s%s" % (m.group(1), (m.group(2) + "000000")[:6], m.group(3)))
        except ValueError:
            return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=datetime.timezone.utc)
    return at.timestamp()


def _history_key(raw: str) -> tuple:
    """A cursor this connector answered ("when:seq") as a (when, seq) bound."""
    try:
        a, b = raw.split(":", 1)
        when, seq = float(a), int(b)
    except ValueError:
        raise RPCError("位置不是这个连接器给出的：%s" % raw[:40])
    if when != when or when in (float("inf"), float("-inf")) or not (-_SEQ_MOST - 1 <= seq <= _SEQ_MOST):
        raise RPCError("位置超出范围：%s" % raw[:40])
    return when, seq


TOPIC_ROWS = 300  # a group's newest lines an Inbox read looks at when its topics are items of their own
TOPIC_PAGE_MOST = 20000  # a topic's lines its page reads at most (all a store keeps of one, in practice)


def _id_list(v: Any) -> List[str]:
    """A setting that lists chat or user ids (an array; a string of them split at commas, spaces or lines)."""
    if isinstance(v, str):
        v = v.replace("，", ",").replace(",", " ").split()
    if not isinstance(v, (list, tuple)):
        return []
    return [str(x).strip() for x in v if isinstance(x, (str, int)) and not isinstance(x, bool) and str(x).strip()]


def _int(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    if n <= 0 and lo > 0:
        return default
    return max(lo, min(hi, n))

"""The extension's places in the Persona apps (docs/extensions/extensions.md "Declarative UI", "UI slots"): a page in
the main navigation with the chats that need the user, and a card on Overview. A platform adds its own (the Feishu
calendar) through Platform.ui_pages. Everything here reads the local store only: drawing never waits on the service.

ui.render {contribution, state, size, tz, …} → View; ui.action {…, action, values} → {view?, toast?, open_url?}.
The page's badge (ui.badge) is how many chats need the user; it is sent again whenever the inbox changes.
"""

from __future__ import annotations

import contextlib
import math
import sys
from collections import OrderedDict, deque
import datetime as _dt
import hashlib
import json
import logging
import secrets
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from . import views
from .agent import BOT_THREAD_MOST
from .hub import HubError, session_busy
from .textutil import one_line
from .wire import RPCError


def account_epoch(app) -> Optional[int]:
    """The connector's account generation when a page action begins (a stand-in app may have none)."""
    get = getattr(app, "account_epoch", None)
    return get() if get is not None else None


def owned(app, epoch: Optional[int]):
    """The connector's owned(epoch) (a write for the account the action began for), or always yes for a stand-in."""
    fn = getattr(app, "owned", None)
    return fn(epoch) if fn is not None else contextlib.nullcontext(True)

log = logging.getLogger("openmate.ui")

CHATS_PAGE = "chats"
CHATS_CARD = "chats-today"
NEEDS_MOST = 30
GROUPS_MOST = 10
DONE_MOST = 30  # 已标记处理完 rows on the chats page (a page holds 300 items at most)
AUTOREPLY_MOST = 50  # groups offered for 自动代答 beside the marked ones: those the user wrote in last first
SEARCH_MOST = 50  # 找群: at most this many matches shown
GROUPS_ALL = 10000  # every group the backend can list (Backend.group_candidates), for 找群
SPOKE_MOST = 500  # groups the user wrote in, looked at
ADOPT_MOST = 5000  # a switched group is looked up this far (it may have moved down the list since the page drew)
SLOW_RENDER = 0.3
THREAD_LINES = 30
REFRESH = 60


class Page:
    """One contribution: render(params) → View; action(params) → {view?, toast?, open_url?}."""

    def render(self, params: dict) -> dict:
        raise NotImplementedError

    def action(self, params: dict) -> dict:
        return {}


def stat(label: str, value, detail: str = "", tone: str = "") -> dict:
    out = {"label": label, "value": str(value)}
    if detail:
        out["detail"] = detail
    if tone:
        out["tone"] = tone
    return out


def row(title: str, subtitle: str = "", value: str = "", action: str = "", key: str = "", badge: Optional[dict] = None,
        icon: str = "", icon_color: str = "", actions: Optional[List[dict]] = None) -> dict:
    out: Dict[str, Any] = {"type": "row", "title": one_line(title or "（无标题）", 120)}
    if icon:
        out["icon"] = icon
        if icon_color:
            out["icon_color"] = icon_color  # UI version 6
    if subtitle:
        out["subtitle"] = one_line(subtitle, 200)
    if value:
        out["value"] = value
    if badge:
        out["badge"] = badge
    if action:
        out["action"] = {"id": action}
    if key:
        out["key"] = key
    if actions:
        out["actions"] = actions  # UI version 6: the row's menu (right click, …, long press) and its swipe
    return out


def done_action(key: str, version: Optional[str] = None) -> dict:
    """A row's 处理完: hides it until it changes (a new message, an update). With version, what the page showed:
    a newer one arrived since is not hidden by it."""
    return {"title": "处理完", "icon": "check", "swipe": True, "action": {"id": done_id(key, version)}}


def done_id(key: str, version: Optional[str] = None) -> str:
    """done:<key> (any version), or done2:<key>:<version> (the one the page showed), both parts quoted."""
    if version is None:
        return "done:" + key
    return "done2:%s:%s" % (urllib.parse.quote(key, safe=""), urllib.parse.quote(str(version), safe=""))


def parse_done(aid: str) -> Optional[Tuple[str, Optional[str]]]:
    """(the key, the version the page showed or None) of a 处理完 action; None for another action."""
    if aid.startswith("done2:"):
        key, _, v = aid[6:].partition(":")
        return urllib.parse.unquote(key), urllib.parse.unquote(v)
    if aid.startswith("done:"):
        return aid[5:], None  # a page from before versions: the key as it is
    return None


FAILED_KEEP = 60.0  # a failed first read is said for this long before a draw tries again
WARM_IDLE = 1800.0  # a warm loop reads only while a draw (or a tool) asked within this long


class NotYet(Exception):
    """A first read is still on its way: the page shows that, and draws again soon."""


def tile(title: str, value: str = "", subtitle: str = "", icon: str = "", color: str = "", key: str = "",
         badge: Optional[dict] = None, action: str = "") -> dict:
    """A tile of a grid (UI version 6): an icon in its color, a title, a line, a value."""
    out: Dict[str, Any] = {"title": one_line(title, 40)}
    if value:
        out["value"] = one_line(value, 40)
    if subtitle:
        out["subtitle"] = one_line(subtitle, 80)
    if icon:
        out["icon"] = icon
    if color:
        out["color"] = color
    if key:
        out["key"] = key
    if badge:
        out["badge"] = badge
    if action:
        out["action"] = {"id": action}
    return out


def empty(title: str, detail: str = "", version: int = 3) -> dict:
    if version >= 3:
        out = {"type": "empty", "title": title}
        if detail:
            out["detail"] = detail
        return out
    return {"type": "text", "text": title + ("：" + detail if detail else ""), "style": "secondary"}


def when(ts: float, tz, now: Optional[float] = None) -> str:
    """"14:35" today, "昨天 14:35", else "11-15"."""
    if not ts:
        return ""
    now = now or time.time()
    d = _dt.datetime.fromtimestamp(ts, tz)
    today = _dt.datetime.fromtimestamp(now, tz).date()
    if d.date() == today:
        return d.strftime("%H:%M")
    if d.date() == today - _dt.timedelta(days=1):
        return "昨天 " + d.strftime("%H:%M")
    return d.strftime("%m-%d")


def state_of(params: dict) -> dict:
    """The page's state as the app sends it back: a string (JSON) the extension wrote; {} when none or unreadable."""
    raw = params.get("state")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except ValueError:
            return {}
    return {}


def state_text(state: dict) -> str:
    return json.dumps(state, ensure_ascii=False, separators=(",", ":")) if state else ""


def day_start(tz, now: Optional[float] = None) -> float:
    d = _dt.datetime.fromtimestamp(now or time.time(), tz)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


FAST_REFRESH = 5
FIRST_WAIT = 12.0


def snapshot_source(*parts: str) -> str:
    """Distinguish configured sources on disk without storing the settings in the cache."""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def snapshot_minutes(age: float) -> str:
    return "%d 分钟前" % int(max(0.0, age) // 60)


def snapshot_notice(view: dict, *sources) -> dict:
    """Add a caption to an existing section, and poll sooner while it is loading or stale."""
    notes = []
    for label, fresh in sources:
        age = fresh.stale_age()
        if age is not None:
            notes.append((label + " " if label else "") + snapshot_minutes(age) + "的数据，正在更新")
        elif fresh.age() is not None:
            continue
        view["refresh_after"] = min(view.get("refresh_after", FAST_REFRESH), FAST_REFRESH)
    if notes:
        view["sections"][0]["items"].append({"type": "text", "style": "caption", "text": " · ".join(notes)})
    return view


class Fresh:
    """One read model per key. Draws can ask without waiting; a cold consumer can wait up to a fixed budget.

    The store epoch scopes both the memory and disk copies. An in-flight read can only publish for the key and
    epoch it began with. Holding the snapshot lock never involves I/O or waiting on a worker.
    """

    def __init__(self, read: Callable[[], Any], ahead: float, stale: float, clock: Callable[[], float] = time.time,
                 key: Optional[Callable[[], Any]] = None, spawn: Optional[Callable[[Callable[[], None]], None]] = None,
                 name: str = "", persist=None, encode=None, decode=None):
        self.read, self.ahead, self.stale, self.clock = read, ahead, stale, clock
        self.key = key or (lambda: None)
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, name="openmate-fresh", daemon=True).start())
        self.name = name
        self._store, self._disk_key = persist or (None, "")
        self._encode = encode or (lambda v: v)
        self._mu = threading.Lock()
        self._reading = threading.Lock()  # one read at a time, also used by observers that need a fresh outcome
        self._kept: Optional[Tuple[float, Any, Any]] = None
        self._restored = False
        self._pending: Dict[Any, threading.Event] = {}
        self._failed: Optional[Tuple[Any, float, Exception]] = None
        self._generation = 0
        self._warming = False
        self._looked: Optional[float] = None
        self.on_ready: Optional[Callable[[], None]] = None
        if self._store is not None:
            k = self._key()
            try:
                saved = self._store.snapshot(self._disk_key)
                if saved is not None and saved[1]["key"] == self._disk_scope(k):
                    v = saved[1]["value"]
                    self._kept = (saved[0], k, decode(v) if decode is not None else v)
                    self._restored = True
            except (AttributeError, KeyError, TypeError, ValueError):
                log.debug("%s: saved snapshot could not be decoded", self.name)

    def _key(self):
        scope = self._store.snapshot_scope if self._store is not None else None
        return scope, self._generation, self.key()

    @staticmethod
    def _disk_scope(k) -> str:
        return json.dumps(k[2], separators=(",", ":"), sort_keys=True)

    def _usable(self, k, within: float) -> bool:
        kept = self._snapshot(k)
        return kept is not None and not self._restored and self.clock() - kept[0] < within

    def _snapshot(self, k):
        kept = self._kept
        return kept if kept is not None and kept[1] == k else None

    def peek(self) -> Any:
        kept = self._snapshot(self._key())
        return kept[2] if kept is not None else None

    def age(self) -> Optional[float]:
        kept = self._snapshot(self._key())
        return max(0.0, self.clock() - kept[0]) if kept is not None else None

    def stale_age(self) -> Optional[float]:
        age = self.age()
        return age if age is not None and (self._restored or age >= self.stale) else None

    def invalidate(self) -> None:
        """Forget the copy and refuse a read already on its way (an action changed its remote data)."""
        with self._mu:
            self._generation += 1
            self._kept = self._failed = None
        if self._store is not None:
            self._store.drop_snapshot(self._disk_key)

    def get(self, wait: Optional[float] = None) -> Any:
        self._looked = self.clock()
        return self._get(FIRST_WAIT if wait is None else wait)

    def _get(self, wait: float, inline: bool = False) -> Any:
        k = self._key()
        with self._mu:
            kept = self._snapshot(k)
            if self._usable(k, self.ahead) and k == self._key():
                return kept[2]
            failed = self._failed
            if failed is not None and failed[0] == k and self.clock() - failed[1] < FAILED_KEEP:
                if kept is not None:
                    return kept[2]
                raise failed[2].with_traceback(None)
            done = self._pending.get(k)
            start = done is None
            if start:
                done = self._pending[k] = threading.Event()
        if start:
            if inline:
                self._run(k, done)
            else:
                self.spawn(lambda: self._run(k, done))
        if kept is not None and k == self._key():
            return kept[2]
        done.wait(max(0.0, wait))
        with self._mu:
            if k == self._key():
                kept = self._snapshot(k)
                if kept is not None:
                    return kept[2]
                failed = self._failed
                if failed is not None and failed[0] == k:
                    raise failed[2].with_traceback(None)
        raise NotYet(self.name)

    def _run(self, k, done) -> None:
        try:
            with self._reading:
                if k != self._key() or self._usable(k, self.ahead):
                    return
                value = self.read()
                self._keep(k, value, done)
        except Exception as e:
            with self._mu:
                if k == self._key():
                    self._failed = (k, self.clock(), e.with_traceback(None))
            log.debug("%s: read failed (%s)", self.name, type(e).__name__)
        finally:
            with self._mu:
                self._pending.pop(k, None)
            done.set()

    def _keep(self, k, value, done: Optional[threading.Event] = None) -> None:
        at = self.clock()
        with self._mu:
            if k != self._key():
                return
            self._kept = (at, k, value)
            self._restored = False
            self._failed = None
        if done is not None:
            done.set()
        # Invalidation and persistence may have to wait on other threads. The memory copy is visible already.
        if self.on_ready is not None and self._looked is not None:
            try:
                self.on_ready()
            except Exception:
                pass
        if self._store is not None:
            try:
                self._store.save_snapshot(self._disk_key, at, {"key": self._disk_scope(k), "value": self._encode(value)},
                                          k[0], lambda: k == self._key())
            except Exception as e:
                log.debug("%s: snapshot could not be saved (%s)", self.name, type(e).__name__)

    def warm(self, every: float = 0.0, stop: Optional[threading.Event] = None) -> None:
        """Warm once on startup, and periodically while a view or tool is looking."""
        with self._mu:
            if every and self._warming:
                return
            if every:
                self._warming = True

        def run():
            first = True
            try:
                while stop is None or not stop.is_set():
                    if first or self._looked is not None and self.clock() - self._looked < WARM_IDLE:
                        try:
                            self._get(0, inline=True)
                        except Exception:
                            pass  # _run records the failure and throttles retries
                    first = False
                    if not every:
                        break
                    if stop is not None:
                        if stop.wait(every):
                            break
                    else:
                        time.sleep(every)
            finally:
                if every:
                    with self._mu:
                        self._warming = False

        self.spawn(run)


NEEDS_HOURS = 24  # an @me or a direct message older than this no longer needs the user (setting needs_hours)
NEEDS_CACHE_CHATS = 600
TALK_GAP = 3600.0  # the other side answered within this of my last message: the talk goes on, it is not a request
DONE_SLACK = 60.0  # a service's done mark this much older than a need's latest line still covers it (clock, rounding)
REOPENED = "reopened:"  # a 处理完 mark's version brought back (恢复): the service's done mark leaves that one alone
CLOSER_MOST = 3  # at most this many messages back from them, none asking anything: the talk is over
ASKING = ("?", "？", "吗", "么", "呢", "嘛", "能不能", "可不可以", "可以不", "帮忙", "帮我", "麻烦", "请你", "请帮",
          "看下", "看一下", "看看", "确认", "给点", "审批", "approval")


def asks_something(row: dict) -> bool:
    """A message that asks the user something or for something (a question, a request, an approval link)."""
    text = views.text_of(row)
    return bool(row.get("at_me")) or any(w in text for w in ASKING)


def talk_closed(rows: List[dict]) -> bool:
    """A direct chat where the user spoke last and the other side only answered (a few lines, soon after, asking
    nothing): "27层" after "几楼呀" needs no answer."""
    msgs = [r for r in rows if not views.is_system(r) and views.has_content(r)]
    return _talk_closed(msgs, views.unanswered_run(msgs))


def _never_settle(_row: dict) -> bool:
    return False


def _talk_closed(msgs: List[dict], run: List[dict], *,
                 can_settle: Optional[Callable[[dict], bool]] = None) -> bool:
    if not run or len(run) == len(msgs) or len(run) > CLOSER_MOST:
        return False
    if can_settle is None:
        mine = msgs[len(msgs) - len(run) - 1]
    else:
        first_idx = msgs.index(run[0])
        mine = None
        for idx in range(first_idx - 1, -1, -1):
            if msgs[idx].get("mine") and can_settle(msgs[idx]):
                mine = msgs[idx]
                break
        if mine is None:
            return False
    # each line of theirs soon after the one before (mine first): a gap of hours starts a new thing, even after a
    # short answer then; a line with no time (0) says nothing either way
    prev = mine.get("at") or 0
    for r in run:
        at = r.get("at") or 0
        if at and prev and at - prev > TALK_GAP:
            return False
        prev = at or prev
    return not any(asks_something(r) for r in run)


class _NeedsMessages(NamedTuple):
    last: dict
    latest_at: float
    closed: bool
    mentioned: bool
    mentions: List[dict]
    senders: set

    @classmethod
    def from_rows(cls, rows: List[dict], *,
                  can_settle: Optional[Callable[[dict], bool]] = None) -> Optional[_NeedsMessages]:
        messages = [r for r in rows if not views.is_system(r) and views.has_content(r)]
        run = views.unanswered_run(messages, can_settle=can_settle)
        if not run:
            return None
        return cls(run[-1], max(r.get("at") or 0 for r in rows), _talk_closed(messages, run, can_settle=can_settle),
                   any(r["at_me"] for r in run), [r for r in rows if r.get("at_me") and not r.get("mine")],
                   {r.get("sender_id") for r in rows if not r.get("mine")})


class _NeedsMessagesCache:
    """Share the message-derived parts of needs(), including the older @me, as read-only data across draws."""

    def __init__(self):
        self._lock = threading.Lock()
        self._scope = None
        self._entries: OrderedDict[str, Tuple[int, int, Optional[_NeedsMessages]]] = OrderedDict()

    def read(self, store, chat_ids: Iterable[str], limit: int = 60, *,
             own_reply_mode: str = "legacy", account_id: str = "") -> Dict[str, Optional[_NeedsMessages]]:
        out, missing = {}, {}
        with self._lock:
            generation, versions = store.chat_versions(chat_ids)
            scope = (store, generation, own_reply_mode, account_id)
            if scope != self._scope:
                self._entries.clear()
                self._scope = scope
            for cid, version in versions.items():
                hit = self._entries.get(cid)
                if hit is not None and hit[:2] == (version, limit):
                    self._entries.move_to_end(cid)
                    out[cid] = hit[2]
                else:
                    missing[cid] = version
        if not missing:
            return out

        raw = store.inbox_rows_many(missing, limit)
        if own_reply_mode == "strict":
            if hasattr(store, "attach_message_origins"):
                store.attach_message_origins(raw, account_id)
            can_settle: Optional[Callable[[dict], bool]] = views.strict_own_reply_settles
        elif own_reply_mode == "disabled":
            can_settle = _never_settle
        else:
            can_settle = None
        loaded = {cid: _NeedsMessages.from_rows(rows, can_settle=can_settle) for cid, rows in raw.items()}
        with self._lock:
            current, versions = store.chat_versions(missing)
            if scope == self._scope and generation == current:
                for cid, summary in loaded.items():
                    if missing[cid] == versions[cid]:  # a newer commit may have landed during the read
                        self._entries[cid] = (versions[cid], limit, summary)
                        self._entries.move_to_end(cid)
                while len(self._entries) > NEEDS_CACHE_CHATS:
                    self._entries.popitem(last=False)
        out.update(loaded)
        return out


class ChatsToday:
    """What needs the user in the chats, from the store: unanswered direct chats and @me, today's traffic."""

    def __init__(self, app):
        self.app = app
        self._cache = vars(app).setdefault("_chats_today_cache", {})
        self._last = threading.local()  # counts and marks for this draw, including a filtered action's read

    @property
    def bots(self) -> int:
        return getattr(self._last, "bots", 0)

    @property
    def done(self) -> List[dict]:
        return getattr(self._last, "done", [])

    @property
    def expired(self) -> int:
        return getattr(self._last, "expired", 0)

    @property
    def closed(self) -> int:
        return getattr(self._last, "closed", 0)

    def needs_hours(self) -> int:
        try:
            n = int((getattr(self.app, "config", None) or {}).get("needs_hours") or NEEDS_HOURS)
        except (TypeError, ValueError):
            n = NEEDS_HOURS
        return max(1, min(168, n))

    def needs(self, only: Optional[set] = None) -> List[dict]:
        """Direct chats and @me the user has not answered (the inbox's rule), newest first. A bot's (People) are
        notices: left out, and counted in self.bots. The ones marked 处理完 and still the same are left out too, in
        self.done. With only, just those chats are looked at (the counts then cover only them)."""
        app = self.app
        store = app.store
        self._last.bots, self._last.done, self._last.expired, self._last.closed = 0, [], 0, 0
        if store is None:
            return []
        epoch, scope, changes = account_epoch(app), store.snapshot_scope, store.changes
        now, hours, me = time.time(), self.needs_hours(), app.me_name()
        own_mode = app._settle_own_reply_mode() if hasattr(app, "_settle_own_reply_mode") else "legacy"
        owner = str(store.meta_get("account_id") or "") if own_mode == "strict" else ""
        key = (store, changes, scope, epoch, me, hours, app.timing.inbox_window, app.timing.inbox_most,
               own_mode, owner)
        cached = self._cache.get("needs") if only is None else None
        people = getattr(app, "people", None)
        if cached is not None and cached[0] == key and cached[1] <= now <= cached[2]:
            needs, done, bot_count, expired, closed, unknown = cached[3]
        else:
            until, result = self._read_needs(now, hours, me, only, own_mode, owner)
            needs, done, bot_count, expired, closed, unknown = result
            if only is None and changes == store.changes:
                self._cache["needs"] = (key, now, until, result)
        if scope != store.snapshot_scope or epoch != account_epoch(app):
            return []
        if people is not None and unknown:
            people.ask_unknown(unknown, epoch)
        self._last.bots, self._last.done = bot_count, list(done)
        self._last.expired, self._last.closed = expired, closed
        return list(needs)

    def _read_needs(self, now, hours, me, only, own_mode="legacy", owner=""):
        app = self.app
        out = []
        closed = bot_count = 0
        horizon = hours * 3600.0
        window = max(app.timing.inbox_window, horizon)
        oldest = now - horizon
        chats = app.store.chats_since(now - window, app.timing.inbox_most if only is None else len(only), only=only)
        expires = min((c["last_at"] + window for c in chats), default=float("inf"))
        cache = self._cache.get("messages")
        if cache is None:
            cache = self._cache.setdefault("messages", _NeedsMessagesCache())
        batched = cache.read(app.store, (c["id"] for c in chats), own_reply_mode=own_mode, account_id=owner)
        for chat in chats:
            messages = batched[chat["id"]]
            dm = views.chat_kind(chat) == "dm"
            if messages is None or not dm and not messages.mentioned:
                continue
            if dm and messages.closed:
                closed += 1
                continue
            last = messages.last
            thing = {"kind": "dm" if dm else "mention", "title": views.chat_name(chat, chat["id"]),
                     "sender": views.sender_of(last, me), "preview": one_line(views.text_of(last), 200), "last": last["id"]}
            thing["_at"] = messages.latest_at
            thing["_version_at"] = last.get("at") or 0
            thing["_chat"] = chat
            if thing["kind"] == "dm":
                who = {chat["peer_id"]} if chat.get("peer_id") else messages.senders
            else:
                thing["_ats"] = messages.mentions
                who = {r.get("sender_id") for r in thing["_ats"]}
            thing["_who"] = {w for w in who if w}
            out.append(thing)
        people = getattr(app, "people", None)
        bots, unknown = set(), set()
        if people is not None and out:
            bots, unknown = people.classify(set().union(*(t["_who"] for t in out)))
            kept = [t for t in out if not (t["_who"] and t["_who"] <= bots)]
            bot_count = len(out) - len(kept)
            out = kept
        for t in out:
            # an @me says what asked for me, from whom and when, not the chat's last line (often a bot's)
            ats = [r for r in t.get("_ats") or [] if r.get("sender_id") not in bots]
            t["_version"] = str(t.get("last") or "")
            if ats:
                r = ats[-1]
                t["sender"], t["preview"] = views.sender_of(r, me), one_line(views.text_of(r), 200)
                t["_at"] = r.get("at") or t["_at"]
                t["_version"] = str(r.get("id") or "")  # a new @me brings it back, not any line of the group
                t["_version_at"] = r.get("at") or t["_at"]
            t["_done_key"] = "chat:" + t["_chat"]["id"]
        fresh = [t for t in out if t["_at"] >= oldest]  # the @me itself (a group) or the last line (a direct chat)
        expired = len(out) - len(fresh)
        out = fresh
        expires = min(expires, min((t["_at"] + horizon for t in out), default=float("inf")))
        out.sort(key=lambda t: -t["_at"])
        marked = app.store.dismissed(t["_done_key"] for t in out) if out else {}
        for t in out:
            t["_mark"] = marked.get(t["_done_key"])
        done = [t for t in out if t["_mark"] == t["_version"]]
        needs = [t for t in out if t["_mark"] != t["_version"]]
        return expires, (needs, done, bot_count, expired, closed, unknown)

    def dismiss(self, chat_id: str, version: Optional[str] = None) -> str:
        """Mark a chat's need 处理完 (until a newer message, or a newer @me in a group). With version, only the need
        the page showed: "newer" when a newer message came since (it stays), "none" when it needs nothing now, "ok"."""
        app = self.app
        epoch = account_epoch(app)  # the need is this account's: kept for it only
        key = "chat:" + chat_id
        before = app.store.dismissed([key]).get(key)  # read before the need: a mark written since fails the write
        for t in self.needs(only={chat_id}) + self.done:
            if t["_chat"]["id"] == chat_id:
                if version is not None and version != t["_version"]:
                    return "newer"
                with owned(app, epoch) as ok:
                    if not ok or (before != t["_version"]
                                  and not app.store.dismiss_if(t["_done_key"], t["_version"], before)):
                        return "none"  # marked meanwhile (another page, the service's 完成; another account)
                if hasattr(app, "mark_changed"):
                    app.mark_changed("inbox")  # the badge counts again
                return "ok"
        return "none"

    def undismiss(self, chat_id: str) -> bool:
        """Bring a chat's need back (恢复). It stays back while the service still says the chat is done there (the
        mark says so until the service is seen not done). Nothing when it is not 处理完 now (a newer message already
        brought it back: a 恢复 from a page drawn before must not cover that one)."""
        app = self.app
        epoch = account_epoch(app)
        self.needs(only={chat_id})
        t = next((t for t in self.done if t["_chat"]["id"] == chat_id), None)
        if t is None:
            with owned(app, epoch) as ok:
                return ok  # nothing to bring back: so for this account (not in another's emptied store)
        with owned(app, epoch) as ok:
            if not ok:
                return False  # another account signed in meanwhile (its marks are its own), or one is on its way
            app.store.dismiss_if(t["_done_key"], REOPENED + t["_version"], t["_version"])
        if hasattr(app, "ask_done"):
            app.ask_done([chat_id])  # the service not done there now: a 完成 there from now on counts again
        if hasattr(app, "mark_changed"):
            app.mark_changed("inbox")
        return True

    def done_snapshot(self, only: Optional[set] = None) -> Tuple[List[dict], Dict[str, str]]:
        """The needs to ask the service about and their marks now (恢复 ones included), read before asking."""
        needs = self.needs(only)
        return needs, (self.app.store.dismissed(t["_done_key"] for t in needs) if needs else {})

    def service_done(self, needs: List[dict], marked: Dict[str, str], states: Dict[str, Optional[float]]) -> int:
        """The service's own done marks (Feishu's 完成) on needs read before asking it (done_snapshot): a need it says
        is done counts as 处理完 here too, for that need's version (a newer message, or a newer @me in a group,
        brings it back as with 处理完 here). Each write holds only while the mark is still what was read (the user may
        have pressed 处理完 or 恢复 meanwhile). A done mark older than the line that made the need is left alone; so
        is the one a 恢复 here came after, until the service is seen not done (then a new 完成 there counts again).
        How many it marked."""
        app = self.app
        n = 0
        for t in needs:
            chat_id = t["_chat"]["id"]
            if chat_id not in states:
                continue  # not answered about
            key, version = t["_done_key"], t["_version"]
            prev = marked.get(key)
            when = states[chat_id]
            if when is None:
                if prev == REOPENED + version:
                    app.store.undismiss_if(key, prev)
                continue
            if prev == REOPENED + version or prev == version:
                continue
            if when and when + DONE_SLACK < (t.get("_version_at") or t["_at"]):
                continue
            if app.store.dismiss_if(key, version, prev):
                n += 1
        if n and hasattr(app, "mark_changed"):
            app.mark_changed("inbox")
        return n

    def counts(self, needs: List[dict]) -> Dict[str, int]:
        app = self.app
        start = day_start(app.tz)
        store = app.store
        today = {"messages": 0, "chats": 0}
        if store is not None:
            key = (store, store.changes, start)
            cached = self._cache.get("counts")
            if cached is not None and cached[0] == key:
                today = cached[1]
            else:
                today = store.count_since(start)
                self._cache["counts"] = (key, today)
        return {"needs": len(needs), "mentions": sum(1 for t in needs if t["kind"] == "mention"),
                "dms": sum(1 for t in needs if t["kind"] == "dm"), "messages": today["messages"], "chats": today["chats"],
                "bots": getattr(self, "bots", 0), "done": len(getattr(self, "done", []))}

    def active_groups(self) -> List[dict]:
        app = self.app
        if app.store is None:
            return []
        start = day_start(app.tz)
        key = (app.store, app.store.changes, start)
        cached = self._cache.get("groups")
        if cached is not None and cached[0] == key:
            return cached[1]
        out = []
        for chat in app.store.chats_since(start, 50):
            if views.chat_kind(chat) == "dm":
                continue
            rows = [r for r in app.store.messages_before(chat["id"], None, 5) if views.has_content(r) and not views.is_system(r)]
            if rows:
                out.append((chat, rows[-1]))
            if len(out) >= GROUPS_MOST:
                break
        self._cache["groups"] = (key, out)
        return out


def _binding_choice(session: dict) -> str:
    return json.dumps([session["machine_id"], session["session_id"]], ensure_ascii=False, separators=(",", ":"))


def _binding_title(session: dict) -> str:
    return str(session.get("title") or ("助手对话" if session.get("assistant") else session.get("agent") or "Agent 会话"))


def _binding_status(session: dict) -> str:
    state, status = session.get("state"), session.get("status")
    if session.get("archived") or state in ("archived", "expired"):
        return "已失效"
    if state == "needs_you" or session.get("pending_interactions"):
        return "等你确认"
    if state == "offline" or status == "offline":
        return "离线"
    if session_busy(session):
        return "在运行"
    return "空闲" if state in ("unread", "idle") or status in ("done", "idle") else "状态未知"


class ChatsPage(Page):
    def __init__(self, app, card: bool = False):
        self.app = app
        self.card = card
        self.data = ChatsToday(app)
        self.binding_sessions = None
        if not card and getattr(getattr(app, "platform", None), "agent_session_bindings", False):
            from .agents import AgentsRead  # AgentsRead uses Fresh from this module
            self.binding_sessions = AgentsRead(app, include_assistant=True)

    def render(self, params: dict) -> dict:
        state = state_of(params)
        version = int(params.get("ui_version") or 1)
        if self.binding_sessions is not None:
            if state.get("binding_group"):
                if state.get("epoch") != account_epoch(self.app):
                    return self._overview(version)
                return self._binding_picker(str(state["binding_group"]), str(state.get("q") or ""), version)
            if state.get("binding_groups") and state.get("epoch") == account_epoch(self.app):
                return self._binding_groups(str(state.get("q") or ""), version)
        if not self.card and state.get("groups"):
            return self._groups_view(str(state.get("q") or ""), int(params.get("ui_version") or 1))
        if not self.card and state.get("chat"):
            return self._chat(str(state["chat"]), int(params.get("ui_version") or 1))
        return self._overview(int(params.get("ui_version") or 1))

    def action(self, params: dict) -> dict:
        aid = str((params.get("action") or {}).get("id") if isinstance(params.get("action"), dict) else params.get("action") or "")
        version = int(params.get("ui_version") or 1)
        if aid.startswith("chat:"):
            return {"view": self._chat(aid[5:], version)}
        if aid == "back":
            return {"view": self._overview(version)}
        state = state_of(params)
        if self.binding_sessions is not None and aid.startswith("binding:"):
            return self._binding_action(aid, state, params.get("values") or {}, version)
        if aid == "groups:search":  # 找群's search box: {"q": text}
            return {"view": self._groups_view(str((params.get("values") or {}).get("q") or "").strip(), version)}
        if aid == "groups:open":  # an app without push
            return {"view": self._groups_view("", version)}

        def here():
            if state.get("groups") and not self.card:
                return self._groups_view(str(state.get("q") or ""), version)
            if state.get("chat") and not self.card:
                return self._chat(str(state["chat"]), version)
            return self._overview(version)

        done = parse_done(aid)
        if done is not None and done[0].startswith("chat:"):
            chat_id, seen = done[0][len("chat:"):], done[1]
            got = self.data.dismiss(chat_id, seen)
            if got == "newer":
                return {"toast": "这个会话又有新消息了，先看一下", "view": here()}
            if got == "none":
                return {"toast": "这个会话现在没有要处理的了", "view": here()}
            return {"toast": "已标记处理完，有新消息会再出现", "view": here()}
        if aid.startswith("undone:chat:"):
            if not self.data.undismiss(aid[len("undone:chat:"):]):
                return {"toast": "刚换了账号，请刷新页面再试", "view": here()}
            return {"toast": "已恢复", "view": here()}
        if aid == "autoreply" or aid.startswith("autoreply:"):
            changes = {}
            for name, v in (params.get("values") or {}).items():  # a switch: {"auto:<chat>": "true" | "false"}
                if str(name).startswith("auto:"):
                    changes[str(name)[5:]] = str(v).lower() in ("true", "1", "on")
            if aid.startswith("autoreply:"):  # an app without switches: autoreply:on:<chat> / autoreply:off:<chat>
                _, how, chat_id = aid.split(":", 2)
                changes[chat_id] = how == "on"
            missing = []
            epoch = self.app.account_epoch()  # the switches are this account's: none kept once another signed in
            listed = None
            if any(on and self.app.store.get_chat(c) is None for c, on in changes.items()):
                listed = self._listed()  # a group from the backend's list, with no message here yet (asked first)
            with self.app.owned(epoch) as ok:
                for chat_id, on in (changes.items() if ok else ()):
                    if on and self.app.store.get_chat(chat_id) is None:
                        self._adopt_candidate(chat_id, listed or [])
                    if self.app.store.get_chat(chat_id) is not None:
                        self.app.store.autoreply_set(chat_id, on)
                    elif on:
                        missing.append(chat_id)
            if not ok:
                return {"toast": "刚换了账号，请刷新页面再试", "view": here()}
            if not changes:
                return {}
            if missing:
                return {"toast": "没能开启：这个群暂时找不到了，请刷新页面再试", "view": here()}
            on = any(changes.values())
            who = "有人或机器人" if getattr(self.app.platform, "auto_reply_bots", False) else "有人"
            return {"toast": "已开启自动代答：%s @ 你时 AI 直接代你回复" % who if on else "已关闭自动代答", "view": here()}
        return {}

    def _binding_action(self, aid: str, state: dict, values: dict, version: int) -> dict:
        app = self.app
        epoch = account_epoch(app)
        owner = getattr(app, "_owner", "")
        _, action, value = (aid.split(":", 2) + [""])[:3]
        expected_epoch = state.get("epoch") if action in ("set", "remove") else state.get("epoch", epoch)
        if not app.signed_in or not owner or expected_epoch != epoch:
            return {"toast": "请刷新飞书页后重试", "view": self._overview(version)}
        q = str(values.get("q") or "").strip()
        if action in ("groups", "search"):
            return {"view": self._binding_groups(q, version)}
        chat_id = value if action == "group" else str(state.get("binding_group") or "")
        if not chat_id:
            return {}
        if action == "group":
            listed = self._listed() if app.store.get_chat(chat_id) is None else []
            with owned(app, epoch) as ok:
                if ok:
                    self._adopt_candidate(chat_id, listed)
        elif action == "sessions":
            return {"view": self._binding_picker(chat_id, q, version)}
        elif action == "remove":
            with owned(app, epoch) as ok:
                removed = ok and app.store.delete_agent_binding(chat_id, owner, value)
            return {"toast": "已解绑" if removed else "绑定已变更，请刷新后重试", "view": self._binding_picker(chat_id, "", version)}
        elif action == "set":
            sessions, _ = self._binding_session_list()
            target = next((s for s in sessions if _binding_choice(s) == value), None)
            if target is None:
                return {"toast": "暂时找不到这个会话，请刷新后重试", "view": self._binding_picker(chat_id, q, version)}
            with owned(app, epoch) as ok:
                chat = app.store.get_chat(chat_id) if ok else None
                current = app.store.agent_binding(chat_id, owner) if chat else None
                if (not chat or views.chat_kind(chat) != "group" or app.store.is_gone(chat_id)
                        or (current or {}).get("id", "") != state.get("binding_id", "")):
                    save = False
                else:
                    kind = "assistant" if target.get("assistant") else "agent"
                    app.store.set_agent_binding(chat_id, owner, secrets.token_hex(12), target["machine_id"],
                                                target["session_id"], kind, _binding_title(target))
                    save = True
            return {"toast": "已绑定" if save else "群或绑定已变更，请刷新后重试", "view": self._binding_picker(chat_id, "", version)}
        return {"view": self._binding_picker(chat_id, "", version)}

    def _binding_groups(self, q: str, version: int) -> dict:
        app = self.app
        items = []
        if app.signed_in:
            groups, _, _ = self._groups(q)
            bindings = {r["chat_id"]: r for r in app.store.agent_bindings(app._owner)}
            items = [row(views.chat_name(c, c["id"]), (bindings.get(c["id"]) or {}).get("title", ""),
                         "选择会话", "binding:group:" + c["id"]) for c in groups[:SEARCH_MOST]]
        view = {"title": "会话绑定 · 找群", "state": state_text({"binding_groups": True, "q": q, "epoch": account_epoch(app)}),
                "sections": [{"items": items or [empty("没有找到群" if app.signed_in else "请先登录飞书", "", version)]}]}
        if version >= 3:
            view["search"] = {"placeholder": "搜索群名", "value": q, "action": {"id": "binding:search"}}
        return view

    def _binding_session_list(self) -> Tuple[list, str]:
        try:
            return [s for s in self.binding_sessions.read(0.25) if s.get("machine_id") and s.get("session_id")], ""
        except NotYet:
            return [], "正在读取 Persona 会话"
        except HubError:
            return [], "暂时读不到 Persona 会话"

    def _binding_picker(self, chat_id: str, q: str, version: int) -> dict:
        app = self.app
        epoch = account_epoch(app)
        chat = app.store.get_chat(chat_id) if app.signed_in else None
        if not chat or views.chat_kind(chat) != "group" or app.store.is_gone(chat_id):
            return self._binding_groups("", version)
        binding = app.store.agent_binding(chat_id, app._owner)
        sessions, note = self._binding_session_list()
        current = []
        if binding:
            target = _binding_choice(binding)
            match = next((s for s in sessions if _binding_choice(s) == target), None)
            if match is None and not note:
                try:
                    mid, sid = binding["machine_id"], binding["session_id"]
                    match = app.hub.session_row(mid, sid, timeout=1.0, include_archived=True)
                    if match is None:
                        app.hub.items(mid, sid, timeout=1.0)
                        match = {"state": "offline"}  # the transcript can outlast its listing
                except HubError as e:
                    if e.status in (404, 410):
                        match = {"archived": True}
            status = _binding_status(match) if match else "会话状态未知"
            current = [row(binding["title"], status, "解绑", "binding:remove:" + binding["id"])]
        if epoch != account_epoch(app):
            return self._overview(version)
        candidates = [row(_binding_title(s), "%s · %s · %s" % (
            "助手对话" if s.get("assistant") else "Agent 会话", s.get("machine_name") or s["machine_id"], _binding_status(s)),
            "绑定", "binding:set:" + _binding_choice(s)) for s in sessions
            if not q or q.casefold() in _binding_title(s).casefold()]
        view = {"title": "会话绑定 · " + views.chat_name(chat, chat_id), "refresh_after": 10,
                "state": state_text({"binding_group": chat_id, "binding_id": (binding or {}).get("id", ""),
                                     "epoch": epoch, "q": q}),
                "sections": [{"title": "当前绑定", "items": current or [empty("尚未绑定", "", version)]},
                             {"title": "选择 Persona 会话", "items": candidates[:SEARCH_MOST] or
                              [empty(note or "没有找到会话", "", version)]}]}
        if version >= 3:
            view["search"] = {"placeholder": "搜索最近的 Persona 会话", "value": q, "action": {"id": "binding:sessions"}}
        return view

    def _bindings_section(self) -> dict:
        app = self.app
        bindings = app.store.agent_bindings(getattr(app, "_owner", ""))
        items = [row("找群", "选择要绑定 Persona 会话的群", "", "binding:groups")]
        for binding in bindings[:SEARCH_MOST]:
            chat_id = binding["chat_id"]
            items.append(row(views.chat_name(app.store.get_chat(chat_id), chat_id), binding["title"], "查看状态",
                             "binding:group:" + chat_id))
        return {"title": "会话绑定", "items": items,
                "footer": "你的「！」请求和 @自己 会转到选定的会话。群里的新消息会随请求转交，回复以你的身份发回群里。"
                          "/stop 停止跟进这条请求。"}

    def _candidates(self) -> list:
        backend = getattr(self.app, "backend", None)
        if backend is None:
            return []
        try:
            return [g for g in backend.group_candidates(GROUPS_ALL) if g.kind != "dm"]
        except Exception:
            log.exception("the backend's group list could not be read")
            return []

    def _listed(self) -> list:
        backend = getattr(self.app, "backend", None)
        try:
            return backend.group_candidates(GROUPS_ALL) if backend is not None else []  # as far as 找群 looks
        except Exception:
            log.exception("the backend's group list could not be read")
            return []

    def _adopt_candidate(self, chat_id: str, listed: list) -> None:
        for g in listed:
            if g.id == chat_id and g.kind != "dm":
                self.app.store.upsert_chat(g)
                return

    def _groups(self, q: str = "") -> Tuple[List[dict], set, int]:
        """The groups for 自动代答, in order: the marked ones (those the user wrote in last first), then those the user
        wrote in (the latest first), then those active this week, then every other one the service lists (the newest
        joined first); with q, only those whose name holds it. The service's name wins over a stored older one.
        (groups, the marked ids, how many groups there are in all.)"""
        app = self.app
        marked = app.store.autoreply_chats()
        spoke = app.store.groups_i_spoke_in(SPOKE_MOST)
        mine_at = {c["id"]: c["mine_at"] for c in spoke}
        listed = self._candidates()  # a group made or joined shows up at the next refresh of the service's list
        names = {g.id: g.name for g in listed if g.name}
        pool: Dict[str, dict] = {}

        def put(c) -> None:
            if c is None or c["id"] in pool or views.chat_kind(c) == "dm":
                return
            c = dict(c)
            if names.get(c["id"]):
                c["name"] = names[c["id"]]
            if c["id"] in mine_at:
                c["mine_at"] = mine_at[c["id"]]
            pool[c["id"]] = c

        for cid in marked:
            put(app.store.get_chat(cid))
        for c in spoke:
            put(c)
        for c in app.store.chats_since(time.time() - 7 * 86400, 200):
            put(c)
        if listed:
            stored = {c["id"]: c for c in app.store.chats_recent(GROUPS_ALL)}  # one read, not one per group
            for g in listed:
                if g.id not in pool:
                    put(stored.get(g.id) or {"id": g.id, "name": g.name, "kind": "group"})
        for c in pool.values():
            if not c.get("name"):  # an unnamed group shows a stand-in here only; nothing is stored under it
                c["name"] = "未命名的群（%s）" % c["id"].split("@", 1)[0][-4:]
        total = len(pool)
        marked = set(marked)
        on = sorted((c for c in pool.values() if c["id"] in marked), key=lambda c: -float(c.get("mine_at") or 0))
        groups = on + [c for c in pool.values() if c["id"] not in marked]
        if q:
            needle = q.casefold()
            groups = [c for c in groups if needle in views.chat_name(c, c["id"]).casefold() or c["id"] == q]
        return groups, marked, total

    def _switch_rows(self, chats: List[dict], marked: set, version: int) -> List[dict]:
        agent = getattr(self.app, "agent", None)
        rows = []
        for c in chats:
            on = c["id"] in marked
            used = agent.auto_used(c["id"]) if agent is not None and on else 0
            sub = ("开着 · 今天代答 %d 次" % used) if on else "关着"
            if c.get("mine_at"):
                sub += " · 我最近 %s 发过言" % when(c["mine_at"], self.app.tz)
            if version >= 6:
                r = row(views.chat_name(c, c["id"]), sub, "", key="auto:" + c["id"])
                r["control"] = {"kind": "switch", "name": "auto:" + c["id"], "on": on, "action": {"id": "autoreply"}}
            else:
                r = row(views.chat_name(c, c["id"]), sub, "关掉" if on else "开启",
                        "autoreply:%s:%s" % ("off" if on else "on", c["id"]), key="auto:" + c["id"])
            rows.append(r)
        return rows

    def _autoreply_footer(self) -> str:
        agent = getattr(self.app, "agent", None)
        most = getattr(agent, "auto_most", 20)
        enabled = bool(getattr(agent, "enabled", False) and getattr(agent, "auto", False))
        if not enabled:
            return "自动代答没有生效：要先在 设置 › 连接器 里打开“启用「！」请求”和“自动代答”。"
        if getattr(self.app.platform, "auto_reply_bots", False):
            return ("开着的群里有人或机器人 @ 你，AI 直接以你的身份回复，不用你确认；每个群每天最多 %d 次。机器人只在它向你提问、"
                    "要你确认或补充信息时才代答（只汇报进度、结果的不回），同一话题每天最多 %d 次。私聊和 @所有人 不代答。"
                    % (most, BOT_THREAD_MOST))
        return "开着的群里有人 @ 你，AI 直接以你的身份回复，不用你确认；每个群每天最多 %d 次。私聊、机器人和 @所有人 不代答。" % most

    def _autoreply(self, version: int) -> Optional[dict]:
        """The groups the user can mark for 自动代答: the marked ones, then AUTOREPLY_MOST more (those the user wrote
        in last first), each a switch (UI version 6) or a row that turns it on or off; and 找群 for every other."""
        groups, marked, total = self._groups()
        if not groups:
            return None
        shown = groups[:AUTOREPLY_MOST]  # the marked ones first: 50 rows in all (a page holds 300 items)
        rows = self._switch_rows(shown, marked, version)
        if total > len(shown):
            title = "找群：搜索全部 %d 个群" % total
            if version >= 3:
                r = row(title, "按群名搜索，打开或关掉自动代答", "", key="groups:open")
                r["action"] = {"id": "groups:open", "push": {"ui": getattr(self.app.platform, "chats_page", CHATS_PAGE),
                                        "state": state_text({"groups": 1}), "title": "自动代答 · 找群"}}
            else:
                r = row(title, "按群名搜索，打开或关掉自动代答", "", "groups:open", key="groups:open")
            rows.append(r)
        return {"title": "自动代答", "items": rows, "footer": self._autoreply_footer()}

    def _groups_view(self, q: str, version: int) -> dict:
        """找群: a search over every group (the name), at most SEARCH_MOST at a time; without words, the overview's."""
        app = self.app
        st = state_text({"groups": 1, "q": q}) if q else state_text({"groups": 1})
        view: Dict[str, Any] = {"title": "自动代答 · 找群", "state": st}
        if version >= 3:
            view["search"] = {"placeholder": "搜索群名", "value": q, "action": {"id": "groups:search"}}
        if app.store is None or not app.signed_in and app.creds != "present":
            view["sections"] = [{"items": [empty("还没有登录%s" % app.platform.name, "", version)]}]
            return view
        groups, marked, total = self._groups(q)
        if q:
            shown = groups[:SEARCH_MOST]
            more = len(groups) - len(shown)
            head = "“%s”：%d 个群" % (one_line(q, 40), len(groups)) + ("，先列出 %d 个，换个更具体的词试试" % len(shown) if more else "")
        else:
            shown = groups[:AUTOREPLY_MOST]
            head = "共 %d 个群；没搜的时候列出开着的和你最近发过言的" % total
        rows = self._switch_rows(shown, marked, version)
        view["sections"] = [{"title": "自动代答", "items": [{"type": "text", "style": "caption", "text": head}]
                             + (rows or [empty("没有名字里带“%s”的群" % one_line(q, 40) if q else "还没有可以选的群", "", version)]),
                             "footer": self._autoreply_footer()}]
        return view

    def _summary(self, c: Dict[str, int], version: int) -> dict:
        stats = [stat("需要我", c["needs"], "机器人通知 %d 条不算在内" % c["bots"] if c.get("bots") else "",
                      tone="caution" if c["needs"] else ""), stat("@我", c["mentions"]),
                 stat("私聊未回", c["dms"]), stat("今天收到", c["messages"], "%d 个会话" % c["chats"])]
        if version >= 2:
            return {"type": "stat_grid", "stats": stats[:3] if self.card else stats}
        return {"type": "text", "text": " · ".join("%s %s" % (s["label"], s["value"]) for s in stats[:3])}

    def _overview(self, version: int) -> dict:
        app = self.app
        p = app.platform.name
        if app.store is None or not app.signed_in and app.creds != "present":
            return {"sections": [{"items": [empty("还没有登录%s" % p, "在 设置 › 连接器 里登录后就能看到", version)]}]}
        needs = self.data.needs()
        c = self.data.counts(needs)
        rows = []
        for t in needs[: 3 if self.card else NEEDS_MOST]:
            chat = t["_chat"]
            label = "@我" if t["kind"] == "mention" else "私聊"
            rows.append(row(t["title"], "%s：%s" % (t["sender"], t["preview"]), when(t["_at"], app.tz),
                            "" if self.card else "chat:" + chat["id"], key="need:" + chat["id"],
                            badge={"text": label, "tone": "caution" if t["kind"] == "mention" else "neutral"},
                            actions=[done_action("chat:" + chat["id"], t["_version"])] if version >= 6 and not self.card else None))
        sections = [{"items": [self._summary(c, version)]}]
        if rows:
            sections.append({"title": "需要我", "items": rows})
        elif not self.card:
            sections.append({"title": "需要我", "items": [empty("没有要你处理的私聊和 @我", "", version)]})
        if not self.card:
            groups = [row(views.chat_name(chat, chat["id"]), "%s：%s" % (views.sender_of(last, app.me_name()),
                          views.text_of(last)), when(last.get("at") or 0, app.tz), "chat:" + chat["id"], key="group:" + chat["id"])
                      for chat, last in self.data.active_groups()]
            if groups:
                sections.append({"title": "今天活跃的群", "items": groups})
            done = [row(t["title"], "%s：%s" % (t["sender"], t["preview"]), when(t["_at"], app.tz), "chat:" + t["_chat"]["id"],
                        key="done:" + t["_chat"]["id"],
                        actions=[{"title": "恢复", "icon": "refresh", "action": {"id": "undone:chat:" + t["_chat"]["id"]}}]
                        if version >= 6 else None)
                    for t in self.data.done[:DONE_MOST]]
            if done:
                sections.append({"title": "已标记处理完", "items": done,
                                 "footer": "有新消息会自动回到“需要我”；要提前放回，在这一行的菜单里选“恢复”"})
            auto = self._autoreply(version)
            if auto is not None:
                sections.append(auto)
            if self.binding_sessions is not None and app.signed_in:
                sections.append(self._bindings_section())
        view: Dict[str, Any] = {"sections": sections, "refresh_after": REFRESH, "state": ""}
        if not self.card:
            view["title"] = "%s今天" % p
        return view

    def _chat(self, chat_id: str, version: int) -> dict:
        app = self.app
        chat = app.store.get_chat(chat_id) if app.store is not None else None
        if chat is None:
            return self._overview(version)
        # the need first, the lines after: the button's version is never a message the lines do not show (one that
        # came between is shown, and a 处理完 on the older version leaves it to come back)
        need = next((t for t in ChatsToday(app).needs(only={chat_id}) if t["_chat"]["id"] == chat_id), None)
        rows = [r for r in app.store.messages_before(chat_id, None, THREAD_LINES)
                if views.has_content(r) and not views.is_system(r)]
        me = app.me_name()
        items = [row(views.sender_of(r, me), views.text_of(r), when(r.get("at") or 0, app.tz), key="m:" + r["id"])
                 for r in rows]
        if not items:
            items = [empty("最近没有消息", "", version)]
        top = [{"type": "button", "title": "返回", "action": {"id": "back"}}]
        if need is not None:  # this chat's need only (not every chat's), with the version shown
            top.append({"type": "button", "title": "处理完", "action": {"id": done_id("chat:" + chat_id, need["_version"])}})
            if need.get("_version") and need["_version"] not in {r["id"] for r in rows}:
                # an @me older than the lines shown: say which one the button is for
                items.insert(0, row("要处理的 @我", "%s：%s" % (need.get("sender") or "", need.get("preview") or ""),
                                    when(need.get("_at") or 0, app.tz), key="need-at"))
        return {"title": views.chat_name(chat, chat_id), "state": state_text({"chat": chat_id}), "refresh_after": REFRESH,
                "sections": [{"items": top}, {"title": views.where(app.platform.name, chat, chat_id), "items": items}]}


class RenderStats:
    def __init__(self, interval: float = 3600):
        self.interval = interval
        self._lock = threading.Lock()
        self._samples: Dict[str, List[float]] = {}

    def record(self, contribution: str, elapsed: float) -> None:
        with self._lock:
            if not self._samples:
                timer = threading.Timer(self.interval, self.flush)
                timer.daemon = True
                timer.start()
            self._samples.setdefault(contribution, []).append(elapsed * 1000)

    def flush(self) -> None:
        with self._lock:
            samples, self._samples = self._samples, {}
        parts = []
        for name, times in sorted(samples.items()):
            times.sort()
            n = len(times)
            parts.append("%s n=%d p50=%.2fms p95=%.2fms max=%.2fms" %
                         (name, n, times[math.ceil(n * 0.50) - 1], times[math.ceil(n * 0.95) - 1], times[-1]))
        if parts:
            log.info("render stats: %s", " | ".join(parts))


class RenderWatchdog:
    def __init__(self, delay: float = 2.0, clock=time.monotonic):
        self.delay, self.clock = delay, clock
        self._condition = threading.Condition()
        self._active: Dict[object, Tuple[str, float]] = {}
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._dumps = deque()

    def start(self, contribution: str) -> object:
        token = object()
        with self._condition:
            if not self._closed:
                idle = not self._active
                # Take the timestamp here so insertion order is also deadline order.
                self._active[token] = (contribution, self.clock())
                if self._thread is None:
                    self._thread = threading.Thread(target=self._run, name="openmate-render-watchdog", daemon=True)
                    self._thread.start()
                elif idle:
                    self._condition.notify()
        return token

    def finish(self, token: object) -> None:
        with self._condition:
            first = next(iter(self._active), None)
            self._active.pop(token, None)
            if first is token:
                self._condition.notify()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._active.clear()
            self._condition.notify()

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._closed:
                    return
                first = next(iter(self._active), None)
                if first is None:
                    self._condition.wait()
                    continue
                contribution, started = self._active[first]
                remaining = started + self.delay - self.clock()
                if remaining > 0:
                    self._condition.wait(remaining)
                    continue
                del self._active[first]  # check each render once, even when the dump is rate-limited
            self._dump(contribution)

    def _dump(self, contribution: str) -> None:
        now = self.clock()
        while self._dumps and now - self._dumps[0] >= 3600:
            self._dumps.popleft()
        if len(self._dumps) >= 3:
            return
        self._dumps.append(now)
        lines = []
        for ident, frame in sys._current_frames().items():
            lines.append("Thread %s (most recent call first):" % ident)
            while frame is not None:
                code = frame.f_code
                lines.append('  File "%s", line %d in %s' % (code.co_filename, frame.f_lineno, code.co_name))
                frame = frame.f_back
        log.warning("ui.render %s watchdog\n%s", contribution, "\n".join(lines))


class UI:
    """The contributions this program draws, and the navigation badge."""

    def __init__(self, app, extra: Optional[Callable[[Any], Dict[str, Page]]] = None):
        self.app = app
        plat = getattr(app, "platform", None)
        self.chats_page = getattr(plat, "chats_page", "") or CHATS_PAGE
        self.chats_card = getattr(plat, "chats_card", "") or CHATS_CARD
        self.pages: Dict[str, Page] = {self.chats_page: ChatsPage(app), self.chats_card: ChatsPage(app, card=True)}
        if extra is not None:
            try:
                self.pages.update(extra(app) or {})
            except Exception:
                log.exception("the platform's pages could not be made")
        self._render_stats = RenderStats()
        self._watchdog = RenderWatchdog()
        self._badge: Optional[str] = None
        self._mu = threading.Lock()

    def _page(self, params: dict) -> Page:
        page = self.pages.get(str(params.get("contribution") or ""))
        if page is None:
            raise RPCError("没有这个界面：%s" % params.get("contribution"), code="no_contribution")
        return page

    def render(self, params: dict) -> dict:
        page = self._page(params)
        contribution = str(params.get("contribution") or "")
        t0 = time.monotonic()
        watched = self._watchdog.start(contribution)
        try:
            return page.render(params)
        finally:
            took = time.monotonic() - t0
            self._watchdog.finish(watched)
            self._render_stats.record(contribution, took)
            if took > SLOW_RENDER:
                log.info("ui.render %s took %dms", contribution, took * 1000)

    def close(self) -> None:
        self._watchdog.close()

    def action(self, params: dict) -> dict:
        return self._page(params).action(params)

    def tools(self) -> Dict[str, Tuple[dict, Callable[[dict], str]]]:
        """Read tools the platform's pages offer the assistant (a page's tools(): {name: (schema, call)}), by name. Only
        names in this connector's own namespace (<cid>_…) are taken; a page that fails is left out, not the list."""
        out: Dict[str, Tuple[dict, Callable[[dict], str]]] = {}
        for page in {id(p): p for p in self.pages.values()}.values():
            fn = getattr(page, "tools", None)
            if fn is None:
                continue
            try:
                offered = fn() or {}
            except Exception:
                log.exception("a page's tools could not be listed")
                continue
            for name, entry in offered.items():
                if name.startswith(self.app.cid + "_"):
                    out.setdefault(name, entry)
        return out

    def warm(self) -> None:
        """Have the pages read what they show (the calendar, Persona) in the background, before anyone looks."""
        for page in {id(p): p for p in self.pages.values()}.values():
            fn = getattr(page, "warm", None)
            if fn is not None:
                try:
                    fn()
                except Exception:
                    log.exception("a page could not start reading")

    def update_badge(self) -> None:
        """How many chats need the user, on the navigation entry (sent when it changed, and always after a start)."""
        app = self.app
        closing = getattr(app, "closing", None)
        if app.peer is None or app.store is None or closing is not None and closing.is_set():
            return
        try:
            n = len(ChatsToday(app).needs())
        except Exception:
            if closing is None or not closing.is_set():  # the store closing under it: nothing to say
                log.exception("the badge could not be counted")
            return
        text = str(n) if n else ""
        with self._mu:
            if text == self._badge:
                return
            self._badge = text
        params = {"contribution": self.chats_page, "text": text}
        if text:
            params["tone"] = "caution"
        app.peer.notify("ui.badge", params)


TONES = ("neutral", "positive", "caution", "danger")
COLORS = ("red", "orange", "amber", "yellow", "green", "teal", "blue", "indigo", "purple", "pink", "gray")


def check_view(view: dict, compact: bool = False) -> List[str]:
    """What the hub would refuse in a View (docs/extensions/extensions.md "Declarative UI": the schema and ui.go's
    checks), as sentences; [] when it draws. For tests, and for a page that might grow past a limit."""
    problems: List[str] = []
    if not isinstance(view, dict):
        return ["not an object"]
    if "state" in view and (not isinstance(view["state"], str) or len(view["state"]) > 16384):
        problems.append("state must be a string of at most 16 KB")
    if "refresh_after" in view and (not isinstance(view["refresh_after"], int) or view["refresh_after"] < 0):
        problems.append("refresh_after must be seconds")
    if view.get("layout") is not None and view["layout"] not in ("stack", "split", "columns"):
        problems.append("layout %r" % view["layout"])
    sections = view.get("sections")
    if not isinstance(sections, list):
        return problems + ["sections must be a list"]
    keys = set()
    count = 0
    for i, sec in enumerate(sections):
        # UI version 8 (#9158): span, icon + icon_color, link {title, action} and columns of a section
        if sec.get("span") is not None and sec["span"] != "full":
            problems.append("section %d: span %r" % (i, sec["span"]))
        if sec.get("icon_color") is not None and sec["icon_color"] not in COLORS:
            problems.append("section %d: icon_color %r" % (i, sec["icon_color"]))
        if sec.get("columns") is not None and (not isinstance(sec["columns"], int) or not 1 <= sec["columns"] <= 3):
            problems.append("section %d: columns 1–3" % i)
        link = sec.get("link")
        if link is not None and (not isinstance(link, dict) or not 1 <= len(link.get("title") or "") <= 40
                                 or not (link.get("action") or {}).get("id")):
            problems.append("section %d: a link needs a title (1–40) and an action" % i)
        for j, item in enumerate(sec.get("items") or []):
            count += 1
            where = "section %d item %d (%s)" % (i, j, item.get("type"))
            if not item.get("type"):
                problems.append(where + ": no type")
            k = item.get("key")
            if k is not None:
                if k in keys:
                    problems.append("%s: key %r twice" % (where, k))
                keys.add(k)
            if item.get("type") == "row" and not item.get("title"):
                problems.append(where + ": a row needs a title")
            act = item.get("action")
            if act is not None and not (isinstance(act, dict) and str(act.get("id") or "")):
                problems.append(where + ": action.id: shorter than 1 (a push needs an id too)")
            if item.get("type") == "stat_grid" and not 1 <= len(item.get("stats") or []) <= 6:
                problems.append(where + ": 1–6 stats")
            if item.get("type") == "link" and not str(item.get("url") or "").startswith("https://"):
                problems.append(where + ": https links only")
            if compact and item.get("type") == "field":
                problems.append(where + ": no fields on a card")
            if item.get("type") == "grid":
                tiles = item.get("tiles") or []
                if not 1 <= len(tiles) <= (4 if compact else 60):
                    problems.append(where + ": 1–%d tiles" % (4 if compact else 60))
                count += max(0, len(tiles) - 1)  # each tile counts as a component
                for n, t in enumerate(tiles):
                    tw = "%s tile %d" % (where, n)
                    if not 1 <= len(t.get("title") or "") <= 40 or len(t.get("subtitle") or "") > 80 or len(t.get("value") or "") > 40:
                        problems.append(tw + ": title 1–40, subtitle ≤80, value ≤40")
                    if t.get("color") is not None and t["color"] not in COLORS:
                        problems.append("%s: color %r" % (tw, t["color"]))
                    g = t.get("gauge")  # UI version 9
                    if g is not None:
                        ratio = g.get("ratio") if isinstance(g, dict) else None
                        if (not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1 or len(g.get("unit") or "") > 8
                                or (g.get("color") is not None and g["color"] not in COLORS) or t.get("image") or t.get("spark")):
                            problems.append(tw + ": a gauge needs a ratio 0–1, a unit of at most 8, a known color, no image or spark")
                    if t.get("key") is not None:
                        if t["key"] in keys:
                            problems.append("%s: key %r twice" % (tw, t["key"]))
                        keys.add(t["key"])
            if item.get("icon_color") is not None and item["icon_color"] not in COLORS:
                problems.append("%s: icon_color %r" % (where, item["icon_color"]))
            ctl = item.get("control")
            if ctl is not None and (ctl.get("kind") not in ("switch", "slider", "stepper") or not ctl.get("name")
                                    or not (ctl.get("action") or {}).get("id") or not item.get("key")):
                problems.append(where + ": a control needs a kind, a name, an action, and the row a key")
            acts = item.get("actions")
            if acts is not None:
                if not isinstance(acts, list) or not 1 <= len(acts) <= 4 or sum(1 for a in acts if a.get("swipe")) > 2 \
                        or any(not 1 <= len(a.get("title") or "") <= 20 or not (a.get("action") or {}).get("id") for a in acts):
                    problems.append(where + ": 1–4 actions, each a title (1–20) and an action, at most 2 swiped")

    def walk(v, path):
        if isinstance(v, dict):
            for k, x in v.items():
                if k == "tone" and x not in TONES:
                    problems.append("%s.tone %r" % (path, x))
                walk(x, path + "." + str(k))
        elif isinstance(v, list):
            for n, x in enumerate(v):
                walk(x, "%s[%d]" % (path, n))
        elif isinstance(v, str) and len(v) > 2000 and not path.endswith(".text") and not path.endswith("state"):
            problems.append("%s: longer than 2000 characters" % path)

    walk(sections, "sections")
    if count > 300:
        problems.append("more than 300 items")
    if compact and (len(sections) > 2 or count > 12):
        problems.append("a card has at most 2 sections and 12 items")
    return problems

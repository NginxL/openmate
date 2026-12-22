"""Archived messages' reactions (Platform.archive_reactions; Feishu), as Persona's connector protocol has them
(nwverse/persona #35858: ConnectorMessageReaction {key, count, mine}; ConnectorArchiveMessage.reactions and
reactions_updated). The knowledge base lists the messages the user reacted to as bookmarks.

What goes over:
- archive.changes hands each message with the reactions last read for it (none read: no field, as before);
- when the account's own reactions on a message change later (one put or taken back, in Feishu's own client or by the
  confirmed matefeishu_react), the live link hears it (Backend.on_own_reactions), the message's reactions are read
  again (Backend.reaction_counts: counts and the account's part, nobody else's id), kept in the store
  (reaction_updates) when they changed, and the archive's "reactions" feed hands the message again, whole, with
  reactions_updated: the knowledge base refreshes its reaction line in place (or keeps it, when the user's own
  reaction is on a message it had left out).

The reactions this program puts itself on an /agent request (its ack, done and fail reactions, agent_ack_reaction …)
are the user's account's too; on a message that is an /agent request they never count as the user's own (mine).
"""

from __future__ import annotations

import logging
import threading
from typing import Dict, List, Optional, Tuple

from . import views
from .backend import BackendError
from .drain import MUST, gate_of

log = logging.getLogger("openmate.reactions")

FEED = "reactions"  # its name in archive.changes' compound cursor
READ_MOST = 200  # updates one archive.changes reads at most
ASK_MOST = 50  # messages one reaction_counts call asks about
DEBOUNCE = 2.0  # seconds a heard change waits for the ones that come with it


def wire(reactions) -> List[dict]:
    """Reactions as the protocol's ConnectorMessageReaction: {key, count, mine}, a key at most once, a count of at
    least one for the account's own."""
    out: Dict[str, dict] = {}
    for r in reactions if isinstance(reactions, list) else []:
        if not isinstance(r, dict):
            continue
        key = str(r.get("key") or "").strip()
        if not key or len(key) > 64:
            continue
        count = r.get("count")
        count = count if type(count) is int and count > 0 else 0
        mine = r.get("mine") is True
        if count <= 0 and not mine:
            continue
        item = out.setdefault(key, {"key": key, "count": 0, "mine": False})
        item["count"] = max(item["count"], count, 1 if mine else 0)
        item["mine"] = item["mine"] or mine
    return [out[k] for k in sorted(out)]


class ReactionArchive:
    """The account's reaction changes heard on the live link, read again off its thread, kept for the archive."""

    def __init__(self, app):
        self.app = app
        self._mu = threading.Lock()
        self._pending: set = set()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        gate_of(app).watch("reactions", lambda: len(self._pending))  # kept in memory only till they are read

    def heard(self, message_ids: List[str]) -> None:
        """Backend.on_own_reactions: returns at once (the listener's thread)."""
        ids = {str(m) for m in message_ids or () if m}
        if not ids or self.app.closing.is_set():
            return
        with self._mu:
            self._pending.update(ids)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="openmate-reactions", daemon=True)
                self._thread.start()
        self._wake.set()

    def _loop(self) -> None:
        app = self.app
        while not app.closing.is_set():
            if not self._wake.wait(60):
                with self._mu:
                    if not self._pending:
                        self._thread = None
                        return
                continue
            self._wake.clear()
            if app.closing.wait(DEBOUNCE):
                return
            with gate_of(app).unit("reactions", MUST):
                with self._mu:
                    ids, self._pending = sorted(self._pending), set()
                try:
                    self.read(ids)
                except Exception:
                    log.exception("reactions read again for the archive failed")

    def read(self, message_ids: List[str]) -> int:
        """Read these messages' reactions again and keep those that changed; how many were kept."""
        app = self.app
        store, backend = app.store, app.backend
        if store is None or backend is None or not app.signed_in:
            return 0
        epoch = app.account_epoch()
        places = _places(store, message_ids)
        kept = 0
        ids = sorted(places)
        for i in range(0, len(ids), ASK_MOST):
            part = ids[i:i + ASK_MOST]
            try:
                read = backend.reaction_counts(part)
            except BackendError as e:
                log.info("reactions were not read for the archive (%s)", e.kind)
                continue
            with app.owned(epoch) as ok:
                if not ok:
                    return kept
                for mid in part:
                    if mid in read:
                        kept += self.note(places[mid], mid, read[mid])
        return kept

    def note(self, chat_id: str, message_id: str, reactions) -> int:
        """A message's reactions as read now, kept when they changed (1) or not (0)."""
        store = self.app.store
        if store is None or store.message(chat_id, message_id) is None:
            return 0
        clean = wire(reactions)
        automatic = _automatic(self.app, chat_id, message_id)
        if automatic:
            clean = [dict(r, mine=False) if r["mine"] and r["key"] in automatic else r for r in clean]
        return 1 if store.reaction_update_put(chat_id, message_id, clean) else 0


def _places(store, message_ids: List[str]) -> Dict[str, str]:
    """{message id: its chat} of the stored ones."""
    out: Dict[str, str] = {}
    ids = sorted({str(i) for i in message_ids if i})
    for chat_id in store.chats_of_messages(ids):
        for mid in ids:
            if mid not in out and store.message(chat_id, mid) is not None:
                out[mid] = chat_id
    return out


def _automatic(app, chat_id: str, message_id: str) -> Tuple[str, ...]:
    """The reaction keys this program puts on its own on this message: those of /agent when it is a request."""
    agent = getattr(app, "agent", None)
    if agent is None or app.store is None:
        return ()
    if not any(r.get("request_id") == message_id for r in app.store.runs_in_chat(chat_id)):
        return ()
    return tuple(k for k in (getattr(agent, "ack", ""), getattr(agent, "done_reaction", ""),
                             getattr(agent, "fail_reaction", "")) if k)


def with_reactions(app, chat_id: str, messages: List[dict]) -> List[dict]:
    """archive.changes' messages of one chat, each with the reactions last read for it (when any were)."""
    if not messages or app.store is None:
        return messages
    known = app.store.reactions_latest(chat_id, [m["id"] for m in messages])
    for m in messages:
        if m["id"] in known:
            m["reactions"] = wire(known[m["id"]])
    return messages


def archive_feed(app, checkpoint: int, room: int) -> Tuple[List[dict], int, bool]:
    """Platform.archive_feeds["reactions"]: the messages whose reactions changed since the checkpoint, each whole
    with its reactions and reactions_updated, as batches of their chats; (batches, the new checkpoint, more). A
    group's batch says whether it is muted as the messages' own batches do (ConnectorApp._archive_mutes: one not surely
    normal goes as muted; one whose state is not known yet waits, and every later change with it)."""
    store = app.store
    if store is None:
        return [], checkpoint, False
    if room <= 0:
        return [], checkpoint, True
    epoch = app.account_epoch()  # (taken before the rows are read, as archive.changes does)
    rows = store.reaction_updates_after(checkpoint, READ_MOST)
    more = len(rows) == READ_MOST
    latest: Dict[Tuple[str, str], dict] = {}
    order: List[str] = []
    scanned = checkpoint
    for r in rows:
        if r["chat_id"] not in order:
            if len(order) >= room:
                more = True
                break
            order.append(r["chat_id"])
        latest[(r["chat_id"], r["id"])] = r  # a message changed twice in one read: its last reading
        scanned = r["seq"]
    chats = {chat_id: store.get_chat(chat_id) for chat_id in order}
    order = [c for c in order if app._history_open(c, chats[c])]
    mutes, waiting, asked = app._archive_mutes([c for c in order if views.chat_kind(chats[c]) == "group"], epoch)
    if waiting:
        # a group whose mute state is not known yet: its changes and every later one wait for a later read
        cut = min(r["seq"] for r in rows if r["chat_id"] in waiting)
        latest = {k: r for k, r in latest.items() if r["seq"] < cut}
        scanned = min(scanned, cut - 1)
        more = asked
    me = app.me_name()
    handle = app.platform.handle_kind
    out = []
    for chat_id in order:
        chat = chats[chat_id]
        msgs = []
        for (cid, mid), r in latest.items():
            if cid != chat_id:
                continue
            row = store.message(chat_id, mid)
            if row is None or views.is_system(row) or not views.has_content(row) or row.get("blocked"):
                continue
            msgs.append((row, r))
        if not msgs:
            continue
        msgs.sort(key=lambda x: (x[0].get("at") or 0, x[0]["position"]))
        app.mark_senders([row for row, _ in msgs])
        lines = []
        for row, r in msgs:
            line = views.archive_message(row, me, handle)
            line["reactions"] = wire(r["reactions"])
            line["reactions_updated"] = True
            lines.append(line)
        info = views.archive_chat(chat, chat_id)
        if chat_id in mutes:
            info["muted"] = mutes[chat_id]
        out.append({"chat": info, "messages": lines})
    return out, scanned, more

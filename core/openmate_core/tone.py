"""Persona's tone cards for what /agent and 自动代答 write as the user (docs/assistant/tone-cards.md, "What a Lark
channel extension calls"; style.resolve under the scope style.read, nwverse/persona#28422). Before a request's prompt is
made, the place it answers at is resolved once: surface channel_reply, the platform's channel, audience contact (a
direct chat) or group, the conversation and (a direct chat) the other person, and the signals the service told about
the chat (its shape, its members, its reach). The answer's block goes last in the prompt as it is; its card's id and
version go with each reply into the sent-as-user ledger (sent.record's tone_card, tone_card_version, #28377, #29055).

Only on a platform that says so (Platform.tone_channel: Feishu), and only against a hub that lists `style_cards`. No
card, a refused, failed or late call: no block, and the prompt is what it was without any of this."""

from __future__ import annotations

import datetime as _dt
import logging
import re
import threading
import unicodedata
from typing import Any, Callable, Dict, Iterable, Optional

log = logging.getLogger("openmate.tone")

CAPABILITY = "style_cards"  # hub.capabilities: this hub answers style.resolve
RESOLVE_TIMEOUT = 3.0  # one style.resolve
FACTS_TIMEOUT = 2.0  # the chat's record, when it has to be read from the service
DAYS_TIMEOUT = 4.0  # counting the owner's days
DAYS_MESSAGES = 400  # …over this many of the chat's newest messages at most
DAYS_WINDOW = 30  # …of the last 30 days
DAYS_FILL = 200  # …reading at most this many older ones from the service when the store holds too few
FAMILIAR_DAYS = 3  # this many days make a chat familiar: more read from the service would change nothing
SMALL_GROUP = 10  # a group of at most this many members can be familiar (tone-cards.md "Setting")
ID_BYTES = 256  # StyleConversation, StyleContact
CARD_ID_MOST = 64  # StyleCardID
VERSION_MOST = 9007199254740991  # sent.record's tone_card_version
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # what agents.control refuses in a message (as agent.py's)
BLOCK_MOST = 12000  # a block longer than this is not put into a prompt (PROMPT_MOST is 30000)


def _plain(s: str) -> bool:
    """No control, format (a bidirectional override, a zero-width character), line or paragraph separator, or
    variation selector character."""
    for ch in s:
        if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Cs"):
            return False
        o = ord(ch)
        if 0xFE00 <= o <= 0xFE0F or 0xE0100 <= o <= 0xE01EF or 0x180B <= o <= 0x180F:
            return False
    return True


def place_id(channel: str, value: Any) -> str:
    """"<channel>:<id>" for a conversation or a contact; "" for an id that is empty or cannot be said (it is left
    out, and the rest of the place is asked as it is)."""
    v = value if isinstance(value, str) else ""
    if not v or v != v.strip() or not _plain(v):
        return ""
    out = "%s:%s" % (channel, v)
    return out if len(out.encode("utf-8")) <= ID_BYTES else ""


def place(channel: str, chat: Optional[dict], chat_id: str, contact: str = "", reach: str = "") -> dict:
    """style.resolve's params for a reply in this chat. chat: its record (kind, topic, members), None when unknown: the
    shape is then left out, and Persona takes the formal setting."""
    kind = (chat or {}).get("kind") or ""
    direct = kind == "dm"
    out: Dict[str, Any] = {"surface": "channel_reply", "channel": channel, "audience": "contact" if direct else "group"}
    conv = place_id(channel, chat_id)
    if conv:
        out["conversation"] = conv
    who = place_id(channel, contact) if direct else ""
    if who:
        out["contact"] = who
    signals: Dict[str, Any] = {}
    if direct:
        signals["chat"] = "direct"
    elif kind == "group":
        signals["chat"] = "topic" if (chat or {}).get("topic") else "group"
        try:
            members = int((chat or {}).get("members") or 0)
        except (TypeError, ValueError):
            members = 0
        if members > 0:
            signals["members"] = members
    if reach in ("internal", "external"):
        signals["reach"] = reach
    if signals:
        out["signals"] = signals
    return out


def card_of(res: Any) -> Optional[dict]:
    """What a resolution says to write with: {"block", "id", "version"} (the block without the control characters a
    message cannot carry; "" and 0 for an id or a version the ledger could not keep), None when no card applies."""
    if not isinstance(res, dict):
        return None
    block = res.get("block")
    if not isinstance(block, str) or len(block) > BLOCK_MOST:
        return None
    block = _CONTROL.sub("", block).strip()  # as it can go into a message: one with nothing left is no card
    if not block:
        return None
    card = res.get("card") if isinstance(res.get("card"), dict) else {}
    cid = card.get("id")
    if not (isinstance(cid, str) and 0 < len(cid) <= CARD_ID_MOST and cid == cid.strip() and _plain(cid)):
        cid = ""
    version = card.get("version")
    if not (cid and isinstance(version, int) and not isinstance(version, bool) and 1 <= version <= VERSION_MOST):
        version = 0
    return {"block": block, "id": cid, "version": version}


def wants_days(res: Any, params: dict) -> bool:
    """Whether the owner's days could change the answer: cards exist (revision > 0), neither this conversation nor
    this person has a card of its own, the place is not familiar yet, and it could be (an internal direct chat, or an
    internal group of at most 10)."""
    if not isinstance(res, dict):
        return False
    try:
        if int(res.get("revision") or 0) <= 0:
            return False
    except (TypeError, ValueError):
        return False
    if res.get("level") in ("conversation", "contact") or res.get("setting") == "familiar":
        return False
    s = params.get("signals") or {}
    if s.get("reach") != "internal":
        return False
    if s.get("chat") == "direct":
        return True
    return s.get("chat") in ("group", "topic") and 0 < int(s.get("members") or 0) <= SMALL_GROUP


def owner_days(rows: Iterable[dict], now: float, tz, skip: Callable[[dict], bool]) -> int:
    """The distinct days (in tz) of the last 30 on which the owner wrote one of rows by hand (skip: what was not)."""
    days = set()
    for r in rows:
        at = float(r.get("at") or 0)
        if not r.get("mine") or at <= now - DAYS_WINDOW * 86400 or at > now + 300 or skip(r):
            continue
        d = _dt.datetime.fromtimestamp(at, tz) if tz is not None else _dt.datetime.fromtimestamp(at)
        days.add(d.date())
    return min(len(days), DAYS_WINDOW)


def within(seconds: float, fn: Callable[[], Any], name: str = "openmate-tone") -> tuple:
    """(True, fn()) when fn answered in time; (False, None) when it was late or raised (it is left to end alone)."""
    box: list = []

    def run() -> None:
        try:
            box.append(fn())
        except Exception as e:  # a read that failed is a signal not known
            log.info("a tone card's signal could not be read (%s)", getattr(e, "kind", "") or type(e).__name__)

    t = threading.Thread(target=run, name=name, daemon=True)
    t.start()
    t.join(max(0.0, seconds))
    return (True, box[0]) if box else (False, None)

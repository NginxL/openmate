"""What the store's rows become on the wire: inbox things, thread pages, archive batches, and chat log lines for
models. Pure functions of rows; the app supplies the store and its settings."""

from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .textutil import display_text, local_stamp, one_line, rfc3339

SYSTEM = "SYSTEM"
LABELS = {"dm": "私聊", "mention": "@我", "group": "群消息", "bot": "机器人消息"}


def is_system(row: dict) -> bool:
    return (row.get("type") or "").upper() == SYSTEM


def text_of(row: dict) -> str:
    return display_text(row.get("type") or "", row.get("text") or "", row.get("media") or [])


def has_content(row: dict) -> bool:
    return bool((row.get("text") or "").strip() or row.get("media"))


UNREADABLE = "［这条消息的正文读不到，请在%s里看］"  # (the platform's name)
UNREADABLE_AFTER = 600.0  # …once this long after it came (the re-reads of an empty message had their turns)


def unreadable(row: dict, dm: bool, now: float, ripening: Optional[List[float]] = None) -> bool:
    """Someone else's @ of the user, or a direct message, that is a text or a rich text whose body could not be read
    (the service sent none: 111 such rows on 2026-12-14), UNREADABLE_AFTER after it came: an Inbox thing shows it as a
    placeholder line (UNREADABLE, naming the platform) instead of leaving the whole thing out, as it did for a thread
    with nothing else in it. The archive never takes it (it reads the store's rows, not these). When it is not that
    old yet, the time it will be goes into ripening (the Inbox's cache is kept only till then)."""
    if (row.get("mine") or is_system(row) or has_content(row) or row.get("blocked")
            or (row.get("type") or "").upper() not in ("TEXT", "POST") or not (dm or row.get("at_me"))):
        return False
    came = float(row.get("received") or row.get("at") or 0)
    if now - came >= UNREADABLE_AFTER:
        return True
    if ripening is not None:
        ripening.append(came + UNREADABLE_AFTER)
    return False


def sender_of(row: dict, me: str) -> str:
    if row.get("mine"):
        return me or "我"
    return row.get("sender_name") or row.get("sender_id") or "未知"


def chat_name(chat: Optional[dict], chat_id: str) -> str:
    if chat and chat.get("name"):
        return chat["name"]
    return chat_id


MUTED_WHY = "规则：这个群在飞书里设了消息免打扰，没有 @我"  # a muted group's chatter, handed done "read"


def chat_kind(chat: Optional[dict]) -> str:
    return "dm" if chat and chat.get("kind") == "dm" else "group"


def known_kind(chat: Optional[dict], chat_id: str) -> str:
    """"dm" or "group" when the store surely knows the chat's kind, else "": a chat a message was stored in before its
    details could be read is a "group" with no name (as ConnectorApp.ingest asks again: no name, or the id as one)."""
    if not chat:
        return ""
    if chat.get("kind") == "dm":
        return "dm"
    name = str(chat.get("name") or "")
    if chat.get("kind") == "group" and ((name and name != chat_id) or int(chat.get("members") or 0) > 0
                                        or chat.get("topic")):
        return "group"
    return ""


def main_stream(rows: List[dict]) -> List[dict]:
    """Those of these rows that have a place in the chat's main stream. A reply read inside a thread has none (Feishu
    gives it a position below zero): it sorts before all of them, is no place to read older ones from, and does not
    stand for one of them in a count."""
    return [r for r in rows if int(r.get("position") or 0) > 0]


def log_line(row: dict, tz, me: str = "我", mark: str = "", media_tool: str = "") -> str:
    """"MM-DD HH:MM name: text" (mine as me), for triage context and /agent context. With media_tool, a message with
    a picture or file that can be fetched says how to see it ("[图片]（看图：matefeishu_media message=…）": the tool's
    own argument)."""
    who = "我" if row.get("mine") else sender_of(row, me)
    if row.get("sender_kind") == "bot":  # sender_kinds: a program's line says so
        who += "（机器人）"
    text = text_of(row).replace("\r", "")
    line = "%s %s: %s" % (local_stamp(row.get("at") or 0, tz), who, text)
    return line + media_hint(row, media_tool) + mark


_MEDIA_VERBS = {"image": "看图", "sticker": "看图", "video": "下载视频", "voice": "下载语音", "file": "下载文件"}


def media_hint(row: dict, media_tool: str) -> str:
    """"（看图：<tool> message=…）" for a message whose picture or file the tool can fetch; "" otherwise."""
    if not media_tool or row.get("blocked"):
        return ""
    kinds = [str(m.get("kind") or "") for m in row.get("media") or [] if isinstance(m, dict) and m.get("ref")]
    if not kinds:
        return ""
    verb = _MEDIA_VERBS.get(kinds[0], "下载附件") if len(set(kinds)) == 1 else "看图片和文件"
    return "（%s：%s message=%s）" % (verb, media_tool, row.get("id") or "")


def where(platform: str, chat: Optional[dict], chat_id: str) -> str:
    name = chat_name(chat, chat_id)
    if chat_kind(chat) == "dm":
        return "%s私聊「%s」" % (platform, name)
    members = (chat or {}).get("members") or 0
    return "%s群「%s」%s" % (platform, name, "（%d 人）" % members if members else "")


def reply_target(platform: str, chat: Optional[dict], chat_id: str, topic: bool = False) -> str:
    name = chat_name(chat, chat_id)
    if chat_kind(chat) == "dm":
        return "以你的身份发到%s私聊「%s」（对方能看到）" % (platform, name)
    if topic:
        return "以你的身份回复到%s群「%s」的这个话题（群里的人都能看到）" % (platform, name)
    return "以你的身份发到%s群「%s」（群里的人都能看到）" % (platform, name)


STRICT_OWN_REPLY_ORIGINS = frozenset(("live_new", "messaging_manual"))


def strict_own_reply_settles(row: dict) -> bool:
    """Strict own-reply settlement rule for external backends:
    ONLY mine=True with first_origin in ('live_new', 'messaging_manual') and normal security state
    may settle an Inbox item or need. agent_echo, history_backfill, edit_update, local_placeholder,
    unconfirmed, and rows without a recorded origin NEVER settle."""
    return (
        bool(row.get("mine"))
        and str(row.get("first_origin") or "") in STRICT_OWN_REPLY_ORIGINS
        and str(row.get("security_state") or "normal") == "normal"
    )


def unanswered_run(rows: List[dict], *, can_settle: Optional[Callable[[dict], bool]] = None) -> List[dict]:
    """The trailing run of other people's messages (after my last settling reply)."""
    if can_settle is None:
        i = len(rows)
        while i > 0 and not rows[i - 1].get("mine"):
            i -= 1
        return rows[i:]
    last_settle = -1
    for idx in range(len(rows) - 1, -1, -1):
        r = rows[idx]
        if r.get("mine") and can_settle(r):
            last_settle = idx
            break
    return [r for r in rows[last_settle + 1:] if not r.get("mine")]


PRIVATE_PREVIEW = "（这个私聊设置为不交给收件箱 AI：内容不在这里，打开会话查看）"


SENDER_KINDS = {"self": "本人", "other": "他人", "bot": "机器人"}  # sender_kinds: row["sender_kind"] (app.mark_senders)
OWNER_REPLY_MOST = 1000  # the user's reply handed to the hub as evidence (owner_response), cut to this
LAST_TEXT_MOST = 4000  # the newest message's full text handed to the hub for its watch rules (last_text), cut to this


def inbox_thing(chat: dict, rows: List[dict], *, platform: str, tz, me: str, rules: str, can_reply: bool,
                context_lines: int = 8, root: str = "", lead: Optional[dict] = None, mute: str = "",
                triage: bool = False, private: bool = False,
                reactions: Optional[Dict[str, str]] = None, evidence: bool = False,
                reads: Optional[set] = None, mine_in_chat: Sequence[dict] = (),
                wants: Optional[List[Tuple[str, str]]] = None, now: Optional[float] = None,
                ripening: Optional[List[float]] = None, last_text: bool = False,
                read_state: Optional[dict] = None, bot: bool = False,
                can_settle: Optional[Callable[[dict], bool]] = None,
                allow_read_pos: bool = True, allow_done_mark: bool = True) -> Optional[dict]:
    """One thing for a chat from its recent rows (oldest first), or None when there is nothing to show.

    read_state (Platform.read_states; larkx 0.5.0): where the account stands in the chat in the service's own client
    (Store.read_states): a thing of the chat's main stream whose newest line it read there, or put in 完成 after, is
    handed done "read" (read, the hub does not open it again). bot (inbox_bot_kind, off by default; larkx 0.6.0): a
    direct chat with a program (a bot, an app): its thing is kind "bot", tier fyi (for reference, no model).

    last_text (Platform.inbox_last_text; larkx #1774): a thing not answered yet whose newest message has words carries
    them in full as last_text (at most LAST_TEXT_MOST), for the hub's watch rules: the preview is 200 characters. Only
    the newest message's (the context has the others: matching them would match every later reply again), never a
    private chat's (no words of it leave), never a placeholder for a body that could not be read.

    root: the rows are one topic's of a group (inbox_things): the thing is that topic's ("<chat>:<root>"), its context,
    done state and reply that topic's; lead: the topic's root message when it is the chat's own item's (an ordinary
    group: the root was said in the main stream), shown first in the context and not counted as the topic's.
    mute: the group's mute state ("muted", "normal", "unknown" or "": not asked). A muted group's thing that does not
    @ the user is handed over as already done (read: Persona's own muted items are), and in one that does, what came
    after the user's @ is not what it is about. triage: the user listed the group for AI triage (setting
    inbox_triage_chats): its messages without an @ go to the triage model too, muted or not. private: the user listed
    the direct chat as one not handed to the Inbox's AI (setting inbox_private_dms): its tier is the rule's and no
    words of it are in the thing (preview, context): no model reads them. reactions: {message id: type} of the user's
    own reactions (the done check's read): what the user did after the newest messages goes to the hub as evidence
    (owner_response, larkx #1603): the user's reply itself on a replied thing, else the user's reaction on its newest
    message; the hub decides what it means. Only with
    evidence (Platform.owner_response). reads (inbox_read_reply; None: off): the messages of the chat the service said
    the user has read; mine_in_chat: the user's own rows of the whole chat (its other topics and main stream too). A
    direct chat's or an @'s thing whose newest line, someone else's, the user has read and then spoke after in the
    same chat elsewhere hands that as the user's reply (owner_response, no done: the hub decides); one not known read
    yet goes into wants ((chat id, message id): the service is asked, Backend.my_reads). now, ripening: an @ or a
    direct message whose body could not be read is a placeholder line once it is old enough (unreadable)."""
    chat_id = chat["id"]
    kind_dm = chat_kind(chat) == "dm"
    now = time.time() if now is None else now
    msgs = [r if has_content(r) else dict(r, text=UNREADABLE % platform) for r in rows
            if not is_system(r) and (has_content(r) or unreadable(r, kind_dm, now, ripening))]
    if not msgs:
        return None
    run = unanswered_run(msgs, can_settle=can_settle)
    done = ""
    last_settle = len(msgs) - 1
    if run:
        latest = run[-1]
        considered = run
    elif can_settle is None:
        # I spoke last: the thread is over, if anyone had said anything before me.
        mine_from = len(msgs)
        while mine_from > 0 and msgs[mine_from - 1].get("mine"):
            mine_from -= 1
        considered = unanswered_run(msgs[:mine_from])
        if not considered:
            return None
        latest = msgs[-1]
        done = "replied"
    else:
        last_settle = -1
        for idx in range(len(msgs) - 1, -1, -1):
            if msgs[idx].get("mine") and can_settle(msgs[idx]):
                last_settle = idx
                break
        if last_settle < 0:
            return None
        mine_from = last_settle
        while mine_from > 0 and msgs[mine_from - 1].get("mine"):
            mine_from -= 1
        considered = unanswered_run(msgs[:mine_from], can_settle=can_settle)
        if not considered:
            return None
        latest = msgs[last_settle]
        done = "replied"
    if kind_dm:
        kind = "bot" if bot and not private else "dm"
    elif any(r.get("at_me") for r in considered):
        kind = "mention"
    else:
        kind = "group"
    muted = mute == "muted" and not triage and not kind_dm and not private
    if muted and kind == "group" and not done:
        done = "read"  # muted in the service: nothing to do (still archived)
    elif muted and kind == "mention" and not done:
        # muted: the @ of the user is the thing, not the chatter after it
        latest = [r for r in considered if r.get("at_me")][-1]
    read_there = ""
    if not done and not root and read_covers(read_state, latest,
                                             allow_read_pos=allow_read_pos, allow_done_mark=allow_done_mark):
        done = read_there = "read"
    name = chat_name(chat, chat_id)
    head = where(platform, chat, chat_id)
    if root:
        head += "的一个话题（根消息 id=%s）" % root
    hidden = private  # (listed by its id: whatever kind it was kept as)
    lines = [head]
    if hidden:
        lines.append(PRIVATE_PREVIEW)
    else:
        if lead is not None and has_content(lead) and not is_system(lead):
            lines.append(log_line(lead, tz, me) + "（话题的根消息）")
        upto = msgs.index(latest) + 1 if latest in msgs else len(msgs)
        shown = msgs[:upto][-context_lines:]
        lines += [log_line(r, tz, me) for r in shown]
    thing = {
        "thread": "%s:%s" % (chat_id, root) if root else chat_id,
        "kind": kind,
        "label": LABELS[kind],
        "title": name,
        "sender": sender_of(latest, me),
        "preview": PRIVATE_PREVIEW if hidden else one_line(text_of(latest), 200),
        "context": "\n".join(lines),
        "at": rfc3339(latest.get("at") or 0),
        "last": latest["id"],
    }
    if last_text and not hidden and done != "replied" and str(latest.get("text") or "").strip() \
            and latest["text"] != UNREADABLE % platform:
        thing["last_text"] = str(latest["text"])[:LAST_TEXT_MOST]
    if can_reply:
        thing["reply_to"] = reply_target(platform, chat, chat_id, topic=bool(root))
        thing["can_reply"] = True
    if hidden:
        thing["tier"] = "action"
        thing["why"] = "规则：这个私聊设置为不交给收件箱 AI（不调用模型）"
    elif kind == "bot":
        thing["tier"] = "fyi"
        thing["why"] = "规则：机器人或应用的会话，归为仅供参考（不调用模型）"
    elif kind == "group":
        if triage:
            # sorted by the model with the user's rules; the rule's tier only where the model cannot be asked
            thing["extra"] = {"rule_tier": "noise"}
        else:
            thing["tier"] = "noise"
            thing["why"] = "规则：群消息没有 @我，直接归为噪音（不调用模型）"
    if read_there:
        thing["done"] = "read"
        by_pos = allow_read_pos and int(read_state.get("read_position") or 0) >= int(latest.get("position") or 0)
        thing["why"] = "在%s里已读" % platform if by_pos else "在%s里标了完成" % platform
    elif done == "read":
        thing["done"] = "read"
        thing["why"] = MUTED_WHY
    elif done:
        thing["done"] = done
        thing["why"] = "我已经回复"
    later: List[dict] = []
    if not done and evidence and reads is not None and kind in ("dm", "mention") and not hidden \
            and not latest.get("mine"):
        # inbox_read_reply: the user's own lines in the same chat after the newest line (elsewhere in it: here they
        # would have made it replied), that line read as the service says
        after = float(latest.get("at") or 0)
        later = sorted((r for r in mine_in_chat if float(r.get("at") or 0) > after and r not in msgs
                        and not is_system(r) and has_content(r)
                        and (can_settle is None or can_settle(r))), key=_place)
        if later and latest["id"] not in reads:
            if wants is not None:
                wants.append((chat_id, latest["id"]))
            later = []
    if done == "replied" and evidence:
        # (only what the context shows: the evidence never carries more of a chat's words than the thing does)
        mine = [r for r in msgs[mine_from:last_settle + 1] if not hidden and r in shown
                and (can_settle is None or can_settle(r))]
        reply = {"kind": "reply", "at": rfc3339(latest.get("at") or 0), "position": latest["id"],
                 "text": "" if hidden else "\n".join(text_of(r) for r in mine if text_of(r))[:OWNER_REPLY_MOST]}
        if latest.get("parent_id"):
            reply["on"] = latest["parent_id"]
        thing["owner_response"] = reply
    elif later:
        thing["owner_response"] = {"kind": "reply", "at": rfc3339(later[-1].get("at") or 0), "position": later[-1]["id"],
                                   "text": "\n".join(text_of(r) for r in later if text_of(r))[:OWNER_REPLY_MOST],
                                   "on": latest["id"]}
    elif not done and reactions and evidence and latest["id"] in reactions:
        # (the done check reads the reactions on a thing's newest message only: an older one's would be stale)
        kind_of = reactions[latest["id"]]
        thing["owner_response"] = {"kind": "reaction", "reaction": kind_of, "on": latest["id"],
                                   "position": "reaction:%s:%s" % (latest["id"], kind_of)}
    tags = [{"key": "chat", "value": chat_id, "name": name}]
    last_other = latest if not latest.get("mine") else considered[-1]  # (a muted group's @: its sender)
    if last_other.get("sender_id"):
        tags.append({"key": "sender", "value": last_other["sender_id"], "name": sender_of(last_other, me)})
    if last_other.get("sender_kind") in SENDER_KINDS:  # sender_kinds: who wrote it (a tag rules may name)
        tags.append({"key": "sender_kind", "value": last_other["sender_kind"],
                     "name": SENDER_KINDS[last_other["sender_kind"]]})
    thing["tags"] = tags
    if rules:
        thing["rules"] = rules[:4000]
    return thing


def read_covers(state: Optional[dict], latest: dict, *,
                allow_read_pos: bool = True, allow_done_mark: bool = True) -> bool:
    """The account read this main-stream line in the service's own client (its chat's read position past the line's
    position), or put the chat in 完成 after the line came (Store.read_states' done_at). A line in a topic, or one
    without a position, never: the read position is the main stream's."""
    pos = int(latest.get("position") or 0)
    if not state or latest.get("root_id") or pos <= 0:
        return False
    if allow_read_pos and int(state.get("read_position") or 0) >= pos:
        return True
    if allow_done_mark:
        done = float(state.get("done_at") or 0)
        return done > 0 and done >= float(latest.get("at") or 0)
    return False


def _place(r: dict) -> tuple:
    """A row's place in its chat: its position, then when it was said (a thread's replies may share a position), then
    when it was kept."""
    return (int(r.get("position") or 0), float(r.get("at") or 0), int(r.get("seq") or 0))


place = _place  # (Store.inbox_rows_many's order)


def inbox_things(chat: dict, rows: List[dict], *, topics: bool = False, since: float = 0.0, until: float = 0.0,
                 topic_times: Optional[Dict[str, float]] = None, **kw) -> List[dict]:
    """The chat's things from its recent rows (oldest first): one for the chat (inbox_thing), or, with topics, in a
    group one for each topic its rows are in besides the chat's own.

    A group in topic mode (chat.topic: every message opens a topic or replies in one) has a thing per topic, its root
    and replies. In an ordinary group a topic's thing is its replies (the root above them, for context): the root was
    said in the main stream, so it stays the chat's own thing's, and the user's own replies in a topic whose root is
    there end that thing as well (it asked, the user answered where it was asked). A topic whose last line is older
    than since is left out. until: when topics became items of their own; a topic group's lines said before it were
    its one item, which is handed over done (with those lines only, so it stays that one item).
    topic_times, when provided, records the cutoff timestamp for each topic item returned."""
    can_settle = kw.get("can_settle")
    if kw.get("reads") is not None:  # inbox_read_reply: the user's own lines anywhere in the chat
        kw["mine_in_chat"] = [r for r in rows if r.get("mine") and (can_settle is None or can_settle(r))]
    if not topics or chat_kind(chat) == "dm":
        thing = inbox_thing(chat, rows, **kw)
        return [thing] if thing is not None else []
    topic_mode = bool(chat.get("topic"))
    scopes = inbox_scopes(chat, rows, topics=True, can_settle=can_settle)
    _, main, _, _ = scopes[0]
    out = []
    if not topic_mode:
        thing = inbox_thing(chat, main, **kw)  # (with the user's own replies in its topics)
        if thing is not None:
            out.append(thing)
    else:
        before = [r for r in sorted(rows, key=_place) if float(r.get("at") or 0) <= until] if until else []
        old = inbox_thing(chat, before, **kw) if before and not main else None
        if old is not None:  # the one item a version before this one kept for the whole group: ended
            if not old.get("done"):
                old["done"], old["why"] = "read", "规则：这个群的消息现在按话题各成一条"
            out.append(old)
        if main:  # (a topic group's line outside any topic: the chat's own)
            thing = inbox_thing(chat, main, **kw)
            if thing is not None:
                out.append(thing)
    for root, part, lead, latest_at in scopes[1:]:
        if latest_at < since:
            continue
        thing = inbox_thing(chat, part, root=root, lead=lead, **kw)
        if thing is not None:
            out.append(thing)
            if topic_times is not None:
                topic_times[thing["thread"]] = latest_at
    return out


def inbox_scopes(chat: dict, rows: List[dict], *, topics: bool = False,
                 can_settle: Optional[Callable[[dict], bool]] = None) -> List[Tuple[str, List[dict], Optional[dict],
                                                                                    float]]:
    """The lines each of a chat's Inbox things is made of, as inbox_things splits them: [(root, rows, lead,
    latest_at)], the chat's own first (root ""), rows oldest first. Without topics, or in a direct chat, the chat's
    own alone, all its rows. In an ordinary group the chat's own also takes the user's own replies in the topics of its
    lines, and a topic's are its replies (lead: its root, above them for context; a topic with no reply is none); in a
    group in topic mode every line outside a topic opens one."""
    if not topics or chat_kind(chat) == "dm":
        return [("", list(rows), None, max((float(r.get("at") or 0) for r in rows), default=0.0))]
    rows = sorted(rows, key=_place)
    topic_mode = bool(chat.get("topic"))
    split: Dict[str, List[dict]] = {}
    for r in rows:
        key = str(r.get("root_id") or "") or (str(r.get("id") or "") if topic_mode else "")
        split.setdefault(key, []).append(r)
    main = split.pop("", [])
    if not topic_mode:
        ids = {str(r.get("id") or "") for r in main}
        answered = [r for key, part in split.items() if key in ids for r in part
                    if r.get("mine") and (can_settle is None or can_settle(r))]
        main = sorted(main + answered, key=_place)
    out: List[Tuple[str, List[dict], Optional[dict], float]] = [
        ("", main, None, max((float(r.get("at") or 0) for r in main), default=0.0))]
    by_id = {str(r.get("id") or ""): r for r in rows}
    for root, part in split.items():
        latest_at = max(float(r.get("at") or 0) for r in part)  # (a root kept with its own id as its root: counted)
        lead = None
        if not topic_mode:
            part = [r for r in part if str(r.get("id") or "") != root]
            lead = by_id.get(root)
            if not part:
                continue
        out.append((root, part, lead, latest_at))
    return out


def media_list(row: dict) -> List[dict]:
    out = []
    for m in row.get("media") or []:
        kind = m.get("kind") or "file"
        if kind not in ("image", "sticker", "video", "voice", "file"):
            kind = "file"
        d = {"kind": kind}
        for k in ("ref", "mime", "name", "size", "width", "height"):
            if m.get(k):
                d[k] = m[k]
        out.append(d)
    return out


def thread_message(row: dict, me: str, parent: Optional[dict], markdown: str = "") -> dict:
    event = is_system(row)
    out = {
        "id": row["id"],
        "at": rfc3339(row.get("at") or 0),
        "sender": {"name": "系统" if event else sender_of(row, me)},
    }
    if row.get("sender_id") and not event:
        out["sender"]["id"] = row["sender_id"]
    if row.get("mine"):
        out["mine"] = True
    if row.get("sender_kind") and not event:  # sender_kinds: "self", "other" or "bot"
        out["sender_kind"] = row["sender_kind"]
    if event:
        out["event"] = True
    text = row.get("text") or ""
    media = media_list(row)
    if not text.strip() and not media:
        text = text_of(row)
    if markdown and markdown.strip() and not row.get("blocked") and not event:
        out["text"], out["format"] = markdown, "markdown"  # (safe: richmd escapes every word)
    elif text:
        out["text"] = text
    if media:
        out["media"] = media
    if row.get("parent_id"):
        quote = {"id": row["parent_id"]}
        if parent:
            quote["from"] = sender_of(parent, me)
            quote["text"] = one_line(text_of(parent), 120)
        out["reply_to"] = quote
    return out


def archive_message(row: dict, me: str, handle_kind: str) -> dict:
    out = {
        "id": row["id"],
        "position": str(row["position"]),
        "type": (row.get("type") or "TEXT").upper(),
        "text": row.get("text") or "",
        "at": rfc3339(row.get("at") or 0),
    }
    if not out["text"].strip():
        out["text"] = text_of(row)
    if row.get("sender_id"):
        out["sender_id"] = row["sender_id"]
    name = sender_of(row, me)
    if name:
        out["sender_name"] = name
    if row.get("mine"):
        out["mine"] = True
    if row.get("sender_kind"):  # sender_kinds: "self", "other" or "bot"
        out["sender_kind"] = row["sender_kind"]
    if row.get("at_me"):
        out["mentioned"] = True
    if row.get("at_all"):
        out["mentioned_all"] = True
    # a sticker's picture is not offered: the line keeps "[表情]", and the knowledge base downloads no emoji (most of
    # the bytes a chat archive held, and nothing anyone looks up)
    refs = [m.get("ref") for m in row.get("media") or [] if m.get("ref") and m.get("kind") != "sticker"]
    if refs:
        out["media"] = refs
    if row.get("sender_id") and handle_kind:
        out["sender_handles"] = [{"kind": handle_kind, "value": row["sender_id"]}]
    return out


def archive_chat(chat: Optional[dict], chat_id: str) -> Dict:
    out = {"id": chat_id, "name": chat_name(chat, chat_id), "kind": chat_kind(chat)}
    if chat:
        if chat.get("topic"):
            out["topic"] = True
        if chat.get("muted"):
            out["muted"] = True
        if chat.get("last_at"):
            out["updated_at"] = rfc3339(chat["last_at"])
    return out

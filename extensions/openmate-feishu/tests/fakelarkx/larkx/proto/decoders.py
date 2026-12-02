import json

MSG_TYPE_NAMES = {0: "UNKNOWN", 2: "POST", 3: "FILE", 4: "TEXT", 5: "IMAGE", 6: "SYSTEM", 7: "AUDIO", 10: "STICKER",
                  11: "MERGE_FORWARD", 12: "CALENDAR", 14: "CARD", 15: "MEDIA", 16: "SHARE_CALENDAR_EVENT",
                  18: "GENERAL_CALENDAR", 9: "SHARE_GROUP_CHAT", 24: "TODO"}


def enum_to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def is_thread_chat(chat_info):
    return enum_to_int(chat_info.get("chatMode", 0)) in (2, 3) or enum_to_int(chat_info.get("type", 0)) == 3


def extract_rich_text(rich):
    dic = (rich.get("elements") or {}).get("dictionary") or {}
    return "".join(dic[k].get("_text", "") for k in rich.get("elementIds") or [] if k in dic)


def parse_ws_frame(raw):
    d = json.loads(raw.decode("utf-8"))
    packet = {"cmd": d.get("cmd")}
    if d.get("sid") is not None:
        packet["sid"] = d["sid"]
    if d.get("payload") is not None:
        packet["payload"] = d["payload"].encode("latin-1")
    return {}, packet


def decode_push_messages(raw):
    from .._fake import STATE

    return [dict(m) for m in STATE.pushed[json.loads(raw.decode("utf-8"))["pushed"]]]


def decode_message_content(message_type, content_bytes):
    """The fake: a message entity's content is the JSON of its content_data (what the real one decodes from protobuf)."""
    try:
        d = json.loads(bytes(content_bytes or b"{}").decode("utf-8"))
    except ValueError:
        return ("[解析失败]", None)
    return ("", d if isinstance(d, dict) else None)


def resolve_scope(msg_id, msg_type, chat_type, root_id, thread_id, thread_chat=False):
    """As the real one (LarkAgentX's anchor: the thread's id, else its root)."""
    if chat_type == 1:
        return ("chat", "")
    if root_id and root_id != "0":
        return ("topic", thread_id or root_id)
    if (thread_chat or chat_type == 3) and msg_type != 6:
        return ("topic", msg_id or "")
    return ("chat", "")

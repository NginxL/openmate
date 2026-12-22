"""Persona's Messages page for Feishu (openmate_feishu/messaging.py, the source "matefeishu"): the real program over
the harness (the fixture backend, a fake hub), asked on its own Unix socket as the hub forwards the apps' requests, every
answer checked against Persona's messaging schema (persona_messaging.schema.json, a copy of nwverse/persona
schema/extension/messaging.schema.json at 2828def3d3, MIT) as the hub checks it."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import http.client
import json
import os
import re
import shutil
import socket
import struct
import tempfile
import time
import unittest
import zlib
from unittest.mock import patch

from harness import Harness, wait_until

from openmate_core.backend import Chat, SendRejected  # noqa: E402
from openmate_feishu import messaging  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "persona_messaging.schema.json"), encoding="utf-8") as _f:
    DEFS = json.load(_f)["$defs"]
PREFIX = "/api/v1/messaging/matefeishu/"
PHONE = {"X-Persona-Role": "full", "X-Persona-Device": "dev_example_phone"}
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})")


def schema_errors(value, name: str) -> list:
    """Where value does not fit the schema's $defs[name] (a JSON Schema subset: what this schema uses)."""
    errs: list = []
    _check(value, {"$ref": "#/$defs/" + name}, "$", errs)
    return errs


def _check(x, sch: dict, path: str, errs: list) -> None:
    if "$ref" in sch:
        ref = sch["$ref"]
        if not ref.startswith("#/$defs/"):
            errs.append("%s: reaches %s (another schema, never sent by this source)" % (path, ref))
            return
        _check(x, DEFS[ref[len("#/$defs/"):]], path, errs)
        return
    if "const" in sch and x != sch["const"]:
        errs.append("%s: %r is not %r" % (path, x, sch["const"]))
    if "enum" in sch and x not in sch["enum"]:
        errs.append("%s: %r not in %r" % (path, x, sch["enum"]))
    t = sch.get("type")
    if t is not None:
        ok = {"object": isinstance(x, dict), "array": isinstance(x, list), "string": isinstance(x, str),
              "boolean": isinstance(x, bool), "null": x is None,
              "integer": isinstance(x, int) and not isinstance(x, bool),
              "number": isinstance(x, (int, float)) and not isinstance(x, bool)}
        if not any(ok[k] for k in (t if isinstance(t, list) else [t])):
            errs.append("%s: %r is not of type %s" % (path, x, t))
            return
    if "oneOf" in sch:
        disc = sch.get("x-discriminator")
        if disc and isinstance(x, dict):
            branches = [b for b in sch["oneOf"]
                        if DEFS[b["$ref"][len("#/$defs/"):]].get("properties", {}).get(disc, {}).get("const") == x.get(disc)]
            if len(branches) != 1:
                errs.append("%s: %s %r matches %d kinds" % (path, disc, x.get(disc), len(branches)))
            else:
                _check(x, branches[0], path, errs)
        else:
            fits = 0
            for b in sch["oneOf"]:
                e: list = []
                _check(x, b, path, e)
                fits += not e
            if fits != 1:
                errs.append("%s: fits %d of oneOf" % (path, fits))
    if isinstance(x, str):
        if len(x) < sch.get("minLength", 0) or len(x) > sch.get("maxLength", len(x)):
            errs.append("%s: length %d out of bounds" % (path, len(x)))
        if "pattern" in sch and not re.search(sch["pattern"], x):
            errs.append("%s: %r does not match %s" % (path, x, sch["pattern"]))
        if sch.get("format") == "date-time" and not _DATE.fullmatch(x):
            errs.append("%s: %r is not a date-time" % (path, x))
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        if x < sch.get("minimum", x) or x > sch.get("maximum", x):
            errs.append("%s: %r out of bounds" % (path, x))
    if isinstance(x, list):
        if len(x) < sch.get("minItems", 0) or len(x) > sch.get("maxItems", len(x)):
            errs.append("%s: %d items out of bounds" % (path, len(x)))
        if "items" in sch:
            for i, v in enumerate(x):
                _check(v, sch["items"], "%s[%d]" % (path, i), errs)
    if isinstance(x, dict):
        for k in sch.get("required", []):
            if k not in x:
                errs.append("%s: %s is missing" % (path, k))
        props = sch.get("properties", {})
        extra = sch.get("additionalProperties", True)
        for k, v in x.items():
            if k in props:
                _check(v, props[k], "%s.%s" % (path, k), errs)
            elif extra is False:
                errs.append("%s: %s is not allowed" % (path, k))
            elif isinstance(extra, dict):
                _check(v, extra, "%s.%s" % (path, k), errs)


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=15)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(15)
        s.connect(self._path)
        self.sock = s


def png(w: int = 2, h: int = 2) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class Base(unittest.TestCase):
    config: dict = {}

    def setUp(self):
        self.h = Harness(self, config=dict(self.config))
        self.h.sign_in()
        self.app, self.world = self.h.app, self.h.world
        wait_until(lambda: len(self.app.store.chats_recent(10)) >= 4, what="the chats stored")
        d = tempfile.mkdtemp(prefix="om-msg-")
        self.addCleanup(shutil.rmtree, d, True)
        self.sock = os.path.join(d, "ext.sock")
        self.src = messaging.Messaging(self.sock)
        self.src.start()
        self.addCleanup(self.src.stop)
        self.src.attach(self.app)
        wait_until(lambda: any(e.get("settings_changed") for e in self.events()), what="the watch's first look")

    def call(self, method: str, path: str, body=None, headers=None, raw: bytes = None, schema: str = ""):
        conn = _UnixHTTP(self.sock)
        h = dict(PHONE if headers is None else headers)
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            h["Content-Type"] = "application/json"
        conn.request(method, PREFIX + path if not path.startswith("/") else path, body=data, headers=h)
        r = conn.getresponse()
        out, status, ctype = r.read(), r.status, r.getheader("Content-Type") or ""
        conn.close()
        if ctype.startswith("application/json"):
            out = json.loads(out)
            name = schema if status == 200 else "MessagingError"
            if name and (status == 200 or path.startswith("conversations") or path.startswith("messages")):
                self.assertEqual(schema_errors(out, name), [], "%s %s answered %r" % (method, path, out))
        return status, out

    def get(self, path: str, schema: str = ""):
        status, out = self.call("GET", path, schema=schema)
        self.assertEqual(status, 200, out)
        return out

    def send(self, chat: str, text: str, client: str, **kw):
        return self.call("POST", "conversations/%s/messages" % chat, dict(kw, client_id=client, text=text),
                         schema="MessagingSendReceipt")

    def events(self) -> list:
        return [e[2] for e in self.h.hub.events if e[1] == "messaging.changed"]

    def owner_records(self) -> list:
        return [r for r in self.h.hub.sent_records if r.get("authored") == "owner"]


class ReadTest(Base):
    def test_health_and_not_ready_until_the_program_is_attached(self):
        d = tempfile.mkdtemp(prefix="om-msg-")
        self.addCleanup(shutil.rmtree, d, True)
        early = messaging.Messaging(os.path.join(d, "early.sock"))
        early.start()
        self.addCleanup(early.stop)
        conn = _UnixHTTP(os.path.join(d, "early.sock"))
        conn.request("GET", "/health")
        r = conn.getresponse()
        self.assertEqual((r.status, json.loads(r.read())), (200, {"ok": True}), "the host's health check at once")
        conn.close()
        conn = _UnixHTTP(os.path.join(d, "early.sock"))
        conn.request("GET", PREFIX + "status", headers=PHONE)
        self.assertEqual(conn.getresponse().status, 503, "the routes wait for the program")
        conn.close()
        self.assertEqual(os.stat(os.path.join(d, "early.sock")).st_mode & 0o777, 0o600)

    def test_status_me_and_the_conversation_list(self):
        st = self.get("status", "MessagingStatus")
        self.assertEqual((st["configured"], st["connected"], st["signed_in"]), (True, True, True))
        me = self.get("me", "MessagingMe")
        self.assertEqual((me["account"], me["user_id"]), ("", self.world.me.id))
        page = self.get("conversations", "MessagingConversationPage")
        self.assertEqual(page["account"], "", "the default account (no accounts capability)")
        rows = {c["id"]: c for c in page["conversations"]}
        self.assertEqual(set(rows), {"chat_example_dm_a", "chat_example_team", "chat_example_chatter",
                                     "chat_example_dm_b"})
        self.assertEqual((rows["chat_example_dm_a"]["kind"], rows["chat_example_team"]["kind"]), ("direct", "group"))
        self.assertEqual(rows["chat_example_dm_a"]["name"], "示例同事甲")
        self.assertEqual(rows["chat_example_dm_b"]["preview"], "好的，有问题再找我")
        self.assertTrue(rows["chat_example_dm_b"]["preview_mine"])
        self.assertEqual((rows["chat_example_chatter"]["preview"], rows["chat_example_chatter"]["preview_sender"]),
                         ("哈哈，去晚了就没了", self.world.people["user_example_c"]))
        first = self.get("conversations?limit=2", "MessagingConversationPage")
        self.assertEqual(len(first["conversations"]), 2)
        rest = self.get("conversations?limit=2&cursor=" + first["next_cursor"], "MessagingConversationPage")
        self.assertEqual([c["id"] for c in first["conversations"] + rest["conversations"]],
                         [c["id"] for c in page["conversations"]], "paged in the same order")
        self.assertNotIn("next_cursor", rest)

    def test_a_chat_page_with_links_pictures_and_system_lines(self):
        page = self.get("conversations/chat_example_dm_a/messages", "MessagingMessagePage")
        msgs = page["messages"]
        self.assertEqual([m["text"][:6] for m in msgs][:2], ["周五评审的材", "还差一点，今"])
        self.assertEqual([int(m["position"]) for m in msgs], sorted(int(m["position"]) for m in msgs), "old → new")
        self.assertFalse(page["has_older"], "the chat's start")
        link = msgs[2]
        self.assertIn({"kind": "link", "text": "https://example.feishu.cn/docx/ExampleDoc001",
                       "url": "https://example.feishu.cn/docx/ExampleDoc001"}, link["parts"])
        self.assertTrue(msgs[1]["mine"])
        pic = msgs[3]
        self.assertEqual(pic["parts"][0]["kind"], "image")
        status, data = self.call("GET", pic["parts"][0]["media"])
        self.assertEqual((status, data[:8]), (200, b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(self.call("GET", "messages/%s/media/7" % pic["id"])[0], 404)
        one = self.get("messages/" + pic["id"], "MessagingMessageAnswer")
        self.assertEqual(one["message"]["id"], pic["id"])
        self.assertEqual(self.call("GET", "messages/msg_nope")[0], 404)
        team = self.get("conversations/chat_example_team/messages", "MessagingMessagePage")["messages"]
        self.assertEqual(team[0]["parts"][0]["kind"], "system")
        self.assertFalse(team[0]["can_react"])

    def test_emojis_quick_reactions_and_counts_on_the_page(self):
        emojis = self.get("emojis", "MessagingEmojis")
        self.assertEqual(emojis["emojis"]["THUMBSUP"]["label"], "👍")
        quick = self.get("reactions/quick", "MessagingQuickReactions")
        self.assertTrue(set(quick["keys"]) <= set(emojis["emojis"]))
        asked = []

        def counts(ids):
            asked.append(list(ids))
            out = {i: [] for i in ids}  # (as the backend: every message asked about, empty when none)
            out[ids[-1]] = [{"key": "THUMBSUP", "count": 2, "mine": True}, {"key": "OK", "count": 1, "mine": False}]
            return out

        self.app.backend.reaction_counts = counts
        msgs = self.get("conversations/chat_example_dm_b/messages", "MessagingMessagePage")["messages"]
        self.assertEqual(msgs[-1]["reactions"], [{"key": "THUMBSUP", "count": 2, "mine": True},
                                                 {"key": "OK", "count": 1, "mine": False}])
        self.get("conversations/chat_example_dm_b/messages", "MessagingMessagePage")
        self.assertEqual(len(asked), 1, "read once, then kept a while")

    def test_history_pages_back_without_gaps_or_repeats_and_leaves_thread_replies_out(self):
        self.world.add_chat(Chat("chat_example_long", "group", "示例长群", members=3))
        for i in range(40):  # Feishu has them, the store none
            self.world.make("chat_example_long", "user_example_b", "旧消息 %d" % i, ago=90000 - i)
        root = self.world.push("chat_example_long", "user_example_c", "开个话题")
        reply = self.world.push("chat_example_long", "user_example_b", "话题里的回复", root_id=root.id)
        wait_until(lambda: self.app.store.find_message(reply.id), what="the live lines stored")
        seen, before, pages = [], "", 0
        while True:
            page = self.get("conversations/chat_example_long/messages?limit=15" + (
                "&before=" + before if before else ""), "MessagingMessagePage")
            pages += 1
            seen = [m["id"] for m in page["messages"]] + seen
            if not page["has_older"]:
                break
            before = page.get("older_cursor") or page["messages"][0]["position"]
            self.assertLess(pages, 10)
        texts = [self.app.store.find_message(i)["text"] for i in seen]
        self.assertEqual(len(seen), len(set(seen)), "no message twice")
        self.assertNotIn("话题里的回复", texts, "a thread's reply is not in the main stream")
        self.assertEqual(texts, ["旧消息 %d" % i for i in range(40)] + ["开个话题"],
                         "every older one, read back from Feishu where the store had none, in order")
        newest = self.get("conversations/chat_example_long/messages?limit=3", "MessagingMessagePage")["messages"]
        after = self.get("conversations/chat_example_long/messages?after=" + newest[0]["position"],
                         "MessagingMessagePage")["messages"]
        self.assertEqual([m["id"] for m in after], [m["id"] for m in newest[1:]])
        around = self.get("conversations/chat_example_long/messages?limit=4&around=" + newest[1]["position"],
                          "MessagingMessagePage")["messages"]
        self.assertIn(newest[1]["id"], [m["id"] for m in around])

    def test_a_read_another_account_came_in_during_is_not_answered(self):
        def switching(ids):  # Feishu answers while another account's sign-in is taken in
            self.app._account_epoch += 1
            return {}

        self.app.backend.reaction_counts = switching
        epoch = self.app._account_epoch
        try:
            status, out = self.call("GET", "conversations/chat_example_dm_a/messages")
        finally:
            self.app._account_epoch = epoch
        self.assertEqual((status, out.get("code")), (409, "account_changed"), "nothing of two accounts in one answer")

    def test_recalls_and_anyones_reactions_name_the_chat(self):
        asked = []
        self.app.backend.reaction_counts = lambda ids: asked.append(ids) or {i: [] for i in ids}
        msgs = self.get("conversations/chat_example_dm_b/messages", "MessagingMessagePage")["messages"]
        self.get("conversations/chat_example_dm_b/messages", "MessagingMessagePage")
        n = len(self.events())
        self.app.store.seen_add("recalled:chat_example_dm_b:%s" % msgs[0]["id"])  # (a recall writes no message row)
        wait_until(lambda: [e for e in self.events()[n:] if e.get("conversations") == ["chat_example_dm_b"]],
                   what="messaging.changed for the recall")
        page = self.get("conversations/chat_example_dm_b/messages", "MessagingMessagePage")["messages"]
        self.assertEqual((page[0]["recalled"], page[0]["parts"], page[0]["text"]), (True, [], ""))
        self.assertEqual(len(asked), 1, "counts still kept")
        n = len(self.events())
        self.src._reactions_pushed([msgs[-1]["id"], "msg_not_stored"])  # someone else reacted (the backend's push)
        wait_until(lambda: [e for e in self.events()[n:] if e.get("conversations") == ["chat_example_dm_b"]],
                   what="messaging.changed for the reaction")
        self.get("conversations/chat_example_dm_b/messages", "MessagingMessagePage")
        self.assertEqual(asked[-1], [msgs[-1]["id"]], "that message's counts read again")

    def test_one_sent_before_a_restart_is_found_while_its_echo_is_not_in(self):
        from openmate_core.backend import Message

        me = self.world.me.id
        key = "messaging:%s:%s" % (me, "12121212-0000-4000-8000-000000000001")
        self.assertTrue(self.app.store.send_claim(key, "messaging"))
        self.app.store.send_finish(key, "done", {"digest": "x", "chat": "chat_example_dm_a",
                                                 "message_id": "msg_example_unstored"})
        self.app.backend.quoted_message = lambda chat, mid: Message(
            id=mid, chat_id=chat, position=99, sender_id=me, mine=True, text="回显还没到")
        d = tempfile.mkdtemp(prefix="om-msg-")
        self.addCleanup(shutil.rmtree, d, True)
        again = messaging.Messaging(os.path.join(d, "s"))  # the next run: nothing of the last in memory
        again.start()
        self.addCleanup(again.stop)
        again.attach(self.app)
        self.sock = os.path.join(d, "s")
        msg = self.get("messages/msg_example_unstored", "MessagingMessageAnswer")["message"]
        self.assertEqual((msg["text"], msg["mine"], msg["client_id"]),
                         ("回显还没到", True, "12121212-0000-4000-8000-000000000001"))

    def test_a_chat_feishu_cannot_be_read_for_is_not_shown_as_its_start(self):
        quiet = Chat("chat_example_quiet", "group", "示例安静群", members=3)
        self.world.add_chat(quiet)
        self.app.store.upsert_chat(quiet)
        self.world.history_fail_chats.add("chat_example_quiet")
        status, out = self.call("GET", "conversations/chat_example_quiet/messages")
        self.assertEqual(status, 503, "a read to try again, not an empty chat at its start: %r" % (out,))
        self.world.history_fail_chats.discard("chat_example_quiet")
        page = self.get("conversations/chat_example_quiet/messages", "MessagingMessagePage")
        self.assertEqual((page["messages"], page["has_older"]), ([], False), "Feishu says it is empty")

    def test_unknown_routes_and_chats(self):
        self.assertEqual(self.call("GET", "conversations/chat_nope/messages")[0], 404)
        status, out = self.call("GET", "accounts")
        self.assertEqual((status, out.get("code")), (501, "unsupported"))
        self.assertEqual(schema_errors(out, "MessagingError"), [])
        status, out = self.call("POST", "conversations/chat_example_dm_a/read", {"position": "1"})
        self.assertEqual((status, out.get("code")), (501, "unsupported"), "no read reports (no read capability)")
        self.assertEqual(self.call("GET", "conversations?account=someone_else")[1].get("code"), "account_changed")

    def test_the_change_watch_names_the_chat_and_says_when_the_sign_in_changes(self):
        wait_until(lambda: any(e.get("settings_changed") for e in self.events()), what="the first look")
        self.world.push("chat_example_team", "user_example_a", "新消息")
        got = wait_until(lambda: [e for e in self.events() if "chat_example_team" in (e.get("conversations") or [])],
                         what="messaging.changed for the chat")
        for e in self.events():
            self.assertEqual(schema_errors(e, "MessagingChanged"), [])
            self.assertEqual(e["source"], "matefeishu")
        self.assertEqual(got[0]["conversations"], ["chat_example_team"])
        n = len([e for e in self.events() if e.get("settings_changed")])
        self.h.c("logout")
        wait_until(lambda: len([e for e in self.events() if e.get("settings_changed")]) > n, what="signed out")
        self.assertEqual(self.call("GET", "conversations")[1].get("code"), "not_signed_in")
        self.assertFalse(self.get("status", "MessagingStatus")["signed_in"])


class WriteTest(Base):
    def test_a_text_goes_once_per_client_id_as_the_users_own(self):
        cid = "0f8e2a1c-1111-4222-8333-444455556666"
        status, out = self.send("chat_example_dm_a", "下午三点见", cid)
        self.assertEqual(status, 200, out)
        mid = out["message_id"]
        self.assertEqual([(s["chat"], s["text"], s["account"]) for s in self.world.sent],
                         [("chat_example_dm_a", "下午三点见", self.world.me.id)])
        self.assertEqual(self.send("chat_example_dm_a", "下午三点见", cid), (200, {"message_id": mid}),
                         "a retry answers the first result")
        self.assertEqual(len(self.world.sent), 1, "and sends nothing")
        status, out = self.send("chat_example_dm_a", "别的内容", cid)
        self.assertEqual((status, out.get("code")), (409, "op_id_reused"))
        self.assertEqual(len(self.world.sent), 1)
        rec = wait_until(self.owner_records, what="the sent-as-you ledger")
        self.assertEqual((rec[0]["target"], rec[0]["text"], rec[0]["message_ref"]),
                         ({"chat": "chat_example_dm_a"}, "下午三点见", mid))
        self.assertIn("消息页", rec[0]["summary"])
        wait_until(lambda: self.app.store.find_message(mid), what="the echo stored")
        page = self.get("conversations/chat_example_dm_a/messages", "MessagingMessagePage")["messages"]
        mine = [m for m in page if m["id"] == mid][0]
        self.assertEqual((mine["mine"], mine["client_id"], mine["text"]), (True, cid, "下午三点见"))
        self.assertEqual(self.get("messages/" + mid, "MessagingMessageAnswer")["message"]["client_id"], cid)
        wait_until(lambda: [e for e in self.events() if "chat_example_dm_a" in (e.get("conversations") or [])],
                   what="messaging.changed after the send")
        self.assertFalse(self.app.store.sent_any(mid), "not a tool's send: its echo is the user's own line")

    def test_a_retry_answers_the_first_result_even_when_the_sign_in_expired_since(self):
        cid = "abababab-0000-4000-8000-000000000001"
        status, out = self.send("chat_example_dm_a", "先发出去", cid)
        self.assertEqual(status, 200, out)
        link = self.app.link
        self.app.link = "expired"  # (the account is still the one its store belongs to)
        try:
            self.assertEqual(self.send("chat_example_dm_a", "先发出去", cid), (200, out), "it went: its first result")
            status, err = self.send("chat_example_dm_a", "新的一条", "abababab-0000-4000-8000-000000000002")
            self.assertEqual((status, err.get("code")), (409, "not_signed_in"), "a new one is refused")
        finally:
            self.app.link = link
        self.assertEqual(len(self.world.sent), 1)

    def test_a_reply_quotes_a_message_of_the_same_chat_only(self):
        target = self.app.store.messages_before("chat_example_dm_a", None, 10)[0]
        cid = "aaaaaaaa-0000-4000-8000-000000000001"
        status, out = self.send("chat_example_dm_a", "收到", cid, reply_to=target["id"])
        self.assertEqual(status, 200, out)
        self.assertEqual(self.world.sent[-1]["reply_to"], target["id"])
        rec = wait_until(self.owner_records, what="the ledger")
        self.assertEqual(rec[0]["target"], {"chat": "chat_example_dm_a", "reply_to": target["id"]})
        wait_until(lambda: self.app.store.find_message(out["message_id"]), what="the echo")
        msg = self.get("messages/" + out["message_id"], "MessagingMessageAnswer")["message"]
        self.assertEqual((msg["reply_to"]["id"], msg["reply_to"]["summary"]), (target["id"], target["text"]))
        other = self.app.store.messages_before("chat_example_team", None, 10)[-1]
        status, out = self.send("chat_example_dm_a", "收到", "aaaaaaaa-0000-4000-8000-000000000002",
                                reply_to=other["id"])
        self.assertEqual(status, 400, "another chat's message")
        self.assertEqual(len(self.world.sent), 1)
        status, out = self.send("chat_example_dm_a", "@人", "aaaaaaaa-0000-4000-8000-000000000003",
                                mentions=[{"user_id": "user_example_a", "name": "示例同事甲", "offset": 0}])
        self.assertEqual((status, out.get("code")), (501, "unsupported"))

    def test_writes_only_from_the_users_own_full_devices(self):
        cid = "bbbbbbbb-0000-4000-8000-000000000001"
        for headers in ({"X-Persona-Role": "extension", "X-Persona-Device": "dev_example_phone"},
                        {"X-Persona-Role": "full"},
                        {"X-Persona-Role": "full", "X-Persona-Device": "extension:other"},
                        dict(PHONE, **{"X-Persona-Extension": "other"}),
                        {"X-Persona-Role": "read", "X-Persona-Device": "dev_example_phone"}, {}):
            status, out = self.call("POST", "conversations/chat_example_dm_a/messages",
                                    {"client_id": cid, "text": "hi"}, headers=headers)
            self.assertEqual(status, 403, headers)
            status, _ = self.call("POST", "messages/x/reactions", {"key": "OK"}, headers=headers)
            self.assertEqual(status, 403)
            status, _ = self.call("POST", "conversations/chat_example_dm_a/attachments?kind=image&name=a.png&client_id="
                                  + cid, headers=headers, raw=png())
            self.assertEqual(status, 403)
        self.assertEqual(self.world.sent, [])
        self.assertEqual(self.world.reactions, [])
        self.assertEqual(self.send("chat_example_dm_a", "hi", cid)[0], 200, "the same client id from the phone")

    def test_a_refusal_reaches_a_caller_still_sending_its_body(self):
        path = "conversations/chat_example_dm_a/attachments?kind=image&name=a.png&client_id=bbbbbbbb-0000-4000-8000-000000000002"
        for size, headers, want in ((60, {}, 403), (3 << 20, {}, 403), (messaging.FILE_MOST + 1, PHONE, 413)):
            conn = _UnixHTTP(self.sock)
            conn.putrequest("POST", PREFIX + path)
            for k, v in dict(headers, **{"Content-Length": str(size)}).items():
                conn.putheader(k, v)
            conn.endheaders()
            time.sleep(0.05)  # refused by now
            conn.send(b"x" * size)  # (closed after the refusal: a broken pipe here, the answer never read)
            r = conn.getresponse()
            self.assertEqual((r.status, "error" in json.loads(r.read())), (want, True), size)
            conn.close()

    def test_a_refused_body_that_never_comes_is_not_waited_for_long(self):
        with patch.object(messaging, "REST_WAIT", 0.2), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(15)
            s.connect(self.sock)
            s.sendall(("POST %smessages/x/reactions HTTP/1.1\r\nContent-Length: 10\r\n\r\n" % PREFIX).encode())
            began, got = time.monotonic(), b""
            while True:  # until it is closed
                part = s.recv(4096)
                if not part:
                    break
                got += part
            self.assertIn(b" 403 ", got.split(b"\r\n")[0])
            self.assertLess(time.monotonic() - began, 5.0)  # (READ_WAIT is 30)

    def test_the_account_and_the_chat_are_checked_first(self):
        me = self.world.me.id
        cases = (("chat_example_dm_a", {"expect_user": "user_someone_else"}, "", 409, "account_changed"),
                 ("chat_example_dm_a", {}, "?account=user_someone_else", 409, "account_changed"),
                 ("chat_nope", {}, "", 404, "not_found"),
                 ("chat_example_dm_a", {"client_id": "NOT-A-UUID"}, "", 400, None),
                 ("chat_example_dm_a", {"text": " "}, "", 400, None))
        for i, (chat, extra, query, code, word) in enumerate(cases):
            body = dict({"client_id": "cccccccc-0000-4000-8000-00000000000%d" % i, "text": "hi"}, **extra)
            status, out = self.call("POST", "conversations/%s/messages%s" % (chat, query), body)
            self.assertEqual((status, out.get("code")), (code, word), (chat, extra, query))
        self.assertEqual(self.world.sent, [])
        status, out = self.send("chat_example_dm_a", "hi", "cccccccc-0000-4000-8000-000000000009", expect_user=me)
        self.assertEqual(status, 200, out)
        epoch = self.app.account_epoch()
        with self.assertRaises(messaging.Problem) as caught:  # another account came in between the checks and the send
            self.src.send_text(self.app, epoch - 1, me, "chat_example_dm_a",
                               {"client_id": "cccccccc-0000-4000-8000-00000000000a", "text": "hi"})
        self.assertEqual(caught.exception.code, "account_changed")
        self.assertEqual(len(self.world.sent), 1)

    def test_an_unknown_outcome_is_never_sent_again_and_a_refusal_may_be(self):
        calls = []
        real = self.app.backend.send

        def counted(*a, **kw):
            calls.append(a[:2])
            return real(*a, **kw)

        self.app.backend.send = counted
        cid = "dddddddd-0000-4000-8000-000000000001"
        self.world.send_fail = "uncertain"
        status, out = self.send("chat_example_dm_b", "也许发出去了", cid)
        self.assertEqual((status, out.get("code")), (502, "result_unknown"))
        for _ in range(2):
            status, out = self.send("chat_example_dm_b", "也许发出去了", cid)
            self.assertEqual((status, out.get("code")), (502, "result_unknown"), "never sent again")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.app.store.send_get("messaging:%s:%s" % (self.world.me.id, cid))["state"], "uncertain")
        cid2 = "dddddddd-0000-4000-8000-000000000002"
        self.world.send_fail = "rejected"
        status, out = self.send("chat_example_dm_b", "被拒了", cid2)
        self.assertEqual(status, 400, out)
        self.assertEqual(self.send("chat_example_dm_b", "被拒了", cid2)[0], 200, "surely not sent: tried again")
        self.assertEqual([c[1] for c in calls], ["也许发出去了", "被拒了", "被拒了"])
        self.assertEqual([r["text"] for r in self.owner_records() if r["text"] == "也许发出去了"], [],
                         "nothing in the ledger for what is not known to have gone out")

    def test_a_picture_and_a_file_each_a_message_of_its_own(self):
        self.world.images_ok = True
        cid = "eeeeeeee-0000-4000-8000-000000000001"
        q = "conversations/chat_example_team/attachments?kind=image&name=a.png&mime=image/png&client_id="
        status, out = self.call("POST", q + cid, raw=png(), schema="MessagingSendReceipt")
        self.assertEqual(status, 200, out)
        self.assertEqual([(i["chat"], i["reply_to"]) for i in self.world.images], [("chat_example_team", None)])
        self.assertEqual(self.call("POST", q + cid, raw=png())[1], out, "once per client id")
        self.assertEqual(len(self.world.images), 1)
        status, bad = self.call("POST", q + "eeeeeeee-0000-4000-8000-000000000002", raw=b"GIF89a....")
        self.assertEqual(status, 400, "PNG or JPEG only")
        status, bad = self.call("POST", q + "eeeeeeee-0000-4000-8000-000000000003&reply_to=x", raw=png())
        self.assertEqual((status, bad.get("code")), (501, "unsupported"), "no attachment replies")
        files = []

        def send_file(chat_id, data, name, mime="", account=""):
            files.append((chat_id, data, name, mime, account))
            return self.world.push(chat_id, "me", "[文件]", type="FILE").id

        b = self.app.backend
        b.can_send_files, b.send_file = True, send_file
        fq = "conversations/chat_example_team/attachments?kind=file&name=%E5%91%A8%E6%8A%A5.pdf&mime=application/pdf"
        status, out = self.call("POST", fq + "&client_id=eeeeeeee-0000-4000-8000-000000000004", raw=b"%PDF-1.4 x",
                                schema="MessagingSendReceipt")
        self.assertEqual(status, 200, out)
        self.assertEqual(files, [("chat_example_team", b"%PDF-1.4 x", "周报.pdf", "application/pdf", self.world.me.id)],
                         "only as the account asked for (checked where the backend takes its session)")
        status, _ = self.call("POST", fq.replace("%E5%91%A8%E6%8A%A5.pdf", "..%2Fx") +
                              "&client_id=eeeeeeee-0000-4000-8000-000000000005", raw=b"x")
        self.assertEqual(status, 400, "a name with a path")
        recs = wait_until(lambda: len(self.owner_records()) >= 2 and self.owner_records(), what="the ledger")
        self.assertEqual(sorted(r["text"] for r in recs), ["[图片]", "[文件] 周报.pdf"])

    def test_reactions_put_and_taken_back(self):
        target = self.app.store.messages_before("chat_example_dm_a", None, 10)[0]
        path = "messages/%s/reactions" % target["id"]
        self.assertEqual(self.call("POST", path, {"key": "THUMBSUP"}), (200, {}))
        self.assertEqual(self.world.reactions, [("chat_example_dm_a", target["id"], "THUMBSUP")])
        self.assertEqual(self.call("POST", path, {"key": "THUMBSUP", "remove": True}), (200, {}))
        self.assertEqual(self.world.reactions, [])
        self.world.react_fail = True
        status, out = self.call("POST", path, {"key": "OK"})
        self.assertEqual((status, out.get("code")), (502, "result_unknown"))
        self.world.react_fail = False
        self.assertEqual(self.call("POST", path, {"key": "bad key!"})[0], 400)
        self.assertEqual(self.call("POST", "messages/msg_nope/reactions", {"key": "OK"})[0], 404)
        system = self.app.store.messages_before("chat_example_team", None, 10)[0]
        self.assertEqual(self.call("POST", "messages/%s/reactions" % system["id"], {"key": "OK"})[0], 400)
        asked = []

        def react(chat_id, message_id, reaction, account=""):
            asked.append(account)
            if account != "user_someone_else":
                raise SendRejected("刚换了账号，没有回应")

        self.app.backend.react = react
        status, out = self.call("POST", path, {"key": "OK"})
        self.assertEqual(asked, [self.world.me.id], "only as the account asked for")
        self.assertEqual(status, 400, "surely not put: not unknown")


class PinnedTest(Base):
    def setUp(self):
        super().setUp()
        self.app.backend.pinned_chats = lambda: ["chat_example_team", "chat_example_dm_b"]

    def test_the_pinned_bar_and_the_pinned_mark(self):
        page = wait_until(lambda: self.get("pinned", "MessagingConversationPage")["conversations"],
                          what="the pinned chats read in the background")
        self.assertEqual([c["id"] for c in page], ["chat_example_team", "chat_example_dm_b"])
        self.assertTrue(all(c["pinned"] for c in page))
        rows = {c["id"]: c for c in self.get("conversations", "MessagingConversationPage")["conversations"]}
        self.assertEqual({k for k, c in rows.items() if c.get("pinned")}, {"chat_example_team", "chat_example_dm_b"})
        self.assertEqual(len(rows), 4, "the list itself as it is (the setting is off)")


class PinnedOnlyTest(Base):
    config = {"messaging_pinned_only": True}

    def setUp(self):
        super().setUp()
        self.app.backend.pinned_chats = lambda: ["chat_example_team"]

    def test_only_pinned_chats_on_top_the_rest_in_one_row(self):
        page = wait_until(lambda: [c for c in self.get("conversations", "MessagingConversationPage")["conversations"]
                                   if c["id"] == "others"] and
                          self.get("conversations", "MessagingConversationPage")["conversations"],
                          what="the pinned chats read")
        self.assertEqual([c["id"] for c in page], ["chat_example_team", "others"])
        self.assertEqual(page[1]["name"], "其他会话（3）")
        self.assertEqual(self.get("pinned", "MessagingConversationPage")["conversations"], [], "shown in the list")
        folded = self.get("conversations/others/messages", "MessagingMessagePage")
        self.assertEqual(len(folded["messages"]), 3)
        self.assertEqual({m["parts"][0]["kind"] for m in folded["messages"]}, {"forward"})
        self.assertEqual({m["parts"][0]["title"] for m in folded["messages"]}, {"示例同事甲", "示例闲聊群", "示例同事乙"})
        self.assertFalse(any(m["can_reply"] or m["can_react"] for m in folded["messages"]))
        status, out = self.send("others", "hi", "ffffffff-0000-4000-8000-000000000001")
        self.assertEqual(status, 404, "nothing is sent to the folded row")
        self.assertEqual(self.world.sent, [])
        self.assertEqual(len(self.get("conversations/chat_example_dm_a/messages",
                                      "MessagingMessagePage")["messages"]), 4, "a folded chat opens as before")


class WiringTest(unittest.TestCase):
    def test_the_host_socket_is_served_and_the_program_attached_when_it_starts(self):
        self.assertIsNone(messaging.serve({}), "no socket named (an older hub): nothing served")
        d = tempfile.mkdtemp(prefix="om-msg-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "ext.sock")
        src = messaging.serve({"PERSONA_EXTENSION_SOCKET": path})
        self.addCleanup(setattr, messaging, "_SOURCE", None)
        self.addCleanup(src.stop)
        self.assertIs(messaging._SOURCE, src)
        h = Harness(self)  # its start (the platform's start_services) hands the program to the source
        self.assertIs(src.app, h.app)
        h.sign_in()
        conn = _UnixHTTP(path)
        conn.request("GET", PREFIX + "status", headers=PHONE)
        r = conn.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["signed_in"]), (200, True))
        conn.close()
        src.stop()
        self.assertFalse(os.path.exists(path), "its socket removed at the end")


class ManifestTest(unittest.TestCase):
    def test_the_source_is_declared_with_the_http_side_and_the_setting_off(self):
        with open(os.path.join(os.path.dirname(HERE), "extensions", "openmate-feishu", "persona-extension.json"),
                  encoding="utf-8") as f:
            m = json.load(f)
        self.assertTrue(m["runtime"]["http"])
        self.assertIn("on_startup", m["activation_events"])
        src = m["contributes"]["messaging"]
        self.assertEqual([s["id"] for s in src], ["matefeishu"])
        self.assertLessEqual(len(src[0]["name"]), 12)
        self.assertTrue(set(src[0]["capabilities"]) <= set(DEFS["MessagingCapability"]["enum"]))
        self.assertIn("send", src[0]["capabilities"])
        self.assertIs(m["configuration"]["properties"]["messaging_pinned_only"]["default"], False)


if __name__ == "__main__":
    unittest.main()

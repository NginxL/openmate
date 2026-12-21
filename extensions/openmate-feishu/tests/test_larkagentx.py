"""The LarkAgentX backend against stand-ins of larkx, requests and websockets (tests/fakelarkx, no network): message
mapping, the QR sign-in, restoring and expiry, sends that surely failed versus ones that may have gone out, the proxy,
the live link, reads and media."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(os.path.dirname(EXT_DIR))
for p in (os.path.join(ROOT, "core"), EXT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from openmate_core.backend import BackendError, Chat, CredentialsExpired, SendRejected, SignInRefused  # noqa: E402
from openmate_feishu import larkagentx, launch  # noqa: E402

FAKES = os.path.join(HERE, "fakelarkx")
SHADOWED = ("larkx", "requests", "websockets", "dotenv", "loguru")
_saved = {}
_tmp = ""
S = None  # larkx._fake.STATE
R = None  # the fake requests.exceptions
W = None  # the fake websockets.exceptions


def setUpModule():
    """The fakes go first on sys.path, as a git checkout of LarkAgentX at the default commit (for pin.verify)."""
    global _tmp, S, R, W
    _tmp = tempfile.mkdtemp(prefix="openmate-larkx-")
    checkout = os.path.join(_tmp, "checkout")
    site = os.path.join(_tmp, "site")
    shutil.copytree(os.path.join(FAKES, "larkx"), os.path.join(checkout, "larkx"))
    os.makedirs(os.path.join(checkout, ".git"))
    with open(os.path.join(checkout, ".git", "HEAD"), "w") as f:
        f.write(larkagentx.DEFAULT_COMMIT + "\n")
    for name in ("requests", "websockets"):
        shutil.copytree(os.path.join(FAKES, name), os.path.join(site, name))
    for name in list(sys.modules):
        if name.split(".")[0] in SHADOWED:
            _saved[name] = sys.modules.pop(name)
    sys.path[:0] = [checkout, site]
    import larkx._fake
    import requests.exceptions
    import websockets.exceptions

    S, R, W = larkx._fake.STATE, requests.exceptions, websockets.exceptions


def tearDownModule():
    for p in (os.path.join(_tmp, "checkout"), os.path.join(_tmp, "site")):
        while p in sys.path:
            sys.path.remove(p)
    for name in list(sys.modules):
        if name.split(".")[0] in SHADOWED:
            del sys.modules[name]
    sys.modules.update(_saved)
    shutil.rmtree(_tmp, True)


from larkx_fixtures import ME, CREDS, frame_msg, wait_until  # noqa: E402


def blank_tally(test):
    """The hourly tally of messages read as nothing, on a clock the test moves (hour_over: the hour ends, it is said)."""
    now = [1000.0]
    tally = larkagentx.Tally("messages read as nothing (entity flags)", clock=lambda: now[0])

    def hour_over():
        now[0] += larkagentx.TALLY_EVERY
        tally.tick()
    tally.hour_over = hour_over
    patcher = patch.object(larkagentx, "_BLANK_TALLY", tally)
    patcher.start()
    test.addCleanup(patcher.stop)
    return tally


class Base(unittest.TestCase):
    def setUp(self):
        S.reset()
        self.env = dict(os.environ)
        self.addCleanup(self._restore_env)
        self.data = tempfile.mkdtemp(prefix="openmate-larkx-data-")
        self.addCleanup(shutil.rmtree, self.data, True)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env)

    def backend(self, region="feishu"):
        b = larkagentx.LarkXBackend(larkagentx.load_larkx(self.data, region), region)
        b.poll_timeout = b.poll_interval = 0.0
        b.expiry_wait = 0.0
        b.up_grace = 0.15
        b.heartbeat = 60.0
        self.rotated = []
        b.on_credentials = self.rotated.append
        self.addCleanup(b.close)
        return b

    def signed_in(self, **creds):
        b = self.backend()
        c = dict(CREDS)
        c.update(creds)
        b.restore(c)
        return b


def _varint(n: int) -> bytes:
    out = b""
    while True:
        low, n = n & 0x7F, n >> 7
        if not n:
            return out + bytes([low])
        out += bytes([low | 0x80])


def lark_error_bytes(code: int = 0, words: bytes = b"") -> bytes:
    """A LarkError as Feishu answers a refusal with one: its message (field 1), then its code (field 2)."""
    return ((b"\x0a" + _varint(len(words)) + words) if words else b"") + \
        ((b"\x10" + _varint(code & ((1 << 64) - 1))) if code else b"")


def gateway_packet(status: int, payload: bytes = b"") -> bytes:
    """The gateway's answer packet: command 5, its status (field 4), its payload (field 5)."""
    return b"\x18\x05" + b"\x20" + _varint(status) + b"\x2a" + _varint(len(payload)) + payload


# ---------------------------------------------------------------- mapping


class MappingTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    def m(self, **kw):
        d = {"msg_id": "101", "chat_id": "500", "msg_type": 4, "from_id": "7002", "position": 12,
             "create_time": 1763000000, "root_id": "", "parent_id": "", "anchor": "", "scope": "chat", "at_me": False,
             "content": "", "content_data": None}
        d.update(kw)
        return self.b._message(d, ME, self.b._client)

    def test_inline_emotions_keep_their_key(self):
        """An inline emoji (RichTextElement tag 10) reads as 「[表情:KEY]」 with its key (EmotionProperty field 1), not
        a bare 「[表情]」 (larkx #2003); a missing or odd key still reads 「[表情]」. The words after the leading @s are
        cut from the same rendered pieces, so the text an @ request reads has the key too."""
        from larkx._fake import at

        def pb(n, words):
            raw = words.encode("utf-8")
            return bytes([(n << 3) | 2, len(raw)]) + raw

        dic = {"p": {"tag": 3, "childIds": ["a", "t", "e1", "e2", "e3", "t2"]}, "a": {"tag": 5, "property": at(ME, "@我")},
               "t": {"tag": 1, "property": " 看下".encode("utf-8")}, "e1": {"tag": 10, "property": pb(1, "THUMBSUP")},
               "e2": {"tag": 10, "property": pb(1, "<b>x</b>")}, "e3": {"tag": 10},
               "t2": {"tag": 1, "property": "好的".encode("utf-8")}}
        m = self.m(from_id="7002", content_data={"richText": {"elementIds": ["p"], "elements": {"dictionary": dic}}})
        self.assertEqual(m.text, "@我 看下[表情:THUMBSUP][表情][表情]好的")
        self.assertEqual(m.text_after_mentions, "看下[表情:THUMBSUP][表情][表情]好的")
        self.assertEqual(larkagentx.emotion_text(pb(1, "OK") + pb(2, "x")), "[表情:OK]")
        self.assertEqual(larkagentx.emotion_text(pb(1, "A" * 65)), "[表情]", "a key longer than 64 is not one")
        self.assertEqual(larkagentx.emotion_text(b"\xff\x01"), "[表情]", "a property that does not read")

    def test_a_post_s_title_pictures_and_markdown(self):
        def pb(*fields):
            out = b""
            for n, text in fields:
                raw = text.encode("utf-8")
                out += bytes([(n << 3) | 2, len(raw)]) + raw
            return out

        dic = {"d": {"tag": 22, "property": b"", "childIds": ["p", "i1", "p2", "i2"]},
               "p": {"tag": 3, "property": b"", "childIds": ["t", "b"]},
               "t": {"tag": 1, "property": "/agent 看下这两张图 ".encode()},
               "b": {"tag": 1, "property": "很急".encode(), "style": {"fontWeight": "bold"}},
               "i1": {"tag": 2, "property": pb((2, "img_v2_first"), (4, "origin_first"))},
               "p2": {"tag": 3, "property": b"", "childIds": ["t2"]}, "t2": {"tag": 1, "property": "第二段".encode()},
               "i2": {"tag": 2, "property": pb((4, "origin_second"))}}
        m = self.m(msg_type=2, content_data={"title": "周报", "richText": {"elementIds": ["d"], "elements": {"dictionary": dic}}})
        self.assertEqual(m.type, "POST")
        self.assertEqual(m.title, "周报")
        self.assertTrue(m.text.startswith("周报\n/agent 看下这两张图 很急"), m.text)
        self.assertEqual([(x.kind, larkagentx.parse_ref(x.ref)[3]) for x in m.media],
                         [("image", "img_v2_first"), ("image", "origin_second")])  # in the order they show
        self.assertTrue(m.markdown.startswith("**周报**\n\n"), m.markdown)
        self.assertIn("**很急**", m.markdown)
        self.assertIn("\\/agent", m.markdown)  # escaped: shown as written, never markup
        code = self.m(msg_type=2, content_data={"title": "", "richText": {"elementIds": ["c"], "elements": {"dictionary": {
            "c": {"tag": 49, "property": pb((1, "```\nls\n```"))}}}}})
        self.assertEqual((code.text, code.markdown), ("```\nls\n```", "```\nls\n```"), "code alone: words, never none")
        plain = self.m(content_data={"richText": {"elementIds": ["t"], "elements": {"dictionary": {
            "t": {"tag": 1, "property": "普通的一句".encode()}}}}})
        self.assertEqual((plain.markdown, plain.title, plain.media), ("", "", []))

    def test_a_docs_block_is_no_document(self):
        """The newer rich text wraps its paragraphs in a DOCS element (22): never "[文档]" before the words, so an
        /agent or a stop written in it is seen (a topic group's posts, and many others, are written so)."""
        dic = {"d": {"tag": 22, "property": b"", "childIds": ["t"]}, "t": {"tag": 1, "property": "/agent 总结".encode()},
               "d2": {"tag": 22, "property": b"", "childIds": ["t2"]}, "t2": {"tag": 1, "property": "第二段".encode()}}
        m = self.m(content_data={"richText": {"elementIds": ["d", "d2"], "elements": {"dictionary": dic}}})
        self.assertNotIn("[文档]", m.text)
        self.assertTrue(m.text.startswith("/agent 总结"), m.text)
        self.assertIn("第二段", m.text)
        self.assertNotIn("[文档]", m.text_after_mentions or "")
        dic = {"d": {"tag": 22, "property": b"", "childIds": ["t"]}, "t": {"tag": 1, "property": b"/st"},
               "d2": {"tag": 22, "property": b"", "childIds": ["t2"]}, "t2": {"tag": 1, "property": b"op"}}
        m = self.m(content_data={"richText": {"elementIds": ["d", "d2"], "elements": {"dictionary": dic}}})
        self.assertEqual(m.text, "/st\nop", "two blocks never run into one word")

    def test_text_mentions_and_mine(self):
        from larkx._fake import text_data

        m = self.m(content_data=text_data("你好 ", ("at", ME, "@我"), " 看下"), at_me=True)
        self.assertEqual((m.id, m.chat_id, m.position, m.type, m.text), ("101", "500", 12, "TEXT", "你好 @我 看下"))
        self.assertEqual((m.at_me, m.at_all, m.mine, m.at), (True, False, False, 1763000000.0))
        everyone = self.m(content_data=text_data(("at", "all", "@所有人"), " 开会"), at_me=True)
        self.assertEqual((everyone.at_me, everyone.at_all), (False, True), "an @all alone is not @me")
        both = self.m(content_data=text_data(("at", "all", "@所有人"), ("at", ME, "@我")))
        self.assertEqual((both.at_me, both.at_all), (True, True))
        pushed = self.m(msg_type=2, content_data={"title": "", "text": "通知"}, at_me=True)
        self.assertTrue(pushed.at_me, "the push's own @me mark counts when the text has no mentions")
        mine = self.m(from_id=ME, content_data=text_data("我发的"))
        self.assertTrue(mine.mine)
        self.assertEqual(self.m(create_time=1763000000123, content_data=text_data("x")).at, 1763000000.123)
        # an own message: @me only by a real @ of me in it (「@自己 …」), never by the service's mark alone (a reply to
        # or quote of an own message must not ask the Agent)
        marked = self.m(from_id=ME, content_data=text_data("回复我自己"), at_me=True)
        self.assertEqual((marked.mine, marked.at_me), (True, False))
        self_at = self.m(from_id=ME, content_data=text_data(("at", ME, "@我"), " 设置为 write"))
        self.assertEqual((self_at.mine, self_at.at_me, self_at.text), (True, True, "@我 设置为 write"))
        other_at = self.m(from_id=ME, content_data=text_data(("at", "7002", "@同事"), " 看下"), at_me=True)
        self.assertEqual((other_at.mine, other_at.at_me), (True, False))
        self.assertEqual(other_at.mention_ids, ["7002"])
        self.assertEqual(everyone.mention_ids, [])

    def test_text_after_the_leading_mentions_is_cut_where_they_end(self):
        from larkx._fake import text_data

        def cut(*parts, **kw):
            return self.m(from_id=ME, content_data=text_data(*parts), **kw).text_after_mentions

        self.assertEqual(cut(("at", ME, "@Jane Doe"), " 总结日报"), "总结日报", "a name with a space")
        self.assertEqual(cut(("at", ME, "@张三"), "总结日报"), "总结日报", "an @ right before the words")
        self.assertEqual(cut(("at", "7002", "@同事"), " ", ("at", ME, "@我"), " /stop"), "/stop")
        self.assertEqual(cut(("at", ME, "@我"), " @types/node 怎么装"), "@types/node 怎么装", "typed @ words stay")
        self.assertEqual(cut(("at", ME, "@我")), "")
        self.assertEqual(cut("没有 @ 开头 ", ("at", ME, "@我")), "没有 @ 开头 @我", "no @ in front: all of it")
        self.assertEqual(cut("@types/node 怎么装 ", ("at", ME, "@我")), "@types/node 怎么装 @我", "typed @ words kept")
        self.assertEqual(self.m(msg_type=2, content_data={"title": "标题", "text": "x"}).text_after_mentions, "标题")
        titled = dict(text_data(("at", ME, "@我"), " 看下"), title="@types/node 怎么装")
        self.assertEqual(self.m(msg_type=2, from_id=ME, content_data=titled).text_after_mentions,
                         "@types/node 怎么装\n@我 看下", "a title first: nothing cut, its typed words kept")
        self.assertIsNone(self.m(content_data=text_data("x")).edited, "no marks from the push: not known")
        self.assertIs(self.m(content_data=text_data("x"), _placement={"edited": False}).edited, False)
        self.assertTrue(self.m(content_data=text_data("x"), _placement={"edited": True}).edited)

    def test_paragraphs_never_run_into_one_word_in_the_cut(self):
        from larkx._fake import at

        rich = {"richText": {"elementIds": ["p1", "p2"], "elements": {"dictionary": {
            "p1": {"tag": 3, "childIds": ["a", "t1"]}, "a": {"tag": 5, "property": at(ME, "@我")},
            "t1": {"tag": 1, "property": "/st".encode("utf-8")},
            "p2": {"tag": 3, "childIds": ["t2"]}, "t2": {"tag": 1, "property": "op".encode("utf-8")}}}}}
        m = self.m(from_id=ME, content_data=rich)
        self.assertEqual(m.text_after_mentions, "/st\nop", "two paragraphs: no /stop")
        self.assertEqual(m.text, "@我/st\nop", "the message's text too: a paragraph starts a new line")

        def one_paragraph(*els):
            dic = {"p": {"tag": 3, "childIds": [k for k, _ in els]}}
            dic.update(els)
            return {"richText": {"elementIds": ["p"], "elements": {"dictionary": dic}}}

        ruled = one_paragraph(("a", {"tag": 5, "property": at(ME, "@我")}), ("t1", {"tag": 1, "property": b"/st"}),
                              ("hr", {"tag": 32}), ("t2", {"tag": 1, "property": b"op"}))
        self.assertEqual(self.m(from_id=ME, content_data=ruled).text_after_mentions, "/st\nop", "a rule: a new line")
        bold = one_paragraph(("a", {"tag": 5, "property": at(ME, "@我")}), ("t1", {"tag": 1, "property": b"/st"}),
                             ("b", {"tag": 7, "childIds": ["t2"]}), ("t2", {"tag": 1, "property": b"op"}))
        self.assertEqual(self.m(from_id=ME, content_data=bold).text_after_mentions, "/stop", "bold runs on in the line")

    def test_a_quote_block_first_is_what_was_quoted(self):
        """A rich text whose first words (past its @s; a POST's past its title) are in a quote block (QUOTE): its text
        starts with them as if typed, so the message says so (starts_quoted), and the core reads no 「！」 there."""
        from larkx._fake import at

        def rich(order, lead=()):
            dic = {"q": {"tag": larkagentx.QUOTE_TAG, "childIds": ["qp"]}, "qp": {"tag": 3, "childIds": ["qt"]},
                   "qt": {"tag": 1, "property": "！转述一下".encode("utf-8")},
                   "p": {"tag": 3, "childIds": ["t"]}, "t": {"tag": 1, "property": "我的看法".encode("utf-8")}}
            dic.update(lead)
            return {"richText": {"elementIds": order, "elements": {"dictionary": dic}}}

        quoted = self.m(from_id=ME, content_data=rich(["q", "p"]))
        self.assertTrue(quoted.text.startswith("！转述一下"), quoted.text)
        self.assertTrue(quoted.starts_quoted)
        self.assertFalse(self.m(from_id=ME, content_data=rich(["p", "q"])).starts_quoted, "its own words first")
        mention = {"p0": {"tag": 3, "childIds": ["a"]}, "a": {"tag": 5, "property": at(ME, "@我")}}
        self.assertTrue(self.m(from_id=ME, content_data=rich(["p0", "q", "p"], mention)).starts_quoted, "past its @s")
        titled = dict(rich(["q", "p"]), title="周报")
        self.assertTrue(self.m(msg_type=2, from_id=ME, content_data=titled).starts_quoted, "past its title")
        self.assertFalse(self.m(msg_type=2, from_id=ME, content_data=dict(rich(["p", "q"]), title="周报")).starts_quoted)
        untitled = self.m(msg_type=2, from_id=ME, content_data=dict(rich(["q", "p"]), title=""))
        self.assertEqual((untitled.type, untitled.starts_quoted), ("POST", True), "a rich text without a title")
        self.assertFalse(larkagentx.rich_starts_quoted({}, None), "nothing to read")

    def test_a_code_block_first_is_an_example(self):
        """A rich text whose first words (past its @s; a POST's past its title) are a code block: starts_code, and the
        core reads no command there ("/cdx 检查" in it is an example)."""
        from unittest import mock

        from larkx._fake import at

        def rich(order, lead=()):
            dic = {"c": {"tag": 31, "property": "/cdx 检查".encode("utf-8")},
                   "p": {"tag": 3, "childIds": ["t"]}, "t": {"tag": 1, "property": "这是一个例子".encode("utf-8")}}
            dic.update(lead)
            return {"richText": {"elementIds": order, "elements": {"dictionary": dic}}}

        # (the code block's own property: the stand-in has no lark_all_pb2, so its words are the property's bytes)
        with mock.patch.object(larkagentx, "code_block_words", lambda tag, prop: prop.decode("utf-8")):
            first = self.m(msg_type=2, from_id=ME, content_data=dict(rich(["c", "p"]), title=""))
            self.assertEqual((first.starts_code, first.starts_quoted), (True, False))
            self.assertTrue(first.text_after_mentions.startswith("/cdx 检查"), first.text_after_mentions)
            self.assertFalse(self.m(msg_type=2, from_id=ME, content_data=dict(rich(["p", "c"]), title="")).starts_code)
            mention = {"p0": {"tag": 3, "childIds": ["a"]}, "a": {"tag": 5, "property": at(ME, "@我")}}
            self.assertTrue(self.m(msg_type=2, from_id=ME, content_data=dict(rich(["p0", "c", "p"], mention),
                                                                            title="")).starts_code, "past its @s")
            self.assertTrue(self.m(msg_type=2, from_id=ME, content_data=dict(rich(["c", "p"]), title="周报")).starts_code,
                            "past its title")
            self.assertTrue(first.has_code)
            self.assertTrue(self.m(msg_type=2, from_id=ME, content_data=dict(rich(["p", "c"]), title="")).has_code)
            # a code block of spaces only: no words of its own (text_after_mentions "这是一个例子"), and still there
            blank = {"richText": {"elementIds": ["p", "c"], "elements": {"dictionary": {
                "p": {"tag": 3, "childIds": ["t"]}, "t": {"tag": 1, "property": "！停".encode("utf-8")},
                "c": {"tag": 31, "property": b" "}}}}}
            empty = self.m(msg_type=2, from_id=ME, content_data=dict(blank, title=""))
            self.assertEqual((empty.text_after_mentions, empty.starts_code, empty.has_code), ("！停", False, True))
            plain = {"richText": {"elementIds": ["p"], "elements": {"dictionary": {
                "p": {"tag": 3, "childIds": ["t"]}, "t": {"tag": 1, "property": "！停".encode("utf-8")}}}}}
            self.assertFalse(self.m(msg_type=2, from_id=ME, content_data=dict(plain, title="")).has_code)

    def test_post_card_system_and_others(self):
        from larkx._fake import text_data

        post = self.m(msg_type=2, content_data=dict(text_data("正文"), title="标题"))
        self.assertEqual((post.type, post.text), ("POST", "标题\n正文"))
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "审批"}, "cardDesc": "待处理", "jsonCard": "{…}"})
        self.assertEqual((card.type, card.text), ("CARD", "审批\n待处理"))
        system = self.m(msg_type=6, content_data={"sysContentValues": {"a": {"items": [{"text": "示例同事甲"}]}}})
        self.assertEqual((system.type, system.text), ("SYSTEM", "示例同事甲"))
        share = self.m(msg_type=9, content="[群分享] 示例群", content_data={"chat": {"name": "示例群"}})
        self.assertEqual((share.type, share.text), ("SHARE_CHAT", "[群分享] 示例群"))
        broken = self.m(msg_type=24, content="[TODO消息解析失败: boom]", content_data=None)
        self.assertEqual((broken.type, broken.text), ("TODO", "[不支持的消息：TODO]"))
        self.assertTrue(broken.unreadable, "not decoded: never answered by 自动代答")
        self.assertFalse(post.unreadable)
        for kind, name in ((4, "TEXT"), (2, "POST")):  # a text not decoded: empty (re-read later), never a placeholder
            undecoded = self.m(msg_type=kind, content="[消息解析失败: boom]", content_data=None, at_me=True)
            self.assertEqual((undecoded.type, undecoded.text, undecoded.unreadable, undecoded.at_me),
                             (name, "", True, True))
        self.assertEqual(self.m(msg_type=15, content_data={"key": "file_v3_v", "name": "a.mp4", "size": 9}).type, "VIDEO")
        self.assertIsNone(self.m(msg_id=""))

    def test_a_card_read_without_its_body_shows_the_last_text_but_says_nothing_of_its_own(self):
        self.b._card_kept["101"] = ("审批\n@我 请确认验收范围", (ME,))  # an earlier reading, with its body and an @ of me
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "审批"}})  # this one: no body
        self.assertEqual(card.text, "审批\n@我 请确认验收范围", "the earlier text, for the eye")
        self.assertEqual((card.at_me, card.unreadable), (False, True), "never 自动代答's: not this reading's words")
        self.assertNotIn(ME, card.mention_ids)
        whole = self.m(msg_type=14, content_data={"cardHeader": {"title": "审批"}, "cardDesc": "已通过"})
        self.assertFalse(whole.unreadable)

    def test_card_body_and_not_its_buttons(self):
        import json as _json

        body = {"schema": "2.0",
                "header": {"title": {"tag": "plain_text", "content": "示例告警"}},
                "body": {"elements": [
                    {"tag": "markdown", "content": "**服务** 示例服务 出现异常 <at id=7003></at>"},
                    {"tag": "div", "text": {"tag": "lark_md", "content": "影响：示例接口"},
                     "fields": [{"text": {"tag": "lark_md", "content": "级别：P1"}}]},
                    {"tag": "button", "text": {"tag": "plain_text", "content": "查看详情"}, "url": "https://example.com"},
                    {"tag": "note", "elements": [{"tag": "plain_text", "content": "来自 示例平台"}]},
                    {"tag": "img", "img_key": "img_v3_x", "alt": {"tag": "plain_text", "content": "图"}},
                ]},
                "i18n_elements": {"en_us": [{"tag": "markdown", "content": "English copy"}]}}
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例告警"}, "cardDesc": "",
                                                  "jsonCard": _json.dumps(body, ensure_ascii=False)})
        self.assertEqual(card.text, "示例告警\n服务 示例服务 出现异常\n影响：示例接口\n级别：P1\n查看详情 https://example.com\n"
                                    "来自 示例平台",
                         "bold's ** dropped; an @ of one not known by name left out; a button that opens an address: "
                         "its words and the address")
        self.assertNotIn("English", card.text)
        long = self.m(msg_type=14, content_data={"jsonCard": _json.dumps({"elements": [
            {"tag": "markdown", "content": "行%d" % i * 50} for i in range(200)]})})
        self.assertLessEqual(len(long.text), larkagentx.CARD_TEXT_MOST)
        self.assertTrue(long.text.endswith("…"))
        bad = self.m(msg_id="102", msg_type=14, content_data={"cardHeader": {"title": "审批"}, "jsonCard": "{not json"})
        self.assertEqual(bad.text, "审批")

    def test_calendar_card(self):
        import json as _json

        cal = {"title": {"element_ids": ["title"], "elements": {"title": {"tag": 1, "property": {"content": "示例同事甲邀请你加入日程"}}}},
               "contents": {"element_ids": ["summary", "time", "attendees"], "elements": {
                   "summary": {"child_ids": ["summary_key", "summary_content"]},
                   "summary_key": {"property": {"content": "主题"}},
                   "summary_content": {"property": {"content": "示例评审会"}},
                   "time": {"child_ids": ["time_key", "time_content"]},
                   "time_key": {"property": {"content": "时间"}},
                   "time_content": {"property": {"content": "2026年11月19日 14:30 - 15:30  (GMT+8)"}},
                   "attendees": {"child_ids": ["attendees_key", "attendees_content"]},
                   "attendees_key": {"property": {"content": "参与者"}},
                   "attendees_content": {"child_ids": ["7001", "7002"]},
                   "7001": {"property": {"content": "示例用户", "user_id": "7001"}},
                   "7002": {"property": {"content": "示例同事甲", "user_id": "7002"}}}},
               "actions": {"element_ids": ["actions"], "elements": {
                   "actions": {"child_ids": ["accept"]}, "accept": {"property": {"content": "接受"}}}},
               "summary": "示例评审会", "location": "示例会议室", "key": "k"}
        m = self.m(msg_type=12, content="[日历] {...}", content_data={"calendar": _json.dumps(cal, ensure_ascii=False)})
        self.assertEqual((m.type, m.text), ("CALENDAR", "[日程] 示例同事甲邀请你加入日程 · 主题：示例评审会 · "
                                            "时间：2026年11月19日 14:30 - 15:30  (GMT+8) · 参与者：示例用户、示例同事甲 · 地点：示例会议室"))
        self.assertNotIn("接受", m.text)
        many = dict(cal)
        many["contents"] = {"element_ids": ["attendees"], "elements": dict(
            {"attendees": {"child_ids": ["attendees_key", "attendees_content"]},
             "attendees_key": {"property": {"content": "参与者"}},
             "attendees_content": {"child_ids": [str(i) for i in range(12)]}},
            **{str(i): {"property": {"content": "人%d" % i}} for i in range(12)})}
        self.assertIn("参与者：人0、人1、人2、人3、人4、人5、人6、人7、等 12 人",
                      self.m(msg_type=12, content_data={"calendar": _json.dumps(many, ensure_ascii=False)}).text)
        odd = self.m(msg_type=12, content="[日历] 原文", content_data={"calendar": "not json"})
        self.assertEqual(odd.text, "[日历] 原文", "unreadable: LarkAgentX's line")
        invite = self.m(msg_type=18, content="", content_data=None)
        self.assertEqual((invite.type, invite.text), ("GENERAL_CALENDAR", "[日程邀请]（详情请在飞书里查看）"))

    def test_shared_calendar_event(self):
        import base64 as _b64

        def vint(n):
            out = bytearray()
            while True:
                b = n & 0x7F
                n >>= 7
                if n:
                    out.append(b | 0x80)
                else:
                    out.append(b)
                    return bytes(out)

        def field(no, v):
            if isinstance(v, int):
                return vint(no << 3) + vint(v)
            v = v.encode("utf-8") if isinstance(v, str) else v
            return vint(no << 3 | 2) + vint(len(v)) + v

        start = 1763620200  # 2026-11-20 14:30 +08:00
        inner = field(1, "示例分享会") + field(2, "7095547010539421698") + field(3, start) + field(4, start + 3600) \
            + field(5, "示例会议室")
        event = field(1, "ad599ca0-3c78-479b-a8e7-ceb0523647fe") + field(2, inner)
        m = self.m(msg_type=16, content="[分享日程] 参与人数=3",
                   content_data={"calendarEvent": _b64.b64encode(event).decode(), "attendeesCount": 3})
        self.assertTrue(m.text.startswith("[分享日程] 示例分享会 · 示例会议室 · "), m.text)
        self.assertIn(time.strftime("%m-%d %H:%M", time.localtime(start)), m.text)
        self.assertTrue(m.text.endswith("3 人参与"))
        as_bytes = self.m(msg_type=16, content="[分享日程] 参与人数=3", content_data={"calendarEvent": event, "attendeesCount": 3})
        self.assertEqual(as_bytes.text, m.text, "LarkAgentX hands the bytes over as they are")
        empty = self.m(msg_type=16, content="[分享日程] 参与人数=0", content_data={"calendarEvent": "", "attendeesCount": 0})
        self.assertEqual(empty.text, "[分享日程] 参与人数=0")
        junk = self.m(msg_type=16, content="[分享日程] 参与人数=0", content_data={"calendarEvent": "@@@"})
        self.assertEqual(junk.text, "[分享日程] 参与人数=0")

    def test_a_newer_card_and_a_decoded_shared_event(self):
        import base64 as _b64
        import json as _json

        def field(no, v):
            v = v.encode("utf-8")
            n, size = len(v), bytearray()
            while True:
                size.append((n & 0x7F) | (0x80 if n > 0x7F else 0))
                n >>= 7
                if not n:
                    break
            return bytes([no << 3 | 2]) + bytes(size) + v

        body = _json.dumps({"elements": [{"tag": "markdown", "content": "示例流水线 构建失败"},
                                         {"tag": "button", "text": {"content": "重试"}}]}, ensure_ascii=False)
        entity = field(1, "plain_text") + field(2, "#FFFFFF") + field(3, "示例构建通知") + field(4, body) \
            + field(5, "img_v3_0abc")
        card = self.m(msg_type=14, content_data={"cardDesc": "", "universalCardEntity": _b64.b64encode(entity).decode()})
        self.assertEqual(card.text, "示例构建通知\n示例流水线 构建失败")
        start = 1763620200
        shared = self.m(msg_type=16, content="[分享日程] 参与人数=2", content_data={"attendeesCount": 2, "calendarEvent": {
            "summary": "示例周会", "startTime": str(start), "endTime": str(start + 3600), "location": {"name": "示例会议室"},
            "key": "ad599ca0-3c78-479b-a8e7-ceb0523647fe"}})
        self.assertTrue(shared.text.startswith("[分享日程] 示例周会 · 示例会议室 · "), shared.text)
        self.assertIn(time.strftime("%m-%d %H:%M", time.localtime(start)), shared.text)

    def test_a_card_with_nothing_handed_over_still_says_it_is_a_card(self):
        self.assertEqual(self.m(msg_type=14, content_data={}).text, "[卡片]（内容请在飞书里查看）")
        linked = self.m(msg_type=14, content_data={"actionUrl": "https://example.com/x", "richtext": {"elements": {}}})
        self.assertEqual(linked.text, "[卡片] https://example.com/x")
        self.assertEqual(self.m(msg_type=14, content_data={"actionUrl": "lark://x"}).text, "[卡片]（内容请在飞书里查看）")

    def test_a_card_read_as_nothing_logs_its_shape_not_its_content(self):
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            self.m(msg_type=16, content="[分享日程]", content_data={"mystery": {"secret": "不要写进日志", "n": 3}, "list": [1, 2]})
            self.m(msg_type=16, content="[分享日程]", content_data={"mystery": {"secret": "另一条", "n": 4}, "list": [5, 6]})
        out = "\n".join(logs.output)
        self.assertEqual(out.count("read as nothing"), 1, "once per shape")
        self.assertIn("mystery:{n:int,secret:str~1}", out)
        self.assertNotIn("不要写进日志", out)

    def test_merge_forward_names_its_senders(self):
        S.api_answers["chatters.PullChattersByIdsRequest"] = {
            "chatters": {"7003000000000000001": {"id": "7003000000000000001", "name": "示例同事丙"}}}
        line = "[合并转发] 示例群 共2条:\n  7003000000000000001: 你好\n  7003000000000000002: 好的"
        m = self.m(msg_type=11, content=line, content_data={"messages": [], "groupChatName": "示例群"})
        self.assertEqual(m.type, "MERGE_FORWARD")
        self.assertIn("  示例同事丙: 你好", m.text)
        self.assertIn("7003000000000000002: 好的", m.text, "unknown: the id stays")

    def test_media(self):
        img = self.m(msg_type=5, content="[图片] imageKey=img_v3_k", content_data={
            "imageV2": {"imageKey": "img_v3_k", "variants": [{"type": 2}, {"type": 1, "size": {"width": 640, "height": 480}}]}})
        self.assertEqual(img.text, "", "LarkAgentX's line names the key: the media says it instead")
        self.assertEqual(len(img.media), 1)
        mm = img.media[0]
        self.assertEqual((mm.kind, mm.width, mm.height), ("image", 640, 480))
        self.assertEqual(larkagentx.parse_ref(mm.ref), ("image", "500", "101", "img_v3_k"))
        f = self.m(msg_type=3, content_data={"key": "file_v3_k", "name": "报告.pdf", "size": 2048, "mime": "application/pdf"}).media[0]
        self.assertEqual((f.kind, f.name, f.size, f.mime), ("file", "报告.pdf", 2048, "application/pdf"))
        self.assertEqual(self.m(msg_type=7, content_data={"key": "k", "size": 5}).media[0].kind, "voice")
        self.assertEqual(self.m(msg_type=10, content_data={"key": "k", "width": 2, "height": 3}).media[0].kind, "sticker")
        self.assertEqual(self.m(msg_type=5, content_data={}).media[0].ref, "", "no key: nothing to fetch")

    def test_threads_and_quotes(self):
        from larkx._fake import text_data

        t = text_data("x")
        in_thread = self.m(root_id="90", parent_id="90", anchor="90", scope="topic", content_data=t)
        self.assertEqual((in_thread.root_id, in_thread.thread_id, in_thread.parent_id), ("90", "90", "90"))
        quote = self.m(root_id="80", parent_id="85", anchor="101", scope="topic", content_data=t)
        self.assertEqual((quote.root_id, quote.thread_id, quote.parent_id), ("", "", "85"),
                         "a quote in the main stream is not a thread")
        topic_root = self.m(scope="topic", anchor="101", content_data=t)
        self.assertEqual((topic_root.root_id, topic_root.thread_id), ("", "101"))
        self.assertEqual(self.m(root_id="0", parent_id="0", content_data=t).root_id, "")

    def test_a_reply_inside_a_direct_chat_s_topic_is_that_topic_s(self):
        # larkx #1719: LarkAgentX gives a direct chat's messages no anchor; a reply in one of its topics carries a
        # negative position (or a thread reply's marks), a quote in the main stream a positive one
        from larkx._fake import text_data

        t = text_data("/agent 接着看")
        dm = dict(chat_type=1, root_id="90", parent_id="90", anchor="", scope="chat", content_data=t)
        reply = self.m(msg_id="140", position=-3, **dm)
        self.assertEqual((reply.root_id, reply.thread_id, reply.parent_id, reply.placement), ("90", "90", "90", ""))
        marked = self.m(msg_id="141", position=0, _placement={"thread_type": 2, "thread_known": True}, **dm)
        self.assertEqual(marked.root_id, "90", "a thread reply's marks say so too")
        quote = self.m(msg_id="142", position=7, **dm)
        self.assertEqual((quote.root_id, quote.thread_id, quote.parent_id), ("", "", "90"), "a quote in the main stream")
        own_root = self.m(msg_id="90", position=-3, **dict(dm, root_id="90"))
        self.assertEqual(own_root.root_id, "", "a message is never its own topic's reply")

    def test_the_topic_a_reply_goes_to_is_never_its_quote_s(self):
        # larkx #1778: the Inbox reply and matefeishu_send(reply_to=…) send into the topic the stored message says it
        # is in (root_id; tests/test_reply_root.py). A main-stream message that quotes an earlier one keeps no root
        # from its quote, also once a topic was opened on it; a reply really inside a topic keeps that topic's root
        from larkx._fake import text_data

        t = text_data("x")
        group = dict(chat_type=2, content_data=t)
        # A quotes O (80) in the main stream; someone opened a topic on A since (its threadId is its own id)
        a = self.m(msg_id="101", root_id="80", parent_id="80", anchor="101", scope="topic", **group)
        self.assertEqual((a.root_id, a.thread_id, a.parent_id), ("", "", "80"))
        # …and before anyone did (no threadId yet: the anchor falls back to the root; the marks tell)
        early = self.m(msg_id="101", root_id="80", parent_id="80", anchor="80", scope="topic",
                       _placement={"thread_type": 0, "thread_known": True, "plain_group": True}, **group)
        self.assertEqual(early.root_id, "")
        in_a = self.m(msg_id="120", root_id="101", parent_id="101", anchor="101", scope="topic", **group)
        self.assertEqual((in_a.root_id, in_a.thread_id), ("101", "101"), "a reply in A's topic is A's")
        dm = dict(chat_type=1, root_id="90", parent_id="90", anchor="", scope="chat", content_data=t)
        self.assertEqual(self.m(msg_id="142", position=7, **dm).root_id, "", "a direct chat's quote (positive position)")
        self.assertEqual(self.m(msg_id="140", position=-3, **dm).root_id, "90", "its old topic's reply (negative)")
        self.assertEqual(self.m(msg_id="150", **group).root_id, "", "a plain message")
        topic_group = self.m(msg_id="160", chat_id="502", root_id="60", parent_id="60", anchor="60", scope="topic", **group)
        self.assertEqual(topic_group.root_id, "60", "a topic group's reply")
        self.assertEqual(self.m(msg_id="170", root_id="0", parent_id="0", anchor="0", **group).root_id, "", 'a root of "0"')

    def test_where_a_message_shows(self):
        from larkx._fake import text_data

        t = text_data("x")
        thread = dict(root_id="90", parent_id="95", anchor="90", scope="topic", content_data=t)
        self.assertEqual(self.m(**thread).placement, "thread", "a reply only in the thread")
        sync = {"thread_type": 2, "send_to_chat": False, "sync_type": 2, "sync_related": "96", "sync_root": "90"}
        self.assertEqual(self.m(_placement=sync, **thread).placement, "thread_chat", "also sent to the chat")
        old = {"thread_type": 2, "send_to_chat": True, "sync_type": 0, "sync_related": "", "sync_root": ""}
        self.assertEqual(self.m(msg_id="102", _placement=old, **thread).placement, "thread_chat", "the older mark")
        self.assertEqual((self.b._synced["101"], self.b._synced["102"]), ("sync", "send"), "how: a reply copies it")
        alone = {"thread_type": 2, "send_to_chat": False, "sync_type": 0, "sync_related": "", "sync_root": ""}
        self.assertEqual(self.m(msg_id="103", _placement=alone, **thread).placement, "thread")
        self.assertNotIn("103", self.b._synced)
        quote = self.m(root_id="90", parent_id="95", anchor="104", scope="topic", msg_id="104", content_data=t)
        self.assertEqual(quote.placement, "chat", "a quote in the main stream")
        self.assertEqual(self.m(content_data=t).placement, "chat", "a plain group message")
        # a quote in the main stream no one replied to in its thread has no threadId: the anchor is its root
        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群"}  # known as an ordinary group
        bare = dict(root_id="90", parent_id="90", anchor="90", scope="topic", content_data=t)
        none = dict(alone, thread_type=0, thread_known=True)
        q = self.m(msg_id="111", _placement=none, **bare)
        self.assertEqual((q.placement, q.root_id, q.thread_id, q.parent_id), ("chat", "", "", "90"),
                         "a live push says a quote in the main stream, not a thread reply")
        rooted = self.m(msg_id="112", _placement=dict(none, thread_type=1), **bare)  # a quote that opened a thread
        self.assertEqual((rooted.placement, rooted.root_id), ("chat", ""))
        self.assertEqual(self.m(msg_id="113", **bare).root_id, "90", "read from history: no marks, the old reading")
        # Feishu leaves threadMessageType unset on a quote in the main stream (a proto2 field: it reads as 0)
        unset = {"thread_type": 0, "thread_known": False, "send_to_chat": False, "sync_type": 0, "sync_related": "",
                 "sync_root": ""}
        q = self.m(msg_id="130", _placement=unset, **bare)
        self.assertEqual((q.placement, q.root_id, q.thread_id), ("chat", "", ""), "unset: a quote in the main stream")
        with self.assertLogs("openmate.larkx", level="INFO") as logs:  # the account's own quote says what it carried
            self.m(msg_id="135", from_id=ME, _placement=unset, **bare)
        self.assertTrue(any("own message 135: threadMessageType=unset" in x and "read as chat" in x
                            for x in logs.output), logs.output)
        # unset, with the marks of a thread reply also sent to the chat: what it was read as stays
        synced = dict(unset, sync_type=2, sync_root="90")
        kept = self.m(msg_id="116", _placement=synced, **bare)
        self.assertEqual((kept.placement, kept.root_id), ("thread_chat", "90"), "a thread reply's marks: the old reading")
        kept = self.m(msg_id="131", _placement=dict(unset, sync_root="90"), **bare)
        self.assertEqual(kept.root_id, "90")
        S.chats["505"] = {"id": "505", "type": 2, "name": "示例话题群", "chatMode": 3}
        topic = self.m(chat_id="505", msg_id="115", _placement=none, **bare)
        self.assertEqual((topic.placement, topic.root_id), ("thread", "90"), "a thread-first group keeps the old reading")
        S.chats["506"] = R.ConnectionError("down")  # not known which kind of group: the old reading
        self.assertEqual(self.m(chat_id="506", msg_id="117", _placement=none, **bare).root_id, "90")
        S.chats["507"] = {"id": "507", "type": 2, "name": "示例群"}  # read once, kept
        self.assertEqual(self.m(chat_id="507", msg_id="118", _placement=none, **bare).root_id, "")
        self.m(chat_id="507", msg_id="119", _placement=none, **bare)
        self.assertEqual(S.chat_info_calls.count("507"), 1)
        S.chats["508"] = {"id": "508", "name": "示例群"}  # its record does not say which kind of chat
        self.assertEqual(self.m(chat_id="508", msg_id="123", _placement=none, **bare).root_id, "90", "not known")
        self.b._chats["507"] = (0.0, self.b._chats["507"][1])  # known as ordinary a while ago, thread-first now
        S.chats["507"] = {"id": "507", "type": 2, "name": "示例群", "chatMode": 2}
        self.assertEqual(self.m(chat_id="507", msg_id="124", _placement=none, **bare).root_id, "90", "read again")
        # a read of the chat's record for anything else says its kind too
        S.chats["509"] = {"id": "509", "type": 2, "name": "示例群"}
        self.assertEqual(self.m(chat_id="509", msg_id="125", _placement=none, **bare).root_id, "", "an ordinary one")
        S.chats["509"] = {"id": "509", "type": 2, "name": "示例群", "chatMode": 3}
        self.b._chat_read(self.b._client, "509")
        self.assertEqual(self.m(chat_id="509", msg_id="126", _placement=none, **bare).root_id, "90", "now thread-first")
        # the recent chats say a group is thread-first now
        S.chats["512"] = {"id": "512", "type": 2, "name": "示例群"}
        self.assertEqual(self.m(chat_id="512", msg_id="129", _placement=none, **bare).root_id, "")
        S.api_answers["chats.PullRecentChatsRequest"] = {
            "chats": {"512": {"id": "512", "type": 2, "name": "示例群", "chatMode": 3}}, "orderedChatIds": ["512"]}
        self.b.recent_chats(5)
        self.assertEqual(self.m(chat_id="512", msg_id="128", _placement=none, **bare).root_id, "90")
        # signed out while the record was read: not known; the same account signed in again (a new client) is it
        S.chats["514"] = {"id": "514", "type": 2, "name": "示例群"}
        me, read = self.b._me, self.b._chat_read
        def away(c, chat_id, who=None):
            got = read(c, chat_id, who)
            self.b._me = None
            return got
        self.b._chat_read = away
        self.assertFalse(self.b._plain_group(self.b._client, "514", 2, ME))
        self.b._me, self.b._chat_read = me, read
        self.b._chats.pop("514", None)
        again = type("Again", (), {"get_chat_info": staticmethod(self.b._client.get_chat_info)})()
        self.assertTrue(self.b._plain_group(again, "514", 2, ME), "the same account's new client")
        # another account, or none, asks nothing
        n = len(S.chat_info_calls)
        self.assertFalse(self.b._plain_group(self.b._client, "513", 2, "other"))
        self.assertFalse(self.b._plain_group(self.b._client, "513", 2, ""))
        self.assertEqual(len(S.chat_info_calls), n)
        self.assertEqual(self.m(chat_id="504", chat_type=1, root_id="90", anchor="90", content_data=t).placement, "",
                         "a direct chat")
        self.b._peers["501"] = "7003"  # known as a direct chat, though the push did not say so
        self.assertEqual(self.m(chat_id="501", msg_id="109", content_data=t).placement, "")
        self.assertEqual(self.m(scope="topic", anchor="101", content_data=t).placement, "", "a thread-first group's root")
        marked = dict(alone, thread_type=2)  # its marks say a thread reply, it was not read as one: the old way
        self.assertEqual(self.m(msg_id="105", _placement=marked, content_data=t).placement, "")
        S.thread_chats.add("503")  # a thread-first group whose root was read as a plain message
        self.assertEqual(self.m(chat_id="503", msg_id="106", from_id=ME, content_data=t).placement, "", "asked: mine")
        self.assertEqual(self.m(chat_id="503", msg_id="107", content_data=t).placement, "chat", "others' never ask")
        copy = {"thread_type": 0, "send_to_chat": False, "sync_type": 1, "sync_related": "101", "sync_root": "90"}
        c = self.m(msg_id="108", _placement=copy, content_data=t)
        self.assertEqual((c.same_as, c.placement), ("101", "chat"), "the main stream's copy of a thread reply")
        self.assertEqual(self.m(_placement=sync, **thread).same_as, "", "the reply itself is no copy")
        nameless = dict(copy, sync_related="")
        self.assertEqual(self.m(msg_id="110", _placement=nameless, content_data=t).same_as, "110", "still a copy")
        for i in range(larkagentx.SYNCED_KEEP + 5):
            self.m(msg_id=str(1000 + i), _placement=sync, **thread)
        self.assertEqual(len(self.b._synced), larkagentx.SYNCED_KEEP, "only the newest are remembered")
        self.assertIn(str(1000 + larkagentx.SYNCED_KEEP + 4), self.b._synced)

    def test_a_quote_of_a_thread_root_shows_in_the_main_stream(self):
        # quoting, in the main stream, a message that is already a thread's root: its threadId is that thread's
        # (the anchor is the root), and only threadMessageType tells it from a reply in the thread
        from larkx._fake import text_data

        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群"}
        none = {"thread_type": 0, "thread_known": True, "send_to_chat": False, "sync_type": 0, "sync_related": "",
                "sync_root": ""}
        opened = dict(root_id="120", parent_id="120", anchor="120", scope="topic", content_data=text_data("x"))
        q = self.m(msg_id="121", _placement=none, **opened)
        self.assertEqual((q.placement, q.root_id, q.thread_id, q.parent_id), ("chat", "", "", "120"),
                         "a quote of a thread's root shows in the main stream")
        r = self.m(msg_id="122", _placement=dict(none, thread_type=2), **opened)
        self.assertEqual((r.placement, r.root_id, r.thread_id), ("thread", "120", "120"), "a reply in that thread")
        # as Feishu pushes it: threadMessageType unset on the quote
        q = self.m(msg_id="123", _placement=dict(none, thread_known=False), **opened)
        self.assertEqual((q.placement, q.root_id, q.thread_id, q.parent_id), ("chat", "", "", "120"),
                         "the quote as pushed: no thread kind at all")

    def test_positions_always_grow(self):
        from larkx._fake import text_data

        S.chats["600"] = {"id": "600", "type": 2, "lastMessagePosition": 40}
        lone = self.m(chat_id="600", position=None, content_data=text_data("话题里的回复"))
        self.assertEqual(lone.position, 40, "no position of its own: the chat's newest")
        self.m(chat_id="600", position=41, content_data=text_data("新的"))
        self.assertEqual(self.m(chat_id="600", position=0, content_data=text_data("y")).position, 41)

    def test_refs(self):
        ref = larkagentx.media_ref("file", "500", "101", "file_v3:odd/key")
        self.assertEqual(larkagentx.parse_ref(ref), ("file", "500", "101", "file_v3:odd/key"))
        for bad in ("", "img:example-1", "lx1:image:500:101", "lx1:image:abc:101:k", "lx2:image:500:101:k",
                    "lx1:nope:500:101:k", "lx1:image:500:101:"):
            self.assertIsNone(larkagentx.parse_ref(bad), bad)


# ---------------------------------------------------------------- sign-in


class LoginTest(Base):
    def test_qr_states(self):
        b = self.backend()
        qr = b.login_start()
        self.assertEqual(json.loads(qr.url), {"qrlogin": {"token": "qr-token-1"}})
        self.assertTrue(qr.state.startswith("qr_") and len(qr.state) > 20)
        self.assertEqual(b.login_poll(qr.state), "waiting")
        S.qr_script = [(False, None, 2)]
        self.assertEqual(b.login_poll(qr.state), "scanned")
        self.assertEqual(b.login_poll(qr.state), "scanned", "still scanned while the phone has not confirmed")
        S.qr_script = [(True, {"next_step": "done"}, 0)]
        self.assertEqual(b.login_poll(qr.state), "confirmed")
        self.assertEqual(b.login_poll(qr.state), "confirmed", "asked again: no new poll")
        self.assertEqual(b.login_poll("qr_unknown"), "expired")
        ql = b._qr[qr.state]["ql"]
        self.assertTrue(all(interval >= timeout for timeout, interval in ql.waits), "one poll per call")

    def test_expired_and_cancelled(self):
        b = self.backend()
        for status in (5, 3, 4):
            qr = b.login_start()
            S.qr_script = [(False, {"step_info": {"status": status}}, status)]
            self.assertEqual(b.login_poll(qr.state), "expired")
            self.assertEqual(b.login_poll(qr.state), "expired", "a finished flow is gone")
        qr = b.login_start()
        b._qr[qr.state]["at"] -= larkagentx.QR_LIFE + 1
        self.assertEqual(b.login_poll(qr.state), "expired")

    def test_finish_hands_over_credentials_and_writes_nothing(self):
        b = self.backend()
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {ME: {"id": ME, "name": "示例用户"}}}
        qr = b.login_start()
        S.qr_script = [(True, {}, 0)]
        b.login_poll(qr.state)
        done = b.login_finish(qr.state)
        self.assertEqual((done.account.id, done.account.name), (ME, "示例用户"))
        c = done.credentials
        self.assertEqual(c["cookies"]["session"], "session-cookie-secret")
        self.assertEqual((c["user_id"], c["app_key"], c["device_id"], c["region"], c["user_name"]),
                         (ME, "appkey-1", "device-1", "feishu", "示例用户"))
        json.dumps(c)
        self.assertTrue(S.saves, "LarkAgentX saved its credentials…")
        for dirpath, dirnames, filenames in os.walk(self.data):
            self.assertEqual(filenames, [], "…but nothing reached the disk")
        self.assertNotIn(qr.state, b._qr)
        with self.assertRaises(BackendError):
            b.login_finish(qr.state)

    def test_finish_failures(self):
        b = self.backend()
        qr = b.login_start()
        with self.assertRaises(BackendError):
            b.login_finish(qr.state)  # not confirmed
        for knob in ("finish_error", "finish_app_key"):
            S.reset()
            if knob == "finish_error":
                S.finish_error = sys.modules["larkx.auth"].AuthExpired("no session")
            else:
                S.finish_app_key = ""
            qr = b.login_start()
            S.qr_script = [(True, {}, 0)]
            b.login_poll(qr.state)
            with self.assertRaises(BackendError) as e:
                b.login_finish(qr.state)
            self.assertNotIn("session", e.exception.message)
        self.assertIsNone(b._session()[0])

    def test_network_errors_are_sentences(self):
        b = self.backend()
        S.qr_init_error = R.ConnectionError("https://accounts.example/?token=secret")
        with self.assertRaises(BackendError) as e:
            b.login_start()
        self.assertEqual(e.exception.kind, "unreachable")
        self.assertNotIn("secret", e.exception.message)
        S.qr_init_error = R.ProxyError("proxy http://user:pass@proxy.example")
        with self.assertRaises(BackendError) as e:
            b.login_start()
        self.assertEqual(e.exception.kind, "proxy")
        self.assertNotIn("pass", e.exception.message)

    def test_flows_are_bounded(self):
        b = self.backend()
        states = [b.login_start().state for _ in range(10)]
        self.assertLessEqual(len(b._qr), larkagentx.QR_KEEP)
        self.assertIn(states[-1], b._qr)


class RestoreTest(Base):
    def test_restore(self):
        b = self.backend()
        acct = b.restore(dict(CREDS))
        self.assertEqual((acct.id, acct.name), (ME, "示例用户"))
        self.assertEqual(self.rotated, [], "nothing changed: nothing to seal again")
        self.assertEqual(b._client.auth.cookies, CREDS["cookies"])

    def test_filled_in_credentials_are_handed_back(self):
        b = self.backend()
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {ME: {"name": "示例用户"}}}
        c = dict(CREDS, app_key="", user_name="")
        b.restore(c)
        self.assertEqual(len(self.rotated), 1)
        self.assertEqual((self.rotated[0]["app_key"], self.rotated[0]["user_name"]), ("appkey-fetched", "示例用户"))
        # LarkAgentX saving again later (a refreshed token) reaches the core too, once per change
        auth = b._client.auth
        auth.csrf_token = "csrf-2"
        auth.save()
        auth.save()
        self.assertEqual([r["csrf_token"] for r in self.rotated[1:]], ["csrf-2"])

    def test_a_prepared_restore_keeps_nothing_until_it_is_taken(self):
        b = self.backend()
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {ME: {"name": "示例用户"}}}
        c = dict(CREDS, app_key="", user_name="")  # LarkAgentX fills these in: renewed credentials to hand over
        ready = b.prepare_restore(c)
        self.assertEqual(ready.account.id, ME)
        self.assertEqual(b._session(), (None, None), "no session before the core took it")
        self.assertEqual(self.rotated, [], "no credentials handed over before the core took it")
        ready.drop()
        self.assertEqual(b._session(), (None, None))
        self.assertEqual(self.rotated, [])
        ready = b.prepare_restore(c)
        self.assertEqual(ready.take().id, ME)
        self.assertEqual(b._session()[1].id, ME)
        self.assertEqual([r["app_key"] for r in self.rotated], ["appkey-fetched"], "handed over once taken")

    def test_a_prepared_restore_taken_after_a_logout_is_let_go(self):
        b = self.backend()
        ready = b.prepare_restore(dict(CREDS))
        b.logout()  # signed out here while the core checked it
        with self.assertRaises(BackendError):
            ready.take()
        self.assertEqual(b._session(), (None, None))

    def test_expired_only_when_refused_twice(self):
        b = self.backend()
        S.tickets = ["expired", "expired"]
        with self.assertRaises(SignInRefused):  # a refusal: the core may try it again later
            b.restore(dict(CREDS))
        S.reset()
        S.tickets = ["expired", "ok"]
        self.assertEqual(b.restore(dict(CREDS)).id, ME, "one refusal is a hiccup")

    def test_network_is_not_expiry(self):
        b = self.backend()
        S.tickets = [R.ConnectionError("down")]
        with self.assertRaises(BackendError) as e:
            b.restore(dict(CREDS))
        self.assertNotIsInstance(e.exception, CredentialsExpired)
        self.assertEqual(e.exception.kind, "unreachable")
        # LarkClient folds a network error into "invalid": the ticket is asked again before calling it expired
        S.reset()
        S.tickets = ["ok", R.ConnectionError("down"), "ok"]
        with self.assertRaises(BackendError) as e:
            b.restore(dict(CREDS))
        self.assertNotIsInstance(e.exception, CredentialsExpired)

    def test_bad_credentials(self):
        b = self.backend()
        for c in ({}, {"cookies": {}}, dict(CREDS, user_id=""), "nope"):
            with self.assertRaises(CredentialsExpired) as e:
                b.restore(c)
            self.assertNotIsInstance(e.exception, SignInRefused, "nothing to try again: final")
        with self.assertRaises(CredentialsExpired) as e:
            self.backend("lark").restore(dict(CREDS))
        self.assertIn("区域", e.exception.message)
        self.assertNotIsInstance(e.exception, SignInRefused, "another region: final")

    def test_logout_forgets(self):
        b = self.signed_in()
        b.logout()
        self.assertEqual(b._session(), (None, None))
        with self.assertRaises(SendRejected):
            b.send("500", "x")


class SwitchTest(Base):
    """A sign-out (and the next account's sign-in) while a request of the session before is still out: its answer is
    never the next session's."""

    def test_a_restore_begun_before_a_logout_does_not_take_the_session(self):
        b = self.backend()
        real = b._check_ticket

        def ticket(auth):  # the restore asks the service; the user signs out meanwhile
            real(auth)
            b.logout()

        b._check_ticket = ticket
        with self.assertRaises(BackendError):
            b.restore(dict(CREDS))
        self.assertEqual(b._session(), (None, None), "the account before came back after the logout")
        self.assertEqual(self.rotated, [])
        b._check_ticket = real
        self.assertEqual(b.restore(dict(CREDS)).id, ME, "a restore begun after it works")

    def test_what_the_session_before_asked_is_not_kept_for_the_next(self):
        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群", "memberCount": 5, "lastMessagePosition": 10}
        b = self.signed_in()
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {"7004": {"name": "示例同事丁"}}}
        real_name = b._chatter_name

        def name_then_out(client, uid):
            out = real_name(client, uid)
            b.logout()  # signed out while the name was on its way
            return out

        b._chatter_name = name_then_out
        self.assertEqual(b.user_name("7004"), "示例同事丁")
        self.assertEqual(b._names, {}, "a name the session before asked for, kept for the next")
        b = self.signed_in()
        real_chat = b._chat_of

        def chat_then_out(chat_id, info):
            out = real_chat(chat_id, info)
            b.logout()
            return out

        b._chat_of = chat_then_out
        self.assertEqual(b.chat_info("500").id, "500")
        self.assertEqual(b._chats, {}, "a chat the session before asked about, kept for the next")

    def test_a_logout_forgets_the_chats(self):
        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群", "memberCount": 5, "lastMessagePosition": 10}
        b = self.signed_in()
        b.chat_info("500")
        b._learn_peer("600", "7003", ME)
        self.assertIn("500", b._chats)
        self.assertEqual(b._peers, {"600": "7003"})
        b.logout()
        self.assertEqual((b._chats, b._peers), ({}, {}), "the account before's chats and its direct chats' people")

    def test_the_same_account_scanned_again_keeps_what_it_asked(self):
        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群", "memberCount": 5, "lastMessagePosition": 10}
        b = self.signed_in()
        real_chat = b._chat_of

        def chat_then_again(chat_id, info):  # the same account signs in again (a new client) while it is asked
            out = real_chat(chat_id, info)
            b.restore(dict(CREDS))
            return out

        b._chat_of = chat_then_again
        b.chat_info("500")
        self.assertIn("500", b._chats, "the same account's answer is its own")

    def test_a_restore_never_takes_the_place_of_another_accounts_session(self):
        b = self.backend()
        other = b.restore(dict(CREDS, user_id="7999", user_name="另一个示例用户"))  # signed in as another (a QR)
        with self.assertRaises(BackendError):
            b.restore(dict(CREDS))  # the saved sign-in of the one before, restored late
        self.assertEqual(b._session()[1].id, other.id, "a late restore took the other account's place")


class CacheExpiryTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        S.api_answers["chats.PullChatChattersRequest"] = {"chatters": {"7003": {"name": "示例同事丙"}}}
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {
            "7003": {"id": "7003", "name": "示例同事丙", "avatar": {"key": "v3_p"}},
            "7004": {"id": "7004", "name": "示例同事丁"},
            "7005": {"id": "7005", "avatar": {"key": "v3_q"}},
        }}

    def test_member_writes_prune_expired_lists_at_intervals(self):
        b = self.b
        request = "chats.PullChatChattersRequest"
        members = S.api_answers[request]
        with patch.object(time, "monotonic", return_value=10000.0) as clock:
            b.chat_members("500")
            expiry = clock.return_value + larkagentx.MEMBERS_TTL
            clock.return_value = expiry - 1
            kept = b.chat_members("501")
            clock.return_value = expiry
            S.api_answers[request] = R.ConnectionError("down")
            with self.assertRaises(BackendError):
                b.chat_members("500")
            S.api_answers[request] = members
            b.chat_members("502")
            self.assertIn("500", b._members)

            clock.return_value = expiry + larkagentx.CACHE_PRUNE_INTERVAL
            b.chat_members("503")
            self.assertNotIn("500", b._members)
            S.api_answers[request] = R.ConnectionError("down")
            self.assertEqual(b.chat_members("501"), kept)
            with self.assertRaises(BackendError):
                b.chat_members("500")

    def test_avatar_writes_prune_expired_keys_and_keep_fresh_empty_keys(self):
        b = self.b
        request = "chatters.PullChattersByIdsRequest"
        chatters = S.api_answers[request]
        with patch.object(time, "monotonic", return_value=10000.0) as clock:
            self.assertEqual(b._person_avatar("7003"), "v3_p")
            expiry = clock.return_value + larkagentx.NAME_TTL
            clock.return_value = expiry - larkagentx.CACHE_PRUNE_INTERVAL
            self.assertEqual(b._person_avatar("7004"), "")
            clock.return_value = expiry
            self.assertIsNone(b._person_avatar("7003", ask=False))
            S.api_answers[request] = R.ConnectionError("down")
            self.assertIsNone(b._person_avatar("7003"))
            self.assertIn("7003", b._person_avatars)

            S.api_answers[request] = chatters
            self.assertEqual(b._person_avatar("7005"), "v3_q")
            self.assertNotIn("7003", b._person_avatars)
            self.assertIsNone(b._person_avatar("7003", ask=False))
            self.assertEqual(b._person_avatar("7004", ask=False), "")

    def test_expired_group_name_falls_back_to_global_name(self):
        b = self.b
        names = b._known_names("500", ME)
        S.user_names[("7003", "500")] = "群昵称"
        with patch.object(time, "monotonic", return_value=10000.0) as clock:
            self.assertEqual(b.user_name("7003", "500"), "群昵称")
            expiry = clock.return_value + larkagentx.NAME_TTL
            clock.return_value += larkagentx.CACHE_PRUNE_INTERVAL
            self.assertEqual(b.user_name("7003"), "示例同事丙")

            clock.return_value = expiry
            self.assertEqual(names.get("7003", "7003"), "示例同事丙")
            clock.return_value += larkagentx.CACHE_PRUNE_INTERVAL
            self.assertEqual(names.get("7003", "7003"), "7003")

    def test_empty_group_name_falls_back_to_global_name(self):
        b = self.b
        with patch.object(time, "monotonic", return_value=10000.0):
            self.assertEqual(b.user_name("7006", "500"), "")
            S.api_answers["chatters.PullChattersByIdsRequest"]["chatters"]["7006"] = {"name": "全局名字"}
            self.assertEqual(b.user_name("7006"), "全局名字")

            asked = len(S.api_calls)
            self.assertEqual(b._known_names("500", ME).get("7006", "7006"), "全局名字")
            self.assertEqual(b.user_name("7006", "500"), "")
            self.assertEqual(len(S.api_calls), asked)

    def test_fresh_group_name_takes_precedence_over_global_name(self):
        b = self.b
        S.user_names[("7003", "500")] = "群昵称"
        with patch.object(time, "monotonic", return_value=10000.0):
            self.assertEqual(b.user_name("7003", "500"), "群昵称")
            self.assertEqual(b.user_name("7003"), "示例同事丙")
            self.assertEqual(b._known_names("500", ME).get("7003"), "群昵称")

    def test_name_writes_prune_expired_names(self):
        b = self.b
        with patch.object(time, "monotonic", return_value=10000.0) as clock:
            self.assertEqual(b.user_name("7003"), "示例同事丙")
            clock.return_value += larkagentx.NAME_TTL
            self.assertIn(("7003", ""), b._names)

            self.assertEqual(b.user_name("7004"), "示例同事丁")
            self.assertNotIn(("7003", ""), b._names)
            self.assertIn(("7004", ""), b._names)

    def test_user_name_asks_service_again_at_expiry(self):
        b = self.b
        request = "chatters.PullChattersByIdsRequest"
        with patch.object(time, "monotonic", return_value=10000.0) as clock:
            self.assertEqual(b.user_name("7003"), "示例同事丙")
            expiry = clock.return_value + larkagentx.NAME_TTL
            S.api_answers[request]["chatters"]["7003"]["name"] = "改名后的同事"
            asked = len(S.api_calls)

            clock.return_value = expiry - 1
            self.assertEqual(b.user_name("7003"), "示例同事丙")
            self.assertEqual(len(S.api_calls), asked)

            clock.return_value = expiry
            self.assertEqual(b.user_name("7003"), "改名后的同事")
            self.assertEqual(S.api_calls[asked:], [(request, {"chatterIds": ["7003"]})])

    def test_member_writes_prune_expired_names_and_keep_fresh_entries(self):
        b = self.b
        with patch.object(time, "monotonic", return_value=10000.0) as clock:
            self.assertEqual(b.user_name("7003"), "示例同事丙")
            expiry = clock.return_value + larkagentx.NAME_TTL
            clock.return_value = expiry - larkagentx.NAME_MISS_TTL
            self.assertEqual(b.user_name("7006", "500"), "")
            clock.return_value = expiry - larkagentx.CACHE_PRUNE_INTERVAL
            self.assertEqual(b.user_name("7004"), "示例同事丁")
            self.assertEqual(b.user_name("7007", "500"), "")

            clock.return_value = expiry
            b.chat_members("501")
            self.assertNotIn(("7003", ""), b._names)
            self.assertNotIn(("7006", "500"), b._names)
            self.assertIn(("7004", ""), b._names)
            self.assertIn(("7007", "500"), b._names)

    def test_expired_chats_still_affect_reads_after_a_sweep(self):
        b = self.b
        S.chats["500"] = {"id": "500", "type": 2, "chatMode": 3, "name": "话题群"}
        with patch.object(time, "monotonic", return_value=10000.0) as clock:
            self.assertTrue(b.chat_info("500").topic)
            clock.return_value += larkagentx.CHAT_TTL
            b.chat_members("501")

            self.assertTrue(b._topic_group(b._client, "500", ask=False))
            S.chats["500"] = R.ConnectionError("down")
            with self.assertRaises(BackendError):
                b.chat_info("500")

    def test_switching_accounts_clears_fresh_cached_values(self):
        b = self.b
        with patch.object(time, "monotonic", return_value=10000.0):
            self.assertTrue(b.chat_members("500"))
            self.assertEqual(b._person_avatar("7003"), "v3_p")
            S.user_names[("7003", "500")] = "群昵称"
            self.assertEqual(b.user_name("7003", "500"), "群昵称")
            S.chats["500"] = {"id": "500", "type": 2, "name": "群"}
            self.assertEqual(b.chat_info("500").name, "群")

            qr = b.login_start()
            S.user_id = "7999"
            S.qr_script = [(True, {}, 0)]
            self.assertEqual(b.login_poll(qr.state), "confirmed")
            self.assertEqual(b.login_finish(qr.state).account.id, "7999")
            self.assertFalse(b._members or b._person_avatars or b._names or b._chats)


# ---------------------------------------------------------------- thread-first chats and @s


class ThreadFirstAndMentionsTest(unittest.TestCase):
    def test_wire_varints(self):
        V = larkagentx.wire_varints
        self.assertEqual(V(b"\x10\xa9\x2d"), {2: [5801]})
        for bad in (b"\x00\x00\x10\xa9\x2d", b"\x10" + b"\xff" * 10 + b"\x01", b"\x10\xa9", b"\x0a\x05ab"):
            self.assertIsNone(V(bad), bad)

    def test_mention_pieces(self):
        from openmate_core.textutil import mention_pieces as P, mention_spans, span_pieces

        self.assertEqual(P("请 @张三 看，@李四 也看", [("1", "张三"), ("2", "李四")]),
                         [("text", "请 "), ("at", "1"), ("text", " 看，"), ("at", "2"), ("text", " 也看")])
        self.assertEqual(P("请看一下", [("1", "张三"), ("2", "李四")]),
                         [("at", "1"), ("text", " "), ("at", "2"), ("text", " "), ("text", "请看一下")],
                         "not written: in front")
        self.assertEqual(P(" 请看", [("1", "张三")]), [("at", "1"), ("text", " 请看")], "a space there already")
        self.assertEqual(P("@张三丰 和 @张三", [("1", "张三丰"), ("2", "张三")]),
                         [("at", "1"), ("text", " 和 "), ("at", "2")], "a longer name first: each its own")
        self.assertEqual(P("@张三 和 @张三丰", [("1", "张三"), ("2", "张三丰")]),
                         [("at", "1"), ("text", " 和 "), ("at", "2")], "a shorter name never takes a longer one's place")
        self.assertEqual(P("@张三 @张三", [("1", "张三")]), [("at", "1"), ("text", " @张三")], "the first place only")
        self.assertEqual(P("See @Annette and @Ann", [("1", "Ann"), ("2", "Annette")]),
                         [("text", "See "), ("at", "2"), ("text", " and "), ("at", "1")], "the longest name at a place")
        self.assertEqual(P("@Annette, @Annette, @Ann", [("2", "Annette"), ("1", "Ann")]),
                         [("at", "2"), ("text", ", @Annette, "), ("at", "1")], "never Ann's + 'ette'")
        text, spans = mention_spans("Lee asked @Ann Lee to reply", [("1", "Ann"), ("2", "Ann Lee")])
        self.assertEqual((text, spans), ("@Ann Lee asked @Ann Lee to reply", [("1", "Ann", 0), ("2", "Ann Lee", 15)]))
        self.assertEqual(span_pieces(text, spans), [("at", "1"), ("text", " Lee asked "), ("at", "2"), ("text", " to reply")],
                         "built from the places, never searched again (no swap)")
        self.assertEqual(P("x", [("1", "")]), [("at", "1"), ("text", " "), ("text", "x")], "no name: in front")


# ---------------------------------------------------------------- sends


class SendTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        S.chats.update({"500": {"id": "500", "type": 2, "name": "示例项目群"}, "501": {"id": "501", "type": 1},
                        "502": {"id": "502", "type": 2, "chatMode": 2}})
        S.thread_chats.add("502")
        # as_new_topic on the fake packet (a dict; the real one: the smoke test)
        self.addCleanup(setattr, larkagentx, "as_new_topic", larkagentx.as_new_topic)
        larkagentx.as_new_topic = lambda pkt: dict(pkt, new_topic=True)

    def last(self):
        return S.posts[-1]

    def test_plain_thread_and_quote(self):
        b = self.b
        self.assertEqual(b.send("500", "你好"), "9001")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("", False))
        b.send("500", "进话题", reply_to="90", root="90")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("90", True))
        b.send("500", "引用回复", reply_to="85")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("85", False), "stays in the main stream")
        b.send("501", "私聊里", reply_to="70", root="70")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("70", False), "a direct chat quotes")
        b.send("502", "话题群", reply_to="60", root="60")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("60", False), "a topic group's own way")
        self.assertEqual(self.last()["text"], "话题群")

    def test_into_a_direct_chat_s_topic_under_its_root(self):
        # larkx #1719: a reply to a request inside a direct chat's topic goes under the topic's root (the shape Feishu
        # took for the topic opened there), never a topic whose root is the request itself
        b = self.b
        b.send("501", "话题里的回答", reply_to="71", root="70")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("70", True))
        b.send("501", "主界面的回答", reply_to="72", root="72")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("72", False), "a quote, as before")
        b.send("501", "只引用", reply_to="73")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("73", False))

    def test_an_answer_without_a_message_id_is_said_in_the_log(self):
        b = self.b
        for answer, words in ((b"empty", "without a message id"), (b"garbage", "unreadable")):
            S.post_answers = [answer]
            with self.assertLogs("openmate.larkx", level="WARNING") as logs, self.assertRaises(BackendError) as e:
                b.send("501", "x", reply_to="71", root="70")
            self.assertEqual(e.exception.kind, "unknown")
            self.assertTrue(any(words in x and "chat 501 (under 70)" in x for x in logs.output), logs.output)
            self.assertFalse(any("x" == x.rsplit(":", 1)[-1].strip() for x in logs.output), "never its words")

    def test_only_as_the_account_asked_for(self):
        b = self.b
        n = len(S.posts)
        with self.assertRaises(SendRejected):
            b.send("500", "以别人的身份", account="7999")
        self.assertEqual(len(S.posts), n, "nothing sent as another account")
        self.assertEqual(b.send("500", "以本人身份", account=ME), "9%03d" % (n + 1))

    def test_into_a_thread_or_not_at_all(self):
        b = self.b
        n = len(S.posts)
        for chat, root in (("501", "70"), ("500", "")):  # a direct chat has no threads; no root names none
            with self.assertRaises(SendRejected):
                b.send(chat, "回到话题", reply_to=root or "70", root=root or None, in_thread=True)
        self.assertEqual(len(S.posts), n, "never a plain quote in place of the thread asked for")
        S.chats["509"] = {"id": "509", "name": "不说类型"}
        S.chats["510"] = {"id": "510", "name": "类型未知", "type": 0}
        for chat in ("509", "510"):
            with self.assertRaises(SendRejected):
                b.send(chat, "回到话题", reply_to="70", root="70", in_thread=True)
        self.assertNotIn("509", b._chats, "a record that says too little is not kept")
        self.assertEqual(len(S.posts), n, "a record that does not say it is a group: no thread taken for granted")
        S.chats["511"] = {"id": "511", "type": 2, "chatMode": 3, "name": "话题群"}
        asked = len(S.chat_info_calls)
        b.send("511", "回到话题", reply_to="80", root="80", in_thread=True)
        self.assertEqual(len(S.chat_info_calls), asked + 1, "one read, nothing asked again while the packet is made")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("80", False), "a topic group's way")
        b.send("500", "进话题", reply_to="97", root="90", in_thread=True)
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("90", True))
        b.send("502", "话题群", reply_to="60", root="60", in_thread=True)
        self.assertEqual(self.last()["root"], "60", "a topic group's topic")

    def test_into_the_thread_and_also_the_chat(self):
        b = self.b
        real = larkagentx.also_to_chat
        larkagentx.also_to_chat = lambda pkt, parent, mark: dict(pkt, parent=parent, mark=mark)  # real: smoke test
        self.addCleanup(setattr, larkagentx, "also_to_chat", real)
        b.send("500", "也发到群里", reply_to="97", root="90", to_chat=True)
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("90", True))
        self.assertEqual((self.last()["parent"], self.last()["mark"]), ("97", "sync"), "quotes the request")
        b._synced["98"] = "send"  # the request carried the older mark: the reply carries it too
        b.send("500", "旧标记", reply_to="98", root="90", to_chat=True)
        self.assertEqual((self.last()["parent"], self.last()["mark"]), ("98", "send"))
        b.send("500", "只在话题里", reply_to="97", root="90")
        self.assertNotIn("mark", self.last(), "only in the thread: as before")
        b.send("502", "话题群", reply_to="60", root="60", to_chat=True)
        self.assertNotIn("mark", self.last(), "a thread-first group has no main stream to copy to")
        larkagentx.also_to_chat = lambda pkt, parent, mark: 1 / 0
        with self.assertRaises(SendRejected):  # the packet could not be made: surely not sent
            b.send("500", "x", reply_to="97", root="90", to_chat=True)

    def patch_packets(self):
        """with_mentions on the fake packet (a dict; the real one: the smoke test)."""
        real = larkagentx.with_mentions
        larkagentx.with_mentions = lambda pkt, text, people: dict(pkt, mentions=list(people))
        self.addCleanup(setattr, larkagentx, "with_mentions", real)

    def as_sent(self, pkt):
        """A post's answer: sent; it notes which headers it went with (newer_post's)."""
        pkt["newer"] = dict(getattr(larkagentx._extra_headers, "value", None) or {})
        return ("id:%d" % (9000 + len(S.posts))).encode()

    def refused(self, code=5801):
        """A post's answer: refused (refusal), noting which headers it went with."""
        def answer(pkt):
            pkt["newer"] = dict(getattr(larkagentx._extra_headers, "value", None) or {})
            raise self.refusal(code)
        return answer

    def refusal(self, code=5801):
        """Feishu's 400 (its answer: a message, then the code as field 2) as the fake requests raises it."""
        words = b"Unable to send chat messages as message type has been switched to topic."
        body = b"\x0a" + bytes([len(words)]) + words + (b"\x10" + bytes([code & 0x7F | 0x80, code >> 7]) if code else b"")
        return R.HTTPError("400", response=R.Response(400, body))

    def test_a_group_in_topic_mode(self):
        b = self.b
        self.patch_packets()
        S.chats.update({"507": {"id": "507", "type": 2, "chatMode": 1}, "508": {"id": "508", "type": 2, "chatMode": 1},
                        "509": {"id": "509", "type": 2, "chatMode": 1}})
        # a new message there: refused as LarkAgentX's client, once more as a newer one (a topic of its own)
        S.post_answers = [self.refused(), self.as_sent]
        self.assertTrue(b.send("507", "@张三 新话题", mentions=[("7001", "张三", 0)]))
        first, again = S.posts[-2], S.posts[-1]
        self.assertEqual((first["newer"], again["newer"]), ({}, {"x-command-version": larkagentx.NEWER_COMMAND_VERSION}))
        self.assertEqual((again["root"], again["reply_in_thread"], again["mentions"]), ("", False, [("7001", "张三", 0)]))
        self.assertNotEqual(first["request"], again["request"], "a new request id")
        self.assertFalse("new_topic" in first or "new_topic" in again, "its record says no thread mode: as before")
        self.assertTrue(b.topic_mode("507"))
        self.assertEqual(getattr(larkagentx._extra_headers, "value", None), None, "the header is gone after the post")
        n = len(S.posts)
        S.post_answers = [self.refused(), self.as_sent]
        b.send("507", "再开一个")
        self.assertEqual([p["newer"] for p in S.posts[n:]], [{}, {"x-command-version": larkagentx.NEWER_COMMAND_VERSION}],
                         "known or not: plain first, the newer version only on the retry of what was refused")
        n = len(S.posts)
        S.chats["513"] = {"id": "513", "type": 2, "chatMode": 1}
        S.post_answers = [self.refusal(), self.refusal()]
        with self.assertRaises(SendRejected) as e:
            b.send("513", "两次都被拒")
        self.assertIn("要求更新的客户端", e.exception.message)
        self.assertEqual(len(S.posts), n + 2, "the plain one, then the newer one: never a third")
        # a quote there goes into the quoted message's topic, the thread way (once more after the refusal)
        S.post_answers = [self.refusal()]
        self.assertTrue(b.send("508", "@张三 回复", reply_to="61", mentions=[("7001", "张三", 0)]))
        first, again = S.posts[-2], S.posts[-1]
        self.assertEqual((first["root"], first["reply_in_thread"]), ("61", False), "a quote, as before")
        self.assertEqual((again["root"], again["reply_in_thread"], again["mentions"]), ("61", True, [("7001", "张三", 0)]))
        self.assertNotEqual(first["request"], again["request"], "a new request id")
        self.assertTrue(b.topic_mode("508"))
        n = len(S.posts)
        b.send("508", "再回复", reply_to="62")
        self.assertEqual((len(S.posts), self.last()["root"], self.last()["reply_in_thread"]), (n + 1, "62", True),
                         "known: straight into the topic")
        b.send("508", "话题里回复", reply_to="63", root="60")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("60", True), "a reply in a topic")
        # other refusals: nothing learnt, nothing sent again
        for answer, args in ((self.refusal(code=0), ("509", "x")), (self.refusal(code=0), ("509", "x", "85")),
                             (R.HTTPError("403", response=R.Response(403)), ("509", "x", "85")),
                             (self.refusal(), ("501", "私聊", "70")), (self.refusal(), ("500", "进话题", "97", "90"))):
            n = len(S.posts)
            S.post_answers = [answer]
            with self.assertRaises(SendRejected, msg=repr(args)):
                b.send(*args)
            self.assertEqual(len(S.posts), n + 1, repr(args))
        self.assertFalse(b.topic_mode("509") or b.topic_mode("501") or b.topic_mode("500"))
        S.post_answers = [self.refusal(), R.ReadTimeout("r")]
        with self.assertRaises(BackendError) as e:
            b.send("509", "不确定", reply_to="64")
        self.assertNotIsInstance(e.exception, SendRejected, "the second try may have gone out")

    def test_topic_mode_is_learnt_only_from_a_whole_refusal_and_not_for_long(self):
        b = self.b
        S.chats.update({"510": {"id": "510", "type": 2, "chatMode": 1}})
        cut = self.refusal()
        cut.response.content = cut.response.content[:-1]
        twice = self.refusal()
        twice.response.content += b"\x10\x01"  # the code once more, the last one counts
        for answer in (cut, twice):
            S.post_answers = [answer]
            with self.assertRaises(SendRejected):
                b.send("510", "x", reply_to="85")
            self.assertFalse(b.topic_mode("510"))
        S.post_answers = [self.refusal()]
        b.send("510", "回复", reply_to="85")
        self.assertTrue(b.topic_mode("510"))
        with b._lock:
            b._topic_mode["510"] -= larkagentx.TOPIC_MODE_TTL + 1  # long ago: the group may have been switched back
        self.assertFalse(b.topic_mode("510"))
        b.send("510", "普通引用", reply_to="86")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("86", False), "a quote again")

    def test_a_quote_or_a_new_message_never_waits_for_a_chat_read(self):
        # (a new message to a group not in the chats read asks only whether it is thread-first, LarkAgentX's
        # is_thread_chat, which keeps the answer; the session is checked again right before the post: the test after)
        b = self.b
        n = len(S.chat_info_calls)
        b.send("512", "引用", reply_to="85")
        b.send("512", "新消息")
        self.assertEqual(len(S.chat_info_calls), n, "no request before the post (a sign-out meanwhile cannot slip in)")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("", False))

    def test_no_retry_for_a_session_gone_meanwhile(self):
        b = self.b
        S.chats.update({"511": {"id": "511", "type": 2, "chatMode": 1}})
        refusal = self.refusal()

        def gone(pkt):
            with b._lock:
                b._client = None  # signed out while the first post was on its way
            raise refusal

        S.post_answers = [gone]
        with self.assertRaises(SendRejected):
            b.send("511", "x", reply_to="85")
        self.assertEqual(len(S.posts), 1, "never sent again with the old session")
        self.assertFalse(b.topic_mode("511"))

    def test_newer_post_and_the_headered_requests(self):
        seen = []

        class Real:
            exceptions = "the real one's"

            @staticmethod
            def post(url, headers=None, **kw):
                seen.append(dict(headers or {}))
                return "answer"

        module = types.SimpleNamespace(requests=Real)
        larkagentx._headered(module)
        larkagentx._headered(module)  # (once: never a proxy of a proxy)
        self.assertIsInstance(module.requests, larkagentx._HeaderedRequests)
        self.assertIs(module.requests._real, Real)
        self.assertEqual(module.requests.exceptions, "the real one's", "all else as requests")
        client = types.SimpleNamespace(_gateway_post=lambda pkt: module.requests.post(
            "u", headers={"x-command-version": "5.7.0", "x-web-version": "3.9.32"}))
        self.assertEqual(client._gateway_post(None), "answer")
        self.assertEqual(larkagentx.newer_post(client, None), "answer")
        other = []
        t = threading.Thread(target=lambda: other.append(client._gateway_post(None)))
        larkagentx._extra_headers.value = {"x-command-version": "9"}
        try:
            t.start()
            t.join()
        finally:
            larkagentx._extra_headers.value = None
        self.assertEqual([h["x-command-version"] for h in seen],
                         ["5.7.0", larkagentx.NEWER_COMMAND_VERSION, "5.7.0"], "only this post, only this thread")
        self.assertEqual({h["x-web-version"] for h in seen}, {"3.9.32"}, "the other headers as LarkAgentX made them")

    def test_a_topic_group_keeps_its_own_way(self):
        b = self.b
        S.post_answers = [self.as_sent]
        b.send("502", "新话题")
        self.assertEqual((len(S.posts), S.posts[-1]["newer"]), (1, {}), "a topic group takes it plain, as before")
        self.assertEqual((S.posts[-1]["root"], S.posts[-1]["reply_in_thread"]), ("", False))
        b.send("502", "回复", reply_to="60", root="60")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("60", False))

    def test_a_new_topic_in_a_thread_first_group_is_marked_so(self):
        # larkx #1755: a new message to a thread-first group opens a topic of its own (isThreadGroupTopic), whatever
        # it carries; a reply, a quote, an ordinary group or a direct chat never carries the mark
        b = self.b
        self.patch_packets()
        self.addCleanup(setattr, larkagentx, "as_post", larkagentx.as_post)
        larkagentx.as_post = lambda pkt, tree: dict(pkt, post=True)
        b.send("502", "新话题")
        self.assertEqual((self.last()["root"], self.last().get("new_topic")), ("", True), "plain text")
        b.send("502", "@张三 新话题", mentions=[("7001", "张三", 0)])
        self.assertEqual((self.last()["mentions"], self.last().get("new_topic")), ([("7001", "张三", 0)], True), "an @")
        b.send("502", "**要点**：新话题", rich=True)
        self.assertEqual((self.last().get("post"), self.last().get("new_topic")), (True, True), "formatted (a POST)")
        with b._lock:  # known from the chats read: no need to ask
            b._chats["504"] = (time.monotonic() + 600, Chat(id="504", kind="group", name="话题群", topic=True))
        b.send("504", "新话题")
        self.assertTrue(self.last().get("new_topic"), "a thread-first group the chats read knows")
        for args, kw in ((("502", "回复"), {"reply_to": "60", "root": "60"}), (("502", "引用"), {"reply_to": "61"}),
                         (("500", "普通群"), {}), (("501", "私聊"), {})):
            b.send(*args, **kw)
            self.assertNotIn("new_topic", self.last(), repr(args))

    def test_a_new_topic_s_question_then_the_session_checked_again(self):
        b = self.b
        S.chats["503"] = {"id": "503", "type": 2, "chatMode": 2}
        S.thread_chats.add("503")
        client = b._client
        asked = client.is_thread_chat

        def signed_out_meanwhile(chat_id):
            with b._lock:
                b._client = None
            return asked(chat_id)

        client.is_thread_chat = signed_out_meanwhile
        n = len(S.posts)
        with self.assertRaises(SendRejected) as e:
            b.send("503", "新话题")
        self.assertIn("刚换了", e.exception.message)
        self.assertEqual(len(S.posts), n, "nothing sent with the old session")

    def test_feishu_s_refusal_is_said_with_its_code_and_nothing_else(self):
        # larkx #1755: a refusal is surely not sent (the core frees the request for another try): a packet whose
        # status is not 0 (read before the answer is), a negative id, a 4xx; said with Feishu's code and its cleaned
        # words only, never the message's words; the log has the status and code, never words
        b = self.b
        words = "Bot/User can NOT be out of the chat.\n\x00\u2028" + "x" * 300
        S.post_answers = [gateway_packet(3, lark_error_bytes(230002, words.encode("utf-8")))]
        with self.assertLogs("openmate.larkx", "WARNING") as logs, self.assertRaises(SendRejected) as e:
            b.send("500", "消息正文")
        said = e.exception.message
        self.assertTrue(said.startswith("飞书拒绝了这条消息（状态 3，错误码 230002：Bot/User can NOT be out of the chat. x"), said)
        self.assertNotIn("\n", said)
        self.assertNotIn("\x00", said)
        self.assertNotIn("消息正文", said)
        self.assertLessEqual(len(said), len("飞书拒绝了这条消息（状态 3，错误码 230002：）") + larkagentx.ERROR_WORDS_MOST)
        self.assertTrue(any("packet status 3, code 230002" in x and "chat 500" in x for x in logs.output), logs.output)
        self.assertFalse(any("Bot/User" in x or "消息正文" in x for x in logs.output), "no words in the log")
        for answer, expected in ((gateway_packet(1), "飞书拒绝了这条消息（状态 1）"),
                                 (b"id:-1", "飞书拒绝了这条消息（消息 id 是负数）"),
                                 (R.HTTPError("400", response=R.Response(400, lark_error_bytes(
                                     5810, b"no permission\r\n  to send"))),
                                  "飞书拒绝了这条消息（HTTP 400，错误码 5810：no permission to send）"),
                                 (R.HTTPError("403", response=R.Response(403, json.dumps(
                                     {"code": 99991663, "msg": "token invalid", "token": "t-example-secret",
                                      "data": {"cookie": "c-example"}}).encode())),
                                  "飞书拒绝了这条消息（HTTP 403，错误码 99991663：token invalid）"),
                                 (R.HTTPError("403", response=R.Response(403)), "飞书拒绝了这条消息（HTTP 403）")):
            n = len(S.posts)
            S.post_answers = [answer]
            with self.assertRaises(SendRejected, msg=expected) as e:
                b.send("500", "x")
            self.assertEqual(e.exception.message, expected)
            self.assertEqual(len(S.posts), n + 1, "never sent again")
        # refused on the retry of what a group in topic mode refused: surely not sent either
        S.chats["514"] = {"id": "514", "type": 2, "chatMode": 1}
        S.post_answers = [self.refusal(), gateway_packet(2, lark_error_bytes(5801, b"update"))]
        with self.assertRaises(SendRejected) as e:
            b.send("514", "新话题")
        self.assertIn("错误码 5801", e.exception.message)
        # an outcome Feishu did not say stays unknown: never taken for a refusal
        for answer in (R.HTTPError("502", response=R.Response(502, lark_error_bytes(1, b"busy"))), b"empty", b"garbage",
                       gateway_packet(0), R.ReadTimeout("r")):
            S.post_answers = [answer]
            with self.assertRaises(BackendError, msg=repr(answer)) as e:
                b.send("500", "x")
            self.assertNotIsInstance(e.exception, SendRejected, repr(answer))

    def test_real_mentions(self):
        b = self.b
        self.patch_packets()
        b.send("500", "请 @张三 看", mentions=[("7001", "张三"), ["7002", "李四"], ("7001", "张三")])
        self.assertEqual(self.last()["mentions"], [("7002", "李四", 0), ("7001", "张三", 6)], "each person once")
        self.assertEqual(self.last()["text"], "@李四 请 @张三 看", "one not written: in front")
        b.send("500", "请 @张三 看", mentions=[("7001", "张三", 2)])
        self.assertEqual((self.last()["text"], self.last()["mentions"]), ("请 @张三 看", [("7001", "张三", 2)]),
                         "the core's places: taken as they are, the text untouched")
        b.send("500", "没有 @")
        self.assertNotIn("mentions", self.last())
        b.send("502", "话题群里 @张三", mentions=[("7001", "张三")])
        self.assertEqual(self.last()["mentions"], [("7001", "张三", 5)], "a new topic with an @")
        n = len(S.posts)
        for bad in ([("not-a-user", "某人")], [("7%03d" % i, "人") for i in range(21)], [("07001", "张三")],
                    [("7001", "张三", 0)], [("7001", "张三", 99)], [("7001", "张三", 2), ("7002", "李四")], ["7001"]):
            with self.assertRaises(SendRejected):
                b.send("500", "x", mentions=bad)
        self.assertEqual(len(S.posts), n, "refused before anything went out")

    def test_surely_not_sent(self):
        b = self.b
        for err in (R.ConnectTimeout("t"), R.ProxyError("p"), R.InvalidSchema("socks"),
                    R.ConnectionError(R.MaxRetryError(R.NewConnectionError("refused"))),
                    R.HTTPError("403", response=R.Response(403)), R.HTTPError("429", response=R.Response(429))):
            S.post_answers = [err]
            with self.assertRaises(SendRejected, msg=type(err).__name__):
                b.send("500", "x")
        for args in (("500", "  "), ("not-a-chat", "x"), ("500", "x", "bad-id")):
            with self.assertRaises(SendRejected):
                b.send(*args)

    def test_maybe_sent(self):
        b = self.b
        for answer in (R.ReadTimeout("r"), R.ConnectionError("reset after sending"), R.SSLError("ssl"),
                       R.HTTPError("502", response=R.Response(502)), b"empty", b"garbage", RuntimeError("?")):
            S.post_answers = [answer]
            with self.assertRaises(BackendError) as e:
                b.send("500", "x")
            self.assertNotIsInstance(e.exception, SendRejected, repr(answer))

    def test_create_chat(self):
        b = self.b
        S.created["7003"] = "503"
        self.assertEqual(b.create_chat("7003"), "503")
        self.assertEqual(S.posts, [], "opening a chat sends nothing")
        self.assertTrue(b._is_dm(b._client, "503"))
        with self.assertRaises(BackendError) as e:
            b.create_chat("7004")
        self.assertEqual(e.exception.kind, "not_found")
        with self.assertRaises(BackendError):
            b.create_chat("x")


# ---------------------------------------------------------------- reads


    def patch_posts(self):
        """as_post on the fake packet (a dict; the real one: the smoke test): the tree it would carry."""
        real = larkagentx.as_post
        larkagentx.as_post = lambda pkt, tree: dict(pkt, post=tree)
        self.addCleanup(setattr, larkagentx, "as_post", real)

    def test_a_formatted_text_goes_as_a_post_where_a_text_would(self):
        b = self.b
        self.patch_packets()
        self.patch_posts()
        rich = "**结论**：\n- 一\n- 二"
        b.send("500", rich, rich=True)
        tree = self.last()["post"]
        self.assertEqual([el["tag"] for el in tree.els.values()].count(larkagentx.LI_TAG), 2)
        self.assertNotIn("mentions", self.last(), "its @s are in the tree, never with_mentions'")
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("", False))
        b.send("500", rich, reply_to="90", root="90", rich=True)
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"], "post" in self.last()), ("90", True, True),
                         "into the thread, as a text")
        b.send("500", rich, reply_to="85", rich=True)
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("85", False), "a quote, as a text")
        b.send("502", rich, reply_to="60", root="60", rich=True)
        self.assertEqual((self.last()["root"], self.last()["reply_in_thread"]), ("60", False), "a topic group's own way")
        b.send("500", "**粗** @张三 看", mentions=[("7001", "张三", 6)], rich=True)
        ats = [el["prop"] for el in self.last()["post"].els.values() if el["tag"] == larkagentx.AT_TAG]
        self.assertEqual(ats, [("at", "7001", "张三")], "the @ at its place")
        self.assertEqual(self.last()["post"].people(), ["7001"])
        b.send("500", "看 `x` 一下", mentions=[("7001", "张三")], rich=True)
        tree = self.last()["post"]
        self.assertEqual([el["prop"] for el in tree.els.values() if el["tag"] == larkagentx.AT_TAG][0][1], "7001",
                         "named only: placed here the formatted way, in front")
        b.send("500", "普通 @张三", mentions=[("7001", "张三", 3)])
        self.assertNotIn("post", self.last(), "not formatted: a text, as before")
        self.assertEqual(self.last()["mentions"], [("7001", "张三", 3)])
        S.post_answers = [self.refused(), self.as_sent]  # a group in topic mode: the retry is a post too
        S.chats["514"] = {"id": "514", "type": 2, "chatMode": 1}
        b.send("514", rich, rich=True)
        first, again = S.posts[-2], S.posts[-1]
        self.assertEqual(("post" in first, "post" in again, again["newer"]),
                         (True, True, {"x-command-version": larkagentx.NEWER_COMMAND_VERSION}))

    def test_a_formatted_text_that_cannot_be_made_is_surely_not_sent(self):
        b = self.b
        self.patch_posts()
        n = len(S.posts)
        with self.assertRaises(SendRejected) as e:  # an @ placed in code: never there, never anywhere else
            b.send("500", "`@张三`", mentions=[("7001", "张三", 1)], rich=True)
        self.assertIn("@", e.exception.message)
        self.assertEqual(len(S.posts), n, "nothing posted")

    def test_formatted_words_are_what_reads_back(self):
        b = self.b
        self.assertEqual(b.formatted_words("**粗** [文档](https://example.com/d)\n- 一", []),
                         "粗 文档 https://example.com/d\n一")
        self.assertEqual(b.formatted_words("看 **这里**", [("7001", "张三")]), "@张三\n看 这里", "front: a line of its own")


class PostTreeTest(unittest.TestCase):
    """The formatted send's rich text, in plain Python (post_tree, tree_words); its protobuf: the smoke test."""

    def tree(self, text, spans=()):
        t = larkagentx.post_tree(text, list(spans))
        return t, {eid: (el["tag"], el["prop"], el["kids"], el["bold"]) for eid, el in t.els.items()}

    def test_blocks_runs_and_ids(self):
        t, els = self.tree("先看 **结论** 和 [文档](https://example.com/x)\n第二行\n\n1. 甲\n2. 乙\n\n> 引用")
        root = els[t.root]
        self.assertEqual(root[0], larkagentx.DOCS_TAG)
        self.assertEqual([els[k][0] for k in root[2]], [larkagentx.P_TAG, larkagentx.OL_TAG, larkagentx.QUOTE_TAG])
        para = [els[k] for k in els[root[2][0]][2]]
        self.assertEqual([(tag, prop, bold) for tag, prop, _, bold in para], [
            (1, ("text", "先看 "), False), (1, ("text", "结论"), True), (1, ("text", " 和 "), False),
            (6, ("a", "https://example.com/x", "文档"), False), (1, ("text", "\n"), False), (1, ("text", "第二行"), False)])
        self.assertEqual(els[root[2][1]][1], ("ol", 1))
        self.assertEqual(list(t.els), [str(i) for i in range(1, len(t.els) + 1)], "numbered from 1 as made")
        self.assertEqual(larkagentx.tree_words(t), "先看 结论 和 文档 https://example.com/x\n第二行\n甲\n乙\n引用")

    def test_code_goes_as_markdown_unless_its_block_has_an_at(self):
        t, els = self.tree("```py\nprint(1)\n```\n- 改了 `a.py`\n- 好")
        root = els[t.root]
        self.assertEqual([els[k][:2] for k in root[2]], [(49, ("md", "```py\nprint(1)\n```")),
                                                         (49, ("md", "- 改了 `a.py`\n- 好"))])
        text = "@张三 改了 `a.py`"
        t, els = self.tree(text, [("7001", "张三", 0)])
        para = [els[k][1] for k in els[els[t.root][2][0]][2]]
        self.assertEqual(para, [("at", "7001", "张三"), ("text", " 改了 "), ("text", "`a.py`")], "the code as written")

    def test_a_name_is_one_piece_whatever_it_is_made_of(self):
        text = "@Sam`ops\n\n**hello**"
        t, els = self.tree(text, [("7001", "Sam`ops", 0)])
        self.assertEqual([el[1] for el in els.values() if el[0] == larkagentx.AT_TAG], [("at", "7001", "Sam`ops")])
        self.assertEqual(larkagentx.tree_words(t), "@Sam`ops\nhello")

    def test_a_name_written_twice_is_masked_both_times(self):
        text = "@A`B @A`B @Ann `test`"
        t, els = self.tree(text, [("1", "A`B", 0), ("2", "Ann", 10)])
        self.assertEqual([el[1] for el in els.values() if el[0] == larkagentx.AT_TAG], [("at", "1", "A`B"), ("at", "2", "Ann")])

    def test_names_masked_for_reading_are_written_as_they_are(self):
        text = "@Ann [profile](https://example.org/@Ann)\n\n跑 `@Ann` 的\n\n```\n@Ann\n```"
        t, els = self.tree(text, [("1", "Ann", 0)])
        props = [el[1] for el in els.values() if el[1]]
        self.assertIn(("a", "https://example.org/@Ann", "profile"), props)
        self.assertIn(("md", "跑 `@Ann` 的"), props)
        self.assertIn(("md", "```\n@Ann\n```"), props)
        self.assertFalse(any("\x02" in str(p) for p in props))

    def test_mentions_must_be_in_words(self):
        with self.assertRaises(ValueError):  # (in a bare address: never split for an @)
            larkagentx.post_tree("**看** https://e.org/@张三", [("7001", "张三", 20)])
        with self.assertRaises(ValueError):
            larkagentx.post_tree("[@张三](https://example.com/x)", [("7001", "张三", 1)])
        with self.assertRaises(ValueError):
            larkagentx.post_tree("看看", [("7001", "张三", 9)])
        with self.assertRaises(ValueError):
            larkagentx.post_tree("\n\n", [])

    def test_a_markdown_element_is_read(self):
        words = "**粗** `x`".encode("utf-8")
        prop = b"\x0a" + bytes([len(words)]) + words
        rich = {"elementIds": ["d"], "elements": {"dictionary": {
            "d": {"tag": 22, "property": b"", "childIds": ["m"]}, "m": {"tag": 49, "property": prop}}}}
        self.assertEqual(larkagentx.rich_text(rich, None), "**粗** `x`", "a bot's Markdown post reads as written")


class ReadTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        from larkx._fake import text_data

        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群", "memberCount": 5, "lastMessagePosition": 10}
        S.history["500"] = {p: frame_msg(str(100 + p), "500", p, text_data("第%d条" % p), sender=ME if p == 9 else "7002")
                            for p in range(1, 11) if p not in (6, 7)}  # 6 and 7 were recalled

    def test_message_gone_only_takes_an_explicit_status_for_the_message(self):
        name = "messages.PullMessagesByIdsRequest"
        samples = [(2, True), ("DELETED", True), (1, False), ("NORMAL", False), (0, None), (None, None)]
        for status, expected in samples:
            with self.subTest(status=status):
                S.api_answers[name] = {"messages": {"201": {"status": status}}}
                self.assertIs(self.b.message_gone("500", "201"), expected)
        S.api_answers[name] = {"messages": {"202": {"status": 2}}}
        self.assertIsNone(self.b.message_gone("500", "201"))
        S.api_answers[name] = OSError("offline")
        self.assertIsNone(self.b.message_gone("500", "201"))
        self.assertEqual([call for call in S.api_calls if call[0] == name], [(name, {"messageIds": ["201"]})] * 8)

    def test_message_gone_does_not_wait_for_a_slow_api(self):
        client, _ = self.b._session()
        finished = threading.Event()
        release = threading.Event()

        def slow(*_):
            release.wait(5)
            finished.set()
            return {"messages": {"201": {"status": 2}}}

        self.b.recall_timeout = 0.03
        with patch.object(client, "api", side_effect=slow):
            try:
                self.assertIsNone(self.b.message_gone("500", "201"))
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(2))

    def test_a_text_that_is_a_link(self):
        def pb(*fields):  # a protobuf message of string fields: (number, text)
            out = b""
            for n, text in fields:
                raw = text.encode("utf-8")
                out += bytes([(n << 3) | 2, len(raw)]) + raw
            return out

        url = "https://example.com/articles/7699"
        link = {"richText": {"elementIds": ["a"], "elements": {"dictionary": {
            "a": {"tag": 6, "property": pb((1, url), (2, "示例文章标题"))}}}}}
        bare = {"richText": {"elementIds": ["a"], "elements": {"dictionary": {"a": {"tag": 6, "property": pb((1, url))}}}}}
        mixed = {"richText": {"elementIds": ["t", "a"], "elements": {"dictionary": {
            "t": {"tag": 1, "property": "推荐看看 ".encode("utf-8")}, "a": {"tag": 6, "property": pb((2, url), (3, url))}}}}}
        inner = {"richText": {"innerText": "只有纯文本 " + url, "elements": {"dictionary": {}}}}
        S.history["600"] = {1: frame_msg("601", "600", 1, link), 2: frame_msg("602", "600", 2, bare),
                            3: frame_msg("603", "600", 3, mixed), 4: frame_msg("604", "600", 4, inner)}
        S.chats["600"] = {"id": "600", "type": 2, "name": "示例群", "lastMessagePosition": 4}
        texts = [m.text for m in self.b.history("600", None, 10)]
        self.assertEqual(texts, ["示例文章标题 " + url, url, "推荐看看 " + url, "只有纯文本 " + url])

    def test_a_link_read_by_its_own_fields(self):
        def pb(*fields):
            out = b""
            for n, text in fields:
                raw = text.encode("utf-8")
                out += bytes([(n << 3) | 2, len(raw)]) + raw
            return out

        url, pc = "https://example.com/r", "https://example.com/pc"
        cases = [
            (pb((1, url), (3, "README")), "README " + url),  # words that look like a word still count
            (pb((2, "https://shown.example.com"), (8, pc)), "https://shown.example.com " + pc),  # pcHref, not the words
            (pb((1, url)), url),
        ]
        for i, (prop, want) in enumerate(cases):
            data = {"richText": {"elementIds": ["a"], "elements": {"dictionary": {"a": {"tag": 6, "property": prop}}}}}
            S.history["62%d" % i] = {1: frame_msg("63%d" % i, "62%d" % i, 1, data)}
            S.chats["62%d" % i] = {"id": "62%d" % i, "type": 2, "name": "示例群", "lastMessagePosition": 1}
            self.assertEqual([m.text for m in self.b.history("62%d" % i, None, 5)], [want])

    def test_order_children_and_a_bare_at(self):
        data = {"richText": {"elementIds": ["p"], "elements": {"dictionary": {
            "p": {"tag": 3, "property": "".encode("utf-8"), "childIds": ["t2", "t1"]},
            "t1": {"tag": 1, "property": "二".encode("utf-8")},
            "t2": {"tag": 1, "property": "一".encode("utf-8")}}}}}
        numeric = {"richText": {"elements": {"dictionary": {
            "10": {"tag": 1, "property": "后".encode("utf-8")}, "2": {"tag": 1, "property": "先".encode("utf-8")}}}}}
        bare_at = {"richText": {"elementIds": ["a"], "elements": {"dictionary": {
            "a": {"tag": 5, "property": json.dumps({"userId": "7001"}).encode("utf-8")}}}}}
        S.history["640"] = {1: frame_msg("641", "640", 1, data), 2: frame_msg("642", "640", 2, numeric),
                            3: frame_msg("643", "640", 3, bare_at)}
        S.chats["640"] = {"id": "640", "type": 2, "name": "示例群", "lastMessagePosition": 3}
        self.assertEqual([m.text for m in self.b.history("640", None, 5)], ["一二", "先后", "[@]"])

    def test_a_text_with_no_content_takes_its_preview_links(self):
        url = "https://example.com/articles/42"
        S.history["650"] = {1: frame_msg("651", "650", 1, {}), 2: frame_msg("652", "650", 2, {})}
        S.chats["650"] = {"id": "650", "type": 2, "name": "示例群", "lastMessagePosition": 2}
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {
            "1": {"id": "651", "type": 4, "urlPreviewHangPointMap": {"h1": {"url": url, "previewId": "p1"}}},
            "2": {"id": "652", "type": 4, "isEncrypted": True, "content": b""}}}
        larkagentx._SHAPES_SEEN.clear()
        tally = blank_tally(self)
        with self.assertLogs("openmate.larkx", level="INFO") as logs:
            msgs = self.b.history("650", None, 10)
            tally.hour_over()
        self.assertEqual([m.text for m in msgs], [url, ""])
        self.assertTrue(any('"isEncrypted":true' in line for line in logs.output), logs.output)
        self.assertFalse(any(url in line for line in logs.output), "no content in the log")

    def test_a_text_held_by_feishus_data_loss_policy(self):
        S.history["660"] = {1: frame_msg("661", "660", 1, {}), 2: frame_msg("662", "660", 2, {})}
        S.chats["660"] = {"id": "660", "type": 2, "name": "示例群", "lastMessagePosition": 2}
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {
            "1": {"id": "661", "type": 4, "contentState": {"dlpReviewState": 3}, "characterLength": 40},
            "2": {"id": "662", "type": 4, "contentState": {"dlpReviewState": "IN_PROGRESS"}, "characterLength": 12}}}
        larkagentx._SHAPES_SEEN.clear()
        tally = blank_tally(self)
        with self.assertLogs("openmate.larkx", level="INFO") as logs:
            msgs = self.b.history("660", None, 10)
            tally.hour_over()
        self.assertEqual(msgs[0].text, larkagentx.DLP_BLOCKED_TEXT, "blocked: said so, never worked around")
        self.assertEqual(msgs[1].text, "", "under review: left empty (never archived), read again by the core")
        self.assertEqual([m.blocked for m in msgs], [True, False], "the mark, not the text, keeps it from the archive")
        self.assertTrue(any('"dlpReviewState":3' in line for line in logs.output), logs.output)

    def test_messages_read_as_nothing_are_one_line_an_hour(self):
        S.history["665"] = {i: frame_msg("66%d" % (5 + i), "665", i, {}) for i in range(1, 5)}
        S.chats["665"] = {"id": "665", "type": 2, "name": "示例群", "lastMessagePosition": 4}
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {
            str(i): {"id": "66%d" % (5 + i), "type": 4, "characterLength": 10 * i, "content": b"",
                     "contentState": {"dlpReviewState": 2}, "isVisible": True, "status": "NORMAL"}
            for i in range(1, 4)} | {"4": {"id": "669", "type": 4, "isVisibleV2": False, "setContentGray": True,
                                          "aiInfo": {"model": "x"}}}}
        tally = blank_tally(self)
        with self.assertLogs("openmate.larkx", level="INFO") as logs:
            self.b.history("665", None, 10)
            quiet = list(logs.output)
            tally.hour_over()
        self.assertFalse(any("entity flags" in line for line in quiet), "nothing until the hour is over")
        lines = [line for line in logs.output if "messages read as nothing (entity flags) in the last hour" in line]
        self.assertEqual(len(lines), 1, logs.output)
        self.assertIn('"characterLength":">0"', lines[0])
        self.assertIn('"isVisible":true', lines[0])
        self.assertIn('"status":"NORMAL"}=3', lines[0], "the three alike are one kind, counted")
        self.assertIn('"isVisibleV2":false', lines[0])
        self.assertIn('"setContentGray":true', lines[0])
        self.assertIn('"aiInfo":true', lines[0])
        self.assertNotIn("model", lines[0], "whether it has aiInfo, never what it says")

    def test_a_held_text_is_not_shown_through_its_preview(self):
        url = "https://example.com/held"
        S.history["670"] = {1: frame_msg("671", "670", 1, {}), 2: frame_msg("672", "670", 2, {})}
        S.chats["670"] = {"id": "670", "type": 2, "name": "示例群", "lastMessagePosition": 2}
        hang = {"h": {"url": url}}
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {
            "1": {"id": "671", "contentState": {"dlpReviewState": 3}, "urlPreviewHangPointMap": hang},
            "2": {"id": "672", "contentState": {"dlpReviewState": 1}, "urlPreviewHangPointMap": hang}}}
        msgs = self.b.history("670", None, 10)
        self.assertEqual(msgs[0].text, larkagentx.DLP_BLOCKED_TEXT)
        self.assertEqual(msgs[1].text, "", "not its preview link either")

    def test_a_text_read_as_nothing_is_noted(self):
        empty = {"richText": {"elementIds": ["x"], "elements": {"dictionary": {"x": {"tag": 35, "property": b"\x08\x01"}}}}}
        S.history["610"] = {1: frame_msg("611", "610", 1, empty)}
        S.chats["610"] = {"id": "610", "type": 2, "name": "示例群", "lastMessagePosition": 1}
        larkagentx._SHAPES_SEEN.clear()
        with self.assertLogs("openmate.larkx", level="INFO") as logs:
            self.b.history("610", None, 10)
        self.assertTrue(any("read as nothing" in line and "35:" in line for line in logs.output), logs.output)

    def test_history_oldest_first_and_gaps_filled(self):
        msgs = self.b.history("500", None, 5)
        self.assertEqual([m.position for m in msgs], [4, 5, 8, 9, 10])
        self.assertEqual(S.history_calls[0], ("500", [6, 7, 8, 9, 10]))
        self.assertTrue(msgs[3].mine)
        older = self.b.history("500", 4, 50)
        self.assertEqual([m.position for m in older], [1, 2, 3])
        self.assertEqual(self.b.history("500", 1, 10), [])
        with self.assertRaises(BackendError) as e:
            self.b.history("404", None, 5)
        self.assertEqual(e.exception.kind, "not_found")

    def test_history_tells_a_quote_from_a_thread_reply(self):
        from larkx._fake import text_data

        S.chats["620"] = {"id": "620", "type": 2, "name": "示例群", "lastMessagePosition": 4}
        base = {"chat_id": "620", "chat_type": 2, "msg_type": 4, "from_id": "7002", "create_time": 1763000000,
                "scope": "topic", "content": "", "content_data": text_data("x"), "at_me": False}
        S.history["620"] = {
            1: dict(base, msg_id="301", position=1, root_id="", parent_id="", anchor="", scope="chat"),
            2: dict(base, msg_id="302", position=2, root_id="301", parent_id="301", anchor="301"),  # a quote
            3: dict(base, msg_id="303", position=3, root_id="301", parent_id="301", anchor="301"),  # sent to chat
            4: dict(base, msg_id="304", position=4, root_id="301", parent_id="301", anchor="301"),  # no mark
        }
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {
            "2": {"id": "302"}, "3": {"id": "303", "threadMessageType": "THREAD_REPLY_MESSAGE", "sendToChat": True}}}
        msgs = {m.id: m for m in self.b.history("620", None, 10)}
        self.assertEqual((msgs["302"].root_id, msgs["302"].thread_id, msgs["302"].parent_id), ("", "", "301"),
                         "a quote in the main stream")
        self.assertEqual((msgs["303"].root_id, msgs["303"].placement), ("301", "thread_chat"), "a reply in the thread")
        self.assertEqual(msgs["304"].root_id, "301", "its entity not in the answer: the old reading")
        self.assertNotIn("303", self.b._synced, "a history page's marks never push out a live request's")
        asked = [d for c, d in S.api_calls if c == "messages.PullMessagesByPositionsRequest"]
        self.assertEqual([d["positions"] for d in asked], [[2, 3, 4]], "asked once, only for those")
        S.api_calls.clear()
        S.history["621"] = {1: dict(S.history["620"][2], chat_id="621", position=1)}
        S.chats["621"] = dict(S.chats["620"], id="621", lastMessagePosition=1)
        S.api_answers["messages.PullMessagesByPositionsRequest"] = ValueError("down")
        self.assertEqual([m.root_id for m in self.b.history("621", None, 10)], ["301"], "a failed read: the old way")
        # the chat's kind cannot be read: the old reading, without asking the entities or the chat again per message
        del S.api_answers["messages.PullMessagesByPositionsRequest"]
        S.history["622"] = {p: dict(S.history["620"][2], chat_id="622", msg_id=str(400 + p), position=p)
                            for p in range(1, 6)}
        S.chats["622"] = dict(S.chats["620"], id="622", lastMessagePosition=5)
        self.assertEqual(len(self.b.history("622", None, 10)), 5)
        S.chats["622"] = R.ConnectionError("down")
        self.b._chats.pop("622", None)
        S.api_calls.clear()
        n = len(S.chat_info_calls)
        msgs = self.b.history("622", 6, 10)
        self.assertEqual([m.root_id for m in msgs], ["301"] * 5)
        self.assertEqual(len(S.chat_info_calls) - n, 1, "asked once for the page")
        self.assertEqual([c for c, _ in S.api_calls if c == "messages.PullMessagesByPositionsRequest"], [])

    def test_recent_chats_newest_first(self):
        S.api_answers["chats.PullRecentChatsRequest"] = {
            "chats": {"500": S.chats["500"], "501": {"id": "501", "type": 1, "name": "示例同事甲"}},
            "orderedChatIds": ["501", "500"]}
        chats = self.b.recent_chats(20)
        self.assertEqual([(c.id, c.kind, c.name) for c in chats], [("501", "dm", "示例同事甲"), ("500", "group", "示例项目群")])
        self.assertEqual(chats[1].members, 5)
        self.assertEqual(S.api_calls[-1], ("chats.PullRecentChatsRequest", {"count": 20}))

    def test_recent_chats_from_the_feed(self):
        S.api_answers["chats.PullRecentChatsRequest"] = ValueError("not served")
        S.api_answers["feed.PullFeedCardsRequest"] = {"cards": [{"id": "500"}, {"id": "doc-1"}],
                                                      "chats": {"500": S.chats["500"]}}
        self.assertEqual([c.id for c in self.b.recent_chats(5)], ["500"])
        S.api_answers["feed.PullFeedCardsRequest"] = R.ConnectionError("down")
        with self.assertRaises(BackendError):
            self.b.recent_chats(5)

    def test_recent_chat_pages_use_the_feed_cursor_time_and_mention_hints(self):
        group = S.chats["500"]
        S.api_answers["feed.PullFeedCardsRequest"] = {
            "cards": [{"id": "500", "type": 1, "updateTimeMs": "1763000000500", "updateTime": "1763000000"},
                      {"id": "501", "type": "APP_CHAT", "updateTime": "1762999999", "feedCardField": {"priorityInfo": {
                          "priorityMsgType2SinglePriorityMsg": {"3": {"priorityMsgPosition": 2}}}}},
                      {"id": "doc-1", "type": 3}, {"id": "502", "type": 1, "status": 3},
                      {"id": "503", "type": 1}, {"id": "500", "type": 1}],
            "chats": {"500": group, "501": group}, "nextCursor": "1762999999",
            "messages": {"10": {"chatId": "500", "fromId": "7002", "atUserIdList": [7001]}}}
        S.chats["503"] = R.ConnectionError("a chat that cannot be resolved")
        page = self.b.recent_chats_page(20)
        self.assertEqual([(c.id, c.last_active_at, c.at_me) for c in page.chats],
                         [("500", 1763000000.5, True), ("501", 1762999999, True)])
        self.assertEqual(page.cursor, "1762999999")
        self.assertEqual(page.card_types, {"1": 4, "8": 1, "3": 1})
        self.assertEqual(S.api_calls[-1], ("feed.PullFeedCardsRequest", {
            "type": 1, "pullType": 1, "count": 20, "pullFeedType": 1, "withMessageEntity": True, "useMsCursor": True}))

        S.api_answers["feed.PullFeedCardsRequest"] = {"cards": [{"id": "doc-2", "type": 3}], "nextCursor": 12}
        page = self.b.recent_chats_page(20, page.cursor)
        self.assertEqual((page.chats, page.cursor, page.card_types), ([], "12", {"3": 1}))
        self.assertEqual(S.api_calls[-1], ("feed.PullFeedCardsRequest", {
            "type": 1, "pullType": 2, "cursor": 1762999999, "count": 20, "pullFeedType": 1,
            "withMessageEntity": True, "useMsCursor": True}))

        S.api_answers["feed.PullFeedCardsRequest"] = {"cards": [{"id": "500", "type": 1}], "chats": {"500": group}}
        page = self.b.recent_chats_page(20, "12")
        self.assertIsNone(page.chats[0].last_active_at)
        self.assertIsNone(page.cursor)

    def test_recent_chat_pages_wrap_malformed_responses_as_backend_errors(self):
        S.api_answers["feed.PullFeedCardsRequest"] = {"cards": [None]}
        with self.assertRaises(BackendError) as error:
            self.b.recent_chats_page(20)
        self.assertEqual(error.exception.kind, "unknown")

    def test_recent_chats_a_status_is_a_failure_not_none(self):
        # the service answered only a status: the catch-up must not count the initial history read
        S.api_answers["chats.PullRecentChatsRequest"] = {"status": 503}
        S.api_answers["feed.PullFeedCardsRequest"] = {"status": 503}
        with self.assertRaises(BackendError) as e:
            self.b.recent_chats(5)
        self.assertEqual(e.exception.kind, "unreachable")
        # one form answering is enough
        S.api_answers["feed.PullFeedCardsRequest"] = {"cards": [{"id": "500"}], "chats": {"500": S.chats["500"]}}
        self.assertEqual([c.id for c in self.b.recent_chats(5)], ["500"])

    def test_history_of_a_chat_whose_info_is_only_a_status(self):
        S.chats["503"] = {"status": 503}
        with self.assertRaises(BackendError) as e:
            self.b.history("503", None, 5)
        self.assertEqual(e.exception.kind, "unreachable")

    def test_history_answered_with_only_a_status_is_a_failure(self):
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"status": 503}
        with self.assertRaises(BackendError) as e:
            self.b.history("500", None, 5)
        self.assertEqual(e.exception.kind, "unreachable", "not an empty chat: the catch-up keeps its place")
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {}}
        S.history["500"] = {}
        self.assertEqual(self.b.history("500", None, 5), [], "an answer with no messages: every one recalled")

    def test_recent_chats_without_their_payload_are_a_failure(self):
        S.api_answers["chats.PullRecentChatsRequest"] = {"status": 200}
        S.api_answers["feed.PullFeedCardsRequest"] = {"status": 200}
        with self.assertRaises(BackendError):
            self.b.recent_chats(5)
        S.api_answers["feed.PullFeedCardsRequest"] = {"cards": [], "chats": {}}
        self.assertEqual(self.b.recent_chats(5), [], "an answer that says none: none")

    def test_history_lost_by_the_first_answer_is_a_failure(self):
        S.history["500"] = {}  # LarkAgentX's read found nothing (a 503 then)…
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {"10": {"id": "110"}}}  # …now there is
        with self.assertRaises(BackendError) as e:
            self.b.history("500", None, 5)
        self.assertEqual(e.exception.kind, "unreachable")

    def test_an_empty_business_answer_is_none(self):
        S.api_answers["chats.PullRecentChatsRequest"] = {"hasMore": False}  # protobuf leaves empty lists out
        self.assertEqual(self.b.recent_chats(5), [])

    def test_reactions_a_status_packet_leaves_unknown(self):
        client, _ = self.b._signed_in()
        orig = client.api
        self.addCleanup(setattr, client, "api", orig)
        calls = []

        def answer(kind, data=None, raw=None):
            calls.append(list(data["messageIds"]))
            return {"messageReactions": []} if len(calls) == 1 else {"status": 200, "cmd": 24}  # the 2nd: a packet

        client.api = answer
        ids = [str(900 + i) for i in range(larkagentx.REACTIONS_ASK_MOST + 2)]
        got = self.b.my_reactions(ids)
        self.assertEqual(got.unasked, set(calls[1]), "the batch answered by a packet alone is unknown")
        client.api = lambda kind, data=None, raw=None: {"status": 200, "cmd": 24}
        with self.assertRaises(BackendError):
            self.b.my_reactions(["901"])  # nothing answered at all: an error, as before

    def test_done_cards_both_forms(self):
        f = larkagentx.done_cards
        # read back (protobuf_to_dict): numbers, each card's own feedType
        self.assertEqual(f([{"id": "500", "type": 1, "feedType": 2, "updateTime": 1763000000, "updateTimeMs": 1763000000500},
                            {"id": "501", "type": 1, "feedType": 1, "updateTime": 1},  # in the inbox
                            {"id": "doc-1", "type": 3, "feedType": 2},  # a document's card
                            {"id": "502", "type": 1, "feedType": 2, "status": 3},  # deleted
                            {"id": "503", "type": 1, "feedType": 2, "updateTime": 1763000001},
                            "junk", {"type": 1, "feedType": 2}]),
                         {"500": 1763000000.5, "503": 1763000001.0})
        # a push (MessageToDict): names, int64 as strings, the push's box for its cards
        self.assertEqual(f([{"id": "500", "type": "CHAT", "updateTime": "1763000002"}, {"id": "9", "type": "THREAD"}], "DONE"),
                         {"500": 1763000002.0})
        self.assertEqual(f([{"id": "500", "type": "CHAT"}], "INBOX"), {})
        self.assertEqual(f([{"id": "500", "type": "CHAT", "feedType": "INBOX"}], "DONE"), {}, "a card's own feedType first")
        self.assertEqual(f([{"id": "500", "type": 1, "feedType": 2}], None, {"501"}), {}, "only the chats asked about")
        self.assertEqual(f([{"id": "500", "type": 1, "feedType": 2}]), {"500": 0.0}, "when unknown")

    def test_chat_done_states_by_ids(self):
        self.assertTrue(self.b.done_marks)
        S.api_answers["feed.PullFeedCardsByIdsRequest"] = {"cards": {
            "500": {"id": "500", "type": 1, "feedType": 2, "updateTimeMs": 1763000000500},
            "501": {"id": "501", "type": 1, "feedType": 1},
            "502": {"type": 1, "feedType": 2, "updateTime": 1763000002},  # keyed by its id, without it inside
            "504": {"id": "504", "type": 1}}}  # no feedType: not an answer
        self.assertEqual(self.b.chat_done_states(["500", "501", "502", "503", "504", "500", ""]),
                         {"500": 1763000000.5, "501": None, "502": 1763000002.0},
                         "answered: done (when) or in the inbox (None); no card or no feedType is no answer")
        S.api_answers["feed.PullFeedCardsByIdsRequest"] = {"status": 503}  # an error packet: no cards at all
        self.assertEqual(self.b.chat_done_states(["500"]), {}, "nothing said: nothing answered")
        S.api_answers["feed.PullFeedCardsByIdsRequest"] = {"cards": {"500": {"id": "500", "type": 1, "feedType": 2}}}
        self.assertEqual(S.api_calls[-2], ("feed.PullFeedCardsByIdsRequest", {"feedCardIdentities": [
            {"id": "500", "type": 1}, {"id": "501", "type": 1}, {"id": "502", "type": 1}, {"id": "503", "type": 1},
            {"id": "504", "type": 1}]}))
        n = len(S.api_calls)
        self.b.chat_done_states([str(i) for i in range(120)])
        self.assertEqual(len(S.api_calls) - n, 3, "at most DONE_ASK_MOST a request")

    def test_chat_done_states_a_failed_batch_leaves_only_its_chats_out(self):
        calls = []

        def answer(type_or_cmd, data=None, raw=None):
            calls.append(data)
            if len(calls) == 2:
                raise R.ConnectionError("down")
            return {"cards": {c["id"]: {"id": c["id"], "type": 1, "feedType": 2} for c in data["feedCardIdentities"]}}

        client, _ = self.b._signed_in()
        orig = client.api
        client.api = answer
        self.addCleanup(setattr, client, "api", orig)
        out = self.b.chat_done_states([str(i) for i in range(110)])
        self.assertEqual(sorted(out, key=int), [str(i) for i in range(50)] + [str(i) for i in range(100, 110)])
        self.assertTrue(all(v == 0.0 for v in out.values()))
        client.api = lambda *a, **k: (_ for _ in ()).throw(R.ConnectionError("down"))
        with self.assertRaises(BackendError) as e:
            self.b.chat_done_states(["500"])
        self.assertEqual(e.exception.kind, "unreachable", "none answered: an error")

    def test_every_group_page_by_page_newest_joined_first(self):
        client, me = self.b._signed_in()
        asked = []

        def answer(kind, data=None, raw=None):
            asked.append((kind, data))
            if kind == "chats.PullGroupChatsRequest":
                if data["updateTime"] == 0:
                    return {"chatIds": ["g1", "g2", "g4"], "hasMore": True, "nextUpdateTime": 100,
                            "chatJoinTimes": {"g1": 10, "g2": 20, "g4": 15}}
                return {"chatIds": ["g3", "g1"], "hasMore": False, "nextUpdateTime": 200}
            if kind == "chats.PullChatsByIdsRequest":
                every = {"g1": {"id": "g1", "type": 2, "name": "项目群", "joinTimeMs": 10000, "memberCount": 9},
                         "g2": {"id": "g2", "type": 2, "name": "解散的群", "isDissolved": True},
                         "g3": {"id": "g3", "type": 3, "name": "话题群", "joinTimeMs": 30000},
                         "g4": {"id": "g4", "type": 2, "name": "冻结的群", "isFrozen": True}}
                return {"chats": {c: every[c] for c in data["chatIds"] if c in every}}
            raise ValueError(kind)

        orig = client.api
        client.api = answer
        self.addCleanup(setattr, client, "api", orig)
        self.assertEqual(self.b.group_candidates(10), [], "nothing until read")
        self.b._groups_work(client, me)
        groups = self.b.group_candidates(10)
        self.assertEqual([(g.id, g.name, g.kind) for g in groups], [("g3", "话题群", "group"), ("g1", "项目群", "group")])
        self.assertEqual(groups[1].members, 9)
        self.assertEqual([d["updateTime"] for k, d in asked if k == "chats.PullGroupChatsRequest"], [0, 100])
        self.assertEqual([d["chatIds"] for k, d in asked if k == "chats.PullChatsByIdsRequest"], [["g1", "g2", "g4", "g3"]])
        self.assertEqual([g.id for g in self.b.group_candidates(1)], ["g3"])
        self.b.logout()
        self.assertEqual(self.b.group_candidates(10), [], "another sign-in starts from nothing")

    def set_groups(self, me, groups):
        with self.b._groups_mu:
            self.b._groups_owner = me.id
            self.b._groups = [larkagentx.Chat(id=i, kind="group", name=n, members=m, topic=t) for i, n, m, t in groups]
            self.b._groups_join = {g[0]: 100 - k for k, g in enumerate(groups)}
            self.b._groups_view = (me.id, tuple(self.b._groups))

    def test_group_scan_resumes_failed_page_and_reads_only_new_details(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("g1", "旧群", 2, False)])
        self.b._groups_details_at = time.monotonic()
        pages, details = [], []

        def answer(kind, data=None, raw=None):
            if kind == "chats.PullGroupChatsRequest":
                cursor = data["updateTime"]
                pages.append(cursor)
                if cursor == 0:
                    return {"chatIds": ["g1"], "hasMore": True, "nextUpdateTime": 100}
                if len(pages) == 2:
                    return {"status": 503}
                return {"chatIds": ["g2"], "hasMore": False}
            details.append(data["chatIds"])
            return {"chats": {"g2": {"type": 2, "name": "新群"}}}

        with patch.object(client, "api", side_effect=answer):
            self.b._groups_work(client, me)
            self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g1"])
            self.b._groups_work(client, me)
        self.assertEqual(pages, [0, 100, 100])
        self.assertEqual(details, [["g2"]])
        self.assertEqual({g.id for g in self.b.group_candidates(10)}, {"g1", "g2"})

    def test_unknown_groups_use_single_chat_lookup_and_negative_ttl(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("g1", "旧群", 2, False)])
        self.b._groups_at = 10000.0
        lookups = []

        def answer(kind, data=None, raw=None):
            lookups.append((kind, data))
            return {"chats": {"new": {"type": 2, "name": "新群", "joinTimeMs": 200000},
                              "visitor": {"type": 2, "role": "VISITOR"}}}

        self.b._chats["visitor"] = (20000.0, larkagentx.Chat("visitor", "group", "围观"))
        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10010.0) as clock, \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._apply_chats({"new": {"type": 2, "name": "push only"}}, [], me)
            self.b._seen_group("visitor", me)
            self.b._refresh_groups(client, me)
            self.assertEqual([(g.id, g.name) for g in self.b.group_candidates(10)], [("new", "新群"), ("g1", "旧群")])
            self.assertEqual(lookups, [("chats.PullChatsByIdsRequest", {"chatIds": ["new", "visitor"]})])
            self.b._seen_group("visitor", me)
            self.b._refresh_groups(client, me)
            self.assertEqual(len(lookups), 1)
            clock.return_value += larkagentx.GROUPS_MISS_TTL
            self.b._groups_at = clock.return_value  # the periodic list was just refreshed
            self.b._seen_group("visitor", me)
            self.b._refresh_groups(client, me)
            self.assertEqual(lookups[-1], ("chats.PullChatsByIdsRequest", {"chatIds": ["visitor"]}))

    def test_group_scan_exponential_backoff_and_resume_failed_details(self):
        client, me = self.b._signed_in()
        pages, details = [], []
        available = False

        def answer(kind, data=None, raw=None):
            if kind == "chats.PullGroupChatsRequest":
                pages.append(data["updateTime"])
                return {"chatIds": ["g1", "g2", "g3"], "hasMore": False}
            details.append(data["chatIds"])
            if data["chatIds"] == ["g3"] and not available:
                return {"status": 503}
            return {"chats": {cid: {"type": 2, "name": cid} for cid in data["chatIds"]}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(larkagentx, "GROUPS_INFO_MOST", 2), \
                patch.object(larkagentx, "GROUPS_SCAN_MAX_AGE", 3600, create=True), \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            for delay in (60, 120, 240, 480, 900, 900):
                self.b._refresh_groups(client, me)
                count = len(details)
                self.assertEqual(self.b._groups_retry_at, clock.return_value + delay)
                clock.return_value += delay - 1
                self.b._refresh_groups(client, me)
                self.assertEqual(len(details), count)
                clock.return_value += 1
            available = True
            self.b._refresh_groups(client, me)
        self.assertEqual(pages, [0])
        self.assertEqual(details, [["g1", "g2"]] + [["g3"]] * 7)
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g1", "g2", "g3"])
        self.assertEqual(self.b._groups_backoff, 60)

    def test_a_scan_checks_a_group_it_did_not_list_before_reporting_it_gone(self):
        client, me = self.b._signed_in()
        gone, lookups = [], []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)
        self.b._groups_at = 10000.0
        self.b._groups_whole_ids = {"unread"}
        answers = {
            "single": {"type": 2, "name": "单查确认的群"},
            "unread": {"name": "详情未给群类型"},
        }
        packet = None

        def answer(kind, data=None):
            if kind == "chats.PullGroupChatsRequest":
                return {"chatIds": [], "hasMore": False}
            ids = data["chatIds"]
            lookups.append(ids)
            return packet if packet is not None else {"chats": {cid: answers[cid] for cid in ids if cid in answers}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10001.0), \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._apply_chats({"single": {"type": 2}}, [], me)
            self.b._refresh_groups(client, me)
            self.assertEqual([g.id for g in self.b.group_candidates(10)], ["single"])
            answers["single"]["name"] = "新名"
            self.b._groups_work(client, me)
            self.assertEqual(lookups, [["single"], ["single", "unread"]])
            self.assertEqual([(g.id, g.name) for g in self.b.group_candidates(10)], [("single", "新名")])
            self.assertEqual(gone, [])
            packet = {"status": 503}
            self.b._groups_work(client, me)
            self.assertEqual([g.id for g in self.b.group_candidates(10)], ["single"])
            self.assertEqual(gone, [])
            packet = None
            answers["single"] = {"role": "VISITOR"}
            del answers["unread"]
            self.b._groups_work(client, me)
            self.assertEqual(gone, ["single", "unread"])
            self.assertEqual(self.b.group_candidates(10), [])
            self.b._groups_work(client, me)
            self.assertEqual(len(lookups), 4, "confirmed departures are not reported repeatedly")

    def test_targeted_failure_retries_with_backoff_and_no_negative_cache(self):
        client, me = self.b._signed_in()
        lookups = []
        replies = iter([{"status": 503}, None, {"chats": {"g": "bad detail"}}, {"cmd": 6}, {"status": 503}, {"status": 503},
                        {"chats": {"g": {"type": 2, "name": "新群"}}}])

        def answer(kind, data=None):
            self.assertEqual(kind, "chats.PullChatsByIdsRequest")
            lookups.append(data["chatIds"])
            return next(replies)

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._groups_at = clock.return_value
            self.b._apply_chats({"g": {"type": 2}}, [], me)
            for count, delay in enumerate((60, 120, 240, 480, 900, 900), 1):
                self.b._refresh_groups(client, me)
                self.assertIn("g", self.b._groups_pending)
                self.assertNotIn("g", self.b._groups_missed)
                clock.return_value += delay - 1
                self.b._refresh_groups(client, me)
                self.assertEqual(len(lookups), count)
                clock.return_value += 1
            self.b._refresh_groups(client, me)
        self.assertEqual(lookups, [["g"]] * 7)
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g"])
        self.assertNotIn("g", self.b._groups_pending)

    def test_targeted_details_without_type_are_cached_without_delaying_other_groups(self):
        client, me = self.b._signed_in()
        lookups = []
        details = {"unclear": {"name": "详情未给群类型"}, "visitor": {"role": "VISITOR"}}
        pushed = {cid: {"type": 2} for cid in ("unclear", "visitor", "missing")}

        def answer(kind, data=None):
            self.assertEqual(kind, "chats.PullChatsByIdsRequest")
            ids = data["chatIds"]
            lookups.append(ids)
            return {"chats": {cid: details[cid] for cid in ids if cid in details}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._groups_at = clock.return_value
            self.b._apply_chats(pushed, [], me)
            self.b._refresh_groups(client, me)
            self.assertEqual(self.b.group_candidates(10), [])
            details["new"] = {"type": 2, "name": "新群"}
            self.b._apply_chats({"new": {"type": 2}}, [], me)
            self.b._refresh_groups(client, me)
            self.assertEqual([g.id for g in self.b.group_candidates(10)], ["new"])

            clock.return_value += larkagentx.GROUPS_MISS_TTL - 1
            self.b._apply_chats(pushed, [], me)
            self.b._refresh_groups(client, me)
            self.assertEqual(lookups, [["unclear", "visitor", "missing"], ["new"]])

            clock.return_value += 1
            self.b._apply_chats({"unclear": {"type": 2}}, [], me)
            self.b._refresh_groups(client, me)
        self.assertEqual(lookups, [["unclear", "visitor", "missing"], ["new"], ["unclear"]])

    def test_group_details_are_reread_daily(self):
        client, me = self.b._signed_in()
        gone, lookups = [], []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)
        infos = {"closed": {"type": 2, "name": "旧群"}, "renamed": {"type": 2, "name": "原名", "memberCount": 2}}

        def answer(kind, data=None):
            if kind == "chats.PullGroupChatsRequest":
                return {"chatIds": list(infos), "hasMore": False}
            lookups.append(data["chatIds"])
            return {"chats": {cid: infos[cid] for cid in data["chatIds"]}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._refresh_groups(client, me)
            infos["closed"]["isDissolved"] = True
            infos["renamed"] = {"type": 3, "name": "新名", "memberCount": 5}
            for _ in range(3):
                clock.return_value += larkagentx.GROUPS_EVERY
                self.b._refresh_groups(client, me)
            self.assertEqual(len(lookups), 1)
            self.assertEqual(gone, [])
            clock.return_value += larkagentx.GROUPS_EVERY
            self.b._refresh_groups(client, me)
        self.assertEqual(lookups, [["closed", "renamed"]] * 2)
        self.assertEqual(gone, ["closed"])
        self.assertEqual([(g.id, g.name, g.members) for g in self.b.group_candidates(10)], [("renamed", "新名", 5)])

    def test_group_scan_discards_pages_after_ten_minutes(self):
        client, me = self.b._signed_in()
        pages = []

        def answer(kind, data=None):
            if kind == "chats.PullGroupChatsRequest":
                cursor = data["updateTime"]
                pages.append(cursor)
                if len(pages) == 1:
                    return {"chatIds": ["old"], "hasMore": True, "nextUpdateTime": 10}
                if len(pages) == 2:
                    return {"status": 503}
                return {"chatIds": ["current"], "hasMore": False}
            return {"chats": {cid: {"type": 2, "name": cid} for cid in data["chatIds"]}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._refresh_groups(client, me)
            clock.return_value += 601
            self.b._refresh_groups(client, me)
        self.assertEqual(pages, [0, 10, 0])
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["current"])

    def test_repeated_bad_cursor_publishes_additions_without_deletions(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("ended", "已解散的群", 2, False), ("quiet", "未读到的群", 2, False)])
        gone, pages = [], []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)

        def answer(kind, data=None):
            if kind == "chats.PullGroupChatsRequest":
                cursor = data["updateTime"]
                pages.append(cursor)
                if not cursor:
                    return {"chatIds": ["ended"], "hasMore": True, "nextUpdateTime": 10}
                return {"chatIds": ["new", "later"], "hasMore": True}  # ids without the next cursor
            if data["chatIds"] == ["later"]:
                return {"status": 503}  # publish the successful detail batch
            return {"chats": {"ended": {"type": 2, "isDissolved": True}, "new": {"type": 2, "name": "新群"}}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(larkagentx, "GROUPS_INFO_MOST", 2), \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            for _ in range(3):
                self.b._refresh_groups(client, me)
                clock.return_value = self.b._groups_retry_at
        self.assertEqual(pages, [0, 10, 10, 10])
        self.assertEqual({g.id for g in self.b.group_candidates(10)}, {"ended", "quiet", "new"})
        self.assertEqual(gone, [])
        self.assertIsNone(self.b._groups_scan)

    def test_recent_negative_expires_in_one_hour(self):
        client, me = self.b._signed_in()
        with patch.object(client, "api", return_value={"chats": {"g": {"role": "VISITOR"}}}) as api, \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._groups_at = clock.return_value
            self.b._apply_chats({"g": {"type": 2}}, [], me)
            self.b._refresh_groups(client, me)
            api.return_value = {"chats": {"g": {"type": 2, "name": "现在已入群"}}}
            clock.return_value += 3599
            self.b._apply_chats({"g": {"type": 2}}, [], me)
            self.b._refresh_groups(client, me)
            self.assertEqual(api.call_count, 1)
            clock.return_value += 1
            self.b._apply_chats({"g": {"type": 2}}, [], me)
            self.b._refresh_groups(client, me)
        self.assertEqual(api.call_count, 2)
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g"])

    def test_old_workers_cannot_publish_or_release_the_new_accounts_worker(self):
        for targeted, failed in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(targeted=targeted, failed=failed):
                self.b.logout()
                self.b.restore(dict(CREDS))
                client, me = self.b._signed_in()
                if targeted:
                    self.b._groups_at = 10000.0
                    self.b._apply_chats({"old": {"type": 2}}, [], me)
                gone = []
                self.b.on_chat_gone = lambda cid, account="": gone.append((cid, account))

                def answer(kind, data=None):
                    self.b.logout()
                    other = self.b.restore(dict(CREDS, user_id="7999", user_name="另一位用户"))
                    self.set_groups(other, [("current", "当前账号的群", 2, False)])
                    self.b._groups_busy = True
                    self.b._groups_pending["new"] = None
                    if failed:
                        return {"status": 503}
                    if targeted:
                        return {"chats": {"old": {"type": 2, "name": "上一账号的群"}}}
                    return {"chatIds": [], "hasMore": False}

                with patch.object(client, "api", side_effect=answer), \
                        patch.object(time, "monotonic", return_value=10000.0), \
                        patch.object(threading.Thread, "start", lambda worker: worker.run()):
                    self.b._refresh_groups(client, me)
                self.assertEqual([g.id for g in self.b.group_candidates(10)], ["current"])
                self.assertEqual(self.b._groups_pending, {"new": None})
                self.assertEqual(self.b._groups_missed, {})
                self.assertTrue(self.b._groups_busy)
                self.assertIsNone(self.b._groups_scan)
                self.assertEqual(self.b._groups_retry_at, 0)
                self.assertEqual(getattr(self.b, "_groups_probe_at", 0), 0)
                self.assertEqual(gone, [])

    def test_targeted_failure_during_scan_backoff_keeps_its_own_retry(self):
        client, me = self.b._signed_in()
        gone, requests = [], []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)

        def answer(kind, data=None):
            if kind == "chats.PullGroupChatsRequest":
                return {"chatIds": ["g", "quiet"], "hasMore": False}
            ids = data["chatIds"]
            requests.append(ids)
            if len(requests) in (2, 3):
                return {"status": 503}
            if len(requests) == 1:
                return {"chats": {"g": {"type": 2, "isDissolved": True}}}
            return {"chats": {cid: {"type": 2, "name": "新详情"} for cid in ids}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(larkagentx, "GROUPS_INFO_MOST", 1), \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._refresh_groups(client, me)
            self.b._apply_chats({"g": {"type": 2}}, [], me)
            clock.return_value += 1
            self.b._refresh_groups(client, me)  # a probe can run while the scan waits
            self.assertIn("g", self.b._groups_pending, "the probe failed too")
            clock.return_value += 59
            self.b._refresh_groups(client, me)  # only the scan's backoff has expired
            clock.return_value += 1
            self.b._refresh_groups(client, me)  # the probe can now retry
        self.assertEqual(requests, [["g"], ["quiet"], ["g"], ["quiet"], ["g"]])
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["quiet", "g"])
        self.assertEqual(gone, [])

    def test_definite_targeted_answer_during_scan_backoff_supersedes_older_details(self):
        client, me = self.b._signed_in()
        requests = []

        def answer(kind, data=None):
            if kind == "chats.PullGroupChatsRequest":
                return {"chatIds": ["g", "quiet"], "hasMore": False}
            ids = data["chatIds"]
            requests.append(ids)
            if len(requests) == 1:
                return {"chats": {"g": {"type": 2, "name": "旧名"}}}
            if len(requests) == 2:
                return {"status": 503}
            if ids == ["g"]:
                return {"chats": {"g": newer}} if newer else {}
            return {"chats": {"quiet": {"type": 2, "name": "其他群"}}}

        with patch.object(client, "api", side_effect=answer), \
                patch.object(time, "monotonic", return_value=10000.0) as clock, \
                patch.object(larkagentx, "GROUPS_INFO_MOST", 1), \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            for label, newer in (("in", {"type": 2, "name": "新名"}), ("out", None)):
                with self.subTest(membership=label):
                    self.b._reset_groups()
                    requests.clear()
                    self.b._refresh_groups(client, me)
                    self.b._apply_chats({"g": {"type": 2}}, [], me)
                    self.b._refresh_groups(client, me)
                    self.assertIsNotNone(self.b._groups_scan, "probe finishes before the scan retries")
                    clock.return_value += 60
                    self.b._refresh_groups(client, me)
                    self.assertEqual(requests, [["g"], ["quiet"], ["g"], ["quiet"]])
                    expected = {"quiet": "其他群", "g": "新名"} if newer else {"quiet": "其他群"}
                    self.assertEqual({g.id: g.name for g in self.b.group_candidates(10)}, expected)

    def test_push_leaving_during_targeted_lookup_wins(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("g1", "旧群", 2, False)])
        self.b._groups_at = time.monotonic()
        gone = []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)

        def answer(kind, data=None, raw=None):
            self.b._apply_chats({}, ["g2"], me)
            return {"chats": {"g2": {"type": 2, "name": "刚退出的群"}}}

        with patch.object(client, "api", side_effect=answer) as api, \
                patch.object(threading.Thread, "start", lambda worker: worker.run()):
            self.b._apply_chats({"g2": {"type": 2}}, [], me)
            self.b._refresh_groups(client, me)
            api.assert_called_once_with("chats.PullChatsByIdsRequest", {"chatIds": ["g2"]})
        self.assertEqual(gone, ["g2"])
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g1"])

    def test_group_candidates_uses_published_list_without_adapter_locks(self):
        _, me = self.b._signed_in()
        self.set_groups(me, [("fixture", "示例群", 2, False)])
        done, result = threading.Event(), []

        def read():
            result.extend(g.id for g in self.b.group_candidates(5))
            done.set()

        with self.b._lock, self.b._groups_mu:
            worker = threading.Thread(target=read, daemon=True)
            worker.start()
            self.assertTrue(done.wait(5))
        worker.join(5)
        self.assertEqual(result, ["fixture"])

    def test_groups_change_with_pushes_and_messages(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("g1", "旧名", 5, True), ("g3", "话题群", 3, False), ("g4", "围观的群", 2, False)])
        self.b._apply_chats({"g9": {"id": "g9", "type": 2, "name": "新建的群"}, "g1": {"id": "g1", "type": 2, "name": "新名"},
                             "g4": {"id": "g4", "role": 2}, "d1": {"id": "d1", "type": 1, "name": "某人"}}, ["g3"], me)
        groups = self.b.group_candidates(10)
        self.assertEqual([(g.id, g.name, g.members, g.topic) for g in groups], [("g1", "新名", 5, True)],
                         "renamed with what it had kept; left, and only looked in: gone")
        self.assertEqual(list(self.b._groups_pending), ["g9"], "only the unknown group is queued")
        self.b._apply_chats({"g1": {"id": "g1", "isDissolved": True}}, [], me)
        self.assertEqual(self.b.group_candidates(10), [], "dissolved: gone, even without its type")
        self.assertNotIn("g1", self.b._groups_join, "joined again later: a new time")
        with self.b._lock:
            self.b._chats["g8"] = (time.monotonic() + 600, larkagentx.Chat(id="g8", kind="group", name="刚被拉进的群"))
            self.b._chats["d2"] = (time.monotonic() + 600, larkagentx.Chat(id="d2", kind="dm", name="某人"))
        self.b._groups_pending.clear()
        self.b._seen_group("d2", me)
        self.b._seen_group("unknown", me)
        self.assertFalse(self.b._groups_pending, "a direct chat, or one not read: nothing")
        self.b._seen_group("g8", me)
        self.assertEqual(self.b.group_candidates(10), [], "a message alone does not say the account is a member…")
        self.assertEqual(list(self.b._groups_pending), ["g8"], "…the targeted read does")
        self.set_groups(me, [("g8", "群八", 2, False)])
        other = larkagentx.Account("someone-else", "别人")
        self.b._apply_chats({"g8": {"id": "g8", "isDissolved": True}}, [], other)
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g8"], "another account's push changes nothing")

    def test_a_push_for_another_account_is_not_put_on_this_ones_read(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("g1", "群一", 3, False)])
        with self.b._groups_mu:
            self.b._groups_busy = True  # a read of every group is out
        other = larkagentx.Account("someone-else", "别人")
        self.b._apply_chats({"g1": {"id": "g1", "isDissolved": True}}, [], other)  # heard on the link of another
        real = self.b._read_groups
        self.addCleanup(setattr, self.b, "_read_groups", real)
        self.b._read_groups = lambda c, scan: (
            [larkagentx.Chat(id="g1", kind="group", name="群一")], {"g1": 1}, True, {"g1"}, set())
        self.b._groups_work(client, me)
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g1"], "another account's push put on the read")

    def test_groups_left_or_dissolved_are_told_to_the_core(self):
        client, me = self.b._signed_in()
        gone, whose = [], set()
        self.b.on_chat_gone = lambda cid, account="": (gone.append(cid), whose.add(account))
        self.set_groups(me, [("g1", "群一", 3, False), ("g2", "群二", 3, False), ("g3", "群三", 3, False)])
        self.b._apply_chats({"g1": {"id": "g1", "isDissolved": True}, "g2": {"id": "g2", "type": 2, "name": "群二新名"}},
                            ["g9"], me)
        self.assertEqual(sorted(gone), ["g1", "g9"], "dissolved, and one the push says is no longer valid")
        self.assertEqual(whose, {me.id}, "said for the account it was heard for (the core keeps it only for that one)")
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g2", "g3"])

        def read_whole(ids, whole=True, listed=None, ended=None):
            return lambda c, scan: ([larkagentx.Chat(id=i, kind="group", name=i) for i in ids], {i: 1 for i in ids},
                                    whole, set(ids) | set(listed or ()), set(ended or ()))

        real = self.b._read_groups
        self.addCleanup(setattr, self.b, "_read_groups", real)
        S.api_answers["chats.PullChatsByIdsRequest"] = {"chats": {}}
        del gone[:]
        self.b._groups_at = 0.0
        self.b._read_groups = read_whole(["g2"])
        self.b._groups_work(client, me)
        self.assertEqual(gone, ["g3"], "known from before (a part read, or pushed): compared")
        del gone[:]
        self.b._groups, self.b._groups_whole_ids, self.b._groups_at = [], set(), 0.0
        self.b._groups_work(client, me)
        self.assertEqual(gone, [], "the first read of all compares with nothing")
        self.b._read_groups = read_whole(["g2", "g4"], whole=False)
        self.b._groups_work(client, me)
        self.assertEqual(gone, [], "a part read says nothing about the others")
        self.b._read_groups = read_whole(["g2"])
        self.b._groups_work(client, me)
        self.assertEqual(gone, ["g4"], "the detail response confirms g4 is absent")
        # listed without its details: kept, not left
        del gone[:]
        self.b._read_groups = read_whole(["g2", "g5"])
        self.b._groups_work(client, me)
        self.b._read_groups = read_whole(["g2"], listed=["g5"])
        self.b._groups_work(client, me)
        self.assertEqual(gone, [], "g5 is still listed, only its details did not come")
        # a part read between two whole reads does not hide a group left
        self.b._read_groups = read_whole(["g2"], whole=False)
        self.b._groups_work(client, me)
        self.b._read_groups = read_whole(["g2"])
        self.b._groups_work(client, me)
        self.assertEqual(gone, ["g5"], "listed by the last whole read, gone from this one")
        # listed, but its details say it is over (dissolved, or only looked into now)
        del gone[:]
        self.b._read_groups = read_whole(["g2", "g6"])
        self.b._groups_work(client, me)
        self.b._read_groups = read_whole(["g2"], listed=["g6"], ended=["g6"])
        self.b._groups_work(client, me)
        self.assertEqual(gone, ["g6"])
        # a part read keeps what it did not reach on the list (找群 still finds a quiet group)
        self.b._read_groups = read_whole(["g2", "g7"])
        self.b._groups_work(client, me)
        self.b._read_groups = read_whole(["g7"], whole=False)
        self.b._groups_work(client, me)
        self.assertEqual(sorted(g.id for g in self.b.group_candidates(10)), ["g2", "g7"])
        # a whole answer of no group at all (the service said so): the last ones were left
        del gone[:]
        self.b._read_groups = read_whole([])
        self.b._groups_work(client, me)
        self.assertEqual(sorted(gone), ["g2", "g7"])
        self.assertEqual(self.b.group_candidates(10), [])

    def test_what_is_heard_during_a_read_is_put_on_its_result(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("g1", "要退的群", 3, False)])
        real = self.b._read_groups

        def read(c, scan):
            self.b._apply_chats({}, ["g1"], me)  # left while the read was out
            self.b._apply_chats({"g2": {"id": "g2", "type": 2, "name": "群二新名"}}, [], me)
            return [larkagentx.Chat(id="g1", kind="group", name="要退的群"), larkagentx.Chat(id="g2", kind="group", name="群二")], \
                {"g1": 5, "g2": 4}, True, {"g1", "g2"}, set()

        self.b._read_groups = read
        self.addCleanup(setattr, self.b, "_read_groups", real)
        gone = []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)
        with self.b._groups_mu:
            self.b._groups_busy = True
        self.b._groups_work(client, me)
        self.assertEqual(gone, ["g1"], "told once, when it was pushed, not again when the read's result came")
        self.assertEqual([(g.id, g.name) for g in self.b.group_candidates(10)], [("g2", "群二新名")],
                         "the read's older list does not bring it back, nor the old name")
        self.b._apply_chats({"g2": {"id": "g2", "type": 2, "name": "群二又改名"}}, [], me)
        self.assertEqual([g.name for g in self.b.group_candidates(10)], ["群二又改名"], "a later push stays")
        self.assertIsNone(self.b._groups_scan)

    def test_the_end_said_outright_or_not_at_all(self):
        client, _ = self.b._signed_in()
        orig = client.api
        self.addCleanup(setattr, client, "api", orig)
        client.api = lambda kind, data=None, raw=None: {"hasMore": False}
        groups, _, whole, listed, ended = self.b._read_groups(client, larkagentx._GroupScan(set()))
        self.assertEqual((groups, whole, listed), ([], True, set()), "in no group: said outright")
        client.api = lambda kind, data=None, raw=None: {"nextUpdateTime": 5}
        _, _, whole, _, _ = self.b._read_groups(client, larkagentx._GroupScan(set()))
        self.assertFalse(whole, "neither ids nor an end: not the whole list")

    def test_details_without_a_type_are_not_the_end(self):
        client, me = self.b._signed_in()
        gone = []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)
        self.set_groups(me, [("g1", "群一", 3, False)])
        self.b._groups_whole_ids, self.b._groups_at = {"g1"}, 1.0

        def answer(kind, data=None, raw=None):
            if kind == "chats.PullGroupChatsRequest":
                return {"chatIds": ["g1"], "hasMore": False}
            return {"chats": {"g1": {"id": "g1", "name": "群一", "role": "MEMBER", "status": "NORMAL"}}}  # no type

        orig = client.api
        client.api = answer
        self.addCleanup(setattr, client, "api", orig)
        self.b._groups_work(client, me)
        self.assertEqual(gone, [])
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g1"], "kept as it was shown")

    def test_a_packet_without_the_list_is_no_read(self):
        client, me = self.b._signed_in()
        gone = []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)
        self.set_groups(me, [("g1", "群一", 3, False)])
        self.b._groups_whole_ids = {"g1"}
        self.b._groups_at = 1.0
        orig = client.api
        client.api = lambda kind, data=None, raw=None: {"status": 200, "cmd": 82}
        self.addCleanup(setattr, client, "api", orig)
        self.b._groups_work(client, me)
        self.assertEqual(gone, [], "a status 200 with no list is not 'in no group at all'")
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g1"])

    def test_a_push_told_once_even_when_the_read_also_lacks_it(self):
        client, me = self.b._signed_in()
        gone = []
        self.b.on_chat_gone = lambda cid, account="": gone.append(cid)
        self.set_groups(me, [("g1", "群一", 3, False), ("g2", "群二", 3, False)])
        self.b._groups_whole_ids = {"g1", "g2"}
        self.b._groups_at = 1.0
        real = self.b._read_groups

        def read(c, scan):
            self.b._apply_chats({}, ["g1"], me)  # left while the read was out
            return [larkagentx.Chat(id="g2", kind="group", name="群二")], {"g2": 4}, True, {"g2"}, set()

        self.b._read_groups = read
        self.addCleanup(setattr, self.b, "_read_groups", real)
        with self.b._groups_mu:
            self.b._groups_busy = True
        self.b._groups_work(client, me)
        self.assertEqual(gone, ["g1"], "once")

    def test_a_status_packet_keeps_the_list(self):
        client, me = self.b._signed_in()
        self.set_groups(me, [("g1", "群一", 3, False)])
        orig = client.api
        client.api = lambda kind, data=None, raw=None: {"status": 503}
        self.addCleanup(setattr, client, "api", orig)
        self.b._groups_work(client, me)
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g1"])

        pages = []

        def answer(kind, data=None, raw=None):
            if kind == "chats.PullGroupChatsRequest":
                pages.append(data["updateTime"])
                if data["updateTime"] == 0:
                    return {"hasMore": True, "nextUpdateTime": 50}  # an empty page, more after it
                return {"chatIds": ["g5"], "hasMore": False}
            return {"chats": {"g5": {"id": "g5", "type": 2, "name": "群五"}}}

        client.api = answer
        self.b._groups_work(client, me)
        self.assertEqual(pages, [0, 50])
        self.assertEqual([g.id for g in self.b.group_candidates(10)], ["g5"])

    def test_reacted_by_both_forms(self):
        f = larkagentx.reacted_by
        d = {"messageReactions": [
                {"messageId": "m1", "reactions": [{"type": "DONE", "userIds": ["me", "u2"], "udpateTimes": {"me": 1763000000}}]},
                {"messageId": "m2", "reactions": [{"type": "OK", "userIds": ["u2"]}]},
                {"messageId": "m3", "reactions": [{"type": "OK", "chatterIds": ["me"], "nanoUpdateTime": 1763000005000000000}]},
                "junk"],
             "selfReactionStatus": [{"userId": "me", "messageId": "m4", "reactionType": "DONE", "nanoUpdateTime": 1763000009000000000},
                                    {"userId": "me", "messageId": "m5", "isCancelled": True}]}
        self.assertEqual(f(d, "me"), {"m1": 1763000000.0, "m3": 1763000005.0, "m4": 1763000009.0})
        self.assertEqual(f(d, "me", {"m1"}), {"m1": 1763000000.0}, "only the messages asked about")
        self.assertEqual(f(d, "me", None, ("done", "OK")), {}, "the types ignored (the /agent's own 🤔 and ❌)")
        self.assertEqual(f(d, ""), {})
        types = {}
        f(d, "me", None, (), types)
        self.assertEqual(types, {"m1": "DONE", "m3": "OK", "m4": "DONE"}, "each one's type (owner_response)")

    def test_my_reactions_asks_by_message(self):
        client, me = self.b._signed_in()
        S.api_answers["reactions.PullReactionsRequest"] = {"messageReactions": [
            {"messageId": "201", "reactions": [{"type": "DONE", "userIds": [me.id]}]}]}
        got = self.b.my_reactions(["201", "202", "201", ""])
        self.assertEqual(got, {"201": 0.0})
        self.assertEqual(got.types, {"201": "DONE"})
        self.assertEqual(S.api_calls[-1], ("reactions.PullReactionsRequest", {"messageIds": ["201", "202"]}))
        S.api_answers["reactions.PullReactionsRequest"] = {"status": 503}
        with self.assertRaises(BackendError):
            self.b.my_reactions(["201"])

    def test_my_reads_by_the_read_positions(self):
        # inbox_read_reply: a main-stream line by its chat's readPosition, a thread reply by its thread's
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {
            "301": {"id": "301", "chatId": "500", "position": 40, "threadMessageType": 0},
            "302": {"id": "302", "chatId": "500", "position": 45},
            "303": {"id": "303", "chatId": "500", "position": -3, "threadId": "t9", "threadPosition": 4,
                    "threadMessageType": 2},
            "304": {"id": "304", "chatId": "500", "position": -3, "threadId": "t9", "threadPosition": 7,
                    "threadMessageType": "THREAD_REPLY_MESSAGE"},
            "305": {"id": "305", "chatId": "600", "position": 9},
            "306": {"id": "306", "chatId": "500", "position": -3, "threadId": "t8", "threadMessageType": 2}}}
        S.api_answers["chats.PullChatsByIdsRequest"] = {"chats": {
            "500": {"id": "500", "readPosition": 42}, "600": {"id": "600"}}}
        S.api_answers["thread.PullThreadsByIDsRequest"] = {"threads": {"t9": {"id": "t9", "readPosition": 5}}}
        got = self.b.my_reads(["301", "302", "303", "304", "305", "306", "307", "301", ""])
        self.assertEqual(got, {"301": True, "302": False, "303": True, "304": False},
                         "a chat or thread that says no read position, a thread reply with no place, one not answered: "
                         "not known")
        asked = dict(S.api_calls[-3:])
        self.assertEqual(asked["messages.PullMessagesByIdsRequest"],
                         {"messageIds": ["301", "302", "303", "304", "305", "306", "307"]})
        self.assertEqual(asked["chats.PullChatsByIdsRequest"], {"chatIds": ["500", "600"]})
        self.assertEqual(asked["thread.PullThreadsByIDsRequest"], {"threadIds": ["t9"]})
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"status": 503}
        with self.assertRaises(BackendError):
            self.b.my_reads(["301"])

    def test_reaction_counts_say_how_many_and_whether_mine_never_who(self):
        client, me = self.b._signed_in()
        S.api_answers["reactions.PullReactionsRequest"] = {
            "messageReactions": [
                {"messageId": "201", "reactions": [{"type": "THUMBSUP", "userIds": ["7002", "7003"], "count": 5},
                                                    {"type": "OK", "userIds": [me.id]},
                                                    {"type": "<b>", "userIds": ["7002"]}]},
                {"messageId": "202", "reactions": [{"type": "DONE", "chatterIds": ["7002"]}]},
                {"messageId": "209", "reactions": [{"type": "OK", "userIds": ["7002"]}]}],
            "selfReactionStatus": [{"userId": me.id, "messageId": "202", "reactionType": "DONE"},
                                   {"userId": me.id, "messageId": "201", "reactionType": "THUMBSUP",
                                    "isCancelled": True}]}
        got = self.b.reaction_counts(["201", "202", "203", "201", ""])
        self.assertEqual(got, {"201": [{"key": "THUMBSUP", "count": 5, "mine": False},
                                       {"key": "OK", "count": 1, "mine": True},
                                       {"key": "<b>", "count": 1, "mine": False}],
                               "202": [{"key": "DONE", "count": 1, "mine": True}],
                               "203": []}, "a message not asked about stays out")
        self.assertNotIn("7002", json.dumps(got))
        self.assertEqual(S.api_calls[-1], ("reactions.PullReactionsRequest", {"messageIds": ["201", "202", "203"]}))
        S.api_answers["reactions.PullReactionsRequest"] = {"status": 503}
        with self.assertRaises(BackendError):
            self.b.reaction_counts(["201"])

    def test_mark_read_sends_what_larkagentx_sends_then_reads_it_back(self):
        S.api_answers["messages.PutReadMessagesRequest"] = {}
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {
            "301": {"id": "301", "chatId": "500", "position": 40}}}
        S.api_answers["chats.PullChatsByIdsRequest"] = {"chats": {"500": {"id": "500", "readPosition": 40}}}
        self.assertTrue(self.b.mark_read("500", "301", 40))
        put = [d for c, d in S.api_calls if c == "messages.PutReadMessagesRequest"]
        self.assertEqual(put, [{"chatId": "500", "maxPosition": 40, "messageIds": ["301"]}])
        S.api_answers["chats.PullChatsByIdsRequest"] = {"chats": {"500": {"id": "500", "readPosition": 39}}}
        self.assertFalse(self.b.mark_read("500", "301", 40), "answered, but not read by the read-back")
        S.api_answers["messages.PutReadMessagesRequest"] = {"status": 403}
        with self.assertRaises(BackendError):
            self.b.mark_read("500", "301", 40)
        for chat, mid, position in (("", "301", 40), ("500", "", 40), ("500", "301", 0)):
            with self.subTest(chat=chat, mid=mid, position=position), self.assertRaises(BackendError):
                self.b.mark_read(chat, mid, position)
        self.assertEqual(len([c for c, _ in S.api_calls if c == "messages.PutReadMessagesRequest"]), 3)

    def test_reading_never_marks_read(self):
        self.b.history("500", limit=50)
        self.b.history("500", limit=3, before_position=5)
        self.assertNotIn("messages.PutReadMessagesRequest", [c for c, _ in S.api_calls])

    def test_the_account_s_own_reaction_changes_reach_the_archive(self):
        class Push:
            def ParseFromString(self, payload):
                self.d = json.loads(payload)

        pb2 = types.SimpleNamespace(reactions=types.SimpleNamespace(PushReactions=Push))
        p2d = types.ModuleType("protobuf_to_dict")
        p2d.protobuf_to_dict = lambda req: req.d
        import larkx.proto

        patches = (patch.dict(sys.modules, {"larkx.proto.lark_all_pb2": pb2, "protobuf_to_dict": p2d}),
                   patch.object(larkx.proto, "lark_all_pb2", pb2, create=True))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        client, me = self.b._signed_in()
        reacted, own = [], []
        self.b.on_reacted, self.b.on_own_reactions = reacted.append, own.append

        def push(d):
            self.b._pushed_reactions(json.dumps(d).encode(), me)

        push({"messageReactions": [{"messageId": "71", "reactions": [{"type": "OK", "userIds": [me.id]}]}]})
        push({"messageReactions": [{"messageId": "72", "reactions": []}],
              "reactionExtraInfos": {"x": {"reactionChatterId": me.id, "isCancelled": True}}})
        push({"messageReactions": [{"messageId": "73", "reactions": [{"type": "OK", "userIds": ["7002"]}]}],
              "reactionExtraInfos": {"x": {"reactionChatterId": "7002"}}})
        self.assertEqual(reacted, [["71"]], "a taken-back one is not a reaction the /agent's done mark follows")
        self.assertEqual(own, [["71"], ["72"]], "one put and one taken back; somebody else's is not the account's")
        self.b.on_own_reactions = lambda ids: 1 / 0
        push({"messageReactions": [{"messageId": "74", "reactions": [{"type": "OK", "userIds": [me.id]}]}]})
        self.assertEqual(reacted, [["71"], ["74"]], "a failing listener changes nothing else")

    def test_chat_members_people_and_bots_kept_for_a_while(self):
        S.api_answers["chats.PullChatChattersRequest"] = {
            "chatters": {"7001": {"id": "7001", "name": "张三", "type": 1, "displayName": {"defaultVal": "不是名字"}},
                         "7002": {"id": "7002", "name": "李四", "type": 1},
                         "8001": {"id": "8001", "name": "构建机器人", "type": 2},
                         "8002": {"id": "8002", "name": "助理", "type": 1, "botConfig": {"x": 1}},
                         "bad": {"id": "x", "name": "不是 id"}, "7003": {"id": "7003", "name": ""}},
            "groupNicknames": {7002: "小李"}, "nextCursor": 0}  # (its keys: numbers, as LarkAgentX decodes them)
        got = self.b.chat_members("500")
        self.assertEqual(got, [
            {"id": "8002", "name": "助理", "real_name": "助理", "kind": "bot"},
            {"id": "8001", "name": "构建机器人", "real_name": "构建机器人", "kind": "bot"},
            {"id": "7002", "name": "小李", "real_name": "李四", "kind": "user"},
            {"id": "7001", "name": "张三", "real_name": "张三", "kind": "user"}])
        self.assertEqual(S.api_calls[-1], ("chats.PullChatChattersRequest", {"chatId": "500", "needChatters": True, "limit": 100}))
        n = len(S.api_calls)
        self.b.chat_members("500")
        self.assertEqual(len(S.api_calls), n, "kept for a while")
        self.b.logout()
        self.b = self.signed_in()
        self.b.chat_members("500")
        self.assertEqual(len(S.api_calls), n + 1, "a sign-in reads them anew")
        S.api_answers["chats.PullChatChattersRequest"] = {"status": 503}
        self.b.logout()
        self.b = self.signed_in()
        with self.assertRaises(BackendError):
            self.b.chat_members("500")

    def pages(self, pages):
        real = self.b._client.api
        self.b._client.api = lambda t, data=None, raw=None: (
            pages[(data or {}).get("cursor", 0)] if t == "chats.PullChatChattersRequest" else real(t, data, raw))
        self.addCleanup(setattr, self.b._client, "api", real)

    def test_chat_members_read_to_the_real_end(self):
        self.pages({0: {"chatters": {"7001": {"id": "7001", "name": "Alice", "type": 1}}, "nextCursor": 5},
                    5: {"chatters": {}, "nextCursor": 9},  # nobody new here, more after it
                    9: {"chatters": {"7002": {"id": "7002", "name": "Alice", "type": 1}}, "nextCursor": 0}})
        got = self.b.chat_members("500")
        self.assertEqual(sorted(m["id"] for m in got), ["7001", "7002"])
        self.assertFalse(any(m.get("partial") for m in got))
        self.pages({0: {"chatters": {"7001": {"id": "7001", "name": "Alice", "type": 1}}, "nextCursor": 5},
                    5: {"chatters": {"7003": {"id": "7003", "name": "Bob", "type": 1}}, "nextCursor": 5}})
        self.assertEqual(len(self.b.chat_members("500")), 2, "kept")
        got = self.b.chat_members("500", fresh=True)
        self.assertTrue(got[0].get("partial"), "a cursor that does not move on: not the whole chat")
        self.pages({0: {"chatters": {}, "nextCursor": 5}, 5: {"chatters": {}, "nextCursor": 5}})
        with self.assertRaises(BackendError):  # stopped before anyone: no list, and the kept one stays
            self.b.chat_members("500", fresh=True)
        self.assertEqual(len(self.b.chat_members("500")), 2)
        self.pages({0: {"status": 200}})
        with self.assertRaises(BackendError):  # a first page that is only a status: no list, the kept one stays
            self.b.chat_members("500", fresh=True)
        self.assertEqual(len(self.b.chat_members("500")), 2)
        self.pages({0: {"chatters": {"7001": {"id": "7001", "name": "Alice", "type": 1}}, "nextCursor": 5},
                    5: {"status": 200}})
        with self.assertRaises(BackendError):  # a later page that is only a status: the rest is not known
            self.b.chat_members("500", fresh=True)

    def test_chat_mute_reads_the_reminder_switch(self):
        cases = [
            ({"isRemind": False}, True),
            ({"isRemind": True}, False),
            ({"userSetting": {"isRemind": False}}, True),
            ({"userSetting": {"isRemind": False}, "isRemind": False}, True),
            ({"userSetting": {"isRemind": True}, "isRemind": False}, None),  # the two disagree: not known
            ({}, None),  # neither field there: not known (left out is not false)
            ({"isRemind": 0}, None),  # only a bool counts
            ({"userSetting": {"isMuteAtAll": True}}, None),  # no @所有人 reminder is another switch
        ]
        for i, (fields, want) in enumerate(cases):
            cid = str(600 + i)
            S.chats[cid] = dict({"id": cid, "type": 2, "name": "群%d" % i}, **fields)
            self.assertIs(self.b.chat_mute(cid), want, fields)
        self.assertIsNone(larkagentx.mute_of(None))
        self.assertTrue(self.b.has_mute)
        S.chats["699"] = OSError("down")
        with self.assertRaises(BackendError):
            self.b.chat_mute("699")

    def test_chat_info_topic_and_cache(self):
        S.chats["502"] = {"id": "502", "type": 2, "chatMode": 3, "name": "", "i18nNames": {"zh_cn": "话题群"}}
        c = self.b.chat_info("502")
        self.assertEqual((c.kind, c.topic, c.name), ("group", True, "话题群"))
        n = len(S.chat_info_calls)
        self.b.chat_info("502")
        self.assertEqual(len(S.chat_info_calls), n, "cached")
        with self.assertRaises(BackendError) as e:
            self.b.chat_info("404")
        self.assertEqual(e.exception.kind, "not_found")

    def test_a_chats_reach_as_its_record_marks_it(self):
        # for Persona's tone cards: external when a cross-organisation mark is set, internal when isCrossTenant is
        # there and none is, not known when the record leaves the marks out (left out is not false)
        cases = [
            ({"isCrossTenant": False}, "internal"),
            ({"isCrossTenant": True}, "external"),
            ({"isCrossTenant": False, "isCrossWithKa": True}, "external"),
            ({"isCrossTenant": False, "isCrossTenantV1": True}, "external"),
            ({"isCrossTenantV1": True}, "external"),
            ({}, ""),
            ({"isCrossWithKa": False}, ""),  # the main mark is not there: not known
            ({"isCrossTenant": 0}, ""),  # only a bool counts
        ]
        for i, (fields, want) in enumerate(cases):
            for kind in (1, 2):
                cid = str(700 + 10 * i + kind)
                S.chats[cid] = dict({"id": cid, "type": kind, "name": "会话%d" % i}, **fields)
                self.assertEqual(self.b.chat_info(cid).reach, want, (fields, kind))
        self.assertEqual(larkagentx.chat_reach(None), "")

    def test_a_chats_open_platform_id_when_its_record_says_it(self):
        S.chats["503"] = {"id": "503", "type": 2, "name": "群", "openChatId": "oc_0a1b2c3d4e5f60718293a4b5c6d7e8f9"}
        S.chats["504"] = {"id": "504", "type": 1, "name": "私聊", "openChatId": " oc_ffee "}
        S.chats["507"] = {"id": "507", "type": 2, "name": "没有"}
        S.chats["508"] = {"id": "508", "type": 2, "name": "不像", "openChatId": "oc_../x"}
        self.assertEqual(self.b.chat_info("503").open_id, "oc_0a1b2c3d4e5f60718293a4b5c6d7e8f9")
        self.assertEqual(self.b.chat_info("504").open_id, "oc_ffee")
        self.assertEqual(self.b.chat_info("507").open_id, "")
        self.assertEqual(self.b.chat_info("508").open_id, "", "only what looks like one")

    def test_the_chat_with_yourself_is_named_after_you(self):
        calls = []
        real = self.b._client.create_chat
        self.b._client.create_chat = lambda uid: (calls.append(uid), real(uid))[1]
        S.created[ME] = "505"
        S.chats["505"] = {"id": "505", "type": 1, "name": ""}
        S.chats["506"] = {"id": "506", "type": 1, "name": ""}  # a dm nobody else has written in yet
        c = self.b.chat_info("505")
        self.assertEqual((c.kind, c.name, c.peer_id), ("dm", "示例用户", ME))
        c = self.b.chat_info("506")
        self.assertEqual((c.name, c.peer_id), ("", ""), "never guessed to be the chat with yourself")
        self.assertEqual(calls, [ME], "asked once")
        self.assertEqual(S.posts, [], "nothing sent")

    def test_reads_only_never_open_a_chat(self):
        calls = []
        real = self.b._client.create_chat
        self.b._client.create_chat = lambda uid: (calls.append(uid), real(uid))[1]
        S.created[ME] = "505"
        S.chats["505"] = {"id": "505", "type": 1, "name": ""}
        with self.b.reads_only():
            c = self.b.chat_info("505")
        self.assertEqual((c.name, c.peer_id), ("", ""), "not known then")
        self.assertEqual(calls, [], "no chat opened by a read that must change nothing")
        self.b._chats.clear()
        self.assertEqual(self.b.chat_info("505").peer_id, ME, "outside it, as before")
        self.assertEqual(calls, [ME])

    def test_the_chat_with_yourself_unknown(self):
        S.chats["505"] = {"id": "505", "type": 1, "name": ""}
        self.b._client.create_chat = lambda uid: (_ for _ in ()).throw(R.ConnectionError("down"))
        c = self.b.chat_info("505")
        self.assertEqual((c.name, c.peer_id), ("", ""))

    def test_a_direct_chat_is_named_after_the_other_person(self):
        from larkx._fake import text_data

        S.chats["501"] = {"id": "501", "type": 1, "name": ""}
        self.assertEqual(self.b.chat_info("501").name, "")
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {"7003": {"name": "示例同事丙"}}}
        self.b._message(frame_msg("301", "501", 3, text_data("在吗"), sender="7003", chat_type=1), ME, self.b._client)
        c = self.b.chat_info("501")
        self.assertEqual((c.kind, c.name, c.peer_id), ("dm", "示例同事丙", "7003"))
        self.b._message(frame_msg("302", "501", 4, text_data("我回"), sender=ME, chat_type=1), ME, self.b._client)
        self.assertEqual(self.b._peers["501"], "7003", "my own message does not make me the other person")

    def test_search_and_names(self):
        S.search_hits = [{"type": "user", "id": "7003", "title": "<h>示例</h>同事丙"},
                         {"type": "group", "id": "500", "title": "示例项目群"}, {"type": "doc", "id": "1", "title": "x"}]
        hits = self.b.search("示例", 10)
        self.assertEqual([(h.kind, h.id, h.name) for h in hits], [("user", "7003", "示例同事丙"), ("group", "500", "示例项目群")])
        self.assertEqual(len(self.b.search("示例", 1)), 1)
        S.user_names[("7003", "500")] = "丙（群昵称）"
        self.assertEqual(self.b.user_name("7003", "500"), "丙（群昵称）")
        self.b.user_name("7003", "500")
        self.assertEqual(len(S.user_name_calls), 1, "cached")
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {"7004": {"name": "示例同事丁"}}}
        self.assertEqual(self.b.user_name("7004"), "示例同事丁")
        self.assertEqual(self.b.user_name(ME), "示例用户")
        self.assertEqual(self.b.user_name(""), "")

    def test_document_mentions(self):
        d = {"status": "NEW", "docFeed": {"id": "f1", "title": "示例方案", "url": "https://example.feishu.cn/wiki/WikiTok1", "type": "WIKI"},
             "docMessages": {
                 "m1": {"id": "m1", "type": "MENTION", "fromId": "7003", "isAtMe": True, "createTime": "1763300000000",
                        "content": "@示例用户 这一段要改吗？", "extra": '{"comment_id": "c9", "reply_id": "r1"}'},
                 "m2": {"id": "m2", "type": "REPLY", "fromId": "7004", "isAtMe": True,
                        "richText": {"elements": {"e1": {"property": {"text": {"content": "看下这里"}}}}},
                        "extra": '{"data": {"commentId": "c10"}}'},
                 "m3": {"id": "m3", "type": "COMMENT", "fromId": "7003", "isAtMe": False, "content": "not for me"},
                 "m4": {"id": "m4", "type": "MENTION", "fromId": ME, "isAtMe": True, "content": "my own"},
                 "m5": {"id": "m5", "type": "SHARE", "fromId": "7003", "isAtMe": True, "content": "a share"},
                 "m6": {"id": "m6", "type": "MENTION", "fromId": "7005", "isAtMe": True, "content": "no extra"}}}
        got = larkagentx.doc_mentions(d, ME)
        self.assertEqual([(m.id, m.comment_id, m.from_id, m.text, m.kind) for m in got],
                         [("m1", "c9", "7003", "@示例用户 这一段要改吗？", "mention"), ("m2", "c10", "7004", "看下这里", "reply"),
                          ("m6", "", "7005", "no extra", "mention")])
        self.assertEqual((got[0].doc_url, got[0].doc_title, got[0].at), ("https://example.feishu.cn/wiki/WikiTok1", "示例方案", 1763300000.0))
        self.assertEqual(larkagentx.doc_mentions({"docMessages": d["docMessages"]}, ME), [], "no document: nothing")

    def test_a_comment_reply_goes_through_lark_cli(self):
        b = self.backend()
        with self.assertRaises(larkagentx.BackendError):
            b.reply_doc_comment("https://example.feishu.cn/docx/T", "c1", "好")  # no lark-cli on this backend

        class CLI:
            def __init__(self):
                self.calls = []

            def add_reply(self, url, cid, text):
                self.calls.append((url, cid, text))
                return "r9"

        b.cli = CLI()
        self.assertEqual(b.reply_doc_comment("https://example.feishu.cn/docx/T", "c1", "好"), "r9")
        self.assertEqual(b.cli.calls, [("https://example.feishu.cn/docx/T", "c1", "好")])

    def test_a_reaction(self):
        S.api_answers["reactions.PutReactionRequest"] = {}
        self.b.react("500", "101", "THINKING")
        self.assertEqual(S.api_calls[-1], ("reactions.PutReactionRequest", {"messageId": "101", "reactionType": "THINKING"}))
        with self.assertRaises(larkagentx.BackendError):
            self.b.react("500", "", "THINKING")
        del S.api_answers["reactions.PutReactionRequest"]  # refused: a BackendError with no library words
        with self.assertRaises(larkagentx.BackendError) as e:
            self.b.react("500", "102", "NOPE")
        self.assertEqual(e.exception.kind, "unavailable")

    def test_taking_a_reaction_back(self):
        S.api_answers["reactions.DeleteReactionRequest"] = {}
        self.b.unreact("500", "101", "THINKING")
        self.assertEqual(S.api_calls[-1], ("reactions.DeleteReactionRequest", {"messageId": "101", "reactionType": "THINKING"}))
        del S.api_answers["reactions.DeleteReactionRequest"]
        with self.assertRaises(larkagentx.BackendError) as e:
            self.b.unreact("500", "102", "THINKING")
        self.assertEqual(e.exception.kind, "unavailable")

    def test_editing_a_sent_message(self):
        import base64
        import json as _json
        S.api_answers["messages.EditMessageRequest"] = {}
        self.b.edit("500", "101", "进度：第二步")
        name, data = S.api_calls[-1]
        self.assertEqual(name, "messages.EditMessageRequest")
        self.assertEqual((data["msgId"], data["type"]), ("101", 4))
        rich = data["content"]["richText"]
        self.assertEqual(rich["innerText"], "进度：第二步")
        (element,) = rich["elementIds"]
        cell = rich["elements"]["dictionary"][element]
        self.assertEqual(cell["tag"], 1)
        self.assertEqual(_json.loads(base64.b64decode(cell["property"]))["content"], "进度：第二步", "the text element carries it")
        for bad in (("500", "", "x"), ("500", "abc", "x"), ("500", "101", "  ")):
            with self.assertRaises(larkagentx.BackendError):
                self.b.edit(*bad)
        S.api_answers["messages.EditMessageRequest"] = {"status": 403}  # only a status: refused, never "edited"
        with self.assertRaises(larkagentx.BackendError) as e:
            self.b.edit("500", "101", "被拒了")
        self.assertEqual(e.exception.kind, "unavailable")
        S.api_answers["messages.EditMessageRequest"] = {"status": 200}
        self.b.edit("500", "101", "可以")
        del S.api_answers["messages.EditMessageRequest"]
        with self.assertRaises(larkagentx.BackendError) as e:
            self.b.edit("500", "101", "改不了")
        self.assertEqual(e.exception.kind, "unavailable")

    def test_taking_a_sent_message_back(self):
        self.assertTrue(self.b.can_recall)
        S.api_answers["messages.DeleteMessageRequest"] = {"message": "101"}
        self.b.recall("500", "101")
        self.assertEqual(S.api_calls[-1], ("messages.DeleteMessageRequest", {"id": "101"}))
        for bad in ("", "abc"):
            with self.assertRaises(larkagentx.BackendError) as e:
                self.b.recall("500", bad)
            self.assertEqual(e.exception.kind, "not_found")
        S.api_answers["messages.DeleteMessageRequest"] = {"status": 403}  # only a status: refused, never "taken back"
        with self.assertRaises(larkagentx.BackendError) as e:
            self.b.recall("500", "101")
        self.assertEqual(e.exception.kind, "unavailable")
        del S.api_answers["messages.DeleteMessageRequest"]  # refused: a BackendError with no library words
        with self.assertRaises(larkagentx.BackendError) as e:
            self.b.recall("500", "102")
        self.assertEqual(e.exception.kind, "unavailable")

    def test_who_is_a_bot(self):
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {
            "7003": {"id": "7003", "name": "示例同事丙", "type": "USER"},
            "8001": {"id": "8001", "name": "示例通知机器人", "type": "BOT"},
            "8002": {"name": "示例智能助手", "type": 3},
            "8003": {"id": "8003", "name": "说不清的"},
            "9999": {"id": "9999", "type": "BOT"}}}
        kinds = self.b.people_kinds(["7003", "8001", "8002", "8003", "0", ""])
        self.assertEqual(kinds, {"7003": "user", "8001": "bot", "8002": "bot"}, "only those asked, only known types")
        self.assertEqual(S.api_calls[-1], ("chatters.PullChattersByIdsRequest", {"chatterIds": ["7003", "8001", "8002", "8003"]}))
        self.assertEqual(self.b.people_kinds([]), {})
        self.assertEqual([larkagentx.chatter_kind(v) for v in ("USER", 1, "bot", 2, "AI", "3", 0, None, "UNKNOWN_CHATTER")],
                         ["user", "user", "bot", "bot", "bot", "bot", "", "", ""])

    def test_media(self):
        b = self.b
        png = b"\x89PNG\r\n\x1a\n" + b"\0" * 20
        host = "https://files.feishu.example/download/messages/101/keys/"
        S.files[host + "img_v3_k?chat_id=500"] = (png, "application/octet-stream")
        S.files[host + "img_v3_enc?chat_id=500"] = (b"\x13\x37" * 10, "image/png")
        S.files[host + "file_v3_k?chat_id=500"] = (b"%PDF-1.7", "application/pdf; charset=binary")
        self.assertEqual(b.media(larkagentx.media_ref("image", "500", "101", "img_v3_k"), 1 << 20), ("image/png", png))
        self.assertEqual(S.downloads[-1][2], CREDS["cookies"], "downloaded with the session")
        self.assertEqual(b.media(larkagentx.media_ref("file", "500", "101", "file_v3_k"), 1 << 20), ("application/pdf", b"%PDF-1.7"))
        with self.assertRaises(BackendError) as e:
            b.media(larkagentx.media_ref("image", "500", "101", "img_v3_enc"), 1 << 20)
        self.assertIn("加密", e.exception.message)
        with self.assertRaises(BackendError) as e:
            b.media(larkagentx.media_ref("image", "500", "101", "img_v3_k"), 10)
        self.assertEqual(e.exception.kind, "too_large")
        S.download_error = R.HTTPError("404", response=R.Response(404))
        with self.assertRaises(BackendError) as e:
            b.media(larkagentx.media_ref("file", "500", "101", "file_v3_k"), 1 << 20)
        self.assertEqual(e.exception.kind, "not_found")
        with self.assertRaises(BackendError) as e:
            b.media("img:example-1", 10)
        self.assertEqual(e.exception.kind, "not_found")

    def test_media_failure_kinds(self):
        """What each failed download is (the core turns it into the code Persona's history import acts on)."""
        b = self.b
        host = "https://files.feishu.example/download/messages/101/keys/"
        S.files[host + "img_v3_enc?chat_id=500"] = (b"\x13\x37" * 10, "image/png")
        S.files[host + "img_v3_page?chat_id=500"] = (b"<html>sign in</html>", "text/html")
        S.files[host + "img_v3_k?chat_id=500"] = (b"\x89PNG\r\n\x1a\n" + b"\0" * 20, "image/png")
        ref = larkagentx.media_ref("image", "500", "101", "img_v3_k")
        cases = [(R.HTTPError("x", response=R.Response(404)), "not_found"),
                 (R.HTTPError("x", response=R.Response(410)), "not_found"),
                 (R.HTTPError("x", response=R.Response(401)), "expired"),
                 (R.HTTPError("x", response=R.Response(403)), "rejected"),
                 (R.HTTPError("x", response=R.Response(408)), "unreachable"),
                 (R.HTTPError("x", response=R.Response(429)), "unreachable"),
                 (R.HTTPError("x", response=R.Response(503)), "unreachable"),
                 (R.HTTPError("x", response=R.Response(400)), "unknown"),
                 (R.HTTPError("x", response=R.Response(422)), "unknown"),
                 (R.ChunkedEncodingError("broke off"), "unreachable"),
                 (R.ReadTimeout("slow"), "unreachable"),
                 (R.ConnectionError("down"), "unreachable")]
        for err, kind in cases:
            S.download_error = err
            with self.assertRaises(BackendError, msg=repr(err)) as e:
                b.media(ref, 1 << 20)
            self.assertEqual(e.exception.kind, kind, repr(err))
        S.download_error = None
        with self.assertRaises(BackendError) as e:
            b.media(larkagentx.media_ref("image", "500", "101", "img_v3_enc"), 1 << 20)
        self.assertEqual(e.exception.kind, "unsupported", "a picture that is not one: asking again won't help")
        with self.assertRaises(BackendError) as e:
            b.media(larkagentx.media_ref("image", "500", "101", "img_v3_page"), 1 << 20)
        self.assertEqual(e.exception.kind, "unknown", "a page instead of the picture: not this file's fault")
        odd = {"img_v3_nl": (b"\n\n<html>sign in</html>", "application/octet-stream", "unknown"),
               "img_v3_bom": (b"\xef\xbb\xbf{\"code\": 99991663}", "application/octet-stream", "unknown"),
               "img_v3_json": (b"\x00\x01", "application/json; charset=utf-8", "unknown"),
               "img_v3_svg": (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml", "unsupported"),
               "img_v3_xsvg": (b"<?xml version='1.0'?>\n<svg/>", "application/octet-stream", "unsupported"),
               "img_v3_xhtml": (b"<?xml version='1.0'?><!DOCTYPE html><html/>", "application/octet-stream", "unknown"),
               "img_v3_comment": (b"<!-- login --><html/>", "application/octet-stream", "unknown"),
               "img_v3_spaces": (b" " * 256 + b"<html/>", "application/octet-stream", "unknown"),
               "img_v3_bin": (b"[\x00\xff\x10", "application/octet-stream", "unsupported"),
               "img_v3_xml": (b"\x00\x01", "application/problem+xml", "unknown")}
        for key, (body, ctype, kind) in odd.items():
            S.files[host + key + "?chat_id=500"] = (body, ctype)
            with self.assertRaises(BackendError, msg=key) as e:
                b.media(larkagentx.media_ref("image", "500", "101", key), 1 << 20)
            self.assertEqual(e.exception.kind, kind, key)
        self.assertEqual(b.media(ref, 1 << 20)[0], "image/png")


# ---------------------------------------------------------------- the live link


class ListenTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        self.got, self.links = [], []
        self.stop = threading.Event()
        self.error = []

    def start(self, on_recalled=None):
        def run():
            try:
                self.b.listen_with_recall(self.got.append, lambda s, r="": self.links.append(s), self.stop, on_recalled)
            except BaseException as e:
                self.error.append(e)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(self.stop.set)
        return t

    def test_messages_in_order_up_once_acks(self):
        from larkx._fake import frame, text_data

        t = self.start()
        S.frames.put(frame(sid="s1", messages=[frame_msg("201", "500", 20, text_data("第一条")),
                                               frame_msg("202", "500", 21, text_data("我的"), sender=ME)]))
        S.frames.put(frame(sid="s2", cmd=4))  # a heartbeat answer: acked, not a message
        S.frames.put(frame(messages=[frame_msg("203", "500", 22, text_data("第三条")), frame_msg("204", "500", 23, {}, sender="")]))
        wait_until(lambda: len(self.got) == 3, what="three messages")
        self.assertEqual([m.id for m in self.got], ["201", "202", "203"])
        self.assertEqual([m.mine for m in self.got], [False, True, False])
        self.assertEqual(self.links, ["up"])
        self.assertIn(("ack", "s1"), S.ws_sent)
        self.assertIn(("ack", "s2"), S.ws_sent)
        self.assertEqual(S.ws_sent[0], ("heartbeat",), "a heartbeat right after connecting")
        self.assertEqual(S.ws_kwargs[0]["max_size"], larkagentx.WS_MAX)
        self.stop.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.error, [])
        self.assertEqual(self.links, ["up"])
        self.assertNotIn("messages.PutReadMessagesRequest", [c for c, _ in S.api_calls], "receiving marks nothing read")

    def test_pushed_messages_say_where_they_show(self):
        from larkx._fake import frame, text_data

        real = larkagentx.pushed_threads
        larkagentx.pushed_threads = lambda p: json.loads(p.decode("utf-8"))  # the real decoding: test_smoke_larkx
        self.addCleanup(setattr, larkagentx, "pushed_threads", real)
        t = self.start()
        sync = {"thread_type": 2, "send_to_chat": False, "sync_type": 2, "sync_related": "299", "sync_root": "90"}
        thread = dict(root_id="90", parent_id="95", anchor="90", scope="topic")
        S.frames.put(frame(messages=[frame_msg("206", "500", 25, text_data("/agent 也发到群里"), sender=ME, **thread),
                                     frame_msg("207", "500", 26, text_data("只在话题里"), sender=ME, **thread),
                                     frame_msg("208", "500", 27, text_data("主界面"), parent_id="95")],
                           payload=json.dumps({"206": sync, "207": dict(sync, sync_type=0, sync_related="")}).encode()))
        S.frames.put(frame(messages=[frame_msg("209", "500", 28, text_data("读不出标记"), **thread)], payload=b"bad"))
        wait_until(lambda: len(self.got) == 4, what="the messages")
        self.assertEqual([(m.id, m.placement) for m in self.got],
                         [("206", "thread_chat"), ("207", "thread"), ("208", "chat"), ("209", "thread")])
        self.stop.set()
        t.join(5)
        self.assertEqual(self.error, [])

    def test_deleted_pushes_are_recall_notifications_even_without_a_sender(self):
        from larkx import proto
        from larkx._fake import frame, text_data

        class Entity:
            def __init__(self, **data):
                self.data = data

            def __getattr__(self, key):
                return self.data.get(key, 0)

            def HasField(self, key):
                return key in self.data

        class PushMessagesRequest:
            def ParseFromString(self, payload):
                self.messages = {mid: Entity(**fields) for mid, fields in json.loads(payload).items()}

        fake = types.SimpleNamespace(messages=types.SimpleNamespace(PushMessagesRequest=PushMessagesRequest))
        recalled = []
        with patch.object(proto, "lark_all_pb2", fake, create=True), self.assertLogs("openmate.larkx", "INFO") as logs:
            t = self.start(lambda chat, mid: recalled.append((chat, mid)))
            S.frames.put(frame(payload=b'{"201":{"status":2,"chatId":"500","channelId":"501"}}'))
            S.frames.put(frame(payload=b'{"202":{"status":2,"channelId":"500"},"203":{"status":2},'
                                       b'"204":{"status":1},"205":{"status":2,"chatId":"500"}}', messages=[
                frame_msg("202", "", 20, {}, sender=""),
                frame_msg("203", "", 21, text_data("已撤回")),
                frame_msg("204", "500", 22, text_data("正常消息")),
                frame_msg("205", "500", 23, text_data("带发送者的撤回")),
            ]))
            wait_until(lambda: self.got, what="the normal message")
            self.stop.set()
            t.join(5)
        self.assertEqual(recalled, [("500", "201"), ("500", "202"), ("500", "205")])
        self.assertEqual([m.id for m in self.got], ["204"])
        self.assertTrue(any("a pushed message 203 in ? says it was recalled (status DELETED)" in line
                            for line in logs.output))
        self.assertEqual(self.error, [])

    def test_the_live_link_frames_are_counted_once_an_hour(self):
        from larkx._fake import frame, text_data

        for name, fake in (("push_counts", lambda p: json.loads(p.decode("utf-8"))),
                           ("feed_card_count", lambda p: len(json.loads(p.decode("utf-8")))),
                           ("pushed_threads", lambda p: {}), ("pushed_done", lambda p: {})):
            patcher = patch.object(larkagentx, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        now = [100.0]
        self.b._live_tally = larkagentx.Tally("live link frames", clock=lambda: now[0])
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            t = self.start()
            S.frames.put(frame(messages=[frame_msg("301", "500", 30, text_data("一")),
                                         frame_msg("302", "500", 31, text_data("没有发送者"), sender="")],
                               payload=json.dumps({"messages": 2, "feedCards": 1}).encode("utf-8")))
            S.frames.put(frame(sid="s6", cmd=larkagentx.PUSH_FEED_CARDS_CMD, payload=b'{"500": 1, "501": 2}'))
            S.frames.put(frame(sid="s7", cmd=4242))  # a command not read here: counted all the same
            S.frames.put(frame(messages=[frame_msg("303", "500", 32, text_data("二"))], payload=b"not json"))
            wait_until(lambda: len(self.got) == 2, what="the messages")
            quiet = list(logs.output)
            now[0] += larkagentx.TALLY_EVERY
            self.b._live_tally.tick()
            self.stop.set()
            t.join(5)
        self.assertFalse(any("live link frames" in line for line in quiet), "nothing until the hour is over")
        lines = [line for line in logs.output if "live link frames in the last hour" in line]
        self.assertEqual(len(lines), 1, logs.output)
        for part in ("cmd6=2", "cmd%d=1" % larkagentx.PUSH_FEED_CARDS_CMD, "cmd4242=1", "push.messages=2",
                     "push.feedCards=1", "push.no_sender=1", "push.unreadable=1", "feed_cards.cards=2"):
            self.assertIn(part, lines[0])
        self.assertNotIn("没有发送者", lines[0])
        self.assertEqual(self.error, [])

    def test_chats_moved_to_done_reach_the_core(self):
        from larkx._fake import frame, text_data

        heard = []
        self.b.on_chats_done = heard.append
        real = larkagentx.pushed_done
        larkagentx.pushed_done = lambda p: json.loads(p.decode("utf-8"))  # the real decoding: test_smoke_larkx
        self.addCleanup(setattr, larkagentx, "pushed_done", real)
        t = self.start()
        cmd = larkagentx.PUSH_FEED_CARDS_CMD
        S.frames.put(frame(sid="s3", cmd=cmd, payload=json.dumps({"500": 1763000000.5}).encode("utf-8")))
        S.frames.put(frame(sid="s4", cmd=cmd, payload=b"{}"))  # cards back in the inbox: nothing to tell
        S.frames.put(frame(sid="s5", cmd=cmd, payload=b"not json"))  # undecodable: logged, the link goes on
        S.frames.put(frame(messages=[frame_msg("205", "500", 24, text_data("之后的消息"))]))
        wait_until(lambda: len(self.got) == 1, what="the message after them")
        self.assertEqual(heard, [{"500": 1763000000.5}])
        self.assertIn(("ack", "s3"), S.ws_sent)
        self.assertIn(("ack", "s5"), S.ws_sent)
        self.stop.set()
        t.join(5)
        self.assertEqual(self.error, [])

    def test_reaction_pushes_go_to_their_reader(self):
        from larkx._fake import frame

        got = []
        self.b._pushed_reactions = lambda payload, me: got.append(payload)  # the real decoding: test_smoke_larkx
        t = self.start()
        S.frames.put(frame(sid="r1", cmd=larkagentx.PUSH_REACTIONS_CMD, payload=b"reactions"))
        wait_until(lambda: got == [b"reactions"], what="handed on")
        self.assertIn(("ack", "r1"), S.ws_sent)
        self.stop.set()
        t.join(5)

    def test_up_without_frames_after_the_grace(self):
        t = self.start()
        wait_until(lambda: self.links == ["up"], what="up")
        S.frames.put("drop")
        t.join(5)
        self.assertFalse(t.is_alive(), "a dropped connection returns: the core reconnects")
        self.assertEqual(self.error, [])

    def test_closed_before_up_is_not_up(self):
        self.b.up_grace = 5.0
        S.frames.put("close")
        t = self.start()
        t.join(5)
        self.assertEqual((self.links, self.error), ([], []))

    def test_proxy_without_python_socks(self):
        S.ws_connects = [ImportError("python-socks is required to use a SOCKS proxy")]
        self.start().join(5)
        e = self.error[0]
        self.assertEqual(e.kind, "proxy")
        self.assertIn("python-socks", e.message)
        self.assertEqual(self.links, [])
        S.ws_connects = [W.ProxyError("failed to connect to SOCKS proxy")]
        self.error.clear()
        self.start().join(5)
        self.assertEqual(self.error[0].kind, "proxy")

    def test_refused_connection_and_expiry(self):
        S.ws_connects = [W.InvalidStatus(R.Response(403))]
        S.tickets = ["ok", "expired", "expired"]  # build_ws_url, then the checks after the 403
        self.start().join(5)
        self.assertIsInstance(self.error[0], CredentialsExpired)
        S.reset()
        S.ws_connects = [W.InvalidStatus(R.Response(503))]
        self.error.clear()
        self.start().join(5)
        self.assertNotIsInstance(self.error[0], CredentialsExpired)
        self.assertEqual(self.error[0].kind, "unreachable")
        S.ws_connects = [OSError("unreachable"), ]
        self.error.clear()
        self.start().join(5)
        self.assertEqual(self.error[0].kind, "unreachable")

    def test_an_item_that_fails_does_not_stop_the_messages_after_it(self):
        from larkx._fake import frame, text_data

        def broken(*a, **kw):
            raise ValueError("a document notice it cannot read")

        self.b._doc_feed = broken
        self.b._pushed_chats = broken
        self.b._refresh_groups = broken  # the group list failing on every turn: the messages still go on
        with self.assertLogs("openmate", "WARNING") as logs:
            t = self.start()
            S.frames.put(frame(cmd=larkagentx.PUSH_DOC_FEED_CMD, payload=b"\x01"))
            S.frames.put(frame(cmd=larkagentx.PUSH_CHATS_CMD, payload=b"\x02"))
            S.frames.put(frame(messages=[frame_msg("211", "500", 20, text_data("之后的消息"))]))
            wait_until(lambda: [m.id for m in self.got] == ["211"], what="the message after the failed items")
        self.assertEqual(self.b.deliver_failed, 2)
        for kind in ("doc_feed", "chats"):  # which kind of push was lost, each once a minute at most
            self.assertEqual(sum("a pushed %s could not be handed over (ValueError" % kind in line
                                 for line in logs.output), 1, logs.output)
        self.assertEqual(sum("group list could not be kept fresh" in line for line in logs.output), 1)
        self.stop.set()
        t.join(5)
        self.assertEqual(self.error, [])

    def test_a_message_the_core_did_not_take_is_counted_by_its_id(self):
        from larkx._fake import frame, text_data

        def take(m):
            if m.id == "221":
                raise OSError("the store could not write")
            self.got.append(m)

        def run():
            try:
                self.b.listen_with_recall(take, lambda s, r="": self.links.append(s), self.stop, None)
            except BaseException as e:
                self.error.append(e)

        with self.assertLogs("openmate", "WARNING") as logs:
            t = threading.Thread(target=run, daemon=True)
            t.start()
            self.addCleanup(self.stop.set)
            S.frames.put(frame(messages=[frame_msg("221", "500", 20, text_data("没存下")),
                                         frame_msg("222", "500", 21, text_data("下一条"))]))
            wait_until(lambda: [m.id for m in self.got] == ["222"], what="the next message")
        self.assertEqual(self.b.deliver_untaken, 1)
        self.assertTrue(any("pushed message 221 in 500 was not taken (OSError" in line for line in logs.output),
                        logs.output)
        self.stop.set()
        t.join(5)

    def test_the_connection_ends_when_its_deliveries_stopped(self):
        from larkx._fake import frame, text_data

        def gone(*a, **kw):
            raise SystemExit  # ends the thread as nothing it catches can

        t = self.start()
        S.frames.put(frame(messages=[frame_msg("231", "500", 20, text_data("还在"))]))
        wait_until(lambda: self.got, what="the first message")
        with patch.object(self.b, "_deliver_one", side_effect=gone), self.assertLogs("openmate", "WARNING") as logs:
            S.frames.put(frame(messages=[frame_msg("232", "500", 21, text_data("没人交出去"))]))
            t.join(5)
        self.assertFalse(t.is_alive(), "the connection ended")
        self.assertIsInstance(self.error[0], BackendError)
        self.assertNotIsInstance(self.error[0], CredentialsExpired)
        self.assertEqual(self.error[0].kind, "unreachable")
        self.assertEqual(self.error[0].message, larkagentx.DELIVER_DEAD)
        self.assertTrue(any("handing pushed messages over ended" in line for line in logs.output))

    def test_no_ticket(self):
        S.tickets = ["expired", "expired", "expired"]
        self.start().join(5)
        self.assertIsInstance(self.error[0], SignInRefused)

    def test_not_signed_in(self):
        self.b.logout()
        self.start().join(5)
        self.assertIsInstance(self.error[0], CredentialsExpired)
        self.assertNotIsInstance(self.error[0], SignInRefused, "signed out here: final")

    def test_stop_before_connected(self):
        self.stop.set()
        self.start().join(5)
        self.assertEqual((self.links, self.error), ([], []))


# ---------------------------------------------------------------- create and the proxy setting


class CreateTest(Base):
    def test_settings(self):
        for config, word in (({}, "larkx_python"), ({"larkx_python": "/x", "region": "cn"}, "区域"),
                             ({"larkx_python": "/x", "larkx_commit": "abc"}, "40 位"),
                             ({"larkx_python": "/x", "http_proxy": "socks5://127.0.0.1:1080"}, "http://"),
                             ({"larkx_python": "/x", "larkx_commit": "0" * 40}, "版本不对")):
            with self.assertRaises(BackendError, msg=config) as e:
                larkagentx.create(config, self.data)
            self.assertEqual(e.exception.kind, "config")
            self.assertIn(word, e.exception.message)

    def test_a_launch_problem_is_the_status(self):
        old = launch._problem
        launch._problem = "LarkAgentX 的 Python 是 3.8，需要 3.9 或更新"
        self.addCleanup(setattr, launch, "_problem", old)
        with self.assertRaises(BackendError) as e:
            larkagentx.create({"larkx_python": "/x"}, self.data)
        self.assertEqual((e.exception.kind, e.exception.message), ("config", launch._problem))

    def test_made(self):
        b = larkagentx.create({"larkx_python": "/x", "region": "lark", "http_proxy": "http://127.0.0.1:7890"}, self.data)
        self.assertIsInstance(b, larkagentx.LarkXBackend)
        self.assertEqual(b.region.name, "lark")
        self.assertEqual(os.environ["LARKX_HOME"], os.path.join(self.data, "larkx"))
        self.assertEqual(os.environ["LARKX_REGION"], "lark")
        for name in ("http_proxy", "HTTPS_PROXY", "wss_proxy"):
            self.assertEqual(os.environ[name], "http://127.0.0.1:7890")

    def test_proxy_setting(self):
        self.assertEqual(larkagentx.proxy_setting(""), "")
        self.assertEqual(larkagentx.proxy_setting(" https://proxy.example:8443 "), "https://proxy.example:8443")
        for bad in ("socks5://127.0.0.1:1080", "127.0.0.1:7890", "http://", "http://h:port", "ftp://h"):
            with self.assertRaises(BackendError, msg=bad) as e:
                larkagentx.proxy_setting(bad)
            self.assertEqual(e.exception.kind, "config")
        env = {"https_proxy": "socks5://127.0.0.1:1080"}
        larkagentx.use_proxy("http://127.0.0.1:7890", env)
        self.assertEqual(env["https_proxy"], "http://127.0.0.1:7890", "the setting wins over the environment's")

    def test_sniff(self):
        self.assertEqual(larkagentx.sniff_image(b"\xff\xd8\xff\xe0"), "image/jpeg")
        self.assertEqual(larkagentx.sniff_image(b"GIF89a"), "image/gif")
        self.assertEqual(larkagentx.sniff_image(b"RIFF\0\0\0\0WEBPVP8"), "image/webp")
        self.assertEqual(larkagentx.sniff_image(b"\0\0\0\x18ftypheic"), "image/heic")
        self.assertEqual(larkagentx.sniff_image(b"plain"), "")


# ---------------------------------------------------------------- pictures sent, chats' pictures


class _Upload:
    def __init__(self, status=200, content=b"answer"):
        self.status_code, self.content = status, content


class PictureTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        S.chats.update({"500": {"id": "500", "type": 2, "name": "示例项目群"}, "501": {"id": "501", "type": 1},
                        "502": {"id": "502", "type": 2, "chatMode": 2}})
        S.thread_chats.add("502")
        import requests

        self.requests = requests
        self.uploads = []
        self.answer = _Upload()

        def post(url, **kw):
            self.uploads.append(dict(kw, url=url))
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer

        requests.post = post
        self.addCleanup(delattr, requests, "post")
        for name, fake in (("as_image", lambda pkt, token: dict(pkt, image=token)),  # real ones: the smoke test
                           ("as_new_topic", lambda pkt: dict(pkt, new_topic=True)),
                           ("image_token", lambda body: {b"answer": "tok_example"}.get(body, ""))):
            self.addCleanup(setattr, larkagentx, name, getattr(larkagentx, name))
            setattr(larkagentx, name, fake)
        self.png = os.path.join(self.data, "p.png")
        with open(self.png, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    def test_uploaded_as_the_web_client_does_then_sent_where_a_text_would_go(self):
        b = self.b
        self.assertTrue(b.can_send_images and b.image_threads)
        self.assertEqual(b.send_image("500", self.png), "9001")
        up = self.uploads[-1]
        self.assertEqual(up["url"], "https://files.feishu.example/api/image")
        self.assertEqual(list(up["files"]), ["image"])
        self.assertEqual(up["files"]["image"][0], "image")
        self.assertTrue(up["files"]["image"][1].startswith(b"\x89PNG"))
        self.assertEqual(up["files"]["image"][2], "image/png")
        self.assertIs(up["cookies"], b._client.auth.cookies, "the session's own cookies")
        self.assertEqual((up["headers"]["origin"], up["headers"]["x-source"]), ("https://web.feishu.example", "web"))
        self.assertEqual((S.posts[-1]["image"], S.posts[-1]["root"], S.posts[-1]["reply_in_thread"]),
                         ("tok_example", "", False), "a picture into the chat")
        b.send_image("500", self.png, reply_to="90", root="90")
        self.assertEqual((S.posts[-1]["image"], S.posts[-1]["root"], S.posts[-1]["reply_in_thread"]),
                         ("tok_example", "90", True), "into the thread, as a text would")
        b.send_image("502", self.png, reply_to="60", root="60")
        self.assertEqual((S.posts[-1]["root"], S.posts[-1]["reply_in_thread"]), ("60", False), "a topic group's way")
        self.assertNotIn("new_topic", S.posts[-1], "a reply in a topic: no new topic")
        b.send_image("502", self.png)
        self.assertEqual((S.posts[-1]["image"], S.posts[-1]["root"], S.posts[-1].get("new_topic")), ("tok_example", "", True),
                         "a new topic of its own (larkx #1755)")
        b.send_image("500", self.png)
        self.assertNotIn("new_topic", S.posts[-1], "an ordinary group: as before")

    def test_nothing_is_sent_when_the_upload_is_not_taken(self):
        b = self.b
        for answer, words in ((_Upload(500), "HTTP 500"), (_Upload(401), "登录已失效"), (_Upload(200, b"x"), "凭据"),
                              (R.ConnectionError("down"), "连不上")):
            self.answer = answer
            with self.assertRaises(SendRejected) as e:  # surely not sent: the core may try again
                b.send_image("500", self.png)
            self.assertIn(words, e.exception.message)
        self.assertEqual(S.posts, [], "no message without an uploaded picture")
        gif = os.path.join(self.data, "p.gif")
        with open(gif, "wb") as f:
            f.write(b"GIF89a" + b"\x00" * 16)
        n = len(self.uploads)
        for path in (gif, os.path.join(self.data, "missing.png")):
            with self.assertRaises(SendRejected):
                b.send_image("500", path)
        self.assertEqual(len(self.uploads), n, "not uploaded")

    def test_a_groups_picture_and_a_direct_chats_other_persons(self):
        b = self.b
        S.chats["510"] = {"id": "510", "type": 2, "name": "有头像的群", "avatar": {"key": "v3_group_example"}}
        group = b.chat_info("510")
        self.assertEqual(group.avatar, "https://files.feishu.example/static-resource/v1/v3_group_example~?image_size="
                                       "240x240&cut_type=&quality=&format=image&sticker_format=.webp")
        self.assertIsNone(b.chat_info("500").avatar, "a record without the field says nothing")
        S.chats["512"] = {"id": "512", "type": 2, "name": "没有头像的群", "avatar": {}}
        self.assertEqual(b.chat_info("512").avatar, "", "a group without one: asked, it has none")
        b._peers["501"] = "7003"
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {"7003": {
            "id": "7003", "name": "示例同事", "avatar": {"key": "v3_person_example", "origin": {"key": "x"}}}}}
        self.assertIn("/v3_person_example~?", b.chat_info("501").avatar, "the other person's, when the chat has none")
        asked = len(S.api_calls)
        b._chats.clear()
        b.chat_info("501")
        self.assertEqual(len(S.api_calls), asked, "a person's picture is kept a while")

    def test_another_accounts_sign_in_during_the_upload_sends_nothing(self):
        b = self.b
        answer = self.answer

        def switched(url, **kw):
            b._client = types.SimpleNamespace(auth=b._client.auth)  # another session took over meanwhile
            return answer

        self.requests.post = switched
        with self.assertRaises(SendRejected) as e:
            b.send_image("500", self.png)
        self.assertIn("换了", e.exception.message)
        self.assertEqual(S.posts, [], "the picture is not posted by the session after")

    def test_into_the_thread_and_also_the_chat_as_its_text(self):
        b = self.b
        real = larkagentx.also_to_chat
        larkagentx.also_to_chat = lambda pkt, parent, mark: dict(pkt, parent=parent, mark=mark)  # real: smoke test
        self.addCleanup(setattr, larkagentx, "also_to_chat", real)
        b.send_image("500", self.png, reply_to="97", root="90", to_chat=True)
        self.assertEqual((S.posts[-1]["image"], S.posts[-1]["root"], S.posts[-1]["parent"], S.posts[-1]["mark"]),
                         ("tok_example", "90", "97", "sync"))

    def test_a_list_row_asks_nothing_and_does_not_unsay_a_known_picture(self):
        b = self.b
        b._peers["501"] = "7003"
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {"7003": {"id": "7003", "avatar": {"key": "v3_p"}}}}
        asked = len(S.api_calls)
        row = {"id": "501", "type": 1, "name": "示例同事"}  # (named: the name's own lookup is not this test's)
        self.assertIsNone(b._chat_of("501", row).avatar, "a list's row: not known, not asked")
        self.assertEqual(S.api_calls[asked:], [], "asked: %r" % (S.api_calls[asked:],))
        self.assertIn("/v3_p~?", b.chat_info("501").avatar)
        self.assertIn("/v3_p~?", b._chat_of("501", row).avatar, "known now: taken")
        b._person_avatars.clear()
        from openmate_core.backend import Chat
        b._chats["501"] = (time.monotonic() + 600, Chat(id="501", kind="dm", name="示例同事", peer_id="7003"))
        self.assertIn("/v3_p~?", b.chat_info("501").avatar, "a chat kept from a list's row: its picture asked for now")
        S.chats["513"] = {"id": "513", "type": 2, "name": "群", "avatar": {"key": "v3_new"}}
        b._chats["513"] = (time.monotonic() + 600, Chat(id="513", kind="group", name="群"))  # a list's row, no picture
        self.assertIsNone(b.chat_info("513").avatar)
        self.assertIn("/v3_new~?", b.chat_picture("513").avatar, "the core's ask for a picture reads the chat now")

    def test_after_a_restart_a_direct_chats_picture_is_its_other_persons_as_the_core_knows_them(self):
        b = self.b
        S.chats["501"] = {"id": "501", "type": 1, "name": "示例同事"}  # (named: the name's own lookup is not this test's)
        b._peers.clear()  # a restart: nobody of the direct chats is known until they write again
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {"7003": {"id": "7003", "avatar": {"key": "v3_p"}}}}
        self.assertIsNone(b.chat_picture("501").avatar, "not known here, not told: no picture (asked again later)")
        self.assertIn("/v3_p~?", b.chat_picture("501", "7003").avatar, "the other person the store knows")
        self.assertIsNone(b._chats["501"][1].avatar, "on a copy: the chat kept for the session is as the service said")
        me = b._me.id
        S.api_answers["chatters.PullChattersByIdsRequest"] = {"chatters": {me: {"id": me, "avatar": {"key": "v3_me"}}}}
        self.assertIsNone(b.chat_picture("501", me).avatar, "the account itself (a store of another account): not taken")
        S.chats["514"] = {"id": "514", "type": 2, "name": "没说头像的群"}
        asked = len(S.api_calls)
        self.assertIsNone(b.chat_picture("514", "7003").avatar, "a group: never a person's picture")
        self.assertFalse([c for c in S.api_calls[asked:] if "Chatters" in str(c)], "asked: %r" % (S.api_calls[asked:],))
        read = b._chat_read

        def switched(*a, **kw):
            out = read(*a, **kw)
            b._me = larkagentx.Account("someone-else", "别人")  # another account signed in meanwhile
            return out

        b._chat_read = switched
        b._person_avatars.clear()
        asked = len(S.api_calls)
        self.assertIsNone(b.chat_picture("501", "7003").avatar)
        self.assertFalse([c for c in S.api_calls[asked:] if "Chatters" in str(c)], "asked in the other's name")
        first = larkagentx.Account(me, "我")
        self.assertIsNone(b._person_avatar("7003", of=first), "the client at hand is the other account's: not asked")
        self.assertFalse([c for c in S.api_calls[asked:] if "Chatters" in str(c)])

    def test_a_picture_not_known_says_none_and_a_key_that_is_no_key_is_not_put_in_an_address(self):
        b = self.b
        b._peers["501"] = "7003"
        S.api_answers["chatters.PullChattersByIdsRequest"] = R.ConnectionError("down")
        self.assertIsNone(b.chat_info("501").avatar, "the service could not be asked: not known (asked again later)")
        S.chats["511"] = {"id": "511", "type": 2, "name": "怪 key", "avatar": {"key": "../x?y"}}
        self.assertEqual(b.chat_info("511").avatar, "")
        self.assertEqual(larkagentx.avatar_address("http://files.example", "v3_x"), "", "https only")


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- bots' cards and threads (2026-12-02)


def _pb_field(no, v):
    """One length-delimited protobuf field (the shape of a newer card's universalCardEntity)."""
    v = v.encode("utf-8") if isinstance(v, str) else v
    n, size = len(v), bytearray()
    while True:
        size.append((n & 0x7F) | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            break
    return bytes([no << 3 | 2]) + bytes(size) + v


def newer_card(title, *markdown, buttons=("压缩", "关闭会话")):
    """content_data of a JSON 2.0 card as a bot sends it: the header older clients get, their stand-in rich text, and
    the content in universalCardEntity (base64, as LarkAgentX hands bytes over in a dict)."""
    import base64 as _b64
    from larkx._fake import text_data

    body = {"schema": "2.0", "config": {"summary": {"content": "摘要不算正文"}},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
            "body": {"elements": [{"tag": "markdown", "content": md} for md in markdown]
                     + [{"tag": "button", "text": {"tag": "plain_text", "content": b}, "behaviors": [
                         {"type": "callback", "value": {"k": "v"}}]} for b in buttons]}}
    entity = (_pb_field(1, "plain_text") + _pb_field(2, "#FFFFFF") + _pb_field(3, title)
              + _pb_field(4, json.dumps(body, ensure_ascii=False)))
    data = text_data("[图片]", "Upgrade to the latest app version to view the content")
    return {"cardHeader": {"title": title}, "richtext": data["richText"], "cardDesc": "",
            "universalCardEntity": _b64.b64encode(entity).decode()}


class BotCardTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    m = MappingTest.m

    def test_a_newer_card_reads_its_entity_not_the_upgrade_stand_in(self):
        token_link = "https://applink.feishu.cn/client/web_url/open?mode=sidebar&url=http%3A%2F%2Fh%2Fs%3FviewToken%3DSECRET"
        data = newer_card("🖥️ 示例助手 · 等待输入", "ctx 4% · **示例模型**\n[🖥️ 打开 Web 终端](" + token_link + ") 第二段")
        card = self.m(msg_type=14, content_data=data)
        self.assertEqual(card.text, "🖥️ 示例助手 · 等待输入\nctx 4% · 示例模型\n"
                                    "🖥️ 打开 Web 终端 https://applink.feishu.cn/client/web_url/open 第二段",
                         "a link: its words and its address, without its parameters")
        for noise in ("Upgrade", "[图片]", "SECRET", "viewToken", "mode=sidebar", "压缩", "关闭会话", "摘要不算正文", "**"):
            self.assertNotIn(noise, card.text)
        self.assertFalse(card.at_me)

    def test_a_card_that_ats_me_is_at_me_and_shows_my_name(self):
        S.user_id = ME
        data = newer_card("示例答复", "我可以协助你处理测试和排查。\n---\n示例模型 · 发送给：<at id=%s></at>" % ME)
        card = self.m(msg_type=14, content_data=data, at_me=False)  # a history read: no push said it
        self.assertTrue(card.at_me, "the @ in the card's own content")
        self.assertIn(ME, card.mention_ids)
        self.assertTrue(card.text.endswith("发送给：@" + self.b._me.name), card.text)
        other = self.m(msg_type=14, content_data=newer_card("示例答复", "发送给：<at id=ou_example_open></at>"))
        self.assertFalse(other.at_me, "an open-platform id is not the account")
        self.assertEqual(other.mention_ids, [], "only the web ids (digits) are kept")
        self.assertTrue(other.text.endswith("发送给："), "an @ of one not known by name is left out")

    def test_the_entity_s_at_list_makes_a_card_at_me(self):
        card = self.m(msg_type=14, content_data=newer_card("示例", "测试完成"),
                      _placement={"at_users": [ME, "7009"], "thread_type": 2, "thread_known": True})
        self.assertTrue(card.at_me)
        self.assertEqual(card.mention_ids, sorted([ME, "7009"]))

    def test_a_bare_address_keeps_its_path_not_its_parameters(self):
        card = self.m(msg_type=14, content_data=newer_card(
            "示例发布", "发布单：https://example.com/delivery/42?viewToken=SECRET&lc=cn 已创建",
            "[链接](https://example.com/a?t=SECRET2)"))
        self.assertEqual(card.text, "示例发布\n发布单：https://example.com/delivery/42 已创建\n链接 https://example.com/a")
        linked = self.m(msg_type=14, content_data={"actionUrl": "https://example.com/card?viewToken=SECRET3"})
        self.assertEqual(linked.text, "[卡片] https://example.com/card")
        for line, words in (("报告（https://example.com/r?token=yy）已生成", "报告（https://example.com/r）已生成"),
                            ("订单https://o.example.com/x?id=1已发货", "订单https://o.example.com/x已发货"),
                            ("见 https://example.com/a?b=1。", "见 https://example.com/a。"),
                            ("文档 https://example.com/中文/1?token=secret 已发", "文档 https://example.com/中文/1 已发"),
                            ("订单https://example.com/x?id=1\U00020bb7已发货", "订单https://example.com/x\U00020bb7已发货")):
            self.assertEqual(larkagentx.card_words(line), words, "the parameters end where the Chinese begins")

    def test_a_shared_event_s_link_shows_its_words_only(self):
        event = {"summary": "示例周会", "description": "[视频会议](https://vc.example.com/j/123?token=abc) 点这里",
                 "startTime": "1763620200", "endTime": "1763623800"}
        shared = self.m(msg_type=16, content="[分享日程] 参与人数=2", content_data={"attendeesCount": 2,
                                                                               "calendarEvent": event})
        self.assertIn("视频会议 点这里", shared.text)
        self.assertNotIn("token", shared.text)

    def test_a_stand_in_in_the_description_is_no_text_either(self):
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "🔑 使用授权"},
                                                  "cardDesc": "Upgrade to the latest app version to view the content"})
        self.assertEqual(card.text, "🔑 使用授权")
        nothing = self.m(msg_type=14, content_data={"cardDesc": "请升级至最新版本客户端，以查看内容"})
        self.assertEqual(nothing.text, "[卡片]（内容请在飞书里查看）")

    def test_an_older_card_reads_as_before(self):
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "审批"}, "cardDesc": "待处理"})
        self.assertEqual(card.text, "审批\n待处理")


def _entity(mid, chat="500", root="90", sender="7050", content=None, **kw):
    """A message entity as LarkClient.api / MessageToDict give it (content: the fake's JSON of its content_data)."""
    import base64 as _b64

    raw = json.dumps(content if content is not None else newer_card("示例机器人回复", "第一步做完了"),
                     default=lambda b: b.decode("latin-1")).encode()  # (the fake's rich text holds bytes)
    e = {"id": mid, "type": 14, "fromId": sender, "chatId": chat, "chatType": "GROUP", "rootId": root,
         "threadId": root, "parentId": root, "position": 0, "createTime": str(1763000100 + int(mid) % 50),
         "content": _b64.b64encode(raw).decode(), "status": "NORMAL", "threadMessageType": "THREAD_REPLY_MESSAGE"}
    e.update(kw)
    return e


class ThreadPushTest(Base):
    start = ListenTest.start

    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        self.got, self.links = [], []
        self.stop = threading.Event()
        self.error = []
        for name in ("topic_push_entities", "thread_notice", "pushed_threads"):
            self.addCleanup(setattr, larkagentx, name, getattr(larkagentx, name))
        larkagentx.topic_push_entities = lambda p: tuple(json.loads(p.decode("utf-8")))
        larkagentx.thread_notice = lambda p: json.loads(p.decode("utf-8"))
        larkagentx.pushed_threads = lambda p: {}
        self.addCleanup(setattr, larkagentx, "THREAD_FETCH_WAIT", larkagentx.THREAD_FETCH_WAIT)
        larkagentx.THREAD_FETCH_WAIT = 0.05

    def test_a_thread_push_brings_a_bot_s_reply_in_a_thread(self):
        from larkx._fake import frame

        t = self.start()
        payload = json.dumps([{"k1": _entity("301"), "k2": _entity("302", status="DELETED")}, {"301": True}]).encode()
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            S.frames.put(frame(cmd=larkagentx.PUSH_TOPIC_CMD, payload=payload))
            wait_until(lambda: self.got, what="the thread's message")
        m = self.got[0]
        self.assertEqual((m.id, m.chat_id, m.type, m.root_id, m.placement, m.at_me),
                         ("301", "500", "CARD", "90", "thread", True))
        self.assertEqual(m.text, "示例机器人回复\n第一步做完了")
        self.assertIn("a thread push brought 1 message(s): 301", "\n".join(logs.output))
        self.assertEqual(len(self.got), 1, "a recalled one is no message")
        self.stop.set()
        t.join(5)
        self.assertEqual(self.error, [])

    def test_a_thread_notice_reads_the_newest_message_no_push_brought(self):
        from larkx._fake import frame, text_data

        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {"303": _entity("303", at_users=None, content={
            "cardHeader": {"title": "示例答复"}, "jsonCard": json.dumps(ANSWER)})}}
        t = self.start()
        S.frames.put(frame(messages=[frame_msg("304", "500", 30, text_data("已经推过的"))]))
        wait_until(lambda: self.got, what="the pushed message")
        S.frames.put(frame(cmd=larkagentx.PUSH_THREAD_UPDATED_CMD, payload=b'{"threadId": "90", "lastMessageId": "304"}'))
        S.frames.put(frame(cmd=larkagentx.PUSH_THREAD_UPDATED_CMD, payload=b'{"threadId": "90", "lastMessageId": "303"}'))
        wait_until(lambda: len(self.got) == 2, what="the message read by its id")
        self.assertEqual([m.id for m in self.got], ["304", "303"])
        self.assertEqual((self.got[1].root_id, self.got[1].placement, self.got[1].type), ("90", "thread", "CARD"))
        asked = [c for c in S.api_calls if c[0] == "messages.PullMessagesByIdsRequest"]
        self.assertEqual(asked, [("messages.PullMessagesByIdsRequest", {"messageIds": ["303"]})],
                         "a message a push brought is never asked for")
        S.frames.put(frame(cmd=larkagentx.PUSH_THREAD_UPDATED_CMD, payload=b'{"threadId": "90", "lastMessageId": "303"}'))
        time.sleep(0.3)
        self.assertEqual(len(self.got), 2, "once taken, a notice of it asks nothing again")
        self.stop.set()
        t.join(5)
        self.assertEqual(self.error, [])


class ThreadHistoryTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {"90": {
            "id": "90", "chatId": "500", "threadId": "90", "type": 4, "status": 1}}}

    def test_a_thread_s_replies_are_read_back(self):
        q = "@" + ME
        S.api_answers["thread.PullThreadsByIDsRequest"] = {
            "threads": {"90": {"id": "90", "lastMessagePosition": 1, "replyCount": 2}},
            "threadMessages": {"90": {"lastMessages": [_entity("311", atUserIdList=[int(ME)])]}}}
        S.api_answers["thread.PullThreadMessagesByPositionsRequest"] = {"messages": {
            "0": _entity("310", content=newer_card("示例机器人", "收到，开始测试")),
            "1": _entity("311", atUserIdList=[int(ME)]),
            "2": _entity("399", root="88", threadId="88"),  # another thread's: left out
            "3": _entity("312", status=2)}}  # recalled
        got = self.b.thread_history("500", "90")
        self.assertEqual([m.id for m in got], ["310", "311"])
        self.assertEqual([(m.root_id, m.placement, m.type) for m in got], [("90", "thread", "CARD")] * 2)
        self.assertEqual(got[0].text, "示例机器人\n收到，开始测试")
        self.assertEqual([m.at_me for m in got], [False, True], "the entity's @ list says it @s the account")
        self.assertIn(("thread.PullThreadMessagesByPositionsRequest", {"threadId": "90", "positions": [0, 1]}),
                      S.api_calls)
        self.assertTrue(q)

    def test_thread_history_preserves_missing_chat_positions(self):
        self.b._last_pos["500"] = 900
        S.api_answers["thread.PullThreadsByIDsRequest"] = {
            "threadMessages": {"90": {"lastMessages": [_entity("311"), _entity("312", position=70)]}}}
        got = self.b.thread_history("500", "90")
        self.assertEqual([(m.id, m.position) for m in got], [("311", 0), ("312", 70)])
        self.assertEqual(self.b._last_pos["500"], 900)

    def test_a_root_of_another_chat_or_none_reads_nothing(self):
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {}}
        self.assertEqual(self.b.thread_history("500", "90"), [])
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {"90": {"id": "90", "chatId": "501"}}}
        self.assertEqual(self.b.thread_history("500", "90"), [])
        S.api_answers["messages.PullMessagesByIdsRequest"] = OSError("offline")
        with self.assertRaises(BackendError):
            self.b.thread_history("500", "90")


# ---------------------------------------------------------------- cards in Feishu's own format, kept apart (2026-12-03)


def _run(text, tag="plain_text", **prop):
    return {"id": "r", "property": dict({"content": text, "textAlign": "left"}, **prop), "tag": tag}


def inner_card(title, *blocks, header=True):
    """A card in Feishu's own format (as CardContent.jsonCard and a universal card carry it): blocks of runs."""
    card = {"body": {"id": "_1", "property": {"elements": list(blocks)}, "tag": "body"},
            "config": {"widthMode": "fill"}, "schema": "2.0", "source": "json"}
    if header:
        card["header"] = {"id": "h", "property": {"template": "grey", "title": _run(title)}, "tag": "card_header"}
    return card


def _md(*runs):
    return {"id": "m", "property": {"elements": list(runs), "markdownElements": [], "originTag": "markdown"},
            "tag": "markdown"}


ANSWER = inner_card(
    "示例答复",
    _md(_run("我可以协助你处理 "), _run("测试全链路", textStyle={"attributes": ["bold"]}), _run("，核心能力包括："),
        {"id": "b", "property": {}, "tag": "br"}, _run("1. 日志排查")),
    {"id": "l", "property": {"items": [
        {"elements": [_run("按 "), _run("request_id", tag="code_span"), _run(" 查日志")], "level": 0, "type": "ul"},
        {"elements": [_run("压测")], "level": 1, "type": "ul"}]}, "tag": "list"},
    {"id": "c", "property": {"contents": [{"contents": [{"content": "示例命令 --resume 1", "contentType": "text"}]}],
                             "language": "plain_text"}, "tag": "code_block"},
    {"id": "f", "fallback": _md(_run("```plain_text\n示例命令 &#45;&#45;resume 1\n```")),
     "property": {"elements": [_run("给旧客户端的副本不算")]}, "tag": "markdown_v1"},
    {"id": "a", "property": {"actions": [{"id": "btn", "property": {"text": _run("▶️ 恢复会话")}, "tag": "button"}]},
     "tag": "action"},
    {"id": "hr", "property": {}, "tag": "hr"},
    _md(_run("示例模型 ·⁣⁣ 等待 3.9 秒 · 发送给："), {"id": "at", "property": {"userID": "ou_example_key"}, "tag": "at"}))
ANSWER_TEXT = ("示例答复\n我可以协助你处理 测试全链路，核心能力包括：\n1. 日志排查\n- 按 request_id 查日志\n- 压测\n"
               "示例命令 --resume 1\n给旧客户端的副本不算\n——\n示例模型 · 等待 3.9 秒 · 发送给：@示例用户")


class InnerCardTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    m = MappingTest.m

    def test_feishu_s_own_format_reads_block_by_block_with_its_at(self):
        at = {"at_users": {"ou_example_key": {"id": ME, "name": "示例用户"}}}
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}, "jsonCard": json.dumps(ANSWER)},
                      _placement={"card": at})
        self.assertEqual(card.text, ANSWER_TEXT, "runs make a line; a button, a fallback copy and its language are no words")
        self.assertTrue(card.at_me, "the attachment names the @ of the account by its id")
        self.assertEqual(card.mention_ids, [ME])
        unknown = self.m(msg_type=14, content_data={"jsonCard": json.dumps(ANSWER)})
        self.assertTrue(unknown.text.endswith("发送给："), "an @ nobody names is left out")
        self.assertFalse(unknown.at_me)

    def test_a_body_holding_its_elements_itself(self):
        card = {"body": {"elements": [_md(_run("进程已终止。"), {"id": "b", "property": {}, "tag": "br"}, _run("下一行"))]},
                "header": {"id": "h", "property": {"title": _run("🛑 会话已关闭")}, "tag": "card_header"}}
        got = self.m(msg_type=14, content_data={"cardHeader": {"title": "🛑 会话已关闭"}, "jsonCard": json.dumps(card)})
        self.assertEqual(got.text, "🛑 会话已关闭\n进程已终止。\n下一行")

    def test_a_card_kept_apart_is_asked_for_by_its_message_id(self):
        S.api_answers["entities.BatchPullUniversalCardsByBizRequest"] = {"bizResults": {"101": {"errCode": 0, "card": {
            "bizId": "101", "content": {"card": json.dumps(ANSWER), "attachment": {"atUsers": {
                "ou_example_key": {"userId": ME, "content": "示例用户"}}}}}}}}
        data = {"cardHeader": {"title": "示例答复"}, "actionUrl": "https://internal-api.feishu.cn/lark/card/api/actionv2"}
        card = self.m(msg_type=14, content_data=data, _placement={"card": {"host": "host_example"}})
        self.assertEqual(card.text, "示例答复", "read alone it has only its header")
        self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(card.text, ANSWER_TEXT)
        self.assertTrue(card.at_me)
        asked = [c for c in S.api_calls if c[0] == "entities.BatchPullUniversalCardsByBizRequest"]
        self.assertEqual(asked, [("entities.BatchPullUniversalCardsByBizRequest",
                                  {"bizId": [{"bizId": "101", "hostCardId": "host_example"}], "bizType": 1})])
        self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(len([c for c in S.api_calls if c[0] == "entities.BatchPullUniversalCardsByBizRequest"]), 1,
                         "asked once")

    def test_a_card_that_still_says_nothing_is_noted_without_its_content(self):
        S.api_answers["entities.BatchPullUniversalCardsByBizRequest"] = {"bizResults": {"101": {"errCode": 403}}}
        card = self.m(msg_type=14, content_data={"actionUrl": "https://internal-api.feishu.cn/lark/card/api/actionv2",
                                                 "cardDesc": "Upgrade to the latest app version to view the content"})
        self.assertEqual(card.text, "[卡片]（内容请在飞书里查看）", "a button's endpoint is no link to show")
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(card.text, "[卡片]（内容请在飞书里查看）")
        self.assertIn("card 101 still has no words (fields actionUrl,cardDesc; read with -; full card -; asked: error 403)",
                      "\n".join(logs.output))

    def test_a_pushed_card_kept_apart_is_whole_when_the_core_gets_it(self):
        from larkx._fake import frame

        S.api_answers["entities.BatchPullUniversalCardsByBizRequest"] = {"bizResults": {"205": {"card": {
            "bizId": "205", "content": {"card": json.dumps(ANSWER), "attachment": {"atUsers": {
                "ou_example_key": {"userId": ME, "content": "示例用户"}}}}}}}}
        got, stop, errors = [], threading.Event(), []
        self.addCleanup(stop.set)
        t = threading.Thread(target=lambda: self.b.listen_with_recall(got.append, lambda *a: None, stop, None),
                             daemon=True)
        t.start()
        S.frames.put(frame(messages=[frame_msg("205", "500", 25, {"cardHeader": {"title": "示例答复"}}, msg_type=14)]))
        wait_until(lambda: got, what="the card")
        self.assertEqual((got[0].text, got[0].at_me), (ANSWER_TEXT, True))
        stop.set()
        t.join(5)

    def test_history_asks_for_its_cards_kept_apart_at_once(self):
        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群", "lastMessagePosition": 3}
        S.history["500"] = {p: frame_msg(str(300 + p), "500", p, {"cardHeader": {"title": "第%d张" % p}}, msg_type=14)
                            for p in (1, 2)}
        S.api_answers["entities.BatchPullUniversalCardsByBizRequest"] = {"bizResults": {
            "301": {"card": {"content": {"card": json.dumps(inner_card("第1张", _md(_run("第一张的正文"))))}}}}}
        got = self.b.history("500")
        self.assertEqual([m.text for m in got], ["第1张\n第一张的正文", "第2张"])
        asked = [c[1] for c in S.api_calls if c[0] == "entities.BatchPullUniversalCardsByBizRequest"]
        self.assertEqual(asked, [{"bizId": [{"bizId": "301"}, {"bizId": "302"}], "bizType": 1}], "one ask a page")

    def test_entities_and_invisible_marks_are_not_words(self):
        self.assertEqual(larkagentx.card_words("示例 &#45;&#45;resume ·⁣⁣ 完成 &amp; 好"),
                         "示例 --resume · 完成 & 好")


class InnerCardReviewTest(Base):
    """What the first review of the cards kept apart found."""

    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    m = MappingTest.m

    def test_a_failed_ask_is_tried_again_at_the_next_read(self):
        name = "entities.BatchPullUniversalCardsByBizRequest"
        S.api_answers[name] = OSError("offline")
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
        self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(card.text, "示例答复")
        S.api_answers[name] = {"bizResults": {"101": {"card": {"content": {"card": json.dumps(ANSWER)}}}}}
        self.b._fill_cards(self.b._client, [card], ME)
        self.assertTrue(card.text.startswith("示例答复\n我可以协助你处理"), card.text)
        self.assertEqual(len([c for c in S.api_calls if c[0] == name]), 2)

    def test_a_card_in_the_format_bots_write_says_its_at_too(self):
        raw = {"schema": "2.0", "header": {"title": {"tag": "plain_text", "content": "示例"}},
               "body": {"elements": [{"tag": "markdown", "content": "<at id=%s></at> 请处理" % ME}]}}
        S.api_answers["entities.BatchPullUniversalCardsByBizRequest"] = {"bizResults": {"101": {"card": {"content": {
            "card": json.dumps(raw)}}}}}
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例"}})
        self.b._fill_cards(self.b._client, [card], ME)
        self.assertTrue(card.at_me)
        self.assertEqual(card.mention_ids, [ME])

    def test_a_button_with_a_property_does_not_make_a_bot_s_card_feishu_s_own(self):
        raw = {"schema": "2.0", "header": {"title": {"tag": "plain_text", "content": "标题"}},
               "body": {"elements": [{"tag": "markdown", "content": "需要处理的正文"},
                                     {"tag": "button", "property": {"text": {"tag": "plain_text", "content": "按钮"}},
                                      "text": {"tag": "plain_text", "content": "按钮"}}]}}
        self.assertFalse(larkagentx.is_inner_card(raw))
        card = self.m(msg_type=14, content_data={"jsonCard": json.dumps(raw)})
        self.assertEqual(card.text, "标题\n需要处理的正文")

    def test_a_card_edited_as_it_goes_is_asked_for_once_a_minute_as_it_is_pushed(self):
        name = "entities.BatchPullUniversalCardsByBizRequest"
        S.api_answers[name] = {"bizResults": {}}
        for _ in range(3):
            card = self.m(msg_type=14, content_data={"cardHeader": {"title": "🖥️ 示例 · 工作中"}})
            self.b._fill_cards(self.b._client, [card], ME, pushed=True)
        self.assertEqual(len([c for c in S.api_calls if c[0] == name]), 1)
        self.b._fill_cards(self.b._client, [card], ME)  # a read (history, a thread) asks as before
        self.assertEqual(len([c for c in S.api_calls if c[0] == name]), 2)

    def test_at_most_a_few_ats_are_kept(self):
        many = inner_card("示例", _md(*[{"id": "a%d" % i, "tag": "at", "property": {"userID": str(7100 + i)}}
                                       for i in range(60)]))
        card = self.m(msg_type=14, content_data={"jsonCard": json.dumps(many)})
        self.assertEqual(len(card.mention_ids), larkagentx.MENTIONS_MOST)
        bots = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": " ".join(
            "<at id=%d></at>" % (7100 + i) for i in range(30)) + " <at id=all></at>"}]}}
        lines, ats = larkagentx.card_json_lines(bots)
        self.assertIn("all", ats, "an @all keeps its place whatever came before it")
        self.assertEqual(len(ats - {"all"}), larkagentx.MENTIONS_MOST)
        self.assertTrue(self.m(msg_type=14, content_data={"jsonCard": json.dumps(bots)}).at_all)
        apart = {"schema": "2.0", "body": {"elements": [
            {"tag": "markdown", "content": " ".join("<at id=%d></at>" % (7100 + i) for i in range(21))},
            {"tag": "markdown", "content": "<at id=all></at>"}]}}
        self.assertIn("all", larkagentx.card_json_lines(apart)[1], "an @all in a block of its own after many @s")
        started = time.monotonic()
        larkagentx.card_mentions({"jsonCard": json.dumps({"body": {"elements": [
            {"tag": "markdown", "content": "<at " * 20000}]}})})
        larkagentx.card_words("<at id=1>" * 20000)
        self.assertLess(time.monotonic() - started, 1.0, "unclosed tags take no time")
        self.assertEqual(len(larkagentx.card_mentions({"jsonCard": json.dumps(apart)}) - {"all"}), larkagentx.MENTIONS_MOST)


def universal_bytes(card, at_key="", at_id="", at_name=""):
    """A universal card entity as Feishu sends it inline (3 content: 1 card, 3 attachment: 3 atUsers entries)."""
    attach = b""
    if at_key:
        attach = _pb_field(3, _pb_field(3, _pb_field(1, at_key) + _pb_field(2, _pb_field(1, at_id) + _pb_field(2, at_name))))
    return _pb_field(1, "card_example") + _pb_field(3, _pb_field(1, json.dumps(card, ensure_ascii=False)) + attach)


class CardOrderTest(Base):
    """2026-12-03: a card with its universal entity inline read from its pack's flat words (a button among them)."""

    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    m = MappingTest.m

    def test_the_card_itself_before_its_words_for_search(self):
        import base64 as _b64

        ent = universal_bytes(ANSWER, "ou_example_key", ME, "示例用户")
        data = {"cardHeader": {"title": "示例答复"}, "universalCardEntity": _b64.b64encode(ent).decode()}
        pack = {"pack_text": ["示例答复", "▶️ 恢复会话", "终端执行：plain_text"]}
        card = self.m(msg_type=14, content_data=data, _placement={"card": pack})
        self.assertEqual(card.text, ANSWER_TEXT, "block by block, not the flat words with a button's")
        self.assertTrue(card.at_me, "the entity's attachment says whom it @s")
        only = self.m(msg_id="102", msg_type=14, content_data={"cardHeader": {"title": "示例答复"}}, _placement={"card": pack})
        self.assertEqual(only.text, "示例答复\n▶️ 恢复会话\n终端执行：plain_text", "the flat words when nothing says more")

    def test_an_entity_is_read_by_hand_when_the_classes_cannot(self):
        parts = larkagentx.universal_by_hand(universal_bytes(ANSWER, "ou_example_key", ME, "@示例用户"))
        self.assertEqual(json.loads(parts["card"]), ANSWER)
        self.assertEqual(parts["at_users"], {"ou_example_key": {"id": ME, "name": "示例用户"}})
        self.assertEqual(larkagentx.universal_by_hand(b"\x1a\x03abc"), {}, "no card in it: nothing")

    def test_an_answer_keyed_otherwise_is_still_its_card(self):
        name = "entities.BatchPullUniversalCardsByBizRequest"
        for answer in ({"bizResults": {"host_example": {"card": {"content": {"card": json.dumps(ANSWER)}}}}},
                       {"bizResults": {"0": {"card": {"hostCardId": "host_example", "content": {"card": json.dumps(ANSWER)}}}}},
                       {"staticCardsResult": {"x": {"card": {"content": {"card": json.dumps(ANSWER)}}}}}):
            S.api_answers[name] = answer
            card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}},
                          _placement={"card": {"host": "host_example"}})
            self.b._fill_cards(self.b._client, [card], ME)
            self.assertTrue(card.text.startswith("示例答复\n我可以协助你处理"), (answer, card.text))

    def test_a_card_kept_per_language_and_the_other_at_list(self):
        extras = {"i18n_json": {"en_us": json.dumps(inner_card("Example", _md(_run("English words")))),
                                "zh_cn": json.dumps(ANSWER)},
                  "at_users": {"ou_example_key": {"id": ME, "name": "示例用户"}}}
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}}, _placement={"card": extras})
        self.assertEqual(card.text, ANSWER_TEXT, "the Chinese one first")
        self.assertTrue(card.at_me)

    def test_asking_is_off_for_a_while_once_the_service_refused_it_three_times(self):
        name = "entities.BatchPullUniversalCardsByBizRequest"
        response = types.SimpleNamespace(status_code=400)
        refusal = R.HTTPError("400 Client Error")
        refusal.response = response
        S.api_answers[name] = refusal
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            for i in range(5):
                card = self.m(msg_id=str(500 + i), msg_type=14, content_data={"cardHeader": {"title": "示例答复"}},
                              _placement={"card": {"fields": ["cardHeader:9", "universalHostCardId:12"]}})
                self.b._fill_cards(self.b._client, [card], ME)
        out = "\\n".join(logs.output)
        self.assertEqual(len([c for c in S.api_calls if c[0] == name]), 6, "each once more as a newer client, then not asked")
        self.assertIn("cards 500 could not be asked for (HTTPError 400)", out)
        self.assertIn("asking for cards by their message id is off for 6 hours (HTTP 400 three times)", out)
        self.assertIn("card 500 still has no words (fields cardHeader; read with -; full card cardHeader:9,"
                      "universalHostCardId:12; asked: the ask failed)", out)
        self.assertIn("card 504 still has no words", out)
        self.assertIn("asked: not asked (asking is off)", out)

    def test_a_refused_ask_goes_once_more_as_a_newer_client_and_that_ask_only(self):
        name = larkagentx.CARDS_ASK
        refusal = R.HTTPError("400 Client Error")
        refusal.response = types.SimpleNamespace(status_code=400)
        seen = []
        real = self.b._client.api

        def api(kind, data=None, raw=None):
            seen.append((kind, dict(getattr(larkagentx._extra_headers, "value", None) or {})))
            if kind == name and not seen[-1][1]:
                raise refusal
            if kind == name:
                return {"bizResults": {"101": {"card": {"content": {"card": json.dumps(ANSWER), "attachment": {
                    "atUsers": {"ou_example_key": {"userId": ME, "content": "示例用户"}}}}}}}}
            return real(kind, data, raw)

        self.b._client.api = api
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(card.text, ANSWER_TEXT)
        newer = {"x-command-version": larkagentx.NEWER_COMMAND_VERSION}
        self.assertEqual(seen, [(larkagentx.CARDS_REREAD, newer), (name, {}), (name, newer)],
                         "read again as a newer client first; the ask, then once more as one")
        self.assertIsNone(getattr(larkagentx._extra_headers, "value", None), "the next request is LarkAgentX's own")
        self.assertIn("cards 101: HTTP 400; asked once more as a newer client", "\n".join(logs.output))

    def test_a_card_not_asked_for_while_asking_is_off_spends_no_try(self):
        self.b._card_ask_off = time.monotonic() + 60
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
        for _ in range(5):
            self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(self.b._card_holes["101"].get("tries"), 0, "still to be asked for once asking is on again")
        self.b._card_ask_off = 0.0
        S.api_answers[larkagentx.CARDS_ASK] = {"bizResults": {"101": {"card": {"content": {"card": json.dumps(ANSWER)}}}}}
        self.b._fill_cards(self.b._client, [card], ME)
        self.assertTrue(card.text.startswith("示例答复\n我可以协助你处理"))


class CardRereadTest(Base):
    """2026-12-03, 0.11.70 on the real account: a newer card's entity had only its card id, version and the "upgrade"
    stand-in (Feishu leaves the content out for the version LarkAgentX names): read again as a newer client."""

    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        self.seen = []
        real = self.b._client.api
        self.answer = {}

        def api(kind, data=None, raw=None):
            newer = dict(getattr(larkagentx._extra_headers, "value", None) or {})
            self.seen.append((kind, newer))
            if kind == larkagentx.CARDS_REREAD and newer:
                if isinstance(self.answer, BaseException):
                    raise self.answer
                return self.answer
            return real(kind, data, raw)

        self.b._client.api = api

    m = MappingTest.m

    def card(self, **extra):
        import base64 as _b64

        card = inner_card("示例答复", _md(_run("第 2 步用哪个环境？发送给："), {"id": "at", "tag": "at", "property": {"userID": ME}}))
        content = dict({"cardHeader": {"title": "示例答复"}, "jsonCard": json.dumps(card)}, **extra)
        return {"messages": {"101": {"id": "101", "type": 14, "fromId": "7050", "chatId": "500", "chatType": 2,
                                     "content": _b64.b64encode(json.dumps(content).encode()).decode(), "status": 1}}}

    def test_a_stand_in_is_read_again_as_a_newer_client(self):
        from larkx._fake import text_data

        self.answer = self.card()
        stand_in = {"cardHeader": {"title": "示例答复"}, "richtext": text_data(
            "[图片]", "Upgrade to the latest app version to view the content")["richText"], "cardId": "7714", "version": 3}
        card = self.m(msg_type=14, content_data=stand_in)
        self.assertEqual((card.text, card.at_me), ("示例答复", False))
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual((card.text, card.at_me, card.mention_ids), ("示例答复\n第 2 步用哪个环境？发送给：@" + self.b._me.name,
                                                                   True, [ME]))
        newer = {"x-command-version": larkagentx.NEWER_COMMAND_VERSION}
        self.assertEqual(self.seen, [(larkagentx.CARDS_REREAD, newer)], "one read, as a newer client; nothing asked")
        self.assertIsNone(getattr(larkagentx._extra_headers, "value", None))
        self.assertIn("cards 101 read again as a newer client: 1 of 1 with their content", "\n".join(logs.output))

    def test_flat_words_for_search_are_no_body_and_go_when_the_card_comes(self):
        self.answer = self.card()
        card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}},
                      _placement={"card": {"pack_text": ["示例答复", "▶️ 恢复会话"]}})
        self.assertEqual(card.text, "示例答复\n▶️ 恢复会话")
        self.b._fill_cards(self.b._client, [card], ME)
        self.assertNotIn("恢复会话", card.text)
        self.assertTrue(card.text.startswith("示例答复\n第 2 步用哪个环境？"))

    def test_a_reading_that_fails_or_brings_nothing_leaves_the_card_as_it_was(self):
        refusal = R.HTTPError("400 Client Error")
        refusal.response = types.SimpleNamespace(status_code=400)
        for n, answer in enumerate((refusal, {"messages": {}}, self.card(jsonCard=""))):
            self.answer = answer
            self.seen.clear()
            card = self.m(msg_id="101", msg_type=14, content_data={"cardHeader": {"title": "示例答复"}},
                          _placement={"card": {"pack_text": ["示例答复", "▶️ 恢复会话"]}})
            self.b._card_reread.clear()  # (each answer on its own: no wait from the one before)
            self.b._card_ask_off = time.monotonic() + 60  # (the ask after it is off: only the reading counts here)
            if answer is refusal:
                with self.assertLogs("openmate.larkx", "INFO") as logs:
                    self.b._fill_cards(self.b._client, [card], ME)
                self.assertIn("cards 101 could not be read again as a newer client (HTTPError 400)", "\n".join(logs.output))
            else:
                self.b._fill_cards(self.b._client, [card], ME)
            self.assertEqual(card.text, "示例答复\n▶️ 恢复会话", answer)
            self.assertEqual(self.seen[0][0], larkagentx.CARDS_REREAD)

    def test_a_card_that_stays_without_a_body_is_read_again_a_few_times_only(self):
        self.answer = {"messages": {}}  # the newer reading brings nothing either
        self.b._card_ask_off = time.monotonic() + 3600  # (the ask is off: only the readings count)
        rereads = lambda: len([k for k, _ in self.seen if k == larkagentx.CARDS_REREAD])  # noqa: E731
        for _ in range(5):
            card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
            self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(rereads(), 1, "not again within CARD_REREAD_AGAIN")
        for _ in range(5):  # time goes on: each reading again is later than the last by more than the wait
            tries, at = self.b._card_reread["101"]
            self.b._card_reread["101"] = (tries, at - larkagentx.CARD_REREAD_AGAIN - 1)
            card = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
            self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(rereads(), larkagentx.CARD_REREAD_TRIES, "at most a few times")
        edited = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}}, _placement={"edited": True})
        self.b._fill_cards(self.b._client, [edited], ME)  # an edited one read from history or a thread: waits as well
        self.assertEqual(rereads(), larkagentx.CARD_REREAD_TRIES, "only an edit as it is pushed reads it again")
        edited = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}}, _placement={"edited": True})
        self.answer = self.card()
        self.b._fill_cards(self.b._client, [edited], ME, pushed=True)
        self.assertEqual(rereads(), larkagentx.CARD_REREAD_TRIES + 1, "an edit's push reads it again")
        self.assertIn("第 2 步用哪个环境？", edited.text)
        self.assertNotIn("101", self.b._card_reread, "read with its body: forgotten")

    def test_reading_again_is_off_for_a_while_once_refused_three_times(self):
        refusal = R.HTTPError("400 Client Error")
        refusal.response = types.SimpleNamespace(status_code=400)
        self.answer = refusal
        self.b._card_ask_off = time.monotonic() + 3600
        with self.assertLogs("openmate.larkx", "INFO") as logs:
            for i in range(5):
                card = self.m(msg_id=str(600 + i), msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
                self.b._fill_cards(self.b._client, [card], ME)
        self.assertEqual(len([k for k, _ in self.seen if k == larkagentx.CARDS_REREAD]), 3)
        self.assertIn("reading cards again as a newer client is off for 6 hours (HTTP 400 three times)",
                      "\n".join(logs.output))


class CardKeptTest(Base):
    """2026-12-03, 0.11.72 on the real account: a card read again with its content (21:05:50) showed the stand-in all the
    same: a later reading of it without its body (an edit pushed in its wait) replaced the text the core had."""

    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    m = MappingTest.m

    def test_a_later_reading_without_the_body_shows_the_last_one_with_it(self):
        at = {"at_users": {"ou_example_key": {"id": ME, "name": "示例用户"}}}
        whole = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}, "jsonCard": json.dumps(ANSWER)},
                       _placement={"card": at})
        self.assertEqual((whole.text, whole.at_me), (ANSWER_TEXT, True))
        bare = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
        self.assertEqual(bare.text, ANSWER_TEXT, "never less than before, for the eye")
        # its @s are the earlier reading's, not this one's (the store keeps that reading's at_me): 自动代答 weighs
        # what a reading itself says, and this one says nothing (r17 astra #1)
        self.assertEqual((bare.at_me, bare.mention_ids, bare.unreadable), (False, [], True))
        self.assertIn("101", self.b._card_holes, "still read again for a newer body")
        other = self.m(msg_id="102", msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
        self.assertEqual(other.text, "示例答复", "another card: its own")

    def test_an_edit_pushed_in_its_wait_is_read_once_more_when_it_is_over(self):
        import base64 as _b64

        name = larkagentx.CARDS_REREAD
        asked = []
        real = self.b._client.api
        version = [inner_card("示例答复", _md(_run("进行中")))]

        def api(kind, data=None, raw=None):
            asked.append((kind, dict(getattr(larkagentx._extra_headers, "value", None) or {})))
            if kind == name:
                content = {"cardHeader": {"title": "示例答复"}, "jsonCard": json.dumps(version[0])}
                return {"messages": {"101": {"id": "101", "type": 14, "fromId": "7050", "chatId": "500", "chatType": 2,
                                             "status": 1, "content": _b64.b64encode(json.dumps(content).encode()).decode()}}}
            return real(kind, data, raw)

        self.b._client.api = api
        first = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
        self.b._fill_cards(self.b._client, [first], ME, pushed=True)
        self.assertEqual(first.text, "示例答复\n进行中")
        version[0] = ANSWER  # the bot edits its card: the push of it comes within the wait
        edit = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}}, _placement={"edited": True})
        self.b._fill_cards(self.b._client, [edit], ME, pushed=True)
        self.assertEqual(edit.text, "示例答复\n进行中", "in its wait: the last one with its body")
        self.assertIn("101", self.b._card_due)
        got = []
        self.b._cards_due(self.b._client, self.b._me, got.append)
        self.assertEqual(got, [], "not before its wait is over")
        self.b._card_due["101"] = ("500", time.monotonic() - 1)
        self.b._card_asked.clear()
        self.b._cards_due(self.b._client, self.b._me, got.append)
        self.assertEqual([m.text for m in got], [ANSWER_TEXT.replace("@示例用户", "")], "the edited card, read as it is now")
        self.assertNotIn("101", self.b._card_due)

    def test_a_card_left_without_its_body_says_so_to_the_core(self):
        S.api_answers[larkagentx.CARDS_ASK] = {"bizResults": {}}
        self.b._card_reread_off = time.monotonic() + 60  # (reading again is off: nothing fills it)
        bare = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例答复"}})
        self.b._fill_cards(self.b._client, [bare], ME)
        self.assertTrue(bare.keep_text, "the core keeps a text it has")
        whole = self.m(msg_id="102", msg_type=14, content_data={"cardHeader": {"title": "示例答复"},
                                                                "jsonCard": json.dumps(ANSWER)})
        self.b._fill_cards(self.b._client, [whole], ME)
        self.assertFalse(whole.keep_text, "a card read with its body replaces what is stored")

    def due_api(self, version, fail=None):
        """The service as it is: an old client's reading of a newer card has no body, a newer client's has it."""
        import base64 as _b64

        real = self.b._client.api
        calls = []

        def api(kind, data=None, raw=None):
            newer = bool(getattr(larkagentx._extra_headers, "value", None))
            calls.append((kind, newer))
            if kind == "messages.PullMessagesByIdsRequest":
                if fail is not None and not newer:
                    raise fail
                content = {"cardHeader": {"title": "示例答复"}}
                if newer:
                    content["jsonCard"] = json.dumps(version[0])
                return {"messages": {"101": {"id": "101", "type": 14, "fromId": "7050", "chatId": "500", "chatType": 2,
                                             "status": 1, "content": _b64.b64encode(json.dumps(content).encode()).decode()}}}
            return real(kind, data, raw)

        self.b._client.api = api
        return calls

    def test_a_card_due_is_read_again_as_a_newer_client_whatever_waited(self):
        version = [ANSWER]
        calls = self.due_api(version)
        self.b._card_reread["101"] = (larkagentx.CARD_REREAD_TRIES, time.monotonic())  # its readings spent
        self.b._card_ask_off = time.monotonic() + 3600
        self.b._card_due["101"] = ("500", time.monotonic() - 1)
        got = []
        self.b._cards_due(self.b._client, self.b._me, got.append)
        self.assertEqual([m.text for m in got], [ANSWER_TEXT.replace("@示例用户", "")])
        self.assertIn(("messages.PullMessagesByIdsRequest", True), calls, "read again as a newer client")

    def test_a_card_due_that_could_not_be_read_is_tried_again_a_few_times(self):
        self.due_api([ANSWER], fail=OSError("offline"))
        for n in range(larkagentx.CARD_DUE_TRIES + 1):
            self.b._card_due.setdefault("101", ("500", 0.0))
            if "101" in self.b._card_due:
                v = self.b._card_due["101"]
                self.b._card_due["101"] = (v[0], time.monotonic() - 1) + tuple(v[2:])
            self.b._cards_due(self.b._client, self.b._me, lambda m: None)
            if n < larkagentx.CARD_DUE_TRIES - 1:
                self.assertIn("101", self.b._card_due, n)
                self.assertGreater(self.b._card_due["101"][1], time.monotonic() + 20, "a while later")
            else:
                self.assertNotIn("101", self.b._card_due, "given up after a few tries")
                break

    def test_signing_out_or_another_account_forgets_what_was_known_of_cards(self):
        from openmate_core.backend import Account

        def fill():
            self.b._card_kept["101"] = ("示例答复\\n正文", (ME,))
            self.b._card_due["101"] = ("500", 0.0)
            self.b._card_reread["101"] = (1, 0.0)
            self.b._card_holes["101"] = {"head": []}
            self.b._card_ask_off = self.b._card_reread_off = time.monotonic() + 60

        fill()
        self.b._set_session(self.b._auth, self.b._client, Account(ME, self.b._me.name), {})
        self.assertIn("101", self.b._card_kept, "the same account signed in again keeps them")
        self.b._set_session(self.b._auth, self.b._client, Account("7999", "另一个账号"), {})
        self.assertEqual((self.b._card_kept, self.b._card_due, self.b._card_reread, self.b._card_holes), ({}, {}, {}, {}))
        self.assertEqual((self.b._card_ask_off, self.b._card_reread_off), (0.0, 0.0))
        fill()
        self.b.logout()
        self.assertEqual((self.b._card_kept, self.b._card_due), ({}, {}))


class _FakePb:
    """A protobuf message class stand-in for the file upload (the real ones: test_smoke_larkx): JSON on the wire."""

    def __init__(self, **kw):
        self.__dict__.update(dict(self.defaults, **kw))
        if "partToCrc32" in self.defaults:
            self.partToCrc32 = {}

    def SerializeToString(self):
        return json.dumps(self.__dict__, sort_keys=True).encode()

    @classmethod
    def FromString(cls, raw):
        return cls(**json.loads(raw.decode()))


def _fake_pan():
    def kind(name, **defaults):
        return type(name, (_FakePb,), {"defaults": defaults})

    pan = types.SimpleNamespace(
        CreateFileUploadRequest=kind("CreateFileUploadRequest", fileType=0, fileName="", fileSize=0),
        CreateFileUploadResponse=kind("CreateFileUploadResponse", uploadId=""),
        UploadFilePartResponse=kind("UploadFilePartResponse", partId=0, crc32=0),
        CompleteFileUploadRequest=kind("CompleteFileUploadRequest", uploadId="", fileType=0, fileName="", mime="",
                                       partToCrc32={}),
        CompleteFileUploadResponse=kind("CompleteFileUploadResponse", code=0))
    proto = types.ModuleType("larkx.proto")
    proto.lark_all_pb2 = types.SimpleNamespace(pan=pan)
    return pan, {"larkx.proto": proto, "larkx.proto.lark_all_pb2": proto.lark_all_pb2}


class MessagingBackendTest(Base):
    """What Persona's Messages page asks of the backend (messaging.py): reaction counts, the pinned chats, a file."""

    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        S.chats.update({"500": {"id": "500", "type": 2, "name": "示例项目群"}})

    def test_reaction_tally_counts_each_type_once_with_mine(self):
        d = {"messageReactions": [
            {"messageId": "201", "reactions": [{"type": "THUMBSUP", "count": 3, "userIds": [ME, "7002"]},
                                               {"type": "OK", "chatterIds": ["7003", "7004"]},
                                               {"type": "THUMBSUP", "count": 9}, {"type": "GONE", "count": 0}]},
            {"messageId": "202", "reactions": [{"type": "HEART", "count": 1}]},
            {"messageId": "203", "reactions": []}, {"messageId": "299", "reactions": [{"type": "OK", "count": 1}]}],
            "selfReactionStatus": [{"userId": ME, "messageId": "202", "reactionType": "HEART", "isCancelled": False},
                                   {"userId": ME, "messageId": "201", "reactionType": "OK", "isCancelled": True}]}
        got = larkagentx.reaction_tally(d, ME, {"201", "202", "203"})
        self.assertEqual(got, {"201": [{"key": "THUMBSUP", "count": 3, "mine": True},
                                       {"key": "OK", "count": 2, "mine": False}],
                               "202": [{"key": "HEART", "count": 1, "mine": True}], "203": []},
                         "a type once, its count or more people listed, mine by the list or an uncancelled own status;"
                         " a message not asked about left out, one without reactions there and empty")
        self.assertEqual(larkagentx.reaction_tally(d, "", None)["202"], [{"key": "HEART", "count": 1, "mine": False}])

    def test_reaction_counts_asks_by_message_and_leaves_out_what_was_not_answered(self):
        S.api_answers["reactions.PullReactionsRequest"] = {"messageReactions": [
            {"messageId": "201", "reactions": [{"type": "DONE", "count": 2, "userIds": [ME]}]}]}
        got = self.b.reaction_counts(["201", "202", "201", ""])
        self.assertEqual(got, {"201": [{"key": "DONE", "count": 2, "mine": True}], "202": []})
        self.assertEqual(S.api_calls[-1], ("reactions.PullReactionsRequest", {"messageIds": ["201", "202"]}))
        S.api_answers["reactions.PullReactionsRequest"] = {"status": 503}
        with self.assertRaises(BackendError):
            self.b.reaction_counts(["201"])

    def test_a_reaction_only_as_the_account_asked_for(self):
        with self.assertRaises(SendRejected):
            self.b.react("500", "201", "OK", account="7999")
        with self.assertRaises(SendRejected):
            self.b.unreact("500", "201", "OK", account="7999")
        self.assertFalse([c for c in S.api_calls if "Reaction" in c[0] and "Pull" not in c[0]], "nothing put")
        S.api_answers["reactions.PutReactionRequest"] = {}
        self.b.react("500", "201", "OK", account=ME)
        self.assertEqual(S.api_calls[-1], ("reactions.PutReactionRequest", {"messageId": "201", "reactionType": "OK"}))

    def test_pinned_chats_are_the_chat_shortcuts_in_order(self):
        S.api_answers["feed.PullShortcutsRequest"] = {"shortcuts": [
            {"id": "502", "type": 1, "position": 0}, {"id": "doc_x", "type": 2}, {"id": "500", "type": "1"},
            {"id": "502", "type": 1}, {"id": "abc", "type": 1}], "hasMore": False}
        self.assertEqual(self.b.pinned_chats(), ["502", "500"], "chats only, each once, as Feishu orders them")
        self.assertEqual(S.api_calls[-1], ("feed.PullShortcutsRequest", {"position": 0, "count": 100}))
        S.api_answers["feed.PullShortcutsRequest"] = {"shortcuts": [], "hasMore": False}
        self.assertEqual(self.b.pinned_chats(), [])
        S.api_answers["feed.PullShortcutsRequest"] = {"status": 500}
        with self.assertRaises(BackendError):
            self.b.pinned_chats()

    def _uploading(self, answers):
        """The file host answers these in turn (requests.post faked once a test); what was posted."""
        if not hasattr(self, "_answers"):
            import requests

            self._answers, self._posted = [], []

            def post(url, **kw):
                self._posted.append(dict(kw, url=url))
                a = self._answers.pop(0)
                if isinstance(a, BaseException):
                    raise a
                return a

            requests.post = post
            self.addCleanup(delattr, requests, "post")
            self.addCleanup(setattr, larkagentx, "as_file", larkagentx.as_file)
            larkagentx.as_file = lambda pkt, uploaded: dict(pkt, file=dict(uploaded))
            patcher = patch.dict(sys.modules, _fake_pan()[1])
            patcher.start()
            self.addCleanup(patcher.stop)
        self._answers[:] = answers
        del self._posted[:]
        return self._posted

    def test_a_file_is_uploaded_in_checked_parts_then_sent_as_a_file_message(self):
        import zlib

        data = b"x" * (larkagentx.UPLOAD_PART + 10)
        pan = _fake_pan()[0]
        answers = [_Upload(200, pan.CreateFileUploadResponse(uploadId="file_v3_up1").SerializeToString()),
                   _Upload(200, pan.UploadFilePartResponse(partId=1, crc32=zlib.crc32(data[:larkagentx.UPLOAD_PART]))
                           .SerializeToString()),
                   _Upload(200, pan.UploadFilePartResponse(partId=2, crc32=zlib.crc32(data[larkagentx.UPLOAD_PART:]))
                           .SerializeToString()),
                   _Upload(200, pan.CompleteFileUploadResponse(code=0).SerializeToString())]
        posted = self._uploading(answers)
        mid = self.b.send_file("500", data, "周报.pdf", "application/pdf")
        self.assertTrue(mid)
        self.assertEqual([p["url"].rsplit("/", 2)[-2:] for p in posted],
                         [["upload", "create"], ["upload", "part"], ["upload", "part"], ["upload", "complete"]])
        self.assertEqual([p["params"] for p in posted[1:3]], [{"upload_id": "file_v3_up1", "part_id": 1},
                                                              {"upload_id": "file_v3_up1", "part_id": 2}])
        self.assertIs(posted[0]["cookies"], self.b._client.auth.cookies, "the session's own cookies")
        self.assertEqual(json.loads(posted[3]["data"])["partToCrc32"],
                         {"1": zlib.crc32(data[:larkagentx.UPLOAD_PART]), "2": zlib.crc32(data[larkagentx.UPLOAD_PART:])})
        self.assertEqual(S.posts[-1]["file"], {"key": "file_v3_up1", "name": "周报.pdf", "size": len(data),
                                               "mime": "application/pdf"})

    def test_nothing_is_sent_when_any_upload_step_fails(self):
        before = len(S.posts)
        pan = _fake_pan()[0]
        good_create = _Upload(200, pan.CreateFileUploadResponse(uploadId="up2").SerializeToString())
        for answers, words in (([_Upload(500)], "HTTP 500"), ([_Upload(401)], "登录已失效"),
                               ([R.ConnectionError("down")], "连不上"),
                               ([_Upload(200, pan.CreateFileUploadResponse(uploadId="").SerializeToString())], "编号"),
                               ([good_create, _Upload(200, pan.UploadFilePartResponse(partId=1, crc32=1)
                                                      .SerializeToString())], "校验和"),
                               ([good_create, _Upload(200, pan.UploadFilePartResponse(partId=1, crc32=891568578)
                                                      .SerializeToString()),
                                 _Upload(200, pan.CompleteFileUploadResponse(code=7).SerializeToString())], "code 7")):
            self._uploading(list(answers))
            with self.assertRaises(SendRejected) as caught:
                self.b.send_file("500", b"abc", "a.txt")
            self.assertIn(words, caught.exception.message)
        self.assertEqual(len(S.posts), before, "no message went out")
        for data, name in ((b"", "a.txt"), (b"abc", ""), (b"abc", "../a"), (b"abc", "a\nb"), (b"abc", "x" * 256)):
            with self.assertRaises(SendRejected):
                self.b.send_file("500", data, name)
        self._uploading([])
        with self.assertRaises(SendRejected) as caught:
            self.b.send_file("500", b"abc", "a.txt", account="7999")
        self.assertIn("换了", caught.exception.message)
        self.assertEqual(self._posted, [], "nothing uploaded for another account")
        png = os.path.join(self.data, "p.png")
        with open(png, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        with self.assertRaises(SendRejected):
            self.b.send_image("500", png, account="7999")
        self.assertEqual(len(S.posts), before)


# ---------------------------------------------------------------- a card's links, link buttons, fields and dividers


class CardLinkTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    m = MappingTest.m

    def test_feishu_s_own_card_reads_fields_links_link_buttons_and_dividers(self):
        card = inner_card(
            "示例巡检",
            {"id": "d", "tag": "div", "property": {"text": _run("概况"), "fields": [{"text": _run("字段甲")}, _run("字段乙")]}},
            _md(_run("详情见 "),
                {"id": "l1", "tag": "link", "property": {"content": "报告",
                                                          "url": {"url": "https://example.com/r?token=SECRET#p"}}},
                _run(" 和 "),
                {"id": "l2", "tag": "link", "property": {"content": "https://example.com/s?x=1",
                                                          "url": {"url": "https://example.com/s?x=1"}}},
                _run(" 或 "),
                {"id": "l3", "tag": "a", "property": {"content": "脚本", "url": {"url": "javascript:alert(1)"}}}),
            {"id": "x", "tag": "markdown", "property": {"elements": [_run("看不见")], "visible": False}},
            {"id": "hr", "property": {}, "tag": "hr"},
            {"id": "a", "tag": "action", "property": {"actions": [
                {"id": "b1", "tag": "button", "property": {"text": _run("去处理"), "url": "https://example.com/go?t=SECRET2"}},
                {"id": "b2", "tag": "button", "property": {"text": _run("▶️ 恢复会话")}},
                {"id": "b3", "tag": "button", "property": {"text": "坏按钮", "url": "javascript:bad"}},
                {"id": "b4", "tag": "button", "property": {"text": _run("带账号"),
                                                            "url": {"url": "https://user:pw@example.com/a"}}}]}})
        calls = len(S.api_calls)
        got = self.m(msg_type=14, content_data={"cardHeader": {"title": "示例巡检"}, "jsonCard": json.dumps(card)})
        self.assertEqual(got.text, "示例巡检\n概况\n字段甲\n字段乙\n详情见 报告 https://example.com/r 和 https://example.com/s"
                                   " 或 脚本\n——\n去处理 https://example.com/go")
        for gone in ("SECRET", "看不见", "恢复会话", "坏按钮", "带账号", "javascript", "user:pw"):
            self.assertNotIn(gone, got.text)
        self.assertEqual(len(S.api_calls), calls, "reading a card asks for nothing: no button's action is called")

    def test_a_bot_s_card_reads_link_buttons_and_dividers_not_callbacks(self):
        old = {"header": {"title": {"tag": "plain_text", "content": "示例发布"}}, "elements": [
            {"tag": "markdown", "content": "[发布单](https://example.com/d/42?viewToken=SECRET#top) "
                                           "[https://example.com/x?y=1](https://example.com/x?y=1) [内网](ftp://example.com/f)"
                                           " [脚本](javascript:alert(1)) [账号](https://u:p@example.com/)"},
            {"tag": "hr"},
            {"tag": "action", "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": "详情"}, "url": "https://example.com/v"},
                {"tag": "button", "text": {"tag": "plain_text", "content": "查看"},
                 "multi_url": {"url": "https://example.com/m?k=SECRET2", "pc_url": ""}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "同意"}, "value": {"k": "v"}},
                {"tag": "select_static", "placeholder": {"tag": "plain_text", "content": "选一个"}}]}]}
        got = self.m(msg_type=14, content_data={"jsonCard": json.dumps(old, ensure_ascii=False)})
        self.assertEqual(got.text, "示例发布\n发布单 https://example.com/d/42 https://example.com/x 内网 脚本 账号\n——\n"
                                   "详情 https://example.com/v\n查看 https://example.com/m")
        new = {"schema": "2.0", "header": {"title": {"tag": "plain_text", "content": "示例"}}, "body": {"elements": [
            {"tag": "button", "text": {"tag": "plain_text", "content": "打开"},
             "behaviors": [{"type": "open_url", "default_url": "https://example.com/o?k=SECRET3"}]},
            {"tag": "button", "text": {"tag": "plain_text", "content": "同意"},
             "behaviors": [{"type": "callback", "value": {"k": "v"}}]},
            {"tag": "button", "text": {"tag": "plain_text", "content": "回调地址"},
             "url": "https://example.feishu.cn/lark/card/api/action?x=1"}]}}
        got = self.m(msg_type=14, content_data={"jsonCard": json.dumps(new, ensure_ascii=False)})
        self.assertEqual(got.text, "示例\n打开 https://example.com/o")
        for gone in ("SECRET", "同意", "回调地址", "选一个"):
            self.assertNotIn(gone, got.text)

    def test_a_divider_alone_is_no_body(self):
        card = {"header": {"title": {"tag": "plain_text", "content": "只有标题"}}, "elements": [{"tag": "hr"}]}
        text, has_body, _ = larkagentx.card_read({"cardHeader": {"title": "只有标题"}, "jsonCard": json.dumps(card)},
                                                 lambda d: "")
        self.assertFalse(has_body, "its content is still to be asked for by its message id")
        self.assertTrue(text.startswith("只有标题"))

    def test_card_url_takes_only_http_addresses_without_their_parameters(self):
        for value, url in (("https://example.com/a?b=1#c", "https://example.com/a"), ({"url": "HTTP://e.org"}, "HTTP://e.org"),
                           ("http://example.com/a_(b)", "http://example.com/a_(b)"), ("ftp://example.com/f", ""),
                           ("javascript:alert(1)", ""), ("https://u:p@example.com/", ""), ("https:///path", ""),
                           ("https://example.com/a b", ""), ("https://internal-api.feishu.cn/lark/card/api/action", ""),
                           (None, ""), (7, "")):
            self.assertEqual(larkagentx.card_url(value), url, value)
        self.assertEqual(larkagentx.card_link("文档", ""), "文档")
        self.assertEqual(larkagentx.card_link("", "https://example.com/a"), "https://example.com/a")


# ---------------------------------------------------------------- a calendar invitation (GENERAL_CALENDAR), its own bytes

# entities.GeneralCalendarContent as LarkAgentX's own classes serialize it: an RSVP card, updated ("Team  sync",
# 2024-01-01 08:00–09:00 Asia/Shanghai, location "Floor 3", rooms "Room A" twice, a description not shown), and a
# transfer of an all-day event (the same, as its eventCard, to 2024-01-03)
CAL_UPDATED = bytes.fromhex(
    "080422501a4c0a0a5465616d202073796e63208081c8ac0628909dc8ac064a0d417369612f5368616e67686169820106526f6f6d2041820106"
    "526f6f6d2041aa0107466c6f6f722033b2010668696464656e2801")
CAL_ALL_DAY = bytes.fromhex(
    "0801124e0a0a5465616d202073796e63208081c8ac062880c7d2ac0638014a0d417369612f5368616e67686169820106526f6f6d2041820106"
    "526f6f6d2041aa0107466c6f6f722033b2010668696464656e")


def _zone_known(name):
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(name)
        return True
    except Exception:
        return False


class CalendarInvitationTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        if not _zone_known("Asia/Shanghai"):
            self.skipTest("no time zone data here")

    m = MappingTest.m
    UPDATED = "[日程已更新] Team sync\n2024-01-01 08:00–09:00 Asia/Shanghai\nFloor 3、Room A"

    @staticmethod
    def entity(mid, content, position):
        import base64 as _b64

        return {"id": mid, "type": 18, "fromId": "7050", "chatId": "500", "chatType": "GROUP", "position": position,
                "createTime": "1763000100", "content": _b64.b64encode(content).decode(), "status": "NORMAL"}

    def test_its_summary_is_read_from_its_bytes(self):
        self.assertEqual(larkagentx.general_calendar_text(CAL_UPDATED), self.UPDATED)
        self.assertEqual(larkagentx.general_calendar_text(CAL_ALL_DAY),
                         "[日程转让] Team sync\n2024-01-01 至 2024-01-02 全天\nFloor 3、Room A")
        gone = {"type": 4, "status": 2, "event": {"summary": "Team sync", "start": 1704067200, "location": "Floor 3"}}
        self.assertEqual(larkagentx.calendar_summary(gone), "[日程卡片已失效] Team sync", "no longer valid: no time, no place")
        bare = {"type": 0, "status": 0, "event": {"summary": " ", "start": 1704067200000, "end": 0}}
        self.assertEqual(larkagentx.calendar_summary(bare), "[日程] 请在飞书中查看详情\n2024-01-01 00:00 UTC",
                         "milliseconds; no zone named: UTC")
        for bad in (b"", b"\xff", b"\x12\x05ab"):
            self.assertEqual(larkagentx.general_calendar_text(bad), "", bad)

    def test_an_entity_s_invitation_shows_its_summary_and_one_that_does_not_read_the_placeholder(self):
        for content, text in ((CAL_UPDATED, self.UPDATED), (b"\xff", larkagentx.GENERAL_CALENDAR_TEXT)):
            d = self.b._entity_dict(self.entity("120", content, 12), chat_id="500")
            m = self.b._message(d, ME, self.b._client)
            self.assertEqual((m.type, m.text), ("GENERAL_CALENDAR", text))

    def test_history_reads_its_invitations_from_their_entities(self):
        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群", "lastMessagePosition": 3}
        S.history["500"] = {p: frame_msg(str(300 + p), "500", p, None, msg_type=18) for p in (1, 2)}
        S.api_answers["messages.PullMessagesByPositionsRequest"] = {"messages": {
            "1": self.entity("301", CAL_UPDATED, 1), "2": self.entity("302", b"\xff", 2)}}
        got = self.b.history("500")
        self.assertEqual([m.text for m in got], [self.UPDATED, larkagentx.GENERAL_CALENDAR_TEXT])
        asked = [c[1] for c in S.api_calls if c[0] == "messages.PullMessagesByPositionsRequest"]
        self.assertEqual(asked, [{"chatId": "500", "positions": [1, 2]}], "one ask a page")


# ---------------------------------------------------------------- a thread's cards for one request (topic_cards)


class TopicCardsTest(Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        from larkx._fake import text_data
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {"90": _entity(
            "90", root="", threadId="90", parentId="", createTime="1763000100",
            content=newer_card("话题根卡片", "根的正文"), threadMessageType="THREAD_ROOT_MESSAGE")}}
        S.api_answers["thread.PullThreadsByIDsRequest"] = {"threads": {"90": {"id": "90", "lastMessagePosition": 6}}}
        S.api_answers["thread.PullThreadMessagesByPositionsRequest"] = {"messages": {
            "0": _entity("310", content=newer_card("示例机器人", "第一张")),  # 1763000110
            "1": _entity("311", type=4, content=text_data("一句话")),  # a text: left out
            "2": _entity("312", createTime="1763009999"),  # after the request: left out
            "3": _entity("313"),  # the request itself: left out
            "4": _entity("399", root="88", threadId="88"),  # another thread's: left out
            "5": _entity("314", status=2),  # recalled
            "6": _entity("315", chat="501")}}  # another chat's

    def test_only_this_thread_s_cards_up_to_the_request_the_root_first(self):
        got = self.b.topic_cards("500", "90", 1763000120, "313", 8)
        self.assertEqual([(m.id, m.type, m.text) for m in got],
                         [("90", "CARD", "话题根卡片\n根的正文"), ("310", "CARD", "示例机器人\n第一张")])
        self.assertEqual([m.id for m in self.b.topic_cards("500", "90", 1763000120, "313", 1)], ["90"],
                         "the root first, then the newest")
        S.api_answers["messages.PullMessagesByIdsRequest"] = {"messages": {"90": {"id": "90", "chatId": "501"}}}
        self.assertEqual(self.b.topic_cards("500", "90", 1763000120, "313", 8), [], "a root of another chat: nothing")

    def test_a_card_without_its_body_is_asked_for_and_nothing_else_is_called(self):
        S.api_answers["thread.PullThreadMessagesByPositionsRequest"]["messages"]["0"] = _entity(
            "310", content={"cardHeader": {"title": "只有标题"}})
        S.api_answers["entities.BatchPullUniversalCardsByBizRequest"] = {"bizResults": {"310": {"errCode": 0, "card": {
            "bizId": "310", "content": {"card": json.dumps(inner_card("只有标题", _md(_run("补来的正文"))))}}}}}
        calls = len(S.api_calls)
        got = self.b.topic_cards("500", "90", 1763000120, "313", 8)
        self.assertEqual([m.text for m in got if m.id == "310"], ["只有标题\n补来的正文"])
        self.assertEqual({c[0] for c in S.api_calls[calls:]}, {
            "messages.PullMessagesByIdsRequest", "thread.PullThreadsByIDsRequest",
            "thread.PullThreadMessagesByPositionsRequest", "entities.BatchPullUniversalCardsByBizRequest"},
            "reads only: no card's action")


class ReadStatesAndSearchTest(Base):
    """The fourth alignment round's reads: read positions (chats.PullChatsByIdsRequest plus the 完成 cards), Feishu's
    own search over messages and documents (usearch.UniversalSearchRequest), one message's read receipts."""

    def setUp(self):
        super().setUp()
        self.b = self.signed_in()

    def test_chat_read_states_reads_positions_gone_chats_and_done(self):
        self.assertTrue(self.b.read_states)
        S.api_answers["chats.PullChatsByIdsRequest"] = {
            "chats": {"500": {"id": "500", "readPosition": 8, "lastMessagePosition": 10},
                      "501": {"id": "501", "isDissolved": True},
                      "503": {"id": "999", "readPosition": 1},  # a chat not asked about: left out
                      "504": {"readPosition": "4"}},  # keyed by its id, without it inside
            "unauthorizedChatIds": ["502"]}
        S.api_answers["feed.PullFeedCardsByIdsRequest"] = {"cards": {
            "500": {"id": "500", "type": 1, "feedType": 2, "updateTimeMs": 1763000000500},
            "504": {"id": "504", "type": 1, "feedType": 1}}}
        self.assertEqual(self.b.chat_read_states(["500", "501", "502", "503", "504", "500", ""]), {
            "500": {"unreadable": False, "read_position": 8, "last_position": 10, "done": True,
                    "done_at": 1763000000.5},
            "501": {"unreadable": True}, "502": {"unreadable": True},
            "504": {"unreadable": False, "read_position": 4, "done": False}})
        self.assertEqual(S.api_calls[-2], ("chats.PullChatsByIdsRequest", {"chatIds": ["500", "501", "502", "503", "504"]}))
        self.assertEqual(S.api_calls[-1], ("feed.PullFeedCardsByIdsRequest", {"feedCardIdentities": [
            {"id": "500", "type": 1}, {"id": "504", "type": 1}]}), "完成 asked only of the chats still readable")

    def test_chat_read_states_a_failed_part_leaves_its_chats_out(self):
        calls = []

        def answer(kind, data=None, raw=None):
            calls.append((kind, data))
            if kind == "feed.PullFeedCardsByIdsRequest":
                raise R.ConnectionError("down")  # 完成 unknown now: the positions still count
            if len([c for c in calls if c[0] == kind]) == 2:
                raise R.ConnectionError("down")
            return {"chats": {c: {"id": c, "readPosition": 3} for c in data["chatIds"]}}

        client, _ = self.b._signed_in()
        orig = client.api
        client.api = answer
        self.addCleanup(setattr, client, "api", orig)
        out = self.b.chat_read_states([str(i) for i in range(1, 111)])
        self.assertEqual(sorted(out, key=int), [str(i) for i in range(1, 51)] + [str(i) for i in range(101, 111)])
        self.assertEqual(out["1"], {"unreadable": False, "read_position": 3})
        self.assertEqual([len(d["chatIds"]) for k, d in calls if k == "chats.PullChatsByIdsRequest"], [50, 50, 10])
        client.api = lambda *a, **k: (_ for _ in ()).throw(R.ConnectionError("down"))
        with self.assertRaises(BackendError) as e:
            self.b.chat_read_states(["500"])
        self.assertEqual(e.exception.kind, "unreachable", "none answered: an error")
        with self.assertRaises(BackendError) as e:
            self.backend().chat_read_states(["500"])
        self.assertEqual(e.exception.kind, "expired", "not signed in")

    def test_search_messages_asks_feishu_and_pages_with_its_cursor(self):
        name = "usearch.UniversalSearchRequest"
        S.api_answers[name] = {
            "header": {"hasMore": True, "paginationToken": "tok-2", "storageInfo": {"isNeedColdData": True}},
            "results": [
                {"type": 5, "id": "x", "titleHighlighted": "<em>张三</em>", "summaryHighlighted": "明天<em>上线</em>",
                 "resultMeta": {"messageMeta": {"id": "301", "chatId": "500", "fromId": "7002", "position": "9",
                                                "createTime": "1763000000000"}}},
                {"type": 5, "resultMeta": {"messageMeta": {"id": "302", "chatId": "501"}}},  # another chat
                {"type": 7, "id": "doc"}]}
        got = self.b.search_messages("上线", chat="500", sender="7002", at_user="7001", since=1762000000,
                                     until=1763000001, limit=80)
        self.assertEqual(got["hits"], [{"id": "301", "chat": "500", "chat_name": "", "sender": "7002",
                                        "sender_name": "张三", "position": 9, "at": 1763000000.0,
                                        "text": "明天上线", "dm": False}])
        self.assertTrue(got["more"] and got["next"].startswith("us1."))
        kind, req = S.api_calls[-1]
        self.assertEqual(kind, name)
        h = req["header"]
        self.assertEqual((h["query"], h["pageSize"], h["sessionSeqId"], h["locale"]), ("上线", 50, 10, "zh_CN"))
        item = h["searchContext"]["entityItems"][0]
        self.assertEqual(h["searchContext"]["tagName"], "SEARCH_MESSAGES")
        self.assertEqual(h["searchContext"]["commonFilter"]["chatId"], "500")
        self.assertEqual(item["type"], 5)
        self.assertEqual(item["filter"]["messageFilter"], {
            "timeRange": {"startTime": 1762000000, "endTime": 1763000001}, "chatIds": ["500"],
            "creatorIds": ["7002"], "includeAtUserIds": ["7001"]})
        self.assertNotIn("paginationToken", h)
        session = h["searchSession"]

        S.api_answers[name] = {"header": {"hasMore": False}, "results": []}
        got = self.b.search_messages("上线", chat="500", cursor=got["next"])
        self.assertEqual(got, {"hits": [], "next": "", "more": False})
        h = S.api_calls[-1][1]["header"]
        self.assertEqual((h["searchSession"], h["sessionSeqId"], h["paginationToken"], h["storageInfo"]),
                         (session, 11, "tok-2", {"isNeedColdData": True}), "the next page of the same search")

        self.b.search_messages("", sender="7001", all_history=True)
        flt = S.api_calls[-1][1]["header"]["searchContext"]["entityItems"][0]["filter"]["messageFilter"]
        self.assertEqual(flt, {"timeRange": {"startTime": 1}, "creatorIds": ["7001"]}, "from the very start")

    def test_search_failures_say_why(self):
        name = "usearch.UniversalSearchRequest"
        for answer, kind in ((R.HTTPError("429", response=R.Response(429)), "rate_limited"),
                             (R.HTTPError("502", response=R.Response(502)), "unreachable"),
                             (R.ConnectionError("down"), "unreachable"), ({"status": 503}, "unreachable")):
            with self.subTest(kind=kind, answer=type(answer).__name__):
                S.api_answers[name] = answer
                with self.assertRaises(BackendError) as e:
                    self.b.search_messages("x")
                self.assertEqual(e.exception.kind, kind)
                with self.assertRaises(BackendError) as e:
                    self.b.search_docs("x")
                self.assertEqual(e.exception.kind, kind)

    def test_search_docs_reads_documents_and_wiki_pages_once_each(self):
        S.api_answers["usearch.UniversalSearchRequest"] = {"header": {}, "results": [
            {"type": 7, "titleHighlighted": "<em>周报</em>模板", "summaryHighlighted": "本周",
             "resultMeta": {"docMeta": {"token": "doxA1", "type": 22, "url": "https://example.feishu.cn/docx/doxA1",
                                        "ownerName": "张三", "updateTime": "1763000000"}}},
            {"type": "WIKI", "titleHighlighted": "周报汇总",
             "resultMeta": {"wikiMeta": {"wikiToken": "wikB2", "url": "https://example.feishu.cn/wiki/wikB2",
                                         "spaceName": "团队空间"}}},
            {"type": 7, "resultMeta": {"docMeta": {"token": "doxA1"}}},  # the same document again
            {"type": 5, "resultMeta": {"messageMeta": {"id": "301", "chatId": "500"}}}]}
        got = self.b.search_docs("周报", limit=5)
        self.assertEqual([(d["token"], d["kind"], d["doc_type"], d["title"]) for d in got["hits"]],
                         [("doxA1", "doc", "docx", "周报模板"), ("wikB2", "wiki", "wiki", "周报汇总")])
        self.assertEqual((got["hits"][0]["owner_name"], got["hits"][0]["update_at"], got["hits"][1]["space_name"]),
                         ("张三", 1763000000.0, "团队空间"))
        self.assertFalse(got["more"])
        h = S.api_calls[-1][1]["header"]
        self.assertEqual((h["query"], h["pageSize"], h["searchContext"]["tagName"]), ("周报", 5, "SEARCH_DOC"))
        self.assertEqual([i["type"] for i in h["searchContext"]["entityItems"]], [7, 8])

    def test_message_read_state_asks_for_one_message(self):
        name = "messages.PullMessageReadStateRequest"
        S.api_answers[name] = {"readStates": {"301": {"readCount": 2, "unreadCount": "1",
                                                      "readUserIds": ["7002", "7003"], "unreadUserIds": ["7004", ""]}}}
        self.assertEqual(self.b.message_read_state("500", "301"), {
            "read_count": 2, "unread_count": 1, "read_user_ids": ["7002", "7003"], "unread_user_ids": ["7004"]})
        self.assertEqual(S.api_calls[-1], (name, {"pairs": [{"chatId": "500", "messageId": "301"}], "needUsers": True}))
        S.api_answers[name] = {"readStates": {}}
        self.assertIsNone(self.b.message_read_state("500", "301"), "not said: none")
        for answer, kind in ((R.ConnectionError("down"), "unreachable"), ({"status": 503}, "unreachable")):
            S.api_answers[name] = answer
            with self.assertRaises(BackendError) as e:
                self.b.message_read_state("500", "301")
            self.assertEqual(e.exception.kind, kind)
        n = len(S.api_calls)
        with self.assertRaises(BackendError) as e:
            self.b.message_read_state("500", "")
        self.assertEqual((e.exception.kind, len(S.api_calls)), ("not_found", n), "nothing asked")

    def test_recent_chat_pages_say_each_chats_read_position(self):
        S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群", "memberCount": 5, "lastMessagePosition": 10}
        S.api_answers["feed.PullFeedCardsRequest"] = {
            "cards": [{"id": "500", "type": 1}, {"id": "501", "type": 1}],
            "chats": {"500": dict(S.chats["500"], readPosition=8), "501": dict(S.chats["500"], id="501")}}
        page = self.b.recent_chats_page(20)
        self.assertEqual([(c.id, c.last_position, c.read_position) for c in page.chats],
                         [("500", 10, 8), ("501", 10, None)])

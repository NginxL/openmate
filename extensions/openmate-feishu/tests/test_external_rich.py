"""Formatted texts (the Markdown subset) through the neutral external backend: the blocks the service is given, their
words as it reads them back, and when one goes out at all."""

from __future__ import annotations

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_external_write_2c as ext2c  # noqa: E402  (its fake service; it puts core and the extension on the path)

from openmate_core import tools as toolmod  # noqa: E402
from openmate_core.backend import BackendError, SendRejected  # noqa: E402
from openmate_core.store import normalized_body_hash  # noqa: E402
from openmate_feishu.external.backend import ExternalBackend  # noqa: E402
from openmate_feishu.external.rich import rich_text, rich_words  # noqa: E402


def at(text, *people):
    return [{"user_id": u, "name": n, "offset": text.index("@" + n)} for u, n in people]


def para(*runs):
    return {"kind": "paragraph", "lines": [list(runs)]}


class RichTextTest(unittest.TestCase):
    def test_each_kind_of_block(self):
        text = ("# 上线说明\n**重要**：先看 `log_only`，见 [单子](https://example.com/a?b=1&c=2)。\nhttps://example.com/x_y_z\n\n"
                "- 一\n- **二**\n\n\n3. 三\n4) 四\n> 引一\n> 引二\n```go\na := 1\n\n**不是粗体**\n```\n结尾")
        self.assertEqual(rich_text(text)["blocks"], [
            para({"text": "上线说明", "bold": True}),
            {"kind": "paragraph", "lines": [
                [{"text": "重要", "bold": True}, {"text": "：先看 "}, {"code": "log_only"}, {"text": "，见 "},
                 {"text": "单子", "href": "https://example.com/a?b=1&c=2"}, {"text": "。"}],
                [{"text": "https://example.com/x_y_z"}]]},
            {"kind": "blank"},
            {"kind": "bullets", "lines": [[{"text": "一"}], [{"text": "二", "bold": True}]]},
            {"kind": "blank"},
            {"kind": "numbers", "start": 3, "lines": [[{"text": "三"}], [{"text": "四"}]]},
            {"kind": "quote", "lines": [[{"text": "引一"}], [{"text": "引二"}]]},
            {"kind": "code", "lang": "go", "body": "a := 1\n\n**不是粗体**"},
            para({"text": "结尾"}),
        ])
        self.assertEqual(rich_words(rich_text(text)),
                         "上线说明\n重要：先看 log_only，见 单子。\nhttps://example.com/x_y_z\n一\n二\n三\n四\n引一\n引二\n"
                         "a := 1\n\n**不是粗体**\n结尾")

    def test_items_inside_others_keep_their_level_and_number(self):
        got = rich_text("1. 一\n   - 甲\n\n   - 乙\n     - 深\n2. 二\n   1. 里\n3. 三\n\n- 平")["blocks"]
        line = lambda words: [{"text": words}]  # noqa: E731
        self.assertEqual(got, [
            {"kind": "numbers", "start": 1, "lines": [line("一")]},
            {"kind": "bullets", "levels": [1], "lines": [line("甲")]},
            {"kind": "bullets", "levels": [1, 2], "lines": [line("乙"), line("深")]},
            {"kind": "numbers", "start": 2, "levels": [0, 1, 0], "numbers": [2, 1, 3],
             "lines": [line("二"), line("里"), line("三")]},
            {"kind": "blank"},
            {"kind": "bullets", "lines": [line("平")]},
        ])
        self.assertEqual(rich_words({"blocks": got}), "一\n甲\n乙\n深\n二\n里\n三\n平")

    def test_words_that_are_no_markup_stay_as_written(self):
        for text in ("2*3*4 snake_case_name ~~x~~", "* * *", "![图](https://example.com/x.png)", "a ` b", "    缩进"):
            self.assertEqual(rich_text(text)["blocks"], [para({"text": text})], text)
        self.assertEqual(rich_text("见 https://example.com/a，好")["blocks"], [para({"text": "见 https://example.com/a，好"})],
                         "a bare address is words, in one piece with those beside it")
        self.assertEqual(rich_text("![`图`](https://example.com/x.png) a\rb\u2028c")["blocks"],
                         [para({"text": "!["}, {"code": "图"}, {"text": "](https://example.com/x.png) a b c"})])
        self.assertEqual(rich_text("**a**\r\n```\r\nx\r\ny\r\n```")["blocks"],
                         [para({"text": "a", "bold": True}), {"kind": "code", "lang": "", "body": "x\ny"}])
        self.assertEqual(rich_text("```\n```\n后")["blocks"], [{"kind": "code", "lang": "", "body": ""}, para({"text": "后"})])

    def test_a_link_after_an_open_bracket_is_written_out(self):
        link = {"text": "文档", "href": "https://example.com"}
        self.assertEqual(rich_text("区间 [0, 1) 见 [文档](https://example.com)，**[`x`](https://example.com)**")["blocks"], [para(
            {"text": "区间 [0, 1) 见 文档 (https://example.com)，"}, {"code": "x"},
            {"text": " (https://example.com)", "bold": True})])
        self.assertEqual(rich_text("[注意] 见 [文档](https://example.com) 和 [0, 1)")["blocks"],
                         [para({"text": "[注意] 见 "}, link, {"text": " 和 [0, 1)"})], "a closed one, or one after it: as it is")
        self.assertEqual(rich_text("`a[` [文档](https://example.com)")["blocks"], [para({"code": "a["}, {"text": " "}, link)])
        self.assertEqual(rich_text("[a](https://example.com)[文档](https://example.com)")["blocks"],
                         [para({"text": "a", "href": "https://example.com"}, link)])

    def test_an_at_stays_in_the_words_or_is_refused(self):
        text = "**请 @张三 看** `x`\n- @李四"
        self.assertEqual(rich_text(text, at(text, ("U2", "张三"), ("U3", "李四")))["blocks"], [
            para({"text": "请 @张三 看", "bold": True}, {"text": " "}, {"code": "x"}),
            {"kind": "bullets", "lines": [[{"text": "@李四"}]]}])
        text = "@**Ops** 看 **这里**"  # a name made of markup is a name
        self.assertEqual(rich_text(text, at(text, ("U4", "**Ops**")))["blocks"],
                         [para({"text": "@**Ops** 看 "}, {"text": "这里", "bold": True})])
        for text in ("`@张三` 看", "[@张三](https://example.com)", "```\n@张三\n```", "https://example.com/@张三"):
            with self.assertRaises(SendRejected) as e:
                rich_text(text, at(text, ("U2", "张三")))
            self.assertEqual(e.exception.code, "RICH_MENTION_PLACE", text)

    def test_nothing_to_say_is_refused(self):
        for text in ("", "\n\n", ">", "> ", "```\n```"):
            with self.assertRaises(SendRejected):
                rich_text(text)


class RichSendTest(ext2c.ExternalPhase2CContractTest):
    def setUp(self):
        super().setUp()
        self.srv.capabilities.append("rich_text")
        self.b = self._make_backend()
        self.app = self._make_app(self.b)
        self.addCleanup(self.app.store.close)
        self._seed_store(self.app)

    def last(self):
        r = self.srv.write_requests[-1]
        return r["path"], r["body"]

    def test_a_confirmed_send_goes_formatted_with_its_real_at(self):
        text = "@张三 **重要**：看 `log_only`"
        args = {"chat": "C_GROUP", "text": text, "at": ["U2"]}
        card = toolmod.describe(self.app, {"name": "matefeishu_send", "args": args})["summary"]
        self.assertIn("按飞书富文本发送：下面的粗体、代码会按格式显示", card)
        self.assertNotIn("按原样显示（带反引号）", card, "code beside an @ is code here")
        toolmod.do(self.app, {"name": "matefeishu_send", "args": args, "request_id": "rich-1"})
        path, body = self.last()
        self.assertEqual(path, "/v1/conversations/C_GROUP/messages")
        self.assertEqual(body["text"], text)
        self.assertEqual(body["mentions"], [{"user_id": "U2", "name": "张三", "offset": 0}])
        self.assertEqual(body["rich"], {"blocks": [para({"text": "@张三 "}, {"text": "重要", "bold": True},
                                                        {"text": "：看 "}, {"code": "log_only"})]})

    def test_a_reply_and_a_thread_reply_too_and_a_plain_text_as_before(self):
        self.b.send("C_GROUP", "- 一", reply_to="M_MAIN", rich=True, client_id="r1")
        path, body = self.last()
        self.assertEqual((path, body["reply_mode"]), ("/v1/messages/M_MAIN/replies", "direct"))
        self.assertEqual(body["rich"]["blocks"][0]["kind"], "bullets")
        self.b.send("C_GROUP", "**二**", reply_to="M_SUB", root="M_ROOT", rich=True, client_id="r2")
        self.assertEqual(self.last()[1]["reply_mode"], "thread")
        self.assertIn("rich", self.last()[1])
        args = {"chat": "C_GROUP", "text": "你好，2*3*4"}
        toolmod.describe(self.app, {"name": "matefeishu_send", "args": args})
        toolmod.do(self.app, {"name": "matefeishu_send", "args": args, "request_id": "plain-1"})
        self.assertNotIn("rich", self.last()[1])

    def test_its_echo_is_known_by_the_words_the_service_reads_back(self):
        text = "**请 @张三 看**\n- [单子](https://example.com)\n> `x`"
        self.assertEqual(self.b.formatted_words(text, [("U2", "张三", text.index("@"))]), "请 @张三 看\n单子\nx")

        self.assertEqual(self.b.formatted_words("！看\n~~~\nx\n\n~~~\n好", []), "！看\nx\n好")
        self.assertEqual(self.b.formatted_words("~~~\nx\n\n\n~~~\n好", []), "x\n\n好",
                         "code that ends in an empty line: no other line break before what follows")

    def test_a_send_cut_off_by_a_restart_is_known_by_those_words_too(self):
        kept = []

        def on_send(chat, body, headers):
            with self.app.store._lock:
                kept.extend(r[0] for r in self.app.store._db.execute(
                    "SELECT json_extract(result_json, '$._body_hash') FROM write_journal WHERE state = 'pending'"))
            return 200, {"message_id": "M_%d" % len(kept), "chat_id": chat, "confirmed": True}

        self.srv.send_override = on_send
        for name, args in (("matefeishu_send", {"chat": "C_GROUP", "text": "**！停**"}),
                           ("matefeishu_send", {"chat": "C_GROUP", "text": "！停 `x`".replace(" ", "")}),
                           ("matefeishu_send", {"chat": "C_GROUP", "text": "2*3*4"})):
            toolmod.describe(self.app, {"name": name, "args": args})
            toolmod.do(self.app, {"name": name, "args": args, "request_id": "cut-%d" % len(kept)})
        self.assertEqual(kept, [normalized_body_hash(w) for w in ("！停", "！停x", "2*3*4")],
                         "while it is under way the journal has the words its echo will have")

    def test_an_at_that_would_not_tell_is_never_sent(self):
        before = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as e:
            self.b.send("C_GROUP", "**看** `@张三`", mentions=[("U2", "张三", 7)], rich=True, client_id="r3")
        self.assertEqual(e.exception.code, "RICH_MENTION_PLACE")
        self.assertEqual(len(self.srv.write_requests), before)

    def test_the_service_says_whether_it_takes_formatted_texts(self):
        self.assertTrue(self.b.can_format)
        self.assertIn("**粗体**", self.words())
        self.srv.capabilities.remove("rich_text")
        self.b.probe_health()  # another version of the service: each connection asks
        self.assertFalse(self.b.can_format)
        self.assertEqual(self.words(), "完整内容（纯文本）")
        before = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as e:
            self.b.send("C_GROUP", "**x**", rich=True, client_id="r4")
        self.assertEqual(e.exception.code, "UNSUPPORTED_RICH_TEXT")
        self.assertEqual(len(self.srv.write_requests), before)
        self.srv.capabilities.append("rich_text")
        self.listen()
        self.assertTrue(self.b.can_format, "asked at each connection, not only at the start")
        self.srv.capabilities.remove("rich_text")
        self.listen()
        self.assertFalse(self.b.can_format, "and back")
        for known in (True, False):
            self.b._takes_rich, self.srv.capabilities = known, None
            self.b.verify_identity()
            self.assertEqual(self.b.can_format, known, "a sign-in answer without the list changes nothing")

    def listen(self):
        with self.assertRaises(BackendError):  # (this fake service has no live events: only what comes before them)
            self.b.listen(lambda m: None, lambda *a: None, threading.Event())

    def test_not_asked_yet_and_read_only(self):
        cfg = {"hub_url": self.srv.url, "hub_account": "primary", "hub_write_mode": "confirm_only"}
        b = ExternalBackend(cfg, self.tmp)
        b.secrets = {"hub_read_token": self.srv.read_token, "hub_write_token": self.srv.write_token}
        self.assertTrue(b.can_format, "the tools are described before the first connection")
        b.secrets.pop("hub_write_token")
        self.assertFalse(b.can_format, "read-only: nothing is sent")

    def words(self):
        tools = {t["name"]: t for t in toolmod.write_tools(self.app)}
        return tools["matefeishu_send"]["input_schema"]["properties"]["text"]["description"]


def load_tests(loader, tests, pattern):
    """Only this file's own: not those of the class whose fake service it uses."""
    suite = unittest.TestSuite(loader.loadTestsFromTestCase(RichTextTest))
    suite.addTests(RichSendTest(n) for n in vars(RichSendTest) if n.startswith("test_"))
    return suite


if __name__ == "__main__":
    unittest.main()

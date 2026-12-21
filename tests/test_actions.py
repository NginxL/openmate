"""Connector read tools and their gated writes, cards, request IDs and uncertain sends."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import datetime as _dt
import json
import os
import re
import time
import unittest

from harness import CID, ROOT, Harness, HubSideError, wait_until
from openmate_core.backend import Chat
from openmate_core.tools import _docs_in

# lark-cli 1.0.100 `drive +search --as user --format json`: the keys and nesting of a real answer (2026-12-16), every
# value replaced by an example. Each result keeps its title (with <h>…</h> highlight marks) and summary on the outside
# and its link one level down in result_meta; no object has a link and a title side by side. The hub hands an
# extension only the "data" part (persona server/internal/modules/lark/larkcli/runner.go rawSearch → unwrapData).
LARKCLI_1_0_100_DRIVE_SEARCH = {
    "ok": True,
    "identity": "user",
    "data": {
        "has_more": False,
        "page_token": "",
        "results": [
            {"entity_type": "WIKI",
             "result_meta": {"create_time": 1797330139, "create_time_iso": "2026-12-15T18:22:19+08:00", "doc_types": "DOCX",
                             "edit_user_id": "ou_example_editor", "edit_user_name": "示例同事乙", "icon_info": "",
                             "last_open_time": 1797334939, "last_open_time_iso": "2026-12-15T19:42:19+08:00",
                             "owner_id": "ou_example_owner", "owner_name": "示例同事甲", "token": "ExampleWiki001",
                             "update_time": 1797334939, "update_time_iso": "2026-12-15T19:42:19+08:00",
                             "url": "https://example.feishu.cn/wiki/ExampleWiki001"},
             "summary_highlighted": "",
             "title_highlighted": "<h>示例网关文档整理</h>"},
            {"entity_type": "DOC",
             "result_meta": {"create_time": 1797243739, "create_time_iso": "2026-12-14T18:22:19+08:00", "doc_types": "DOCX",
                             "edit_user_id": "ou_example_owner", "edit_user_name": "示例同事甲", "icon_info": "",
                             "last_open_time": 1797243739, "last_open_time_iso": "2026-12-14T18:22:19+08:00",
                             "owner_id": "ou_example_owner", "owner_name": "示例同事甲", "token": "ExampleDoc003",
                             "update_time": 1797243739, "update_time_iso": "2026-12-14T18:22:19+08:00",
                             "url": "https://example.feishu.cn/docx/ExampleDoc003"},
             "summary_highlighted": "各<h>网关</h>的接入说明和\n限流规则",
             "title_highlighted": "<h>网关</h>接入手册"},
        ],
        "total": 2,
    },
    "meta": {"count": 2},
    "_notice": {"update": {"command": "lark-cli update", "current": "1.0.100", "latest": "1.0.100", "message": ""}},
}


class ToolListTest(unittest.TestCase):
    def test_names_schemas_and_manifest(self):
        h = Harness(self)
        tools = h.c("tools.list")["tools"]
        actions = h.c("actions.list")["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, [CID + "_" + n for n in ("status", "chats", "messages", "search", "docs", "agent_reply",
                                                         "starkmesh", "media", "members", "message_emotions",
                                                         "search_messages", "context", "read_state", "search_docs",
                                                         "meetings", "mail")])
        self.assertEqual([a["name"] for a in actions], [CID + "_send", CID + "_send_dm", CID + "_mail_reply",
                                                        CID + "_react", CID + "_mark_read", CID + "_edit"])
        for t in tools + actions:
            self.assertTrue(t["description"])
            self.assertEqual(t["input_schema"]["type"], "object")
        send = actions[0]["input_schema"]["properties"]
        self.assertTrue({"chat", "text", "reply_to", "at"} <= set(send), "the example backend can @")
        self.assertIn("at", actions[0]["description"])
        self.assertIn("开一个新话题", actions[0]["description"])
        for action in actions[:2]:
            self.assertIn("每次都要我在确认卡片上确认", action["description"])
        with open(os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"), encoding="utf-8") as f:
            conn = json.load(f)["contributes"]["connectors"][0]
        self.assertEqual(conn["agent_tools"], names + [CID + "_mail_reply"])
        self.assertEqual(conn["confirm_always"], [CID + "_*"])

    def test_empty_args_answer_or_refuse_in_words(self):
        h = Harness(self)
        h.sign_in()
        for t in h.c("tools.list")["tools"]:
            try:
                res = h.c("tools.call", name=t["name"], args={})
                self.assertTrue(res["text"])
            except HubSideError as e:
                self.assertTrue(e.message)
        for a in h.c("actions.list")["tools"]:
            with self.assertRaises(HubSideError) as e:
                h.c("actions.describe", name=a["name"], args={})
            self.assertTrue(e.exception.message)


class ReadToolsTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self, config={"agent": True})
        self.h.sign_in()
        wait_until(lambda: self.h.app._catchup_done.is_set(), what="catch-up")

    def test_status_tool(self):
        text = self.h.tool("status")
        self.assertIn("已连接", text)
        self.assertIn("示例用户", text)
        self.assertIn("「！」请求：已开启（以 ！ 或 ! 开头，也认 /agent）", text)

    def test_chats_tool(self):
        text = self.h.tool("chats")
        self.assertIn("示例项目群", text)
        self.assertIn("chat=chat_example_team", text)
        self.assertIn("没回（@我）", text)
        self.assertIn("示例闲聊群", self.h.tool("chats", query="闲聊"))
        self.assertNotIn("示例项目群", self.h.tool("chats", query="闲聊"))

    def test_messages_tool(self):
        text = self.h.tool("messages", chat="chat_example_team", limit=2)
        self.assertIn("示例项目群", text)
        self.assertIn("接口文档", text)
        self.assertIn("更早的消息：before=", text)
        before = text.rsplit("before=", 1)[1].strip()
        self.assertIn("下午三点开周会", text)
        older = self.h.tool("messages", chat="chat_example_team", before=before)
        self.assertIn("加入了群聊", older)
        self.assertNotIn("接口文档", older)
        with self.assertRaises(HubSideError):
            self.h.tool("messages", chat="chat_unknown")

    def test_search_tool(self):
        text = self.h.tool("search", query="示例同事")
        self.assertIn("user=user_example_a", text)
        self.assertIn("群：示例项目群", self.h.tool("search", query="项目"))

    def test_docs_tool_through_the_host_cli(self):
        with self.assertRaises(HubSideError) as e:
            self.h.tool("docs", query="评审")
        self.assertIn("lark-cli", e.exception.message)
        asked = []

        def cli(params):
            asked.append(params)
            return {"integration": "lark-cli", "result": {"data": {"data": {"items": [
                {"title": "<em>评审</em>材料", "url": "https://example.feishu.cn/docx/ExampleDoc001", "summary": "周五评审"},
                {"title": "无关", "url": "https://example.feishu.cn/docx/ExampleDoc002"}]}}}}

        self.h.hub.cli = cli
        text = self.h.tool("docs", query="评审", limit=5)
        self.assertEqual(asked[-1], {"operation": "search", "kind": "docs", "query": "评审", "limit": 5})
        self.assertIn("评审材料 https://example.feishu.cn/docx/ExampleDoc001", text)
        self.assertIn("周五评审", text)

    def test_docs_tool_reads_lark_cli_1_0_100_results(self):
        # what the hub answers: lark-cli's "data", the title outside, the link in result_meta
        self.h.hub.cli = lambda params: {"integration": "lark-cli", "result": {"data": LARKCLI_1_0_100_DRIVE_SEARCH["data"]}}
        text = self.h.tool("docs", query="示例网关文档整理", limit=3)
        self.assertNotIn("没有搜到", text)
        self.assertIn("搜到 2 篇文档", text)
        first, second = text.split("\n- ")[1:]
        self.assertEqual(first, "示例网关文档整理 https://example.feishu.cn/wiki/ExampleWiki001")
        self.assertEqual(second, "网关接入手册 https://example.feishu.cn/docx/ExampleDoc003\n  各网关的接入说明和 限流规则")
        self.assertNotIn("<h>", text)

    def test_docs_tool_limit_one(self):
        asked = []

        def cli(params):
            asked.append(params)
            return {"integration": "lark-cli", "result": {"data": LARKCLI_1_0_100_DRIVE_SEARCH["data"]}}

        self.h.hub.cli = cli
        text = self.h.tool("docs", query="网关", limit=1)
        self.assertEqual(asked[-1]["limit"], 1)
        self.assertEqual(text, "搜到 1 篇文档：\n- 示例网关文档整理 https://example.feishu.cn/wiki/ExampleWiki001")


class DocsInTest(unittest.TestCase):
    """_docs_in: the documents in lark-cli's search answer, for matefeishu_docs and the agent's linked documents."""

    def test_lark_cli_1_0_100_title_outside_link_in_result_meta(self):
        for data in (LARKCLI_1_0_100_DRIVE_SEARCH, LARKCLI_1_0_100_DRIVE_SEARCH["data"]):  # whole answer or its data
            self.assertEqual(_docs_in(data), [
                {"title": "示例网关文档整理", "url": "https://example.feishu.cn/wiki/ExampleWiki001", "summary": ""},
                {"title": "网关接入手册", "url": "https://example.feishu.cn/docx/ExampleDoc003",
                 "summary": "各网关的接入说明和\n限流规则"}])

    def test_the_shapes_read_before_still_read(self):
        data = {"data": {"items": [
            {"title": "<em>评审</em>材料", "url": "https://example.feishu.cn/docx/ExampleDoc001", "summary": "周五评审"},
            {"name": "周报", "link": "https://example.feishu.cn/docx/ExampleDoc002", "preview": "本周进展"},
            {"title_highlighted": "<h>纪要</h>", "doc_url": "https://example.feishu.cn/docx/ExampleDoc004",
             "summary_highlighted": "<h>会议</h>纪要"},
            {"doc_title": "方案", "obj_url": "https://example.feishu.cn/docx/ExampleDoc005", "description": "设计"}]}}
        self.assertEqual(_docs_in(data), [
            {"title": "评审材料", "url": "https://example.feishu.cn/docx/ExampleDoc001", "summary": "周五评审"},
            {"title": "周报", "url": "https://example.feishu.cn/docx/ExampleDoc002", "summary": "本周进展"},
            {"title": "纪要", "url": "https://example.feishu.cn/docx/ExampleDoc004", "summary": "会议纪要"},
            {"title": "方案", "url": "https://example.feishu.cn/docx/ExampleDoc005", "summary": "设计"}])

    def test_result_meta_only_fills_a_missing_link(self):
        own = {"title": "自带链接", "url": "https://example.feishu.cn/docx/ExampleDoc006",
               "result_meta": {"url": "https://example.feishu.cn/docx/ExampleDoc007"}}
        self.assertEqual([d["url"] for d in _docs_in([own])], ["https://example.feishu.cn/docx/ExampleDoc006"])
        untitled = {"title_highlighted": "", "result_meta": {"url": "https://example.feishu.cn/docx/ExampleDoc008"}}
        self.assertEqual(_docs_in({"results": [untitled]}), [], "no title, no document")
        self.assertEqual(_docs_in({"results": [{"title_highlighted": "无链接", "result_meta": {"token": "x"}}]}), [])
        self.assertEqual(_docs_in({"results": [{"title_highlighted": "坏的", "result_meta": "not an object"}]}), [])

    def test_a_whole_object_comes_before_a_stitched_one(self):
        # a name outside, a whole document (link, title, summary) in result_meta: the whole one, as before 0.11.111
        mixed = {"name": "外层名称", "result_meta": {"title": "内层标题", "url": "https://example.feishu.cn/docx/ExampleDoc009",
                                                     "summary": "内层摘要"}}
        self.assertEqual(_docs_in({"results": [mixed]}), [
            {"title": "内层标题", "url": "https://example.feishu.cn/docx/ExampleDoc009", "summary": "内层摘要"}])
        # the same as the 50th: still the whole one (a stitched one there would fill the last place before the walk
        # got into its result_meta)
        many = [{"title": "文档%d" % i, "url": "https://example.feishu.cn/docx/Many%03d" % i} for i in range(49)]
        docs = _docs_in({"results": many + [mixed]})
        self.assertEqual(len(docs), 50)
        self.assertEqual(docs[49], {"title": "内层标题", "url": "https://example.feishu.cn/docx/ExampleDoc009", "summary": "内层摘要"})
        # a document beside it, before its result_meta, still comes first, as before 0.11.111
        sibling = {"title": "兄弟", "url": "https://example.feishu.cn/docx/ExampleDoc014"}
        beside = {"name": "外层名称", "a": sibling, "result_meta": mixed["result_meta"]}
        self.assertEqual([d["title"] for d in _docs_in({"results": [beside]})], ["兄弟", "内层标题"])
        # a stitched result and a whole object elsewhere with the same link: the whole one, in the stitched one's place
        stitched = {"title_highlighted": "<h>拼</h>出来的", "summary_highlighted": "",
                    "result_meta": {"url": "https://example.feishu.cn/docx/ExampleDoc010"}}
        other = {"title": "另一篇", "url": "https://example.feishu.cn/docx/ExampleDoc011"}
        whole = {"title": "完整的", "url": "https://example.feishu.cn/docx/ExampleDoc010", "summary": "完整摘要"}
        expected = [{"title": "完整的", "url": "https://example.feishu.cn/docx/ExampleDoc010", "summary": "完整摘要"},
                    {"title": "另一篇", "url": "https://example.feishu.cn/docx/ExampleDoc011", "summary": ""}]
        self.assertEqual(_docs_in({"results": [stitched, other], "items": [whole]}), expected)
        self.assertEqual(_docs_in({"items": [whole, other], "results": [stitched]}), expected, "a whole one stays")

    def test_one_document_per_link(self):
        a = "https://example.feishu.cn/docx/ExampleDoc012"
        b = "https://example.feishu.cn/wiki/ExampleWiki013"
        data = {"results": [
            {"title": "甲", "url": a, "summary": "第一次"},
            {"title": "甲又一次", "url": a, "summary": "第二次"},
            {"title_highlighted": "乙", "summary_highlighted": "第一次", "result_meta": {"url": b}},
            {"title_highlighted": "乙又一次", "summary_highlighted": "第二次", "result_meta": {"url": b}}]}
        self.assertEqual(_docs_in(data), [{"title": "甲", "url": a, "summary": "第一次"},
                                          {"title": "乙", "url": b, "summary": "第一次"}])
        twice = {"data": {"results": LARKCLI_1_0_100_DRIVE_SEARCH["data"]["results"] * 2}}
        self.assertEqual(_docs_in(twice), _docs_in(LARKCLI_1_0_100_DRIVE_SEARCH))

    def test_at_most_50_documents(self):
        def result(i):
            return {"entity_type": "DOC", "title_highlighted": "<h>文档</h>%d" % i, "summary_highlighted": "",
                    "result_meta": {"token": "ExampleDoc%03d" % i, "url": "https://example.feishu.cn/docx/ExampleDoc%03d" % i}}

        docs = _docs_in({"has_more": True, "results": [result(i) for i in range(60)]})
        self.assertEqual(len(docs), 50)
        self.assertEqual([d["title"] for d in docs], ["文档%d" % i for i in range(50)])
        flat = _docs_in({"items": [{"title": "文档%d" % i, "url": "https://example.feishu.cn/docx/Flat%03d" % i}
                                   for i in range(60)]})
        self.assertEqual(len(flat), 50)


class ActionTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.h.sign_in()
        wait_until(lambda: self.h.app._catchup_done.is_set(), what="catch-up")

    def test_describe_card_says_who_and_everything(self):
        text = "第一行\n第二行，完整内容"
        team = self.h.app.store.messages_before("chat_example_team", None, 10)[-1]
        d = self.h.c("actions.describe", name=CID + "_send", args={"chat": "chat_example_team", "text": text, "reply_to": team["id"]})
        self.assertEqual(d["action"]["name"], CID + "_send")
        self.assertIn("示例项目群", d["action"]["visible"])
        self.assertIn("以你的身份发到飞书群「示例项目群」（", d["summary"])
        self.assertIn("会话 id chat_example_team", d["summary"].split("\n")[0])
        self.assertIn("回复 示例同事乙", d["summary"])
        self.assertTrue(d["summary"].endswith(text))
        dm = self.h.c("actions.describe", name=CID + "_send_dm", args={"user": "user_example_a", "text": "你好"})
        self.assertIn("示例同事甲", dm["summary"])
        self.assertIn("你好", dm["summary"])
        self.assertEqual(dm["action"]["visible"], "示例同事甲")
        self.assertEqual(self.h.sent(), [], "describe never sends")

    def test_describe_names_a_direct_chat_and_keeps_its_id(self):
        from openmate_core.backend import Chat

        store, me = self.h.app.store, self.h.app.account
        store.upsert_chat(Chat(id="chat_self", kind="dm", name="示例用户", peer_id=me.id))
        store.upsert_chat(Chat(id="chat_unnamed", kind="dm"))
        store.upsert_chat(Chat(id="chat_named", kind="dm", name="示例同事丙", peer_id="user_example_c"))
        cases = (("chat_self", "飞书里你和自己的私聊「示例用户」（会话 id chat_self）", "只有你自己"),
                 ("chat_unnamed", "飞书私聊（对方名字未知，会话 id chat_unnamed）", "这个私聊里的对方（名字未知）"),
                 ("chat_named", "飞书私聊「示例同事丙」（会话 id chat_named）", "示例同事丙"))
        for chat, target, visible in cases:
            d = self.h.c("actions.describe", name=CID + "_send", args={"chat": chat, "text": "你好"})
            self.assertEqual(d["summary"].split("\n")[0], "以你的身份发到" + target, chat)
            self.assertEqual(d["action"]["visible"], visible, chat)
        self.assertEqual(self.h.sent(), [])

    def test_do_needs_a_request_id_and_runs_once(self):
        args = {"chat": "chat_example_team", "text": "我来更新接口文档"}
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.do", name=CID + "_send", args=args)
        self.assertIn("request_id", e.exception.message)
        first = self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-1")
        again = self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-1")
        self.assertEqual(first, again)
        self.assertTrue(first["message_ref"])
        self.assertIn("已发送", first["text"])
        self.assertEqual(len(self.h.sent()), 1)
        self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-2")
        self.assertEqual(len(self.h.sent()), 2)

    def test_reply_in_a_thread(self):
        root = self.h.world.push("chat_example_team", "user_example_a", "话题开头")
        inner = self.h.world.push("chat_example_team", "user_example_b", "话题里的问题", root_id=root.id)
        wait_until(lambda: self.h.app.store.message("chat_example_team", inner.id), what="stored")
        self.h.c("actions.do", name=CID + "_send", args={"chat": "chat_example_team", "text": "回答", "reply_to": inner.id},
                 request_id="req-t")
        s = self.h.sent()[-1]
        self.assertEqual((s["reply_to"], s["root"]), (inner.id, root.id))

    def test_the_card_says_a_thread_reply_quotes_the_first_message(self):
        root = self.h.world.push("chat_example_team", "user_example_a", "话题开头")
        inner = self.h.world.push("chat_example_team", "user_example_b", "话题里的问题", root_id=root.id)
        wait_until(lambda: self.h.app.store.message("chat_example_team", inner.id), what="stored")
        args = {"chat": "chat_example_team", "text": "回答", "reply_to": inner.id}
        d = self.h.c("actions.describe", name=CID + "_send", args=args)
        self.assertIn("回复 示例同事乙：“话题里的问题”", d["summary"], "a service that quotes the picked one")
        self.h.app.backend.thread_reply_quotes_root = True
        d = self.h.c("actions.describe", name=CID + "_send", args=args)
        self.assertIn("引用的是话题第一条 示例同事甲：“话题开头”", d["summary"])
        self.assertNotIn("回复 示例同事乙：", d["summary"])
        # the first message itself: quoted as it is
        d = self.h.c("actions.describe", name=CID + "_send", args=dict(args, reply_to=root.id))
        self.assertIn("回复 示例同事甲：“话题开头”", d["summary"])

    def test_uncertain_send_is_refused_after(self):
        args = {"chat": "chat_example_team", "text": "可能发出去了"}
        self.h.world.send_fail = "uncertain"
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-u")
        self.assertIn("不确定", e.exception.message)
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-u")
        self.assertIn("不会再发", e.exception.message)
        # also after a restart
        h2 = self.h.restart()
        h2.wait_ok()
        with self.assertRaises(HubSideError):
            h2.c("actions.do", name=CID + "_send", args=args, request_id="req-u")
        self.assertEqual(h2.sent(), [])

    def test_cut_off_send_is_uncertain_after_restart(self):
        store = self.h.app.store
        self.assertTrue(store.send_claim("action:req-crash", CID + "_send"))  # as if the program died mid-send
        h2 = self.h.restart()
        h2.wait_ok()
        with self.assertRaises(HubSideError) as e:
            h2.c("actions.do", name=CID + "_send", args={"chat": "chat_example_team", "text": "x"}, request_id="req-crash")
        self.assertIn("不确定", e.exception.message)

    def test_rejected_send_frees_the_request_id(self):
        args = {"chat": "chat_example_team", "text": "被拒了"}
        self.h.world.send_fail = "rejected"
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-r")
        self.assertIn("没有发出去", e.exception.message)
        self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-r")
        self.assertEqual(len(self.h.sent()), 1)

    def test_send_dm_creates_the_chat_before_claiming(self):
        args = {"user": "user_example_c", "text": "你好，丙"}
        self.h.world.create_fail = True
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.do", name=CID + "_send_dm", args=args, request_id="req-dm")
        self.assertIn("私聊", e.exception.message)
        self.assertIsNone(self.h.app.store.send_get("action:req-dm"), "a failed chat must not take the request id")
        self.h.world.create_fail = False
        res = self.h.c("actions.do", name=CID + "_send_dm", args=args, request_id="req-dm")
        self.assertIn("已私聊", res["text"])
        self.assertEqual(self.h.world.created_chats, ["chat_example_dm_c"])
        again = self.h.c("actions.do", name=CID + "_send_dm", args=args, request_id="req-dm")
        self.assertEqual(res, again)
        self.assertEqual([s["chat"] for s in self.h.sent()], ["chat_example_dm_c"])

    def test_real_mentions_are_on_the_card_and_go_to_the_backend(self):
        args = {"chat": "chat_example_team", "text": "请 @示例同事甲 看一下，@示例同事乙 也看看",
                "at": ["user_example_a", "user_example_b", "user_example_a"]}
        d = self.h.c("actions.describe", name=CID + "_send", args=args)
        self.assertIn("会 @ 并提醒：示例同事甲（user_example_a）、示例同事乙（user_example_b）", d["summary"])
        self.assertTrue(d["summary"].endswith(args["text"]), "the text as it will read")
        self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-at")
        s = self.h.sent()[-1]
        self.assertEqual([(u, n) for u, n, _ in s["mentions"]],
                         [("user_example_a", "示例同事甲"), ("user_example_b", "示例同事乙")])
        self.assertTrue(all(s["text"].startswith("@" + n, at) for _, n, at in s["mentions"]), "each at its place")
        self.assertEqual(s["text"], args["text"])
        self.h.c("actions.do", name=CID + "_send", args={"chat": "chat_example_team", "text": "没有 @"},
                 request_id="req-no-at")
        self.assertEqual(self.h.sent()[-1]["mentions"], [], "none asked: none passed")

    def test_a_mention_not_written_goes_in_front_on_the_card_and_in_what_is_sent(self):
        args = {"chat": "chat_example_team", "text": "看一下", "at": ["user_example_b", "user_example_a"]}
        d = self.h.c("actions.describe", name=CID + "_send", args=args)
        self.assertTrue(d["summary"].endswith("——\n@示例同事乙 @示例同事甲 看一下"), d["summary"])
        self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-front")
        self.assertEqual(self.h.sent()[-1]["text"], "@示例同事乙 @示例同事甲 看一下", "sent as the card showed it")

    def test_a_request_sent_before_answers_again_without_looking_names_up(self):
        args = {"chat": "chat_example_team", "text": "@示例同事甲 看一下", "at": ["user_example_a"]}
        first = self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-again")
        backend = self.h.app.backend
        real_name, real_store = backend.user_name, self.h.app.store.name
        backend.user_name = lambda *a, **k: (_ for _ in ()).throw(AssertionError("looked up again"))
        self.h.app.store.name = lambda *a, **k: ""
        try:
            self.assertEqual(self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-again"), first)
        finally:
            backend.user_name, self.h.app.store.name = real_name, real_store
        self.assertEqual(len(self.h.sent()), 1)

    def test_mentions_of_oneself_or_of_two_with_one_name_are_refused(self):
        me = self.h.app.account.id
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.describe", name=CID + "_send", args={"chat": "chat_example_team", "text": "x", "at": [me]})
        self.assertIn("不能有你自己", e.exception.message)
        self.h.app.store.put_name("700100", "同名")
        self.h.app.store.put_name("700101", "同名")
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.describe", name=CID + "_send",
                     args={"chat": "chat_example_team", "text": "@同名 看", "at": ["700100", "700101"]})
        self.assertIn("重名（同名）", e.exception.message)
        self.assertEqual(self.h.sent(), [])

    def test_a_request_refused_before_is_sent_anew_not_answered_from_the_journal(self):
        args = {"chat": "chat_example_team", "text": "被拒后重发"}
        self.h.world.send_fail = "rejected"
        with self.assertRaises(HubSideError):
            self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-rr")
        res = self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-rr")
        self.assertIn("已发送", res["text"])
        self.assertEqual([s["text"] for s in self.h.sent()], ["被拒后重发"], "really sent, once")

    def test_a_card_that_cannot_be_read_for_a_moment_frees_the_request(self):
        import sqlite3

        store = self.h.app.store
        real = store.get_chat
        calls = []

        def busy(chat_id):
            calls.append(chat_id)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real(chat_id)

        store.get_chat = busy
        try:
            args = {"chat": "chat_example_team", "text": "稍后再试"}
            with self.assertRaises(HubSideError) as e:
                self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-busy")
            self.assertIn("没有发出", e.exception.message)
            self.assertIsNone(store.send_get("action:req-busy"), "the card is read before the request is claimed")
            res = self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-busy")
        finally:
            store.get_chat = real
        self.assertIn("已发送", res["text"])
        self.assertEqual(len(self.h.sent()), 1, "sent once, on the try after")

    def test_an_uncertain_request_still_says_so_when_its_names_are_gone(self):
        args = {"chat": "chat_example_team", "text": "@示例同事甲 看一下", "at": ["user_example_a"]}
        self.h.world.send_fail = "uncertain"
        with self.assertRaises(HubSideError):
            self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-unc")
        backend = self.h.app.backend
        real_name, real_store = backend.user_name, self.h.app.store.name
        backend.user_name = lambda *a, **k: ""
        self.h.app.store.name = lambda *a, **k: ""
        try:
            with self.assertRaises(HubSideError) as e:
                self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-unc")
        finally:
            backend.user_name, self.h.app.store.name = real_name, real_store
        self.assertIn("不确定", e.exception.message, "the journal speaks first, not the names")

    def test_a_number_id_with_a_leading_zero_is_no_id(self):
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.describe", name=CID + "_send",
                     args={"chat": "chat_example_team", "text": "x", "at": ["07001"]})
        self.assertIn("不是用户 id", e.exception.message)

    def test_too_many_mentions_are_refused_before_any_name_is_looked_up(self):
        calls = []
        backend = self.h.app.backend
        real = backend.user_name
        backend.user_name = lambda uid, chat=None: calls.append(uid) or ""
        try:
            with self.assertRaises(HubSideError) as e:
                self.h.c("actions.describe", name=CID + "_send",
                         args={"chat": "chat_example_team", "text": "x", "at": ["8%03d" % i for i in range(100)]})
        finally:
            backend.user_name = real
        self.assertIn("最多 @ 20 个人", e.exception.message)
        self.assertEqual(calls, [])

    def test_mentions_that_cannot_be_made_are_refused_before_anything(self):
        base = {"chat": "chat_example_team", "text": "看一下"}
        many = ["7000%02d" % i for i in range(21)]
        for i, uid in enumerate(many):
            self.h.app.store.put_name(uid, "某人%d" % i)
        for at, words in ((["不是id"], "不是用户 id"), (["9999"], "不认识用户 9999"), ("user_example_a x", "不是用户 id"),
                          ({"a": 1}, "列表"), ([{"id": 1}], "不是用户 id"), (many, "最多 @ 20 个人")):
            with self.assertRaises(HubSideError, msg=repr(at)) as e:
                self.h.c("actions.describe", name=CID + "_send", args=dict(base, at=at))
            self.assertIn(words, e.exception.message)
        d = self.h.c("actions.describe", name=CID + "_send", args=dict(base, at=many[:20]))
        self.assertIn("某人19（700019）", d["summary"], "twenty is fine")
        self.h.app.backend.can_mention = False  # a platform without @s: never offered, refused when asked
        try:
            names = [a["input_schema"]["properties"] for a in self.h.c("actions.list")["tools"]]
            self.assertNotIn("at", names[0])
            with self.assertRaises(HubSideError) as e:
                self.h.c("actions.do", name=CID + "_send", args=dict(base, at=["user_example_a"]), request_id="r-x")
            self.assertIn("不能 @人", e.exception.message)
            with self.assertRaises(Exception) as e:
                self.h.app.send_as_user("chat_example_team", "x", mentions=[("user_example_a", "示例同事甲")])
            self.assertIn("不能 @人", str(getattr(e.exception, "message", e.exception)))
        finally:
            self.h.app.backend.can_mention = True
        self.assertEqual(self.h.sent(), [])

    def test_the_card_says_a_new_message_opens_a_topic_in_a_topic_group(self):
        d = self.h.c("actions.describe", name=CID + "_send", args={"chat": "chat_example_team", "text": "新话题"})
        self.assertNotIn("新话题", d["summary"].split("——")[0], "an ordinary group")
        with self.h.world.lock:
            team = self.h.world.chats["chat_example_team"]
            self.h.world.chats["chat_example_team"] = Chat(id=team.id, kind=team.kind, name=team.name, topic=True,
                                                           members=team.members)
        d = self.h.c("actions.describe", name=CID + "_send", args={"chat": "chat_example_team", "text": "新话题"})
        self.assertIn("在这个话题群里开一个新话题", d["summary"], "as the service says now, not as first stored")
        root = self.h.world.push("chat_example_team", "user_example_a", "话题开头")
        wait_until(lambda: self.h.app.store.message("chat_example_team", root.id), what="stored")
        d = self.h.c("actions.describe", name=CID + "_send",
                     args={"chat": "chat_example_team", "text": "回答", "reply_to": root.id})
        self.assertNotIn("开一个新话题", d["summary"], "a reply goes into its topic")
        with self.h.world.lock:
            self.h.world.chats["chat_example_team"] = team  # an ordinary group again, as its record says…
            self.h.world.topic_mode_chats.add("chat_example_team")  # …though the backend learnt it shows topics
        d = self.h.c("actions.describe", name=CID + "_send", args={"chat": "chat_example_team", "text": "新话题"})
        self.assertIn("在这个话题群里开一个新话题", d["summary"], "a group in topic mode: a new message opens a topic")
        d = self.h.c("actions.describe", name=CID + "_send",
                     args={"chat": "chat_example_team", "text": "回答", "reply_to": root.id})
        self.assertNotIn("开一个新话题", d["summary"], "a reply there goes into its topic")
        with self.h.world.lock:
            self.h.world.topic_mode_chats.discard("chat_example_team")
        backend = self.h.app.backend
        real, asked = backend.chat_info, []
        backend.topic_groups = False  # a platform without such groups (WeChat): its chat is never looked up for it
        backend.chat_info = lambda *a: asked.append(a) or real(*a)
        try:
            d = self.h.c("actions.describe", name=CID + "_send", args={"chat": "chat_example_team", "text": "x"})
        finally:
            backend.topic_groups, backend.chat_info = True, real
        self.assertNotIn("开一个新话题", d["summary"])
        self.assertEqual(asked, [])

    def test_bad_args(self):
        with self.assertRaises(HubSideError):
            self.h.c("actions.do", name=CID + "_send", args={"chat": "chat_example_team", "text": "x" * 9000}, request_id="r")
        with self.assertRaises(HubSideError):
            self.h.c("actions.do", name=CID + "_nope", args={}, request_id="r")
        self.assertEqual(self.h.sent(), [])


class FormattedSendTest(unittest.TestCase):
    """A text in the Markdown subset goes formatted where the backend can_format; the card says so, plain is plain."""

    def setUp(self):
        self.h = Harness(self)
        self.h.sign_in()

    def describe(self, name, args):
        return self.h.c("actions.describe", name=CID + "_" + name, args=args)["summary"]

    def test_the_tools_say_the_subset_only_where_the_backend_formats(self):
        actions = {a["name"]: a for a in self.h.c("actions.list")["tools"]}
        for name in ("send", "send_dm"):
            words = actions[CID + "_" + name]["input_schema"]["properties"]["text"]["description"]
            for part in ("**粗体**", "[文字](https://链接)", "「- 」", "「1. 」", "`行内代码`", "```围栏代码块```", "纯文本"):
                self.assertIn(part, words, name)
        self.h.world.format_ok = False
        actions = {a["name"]: a for a in self.h.c("actions.list")["tools"]}
        self.assertEqual(actions[CID + "_send"]["input_schema"]["properties"]["text"]["description"], "完整内容（纯文本）")

    def test_a_formatted_send_card_and_send(self):
        text = "**结论**：可以上线\n- 看 [文档](https://example.com/d)\n- 跑 `make test`"
        args = {"chat": "chat_example_team", "text": text}
        card = self.describe("send", args)
        self.assertIn("富文本发送：下面的粗体、链接、列表、代码会按格式显示", card)
        self.assertTrue(card.endswith("——\n" + text), "the text as written, its links' addresses in it")
        self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-rich")
        self.assertEqual((self.h.sent()[-1]["text"], self.h.sent()[-1]["rich"]), (text, True))
        plain = {"chat": "chat_example_team", "text": "你好\n版本 1.5，2*3*4"}
        self.assertNotIn("富文本", self.describe("send", plain))
        self.h.c("actions.do", name=CID + "_send", args=plain, request_id="req-plain")
        self.assertEqual(self.h.sent()[-1]["rich"], False, "plain: sent as before")

    def test_a_formatted_dm(self):
        args = {"user": "user_example_c", "text": "1. 先看\n2. 再改"}
        card = self.describe("send_dm", args)
        self.assertIn("下面的列表会按格式显示", card)
        self.h.c("actions.do", name=CID + "_send_dm", args=args, request_id="req-rich-dm")
        self.assertEqual((self.h.sent()[-1]["text"], self.h.sent()[-1]["rich"]), (args["text"], True))
        self.h.world.format_ok = False
        self.assertNotIn("富文本", self.describe("send_dm", args))
        self.h.c("actions.do", name=CID + "_send_dm", args=dict(args, text="1. 再看"), request_id="req-plain-dm")
        self.assertEqual(self.h.sent()[-1]["rich"], False, "a backend that cannot: as written, plain")

    def test_mentions_in_a_formatted_text(self):
        text = "**请看**：@示例同事甲 跑一下 `@示例同事乙 的脚本`"
        args = {"chat": "chat_example_team", "text": text, "at": ["user_example_a", "user_example_b"]}
        card = self.describe("send", args)
        self.assertTrue(card.endswith("——\n@示例同事乙\n\n" + text), "one only in code: in front, a paragraph of its own")
        self.assertIn("有 @ 的那一段里的行内代码按原样显示", card, "that block's code is words: the card says so")
        self.h.c("actions.do", name=CID + "_send", args=args, request_id="req-rich-at")
        s = self.h.sent()[-1]
        self.assertEqual((s["text"], s["rich"]), ("@示例同事乙\n\n" + text, True))
        self.assertEqual([(u, s["text"][at:at + len(n) + 1]) for u, n, at in s["mentions"]],
                         [("user_example_b", "@示例同事乙"), ("user_example_a", "@示例同事甲")])
        self.assertLess(s["mentions"][1][2], s["text"].index("`"), "the one written in the words, there")

    def test_code_beside_an_unwritten_at_still_shows_as_code(self):
        args = {"chat": "chat_example_team", "text": "跑 `make test`", "at": ["user_example_a"]}
        card = self.describe("send", args)
        self.assertTrue(card.endswith("——\n@示例同事甲\n\n跑 `make test`"), card)
        self.assertNotIn("按原样显示", card)

    def test_the_words_a_formatted_send_reads_back_as_are_no_request_there_only(self):
        agent = self.h.app.agent
        self.h.app.backend.formatted_words = lambda text, mentions: "/stop"  # ("> /stop" reads back so)
        seen = []
        real = self.h.app.backend.send

        def send(chat, text, *a, **kw):
            # before its id: its echo (a POST) is known by its words; a typed TEXT of them is the user's
            seen.append(agent._own_echo({"chat_id": chat, "id": "echo-first", "type": "POST", "text": "/stop"}))
            seen.append(agent._own_echo({"chat_id": chat, "id": "typed", "type": "TEXT", "text": "/stop"}))
            return real(chat, text, *a, **kw)

        self.h.app.backend.send = send
        res = self.h.c("actions.do", name=CID + "_send", args={"chat": "chat_example_team", "text": "> /stop"},
                       request_id="req-quoted-stop")
        mid = self.h.sent()[-1]["id"]
        self.assertEqual(seen, [True, False], "its echo before its id is known: no stop; the user's typed one is")
        self.assertTrue(agent._own_echo({"chat_id": "chat_example_team", "id": mid, "text": "/stop"}), "by its id after")
        self.assertFalse(agent._own_echo({"chat_id": "chat_example_team", "id": "later", "type": "POST", "text": "/stop"}),
                         "the user's own /stop there afterwards is theirs")
        self.assertFalse(agent._own_echo({"chat_id": "chat_example_dm_a", "id": "x", "type": "POST", "text": "/stop"}),
                         "nor elsewhere")
        self.assertTrue(res["text"])
        self.h.world.send_fail = "rejected"
        with self.assertRaises(HubSideError):
            self.h.c("actions.do", name=CID + "_send", args={"chat": "chat_example_team", "text": "> /stop"},
                     request_id="req-quoted-stop-2")
        self.assertFalse(agent._own_echo({"chat_id": "chat_example_team", "id": "y", "type": "POST", "text": "/stop"}),
                         "surely not sent: it stands for nothing")
        gen = agent.own_send("chat_example_team", "/stop")  # an uncertain one: pending, until another account signs in
        agent.forget()
        self.assertFalse(agent._own_echo({"chat_id": "chat_example_team", "id": "z", "type": "POST", "text": "/stop"}))
        agent.own_send("chat_example_team", "/stop")  # the next account's own, under way
        agent.own_send("chat_example_team", "/stop", "late-id", gen=gen)  # the one before's end, late: changes nothing
        self.assertTrue(agent._own_echo({"chat_id": "chat_example_team", "id": "z2", "type": "POST", "text": "/stop"}))
        self.assertFalse(agent._own_echo({"chat_id": "chat_example_team", "id": "late-id", "type": "POST", "text": "x"}))

    def test_rich_is_refused_where_the_backend_cannot(self):
        from openmate_core.backend import SendRejected
        self.h.world.format_ok = False
        with self.assertRaises(SendRejected):
            self.h.app.send_as_user("chat_example_team", "**x**", rich=True)


class FilteredMessagesTest(unittest.TestCase):
    """matefeishu_messages with since / until / query: the reads the assistant used to script with lark-cli loops."""

    def setUp(self):
        from openmate_core.fixture import FixtureWorld

        self.world = FixtureWorld()
        self.world.add_chat(Chat("chat_long", "group", "长历史群", members=9))
        self.base = time.time() - 1000 * 60
        for i in range(1000):  # one a minute; only the newest reach the store at catch-up, the rest is history
            self.world.make("chat_long", "user_example_a", ("周报 第%d条" if i % 100 == 7 else "闲聊 第%d条") % i, at=self.base + i * 60)
        self.h = Harness(self, world=self.world)
        self.h.sign_in()
        wait_until(lambda: self.h.app._catchup_done.is_set(), what="catch-up")

    def stamp(self, i: int) -> str:  # in the hub's time zone, as the tool reads it (not the machine's: CI runs in UTC)
        return _dt.datetime.fromtimestamp(self.base + i * 60, self.h.app.tz).strftime("%Y-%m-%d %H:%M")

    def test_query_keeps_only_matching_messages(self):
        text = self.h.tool("messages", chat="chat_example_team", query="周会")
        self.assertIn("下午三点开周会", text)
        self.assertNotIn("接口文档", text)
        self.assertIn("含“周会”", text)
        self.assertIn("示例同事甲", self.h.tool("messages", chat="chat_example_team", query="示例同事甲"))  # the sender counts
        self.assertIn("没有符合的消息", self.h.tool("messages", chat="chat_example_team", query="周会 不存在的词"))

    def test_a_window_reads_back_into_history(self):
        text = self.h.tool("messages", chat="chat_long", since=self.stamp(100), until=self.stamp(104), limit=50)
        got = [int(x) for x in re.findall(r"第(\d+)条", text)]
        self.assertEqual(got, [100, 101, 102, 103, 104])  # oldest first, both ends kept, nothing outside
        self.assertNotIn("before=", text)  # the window was read to its start

    def test_query_over_history_pages_by_before(self):
        text = self.h.tool("messages", chat="chat_long", query="周报", limit=3)
        self.assertEqual(re.findall(r"周报 第(\d+)条", text), ["707", "807", "907"])
        before = re.search(r"更早的符合消息：before=(\d+)", text).group(1)
        older = self.h.tool("messages", chat="chat_long", query="周报", limit=50, before=before)
        self.assertEqual(re.findall(r"周报 第(\d+)条", older), ["7", "107", "207", "307", "407", "507", "607"])
        self.assertNotIn("before=", older)

    def test_a_long_look_hands_back_where_to_go_on(self):
        from openmate_core import tools

        old = tools.SCAN_MOST
        tools.SCAN_MOST = 250
        try:
            text = self.h.tool("messages", chat="chat_long", query="不存在的词")
        finally:
            tools.SCAN_MOST = old
        self.assertIn("没有符合的消息", text)
        self.assertRegex(text, r"还没看完，接着往前：before=\d+")

    def test_a_date_until_is_the_whole_day_and_bad_times_say_so(self):
        day = _dt.datetime.fromtimestamp(self.base + 999 * 60, self.h.app.tz).strftime("%Y-%m-%d")
        self.assertIn("闲聊 第999条", self.h.tool("messages", chat="chat_long", until=day, limit=1))
        with self.assertRaises(HubSideError) as e:
            self.h.tool("messages", chat="chat_long", since="上周三")
        self.assertIn("时间看不懂", e.exception.message)


if __name__ == "__main__":
    unittest.main()

"""Feishu group bindings through the connector protocol and its local fake hub."""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import os
from contextlib import closing
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from harness import Harness, HubSideError, wait_until
from openmate_core.backend import Chat
from openmate_core.store import Store
from openmate_core.ui import check_view
from test_agent import agent, ask, run_of, running, started
from test_channel import SOLO, TEAM, channel, openmate_wechat, received, say

MID, SID = "mac-agent", "my-persona-session"


def bind(h, chat=TEAM, sid=SID, kind="agent"):
    owner = h.app._owner
    h.app.store.set_agent_binding(chat, owner, "binding-" + chat, MID, sid, kind, "我的会话")
    return h.app.store.agent_binding(chat, owner)


def bound(test, **kw):
    h = agent(test, **kw)
    h.http.add_agent(SID, MID, working=False)
    bind(h)
    return h


def state(h, message, expected):
    return wait_until(lambda: (r if (r := h.app.store.runs_for_request(message.chat_id, message.id))
                               and r[0]["state"] == expected else None), what=expected)[0]


def action(h, aid, view=None, **values):
    return h.hub.request("ui.action", {"contribution": "chats", "ui_version": 6, "state": (view or {}).get("state", ""),
                                       "action": {"id": aid}, "values": values})


class BindingRoutingTest(unittest.TestCase):
    def test_prefix_and_real_self_mention_deliver_once_to_the_same_agent(self):
        h = bound(self)
        first = ask(h, "/agent 修复这个问题", placement="chat")
        first_run = running(h, first)
        posted = h.http.messages_to(MID, SID)
        self.assertEqual([p["body"]["client_msg_id"] for p in posted], ["openmate-" + first_run["id"]])
        self.assertTrue(posted[0]["body"]["text"].endswith("\n修复这个问题"))
        self.assertIn('request="%s"' % first_run["id"], posted[0]["body"]["text"])
        self.assertIn("整个群都能看到", posted[0]["body"]["text"])
        h.tool("agent_reply", request=first_run["id"], text="修好了")
        self.assertEqual([(s["reply_to"], s["root"]) for s in h.sent()], [(first.id, None)])
        h.http.end_turn(SID)
        state(h, first, "done")
        second = ask(h, "@自己 看一下测试", at_me=True, edited=False, text_after_mentions="看一下测试",
                     root_id=first.id, placement="thread")
        second_run = running(h, second)
        self.assertEqual(h.http.messages_to(MID, SID)[1]["body"]["client_msg_id"], "openmate-" + second_run["id"])
        h.tool("agent_reply", request=second_run["id"], text="测试通过")
        self.assertEqual([(s["reply_to"], s["root"]) for s in h.sent()], [(first.id, None), (second.id, first.id)])
        wait_until(lambda: len(h.hub.sent_records) == 2, what="both replies recorded as the user")
        self.assertEqual(h.http.starts(), [])

    def test_assistant_target_and_escape_never_continue_the_bound_session(self):
        h = agent(self)
        h.http.add_conversation({"machine_id": MID}, SID)
        h.http.finish(SID)
        bind(h, kind="assistant")
        first = ask(h, "/agent 绑定的助手")
        self.assertEqual(running(h, first)["session_id"], SID)
        escape = ask(h, "/agent 问 Persona 另一个问题", root_id=first.id)
        self.assertTrue(started(h)["body"]["prompt"].endswith("\n问 Persona 另一个问题"))
        self.assertNotEqual(running(h, escape)["session_id"], SID)
        no_binding = ask(h, "/agent 用原来的流程", chat="chat_example_chatter")
        self.assertTrue(started(h, 2)["body"]["prompt"].endswith("\n用原来的流程"))
        self.assertNotEqual(running(h, no_binding)["session_id"], SID)
        self.assertEqual(len(h.http.messages_to(MID, SID)), 1)

    def test_channel_gets_plain_lines_and_the_escape(self):
        h = channel(self)
        h.http.add_agent(SID, MID, working=False)
        bind(h, SOLO)
        plain = say(h, "普通消息")
        self.assertEqual(received(h)["message"]["id"], plain.id)
        bound_request = say(h, "/agent 专门处理这个")
        self.assertEqual(running(h, bound_request)["session_id"], SID)
        escape = say(h, "/agent 问助手 走渠道")
        self.assertEqual(received(h, 2)["message"]["id"], escape.id)
        self.assertEqual(len(h.http.messages_to(MID, SID)), 1)
        self.assertEqual(h.http.starts(), [])

    def test_wechat_ignores_even_a_persisted_binding(self):
        h = Harness(self, config={"agent": True, "agent_ack_reaction": ""}, platform=openmate_wechat.platform())
        h.sign_in()
        wait_until(h.app._catchup_done.is_set, what="catch-up")
        h.http.add_agent(SID, MID, working=False)
        bind(h)
        msg = ask(h, "/agent 微信按原流程")
        self.assertNotEqual(running(h, msg)["session_id"], SID)
        self.assertEqual(h.http.messages_to(MID, SID), [])
        view = h.hub.request("ui.render", {"contribution": h.platform.chats_page, "ui_version": 6})
        self.assertNotIn("会话绑定", [s.get("title") for s in view["sections"]])

    def test_context_since_delivery_caps_at_40_and_reads_an_old_quote(self):
        h = bound(self)
        first = ask(h, "/agent 第一条请求")
        running(h, first)
        binding_id = h.app.store.agent_binding(TEAM, h.app._owner)["id"]
        wait_until(lambda: h.app.store.agent_binding(TEAM, h.app._owner)["last_seq"], what="context cursor")
        h.http.end_turn(SID)
        state(h, first, "done")
        small = h.world.push(TEAM, "user_example_a", "唯一新消息")
        second = ask(h, "/agent 第二条请求")
        running(h, second)
        prompt = h.http.messages_to(MID, SID)[1]["body"]["text"]
        self.assertIn(small.text, prompt)
        self.assertNotIn("第一条请求", prompt)
        self.assertEqual(prompt.count("[参考材料]"), 1)
        self.assertEqual(h.app.store.agent_binding(TEAM, h.app._owner)["id"], binding_id)
        h.http.end_turn(SID)
        state(h, second, "done")
        old_quote = h.world.make(TEAM, "user_example_a", "缓存之外的旧引用", ago=3600)
        for i in range(43):
            h.world.push(TEAM, "user_example_a", "参考-%02d" % i)
        with patch.object(h.app.backend, "quoted_message", return_value=old_quote) as lookup:
            third = ask(h, "/agent 带上这条引用", parent_id=old_quote.id, placement="chat")
            running(h, third)
            lookup.assert_called_once_with(TEAM, old_quote.id)
        prompt = h.http.messages_to(MID, SID)[2]["body"]["text"]
        self.assertNotIn("唯一新消息", prompt)
        self.assertNotIn("参考-02", prompt)
        self.assertIn("参考-03", prompt)
        self.assertIn("参考-42", prompt)
        self.assertIn(old_quote.text, prompt)
        self.assertEqual(prompt.count("[参考材料]"), 41)


class BindingQueueTest(unittest.TestCase):
    def test_busy_and_cross_group_requests_wait_and_survive_restart(self):
        h = bound(self)
        other = "chat_example_chatter"
        bind(h, other)
        h.http.sessions[SID]["working"] = True
        first = ask(h, "/agent 先请求")
        second = ask(h, "/agent 后请求", chat=other)
        run_of(h, first)
        run_of(h, second)
        wait_until(lambda: h.http.session_rows(), what="busy check")
        self.assertEqual(h.http.messages_to(MID, SID), [])
        h.http.finish(SID)
        one = running(h, first)
        self.assertEqual(run_of(h, second)["state"], "starting")
        h = h.restart()
        h.wait_ok()
        h.http.end_turn(SID)
        two = running(h, second)
        self.assertEqual([p["body"]["client_msg_id"] for p in h.http.messages_to(MID, SID)],
                         ["openmate-" + one["id"], "openmate-" + two["id"]])
        h.tool("agent_reply", request=two["id"], text="只回复第二个群")
        self.assertEqual([(s["chat"], s["reply_to"]) for s in h.sent()], [(other, second.id)])
        wait_until(lambda: h.hub.sent_records, what="reply recorded as the user")

    def test_private_app_input_and_its_answer_never_go_to_the_group(self):
        h = bound(self)
        first = ask(h, "/agent 群里的问题")
        running(h, first)
        h.http.add(SID, "assistant", "text", "群请求的草稿")
        h.http.add(SID, "user", "text", "App 里的另一件事")
        h.http.add(SID, "assistant", "text", "App 里的私密回答")
        h.http.end_turn(SID)
        state(h, first, "done")
        self.assertEqual(h.sent(), [])

    def test_stop_only_cancels_following_and_does_not_stop_a_queued_request(self):
        h = bound(self)
        first = ask(h, "/agent 进行中")
        one = running(h, first)
        second = ask(h, "/agent 排队中")
        run_of(h, second)
        stop = ask(h, "/stop", placement="chat")
        state(h, first, "stopped")
        wait_until(lambda: h.sent(), what="stop confirmation")
        self.assertEqual(h.sent()[0]["reply_to"], stop.id)
        self.assertIn("停止跟进", h.sent()[0]["text"])
        self.assertEqual(h.http.posts("/stop") + h.http.posts("/interrupt"), [])
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=one["id"], text="停掉之后的回复")
        self.assertEqual(run_of(h, second)["state"], "starting")
        h.http.end_turn(SID)
        self.assertEqual(running(h, second)["session_id"], SID)

    def test_uncertain_delivery_is_observed_without_resending(self):
        h = bound(self)
        h.http.lost_sends = 1
        first = ask(h, "/agent 回包丢了")
        run = running(h, first)
        wait_until(lambda: h.app.store.run_get(run["id"])["ours_seen"], what="delivery confirmation")
        h.http.end_turn(SID)
        state(h, first, "done")
        self.assertEqual(len(h.http.messages_to(MID, SID)), 1)
        self.assertEqual(h.http.starts(), [])

    def test_rate_cap_is_per_binding_with_one_notice(self):
        h = bound(self)
        other = "chat_example_chatter"
        bind(h, other)
        with patch("openmate_core.agent.BOUND_REQUESTS_PER_HOUR", 1):
            first = ask(h, "/agent 正常转交")
            running(h, first)
            h.http.end_turn(SID)
            state(h, first, "done")
            for i in range(2):
                msg = ask(h, "/agent 超过上限 %d" % i)
                state(h, msg, "failed")
            second = ask(h, "/agent 另一个群照常转交", chat=other)
            running(h, second)
        self.assertEqual(len(h.http.messages_to(MID, SID)), 2)
        self.assertEqual(len([s for s in h.sent() if "每小时上限" in s["text"]]), 1)

    def test_refusals_offline_deleted_and_archived_get_group_notices(self):
        h = bound(self)
        for code, words in [("dialog_open", "等你确认"), ("draft", "草稿"), ("opened_elsewhere", "别处打开"),
                            ("engine_not_started", "引擎"), ("manager_offline", "是否在线"), ("session_expired", "已失效")]:
            with self.subTest(code=code):
                h.http.send_hook[SID] = lambda: (409, {"code": "conflict", "reason": code, "delivered": "none"})
                msg = ask(h, "/agent 请处理 " + code, placement="chat")
                state(h, msg, "failed")
                wait_until(lambda: any(s["reply_to"] == msg.id and words in s["text"] for s in h.sent()), what=words)
        h.http.sessions[SID]["archived"] = True
        msg = ask(h, "/agent 已归档")
        self.assertIn("已失效", state(h, msg, "failed")["error"])
        del h.http.sessions[SID]
        deleted = ask(h, "/agent 已删除")
        self.assertIn("已失效", state(h, deleted, "failed")["error"])
        self.assertEqual(h.http.starts(), [])


class BindingStoreAndUITest(unittest.TestCase):
    def test_additive_migration_keeps_existing_rows_and_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "store.sqlite")
            store = Store(path)
            store.meta_set("account_id", "account-1")
            store.upsert_chat(Chat("old-chat", "group", "原来的群"))
            store.close()
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("DROP TABLE IF EXISTS agent_bindings")
            store = Store(path)
            try:
                self.assertEqual(store.get_chat("old-chat")["name"], "原来的群")
                self.assertEqual(store.agent_bindings("account-1"), [])
                store.set_agent_binding("old-chat", "account-1", "bind-id", MID, SID, "assistant", "旧会话")
                row = store.agent_binding("old-chat", "account-1")
                self.assertEqual((row["reply_mode"], row["context_mode"]), ("explicit", "since_last"))
                self.assertIsNone(store.agent_binding("old-chat", "account-2"))
                store.wipe_account_data("account-2")
                self.assertEqual(store.agent_bindings("account-1"), [])
            finally:
                store.close()

    def test_ui_finds_groups_lists_both_session_kinds_binds_and_unbinds(self):
        h = agent(self)
        h.http.add_agent(SID, MID, working=False)["title"] = "我的 Agent"
        assistant = h.http.add_conversation({"machine_id": MID})
        h.http.sessions[assistant]["title"] = "我的助手"
        latest = Chat("listed_group", "group", "新找到的群")
        h.app.backend.group_candidates = lambda limit: [latest]
        overview = h.hub.request("ui.render", {"contribution": "chats", "ui_version": 6})
        self.assertIn("会话绑定", [s.get("title") for s in overview["sections"]])
        groups = action(h, "binding:groups")["view"]
        groups = action(h, groups["search"]["action"]["id"], groups, q="新找到")["view"]
        self.assertEqual(len(groups["sections"][0]["items"]), 1)
        pick = action(h, groups["sections"][0]["items"][0]["action"]["id"], groups)["view"]
        items = pick["sections"][1]["items"]
        agent_choice = next(r for r in items if r["title"] == "我的 Agent")
        assistant_choice = next(r for r in items if r["title"] == "我的助手")
        self.assertIn("助手对话", assistant_choice["subtitle"])
        result = action(h, agent_choice["action"]["id"], pick)
        self.assertEqual(result["toast"], "已绑定")
        current = result["view"]["sections"][0]["items"][0]
        self.assertEqual((current["title"], current["subtitle"]), ("我的 Agent", "空闲"))
        self.assertEqual(h.app.store.agent_binding(latest.id, h.app._owner)["kind"], "agent")
        for view in (overview, groups, pick, result["view"]):
            self.assertEqual(check_view(view), [])
        rebound = action(h, assistant_choice["action"]["id"], result["view"])
        self.assertEqual(rebound["toast"], "已绑定")
        self.assertEqual(h.app.store.agent_binding(latest.id, h.app._owner)["kind"], "assistant")
        self.assertIn("已变更", action(h, current["action"]["id"], result["view"])["toast"])
        new_current = rebound["view"]["sections"][0]["items"][0]
        unbound = action(h, new_current["action"]["id"], rebound["view"])
        self.assertEqual(unbound["toast"], "已解绑")
        self.assertIsNone(h.app.store.agent_binding(latest.id, h.app._owner))


if __name__ == "__main__":
    unittest.main()

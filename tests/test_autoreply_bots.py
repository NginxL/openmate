"""自动代答 and bots (the user, 2026-12-02): in a group marked for 自动代答, a bot's @ of the user is answered too, but only
when it asks the user something, with the 代答 mark and a real @ of the bot, at most BOT_THREAD_MOST times in one thread
(or one chain of quotes) a day, so a bot that @s whoever asked at the end of every reply never goes back and forth with
it. A report, a result or a list of what it can do is never answered; nor a direct chat or @all."""

import _runtmp  # noqa: F401
import dataclasses
import time
import unittest

from harness import Harness, HubSideError, wait_until  # first: it puts the extensions on the path
import openmate_feishu  # noqa: E402
from openmate_core.agent import BOT_QUOTA, BOT_THREAD_MOST, bot_asks

from test_agent import running
from test_autoreply import TEAM, act, make, page

BOT = "bot_example_notice"  # the fixture's bot (people_kinds says "bot"), shown as 示例通知机器人
ASK = "@示例用户 第 2 步要用测试环境还是预发环境？"
# a bot's answer that asks nothing (its shape: what it can do, then a footer that @s whoever asked)
REPORT = ("我可以协助你处理研发测试全链路：日志排查、用例编写、压测和报告。直接把你的需求、链接或文档发给我就可以开始。\n"
          "---\n示例模型 · 执行至回复 2 分 26 秒 · 发送给：@示例用户")


def bot_at(h, text=ASK, **kw):
    return h.world.push(TEAM, BOT, text, at_me=True, **kw)


def runs_for(h, *msgs):
    ids = {m.id for m in msgs}
    return [r for r in h.app.store.runs_in_chat(TEAM) if r["request_id"] in ids]


class BotAutoReplyTest(unittest.TestCase):
    def test_a_bot_s_question_is_answered_with_the_mark_and_an_at_of_it(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        msg = bot_at(h)
        run = running(h, msg)
        self.assertEqual((run["kind"], run["asker_kind"], run["asker_id"], run["asker_at"]),
                         ("auto", "bot", BOT, "示例通知机器人"))
        prompt = h.http.starts()[-1]["body"]["prompt"]
        for part in ("示例通知机器人（群里的机器人，不是人）", "先判断它是不是在问我", "只是汇报进度或结果、介绍自己能做什么",
                     "不调用 matefeishu_agent_reply，也不起草", "「不需要回复」", "它能认出这是代答",
                     "matefeishu_send 起草回复", 'at 填 ["%s"]' % BOT):
            self.assertIn(part, prompt)
        h.tool("agent_reply", request=run["id"], text="用测试环境。")
        sent = h.sent()[-1]
        self.assertEqual(sent["text"], "@示例通知机器人 用测试环境。\n\n> 🤖 AI 代答 · Opus 5.5", "the mark, and an @ it sees")
        self.assertEqual(sent["mentions"], [(BOT, "示例通知机器人", 0)])
        self.assertEqual(sent["reply_to"], msg.id)

    def test_a_bot_that_only_reports_is_not_answered(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        with self.assertLogs("openmate.agent", "INFO") as logs:
            for text in (REPORT, "@示例用户 测试跑完了：12 个用例全部通过，报告见 https://example.com/r?id=1",
                         "@示例用户 第 3 步做完了，接着做第 4 步。`curl -s https://example.com/x?y=1`"):
                bot_at(h, text)
            wait_until(lambda: sum("asks nothing" in line for line in logs.output) == 3, what="three reports seen")
        self.assertEqual(h.http.starts(), [])
        self.assertEqual(h.sent(), [])

    def test_what_a_bot_asks_and_what_it_only_says(self):
        for text in ("要我继续测音色接口吗", "方案 A 还是 B？", "请确认是否合入", "需要你提供一个测试账号",
                     "这一步要不要先回滚", "Should I go on?"):
            self.assertTrue(bot_asks(text), text)
        for text in (REPORT, "测试完成，结果如下", "检查是否到达 proxy：已到达", "日志在 https://example.com/a?b=c",
                     "已运行 `ls -la ?`"):
            self.assertFalse(bot_asks(text), text)

    def test_at_most_a_few_answers_to_a_bot_in_one_thread(self):
        h = make(self, auto_reply_hourly_most=20)
        h.app.store.autoreply_set(TEAM, True)
        root = h.world.push(TEAM, "me", "@示例通知机器人 帮我把这几个接口测一遍")
        asks = []
        for i in range(BOT_THREAD_MOST):
            m = bot_at(h, "@示例用户 第 %d 个接口要测哪个环境？" % (i + 1), root_id=root.id, parent_id=root.id,
                       placement="thread")
            running(h, m)
            asks.append(m)
        past = bot_at(h, "@示例用户 还有一个问题？", root_id=root.id, parent_id=root.id, placement="thread")
        time.sleep(0.5)
        self.assertEqual(runs_for(h, past), [], "past the thread's most: the user's")
        self.assertEqual({r["bot_thread"] for r in runs_for(h, *asks)}, {root.id})
        self.assertEqual(h.app.agent.auto_used(TEAM, kind=BOT_QUOTA + root.id), BOT_THREAD_MOST)
        other = bot_at(h, "@示例用户 另一件事要先做哪个？")  # another thread: answered
        self.assertEqual(running(h, other)["bot_thread"], other.id)

    def test_a_bot_s_answer_to_ours_goes_on_in_the_same_chain(self):
        h = make(self, auto_reply_hourly_most=20)
        h.app.store.autoreply_set(TEAM, True)
        mine = h.world.push(TEAM, "me", "@示例通知机器人 帮我测一下")
        first = bot_at(h, "@示例用户 用哪个环境？", parent_id=mine.id)
        run = running(h, first)
        self.assertEqual(run["bot_thread"], mine.id, "the chain starts at what it quotes")
        h.tool("agent_reply", request=run["id"], text="测试环境。")
        ours = h.sent()[-1]["id"]
        again = bot_at(h, "@示例用户 账号用哪个？", parent_id=ours)  # it quotes our answer: a bot's, so weighed
        self.assertEqual(running(h, again)["bot_thread"], mine.id, "counted with the chain it goes on")
        h.tool("agent_reply", request=running(h, again)["id"], text="用示例账号。")
        done = bot_at(h, REPORT, parent_id=h.sent()[-1]["id"])
        time.sleep(0.5)
        self.assertEqual(runs_for(h, done), [], "its report after our answer is not answered")
        person = h.world.push(TEAM, "user_example_b", "@示例用户 那文档呢？", at_me=True, parent_id=ours)
        time.sleep(0.5)
        self.assertEqual(runs_for(h, person), [], "a person's answer to ours stays the user's")

    def test_a_bot_not_known_yet_that_answers_ours_is_asked_about_first(self):
        h = make(self, auto_reply_hourly_most=20)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, h.world.push(TEAM, "user_example_b", "@示例用户 这个接口什么时候能好？", at_me=True))
        h.tool("agent_reply", request=run["id"], text="周五。")
        ours = h.sent()[-1]["id"]
        h.world.bots["bot_example_new"] = h.world.people["bot_example_new"] = "示例新机器人"
        self.assertEqual(h.app.store.people_kinds(["bot_example_new"]), {}, "nobody said yet it is a bot")
        new = h.world.push(TEAM, "bot_example_new", "@示例用户 周五几点？", at_me=True, parent_id=ours)
        self.assertEqual(running(h, new)["asker_kind"], "bot", "the service is asked, then its rules weigh it")

    def test_a_chain_through_a_draft_i_approved_is_one_chain(self):
        h = make(self, auto_reply_hourly_most=20)
        h.app.store.autoreply_set(TEAM, True)
        mine = h.world.push(TEAM, "me", "@示例通知机器人 帮我测一下")
        msgs = [bot_at(h, "@示例用户 用哪个环境？", parent_id=mine.id)]
        for i in range(BOT_THREAD_MOST):
            r = running(h, msgs[-1])
            self.assertEqual(r["bot_thread"], mine.id)
            h.tool("agent_reply", request=r["id"], text="停一下") if i == 0 else None
            approved = h.c("actions.do", name=h.cid + "_send", request_id="approved-draft-%d" % i,
                           args={"chat": TEAM, "reply_to": msgs[-1].id, "text": "测试环境。"})
            mid = approved["message_ref"]
            wait_until(lambda: h.app.store.message(TEAM, mid), what="the approved draft stored")
            msgs.append(bot_at(h, "@示例用户 第 %d 步用哪个账号？" % (i + 2), parent_id=mid))
        time.sleep(0.5)
        self.assertEqual(runs_for(h, msgs[-1]), [], "the chain's most, followed through the user's own answers")

    def test_an_answer_to_a_bot_needs_the_mark_and_the_at_when_it_goes(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, bot_at(h))
        h.app.agent.auto_header = []  # the settings changed meanwhile: no 代答 mark now
        with self.assertRaisesRegex(HubSideError, "不再回复它"):
            h.tool("agent_reply", request=run["id"], text="用测试环境。")
        self.assertEqual(h.sent(), [])

    def test_never_a_direct_chat_or_all_and_never_without_the_mark(self):
        h = make(self, auto_reply_header="")
        h.app.store.autoreply_set(TEAM, True)
        h.app.store.autoreply_set("chat_example_dm_a", True)
        h.world.push("chat_example_dm_a", BOT, ASK, at_me=True)
        h.world.push(TEAM, BOT, "@所有人 明天要不要停机？", at_all=True)
        with self.assertLogs("openmate.agent", "INFO") as logs:
            unmarked = bot_at(h)
            wait_until(lambda: any("only with the 代答 mark" in line for line in logs.output), what="the bot left")
        self.assertEqual(runs_for(h, unmarked), [])
        person = h.world.push(TEAM, "user_example_b", "@示例用户 这个接口什么时候能好？", at_me=True)
        self.assertEqual(running(h, person)["kind"], "auto", "a person is answered as before")
        self.assertEqual(len(h.http.starts()), 1)

    def test_the_group_s_most_count_a_bot_s_too(self):
        h = make(self, auto_reply_hourly_most=1)
        h.app.store.autoreply_set(TEAM, True)
        running(h, bot_at(h))
        later = bot_at(h, "@示例用户 另一个问题？")
        time.sleep(0.5)
        self.assertEqual(runs_for(h, later), [])

    def test_a_platform_that_answers_no_bot(self):
        h = Harness(self, config={"agent": True}, platform=dataclasses.replace(openmate_feishu.platform(),
                                                                                auto_reply_bots=False))
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        h.app.store.autoreply_set(TEAM, True)
        msg = bot_at(h)
        time.sleep(0.5)
        self.assertEqual(runs_for(h, msg), [])
        footer = [s for s in page(h)["sections"] if s.get("title") == "自动代答"][0]["footer"]
        self.assertIn("私聊、机器人和 @所有人 不代答", footer)

    def test_the_page_says_bots_are_answered(self):
        h = make(self)
        footer = [s for s in page(h)["sections"] if s.get("title") == "自动代答"][0]["footer"]
        for part in ("有人或机器人 @ 你", "机器人只在它向你提问、要你确认或补充信息时才代答", "同一话题每天最多 %d 次" % BOT_THREAD_MOST,
                     "私聊和 @所有人 不代答"):
            self.assertIn(part, footer)
        self.assertIn("有人或机器人 @ 你时", act(h, "autoreply", {"auto:" + TEAM: "true"})["toast"])


class ThreadReadBackTest(unittest.TestCase):
    def test_reading_a_thread_brings_its_replies_no_push_brought(self):
        from openmate_core.backend import Message

        h = make(self)
        root = h.world.push(TEAM, "me", "@示例通知机器人 你有哪些能力？")
        wait_until(lambda: h.app.store.message(TEAM, root.id), what="the root stored")
        reply = Message(id="m_thread_card", chat_id=TEAM, position=root.position, sender_id=BOT,
                        sender_name="示例通知机器人", text="示例答复\n我可以协助你处理测试。", at=time.time(), type="CARD",
                        root_id=root.id, thread_id=root.id, parent_id=root.id, at_me=True)
        h.world.thread_only[(TEAM, root.id)] = [reply]
        out = h.tool("messages", chat=TEAM, thread=root.id)
        self.assertIn("示例通知机器人: 示例答复", out)
        self.assertIn("(id=m_thread_card 回复=%s 话题=%s)" % (root.id, root.id), out)
        row = h.app.store.message(TEAM, "m_thread_card")
        self.assertEqual((row["type"], bool(row["at_me"]), row["root_id"]), ("CARD", True, root.id))
        self.assertEqual(h.app.store.runs_in_chat(TEAM), [], "read back as history: never answered by itself")
        h.tool("messages", chat=TEAM, thread=root.id)
        self.assertEqual(len(h.world.thread_calls), 1, "a thread is read back at most every couple of minutes")

    def test_a_reading_that_says_less_keeps_the_stored_text(self):
        from openmate_core.backend import Message

        h = make(self)
        root = h.world.push(TEAM, "me", "@示例通知机器人 你有哪些能力？")
        wait_until(lambda: h.app.store.message(TEAM, root.id), what="the root stored")

        def card(mid, text, keep):
            return Message(id=mid, chat_id=TEAM, position=root.position, sender_id=BOT, sender_name="示例通知机器人",
                           text=text, at=time.time(), type="CARD", root_id=root.id, thread_id=root.id, parent_id=root.id,
                           keep_text=keep)

        h.app.ingest([card("m_card", "示例答复\n我可以协助你处理测试。", False)], live=False)
        h.app.ingest([card("m_card", "[卡片]（内容请在飞书里查看）", True)], live=True)
        self.assertEqual(h.app.store.message(TEAM, "m_card")["text"], "示例答复\n我可以协助你处理测试。",
                         "a reading without the card's body never replaces what is stored")
        h.app.ingest([card("m_card", "示例答复\n新的正文", False)], live=False)
        self.assertEqual(h.app.store.message(TEAM, "m_card")["text"], "示例答复\n新的正文", "a reading with it does")
        h.app.ingest([card("m_new", "[卡片]（内容请在飞书里查看）", True)], live=False)
        self.assertEqual(h.app.store.message(TEAM, "m_new")["text"], "[卡片]（内容请在飞书里查看）", "a new one is kept as read")

    def test_a_thread_read_back_that_failed_is_tried_again(self):
        h = make(self)
        root = h.world.push(TEAM, "me", "@示例通知机器人 你有哪些能力？")
        wait_until(lambda: h.app.store.message(TEAM, root.id), what="the root stored")
        h.world.history_fail = True
        h.tool("messages", chat=TEAM, thread=root.id)
        h.world.history_fail = False
        h.tool("messages", chat=TEAM, thread=root.id)
        self.assertEqual(len(h.world.thread_calls), 2)


if __name__ == "__main__":
    unittest.main()

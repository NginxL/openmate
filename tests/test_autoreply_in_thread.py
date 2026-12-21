"""auto_reply_in_thread (Feishu, off by default): 自动代答 in an ordinary group answers in a thread. An @ in the main
stream is answered in a thread opened on it, its direct reply and its approved draft alike (the card says so); an @
in a thread goes back to that thread alone, never also to the main stream. Off, everything goes where it went before;
a direct chat, a thread-first group, a document's comment, a 「！」 request and agent_reply_in_thread are not touched."""

import _runtmp  # noqa: F401
import unittest
from unittest.mock import patch

from harness import CID, HubSideError, wait_until
from openmate_core.agent import AUTO_THREAD_META
from openmate_core.backend import Chat
from test_agent import ask, running
from test_autoreply import TEAM, make
from test_docreply import doc_run, make as make_doc, mention
from test_wechat_platform import wechat

ASKER = "user_example_b"


def at_me(h, text="@示例用户 能承诺周五上线吗？", **where):
    """An @ of the user in the team group, read where it shows (Feishu reads every group message's placement)."""
    h.app.store.autoreply_set(TEAM, True)
    where.setdefault("placement", "chat")
    msg = h.world.push(TEAM, ASKER, text, at_me=True, **where)
    return msg, running(h, msg)


def thread_root(h):
    return h.world.push(TEAM, "user_example_a", "发布计划", placement="chat")


def card(h, msg, text="周五可以上线。"):
    args = {"chat": TEAM, "reply_to": msg.id, "at": [ASKER], "text": text}
    return args, h.c("actions.describe", name=CID + "_send", args=args)["summary"]


def place(sent):
    return sent["reply_to"], sent["root"], sent["to_chat"]


def prompt(h):
    return h.http.starts()[-1]["body"]["prompt"]


class OffAsBeforeTest(unittest.TestCase):
    """Not turned on (the default): where every 代答 went before, its words to the Agent and its card unchanged."""

    def test_main_stream_at(self):
        h = make(self)
        self.assertIs(h.app.agent.auto_in_thread, False)
        msg, run = at_me(h)
        self.assertNotIn("auto_thread", run)
        self.assertIn("回复会以我的身份发到群里，引用对方那条消息", prompt(h))
        self.assertIn("我批准才以我的身份发出，拒绝就不发", prompt(h))
        h.tool("agent_reply", request=run["id"], text="周五可以上线。")
        self.assertEqual(place(h.sent()[-1]), (msg.id, msg.id, False), "a direct reply opened a thread on it")

    def test_main_stream_draft(self):
        h = make(self)
        msg, _ = at_me(h)
        args, summary = card(h, msg)
        self.assertNotIn("开话题", summary)
        self.assertIn("回复 示例同事乙：“@示例用户 能承诺周五上线吗？”", summary)
        h.c("actions.do", name=CID + "_send", request_id="draft-off", args=args)
        self.assertEqual(place(h.sent()[-1]), (msg.id, None, False), "an approved draft quoted it in the main stream")

    def test_at_in_a_thread(self):
        for placement in ("thread", "thread_chat"):
            with self.subTest(placement=placement):
                h = make(self)
                root = thread_root(h)
                msg, run = at_me(h, root_id=root.id, thread_id=root.id, placement=placement)
                h.tool("agent_reply", request=run["id"], text="周五可以上线。")
                self.assertEqual(place(h.sent()[-1]), (msg.id, root.id, False))
                other, _ = at_me(h, "@示例用户 那周六呢？", root_id=root.id, thread_id=root.id, placement=placement)
                args, _ = card(h, other, "周六不行。")
                h.c("actions.do", name=CID + "_send", request_id="draft-" + placement, args=args)
                self.assertEqual(place(h.sent()[-1]), (other.id, root.id, False))


class InThreadTest(unittest.TestCase):
    def test_main_stream_at_is_answered_in_a_thread_opened_on_it(self):
        h = make(self, auto_reply_in_thread=True)
        msg, run = at_me(h)
        self.assertIs(run["auto_thread"], True)
        words = prompt(h)
        self.assertIn("回复会以我的身份在对方那条消息下开一个话题发出，不发到群主界面，开头自动 @ 对方", words)
        self.assertIn("我批准才以我的身份发出（在对方那条消息下开话题回复），拒绝就不发", words)
        self.assertNotIn("引用对方那条消息", words)
        h.tool("agent_reply", request=run["id"], text="周五可以上线。")
        sent = h.sent()[-1]
        self.assertEqual(place(sent), (msg.id, msg.id, False))
        # the rest of an automatic reply as before: the @ of the asker and the AI mark
        self.assertEqual(sent["mentions"], [(ASKER, "示例同事乙", 0)])
        self.assertTrue(sent["text"].startswith("@示例同事乙 周五可以上线。"), sent["text"])
        self.assertIn("🤖 AI 代答", sent["text"])

    def test_main_stream_draft_goes_in_a_thread_opened_on_the_at(self):
        h = make(self, auto_reply_in_thread=True)
        msg, run = at_me(h)
        args, summary = card(h, msg)
        self.assertIn("在这条消息下开话题回复 示例同事乙：“@示例用户 能承诺周五上线吗？”", summary)
        self.assertNotIn("\n回复 示例同事乙", summary)
        self.assertEqual(h.sent(), [])
        h.c("actions.do", name=CID + "_send", request_id="draft-on", args=args)
        sent = h.sent()[-1]
        self.assertEqual(place(sent), (msg.id, msg.id, False))
        self.assertEqual(sent["mentions"], [(ASKER, "示例同事乙", 0)])
        # still one answer to the @: the run replies no more, the same approval sends nothing again
        with self.assertRaisesRegex(HubSideError, "起草的回复已经批准发出"):
            h.tool("agent_reply", request=run["id"], text="周五可以上线。")
        h.c("actions.do", name=CID + "_send", request_id="draft-on", args=args)
        self.assertEqual(len([s for s in h.sent() if s["reply_to"] == msg.id]), 1)

    def test_at_in_a_thread_goes_back_there_alone(self):
        for placement in ("thread", "thread_chat"):
            with self.subTest(placement=placement):
                h = make(self, auto_reply_in_thread=True)
                root = thread_root(h)
                msg, run = at_me(h, root_id=root.id, thread_id=root.id, placement=placement)
                words = prompt(h)
                self.assertIn("回复会以我的身份发到对方所在的这个话题里，只发在话题里", words)
                self.assertIn("我批准才以我的身份发出（发到对方所在的话题里）", words)
                h.tool("agent_reply", request=run["id"], text="周五可以上线。")
                self.assertEqual(place(h.sent()[-1]), (msg.id, root.id, False), "never also in the main stream")
                other, _ = at_me(h, "@示例用户 那周六呢？", root_id=root.id, thread_id=root.id, placement=placement)
                args, summary = card(h, other, "周六不行。")
                self.assertNotIn("开话题", summary)
                h.c("actions.do", name=CID + "_send", request_id="draft-" + placement, args=args)
                self.assertEqual(place(h.sent()[-1]), (other.id, root.id, False))

    def test_an_approval_goes_where_its_card_said_after_the_run_was_pruned(self):
        h = make(self, auto_reply_in_thread=True)
        msg, _ = at_me(h)
        args, summary = card(h, msg)
        self.assertIn("在这条消息下开话题回复", summary)
        h.app.store._tx(lambda db: db.execute("DELETE FROM runs"), count=False)  # pruned (the 200 kept at most)
        h.c("actions.do", name=CID + "_send", request_id="draft-pruned", args=args)
        self.assertEqual(place(h.sent()[-1]), (msg.id, msg.id, False))

    def test_only_a_card_shown_is_remembered_and_only_for_its_draft(self):
        h = make(self, auto_reply_in_thread=True)
        h.app.backend.reports_recalls = True
        msg, _ = at_me(h)
        with patch.object(h.app.backend, "message_gone", return_value=True):  # recalled: the card is never shown
            with self.assertRaisesRegex(HubSideError, "已撤回"):
                card(h, msg)
        self.assertEqual(h.app.store.meta_get(AUTO_THREAD_META), "", "a card refused leaves nothing behind")
        other, _ = at_me(h, "@示例用户 那周六呢？")
        card(h, other)
        self.assertNotEqual(h.app.store.meta_get(AUTO_THREAD_META), "")
        # its run pruned and the @'s answer no draft's (nobody holds it): a send quoting it is no draft of it
        h.app.store._tx(lambda db: db.execute("DELETE FROM runs"), count=False)
        h.app.store._tx(lambda db: db.execute("DELETE FROM auto_answers"), count=False)
        args = {"chat": TEAM, "reply_to": other.id, "text": "周六也行。"}
        self.assertNotIn("开话题", h.c("actions.describe", name=CID + "_send", args=args)["summary"])
        h.c("actions.do", name=CID + "_send", request_id="not-a-draft", args=args)
        self.assertEqual(place(h.sent()[-1]), (other.id, None, False))

    def test_an_account_switch_forgets_the_cards(self):
        h = make(self, auto_reply_in_thread=True)
        msg, _ = at_me(h)
        card(h, msg)
        self.assertNotEqual(h.app.store.meta_get(AUTO_THREAD_META), "")
        h.app.store.wipe_account_data("user_example_other")
        self.assertEqual(h.app.store.meta_get(AUTO_THREAD_META), "")

    def test_the_place_is_the_one_set_when_the_at_came(self):
        h = make(self)
        msg, run = at_me(h)
        h.app.agent.auto_in_thread = True  # turned on after the @ came: that run and its card as before
        args, summary = card(h, msg)
        self.assertNotIn("开话题", summary)
        h.c("actions.do", name=CID + "_send", request_id="draft-late", args=args)
        self.assertEqual(place(h.sent()[-1]), (msg.id, None, False))


class OthersUnchangedTest(unittest.TestCase):
    """Turned on: what is not an ordinary group's 自动代答 goes where it went."""

    def test_a_bang_request_follows_its_own_setting(self):
        for in_thread in (False, True):
            with self.subTest(agent_reply_in_thread=in_thread):
                h = make(self, auto_reply_in_thread=True, agent_reply_in_thread=in_thread)
                msg = ask(h, "！看下这个报错", placement="chat")
                run = running(h, msg)
                self.assertNotIn("auto_thread", run)
                h.tool("agent_reply", request=run["id"], text="看过了。")
                sent = [s for s in h.sent() if s["reply_to"] == msg.id and "看过了" in s["text"]][-1]
                # quoting it in the main stream, or a thread opened on it with agent_reply_in_thread
                self.assertEqual(place(sent), (msg.id, msg.id if in_thread else None, False))

    def test_a_direct_chat(self):
        h = make(self, auto_reply_in_thread=True)
        h.app.store.autoreply_set("chat_example_dm_a", True)  # even if a direct chat got marked somehow
        dm = h.world.push("chat_example_dm_a", "user_example_a", "在吗？", at_me=True)
        wait_until(lambda: h.app.store.message("chat_example_dm_a", dm.id), what="stored")
        self.assertEqual(h.app.store.runs_for_request("chat_example_dm_a", dm.id), [], "never answered")
        args = {"chat": "chat_example_dm_a", "reply_to": dm.id, "text": "在的。"}
        self.assertNotIn("开话题", h.c("actions.describe", name=CID + "_send", args=args)["summary"])
        h.c("actions.do", name=CID + "_send", request_id="dm", args=args)
        self.assertEqual(place(h.sent()[-1]), (dm.id, None, False))

    def test_a_manual_send_quoting_a_message_is_not_a_draft(self):
        h = make(self, auto_reply_in_thread=True)
        other = h.world.push(TEAM, "user_example_a", "大家看下这个方案", placement="chat")
        args = {"chat": TEAM, "reply_to": other.id, "text": "看过了。"}
        summary = h.c("actions.describe", name=CID + "_send", args=args)["summary"]
        self.assertNotIn("开话题", summary)
        h.c("actions.do", name=CID + "_send", request_id="manual", args=args)
        self.assertEqual(place(h.sent()[-1]), (other.id, None, False))

    def test_a_thread_first_group(self):
        h = make(self, auto_reply_in_thread=True)
        h.app.store.upsert_chat(Chat(TEAM, "group", "示例项目群", topic=True))
        msg, run = at_me(h, placement="")  # a topic's first message: Feishu reads no placement there
        self.assertNotIn("auto_thread", run)
        self.assertIn("引用对方那条消息", prompt(h))
        h.tool("agent_reply", request=run["id"], text="周五可以上线。")
        self.assertEqual(place(h.sent()[-1]), (msg.id, msg.id, False))
        reply, run = at_me(h, "@示例用户 那周六呢？", root_id=msg.id, thread_id=msg.id, placement="thread")
        h.tool("agent_reply", request=run["id"], text="周六不行。")
        self.assertEqual(place(h.sent()[-1]), (reply.id, msg.id, False), "back in its topic, as before")

    def test_a_documents_comment(self):
        h = make_doc(self, auto_reply_in_thread=True)
        mention(h)
        run = doc_run(h)
        self.assertNotIn("auto_thread", run)
        h.tool("agent_reply", request=run["id"], text="口径不用改。")
        wait_until(lambda: h.world.doc_replies, what="the comment's reply")
        self.assertEqual(h.sent(), [], "in the comment, nothing in a chat")

    def test_wechat_has_no_such_setting(self):
        h = wechat(self, auto_reply_in_thread=True)
        self.assertIs(h.app.agent.auto_in_thread, False)


if __name__ == "__main__":
    unittest.main()

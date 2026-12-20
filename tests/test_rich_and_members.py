"""A formatted message on the thread page as safe Markdown (format: markdown) while everything else reads its text; a
rich text's (POST's) title line before /agent, and its pictures handed to the conversation with the request; the
members tool (matefeishu_members) and the send tool's @ of a bot it names; WeChat as before."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import base64
import os
import sys
import time
import unittest

from harness import ROOT, HubSideError, wait_until
from test_agent import agent, ask, run_of, started

from openmate_core.backend import Media

sys.path.insert(0, os.path.join(ROOT, "extensions", "openmate-wechat"))
import openmate_wechat  # noqa: E402

TEAM = "chat_example_team"
MD = "**周报**\n\n本周 **完成** 了"


class ThreadPageTest(unittest.TestCase):
    def test_formatted_shows_as_markdown_the_rest_as_text(self):
        h = agent(self, agent=False)
        fm = h.world.push(TEAM, "user_example_a", "周报\n本周 完成 了", type="POST", markdown=MD)
        plain = h.world.push(TEAM, "user_example_b", "普通的一句")
        wait_until(lambda: h.app.store.message(TEAM, plain.id), what="kept")
        msgs = {m["id"]: m for m in h.c("thread.page", thread=TEAM, limit=50)["messages"]}
        self.assertEqual((msgs[fm.id]["text"], msgs[fm.id]["format"]), (MD, "markdown"))
        self.assertEqual(msgs[plain.id]["text"], "普通的一句")
        self.assertNotIn("format", msgs[plain.id])
        # everything else reads the plain text: the tools, the archive
        self.assertIn("本周 完成 了", h.tool("messages", chat=TEAM))
        self.assertNotIn("**", h.tool("messages", chat=TEAM))
        batch = h.c("archive.changes", cursor="", limit=100)
        texts = [m["text"] for b in batch["batches"] for m in b["messages"] if m["id"] == fm.id]
        self.assertEqual(texts, ["周报\n本周 完成 了"])

    def test_an_edit_without_formatting_drops_it(self):
        h = agent(self, agent=False)
        fm = h.world.push(TEAM, "user_example_a", "周报\n本周 完成 了", type="POST", markdown=MD)
        wait_until(lambda: h.app.store.markdowns(TEAM, [fm.id]), what="kept")
        from openmate_core.backend import Message
        again = Message(id=fm.id, chat_id=TEAM, position=fm.position, sender_id=fm.sender_id, type="POST",
                        text="改成了普通文字", at=fm.at)
        h.app.store.add_messages([again], from_history=True)
        self.assertEqual(h.app.store.markdowns(TEAM, [fm.id]), {})


class PostAgentTest(unittest.TestCase):
    def test_a_title_line_before_the_prefix(self):
        h = agent(self)
        m = ask(h, "周报\n/agent 帮我看下", type="POST", title="周报")
        body = started(h)["body"]
        self.assertTrue(body["prompt"].endswith("\n帮我看下"), body["prompt"][-80:])
        self.assertEqual(run_of(h, m)["request_text"], "帮我看下")

    def test_the_title_is_matched_as_written_and_code_counts(self):
        h = agent(self)
        ask(h, "周报 \n/agent 帮我看下", type="POST", title="周报 ")  # a title with a space at its end
        wait_until(lambda: h.http.starts(), what="started")
        h2 = agent(self)
        # the code block before the paragraph shows first (the text leaves code out): no request
        ask(h2, "周报\n/agent 帮我看下", type="POST", title="周报",
            text_after_mentions="周报\nprint(1)\n/agent 帮我看下")
        time.sleep(0.4)
        self.assertEqual(h2.http.starts(), [])

    def test_its_pictures_are_kept_for_a_resume(self):
        h = agent(self, agent=False)
        run = {"id": "omr_resume_test"}  # (no start of its own: nothing else reads or drops its pictures)
        row = {"type": "POST", "media": [{"kind": "image", "ref": "img:1"}, {"kind": "image", "ref": "img:2"}]}
        first = h.app.agent._request_images(run, row)
        self.assertEqual(len(first), 2)
        again = h.app.agent._request_images(run, {"type": "POST", "media": [{"kind": "image", "ref": "fail:not_found"}]})
        self.assertEqual(first, again, "the same pictures, however a second fetch would go")
        h.app.agent._drop_request_images(run["id"])
        none = {"id": "omr_none_test"}
        self.assertEqual(h.app.agent._request_images(none, {"type": "POST", "media": [{"kind": "image", "ref": "fail:x"}]}), [])
        self.assertEqual(h.app.agent._request_images(none, row), [], "none kept is kept too: a resume sends none")

    def test_quoted_and_topic_first_pictures_follow_its_own(self):
        """Feishu (larkx #1993): the request's own pictures first, then the quoted message's, then the topic's first
        message's: four distinct ones at most, each at most REQUEST_IMAGE_MOST; one that cannot be fetched is skipped
        and the words still go; a message the store does not have is read by its id."""
        h = agent(self)
        fetched = []
        media = h.app.backend.media

        def recording(ref, most):
            fetched.append((ref, most))
            return media(ref, most)

        h.app.backend.media = recording
        root = h.world.push(TEAM, "user_example_a", "话题第一条", type="POST",
                            media=[Media("image", ref="img:root1"), Media("image", ref="img:shared")])
        quoted = h.world.push(TEAM, "user_example_b", "[图片]", type="IMAGE", root_id=root.id,
                              media=[Media("image", ref="fail:not_found"), Media("image", ref="img:quoted")])
        wait_until(lambda: h.app.store.message(TEAM, quoted.id), what="kept")
        ask(h, "/agent 看下这几张图", type="POST", root_id=root.id, parent_id=quoted.id,
            media=[Media("image", ref="img:own"), Media("image", ref="img:shared")])
        body = started(h)["body"]
        self.assertEqual([r for r, _ in fetched], ["img:own", "img:shared", "fail:not_found", "img:quoted", "img:root1"])
        self.assertEqual({most for _, most in fetched}, {3 << 20})
        self.assertEqual(len(body.get("images") or []), 4, "own, shared (once), quoted, the topic's first")
        self.assertTrue(body["prompt"].endswith("看下这几张图"), body["prompt"][-40:])

        # a plain-text request quoting a picture: the quoted one only; one the store lacks is read by its id
        h2 = agent(self)
        from openmate_core.backend import Message
        away = Message(id="m_not_kept", chat_id=TEAM, position=1, sender_id="user_example_a", type="IMAGE",
                       text="[图片]", at=time.time() - 60, media=[Media("image", ref="img:far")])
        other = Message(id="m_other_chat", chat_id="chat_example_chatter", position=1, sender_id="user_example_a",
                        type="IMAGE", text="[图片]", at=time.time() - 60, media=[Media("image", ref="img:leak")])
        h2.app.backend.quoted_message = lambda chat, mid: {"m_not_kept": away, "m_other_chat": other}.get(mid)
        ask(h2, "/agent 这张图是什么", parent_id="m_not_kept")
        self.assertEqual(len(started(h2)["body"].get("images") or []), 1)
        ask(h2, "/agent 那这张呢", parent_id="m_other_chat")
        self.assertNotIn("images", started(h2, 2)["body"], "a message of another chat is never read")

    def test_a_download_that_fails_leaves_the_words(self):
        h = agent(self)
        quoted = h.world.push(TEAM, "user_example_b", "[图片]", type="IMAGE", media=[Media("image", ref="fail:unreachable")])
        wait_until(lambda: h.app.store.message(TEAM, quoted.id), what="kept")
        ask(h, "/agent 看下这张", parent_id=quoted.id)
        body = started(h)["body"]
        self.assertNotIn("images", body)
        self.assertTrue(body["prompt"].endswith("看下这张"))

    def test_wechat_hands_over_the_request_s_own_pictures_only(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        quoted = h.world.push(TEAM, "user_example_b", "[图片]", type="IMAGE", media=[Media("image", ref="img:quoted")])
        wait_until(lambda: h.app.store.message(TEAM, quoted.id), what="kept")
        ask(h, "/agent 看下这张", parent_id=quoted.id)
        self.assertNotIn("images", started(h)["body"])

    def test_no_title_no_second_line(self):
        h = agent(self)
        ask(h, "先说一句\n/agent 帮我看下", type="POST")  # a second paragraph is no request without a title
        time.sleep(0.4)
        self.assertEqual(h.http.starts(), [])

    def test_its_pictures_go_with_it_at_most_four(self):
        h = agent(self)
        pics = [Media("image", ref="img:%d" % i) for i in range(6)] + [Media("image", ref="fail:not_found")]
        ask(h, "/agent 看看这些图", type="POST", media=[pics[-1]] + pics)
        body = started(h)["body"]
        imgs = body.get("images") or []
        self.assertEqual(len(imgs), 4)  # one that could not be fetched left out, then the first four
        self.assertEqual(imgs[0]["mime"], "image/png")
        self.assertTrue(base64.b64decode(imgs[0]["data"]).startswith(b"\x89PNG"))

    def test_a_text_request_carries_no_images(self):
        h = agent(self)
        ask(h, "/agent 帮我看下")
        self.assertNotIn("images", started(h)["body"])


class MembersTest(unittest.TestCase):
    def setUp(self):
        self.h = agent(self, agent=False)
        self.h.world.members[TEAM] = [
            {"id": "8001", "name": "构建机器人", "real_name": "构建机器人", "kind": "bot"},
            {"id": "user_example_b", "name": "小乙", "real_name": "示例同事乙", "kind": "user"}]

    def test_lists_people_and_bots_with_ids(self):
        out = self.h.tool("members", chat=TEAM)
        self.assertIn("2 个成员，其中机器人 1 个", out)
        self.assertIn("- 构建机器人（机器人，id=8001）", out)
        self.assertIn("- 小乙（成员，id=user_example_b，本名 示例同事乙）", out)
        self.assertIn("构建机器人", self.h.tool("members", chat=TEAM, query="机器"))
        self.assertNotIn("小乙", self.h.tool("members", chat=TEAM, query="机器"))
        with self.assertRaises(HubSideError):
            self.h.tool("members", chat="chat_unknown")

    def test_the_send_tool_ats_a_bot_the_list_names(self):
        a = {"chat": TEAM, "text": "@构建机器人 重新跑一下", "at": ["8001"]}
        card = self.h.c("actions.describe", name="matefeishu_send", args=a)
        self.assertIn("构建机器人", card["summary"])
        self.h.c("actions.do", name="matefeishu_send", args=a, request_id="r-bot")
        self.assertEqual(self.h.sent()[-1]["mentions"], [("8001", "构建机器人", 0)])

    def test_verify(self):
        from openmate_feishu import members

        self.assertEqual(members.verify(self.h.app, TEAM, [{"id": "8001", "name": "构建机器人"}]), [("8001", "构建机器人")])
        self.assertEqual(members.verify(self.h.app, TEAM, [{"id": "user_example_b", "name": "示例同事乙"}]),
                         [("user_example_b", "示例同事乙")])  # their own name too
        for wrong in ([{"id": "9999", "name": "谁"}], [{"id": "8001", "name": "别的名字"}]):
            with self.assertRaises(members.MembersError):
                members.verify(self.h.app, TEAM, wrong)


class WeChatTest(unittest.TestCase):
    def test_no_members_tool_no_markdown(self):
        from harness import Harness

        h = Harness(self, platform=openmate_wechat.platform())
        h.sign_in()
        self.assertNotIn("matewechat_members", [t["name"] for t in h.c("tools.list")["tools"]])
        with self.assertRaises(HubSideError):
            h.c("tools.call", name="matewechat_members", args={"chat": TEAM})

if __name__ == "__main__":
    unittest.main()

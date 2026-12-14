"""An Inbox thing not answered yet carries its newest message's full text as last_text (larkx #1774), at most 4000
characters, for the hub's watch rules (they matched the title and the 200-character preview only). Only the newest
message's, never a private chat's, never on a thing the user answered. Feishu only: WeChat's things are as before."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import unittest

from harness import Harness, wait_until

DM, TEAM = "chat_example_dm_a", "chat_example_chatter"
KEY = "https://example.com/merge_requests/4242"


def thing(h, thread=DM):
    return next((t for t in h.c("inbox.collect")["things"] if t["thread"] == thread), None)


def ready(test, **config):
    h = Harness(test, config=config) if config else Harness(test)
    h.sign_in()
    wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
    return h


def newest(h, text, thread=DM, **kw):
    m = h.world.push(thread, "user_example_a", text, **kw)
    return wait_until(lambda: (lambda t: t if t and t["last"] == m.id else None)(thing(h, thread)), what="the thing")


class LastTextTest(unittest.TestCase):
    def test_a_keyword_past_the_preview_is_in_last_text(self):
        h = ready(self)
        text = "x" * 300 + "\n" + KEY
        t = newest(h, text)
        self.assertEqual(t["last_text"], text)
        self.assertNotIn(KEY, t["preview"])
        self.assertLessEqual(len(t["preview"]), 200)

    def test_it_is_cut_to_4000_characters(self):
        h = ready(self)
        t = newest(h, "头" + "y" * 5000)
        self.assertEqual(len(t["last_text"]), 4000)
        self.assertTrue(t["last_text"].startswith("头yyy"))

    def test_only_the_newest_message(self):
        h = ready(self)
        newest(h, "早先的一条 " + KEY)
        t = newest(h, "后来的一条")
        self.assertEqual(t["last_text"], "后来的一条")
        self.assertIn(KEY, t["context"], "the older one stays in the context only")

    def test_a_group_message_without_an_at_has_it_too(self):
        h = ready(self)
        t = newest(h, "群里随口一句 " + KEY, thread=TEAM)
        self.assertEqual(t.get("tier"), "noise")
        self.assertEqual(t["last_text"], "群里随口一句 " + KEY)

    def test_a_thing_i_answered_has_none(self):
        h = ready(self)
        newest(h, "请看 " + KEY)
        h.world.push(DM, "me", "好的")
        t = wait_until(lambda: (lambda x: x if x and x.get("done") == "replied" else None)(thing(h)), what="replied")
        self.assertNotIn("last_text", t)

    def test_a_private_chat_never_has_it(self):
        h = ready(self, inbox_private_dms=[DM])
        from openmate_core import views
        t = newest(h, "私下说的 " + KEY)
        self.assertEqual(t["preview"], views.PRIVATE_PREVIEW)
        self.assertNotIn("last_text", t)
        self.assertNotIn(KEY, str(t))

    def test_the_function_adds_nothing_unless_asked(self):
        from openmate_core import views
        chat = {"id": "c", "kind": "dm", "name": "甲"}
        rows = [{"id": "m1", "chat_id": "c", "text": "你好 " + KEY, "at": 1700000000.0, "sender_id": "u", "type": "text"}]
        kw = dict(platform="飞书", tz=None, me="我", rules="", can_reply=False, now=1700000100.0)
        self.assertNotIn("last_text", views.inbox_thing(chat, rows, **kw))
        self.assertEqual(views.inbox_thing(chat, rows, last_text=True, **kw)["last_text"], "你好 " + KEY)
        self.assertNotIn("last_text", views.inbox_thing(chat, rows, last_text=True, private=True, **kw))
        blank = [dict(rows[0], text="", media=[{"kind": "image"}])]
        self.assertNotIn("last_text", views.inbox_thing(chat, blank, last_text=True, **kw), "a picture has no words")


class WechatLastTextTest(unittest.TestCase):
    def test_wechat_s_things_carry_none(self):
        from test_wechat_platform import wechat
        h = wechat(self)
        t = newest(h, "x" * 300 + KEY)
        self.assertNotIn("last_text", t)
        self.assertFalse(h.app.platform.inbox_last_text)


if __name__ == "__main__":
    unittest.main()

"""matefeishu_send and matefeishu_send_dm carry a picture (larkx #1449): a local PNG or JPEG in a temporary directory,
shown on the confirmation card with its SHA-256, sent after the text only as the card showed it. WeChat's send tools
take none (Platform.send_tool_images)."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import hashlib
import os
import shutil
import tempfile
import unittest

from harness import CID, Harness, HubSideError, wait_until
from test_agent_image import JPG, PNG

TEAM = "chat_example_team"


class SendToolImageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="openmate-send-image-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.h = Harness(self)
        self.h.world.images_ok = True
        self.h.sign_in()
        wait_until(lambda: self.h.app._catchup_done.is_set(), what="catch-up")

    def picture(self, data=PNG, name="flow.png"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def describe(self, name, args):
        return self.h.c("actions.describe", name=CID + "_" + name, args=args)["summary"]

    def do(self, name, args, rid):
        return self.h.c("actions.do", name=CID + "_" + name, args=args, request_id=rid)

    def test_the_tools_offer_image(self):
        tools = {t["name"]: t for t in self.h.c("actions.list")["tools"]}
        for name in ("send", "send_dm"):
            self.assertIn("image", tools[CID + "_" + name]["input_schema"]["properties"], name)

    def test_the_card_names_the_picture_and_the_send_carries_it(self):
        path = self.picture()
        args = {"chat": TEAM, "text": "流程图见下", "image": path}
        card = self.describe("send", args)
        self.assertIn("flow.png", card)
        self.assertIn(hashlib.sha256(PNG).hexdigest()[:16], card)
        out = self.do("send", args, "req-img-1")
        self.assertIn("图片也发出了", str(out))
        self.assertEqual(self.h.sent()[-1]["text"], "流程图见下")
        self.assertEqual(len(self.h.world.images), 1)
        self.assertEqual(self.h.world.images[0]["chat"], TEAM)

    def test_a_picture_changed_after_the_card_sends_nothing(self):
        path = self.picture()
        args = {"chat": TEAM, "text": "看图", "image": path}
        self.describe("send", args)
        self.picture(JPG)  # the same path, other bytes
        sent = len(self.h.sent())
        with self.assertRaises(HubSideError) as e:
            self.do("send", args, "req-img-2")
        self.assertIn("变了", e.exception.message)
        self.assertEqual(len(self.h.sent()), sent, "not even the text")
        self.assertEqual(self.h.world.images, [])

    def test_a_picture_never_shown_on_a_card_is_not_sent(self):
        args = {"chat": TEAM, "text": "看图", "image": self.picture()}
        with self.assertRaises(HubSideError):
            self.do("send", args, "req-img-3")
        self.assertEqual(self.h.world.images, [])

    def test_outside_a_temporary_directory_is_refused_on_the_card(self):
        with self.assertRaises(HubSideError) as e:
            self.describe("send", {"chat": TEAM, "text": "看图", "image": "/etc/hosts"})
        self.assertIn("/tmp", e.exception.message)

    def test_a_direct_message_with_a_picture(self):
        path = self.picture()
        args = {"user": "user_example_a", "text": "给你", "image": path}
        self.assertIn("flow.png", self.describe("send_dm", args))
        self.do("send_dm", args, "req-img-4")
        self.assertEqual(len(self.h.world.images), 1)

    def test_two_cards_two_pictures_at_one_path_send_neither(self):
        path = self.picture()
        a = {"chat": TEAM, "text": "看图 A", "image": path}
        self.describe("send", a)
        self.picture(JPG)
        self.describe("send", {"chat": TEAM, "text": "看图 B", "image": path})  # another card, another picture
        with self.assertRaises(HubSideError) as e:
            self.do("send", a, "req-img-5")  # A approved: which picture A showed is not known any more
        self.assertIn("分不清", e.exception.message)
        self.assertEqual(self.h.world.images, [])

    def test_a_restart_between_two_cards_forgets_neither(self):
        path = self.picture()
        a = {"chat": TEAM, "text": "看图 A", "image": path}
        self.describe("send", a)
        self.h = self.h.restart()
        self.h.sign_in()
        wait_until(lambda: self.h.app._catchup_done.is_set(), what="catch-up")
        self.picture(JPG)
        self.describe("send", {"chat": TEAM, "text": "看图 B", "image": path})
        with self.assertRaises(HubSideError) as e:
            self.do("send", a, "req-img-7")
        self.assertIn("分不清", e.exception.message)
        self.assertEqual(self.h.world.images, [])

    def test_an_uncertain_picture_is_said_so(self):
        path = self.picture()
        a = {"chat": TEAM, "text": "看图", "image": path}
        self.describe("send", a)
        self.h.world.image_fail = "uncertain"
        out = str(self.do("send", a, "req-img-6"))
        self.assertIn("不确定", out)
        self.assertNotIn("没有发出", out)

    def test_wechat_ignores_an_image_as_before(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        h.world.images_ok = True
        a = {"chat": "chat_example_team", "text": "只发文字", "image": self.picture()}
        h.c("actions.describe", name="matewechat_send", args=a)
        h.c("actions.do", name="matewechat_send", args=a, request_id="req-img-w")
        self.assertEqual(h.sent()[-1]["text"], "只发文字")
        self.assertEqual(h.world.images, [])

    def test_wechat_s_tools_take_no_picture(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        h.world.images_ok = True
        tools = {t["name"]: t for t in h.c("actions.list")["tools"]}
        for t in tools.values():
            if t["name"].endswith("_send") or t["name"].endswith("_send_dm"):
                self.assertNotIn("image", t["input_schema"]["properties"], t["name"])


if __name__ == "__main__":
    unittest.main()

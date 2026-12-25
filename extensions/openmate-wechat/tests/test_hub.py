"""The WeChat backend through an AgentWechat hub (hub.py) against a fake hub: signing in there, what reaches the core
(live only; our own echo never; the user's desktop typing as their own), sends (key, quote, @, outcomes), reads made
in the desktop app, a gap the event log no longer covers, media, groups left, and the account signed out there."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import datetime
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
EXT = os.path.dirname(HERE)
ROOT = os.path.dirname(os.path.dirname(EXT))
for p in (os.path.join(ROOT, "core"), os.path.join(ROOT, "tests"), EXT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

from fake_hub import FakeHub  # noqa: E402
from harness import Harness  # noqa: E402
from openmate_core.backend import BackendError, SendRejected, UncertainWriteError  # noqa: E402
from openmate_wechat import platform  # noqa: E402
from openmate_wechat import backend as wb  # noqa: E402
from openmate_wechat import hub as wh  # noqa: E402

GROUP = "123@chatroom"


def wait_until(cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


class FrameCodeTest(unittest.TestCase):
    def test_only_the_code_of_an_error_frame_is_kept(self):
        self.assertEqual(wh.frame_code('{"error":{"code":"event_cursor_expired","detail":"key k3y-0f-16-chars!"}}'),
                         "event_cursor_expired")
        self.assertEqual(wh.frame_code('{"error":{"code":"k3y 0f text"}}'), "unknown")
        self.assertEqual(wh.frame_code('{"error":{"code":"abcdefghijklmnopqrst"}}'), "unknown")  # a lowercase key
        self.assertEqual(wh.frame_code('{"error":"plain words"}'), "unknown")
        self.assertEqual(wh.frame_code("not json at all"), "unreadable")


class Base(unittest.TestCase):
    def setUp(self):
        wb.BUSINESS.clear()
        wb.PERSONS.clear()
        self.dir = tempfile.mkdtemp(prefix="matewechat-hub-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.hub = FakeHub()
        self.addCleanup(self.hub.close)
        self.history, self.done, self.gone = [], [], []
        self._saved = (wb.GROUPS_SPACING, wb.GROUP_NAME_PAUSE)
        wb.GROUPS_SPACING, wb.GROUP_NAME_PAUSE = 0.0, 0.0
        self.addCleanup(self._restore)

    def _restore(self):
        wb.GROUPS_SPACING, wb.GROUP_NAME_PAUSE = self._saved

    def backend(self, token=None, url=None, data="data"):
        b = wb.WeChatBackend(None, os.path.join(self.dir, data), hub_url=url or self.hub.url)
        b.secrets = {"hub_token": self.hub.token if token is None else token}
        b.on_history = self.history.extend
        b.on_chats_done = self.done.append
        b.on_chat_gone = self.gone.append
        self.addCleanup(b.close)
        return b

    def signed_in(self):
        b = self.backend()
        b.login_direct()
        return b

    def listen(self, b, on_recalled=None):
        got, links = [], []
        stop = threading.Event()
        err = []

        def run():
            try:
                on_link = lambda s, r: links.append((s, r))
                if on_recalled is None:
                    b.listen(got.append, on_link, stop)
                else:
                    b.listen_with_recall(got.append, on_link, stop, on_recalled)
            except Exception as e:  # noqa: BLE001
                err.append(e)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(stop.set)
        self.assertTrue(wait_until(lambda: ("up", "") in links), (links, err))
        return got, links, stop, err


class SignInTest(Base):
    def test_signed_in_there_is_signed_in_here(self):
        b = self.backend()
        done = b.login_direct()
        self.assertEqual((done.account.id, done.account.name), ("wxid_me", "我自己"))
        self.assertEqual(done.credentials, {"v": 1, "hub": True, "account": "wxid_me"})
        # nothing to scan, nothing of WeChat's sign-in kept here
        self.assertFalse(any("login" in r[1] for r in self.hub.requests))

    def test_not_signed_in_there_says_where_to(self):
        self.hub.authenticated = False
        with self.assertRaises(BackendError) as e:
            self.backend().login_direct()
        self.assertIn("AgentWechat 桌面端扫码", e.exception.message)
        self.assertNotEqual(e.exception.kind, "expired")

    def test_restore_waits_for_the_hub_instead_of_expiring(self):
        self.hub.authenticated = False
        b = self.backend()
        with self.assertRaises(BackendError) as e:
            b.restore({"v": 1, "state": {"old": "qr sign-in"}})
        self.assertNotIsInstance(e.exception, wb.CredentialsExpired)
        self.assertEqual(e.exception.kind, "hub_signed_out")
        self.hub.authenticated = True
        self.assertEqual(b.restore({"v": 1, "state": {"old": "qr sign-in"}}).id, "wxid_me")

    def test_restore_does_not_wait_for_own_nickname(self):
        b = self.backend()
        started, release = threading.Event(), threading.Event()
        workers = []

        def nickname(user):
            self.assertEqual(user, "wxid_me")
            workers.append(threading.current_thread())
            started.set()
            if release.wait(5):
                return "我自己"
            return ""

        with patch.object(wh.HubLink, "_own_nickname", side_effect=nickname):
            try:
                acct = b.restore({"account": "wxid_me"})
                self.assertIs(b._link(), b._ready_for)
                self.assertTrue(started.wait(5))
                self.assertIsNot(workers[0], threading.current_thread())
                self.assertEqual(acct.name, "wxid_me")
            finally:
                release.set()
            workers[0].join(5)
        self.assertEqual((acct.name, b.me_name), ("我自己", "我自己"))

    def test_token_missing_or_refused_is_a_setting(self):
        with self.assertRaises(BackendError) as e:
            self.backend(token="").login_direct()
        self.assertEqual(e.exception.kind, "config")
        with self.assertRaises(BackendError) as e:
            self.backend(token="wrong-token-0123456789").login_direct()
        self.assertEqual(e.exception.kind, "config")
        self.assertIn("不认这个访问密钥", e.exception.message)
        with self.assertRaises(BackendError) as e:
            self.backend(token="bad\ntoken-0123456789").login_direct()  # never put into a header (nor a log)
        self.assertEqual(e.exception.kind, "config")
        self.assertNotIn("token-0123456789", e.exception.message)

    def test_plain_http_only_to_this_computer(self):
        for url in ("http://10.0.0.5:6174", "http://hub.example:6174", "https://u:p@hub.example",
                    "http://127.0.0.1:6174/?x=1"):
            with self.assertRaises(BackendError) as e:
                self.backend(url=url).login_direct()
            self.assertEqual(e.exception.kind, "config", url)
            self.assertNotIn("u:p", e.exception.message)
        self.assertEqual(self.hub.requests, [])  # the token went nowhere

    def test_another_account_there_is_not_taken_by_itself(self):
        b = self.signed_in()
        self.hub.me = "wxid_someone_else"
        b2 = self.backend()  # a restart: the saved sign-in is restored
        with self.assertRaises(BackendError) as e:
            b2.restore({"v": 1, "hub": True, "account": "wxid_me"})
        self.assertIn("另一个微信号", e.exception.message)
        self.assertEqual(b2.store.get("account"), "wxid_me")  # nothing of the account here wiped
        with self.assertRaises(SendRejected):
            b2.send("wxid_friend", "不能以另一个号发出去")
        self.assertEqual([r for r in self.hub.sent("/sends") if r[0] == "POST"], [])
        n = len(self.hub.requests)
        self.assertEqual(b2.user_name("wxid_friend"), "")  # nothing read as the other account either
        self.assertFalse(any("/contacts/" in r[1] for r in self.hub.requests[n:]))
        # the local store rebuilt: the account sealed in the credentials still counts, a QR sign-in's too
        b3 = self.backend(data="fresh")
        with self.assertRaises(BackendError):
            b3.restore({"v": 1, "hub": True, "account": "wxid_me"})
        self.assertEqual(b3.store.get("account"), "")
        b4 = self.backend(data="fresh2")
        with self.assertRaises(BackendError):
            b4.restore({"v": 1, "state": {"own_username": "wxid_me"}})
        with self.assertRaises(BackendError) as e:
            b4.login_direct()  # the saved sign-in names the account served here: never another one
        self.assertIn("另一个微信号", e.exception.message)
        with self.assertRaises(BackendError):
            b.login_direct()  # nor after signing out here: the extension serves one account
        self.assertEqual(b.store.get("account"), "wxid_me")

    def test_another_account_signed_in_there_meanwhile_is_neither_read_nor_sent_as(self):
        b = self.signed_in()
        got, links, stop, err = self.listen(b)
        self.hub.authenticated = False
        self.hub.push("account.updated", {"accountId": self.hub.account, "authentication": "logged_out"})
        self.assertTrue(wait_until(lambda: any(s == "down" for s, r in links)))
        self.hub.me = "wxid_other_person"  # someone else's WeChat signed in to the hub
        self.hub.authenticated = True
        self.assertTrue(wait_until(lambda: any("另一个微信号" in r for s, r in links), timeout=8), links)
        self.hub.message("wxid_x", "/agent 别人的号")
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "不能用别人的号发")
        self.assertEqual([r for r in self.hub.sent("/sends") if r[0] == "POST"], [])
        time.sleep(0.5)
        self.assertEqual(got, [])
        self.hub.me = "wxid_me"  # back: it goes on
        n = len(links)
        self.assertTrue(wait_until(lambda: ("up", "") in links[n:], timeout=10), links)
        self.hub.message("wxid_friend", "回来了")
        self.assertTrue(wait_until(lambda: any(g.text == "回来了" for g in got), timeout=8))

    def test_the_cores_saved_sign_in_counts_before_any_restore(self):
        self.hub.me = "wxid_someone_else"
        b = self.backend(data="rebuilt")  # the local store rebuilt; the core still holds the account's sign-in
        b.saved_credentials = {"v": 1, "hub": True, "account": "wxid_me"}
        with self.assertRaises(BackendError) as e:
            b.login_direct()
        self.assertIn("另一个微信号", e.exception.message)
        self.assertEqual(b.store.get("account"), "")

    def test_a_restore_checks_the_cores_store_account_too(self):
        self.hub.me = "wxid_someone_else"
        b = self.backend(data="mixed")  # the core's store is the account's; the rest names the hub's other one
        b.core_account = "wxid_me"
        b.store.put("account", "wxid_someone_else")
        with self.assertRaises(BackendError) as e:
            b.restore({"v": 1, "hub": True, "account": "wxid_someone_else"})
        self.assertIn("另一个微信号", e.exception.message)
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "不该发出")
        self.assertEqual([r for r in self.hub.sent("/sends") if r[0] == "POST"], [])

    def test_a_store_of_another_account_than_the_cores_is_not_read(self):
        b = self.backend(data="cut")
        b.store.put("account", "wxid_other")
        b.store.add_message({"id": "1", "chat": "wxid_friend", "sender": "wxid_friend", "text": "别人的", "at": 1})
        b.core_account = "wxid_me"
        self.assertEqual(b.history("wxid_friend"), [])
        self.assertEqual(b.recent_chats(10), [])
        self.assertEqual(b.search("wxid"), [])
        b.store.add_groups(["9@chatroom"])
        b.store.name_chat("wxid_friend", "备注名", 0)
        self.assertEqual(b.group_candidates(10), [])
        self.assertEqual(b.chat_info("wxid_friend").name, "")
        self.assertEqual(b.user_name("wxid_friend"), "")
        self.assertEqual(b.chat_done_states(["wxid_friend"]), {})
        with self.assertRaises(BackendError):
            b.fetch_media("1")
        with self.assertRaises(BackendError):
            b.media("wx:1", 1 << 20)
        with self.assertRaises(BackendError):
            b.people_kinds  # noqa: B018 (exists)
            b.ask_kinds(["wxid_friend"])
        self.assertEqual(b.people_kinds(["wxid_friend"]), {})
        b._link(restore=False)  # a sign-in's own requests still go (a QR scanned again settles it)
        b.core_account = ""  # the core's store rebuilt; its saved sign-in still names the account
        b.saved_credentials = {"v": 1, "hub": True, "account": "wxid_me"}
        self.assertEqual(b.history("wxid_friend"), [])
        self.assertEqual(b.chat_info("wxid_friend").name, "")
        b.saved_credentials = None
        b.core_account = "wxid_other"
        self.assertEqual([m.text for m in b.history("wxid_friend")], ["别人的"])

    def test_a_token_for_several_accounts_is_refused(self):
        self.hub.accounts_extra = [dict(self.hub.account_obj(), id="account-2")]
        with self.assertRaises(BackendError) as e:
            self.backend().login_direct()
        self.assertIn("--accounts", e.exception.message)

    def test_no_hub_no_direct_sign_in(self):
        b = wb.WeChatBackend(lambda wait=0: "/nonexistent", os.path.join(self.dir, "plain"))
        self.addCleanup(b.close)
        self.assertIsNone(b.login_direct())


class LiveTest(Base):
    def test_a_live_message_reaches_the_core_and_the_cursor_follows(self):
        b = self.signed_in()
        got, links, stop, _ = self.listen(b)
        m = self.hub.message("wxid_friend", "你好")
        self.assertTrue(wait_until(lambda: got))
        msg = got[0]
        self.assertEqual((msg.id, msg.chat_id, msg.sender_id, msg.text, msg.mine), (m["serverId"], "wxid_friend",
                                                                                    "wxid_friend", "你好", False))
        self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == "account-1:%d" % self.hub.cursor()))
        self.assertEqual(b.store.get("cursor"), "")  # the program's own sync key is not touched
        # quoting it later needs the hub's own id: kept with it
        self.assertEqual(b.store.message(m["serverId"])[0]["hub_id"], m["id"])

    def test_what_came_while_not_listening_is_history_however_fresh(self):
        b = self.signed_in()
        self.hub.push("noise", {})
        b.store.put("hub_cursor", "account-1:%d" % self.hub.cursor())
        self.hub.message("wxid_friend", "/agent 刚才离线时发的", direction="outgoing", origin="live")
        self.hub.message(GROUP, "离线时 @ 你", sender="wxid_a", mentions_self=True)
        got, links, stop, _ = self.listen(b)
        self.assertTrue(wait_until(lambda: len(self.history) == 2))
        self.hub.message("wxid_friend", "连上之后的")
        self.assertTrue(wait_until(lambda: got))
        self.assertEqual([g.text for g in got], ["连上之后的"])

    def test_what_comes_while_the_stream_is_down_is_history(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.stream_gate = threading.Event()  # the next stream's handshake waits for the test
        self.addCleanup(self.hub.stream_gate.set)
        n = self.hub.streams
        self.hub.drop += 1  # down
        self.assertTrue(wait_until(lambda: self.hub.streams_held), "down: the next stream asked for, not up yet")
        self.hub.message("wxid_friend", "/agent 断开时发的")
        self.hub.stream_gate.set()
        self.assertTrue(wait_until(lambda: any(h.text == "/agent 断开时发的" for h in self.history), timeout=8))
        self.assertGreater(self.hub.streams, n)
        self.hub.message("wxid_friend", "连上之后")
        self.assertTrue(wait_until(lambda: got))
        self.assertEqual([g.text for g in got], ["连上之后"])

    def test_a_hiccup_keeps_a_live_message_live(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.fail_messages = 1  # its details fail once: the stream reconnects
        self.hub.message(GROUP, "@ 你一下", sender="wxid_a", mentions_self=True)
        self.assertTrue(wait_until(lambda: got, timeout=8))
        self.assertTrue(got[0].at_me)

    def test_first_connect_brings_the_recent_chats_as_history(self):
        self.hub.message("wxid_friend", "登录前的一句", commit=False)
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.assertTrue(wait_until(lambda: any(h.text == "登录前的一句" for h in self.history)))
        self.assertEqual(got, [])

    def test_a_chat_too_big_to_page_does_not_stop_the_catch_up(self):
        b = self.signed_in()
        self.hub.message("wxid_big", "大会话", commit=False)
        self.hub.message("wxid_friend", "普通会话", commit=False)
        self.hub.big_chats.add("wxid_big")
        for _ in range(3):
            self.hub.push("noise", {})
        self.hub.oldest = 3
        b.store.put("hub_cursor", "account-1:1")
        got, *_ = self.listen(b)
        self.assertTrue(wait_until(lambda: any(h.text == "普通会话" for h in self.history)))
        self.hub.message("wxid_friend", "之后的")
        self.assertTrue(wait_until(lambda: got))

    def test_a_wecom_groups_member_from_the_envelope(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        wecom = "789@im.chatroom"
        self.hub.message(wecom, "wxid_a:\n@我 看下", sender=wecom, mentions_self=True)
        self.assertTrue(wait_until(lambda: got))
        self.assertEqual((got[0].sender_id, got[0].text), ("wxid_a", "@我 看下"))

    def test_a_cursor_of_another_hub_or_ahead_of_the_log_starts_now(self):
        b = self.signed_in()
        b.store.put("hub_cursor", "account-9:5")
        got, *_ = self.listen(b)
        self.hub.message("wxid_friend", "新的")
        self.assertTrue(wait_until(lambda: got))
        b2 = self.backend(data="data2")
        b2.store.put("account", "wxid_me")
        b2.store.put("hub_cursor", "account-1:99999")  # a new hub for the same account: its log is shorter
        b2.restore({"v": 1, "hub": True})
        got2, *_ = self.listen(b2)
        self.hub.message("wxid_friend", "再来一条")
        self.assertTrue(wait_until(lambda: got2))

    def test_first_listen_starts_now(self):
        self.hub.message("wxid_friend", "登录前的", commit=True)
        b = self.signed_in()
        got, links, stop, _ = self.listen(b)
        self.hub.message("wxid_friend", "之后的")
        self.assertTrue(wait_until(lambda: got))
        self.assertEqual([g.text for g in got], ["之后的"])

    def test_group_at_me_from_the_hub_mentions(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.message(GROUP, "看下这个", sender="wxid_a", mentions_self=True)
        self.hub.message(GROUP, "随便聊", sender="wxid_b")
        self.assertTrue(wait_until(lambda: len(got) == 2))
        self.assertEqual([(g.sender_id, g.at_me) for g in got], [("wxid_a", True), ("wxid_b", False)])

    def test_typed_in_the_desktop_app_is_the_users_own(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.message("wxid_friend", "/agent 帮我查下", direction="outgoing", origin="local_send")
        self.assertTrue(wait_until(lambda: got))
        self.assertTrue(got[0].mine)
        self.assertEqual(got[0].text, "/agent 帮我查下")

    def test_typed_on_the_phone_is_the_users_own(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.message("wxid_friend", "/agent 手机上", direction="outgoing", origin="live")
        self.assertTrue(wait_until(lambda: got))
        self.assertTrue(got[0].mine)

    def test_profile_import_is_not_acted_on(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.message("wxid_friend", "旧资料", origin="profile_import")
        self.hub.message("wxid_friend", "新的")
        self.assertTrue(wait_until(lambda: got))
        time.sleep(0.2)
        self.assertEqual([g.text for g in got], ["新的"])

    def test_a_gap_the_log_no_longer_has_is_caught_up_as_history(self):
        b = self.signed_in()
        self.hub.message("wxid_friend", "漏掉的", commit=False)
        for _ in range(3):
            self.hub.push("noise", {})
        self.hub.oldest = 3  # events up to 2 are gone: a cursor at 1 is too old
        b.store.put("hub_cursor", "account-1:1")
        got, *_ = self.listen(b)
        self.assertTrue(wait_until(lambda: any(h.text == "漏掉的" for h in self.history)))
        self.assertEqual(got, [])
        self.hub.message("wxid_friend", "接着来的")
        self.assertTrue(wait_until(lambda: got))
        self.assertEqual(got[0].text, "接着来的")

    def test_signed_out_there_is_down_with_the_reason_then_back(self):
        b = self.signed_in()
        got, links, stop, err = self.listen(b)
        self.hub.authenticated = False
        self.hub.push("account.updated", {"accountId": self.hub.account, "authentication": "logged_out"})
        self.assertTrue(wait_until(lambda: any(s == "down" and "桌面端扫码" in r for s, r in links)), links)
        self.hub.authenticated = True
        n = len(links)
        self.assertTrue(wait_until(lambda: ("up", "") in links[n:], timeout=8), links)
        # past the sign-out event: the next message comes (the event is not read again and again)
        self.hub.message("wxid_friend", "重新登录后")
        self.assertTrue(wait_until(lambda: any(g.text == "重新登录后" for g in got), timeout=8))
        self.assertEqual(err, [])


class RecordedStop(threading.Event):
    """A listen's stop whose timed waits are written down and cut short (the reconnect backoff, without its time)."""

    def __init__(self, waits):
        super().__init__()
        self.waits = waits

    def wait(self, timeout=None):
        if timeout is None:
            return super().wait()
        self.waits.append(timeout)
        return super().wait(0.01)


class ReconnectWaitTest(Base):
    def recorded(self, waits):
        class Listen(wh._Listen):
            def __init__(self):
                super().__init__()
                self.stop = RecordedStop(waits)

        return patch.object(wh, "_Listen", Listen)

    def test_signed_out_there_it_is_asked_again_every_five_seconds_at_most(self):
        b = self.signed_in()
        waits = []
        with self.recorded(waits):
            _, links, stop, _ = self.listen(b)
            self.hub.authenticated = False
            self.hub.push("account.updated", {"accountId": self.hub.account, "authentication": "logged_out"})
            self.assertTrue(wait_until(lambda: len(waits) >= 7), waits)
            # (the backend hands the link's events over on its own thread: what it said, before it stops)
            self.assertTrue(wait_until(lambda: links[-1] == ("down", wh.SIGNED_OUT)), links)
            stop.set()
        self.assertEqual(waits[:7], [1.0, 2.0, 4.0, 5.0, 5.0, 5.0, 5.0])

    def test_a_hub_that_is_down_backs_off_as_before(self):
        b = self.signed_in()
        waits = []
        with self.recorded(waits):
            _, links, stop, _ = self.listen(b)
            with patch.object(b._native, "_get", side_effect=wh.HubDown("refused")):
                self.hub.drop += 1  # the stream ends: the reconnect finds the hub gone
                self.assertTrue(wait_until(lambda: len(waits) >= 7), waits)
                self.assertTrue(wait_until(lambda: "连不上 AgentWechat" in links[-1][1]), links)
                stop.set()
        self.assertEqual(waits[:7], [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0])

    def test_an_event_that_keeps_failing_is_said_and_never_skipped(self):
        b = self.signed_in()
        waits = []
        with self.recorded(waits), self.assertLogs("openmate.wechat.hub", "WARNING") as logs:
            got, links, stop, _ = self.listen(b)
            self.hub.push("noise", {})
            before = "account-1:%d" % self.hub.cursor()
            self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == before))
            self.hub.fail_messages = 3 * (wh.STUCK_AFTER + 2)  # its message answers 503 each time it is read, a while
            self.hub.message("wxid_friend", "一直读不出来的那条")
            self.assertTrue(wait_until(lambda: ("down", wh.STUCK) in links, timeout=15), links)
            self.assertEqual(b.store.get("hub_cursor"), before, "the cursor stays before it: never skipped")
            self.assertEqual(got, [])
            # the hub can read it again: it comes (as history: it came while the stream was down), then what follows
            self.assertTrue(wait_until(lambda: any(h.text == "一直读不出来的那条" for h in self.history), timeout=15))
            self.hub.message("wxid_friend", "之后的")
            self.assertTrue(wait_until(lambda: any(g.text == "之后的" for g in got), timeout=5))
            stop.set()
        said = [line for line in logs.output if "failed %d times in a row" % wh.STUCK_AFTER in line]
        self.assertEqual(len(said), 1, logs.output)
        self.assertTrue(any("went through after %d failures" % (wh.STUCK_AFTER + 2) in line for line in logs.output))
        self.assertEqual(links.count(("down", wh.STUCK)), 3, "said from the third failure on, while it lasts")

    def test_an_event_stuck_when_the_log_drops_it_is_still_never_skipped(self):
        b = self.signed_in()
        waits = []
        with self.recorded(waits), patch.object(wh, "CATCH_UP_EVERY", 0.0, create=True):
            got, links, stop, _ = self.listen(b)
            self.hub.push("noise", {})
            before = "account-1:%d" % self.hub.cursor()
            self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == before))
            self.hub.fail_messages = 10 ** 6  # its message answers 503 each time it is read
            self.hub.big_chats.add("wxid_friend")  # and its chat's messages cannot be listed either
            self.hub.message("wxid_friend", "一直读不出来的那条")
            self.assertTrue(wait_until(lambda: ("down", wh.STUCK) in links, timeout=15), links)
            listed = len(self.hub.sent("/threads"))
            self.hub.oldest = self.hub.cursor()  # the log drops it: a stream from before it is event_cursor_expired
            self.assertTrue(wait_until(lambda: len(self.hub.sent("/threads")) > listed, timeout=10),
                            "the catch-up from the chat list")
            time.sleep(1.5)  # tried again and again meanwhile
            self.assertEqual(b.store.get("hub_cursor"), before, "the cursor stays before it: never skipped")
            self.assertFalse(any(h.text == "一直读不出来的那条" for h in self.history))
            self.assertEqual(links[-1], ("down", wh.STUCK))
            self.hub.fail_messages = 0  # the hub can read it again: it comes, as history, then the rest from the log
            self.assertTrue(wait_until(lambda: any(h.text == "一直读不出来的那条" for h in self.history), timeout=15))
            self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") != before, timeout=5))
            self.assertTrue(wait_until(lambda: links[-1] == ("up", ""), timeout=5), links)
            self.hub.message("wxid_x", "之后的")
            self.assertTrue(wait_until(lambda: any(g.text == "之后的" for g in got), timeout=8), links)
            stop.set()

    def stuck_then_dropped(self, b, waits, again):
        """astra b 4: an event fails each time it is read (its message answers 503, its chat cannot be listed either);
        then the listen is made again (again(): a reconnect, or the extension's restart) while the log drops it: the
        new listen's stream is event_cursor_expired, and the chat list's catch-up cannot read that chat either. The
        cursor never passes it; once the hub can read it, it comes (as history) and the cursor moves on."""
        got, links, stop, _ = self.listen(b)
        self.hub.push("noise", {})
        before = "account-1:%d" % self.hub.cursor()
        self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == before))
        self.hub.fail_messages = 10 ** 6  # its message answers 503 each time it is read
        self.hub.big_chats.add("wxid_friend")  # and its chat's messages cannot be listed either
        self.hub.message("wxid_friend", "一直读不出来的那条")
        self.assertTrue(wait_until(lambda: ("down", wh.STUCK) in links, timeout=15), links)
        stop.set()
        self.assertTrue(wait_until(lambda: not b._native._listens, timeout=5), "the first listen ended")
        self.hub.oldest = self.hub.cursor()  # meanwhile the log drops it: a stream from before it is expired
        b = again(b)
        got, links, stop = [], [], threading.Event()
        t = threading.Thread(target=lambda: b.listen(got.append, lambda s, r: links.append((s, r)), stop), daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(stop.set)
        # tried again and again (or, as before, caught up past it at once)
        wait_until(lambda: len(links) >= 3 or b.store.get("hub_cursor") != before, timeout=15)
        time.sleep(0.5)
        self.assertEqual(b.store.get("hub_cursor"), before, "the cursor stays before it: never skipped")
        self.assertFalse(any(h.text == "一直读不出来的那条" for h in self.history))
        self.assertNotIn(("up", ""), links)
        self.hub.fail_messages = 0  # the hub can read it again: it comes, as history, then the rest from the log
        self.assertTrue(wait_until(lambda: any(h.text == "一直读不出来的那条" for h in self.history), timeout=15))
        self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") != before, timeout=5))
        self.assertTrue(wait_until(lambda: links and links[-1] == ("up", ""), timeout=5), links)
        self.hub.message("wxid_x", "之后的")
        self.assertTrue(wait_until(lambda: any(g.text == "之后的" for g in got), timeout=8), links)
        stop.set()

    def test_an_event_stuck_before_the_listen_was_made_again_is_still_never_skipped(self):
        b = self.signed_in()
        waits = []
        with self.recorded(waits), patch.object(wh, "CATCH_UP_EVERY", 0.0, create=True):
            self.stuck_then_dropped(b, waits, lambda b: b)  # the same extension listens again (the core reconnects)

    def test_an_event_stuck_before_a_restart_is_still_never_skipped(self):
        b = self.signed_in()
        waits = []

        def restarted(b):
            b.close()
            b2 = self.backend()  # the same data: the saved cursor, and what it kept of the event stuck after it
            b2.restore({"v": 1, "hub": True, "account": "wxid_me"})
            return b2

        with self.recorded(waits), patch.object(wh, "CATCH_UP_EVERY", 0.0, create=True):
            self.stuck_then_dropped(b, waits, restarted)

    def test_a_refused_token_on_an_events_read_is_said_as_itself(self):
        b = self.signed_in()
        waits = []
        with self.recorded(waits):
            got, links, stop, _ = self.listen(b)

            def refused(mid):
                raise wh.HubError(401, "unauthorized")  # the token, not the event: never "one event stuck"

            refusal = ("down", "AgentWechat 不认这个访问密钥（填错了，或已被收回）")
            with patch.object(b._native, "_message", side_effect=refused):
                self.hub.message("wxid_friend", "读的时候密钥被拒")
                # failed past STUCK_AFTER, each time said as the refusal it is (as the backend hands them over)
                self.assertTrue(wait_until(lambda: links.count(refusal) >= wh.STUCK_AFTER + 2), (waits, links))
                stop.set()
        self.assertNotIn(("down", wh.STUCK), links)


class SignOutReplayTest(Base):
    """One sign-out on AgentWechat writes several events at one moment; the stream stops after the first that says
    signed out, so after signing back in it opens on the second one, an event from before it was taken."""

    def sign_out_as_the_hub_does(self) -> int:
        acct = self.hub.account
        self.hub.push("account.updated", {"accountId": acct, "connection": "disconnected"})
        self.hub.push("account.updated", {"accountId": acct, "authentication": "logged_out"})
        self.hub.push("operation.updated", {"kind": "send", "state": "cancelled"})
        self.hub.push("operation.updated", {"kind": "metadata", "state": "cancelled"})
        return self.hub.push("account.connection", {"accountId": acct, "state": "auth_required",
                                                    "authentication": "logged_out"})

    def signed_out(self, b):
        got, links, stop, err = self.listen(b)
        self.hub.authenticated = False
        last = self.sign_out_as_the_hub_does()
        self.assertTrue(wait_until(lambda: links[-1] == ("down", wh.SIGNED_OUT)), links)
        self.assertNotEqual(b.store.get("hub_cursor"), "account-1:%d" % last)  # stopped at the first sign-out
        return got, links, err, last

    def first_up_after(self, links, n):
        self.assertTrue(wait_until(lambda: ("up", "") in links[n:], timeout=8), links)
        return links.index(("up", ""), n)

    def test_signed_back_in_the_older_sign_out_does_not_take_the_link_down_again(self):
        b = self.signed_in()
        got, links, err, last = self.signed_out(b)
        self.hub.authenticated = True
        up = self.first_up_after(links, len(links) - 1)
        self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == "account-1:%d" % last), links)
        # the same stream goes on: what comes next is live, not history after another minute down
        self.hub.message("wxid_friend", "重新登录后马上来的")
        self.assertTrue(wait_until(lambda: any(g.text == "重新登录后马上来的" for g in got), timeout=3),
                        (links, [h.text for h in self.history]))
        self.assertEqual(links[up:], [("up", "")])
        self.assertFalse(any(h.text == "重新登录后马上来的" for h in self.history))
        self.assertEqual(err, [])

    def signed_out_and_in_while_not_listening(self, b) -> int:
        b.store.put("hub_cursor", "account-1:%d" % self.hub.cursor())
        self.hub.authenticated = False
        last = self.sign_out_as_the_hub_does()  # the whole sign-out, and the sign-in after it, kept in the log
        self.hub.authenticated = True
        return last

    def test_a_whole_sign_out_and_in_read_back_leaves_the_link_up(self):
        b = self.signed_in()
        last = self.signed_out_and_in_while_not_listening(b)
        got, links, stop, err = self.listen(b)
        self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == "account-1:%d" % last), links)
        self.hub.message("wxid_friend", "重新登录后来的")
        self.assertTrue(wait_until(lambda: any(g.text == "重新登录后来的" for g in got), timeout=3), links)
        time.sleep(0.3)
        self.assertEqual(links[-1], ("up", ""), "the disconnect read back was that sign-out's")
        self.assertNotIn(("down", wh.SIGNED_OUT), links)
        self.assertEqual(err, [])

    def test_a_whole_sign_out_read_back_while_not_connected_now_stays_down(self):
        b = self.signed_in()
        self.signed_out_and_in_while_not_listening(b)
        real = self.hub.account_obj

        def account_obj():  # signed in again, but WeChat not connected now: a disconnect of its own
            return dict(real(), connection="disconnected")

        with patch.object(self.hub, "account_obj", side_effect=account_obj):
            got, links, stop, err = self.listen(b)
            self.assertTrue(wait_until(lambda: ("down", "AgentWechat 断开了与微信的连接") in links), links)
            time.sleep(0.5)
        self.assertEqual(links[-1], ("down", "AgentWechat 断开了与微信的连接"))

    def test_a_whole_sign_out_read_back_while_reconnecting_now_stays_down(self):
        b = self.signed_in()
        self.signed_out_and_in_while_not_listening(b)
        real = self.hub.account_obj

        def account_obj():  # signed in again, AgentWechat still reconnecting to WeChat: not connected yet
            return dict(real(), connection="reconnecting")

        with patch.object(self.hub, "account_obj", side_effect=account_obj):
            got, links, stop, err = self.listen(b)
            self.assertTrue(wait_until(lambda: ("down", "AgentWechat 断开了与微信的连接") in links), links)
            time.sleep(0.5)
        self.assertEqual(links[-1], ("down", "AgentWechat 断开了与微信的连接"))

    def test_an_older_sign_out_read_while_still_signed_out_keeps_the_link_down(self):
        b = self.signed_in()
        got, links, err, last = self.signed_out(b)
        real = self.hub.account_obj
        once = [True]

        def account_obj():
            obj = real()
            if once and once.pop():  # signed in for the connect's check only: signed out again by the next read
                obj.update(authenticated=True, connection="online", ownUsername=self.hub.me)
            return obj

        n = len(links)
        with patch.object(self.hub, "account_obj", side_effect=account_obj):
            up = self.first_up_after(links, n)
            self.assertTrue(wait_until(lambda: ("down", wh.SIGNED_OUT) in links[up:], timeout=3), links)
        self.hub.message("wxid_friend", "还没登录时")
        time.sleep(0.3)
        self.assertEqual(got, [])

    def test_an_older_sign_out_read_with_another_account_signed_in_is_another_account(self):
        b = self.signed_in()
        got, links, err, last = self.signed_out(b)
        self.hub.me = "wxid_other_person"
        self.hub.authenticated = True
        real = self.hub.account_obj
        once = [True]

        def account_obj():
            obj = real()
            if once and once.pop():  # the connect's check still saw the account served here
                obj["ownUsername"] = "wxid_me"
            return obj

        n = len(links)
        with patch.object(self.hub, "account_obj", side_effect=account_obj):
            up = self.first_up_after(links, n)
            self.assertTrue(wait_until(lambda: ("down", wh.OTHER_ACCOUNT) in links[up:], timeout=3), links)
        self.assertTrue(b._native.foreign)
        self.hub.message("wxid_x", "别人的号收到的")
        time.sleep(0.3)
        self.assertEqual(got, [])
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "不能用别人的号发")

    def test_signed_back_in_an_old_message_synced_down_as_live_starts_no_request(self):
        h = Harness(self, platform=platform(), config={"agent": True}, initialize=False,
                    backend_factory=lambda cfg, data: wb.WeChatBackend(None, data, hub_url=self.hub.url))
        h.initialize(secrets={"hub_token": self.hub.token})
        h.sign_in()
        self.assertTrue(wait_until(h.app._catchup_done.is_set))
        self.hub.authenticated = False
        self.sign_out_as_the_hub_does()
        self.assertTrue(wait_until(lambda: h.app.link == "down"))
        self.hub.authenticated = True
        self.assertTrue(wait_until(lambda: h.app.link == "up", timeout=8))
        # what WeChat syncs down after the sign-in is committed live, its own time hours ago: never a request
        old = self.hub.message("wxid_friend", "/agent 五小时前发的", direction="outgoing", at=time.time() - 5 * 3600)
        new = self.hub.message("wxid_friend", "/agent 刚发的", direction="outgoing")
        self.assertTrue(wait_until(lambda: h.app.store.runs_for_request("wxid_friend", new["serverId"]), timeout=8))
        self.assertEqual(h.app.store.runs_for_request("wxid_friend", old["serverId"]), [])


class RestartTest(Base):
    def test_an_answer_waits_for_agentwechat_after_a_restart(self):
        kw = dict(platform=platform(), initialize=False,
                  backend_factory=lambda cfg, data: wb.WeChatBackend(None, data, hub_url=self.hub.url))
        h = Harness(self, config={"agent": True}, **kw)
        h.initialize(secrets={"hub_token": self.hub.token})
        h.sign_in()
        self.hub.message("wxid_friend", "/agent 上线时间？", direction="outgoing")
        self.assertTrue(wait_until(lambda: h.app.store.runs_in_state(["running"])))
        sid = h.app.store.runs_in_state(["running"])[0]["session_id"]
        h.close()
        h.http.add(sid, "assistant", "text", "周四上午")
        h.http.end_turn(sid)
        self.hub.authenticated = False  # AgentWechat restarted too: not signed in yet
        h2 = h.restart(**kw)
        h2.initialize(secrets={"hub_token": self.hub.token})
        time.sleep(0.5)
        self.assertEqual(len(h2.app.store.runs_in_state(["running"])), 1)
        self.hub.authenticated = True
        answers = lambda: [r[2] for r in self.hub.sent("/sends") if r[0] == "POST" and "周四上午" in r[2]["text"]]
        self.assertTrue(wait_until(answers, timeout=10))
        time.sleep(0.3)
        self.assertEqual(len(answers()), 1)


class LinkRecoveryTest(Base):
    soft_down = ("down", "AgentWechat 暂时连不上微信，正在重连")
    up = ("up", "")

    def push_and_wait(self, b, kind, data):
        cursor = self.hub.push(kind, data)
        self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == "account-1:%d" % cursor), kind)

    def tick_failed(self, b, links):
        self.push_and_wait(b, "account.connection", {"state": "connection_unavailable"})
        self.assertEqual(links[-1], self.soft_down)

    def send_posts(self):
        return [r[2] for r in self.hub.sent("/sends") if r[0] == "POST"]

    def test_a_sync_commit_recovers_the_link_and_agent_replies(self):
        b = self.signed_in()
        b.ack_text = "处理中"
        got, links, _, err = self.listen(b)
        self.tick_failed(b, links)
        self.push_and_wait(b, "sync.committed", {"batchId": "recovered"})
        self.assertEqual(links, [self.up, self.soft_down, self.up])
        self.hub.message("wxid_friend", "/agent 测一下", direction="outgoing", origin="local_send")
        self.assertTrue(wait_until(lambda: got), err)
        msg = got[0]
        self.assertTrue(b.react(msg.chat_id, msg.id, b.ack_text))
        self.assertTrue(b.send(msg.chat_id, "答复", reply_to=msg.id))
        self.push_and_wait(b, "account.push", {"state": "connected"})
        self.assertEqual([p["text"] for p in self.send_posts()], [b.ack_text, "答复"])
        self.assertEqual(links, [self.up, self.soft_down, self.up])
        self.assertEqual(err, [])

    def test_each_kind_of_wechat_activity_recovers_a_soft_down_once(self):
        b = self.signed_in()
        _, links, _, _ = self.listen(b)
        for kind, data in (
                ("sync.received", {"batchId": "received"}),
                ("send.updated", {"state": "accepted"}),
                ("message.committed", {"origin": "live"}),
                ("message.committed", {"origin": "local_send"}),
                ("account.push", {"state": "notified"}),
                ("account.push", {"state": "connected"}),
                ("account.connection", {"state": "online"})):
            with self.subTest(kind=kind, data=data):
                start = len(links)
                self.tick_failed(b, links)
                self.tick_failed(b, links)
                if kind == "message.committed":
                    direction = "incoming" if data["origin"] == "live" else "outgoing"
                    m = self.hub.message("wxid_friend", "新的消息", direction=direction, commit=False)
                    data = dict(data, messageId=m["id"], threadId=m["threadId"])
                self.push_and_wait(b, kind, data)
                self.push_and_wait(b, kind, data)
                self.assertEqual(links[start:], [self.soft_down, self.up])

    def test_an_idle_soft_down_recovers_on_the_open_stream(self):
        b = self.signed_in()
        _, links, _, _ = self.listen(b)
        streams = self.hub.streams
        self.tick_failed(b, links)
        # The real hub sends a keepalive every 15 seconds; the fake sends one every half second.
        with patch.object(wh, "SOFT_DOWN_RETRY", 0.1, create=True):
            self.assertTrue(wait_until(lambda: links[-1] == self.up), links)
        self.assertEqual(self.hub.streams, streams)
        self.assertEqual(links, [self.up, self.soft_down, self.up])

    def test_while_soft_down_the_hub_decides_if_reactions_and_replies_go_out(self):
        b = self.signed_in()
        b.ack_text = "处理中"
        got, links, _, _ = self.listen(b)
        self.hub.message("wxid_friend", "/agent 测一下")
        self.assertTrue(wait_until(lambda: got))
        msg = got[0]
        self.tick_failed(b, links)
        self.hub.send_outcome = "failed"
        with self.assertRaisesRegex(SendRejected, "refused_by_wechat"):
            b.react(msg.chat_id, msg.id, b.ack_text)
        self.hub.send_outcome = "needs_review"
        with self.assertRaises(BackendError) as e:
            b.send(msg.chat_id, "答复待核对", reply_to=msg.id)
        self.assertNotIsInstance(e.exception, SendRejected)
        self.assertIn("发送结果不确定", e.exception.message)
        self.push_and_wait(b, "send.updated", {"state": "submitting"})
        old = self.hub.message("wxid_friend", "导入的旧消息", commit=False)
        self.push_and_wait(b, "message.committed", {"origin": "profile_import", "messageId": old["id"]})
        self.assertEqual(links, [self.up, self.soft_down])
        self.hub.send_outcome = "accepted"
        self.assertTrue(b.send(msg.chat_id, "答复", reply_to=msg.id))
        self.assertEqual([p["text"] for p in self.send_posts()], [b.ack_text, "答复待核对", "答复"])

    def test_a_disconnected_account_is_not_recovered_by_soft_down_signals(self):
        b = self.signed_in()
        _, links, _, _ = self.listen(b)
        self.tick_failed(b, links)
        self.push_and_wait(b, "account.updated", {"connection": "disconnected"})
        disconnected = links[-1]
        self.assertEqual(disconnected, ("down", "AgentWechat 断开了与微信的连接"))
        with patch.object(wh, "SOFT_DOWN_RETRY", 0.0, create=True):
            self.push_and_wait(b, "account.connection", {"state": "connection_unavailable"})
            self.push_and_wait(b, "sync.committed", {"batchId": "older-work"})
            self.push_and_wait(b, "account.push", {"state": "notified"})
            self.assertEqual(links[-1], disconnected)
            self.assertEqual(links.count(self.up), 1)
        self.push_and_wait(b, "account.push", {"state": "connected"})
        self.assertEqual(links[-1], self.up)

    def test_auth_required_ends_the_old_stream_and_blocks_sends(self):
        b = self.signed_in()
        _, links, _, _ = self.listen(b)
        self.tick_failed(b, links)
        self.hub.authenticated = False
        self.push_and_wait(b, "account.connection", {"state": "auth_required"})
        self.assertTrue(wait_until(lambda: links[-1] == ("down", wh.SIGNED_OUT)), links)
        self.hub.push("sync.committed", {"batchId": "older-work"})
        self.hub.push("account.push", {"state": "notified"})
        with self.assertRaisesRegex(SendRejected, wh.SIGNED_OUT):
            b.send("wxid_friend", "答复")
        self.assertEqual(self.send_posts(), [])
        self.assertEqual(links.count(self.up), 1)

    def test_a_foreign_account_cannot_recover_a_soft_down(self):
        b = self.signed_in()
        _, links, _, _ = self.listen(b)
        self.tick_failed(b, links)
        self.hub.me = "wxid_other_person"
        # The send's account check can see the switch before the stream has reconnected.
        with self.assertRaisesRegex(SendRejected, "另一个微信号"):
            b.send("wxid_friend", "答复")
        with patch.object(wh, "SOFT_DOWN_RETRY", 0.0, create=True):
            self.push_and_wait(b, "sync.committed", {"batchId": "foreign"})
            self.push_and_wait(b, "account.push", {"state": "connected"})
            self.assertFalse(wait_until(lambda: links.count(self.up) > 1, timeout=0.7), links)
            self.assertEqual(links, [self.up, self.soft_down])
        self.assertEqual(self.send_posts(), [])

    def test_a_moment_without_the_account_name_is_not_another_account(self):
        b = self.signed_in()
        real = self.hub.account_obj
        nameless = [1]

        def account_obj():
            obj = real()
            if nameless and nameless.pop():
                obj["ownUsername"] = None  # signed in there, its name not readable for a moment
            return obj

        with patch.object(self.hub, "account_obj", side_effect=account_obj), \
                self.assertLogs("openmate.wechat.hub", level="INFO") as logs:
            with self.assertRaisesRegex(SendRejected, "暂时读不到微信号"):
                b.send("wxid_friend", "答复")
            self.assertFalse(b._native.foreign)
            self.assertEqual(self.send_posts(), [])
            mid = b.send("wxid_friend", "答复")
        self.assertTrue(mid)
        self.assertEqual(len(self.send_posts()), 1)
        self.assertIn("a send was refused before it went out (hub_no_username)", "\n".join(logs.output))


class ScriptedStreamTest(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.link = wh.HubLink(self.client)
        self.link.account = "account-1"
        self.link.me = self.link.expect = "wxid_me"
        self.link._alive = True
        self.account = {"id": self.link.account, "authenticated": True, "ownUsername": self.link.me,
                        "connection": "online"}
        self.client.health.return_value = {"ok": True}
        self.wall, self.mono = 1000.0, 0.0
        self.clock = Mock(wraps=time)
        self.clock.time.side_effect = lambda: self.wall
        self.clock.monotonic.side_effect = lambda: self.mono
        self.link.wake = wh.WakeDetector(wall_clock=self.clock.time, mono_clock=self.clock.monotonic)
        self.li = wh._Listen()
        self.events = self.link.subscribe(1)

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds

    def run_stream(self):
        with patch.object(wh, "time", self.clock), patch.object(self.link, "_head", return_value=(110, [])):
            self.link._listen(1, "account-1:100", self.li)

    def test_signed_out_backoff_resets_on_stable_keepalive(self):
        self.client.call.side_effect = [wh.HubError(409, "auth_required")] * 7 + [
            dict(self.account, connection="connection_unavailable")]
        waits = []

        def wait(delay):
            waits.append(delay)
            self.advance(delay)
            if len(waits) == 8:
                self.li.stop.set()
            return False

        def events(*args, **kwargs):
            yield wh.OPEN, ""
            for _ in range(5):
                self.advance(15)
                yield wh.KEEPALIVE, ""

        self.client.events.side_effect = events
        with patch.object(self.li, "wait", side_effect=wait):
            self.run_stream()
        self.assertEqual(waits, [1, 2, 4, 5, 5, 5, 5, 1])
        self.assertEqual(self.link.health_snapshot()["hub_to_wechat"]["upstream_state"], "connection_unavailable")

    def test_after_a_verified_wake_the_stream_goes_on_and_what_comes_is_live(self):
        self.client.call.side_effect = [wh.HubDown("unavailable")] * 3 + [self.account] * 4
        waits, paths = [], []

        def wait(delay):
            waits.append(delay)
            self.advance(delay)
            if len(waits) == 4:
                self.li.stop.set()
            return False

        def events(path, stop, hold, **kwargs):
            paths.append(path)
            if len(paths) == 1:
                yield wh.OPEN, ""
                self.wall += wh.WAKE_CLOCK_JUMP_S + 1
                said = datetime.datetime.fromtimestamp(self.wall, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                yield "101", json.dumps({"cursor": 101, "kind": "message.committed", "createdAt": said,
                                         "data": {"messageId": "mine", "origin": "live"}})
            stop.set()

        def get(tail, **kwargs):
            return {"id": "mine", "threadId": GROUP, "serverId": "101", "type": 1, "body": "！醒来第一句",
                    "direction": "outgoing"} if tail.startswith("/messages/") else self.client.call()

        self.client.events.side_effect = events
        with patch.object(self.li, "wait", side_effect=wait), patch.object(self.link, "_get", side_effect=get):
            self.run_stream()
        self.assertEqual(waits, [1, 2, 4])
        self.assertEqual(len(paths), 1, "a new stream would take what came meanwhile for history")
        self.assertEqual([(e["id"], e["origin"]) for e in self.events.queue if e["event"] == "message"], [("101", "live")])

    def test_foreign_live_and_recall_frames_advance_cursor_without_dispatch(self):
        messages = {
            "foreign": {"id": "foreign", "threadId": GROUP, "serverId": "101", "type": 1, "body": "！外号指令",
                        "direction": "outgoing", "senderId": "wxid_other"},
            "foreign-recall": {"id": "foreign-recall", "threadId": GROUP, "serverId": "102", "deleted": True,
                               "accountUsername": "wxid_other"},
            "mine": {"id": "mine", "threadId": GROUP, "serverId": "104", "type": 1, "body": "！本人指令",
                     "direction": "outgoing"},
        }

        def get(tail, **kwargs):
            return messages[tail.rsplit("/", 1)[1]] if tail.startswith("/messages/") else self.account

        def events(path, stop, hold, **kwargs):
            yield wh.OPEN, ""
            for cursor, kind, data in (
                (101, "message.committed", {"messageId": "foreign", "origin": "live"}),
                (102, "message.recalled", {"messageId": "foreign-recall", "threadId": GROUP, "serverId": "102"}),
                (103, "message.recalled", {"accountId": "other-slot", "threadId": GROUP, "serverId": "103"}),
                (104, "message.committed", {"messageId": "mine", "origin": "live"}),
            ):
                yield str(cursor), json.dumps({"cursor": cursor, "kind": kind, "data": data,
                                               "createdAt": "1970-01-01T00:16:41Z"})
            stop.set()

        self.client.events.side_effect = events
        with patch.object(self.link, "_get", side_effect=get) as reads, self.assertLogs(wh.log, "WARNING") as logs:
            self.run_stream()
        items = list(self.events.queue)
        self.assertEqual([(e["id"], e["origin"]) for e in items if e["event"] == "message"], [("104", "live")])
        self.assertEqual([e["cursor"] for e in items if e["event"] == "cursor"],
                         ["account-1:%d" % n for n in range(101, 105)])
        self.assertEqual(sum(call.args == ("",) for call in reads.call_args_list), 4)
        self.assertEqual(len(logs.records), 3)

    def test_failed_account_recheck_reconnects_past_the_foreign_frame(self):
        self.client.call.side_effect = [self.account, wh.HubDown("recheck unavailable"), self.account]
        paths = []

        def events(path, stop, hold, **kwargs):
            paths.append(path)
            yield wh.OPEN, ""
            if len(paths) == 1:
                yield "101", json.dumps({"cursor": 101, "kind": "message.committed", "data": {
                    "accountId": "other-slot", "messageId": "foreign", "origin": "live",
                }})
            else:
                stop.set()

        self.client.events.side_effect = events
        with patch.object(self.li, "wait", return_value=False) as wait, self.assertLogs(wh.log):
            self.run_stream()
        self.assertEqual([p.rsplit("=", 1)[1] for p in paths], ["100", "101"])
        self.assertEqual([e["event"] for e in self.events.queue], ["link", "cursor", "link", "link"])
        wait.assert_called_once_with(1)

    def test_foreign_catchup_frame_is_skipped_and_valid_message_stays_history(self):
        good = {"id": "good", "threadId": GROUP, "serverId": "100", "type": 1, "direction": "outgoing"}
        bad = dict(good, id="bad", serverId="101", ownUsername=self.link.me, accountUsername="wxid_other")
        threads = [{"id": GROUP, "lastMessage": {"id": "bad"}}]
        with patch.object(self.link, "_head", return_value=(101, threads)), patch.object(
                self.link, "_get", side_effect=[{"items": [bad, good]}, self.account]) as reads, self.assertLogs(wh.log):
            self.assertEqual(self.link._catch_up(1, self.li.stop), 101)
        self.assertEqual([(e["id"], e["origin"]) for e in self.events.queue], [("100", "catchup")])
        reads.assert_called_with("", timeout=10)


class RecallOperationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = Mock()
        self.link = wh.HubLink(self.client)
        self.link.account = "account-1"
        self.link._alive = True
        self.backend = wb.WeChatBackend(None, directory.name, hub_url="http://127.0.0.1:1")
        self.addCleanup(self.backend.close)
        self.backend._ready_for = self.backend._native = self.link
        self.backend.me = "wxid_me"
        self.backend.store.put("account", self.backend.me)
        self.chat, self.mid = "wxid_friend", "18446744073709551615"
        self.backend.store.add_message({"id": self.mid, "chat": self.chat, "hub_id": "msg:with/slash",
                                        "mine": True, "sender": self.backend.me, "at": int(time.time())})

    def test_recall_submits_once_and_follows_the_returned_operation(self):
        online_acct = {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "online"}
        pending = {"id": "op-1", "state": "queued"}
        self.client.call.side_effect = [
            online_acct, pending, dict(pending, state="succeeded"),
            online_acct, pending, dict(pending, state="failed", result={"remoteOutcome": "rejected"}),
        ]
        with patch.object(wh.time, "sleep"):
            self.backend.recall(self.chat, self.mid)
        with patch.object(wh.time, "sleep"), self.assertRaises(BackendError) as err:
            self.backend.recall(self.chat, self.mid)
        self.assertEqual(err.exception.kind, "rejected")
        pre1, post, get, pre2, post_again, get_again = self.client.call.call_args_list
        self.assertEqual(pre1.args, ("GET", "/v1/accounts/account-1"))
        self.assertEqual(pre2.args, ("GET", "/v1/accounts/account-1"))
        self.assertEqual(post.args, ("POST", "/v1/accounts/account-1/messages/msg%3Awith%2Fslash/recall",
                                     {"serverId": self.mid}))
        self.assertEqual(get.args, ("GET", "/v1/accounts/account-1/operations/op-1"))
        self.assertEqual(post.kwargs["headers"], post_again.kwargs["headers"])
        self.assertTrue(post.kwargs["headers"]["Idempotency-Key"].startswith("om-recall-"))
        self.assertEqual(get.args, get_again.args)

    def test_recall_polling_shares_the_post_deadline(self):
        online_acct = {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "online"}
        self.client.call.side_effect = [online_acct, {"id": "op-1", "state": "queued"}, {"id": "op-1", "state": "queued"}]
        with patch.object(wh.time, "monotonic", side_effect=(0.0, 0.5, 0.75, 2.9, 3.0)), \
                patch.object(wh.time, "sleep"), self.assertRaises(BackendError) as err:
            self.backend.recall(self.chat, self.mid)
        self.assertEqual(err.exception.kind, "timeout")
        # First call is the preflight account check (timeout=3.0), followed by POST (3.0) and poll GET (2.25).
        self.assertEqual([c.kwargs["timeout"] for c in self.client.call.call_args_list[1:]], [3.0, 2.25])

    def test_message_recall_reports_an_unreachable_hub(self):
        self.client.call.side_effect = wh.HubDown("ConnectionRefusedError")
        with self.assertRaises(BackendError) as err:
            self.backend.recall(self.chat, self.mid)
        self.assertEqual(err.exception.kind, "unreachable")
        self.client.call.assert_called_once()


class RecallTest(Base):
    def test_a_recall_reports_the_core_id_after_renewing_history(self):
        b = self.signed_in()
        recalled = []
        got, *_ = self.listen(b, lambda chat, mid: recalled.append((chat, mid, self.history[-1].text)))
        for server in ("77", ""):
            with self.subTest(server=server):
                m = self.hub.message("wxid_friend", "/agent 看一下", direction="outgoing", commit=False)
                m["serverId"] = server
                self.hub.push("message.committed", {"messageId": m["id"], "origin": "live"})
                self.assertTrue(wait_until(lambda: len(got) == len(recalled) + 1))
                self.hub.recall(m)
                self.assertTrue(wait_until(lambda: len(recalled) == len(got)))
                self.assertEqual(recalled[-1], (got[-1].chat_id, got[-1].id, "[撤回了一条消息]"))
                self.assertNotEqual(got[-1].id, m["id"])

    def test_a_recall_of_an_unknown_message_is_reported(self):
        b = self.signed_in()
        recalled = []
        got, *_ = self.listen(b, lambda *ids: recalled.append(ids))
        self.hub.push("message.recalled", {"threadId": "wxid_friend", "serverId": "77", "messageId": "missing"})
        self.assertTrue(wait_until(lambda: recalled))
        self.assertEqual(recalled, [("wxid_friend", "77")])
        self.assertIsNone(b.store.message("77"))
        self.assertEqual(got, [])

    def test_a_recall_in_catchup_is_reported(self):
        b = self.signed_in()
        m = self.hub.message("wxid_friend", "撤回了", commit=False)
        m["recall"] = {"observedAt": "x"}
        recalled = []
        got, *_ = self.listen(b, lambda *ids: recalled.append(ids))
        self.assertEqual(recalled, [("wxid_friend", m["serverId"])])
        self.assertEqual(got, [])

    def test_only_recalls_from_this_listen_and_account_are_reported(self):
        b = self.signed_in()
        recalled = []
        got, *_ = self.listen(b, lambda *ids: recalled.append(ids))
        self.hub.message("wxid_friend", "普通消息", server="77")
        self.assertTrue(wait_until(lambda: got))
        n, gen = b._native, b._gen
        ev = {"event": "message", "id": "77", "chat": "wxid_friend", "update": True,
              "text": "普通更新", "origin": "catchup"}
        n._emit(gen, dict(ev))
        n._subs[gen].put(dict(ev, gen=gen - 1, recalled=True))
        self.assertTrue(wait_until(lambda: self.history))
        self.assertEqual(self.history[-1].text, "普通更新")
        b.store.put("account", "wxid_other")
        n._emit(gen, dict(ev, recalled=True, text="另一个账号"))
        n._emit(gen, {"event": "cursor", "cursor": "test:checked"})
        self.assertTrue(wait_until(lambda: b.store.get("hub_cursor") == "test:checked"))
        self.assertEqual(recalled, [])

    def test_a_recall_callback_error_leaves_the_listener_running(self):
        b = self.signed_in()

        def fail(chat, mid):
            raise RuntimeError("private callback detail")

        got, _, _, errors = self.listen(b, fail)
        with self.assertLogs("openmate.wechat", level="WARNING") as logs:
            self.hub.push("message.recalled", {"threadId": "wxid_friend", "serverId": "77"})
            self.hub.message("wxid_friend", "之后的")
            self.assertTrue(wait_until(lambda: got))
        self.assertEqual([m.text for m in got], ["之后的"])
        self.assertEqual(errors, [])
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("private callback detail", "\n".join(logs.output))

    def test_message_gone_looks_up_the_saved_hub_id(self):
        b = self.signed_in()
        self.assertTrue(b.reports_recalls)
        got = []
        m = self.hub.message("wxid_friend", "/agent 看一下", direction="outgoing", commit=False)
        ev = b._native.message_event(m, "live")
        self.assertTrue(b._on_event(ev, got.append, b.me))
        chat, mid = got[0].chat_id, got[0].id
        self.assertIs(b.message_gone(chat, mid), False)
        self.assertIsNone(b.message_gone(chat, "unknown"))
        self.assertIsNone(b.message_gone("another_chat", mid))
        self.hub.fail_messages = 1
        self.assertIsNone(b.message_gone(chat, mid))
        with patch.object(b._native.client, "call", side_effect=wh.HubDown("TimeoutError")) as call:
            self.assertIsNone(b.message_gone(chat, mid))
        call.assert_called_once()
        self.assertLessEqual(call.call_args.kwargs["timeout"], 1.0)
        self.assertEqual(call.call_args.args, ("GET", "/v1/accounts/%s/messages/%s" % (self.hub.account,
                                                                                     wh.seg(m["id"]))))
        m["recall"] = {"observedAt": "x"}  # no push: the answer must come from the current hub message
        self.assertIs(b.message_gone(chat, mid), True)
        del self.hub.messages[m["id"]]
        self.assertIsNone(b.message_gone(chat, mid))

    def test_message_recall_posts_the_saved_ids_and_polls_the_operation(self):
        b = self.signed_in()
        self.assertFalse(b.can_recall)
        chat = "wxid_friend"
        mid = b.send(chat, "处理中", notice=True)
        ev, _ = b.store.message(mid)
        hub_id = ev["hub_id"]
        base = "/v1/accounts/%s" % self.hub.account

        for _ in range(2):
            b.recall(chat, mid)
        posts = [r for r in self.hub.requests if r[0] == "POST" and r[1].endswith("/recall")]
        expected_key = "om-recall-" + hashlib.sha256(hub_id.encode()).hexdigest()
        self.assertEqual([(r[1], r[2], r[3].get("Idempotency-Key")) for r in posts],
                         [(base + "/messages/%s/recall" % hub_id, {"serverId": mid}, expected_key)] * 2)
        op_id, = self.hub.recall_operations
        self.assertEqual([r[:2] for r in self.hub.sent("/operations/")], [("GET", base + "/operations/" + op_id)])
        self.assertIn("recall", self.hub.messages[hub_id])

    def test_message_recall_finds_a_missing_hub_id_by_the_server_id(self):
        b = self.signed_in()
        chat = "wxid_friend"
        mid = b.send(chat, "处理中", notice=True)
        hub_id = b.store.message(mid)[0]["hub_id"]
        b._native.call("recall", timeout=3.0, chat=chat, hub_id="", server_id=mid)
        post, = self.hub.sent("/messages/%s/recall" % hub_id)
        self.assertEqual((post[0], post[2]), ("POST", {"serverId": mid}))
        self.assertIn("recall", self.hub.messages[hub_id])
        with self.assertRaises(wh.NativeError) as err:
            b._native.call("recall", timeout=3.0, chat=chat, hub_id="", server_id="12345")
        self.assertEqual(err.exception.kind, "not_found")

    def test_message_recall_surfaces_hub_failure_and_refusal(self):
        b = self.signed_in()
        chat = "wxid_friend"
        for outcome, kind in (("failed", "failed"), ("refused", "rejected")):
            with self.subTest(outcome=outcome):
                mid = b.send(chat, "处理中", notice=True)
                self.hub.recall_outcome = outcome
                with self.assertRaises(BackendError) as err:
                    b.recall(chat, mid)
                self.assertEqual(err.exception.kind, kind)

    def test_message_recall_leaves_old_or_unowned_messages_local(self):
        b = self.signed_in()
        chat = "wxid_friend"
        old = self.hub.message(chat, "旧提示", direction="outgoing", at=time.time() - 121, commit=False)
        other = self.hub.message(chat, "别人的消息", commit=False)
        own = self.hub.message(chat, "本账号的消息", direction="outgoing", commit=False)
        for message in (old, other, own):
            b.store.add_message(b._native.message_event(message, "catchup"))
        before = len(self.hub.requests)
        for where, mid, kind in ((chat, old["serverId"], "too_old"), (chat, other["serverId"], "not_found"),
                                 ("another_chat", own["serverId"], "not_found"), (chat, "missing", "not_found")):
            with self.subTest(mid=mid, chat=where):
                with self.assertRaises(BackendError) as err:
                    b.recall(where, mid)
                self.assertEqual(err.exception.kind, kind)
        self.assertEqual(len(self.hub.requests), before)

    def test_recalling_a_request_stops_the_core_run(self):
        ack = "🤖 贾维斯处理中…"
        h = Harness(self, platform=platform(), config={"agent": True, "agent_ack_reaction": ack},
                    initialize=False,
                    backend_factory=lambda cfg, data: wb.WeChatBackend(None, data, ack_text=ack, hub_url=self.hub.url))
        h.initialize(secrets={"hub_token": self.hub.token})
        h.sign_in()
        self.assertTrue(wait_until(h.app._catchup_done.is_set))
        m = self.hub.message("wxid_friend", "/agent 写个长报告", direction="outgoing")

        def runs():
            return h.app.store.runs_for_request(m["threadId"], m["serverId"])

        self.assertTrue(wait_until(lambda: any(r["state"] == "running" for r in runs())))
        run = runs()[0]
        ack_id = run["ack_id"]
        ack_hub_id = h.app.backend.store.message(ack_id)[0]["hub_id"]
        send, = [r[2] for r in self.hub.sent("/sends") if r[0] == "POST"]
        self.assertEqual(send["quote"], {"messageId": m["id"], "serverId": m["serverId"]})
        self.assertEqual(send["text"], ack)
        self.hub.recall(m)
        self.assertTrue(wait_until(lambda: h.http.sessions[run["session_id"]]["stopped"]))
        stopped = h.app.store.run_get(run["id"])
        self.assertEqual((stopped["state"], stopped["stop_reason"]), ("stopped", "recalled"))
        self.assertTrue(wait_until(lambda: "recall" in self.hub.messages[ack_hub_id]))
        post, = self.hub.sent("/messages/%s/recall" % ack_hub_id)
        self.assertEqual((post[0], post[2]), ("POST", {"serverId": ack_id}))


class SendTest(Base):
    def test_before_send_runs_after_connect_and_can_cancel_first_post(self):
        b = self.signed_in()
        client = b._native.client
        connect = client._conn
        order = []

        def connection(timeout):
            conn = connect(timeout)
            if getattr(client._gate_tls, "before_send", None) is not None:
                original = conn.connect

                def connected():
                    original()
                    order.append("connected")

                conn.connect = connected
            return conn

        refused = SendRejected("请求已停止", status=409, code="REQUEST_STOPPED")

        def cancel():
            order.append("cancel")
            raise refused

        with patch.object(client, "_conn", side_effect=connection), self.assertRaises(SendRejected) as err:
            b.send(GROUP, "回复", before_send=cancel)
        self.assertIs(err.exception, refused)
        self.assertEqual(order, ["connected", "cancel"])
        self.assertEqual(self.hub.sent("/sends"), [])
        self.assertEqual(b.store.keys("hub_unsure:"), [])
        self.assertFalse(b._native._pending.get(GROUP))

    def test_before_send_rechecks_no_at_retry_and_stops_at_submission(self):
        b = self.signed_in()
        b.store.add_message({"id": "123", "chat": GROUP, "sender": "wxid_bob", "at": int(time.time())})
        self.hub.gone_members.add("wxid_bob")

        def posts():
            return [r for r in self.hub.sent("/sends") if r[0] == "POST"]

        with patch.object(b, "_mention_name", return_value="Bob"):
            for cancel_retry in (True, False):
                with self.subTest(cancel_retry=cancel_retry):
                    before = len(posts())
                    calls = []

                    def check():
                        calls.append(len(posts()) - before)
                        if cancel_retry and len(calls) == 2:
                            raise SendRejected("请求已停止", code="REQUEST_STOPPED")

                    if cancel_retry:
                        with self.assertRaises(SendRejected) as err:
                            b.send(GROUP, "回复", reply_to="123", before_send=check)
                        self.assertEqual(err.exception.code, "REQUEST_STOPPED")
                    else:
                        self.assertTrue(b.send(GROUP, "回复", reply_to="123", before_send=check))
                    self.assertEqual(calls, [0, 1])
                    attempt = posts()[before:]
                    self.assertEqual(len(attempt), 1 if cancel_retry else 2)
                    self.assertIn("mentions", attempt[0][2])
                    if not cancel_retry:
                        self.assertNotIn("mentions", attempt[1][2])
                        self.assertEqual(attempt[1][3]["Idempotency-Key"], attempt[0][3]["Idempotency-Key"] + "-no-at")
                    self.assertEqual(b.store.keys("hub_unsure:"), [])

    def test_posted_send_stops_polling_on_auth_or_permission_loss(self):
        b = self.signed_in()
        link = b._native
        for idx, (status, code) in enumerate(((409, "auth_required"), (409, "profile_keys_missing"),
                                              (401, "http_401"), (403, "permission_denied"))):
            with self.subTest(status=status, code=code):
                clock = Mock(wraps=time)
                clock.monotonic.return_value = 0
                clock.sleep.side_effect = lambda delay: None
                with patch.object(wh, "time", clock), patch.object(
                        link, "_preflight_write_with_gen", return_value=(None, False, 0)), patch.object(
                        link, "_post", return_value={"id": "send-1", "state": "queued"}) as post, patch.object(
                        link, "_get", side_effect=[wh.HubError(status, code), AssertionError("polled after refusal")]
                ) as poll, self.assertRaises(UncertainWriteError) as err:
                    b.send(GROUP, "答复", client_id="poll-%d" % idx)
                self.assertEqual(err.exception.status, status)
                self.assertEqual(err.exception.code, "HUB_POLL_UNAVAILABLE")
                post.assert_called_once()
                poll.assert_called_once_with("/sends/send-1", timeout=10)
                clock.sleep.assert_called_once_with(0.1)
                saved = b.store.get("hub_unsure:om-poll-%d" % idx)
                self.assertEqual(json.loads(saved)["kind"], "text")

    def test_queued_send_polls_early_then_keeps_normal_interval(self):
        b = self.signed_in()
        link = b._native
        clock = Mock(wraps=time)
        clock.monotonic.return_value = 0
        clock.sleep.side_effect = lambda delay: None
        receipt = {"state": "accepted", "serverId": "123", "threadId": GROUP}
        with patch.object(wh, "time", clock), patch.object(
                link, "_preflight_write_with_gen", return_value=(None, False, 0)), patch.object(
                link, "_post", return_value={"id": "send-1", "state": "queued"}), patch.object(
                link, "_get", side_effect=[wh.HubError(503, "unavailable"), receipt]) as poll:
            self.assertEqual(b.send(GROUP, "答复"), "123")
        self.assertEqual([call.args[0] for call in clock.sleep.call_args_list], [0.1, 0.5])
        self.assertEqual(poll.call_count, 2)

    def test_only_possible_inflight_echo_waits_and_stays_history_on_timeout(self):
        b = self.signed_in()
        link = b._native
        clock = Mock(wraps=time)
        clock.time.return_value = clock.monotonic.return_value = 1000
        own = {"id": "echo", "serverId": "123", "threadId": GROUP, "direction": "outgoing", "senderId": b.me,
               "type": 1, "body": "扩展回复"}

        def wait(_):
            clock.time.return_value = clock.monotonic.return_value = clock.time.return_value + wh.OWN_WAIT + 1

        def posted(*args, **kwargs):
            other = dict(own, id="mine", serverId="124", body="！我自己打的")
            self.assertEqual(link.message_event(other, "live")["origin"], "live")
            with patch.object(link, "_get", return_value={"id": "send-1", "state": "queued"}):  # …nor asked of the hub
                other = dict(other, id="mine2", serverId="126", body="！停")
                self.assertEqual(link.message_event(other, "live")["origin"], "live")
            with patch.object(link, "_get", return_value={"id": "send-1", "state": "accepted", "serverId": "999"}):
                early = dict(own, id="hub-early", serverId="")  # the receipt names it by the id it does not have yet
                self.assertEqual(link.message_event(early, "live")["origin"], "local_send")
                self.assertEqual(link.message_event(dict(early, id="hub-mine", serverId="127"), "live")["origin"], "live")
                waiting.reset_mock()
            picture = dict(own, id="picture", serverId="125", type=3, body="")
            self.assertEqual(link.message_event(picture, "live")["origin"], "live")
            waiting.assert_not_called()
            self.assertEqual(link.message_event(own, "live")["origin"], "local_send")
            waiting.assert_called_once()
            return {"status": "unknown"}

        with patch.object(wh, "time", clock), patch.object(link._sent, "wait", side_effect=wait) as waiting, patch.object(
                link, "_get", side_effect=wh.HubError(404, "not_found")), patch.object(link, "_send", side_effect=posted):
            result = link._op_send(1, chat=GROUP, text=own["body"], key="om-inflight")
        self.assertEqual(result["status"], "unknown")

    def test_send_quote_and_mention_and_our_echo_is_not_acted_on(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        q = self.hub.message(GROUP, "谁知道？", sender="wxid_a", mentions_self=True)
        self.assertTrue(wait_until(lambda: got))
        self.hub.members[GROUP] = [{"id": "wxid_a", "username": "wxid_a", "roomDisplayName": "小A",
                                    "nickname": "A"}]
        self.hub.groups[GROUP] = {"id": GROUP, "roomId": GROUP, "name": "项目群", "isInGroup": True}
        self.hub.contacts["wxid_a"] = {"id": "wxid_a", "username": "wxid_a", "nickname": "A", "remark": None}
        mid = b.send(GROUP, "我知道", reply_to=q["serverId"])
        post = [r for r in self.hub.sent("/sends") if r[0] == "POST"][0]
        self.assertTrue(post[3].get("Idempotency-Key", "").startswith("om-"))
        self.assertEqual(post[2]["threadId"], GROUP)
        self.assertEqual(post[2]["mentions"], {"userIds": ["wxid_a"]})
        self.assertEqual(post[2]["quote"], {"messageId": q["id"], "serverId": q["serverId"]})
        sent = [m for m in self.hub.messages.values() if m["direction"] == "outgoing"][0]
        self.assertEqual(mid, sent["serverId"])
        time.sleep(0.5)  # the echo came and went
        self.assertEqual(len(got), 1)

    def test_an_echo_before_the_send_answered_is_still_ours(self):
        self.hub.echo_first = True
        b = self.signed_in()
        got, *_ = self.listen(b)
        b.send("wxid_friend", "/agent 不是命令，是回复")
        time.sleep(0.6)
        self.assertEqual(got, [])

    def test_our_message_synced_back_first_as_live_is_still_ours(self):
        self.hub.echo_origin = "live"
        b = self.signed_in()
        got, *_ = self.listen(b)
        b.send("wxid_friend", "/agent 这是回复，不是命令")
        time.sleep(0.6)
        self.assertEqual(got, [])

    def test_a_lost_answer_not_found_yet_is_unknown_never_not_sent(self):
        self.hub.send_outcome = "lost_answer"
        self.hub.lookup_missing = True
        b = self.signed_in()
        with self.assertRaises(BackendError) as e:
            b.send("wxid_friend", "回复一下")
        self.assertNotIsInstance(e.exception, SendRejected)  # the core never sends it again
        self.assertEqual(len([r for r in self.hub.sent("/sends") if r[0] == "POST"]), 1)

    def test_the_same_text_twice_both_ours(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        b.send("wxid_friend", "收到")
        b.send("wxid_friend", "收到")
        time.sleep(0.6)
        self.assertEqual(got, [])
        self.hub.message("wxid_friend", "收到", direction="outgoing", origin="local_send")  # now the user's
        self.assertTrue(wait_until(lambda: got))
        self.assertTrue(got[0].mine)

    def test_a_group_quote_never_shows_a_private_remark(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        q1 = self.hub.message(GROUP, "问题一", sender="wxid_a", mentions_self=True)
        q2 = self.hub.message(GROUP, "问题二", sender="wxid_b", mentions_self=True)
        self.assertTrue(wait_until(lambda: len(got) == 2))
        self.hub.contacts["wxid_a"] = {"id": "wxid_a", "username": "wxid_a", "nickname": "A", "remark": "老板"}
        self.hub.members[GROUP] = [{"id": "wxid_a", "username": "wxid_a", "roomDisplayName": "小A", "nickname": "A"},
                                   {"id": "wxid_b", "username": "wxid_b", "roomDisplayName": "小B", "nickname": "B"}]
        self.hub.contacts["wxid_b"] = {"id": "wxid_b", "username": "wxid_b", "nickname": "B", "remark": None}
        q3 = self.hub.message(GROUP, "问题三", sender="wxid_c", mentions_self=True)  # not a contact (a former one?)
        self.assertTrue(wait_until(lambda: len(got) == 3))
        b.send(GROUP, "答一", reply_to=q1["serverId"])
        b.send(GROUP, "答二", reply_to=q2["serverId"])
        b.send(GROUP, "答三", reply_to=q3["serverId"])
        posts = [r[2] for r in self.hub.sent("/sends") if r[0] == "POST"]
        self.assertNotIn("quote", posts[0])  # the user's remark for A would be shown to the group
        self.assertEqual(posts[0]["mentions"], {"userIds": ["wxid_a"]})
        self.assertEqual(posts[1]["quote"]["serverId"], q2["serverId"])  # B has none: quoted
        self.assertNotIn("quote", posts[2])  # not known to have none
        kept = b.store.message(b.history(GROUP)[-3].id)[0]
        self.assertEqual(kept.get("parent"), "")  # the local copy says what went out: no quote

    def test_a_direct_quote_never_shows_a_private_remark_either(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        q = self.hub.message("wxid_friend", "在吗")
        self.assertTrue(wait_until(lambda: got))
        self.hub.contacts["wxid_friend"] = {"id": "wxid_friend", "username": "wxid_friend", "nickname": "F",
                                            "remark": "张总"}
        b.send("wxid_friend", "在", reply_to=q["serverId"])
        post = [r[2] for r in self.hub.sent("/sends") if r[0] == "POST"][0]
        self.assertNotIn("quote", post)

    def test_after_signing_out_here_nothing_goes_out(self):
        b = self.signed_in()
        b.logout()
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "退出后不该发")
        self.assertEqual([r for r in self.hub.sent("/sends") if r[0] == "POST"], [])

    def test_a_send_with_no_known_outcome_is_told_by_its_own_record(self):
        """Its outcome was not known when it was made (the answer lost, the record not in yet); its echo is told by
        the hub's record of that send (its key), and the user's own lines in that chat stay theirs."""
        self.hub.send_outcome = "lost_answer"
        self.hub.lookup_missing_once = True
        b = self.signed_in()
        got, *_ = self.listen(b)
        with self.assertRaises(BackendError):
            b.send("wxid_friend", "/agent 扩展自己的话")  # unknown: never sent again
        self.assertTrue(wait_until(lambda: b.store.keys("hub_unsure:") == []), "its echo told: the record went")
        self.hub.message("wxid_friend", "/agent 我自己打的", direction="outgoing", origin="local_send")
        self.assertTrue(wait_until(lambda: got))
        time.sleep(0.3)
        self.assertEqual([g.text for g in got], ["/agent 我自己打的"])

    def test_a_record_that_cannot_say_which_message_is_ours(self):
        self.hub.send_outcome = "needs_review"  # it may have gone out; the hub keeps no ids for it
        b = self.signed_in()
        got, *_ = self.listen(b)
        with self.assertRaises(BackendError):
            b.send("wxid_friend", "/agent 扩展的")
        self.hub.message("wxid_friend", "/agent 扩展的", direction="outgoing", origin="live")  # WeChat syncs it back
        self.hub.message("wxid_other", "/agent 我的", direction="outgoing", origin="local_send")
        self.assertTrue(wait_until(lambda: got))
        time.sleep(0.3)
        self.assertEqual([g.text for g in got], ["/agent 我的"])

    def test_two_unsure_sends_one_failed_the_others_echo_is_ours(self):
        b = self.signed_in()
        link = b._native
        self.hub.sends["s1"] = {"id": "s1", "_key": "k1", "state": "failed", "serverId": None, "errorCode": "x"}
        self.hub.sends["s2"] = {"id": "s2", "_key": "k2", "state": "accepted", "serverId": "777",
                                "localMessageId": "msg:x"}
        link.remember_pending("wxid_friend", time.time(), "k1")
        link.remember_pending("wxid_friend", time.time(), "k2")
        self.assertTrue(link._own("wxid_friend", "msg:x", "777"))
        self.assertFalse(link._own("wxid_friend", "msg:y", "778"))  # the user's own, once both are settled

    def test_one_whose_echo_comes_after_a_restart_is_still_ours(self):
        self.hub.send_outcome = "silent"  # taken, not gone out yet
        saved = wh.SEND_WAIT
        wh.SEND_WAIT = 1.0
        self.addCleanup(setattr, wh, "SEND_WAIT", saved)
        b = self.signed_in()
        with self.assertRaises(BackendError):
            b.send("wxid_z", "/agent 第二条")
        self.assertEqual(len(b.store.keys("hub_unsure:")), 1)
        b.close()  # the extension restarts; meanwhile the hub sends it
        s = list(self.hub.sends.values())[-1]
        m = self.hub.message("wxid_z", "/agent 第二条", direction="outgoing", origin="local_send", commit=False)
        s.update(state="accepted", serverId=m["serverId"], localMessageId=m["id"])
        b2 = self.backend()
        b2.restore({"v": 1, "hub": True, "account": "wxid_me"})
        got2, *_ = self.listen(b2)
        self.hub.push("message.committed", {"messageId": m["id"], "threadId": "wxid_z", "origin": "local_send",
                                            "direction": "outgoing"})
        self.hub.message("wxid_other", "/agent 重启后", direction="outgoing", origin="local_send")
        self.assertTrue(wait_until(lambda: got2))
        time.sleep(0.3)
        self.assertEqual([g.text for g in got2], ["/agent 重启后"])
        self.assertEqual(b2.store.keys("hub_unsure:"), [])

    def test_a_lost_answer_is_looked_up_never_sent_again(self):
        self.hub.send_outcome = "lost_answer"
        b = self.signed_in()
        got, *_ = self.listen(b)
        mid = b.send("wxid_friend", "回复一下")
        posts = [r for r in self.hub.sent("/sends") if r[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertTrue(any("by-idempotency-key" in r[1] for r in self.hub.requests))
        self.assertTrue(mid)
        time.sleep(0.6)
        self.assertEqual(got, [])  # its echo is ours

    def test_the_same_words_typed_later_are_the_users(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        b.send("wxid_friend", "好的")
        time.sleep(0.6)
        self.hub.message("wxid_friend", "好的", direction="outgoing", origin="local_send")
        self.assertTrue(wait_until(lambda: got))
        self.assertTrue(got[0].mine)

    def test_wecom_groups_get_no_structured_at_and_old_messages_are_quoted(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        wecom = "456@im.chatroom"
        self.hub.message(wecom, "", sender="wxid_a", wire=3)
        old = self.hub.message("wxid_friend", "以前的消息", commit=False)
        b.store.add_message({"id": old["serverId"], "chat": "wxid_friend", "sender": "wxid_friend", "text": "以前的消息",
                             "at": 1, "quotable": True, "content": "以前的消息"})  # kept before the hub: no hub id
        self.assertTrue(wait_until(lambda: got))
        self.hub.contacts["wxid_friend"] = {"id": "wxid_friend", "username": "wxid_friend", "nickname": "F",
                                            "remark": None}
        b.send(wecom, "收到", reply_to=got[0].id)
        b.send("wxid_friend", "回你", reply_to=old["serverId"])
        posts = [r[2] for r in self.hub.sent("/sends") if r[0] == "POST"]
        self.assertNotIn("mentions", posts[0])
        self.assertEqual(posts[1]["quote"], {"messageId": old["id"], "serverId": old["serverId"]})

    def test_an_answer_to_someone_who_left_goes_without_the_at(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        q = self.hub.message(GROUP, "问一下", sender="wxid_gone", mentions_self=True)
        self.assertTrue(wait_until(lambda: got))
        self.hub.gone_members = {"wxid_gone"}
        mid = b.send(GROUP, "答复", reply_to=q["serverId"])
        self.assertTrue(mid)
        posts = [r[2] for r in self.hub.sent("/sends") if r[0] == "POST"]
        self.assertNotIn("mentions", posts[-1])
        time.sleep(0.5)
        self.assertEqual(len(got), 1)  # its echo is ours

    def test_outcomes(self):
        b = self.signed_in()
        self.hub.send_outcome = "failed"
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "a")
        self.hub.send_outcome = "refuse"
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "b")
        self.hub.send_outcome = "needs_review"
        with self.assertRaises(BackendError) as e:
            b.send("wxid_friend", "c")
        self.assertNotIsInstance(e.exception, SendRejected)
        self.assertIn("不会自动重发", e.exception.message)


class ReadsGroupsMediaTest(Base):
    def test_a_chat_read_on_the_phone_or_in_the_desktop_app_is_done(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.message("wxid_friend", "在吗")
        self.hub.message("wxid_other", "在吗")
        self.assertTrue(wait_until(lambda: len(got) == 2))
        time.sleep(1.1)  # read a second later (the same second cannot tell which came first)
        self.hub.read("wxid_friend")  # on the phone
        self.hub.read("wxid_other", origin=None)  # in the desktop app (no origin)
        self.assertTrue(wait_until(lambda: len(self.done) == 2))
        states = b.chat_done_states(["wxid_friend", "wxid_other"])
        self.assertIsNotNone(states.get("wxid_friend"))
        self.assertIsNotNone(states.get("wxid_other"))

    def test_a_recalled_picture_is_not_served(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        m = self.hub.message("wxid_friend", "", wire=3)
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        self.hub.blobs["asset_r"] = png
        self.hub.assets[m["id"]] = [{"id": "asset_r", "kind": "image", "variant": "original", "state": "pending",
                                     "contentUrl": None, "byteLength": None, "retryable": True}]
        self.assertTrue(wait_until(lambda: got))
        ev, st, _ = b.fetch_media(m["serverId"], wait=10)
        self.assertEqual(st["state"], "done")
        path = st["files"]["image"]
        self.hub.recall(m)
        self.assertTrue(wait_until(lambda: not os.path.exists(path)))
        with self.assertRaises(BackendError):
            b.media("wx:" + m["serverId"], 1 << 20)

    def test_a_recall_seen_only_in_a_catch_up_drops_the_media(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        m = self.hub.message("wxid_friend", "", wire=3)
        self.hub.blobs["asset_z"] = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        self.hub.assets[m["id"]] = [{"id": "asset_z", "kind": "image", "variant": "original", "state": "pending",
                                     "contentUrl": None, "byteLength": None, "retryable": True}]
        self.assertTrue(wait_until(lambda: got))
        ev, st, _ = b.fetch_media(m["serverId"], wait=10)
        path = st["files"]["image"]
        m.update(type=10000, body="[Message recalled]", recall={"observedAt": "x"})  # recalled while away
        out = b._native.message_event(m, "catchup")
        self.assertTrue(out.get("update"))
        b._on_event(out, lambda msg: None)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(b.store.message(m["serverId"])[0]["type"], "SYSTEM")

    def test_a_message_the_core_did_not_take_comes_again(self):
        b = self.signed_in()
        stop = threading.Event()
        self.addCleanup(stop.set)
        calls = []

        def on_message(msg):
            calls.append(msg.text)
            if len(calls) == 1:
                raise RuntimeError("the core could not take it now")

        errors = []

        def run():
            while not stop.is_set():
                try:
                    b.listen(on_message, lambda s, r: None, stop)
                except BackendError as e:
                    errors.append(e.message)
                    time.sleep(0.2)

        threading.Thread(target=run, daemon=True).start()
        self.assertTrue(wait_until(lambda: self.hub.streams >= 1))
        time.sleep(0.3)
        self.hub.message("wxid_friend", "/agent 再来一次")
        self.assertTrue(wait_until(lambda: len(calls) >= 2, timeout=10), (calls, errors))
        self.assertEqual(calls[:2], ["/agent 再来一次", "/agent 再来一次"])

    def test_a_read_through_the_hub_covers_its_second(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        m = self.hub.message("wxid_friend", "在吗")
        self.assertTrue(wait_until(lambda: got))
        self.hub.push("thread.read-state", {"threadId": "wxid_friend", "readScope": "thread",
                                            "throughTime": wh.seconds(m["createdAt"])})
        self.assertTrue(wait_until(lambda: self.done))
        self.assertIsNotNone(b.chat_done_states(["wxid_friend"]).get("wxid_friend"))

    def test_a_recall_renews_the_kept_text(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        m = self.hub.message("wxid_friend", "说错了")
        self.assertTrue(wait_until(lambda: got))
        self.hub.recall(m)
        self.assertTrue(wait_until(lambda: any(h.text == "[撤回了一条消息]" for h in self.history)))
        self.assertEqual(b.store.message(m["serverId"])[0]["text"], "[撤回了一条消息]")
        self.assertEqual(len(got), 1)

    def test_a_group_left_on_the_phone_is_gone(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        self.hub.groups[GROUP] = {"id": GROUP, "roomId": GROUP, "name": "项目群", "isInGroup": False}
        self.hub.push("group.updated", {"groupId": GROUP, "origin": "live", "source": "remote_sync"})
        self.assertTrue(wait_until(lambda: self.gone == [GROUP]))

    def test_groups_and_one_left(self):
        b = self.signed_in()
        self.hub.groups = {GROUP: {"id": GROUP, "roomId": GROUP, "name": "项目群", "isInGroup": True},
                           "9@chatroom": {"id": "9@chatroom", "roomId": "9@chatroom", "name": "旧群",
                                          "isInGroup": False}}
        b._refresh_groups(full=True)
        # the list names them; the member check (each group's own isInGroup) finds the one left
        self.assertTrue(wait_until(lambda: self.gone == ["9@chatroom"]))
        self.assertTrue(wait_until(lambda: [c.name for c in b.group_candidates(10)] == ["项目群"]))
        self.assertTrue(any("group-sync" in r[1] for r in self.hub.requests))

    def test_a_live_lookup_names_without_saying_what_it_is(self):
        b = self.signed_in()
        self.hub.lookup["stranger_1"] = "陌生人"
        self.assertEqual(b.user_name("stranger_1"), "陌生人")
        self.assertNotIn("stranger_1", wb.PERSONS)
        self.assertNotIn("stranger_1", wb.BUSINESS)

    def test_kinds_from_the_hub(self):
        b = self.signed_in()
        self.hub.contacts["qqtech"] = {"id": "qqtech", "username": "qqtech", "nickname": "腾讯科技",
                                       "classification": {"category": "business"}}
        self.hub.contacts["alice_x"] = {"id": "alice_x", "username": "alice_x", "nickname": "Alice",
                                        "classification": {"category": "unknown"}}
        b.store.add_message({"id": "1", "chat": "qqtech", "at": 1})
        b.store.add_message({"id": "2", "chat": "alice_x", "at": 1})
        kinds = b.people_kinds(["qqtech", "alice_x"])
        self.assertEqual(kinds.get("qqtech"), "bot")
        self.assertIn("qqtech", wb.BUSINESS)
        self.assertNotIn("alice_x", wb.PERSONS)  # the hub could not say: still undecided

    def test_a_picture_is_fetched_from_the_hub(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        m = self.hub.message("wxid_friend", "", wire=3)
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        self.hub.blobs["asset_orig"] = png
        self.hub.blobs["asset_thumb"] = b"\xff\xd8\xff" + b"t" * 16
        thumb_url = "/v1/accounts/account-1/media/asset_thumb/content"
        # the thumbnail is there already (the hub fetches it by itself); the original only when asked for
        self.hub.assets[m["id"]] = [
            {"id": "asset_orig", "kind": "image", "variant": "original", "state": "pending", "contentUrl": None,
             "byteLength": None, "retryable": True},
            {"id": "asset_thumb", "kind": "image", "variant": "thumbnail", "state": "available",
             "contentUrl": thumb_url, "byteLength": 19, "retryable": True}]
        self.assertTrue(wait_until(lambda: got))
        ev, st, text = b.fetch_media(m["serverId"], wait=10)
        self.assertEqual(st["state"], "done", st)
        with open(st["files"]["image"], "rb") as f:
            self.assertEqual(f.read(), png)
        self.assertIn("本地文件", text)


class MediaFailuresTest(Base):
    def image(self, b, got):
        m = self.hub.message("wxid_friend", "", wire=3)
        self.hub.assets[m["id"]] = [{"id": "asset_o", "kind": "image", "variant": "original", "state": "pending",
                                     "contentUrl": None, "byteLength": None, "retryable": True}]
        self.assertTrue(wait_until(lambda: got))
        return m

    def test_a_failed_job_ends_the_fetch_at_once(self):
        self.hub.job_fail = "media_integrity_failed"
        b = self.signed_in()
        got, *_ = self.listen(b)
        m = self.image(b, got)
        t0 = time.time()
        ev, st, text = b.fetch_media(m["serverId"], wait=30)
        self.assertLess(time.time() - t0, 10)
        self.assertIn("media_integrity_failed", text)

    def test_a_cut_download_is_not_kept(self):
        b = self.signed_in()
        got, *_ = self.listen(b)
        m = self.image(b, got)
        self.hub.blobs["asset_o"] = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        self.hub.cut["asset_o"] = 10
        ev, st, text = b.fetch_media(m["serverId"], wait=30)
        self.assertNotIn("image", (st or {}).get("files") or {})
        self.assertIn("没能下载", text)


class GroupNoticeTest(Base):
    def test_the_notice_agentwechat_keeps(self):
        b = self.signed_in()
        self.hub.groups[GROUP] = {"id": GROUP, "roomId": GROUP, "name": "项目群", "isInGroup": True,
                                  "announcement": "周六 9 点集合"}
        n = b.group_notice(GROUP)
        self.assertEqual((n["text"], n["editor"], n["published_at"], n["saved"]), ("周六 9 点集合", "", 0, True))
        from openmate_wechat import notice_tools

        class App:
            backend = b
            signed_in = True

        out = notice_tools(App())["matewechat_group_notice"][1]({"chat": GROUP})
        self.assertEqual(out, "群（chat=%s）的群公告：\n（这是 AgentWechat 保存的公告，读不到发布人和发布时间）\n\n"
                              "周六 9 点集合" % GROUP)
        self.hub.groups[GROUP]["announcement"] = None
        self.assertEqual(b.group_notice(GROUP)["text"], "")
        with self.assertRaises(BackendError):
            b.group_notice("999@chatroom")  # not a group AgentWechat has


class MessageShapesTest(unittest.TestCase):
    """The hub's message shapes (v2.7.1) as the program's message events."""

    def link(self):
        link = wh.HubLink(wh.HubClient("http://127.0.0.1:9", "test-token-0123456789"))
        link.account, link.me = "account-1", "wxid_me"
        link._file_media = lambda hub_id, name: {"kind": "file", "url": "hub:%s:original" % hub_id,
                                                 "aes_key": "hub", "name": "报告.pdf", "size": 12}
        return link

    def msg(self, **kw):
        m = {"id": "msg_x", "threadId": GROUP, "serverId": "77", "senderId": "wxid_a", "direction": "incoming",
             "type": 1, "appMessageType": None, "body": "hi", "createdAt": "2026-11-18T10:00:00Z", "link": None,
             "quote": None, "mentions": {"state": "known", "self": False, "all": False, "userIds": [],
                                         "source": None}}
        m.update(kw)
        return m

    def test_shapes(self):
        L = self.link()
        ev = L.message_event(self.msg(), "live")
        self.assertEqual((ev["id"], ev["hub_id"], ev["sender"], ev["text"], ev["at"], ev["quotable"]),
                         ("77", "msg_x", "wxid_a", "hi", 1794996000, True))
        f = L.message_event(self.msg(type=49, appMessageType=6, body=None), "live")
        self.assertEqual((f["type"], f["text"], f["media"]["url"]), ("FILE", "[文件] 报告.pdf", "hub:msg_x:original"))
        r = L.message_event(self.msg(type=49, appMessageType=19, body="[Chat History] 群聊记录\n小A: 你好"), "live")
        self.assertEqual(r["text"], "[聊天记录] 群聊记录\n小A: 你好")
        q = L.message_event(self.msg(type=49, appMessageType=57, body="同意",
                                     quote={"serverId": "55", "senderId": "wxid_b", "embeddedText": "提案"}), "live")
        self.assertEqual((q["type"], q["text"], q["parent"], q["quoted_text"], q["quotable"]),
                         ("TEXT", "同意", "55", "提案", False))
        img = L.message_event(self.msg(type=3, body=None), "live")
        self.assertEqual((img["text"], img["media"]["mid"], img["media"]["thumb"]),
                         ("[图片]", "hub:msg_x:original", "hub:msg_x:thumbnail"))
        rc = L.message_event(self.msg(type=10000, body="[Message recalled]", recall={"observedAt": "x"}), "live")
        self.assertEqual((rc["type"], rc["text"]), ("SYSTEM", "[撤回了一条消息]"))
        me = L.message_event(self.msg(direction="outgoing", senderId="wxid_me"), "live")
        self.assertTrue(me["mine"])
        self.assertEqual(me["sender"], "wxid_me")
        at = L.message_event(self.msg(mentions={"state": "known", "self": True, "all": False, "userIds": ["wxid_me"],
                                                "source": "msgsource.atuserlist"}), "live")
        self.assertTrue(at["at_me"])

    def test_a_group_note_keeps_its_whole_list(self):
        L = self.link()
        body = "#接龙 周六羽毛球\n\n1. 张三\n2. 李四"
        n = L.message_event(self.msg(type=49, appMessageType=53, body=body, link={"title": "#接龙 周六羽毛球"}), "live")
        self.assertEqual((n["type"], n["text"]), ("CARD", "[接龙] 共 2 条\n" + body))
        summary = {"kind": "group_note", "noteId": "1_2", "title": "#接龙 周六羽毛球", "format": "写名字", "extra": "周五截止",
                   "entries": [{"text": "张三"}, {"text": "李四", "senderId": "wxid_b"}]}
        n = L.message_event(self.msg(type=49, appMessageType=53, body=None, summary=summary), "live")
        self.assertEqual(n["text"], "[接龙] 共 2 条\n#接龙 周六羽毛球\n写名字\n\n1. 张三\n2. 李四\n\n周五截止")
        self.assertEqual(L.message_event(self.msg(type=49, appMessageType=53, body=None), "live")["text"], "[接龙]")
        odd = L.message_event(self.msg(type=49, appMessageType=53, body="#接龙 周六\n说明 3. 不算\n12345. 也不算"), "live")
        self.assertEqual(odd["text"], "[接龙] #接龙 周六\n说明 3. 不算\n12345. 也不算", "no numbered line: no count")
        link = L.message_event(self.msg(type=49, appMessageType=5, body=None, link={"title": "文章"}), "live")
        self.assertEqual(link["text"], "[链接] 文章", "other cards are as before")

    def test_an_error_frame_ends_the_stream(self):
        import http.server

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b": connected\n\nid: 1\ndata: {\"cursor\":\"1\",\"kind\":\"x\",\"data\":{}}\n\n"
                                 b"event: error\ndata: {\"error\":{\"code\":\"event_cursor_expired\"}}\n\n")

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.handle_request, daemon=True).start()
        self.addCleanup(srv.server_close)
        c = wh.HubClient("http://127.0.0.1:%d" % srv.server_address[1], "test-token-0123456789")
        got = []
        with self.assertRaises(wh.HubDown):
            for item in c.events("/s", threading.Event()):
                got.append(item)
        self.assertEqual([g[0] for g in got], [wh.OPEN, "1"])


if __name__ == "__main__":
    unittest.main()

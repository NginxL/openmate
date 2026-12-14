"""lark-cli's user sign-in gone for ten awake minutes is told once (P0), and its return once (P2)."""

import json
import logging
import os
import sqlite3
import subprocess
import tempfile
import threading
import types
import unittest

from test_agenda import NOW, TZ

from openmate_core.hub import HubError
from openmate_core.store import Store
from openmate_feishu import cli_watch
from openmate_feishu.approvals import Approvals
from openmate_feishu.cli_watch import CliWatch
from openmate_feishu.larkcli import LarkCLI
from openmate_feishu.mail import Mail
from openmate_feishu.meetings import Meetings

MANIFEST = {"permissions": {"hub": ["notify", "inbox.read"]}}
HINT = "lark-cli --profile example auth login"


class Hub:
    available = True

    def __init__(self):
        self.sent = []
        self.error = None
        self.result = {"sent": True}

    def request(self, method, path, body=None, query=None, timeout=None):
        self.sent.append((method, path, body))
        if self.error is not None:
            raise self.error
        return self.result


class Clocks:
    """The wall clock and the monotonic one (which stands still while the computer sleeps)."""

    def __init__(self):
        self.wall, self.mono = NOW, 1000.0

    def awake(self, seconds):
        self.wall += seconds
        self.mono += seconds

    def asleep(self, seconds):
        self.wall += seconds


def quiet(test):
    """No log lines on the test run's stderr (assertLogs still sees them)."""
    logger = logging.getLogger("openmate.feishu.larkcli")
    handler = logging.NullHandler()
    logger.addHandler(handler)
    test.addCleanup(logger.removeHandler, handler)


class CliWatchTest(unittest.TestCase):
    def setUp(self):
        quiet(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(os.path.join(tmp.name, "openmate.db"))
        self.addCleanup(self.store.close)
        self.hub = Hub()
        self.app = types.SimpleNamespace(store=self.store, hub=self.hub, manifest=MANIFEST, hub_scopes=None, tz=TZ,
                                         cid="matefeishu", closing=threading.Event(), config={})
        self.clocks = Clocks()
        self.watch = self.restart()

    def restart(self):
        self.watch = CliWatch(self.app, wall=lambda: self.clocks.wall, mono=lambda: self.clocks.mono)
        self.app.cli_watch = self.watch
        return self.watch

    def levels(self):
        return [body["push_level"] for _, _, body in self.hub.sent]

    def test_gone_for_ten_awake_minutes_over_two_checks_is_told_once(self):
        self.watch.saw(False, HINT)
        self.assertEqual(self.hub.sent, [], "the first check tells nothing")
        self.clocks.awake(540)
        self.watch.saw(False, HINT)
        self.assertEqual(self.hub.sent, [], "nine minutes is not ten")
        self.clocks.awake(120)
        self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0"])
        method, path, body = self.hub.sent[0]
        self.assertEqual((method, path), ("POST", "/api/v1/notify"))
        self.assertIn(HINT, body["body"])
        self.assertIn("邮件、审批和任务、会议纪要、日程都停了", body["body"])
        self.assertTrue(body["id"].startswith("openmate-larkcli-"))
        for _ in range(4):
            self.clocks.awake(900)
            self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0"], "told once")

    def test_back_after_the_notice_is_said_once(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(660)
        self.watch.saw(False, HINT)
        self.clocks.awake(300)
        self.watch.saw(True)
        self.watch.saw(True)
        self.assertEqual(self.levels(), ["P0", "P2"])
        self.assertIn("现在已经恢复", self.hub.sent[1][2]["body"])
        self.assertEqual(self.hub.sent[0][2]["id"], self.hub.sent[1][2]["id"])

    def test_back_before_any_notice_says_nothing(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(300)
        self.watch.saw(True)
        self.clocks.awake(660)
        self.watch.saw(False, HINT)  # a new fault: its clock starts again
        self.assertEqual(self.hub.sent, [])

    def test_a_closed_lid_is_not_time_gone(self):
        self.watch.saw(False, HINT)
        self.clocks.asleep(5 * 3600)
        self.clocks.awake(60)
        self.watch.saw(False, HINT)
        self.assertEqual(self.hub.sent, [], "five hours asleep and one minute awake")
        self.clocks.awake(560)
        self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0"])

    def test_a_restart_neither_starts_the_clock_again_nor_tells_twice(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(400)
        self.watch.saw(False, HINT)
        self.restart()
        self.clocks.awake(300)
        self.watch.saw(False, HINT)  # the first check of this run only notes the clock
        self.assertEqual(self.hub.sent, [])
        self.clocks.awake(300)
        self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0"], "400 s before the restart and 300 s after")
        self.restart()
        for _ in range(3):
            self.clocks.awake(900)
            self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0"], "not told again after a restart")
        self.restart()
        self.watch.saw(True)
        self.assertEqual(self.levels(), ["P0", "P2"], "the return is still said after a restart")
        self.assertIsNone(json.loads(self.store.meta_get(cli_watch.META))["fault"])

    def test_without_the_notify_permission_only_one_log_line(self):
        self.app.hub_scopes = frozenset({"inbox.read"})
        with self.assertLogs("openmate.feishu.larkcli", logging.WARNING) as logs:
            self.watch.saw(False, HINT)
            for _ in range(4):
                self.clocks.awake(660)
                self.watch.saw(False, HINT)
        self.assertEqual(self.hub.sent, [])
        self.assertEqual(sum("no notify permission" in line for line in logs.output), 1)
        self.watch.saw(True)
        self.assertEqual(self.hub.sent, [], "nothing was told, so nothing is said back")

    def test_a_manifest_without_notify_sends_nothing(self):
        self.app.manifest = {"permissions": {"hub": ["inbox.read"]}}
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        self.watch.saw(False, HINT)
        self.assertEqual(self.hub.sent, [])

    def test_a_send_the_hub_never_got_is_tried_again_and_a_refusal_is_final(self):
        self.hub.error = HubError(503, "offline", "machine_offline", retryable=True, delivered="none")
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        self.watch.saw(False, HINT)
        self.assertEqual(len(self.hub.sent), 1)
        self.hub.error = None
        self.clocks.awake(900)
        self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0", "P0"], "certainly not delivered: asked again at the next check")
        self.watch.saw(True)
        self.hub.sent.clear()
        self.hub.error = HubError(403, "forbidden", "scope_missing")
        self.watch.saw(False, HINT)
        self.clocks.awake(3700)
        self.watch.saw(False, HINT)
        self.clocks.awake(900)
        self.watch.saw(False, HINT)
        self.assertEqual(len(self.hub.sent), 1, "refused: not asked again")
        self.watch.saw(True)
        self.assertEqual(len(self.hub.sent), 1, "never told, so the return is not said")

    def test_a_sign_in_that_keeps_coming_and_going_is_told_once_an_hour(self):
        for _ in range(3):
            self.watch.saw(False, HINT)
            self.clocks.awake(700)
            self.watch.saw(False, HINT)
            self.watch.saw(True)
            self.clocks.awake(60)
        self.assertEqual(self.levels(), ["P0", "P2"])
        self.clocks.awake(3600)
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0", "P2", "P0"])

    def test_a_return_reported_while_the_alert_is_on_its_way_waits_for_its_answer(self):
        asked, go = threading.Event(), threading.Event()
        real = self.hub.request

        def request(method, path, body=None, query=None, timeout=None):
            if body["push_level"] == "P0":
                asked.set()
                go.wait(5)
                self.hub.sent.append((method, path, body))
                raise HubError(503, "offline", "manager_offline", retryable=True, delivered="none")
            return real(method, path, body, query, timeout)

        self.hub.request = request
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        alert = threading.Thread(target=self.watch.saw, args=(False, HINT))
        alert.start()
        self.assertTrue(asked.wait(5))
        back = threading.Thread(target=self.watch.saw, args=(True,))  # another reader: the sign-in is back
        back.start()
        back.join(0.5)  # (it waits for the alert's answer: nothing to see yet)
        go.set()
        alert.join(5)
        back.join(5)
        self.assertEqual(self.levels(), ["P0"], "the alert never reached the user: its return is not said either")

    def test_three_readers_failing_within_seconds_spend_one_try(self):
        self.hub.error = HubError(503, "offline", "manager_offline", retryable=True, delivered="none")
        self.watch.saw(False, HINT)
        self.clocks.awake(900)
        for _ in range(3):  # mail, approvals and meetings, a second apart
            self.watch.saw(False, HINT)
            self.clocks.awake(1)
        self.assertEqual(len(self.hub.sent), 1)
        self.hub.error = None
        self.clocks.awake(cli_watch.RETRY_FIRST)
        self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0", "P0"], "the hub back: told")
        self.assertEqual(self.hub.sent[1][2]["push_level"], "P0")
        for _ in range(3):
            self.clocks.awake(900)
            self.watch.saw(False, HINT)
        self.assertEqual(len(self.hub.sent), 2, "told once")

    def test_a_return_the_hub_never_got_is_told_at_a_later_check(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        self.watch.saw(False, HINT)
        self.hub.error = HubError(503, "offline", "manager_offline", retryable=True, delivered="none")
        self.watch.saw(True)
        self.hub.error = None
        self.watch.saw(True)  # too soon after
        self.assertEqual(self.levels(), ["P0", "P2"])
        self.clocks.awake(cli_watch.RETRY_FIRST)
        self.watch.saw(True)
        self.watch.saw(True)
        self.assertEqual(self.levels(), ["P0", "P2", "P2"], "tried again once, then over")

    def test_a_return_that_cannot_be_written_down_is_not_said_yet(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        self.watch.saw(False, HINT)
        real = self.store.meta_set

        def broken(key, value):
            raise sqlite3.OperationalError("database is locked")

        self.store.meta_set = broken
        try:
            self.watch.saw(True)
        finally:
            self.store.meta_set = real
        self.assertEqual(self.levels(), ["P0"], "not written down first: not asked")
        self.watch.saw(True)
        self.watch.saw(True)
        self.assertEqual(self.levels(), ["P0", "P2"])

    def test_a_return_asked_when_the_process_stopped_is_not_said_again(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        self.watch.saw(False, HINT)
        doc = json.loads(self.store.meta_get(cli_watch.META))
        doc["fault"]["back"] = "sending"  # its return asked of the hub, then the process stopped
        self.store.meta_set(cli_watch.META, json.dumps(doc))
        self.restart()
        self.watch.saw(True)
        self.assertEqual(self.levels(), ["P0"])

    def test_an_alert_that_cannot_be_written_down_is_not_sent_yet(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        real = self.store.meta_set

        def broken(key, value):
            raise sqlite3.OperationalError("database is locked")

        self.store.meta_set = broken
        try:
            self.watch.saw(False, HINT)
        finally:
            self.store.meta_set = real
        self.assertEqual(self.hub.sent, [])
        self.clocks.awake(60)
        self.watch.saw(False, HINT)
        self.assertEqual(self.levels(), ["P0"])

    def test_closing_tells_nothing(self):
        self.watch.saw(False, HINT)
        self.clocks.awake(700)
        self.app.closing.set()
        self.watch.saw(False, HINT)
        self.assertEqual(self.hub.sent, [])


class ReadersReportTest(unittest.TestCase):
    """The identity checks of mail, approvals and meetings report what they found; nothing else does."""

    def setUp(self):
        quiet(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(os.path.join(tmp.name, "openmate.db"))
        self.addCleanup(self.store.close)
        self.app = types.SimpleNamespace(store=self.store, hub=Hub(), manifest=MANIFEST, hub_scopes=None, tz=TZ,
                                         cid="matefeishu", closing=threading.Event(), mark_changed=lambda *a: None,
                                         config={"lark_cli": "/bin/sh", "lark_cli_profile": "example"})
        self.found = []
        self.app.cli_watch = types.SimpleNamespace(saw=lambda available, hint="": self.found.append((available, hint)))
        self.status = {"identities": {"user": {"available": False}}}
        self.reply = None

    def run_cli(self, args, **_):
        if args[3:5] == ["auth", "status"]:
            if self.reply is not None:
                return self.reply
            return subprocess.CompletedProcess(args, 0, json.dumps(self.status), "")
        return subprocess.CompletedProcess(args, 1, "", json.dumps({"ok": False, "error": {"message": "boom"}}))

    def cli(self):
        return LarkCLI(self.app.config, run=self.run_cli, store=self.store)

    def test_mail_approvals_and_meetings_report_each_check(self):
        for make in (lambda: Approvals(self.app, self.cli(), clock=lambda: NOW),
                     lambda: Mail(self.app, self.cli(), clock=lambda: NOW),
                     lambda: Meetings(self.app, cli=self.cli(), clock=lambda: NOW)):
            self.found.clear()
            worker = make()
            with self.subTest(worker=type(worker).__name__):
                worker.sync()
                self.assertEqual(self.found, [(False, HINT)])
                self.status = {"identities": {"user": {"available": True, "openId": "ou_example"}}}
                self.found.clear()
                if isinstance(worker, Meetings):
                    worker._set_identity(NOW)
                else:
                    worker.refresh_owner()
                self.assertEqual(self.found, [(True, HINT)])
                self.status = {"identities": {"user": {"available": False}}}

    def test_an_auth_error_from_the_check_is_gone_and_a_timeout_says_nothing(self):
        worker = Approvals(self.app, self.cli(), clock=lambda: NOW)
        self.reply = subprocess.CompletedProcess([], 1, "", json.dumps(
            {"ok": False, "error": {"type": "auth", "message": "user is not logged in"}}))
        worker.sync()
        self.assertEqual(self.found, [(False, HINT)])
        self.found.clear()
        self.reply = subprocess.CompletedProcess([], 1, "", json.dumps(
            {"ok": False, "error": {"type": "api_error", "message": "request timed out"}}))
        worker.sync()
        meetings = Meetings(self.app, cli=self.cli(), clock=lambda: NOW)
        meetings.sync()
        self.assertEqual(self.found, [], "a timeout says nothing about the sign-in")


if __name__ == "__main__":
    unittest.main()

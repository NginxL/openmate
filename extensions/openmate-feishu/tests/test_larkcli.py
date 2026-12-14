"""Process-wide concurrency and hourly stats for the CLI executor."""

import json
import logging
import os
import subprocess
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from test_agenda import agenda
from openmate_feishu import larkcli


RESOURCE_DENIAL = {
    "type": "authorization", "subtype": "permission_denied", "code": "2091005",
    "message": "user lacks permission for the requested resource",
    "hint": "check the resource owner has granted access to this user",
    "log_id": "log_example", "troubleshooter": "https://example.com/help", "identity": "user",
}


def rejected(payload, *, on_stderr=False):
    output = json.dumps({"ok": False, "identity": "user", **payload})
    return subprocess.CompletedProcess([], 1, "" if on_stderr else output,
                                       "读取中…\n" + output if on_stderr else "")


class ExecutorTest(unittest.TestCase):
    def test_resource_denial_takes_precedence_over_authorization_type(self):
        for denial in (RESOURCE_DENIAL, {"subtype": "forbidden"}, {"message": "No permission for this resource"},
                       {"message": "No read permission for minute obcnexample1"},
                       {"message": "user lacks permission for the requested resource"}):
            with self.subTest(denial=denial):
                error = {"type": "authorization", **denial}
                cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=Mock(return_value=rejected({"error": error})))
                with self.assertRaises(larkcli.CalendarError) as result:
                    cli.read(["minutes", "minutes", "get"])
                self.assertEqual((result.exception.kind, result.exception.refused), ("permission", True))
                self.assertNotIn("auth login", result.exception.message)

    def test_missing_scope_uses_the_returned_scope_list(self):
        scopes = ["mail:user_mailbox.message:readonly", "mail:user_mailbox.folder:readonly"]
        error = {"type": "authorization", "subtype": "missing_scope", "identity": "user",
                 "message": "missing required scope(s): " + ", ".join(scopes),
                 "hint": 'run `lark-cli auth login --scope "' + " ".join(scopes) + '"`',
                 "missing_scopes": scopes}
        reply = rejected({"error": error}, on_stderr=True)
        cli = larkcli.LarkCLI({"lark_cli": "/bin/sh", "lark_cli_profile": "example"}, run=Mock(return_value=reply))
        with self.assertRaises(larkcli.CalendarError) as result:
            cli.call(["mail", "+example"])
        self.assertEqual((result.exception.kind, result.exception.refused), ("auth", True))
        self.assertEqual(result.exception.scope, " ".join(scopes))
        self.assertIn("lark-cli --profile example auth login --scope '" + " ".join(scopes) + "'", result.exception.message)

    def test_authorization_requires_a_scope_token_or_login_reason(self):
        for detail, kind in (
            ({}, "failed"),
            ({"subtype": "invalid_token"}, "auth"),
            ({"message": "the access token has expired"}, "auth"),
            ({"message": "user is not logged in"}, "auth"),
        ):
            with self.subTest(detail=detail):
                reply = rejected({"error": {"type": "authorization", **detail}})
                cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=Mock(return_value=reply))
                with self.assertRaises(larkcli.CalendarError) as result:
                    cli.call(["auth", "status"])
                self.assertEqual(result.exception.kind, kind)

    def test_a_paging_token_message_is_never_the_sign_in(self):
        for message, kind in (
            ("page token is invalid", "failed"),
            ("the page_token has expired, list again", "failed"),
            ("invalid page token", "failed"),
            ("cursor expired: token is invalid", "failed"),
            ("access token is invalid", "auth"),
            ("the refresh token has expired", "auth"),
        ):
            with self.subTest(message=message):
                reply = rejected({"error": {"type": "api_error", "message": message}})
                cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=Mock(return_value=reply))
                with self.assertRaises(larkcli.CalendarError) as result:
                    cli.call(["im", "+chat-messages-list"])
                self.assertEqual(result.exception.kind, kind)

    def test_no_lark_cli_starts_within_thirty_seconds_of_a_wake(self):
        wall, mono = [1000.0], [50.0]
        wake = larkcli.Wake(wall=lambda: wall[0], mono=lambda: mono[0])
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '{"ok":true,"data":{"items":[]}}', ""))
        cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=run)
        with patch.object(larkcli, "_WAKE", wake):
            self.assertEqual(cli.call(["vc", "+search"]), {"items": []})  # the first look only notes the clocks
            wall[0] += 3600  # asleep for an hour: the monotonic clock stood still
            mono[0] += 5
            larkcli.look_awake()  # the sync loops' look notices it, no process
            self.assertEqual(run.call_count, 1)
            for step in (0, 10, 14.5):
                wall[0] += step
                mono[0] += step
                with self.assertRaises(larkcli.CalendarError) as error:
                    cli.call(["vc", "+search"])
                self.assertEqual((error.exception.kind, error.exception.refused), ("timeout", True))
            self.assertEqual(run.call_count, 1, "no lark-cli within 30 s of the wake")
            wall[0] += 6
            mono[0] += 6
            self.assertEqual(cli.call(["vc", "+search"]), {"items": []})
            self.assertEqual(run.call_count, 2)
            wall[0] += 20  # awake time passes on both clocks: no wake
            mono[0] += 20
            self.assertEqual(cli.call(["vc", "+search"]), {"items": []})
            self.assertEqual(run.call_count, 3)

    def test_a_wake_noticed_by_a_call_holds_that_call_too(self):
        wall, mono = [1000.0], [50.0]
        wake = larkcli.Wake(wall=lambda: wall[0], mono=lambda: mono[0])
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '{"identities":{"user":{"available":true}}}', ""))
        cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=run)
        with patch.object(larkcli, "_WAKE", wake):
            cli.call(["auth", "status"])
            wall[0] += 31
            mono[0] += 0.5
            with self.assertRaises(larkcli.CalendarError):
                cli.call(["auth", "status"])
            self.assertEqual(run.call_count, 1)
            wall[0] -= 120  # the wall clock set back: not a wake, and the quiet time still runs on the monotonic one
            mono[0] += 31
            cli.call(["auth", "status"])
            self.assertEqual(run.call_count, 2)

    def test_a_sleep_while_waiting_for_a_slot_starts_no_process(self):
        wall, mono = [1000.0], [50.0]
        wake = larkcli.Wake(wall=lambda: wall[0], mono=lambda: mono[0])

        class Slots:  # the two slots busy: this call waits for one, and the computer sleeps meanwhile
            def acquire(self, timeout=None):
                wall[0] += 3600
                mono[0] += 1
                return True

            def release(self):
                pass

        run = Mock(return_value=subprocess.CompletedProcess([], 0, '{"ok":true,"data":{"items":[]}}', ""))
        cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=run)
        with patch.object(larkcli, "_WAKE", wake), patch.object(larkcli, "_SLOTS", Slots()):
            with self.assertRaises(larkcli.CalendarError) as error:
                cli.call(["vc", "+search"])
        self.assertEqual((error.exception.kind, error.exception.refused), ("timeout", True))
        run.assert_not_called()

    def test_reply_permission_denial_is_a_definite_failure(self):
        run = Mock(return_value=rejected({"error": RESOURCE_DENIAL}, on_stderr=True))
        cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=run)
        with self.assertRaises(larkcli.CalendarError) as result:
            cli.add_reply("https://example.com/docx/doxexample1", "comment_example", "已阅")
        self.assertEqual(result.exception.kind, "failed")
        self.assertNotIn("可能已经发出", result.exception.message)

    def test_failed_batch_needs_matching_items_and_no_top_level_error(self):
        items = {"minutes": [{"minute_token": "obcnexample1", "error": "No read permission"}]}
        output = rejected({"data": items})
        scope_error = {"type": "authorization", "subtype": "missing_scope", "missing_scopes": ["minutes:minutes:readonly"]}
        for args, reply, kind in (
            (["minutes", "+detail"], rejected({"data": items, "error": scope_error}), "auth"),
            (["minutes", "+detail"], subprocess.CompletedProcess([], 1, output.stdout,
                                                                 rejected({"error": scope_error}, on_stderr=True).stderr), "auth"),
            (["minutes", "+detail"], rejected({"data": {"minutes": []}}), "failed"),
            (["drive", "+add-reply"], output, "failed"),
        ):
            with self.subTest(args=args, kind=kind):
                cli = larkcli.LarkCLI({"lark_cli": "/bin/sh"}, run=Mock(return_value=reply))
                with self.assertRaises(larkcli.CalendarError) as result:
                    cli.call(args)
                self.assertEqual(result.exception.kind, kind)

    def test_missing_binary_lookup_is_cached_without_taking_a_slot(self):
        shell = Mock(return_value=subprocess.CompletedProcess([], 1, "", ""))
        cli = larkcli.LarkCLI({}, run=shell)
        now = [100.0]
        with patch.object(larkcli.shutil, "which", return_value=None), patch.object(
            larkcli, "_SLOTS"
        ) as slots, patch.object(larkcli.time, "monotonic", side_effect=lambda: now[0]):
            for _ in range(2):
                with self.assertRaises(larkcli.CalendarError) as error:
                    cli.call(["vc", "+search"])
                self.assertEqual(error.exception.kind, "missing")
            shell.assert_called_once()
            self.assertEqual(shell.call_args.args[0][1:], ["-lc", "command -v lark-cli"])
            now[0] += 300
            with self.assertRaises(larkcli.CalendarError):
                cli.call(["vc", "+search"])
            self.assertEqual(shell.call_count, 2)
            slots.acquire.assert_not_called()

    def test_global_two_slots_queue_time_counts(self):
        started = 0
        count = 0
        peak = 0
        second = threading.Event()
        release = threading.Event()
        lock = threading.Lock()

        def run(args, **kwargs):
            nonlocal started, count, peak
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertTrue(kwargs["env"]["PATH"].startswith("/bin" + os.pathsep))
            with lock:
                started += 1
                count += 1
                peak = max(count, peak)
                if count == 2:
                    second.set()
            try:
                self.assertTrue(release.wait(3))
                return subprocess.CompletedProcess(args, 0, '{"ok":true,"data":{"items":[]}}', "")
            finally:
                with lock:
                    count -= 1

        clis = [agenda.LarkCLI({"lark_cli": "/bin/sh"}, run=run) for _ in range(5)]
        with ThreadPoolExecutor(5) as pool:
            try:
                calls = [pool.submit(cli.call, ["vc", "+search"], 5) for cli in clis[:2]]
                self.assertTrue(second.wait(2))
                timed = [pool.submit(cli.call, ["vc", "+search"], 0.05) for cli in clis[2:]]
                for call in timed:
                    with self.assertRaisesRegex(agenda.CalendarError, "等候执行超时"):
                        call.result(timeout=2)
                self.assertEqual(started, 2)
            finally:
                release.set()
            for call in calls:
                self.assertEqual(call.result(timeout=2), {"items": []})
            for got in pool.map(lambda cli: cli.call(["vc", "+search"], 2), clis):
                self.assertEqual(got, {"items": []})
        self.assertEqual(peak, 2)

    def test_stats_emit_one_hourly_line_with_failures_and_no_idle_line(self):
        stats = larkcli.CallStats()
        with patch.object(larkcli.threading, "Timer") as timer:
            stats.record("vc +search", 2.0, False)
            stats.record("vc +search", 3.0, True)
            stats.record("note +detail", 1.1, False)
            timer.assert_called_once_with(3600, stats.flush)
            with self.assertLogs("openmate.larkcli", logging.INFO) as logs:
                timer.call_args.args[1]()
            self.assertEqual(len(logs.output), 1)
            self.assertIn("vc +search calls=2 failures=1 total=5.00s max=3.00s", logs.output[0])
            self.assertIn("note +detail calls=1 failures=0 total=1.10s max=1.10s", logs.output[0])
            with patch.object(larkcli.log, "info") as log:
                stats.flush()
                log.assert_not_called()

"""An /agent request whose conversation had only read things, done once more in a new one: part by part when the model's
service refused it (HTTP 400), so what is refused is left out and the rest still answered; as asked when a restart of
Persona cut it off."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest
from unittest.mock import patch

from harness import CID, HubSideError, wait_until
from openmate_core import agent as core_agent
from test_agent import ask, run_of, running, started
from test_agent_end_states import TEAM, make, marks
from test_autoreply import at_me

REFUSED = "API Error: 400 blocked by gateway-7\n\nIf other sessions work, start a new session."
SAID = "这次没有答出来：模型服务报错（400）%s。在 Persona 里打开这个会话可以看到原因。"
CUT = "这次没有答出来：处理到一半时 Persona 重启了。在 Persona 里打开这个会话可以看到原因。"


def page(first, last, n=50):
    rows = ["[1000] %s 甲: 早" % first, "[1049] %s 乙: 晚" % last]
    return "示例群（群，chat=c），%d 条，从旧到新：\n%s\n更早的消息：before=1000" % (n, "\n".join(rows))


class Asked:
    def setUp(self):
        self.h = make(self)
        self.m = self.ask()
        self.run_ = running(self.h, self.m)
        self.sid = self.run_["session_id"]
        wait_until(lambda: marks(self.h, self.m) == ["THINKING"], what="the 🤔")

    def ask(self):
        return ask(self.h, "/agent 总结下群里最近 100 条消息")

    def use(self, name, args, result="ok", sid=None, folded=True):
        """A tool call and its result in the conversation, called through Persona's folded list or by its own name."""
        with self.h.http.lock:
            sid = sid or self.sid
            tid = "tu%d" % len(self.h.http.sessions[sid]["items"])
            tool = {"tool_name": "mcp__persona__persona_tool_call", "tool_input": {"name": name, "arguments": args}} \
                if folded else {"tool_name": name, "tool_input": args}
            self.h.http.add(sid, "assistant", "tool_use", tool_use_id=tid, **tool)
            self.h.http.add(sid, "user", "tool_result", result, tool_use_id=tid)

    def read(self, before="", times=("12-29 10:00", "12-29 11:00")):
        args = {"chat": TEAM, "limit": 50}
        if before:
            args["before"] = before
        self.use(CID + "_messages", args, page(*times))

    def refuse(self, sid=None, text=REFUSED):
        with self.h.http.lock:
            self.h.http.add(sid or self.sid, "assistant", "text", text, runtime_placeholder=True)
            self.h.http.end_turn(sid or self.sid)

    def again(self):
        """The new conversation's start, and the run once it is there."""
        start = started(self.h, 2)
        run = wait_until(lambda: (lambda r: r if r["state"] == "running" and r["session_id"] != self.sid else None)(
            run_of(self.h, self.m)), what="running again")
        return start["body"]["prompt"], run

    def not_again(self, said=SAID % ""):
        wait_until(lambda: self.h.sent() and marks(self.h, self.m) == ["CrossMark"], what="❌ and why")
        time.sleep(0.3)
        self.assertEqual([x["text"].split("\n\n")[0] for x in self.h.sent()], [said])
        return len(self.h.http.starts())


class PartsTest(Asked, unittest.TestCase):
    def test_what_was_read_is_done_again_part_by_part(self):
        self.read(times=("12-29 11:00", "12-29 12:00"))
        self.read(before="1000")
        self.read(before="1000")  # (the same page once more is no part of its own)
        self.refuse()
        prompt, run = self.again()
        self.assertIn('1) %s_messages {"chat": "%s", "limit": 50}（12-29 11:00 到 12-29 12:00，50 条）' % (CID, TEAM), prompt)
        self.assertIn('2) %s_messages {"chat": "%s", "limit": 50, "before": "1000"}（12-29 10:00 到 12-29 11:00，50 条）'
                      % (CID, TEAM), prompt)
        self.assertNotIn("3) " + CID, prompt)
        for words in ("Agent 工具", "run_in_background 填 false", "不要重试", "不要拆得更小再试", "不要换说法或换模型", "略过了哪个时间段"):
            self.assertIn(words, prompt)
        self.assertTrue(prompt.endswith("总结下群里最近 100 条消息"))
        self.assertEqual((self.h.sent(), marks(self.h, self.m)), ([], ["THINKING"]), "nothing is said meanwhile")
        self.assertIn('request 填 "%s.parts"' % run["id"], prompt)
        with self.assertRaisesRegex(HubSideError, "另一个会话处理"):
            self.h.tool("agent_reply", request=run["id"], text="第一个会话又答了")
        self.h.tool("agent_reply", request=run["id"] + ".parts", text="总结：……（略过 10:00 到 11:00 约 50 条）")
        self.h.http.end_turn(run["session_id"])
        wait_until(lambda: marks(self.h, self.m) == ["DONE"], what="✅")
        self.assertEqual(len(self.h.sent()), 1)

    def test_its_last_words_are_the_answer_too(self):
        self.read()
        self.read(before="1000")
        self.refuse()
        _, run = self.again()
        self.h.http.add(run["session_id"], "assistant", "text", "分段总结好了")
        self.h.http.end_turn(run["session_id"])
        wait_until(lambda: self.h.sent() and marks(self.h, self.m) == ["DONE"], what="the answer and ✅")
        self.assertTrue(self.h.sent()[0]["text"].startswith("分段总结好了"))

    def test_only_once(self):
        self.read()
        self.read(before="1000")
        self.refuse()
        _, run = self.again()
        self.read()  # (in the first conversation: nothing is read of it any more)
        self.use("kb_get", {"id": "a"}, sid=run["session_id"])
        self.use("kb_get", {"id": "b"}, sid=run["session_id"])
        self.refuse(run["session_id"])
        self.assertEqual(self.not_again(SAID % "，分段再试也没成功"), 2)

    def test_never_after_anything_but_reading(self):
        for name, args, folded in (("Bash", {"command": "ls"}, False), (CID + "_send", {"chat": TEAM, "text": "x"}, True),
                                   ("Agent", {"prompt": "x"}, False), ("persona_tool_call", {}, False)):
            with self.subTest(name=name):
                self.setUp()
                self.read()
                self.use(name, args, folded=folded)
                self.read(before="1000")
                self.refuse()
                self.assertEqual(self.not_again(), 1)

    def test_other_reads_do_not_stop_it(self):
        self.use("ToolSearch", {"query": "x"}, folded=False)
        self.use("mcp__persona__kb_search", {"query": "x"}, folded=False)
        self.use("mcp__persona__kb_get", {"id": "g", "day": "2026-12-28"}, folded=False)
        self.read()
        self.refuse()
        prompt, _ = self.again()
        self.assertIn('1) kb_get {"id": "g", "day": "2026-12-28"}\n', prompt)
        self.assertIn("2) %s_messages" % CID, prompt)

    def test_not_for_one_part_another_error_or_a_refused_request(self):
        self.read()
        self.use(CID + "_messages", {"chat": TEAM, "spill_id": "s1", "start_line": 1})  # another conversation's file
        self.refuse()
        self.assertEqual(self.not_again(), 1)
        self.setUp()
        self.read()
        self.read(before="1000")
        self.refuse(text="API Error: 529 busy")
        self.assertEqual(self.not_again((SAID % "").replace("400", "529")), 1)
        self.setUp()
        self.refuse()
        self.assertEqual(self.not_again(), 1)

    def test_an_answer_given_already_stands(self):
        self.read()
        self.read(before="1000")
        self.h.tool("agent_reply", request=self.run_["id"], text="总结好了")
        self.refuse()
        wait_until(lambda: marks(self.h, self.m) == ["DONE"], what="✅")
        self.assertEqual((len(self.h.sent()), len(self.h.http.starts())), (1, 1))

    def test_a_follow_up_goes_to_a_new_conversation_too(self):
        self.h.http.add(self.sid, "assistant", "text", "第一个答案")
        self.h.http.end_turn(self.sid)
        wait_until(lambda: marks(self.h, self.m) == ["DONE"], what="the first is answered")
        self.m = ask(self.h, "/agent 再总结下", root_id=self.m.id)
        run = running(self.h, self.m)
        self.assertEqual(run["session_id"], self.sid)
        self.read()
        self.read(before="1000")
        self.refuse()
        prompt, run = self.again()
        self.assertIn("被模型服务的内容检查拒绝了", prompt)
        self.assertNotEqual(run["session_id"], self.sid)

    def test_a_stop_ends_it(self):
        self.read()
        self.read(before="1000")
        self.refuse()
        _, run = self.again()
        ask(self.h, "/stop", root_id=self.m.id)
        wait_until(lambda: run_of(self.h, self.m)["state"] == "stopped", what="stopped")
        wait_until(lambda: self.h.http.sessions[run["session_id"]]["stopped"], what="the new conversation stopped")

    def test_a_restart_in_between_starts_it_again(self):
        a, now = self.h.app.agent, time.time()
        run = dict(run_of(self.h, self.m), last_text={"refused": True}, start_op="op", reads=[])
        a._do_again(run, True)
        self.assertEqual((run["state"], run["session_id"], a._resume_how(run)), ("starting", "", "again"))
        self.assertEqual(a._resume_how(dict(run, again=now - 86400, created=now - 86400)), "", "not days later")
        self.assertEqual(a._resume_how(dict(run, start_op="op2")), "op", "its start asked for: the same one")

    def test_a_request_an_earlier_version_watched_is_not_done_again(self):
        """What its conversation did before the upgrade is not known: it may have changed something."""
        with self.h.app.agent._lock(self.run_["id"]):
            run = self.h.app.store.run_get(self.run_["id"])
            self.assertTrue(run.pop("watched"))
            self.h.app.store.run_put(run)
        self.read()
        self.read(before="1000")
        self.refuse()
        self.assertEqual(self.not_again(), 1)

    def test_a_follow_up_waits_for_the_new_conversation(self):
        a, store = self.h.app.agent, self.h.app.store
        run = dict(run_of(self.h, self.m))
        later = dict(run, id="omr_" + "a" * 20, request_id="later", root_id=self.m.id, created=run["created"] + 1, state="starting")
        self.assertEqual(a._topic_doubt(later), "", "one under way in its conversation is gone on in")
        a._do_again(run, True)
        store.run_put(run)
        self.assertEqual(a._topic_doubt(later), run["id"])

    def test_a_follow_up_got_ready_meanwhile_goes_to_the_new_conversation(self):
        self.read()
        self.read(before="1000")
        a, before = self.h.app.agent, dict(run_of(self.h, self.m))
        self.refuse()
        _, run = self.again()
        previous, moved_on, looked = a._previous, a._moved_on, []

        def moved(fields):
            looked.append(moved_on(fields))
            return looked[-1]

        # (chosen before the refusal, and looked at again only right before it is sent)
        with patch.object(a, "_previous", side_effect=lambda asked: previous(asked) if looked else dict(before)), \
                patch.object(a, "_moved_on", side_effect=moved):
            later = ask(self.h, "/agent 再补一句", root_id=self.m.id)
            self.assertEqual(running(self.h, later)["session_id"], run["session_id"])
        self.assertTrue(looked[0])
        self.assertFalse([x for x in self.h.http.sessions[self.sid]["items"] if "再补一句" in (x.get("text") or "")])

    def test_a_follow_up_sent_to_the_first_conversation_leaves_the_second_alone(self):
        self.read()
        self.read(before="1000")
        a, before = self.h.app.agent, dict(run_of(self.h, self.m))
        self.refuse()
        _, run = self.again()
        later = dict(before, id="omr_" + "a" * 20, request_id="later", created=time.time(), state="starting", session_id="")
        self.h.app.store.run_put(later)
        a._finish_start(later, {"continued": run["id"], "session_id": self.sid, "machine_id": before["machine_id"],
                                "last_seq": 99}, time.time())
        self.assertEqual(self.h.app.store.run_get(later["id"])["state"], "running")
        self.assertEqual(run_of(self.h, self.m)["state"], "running", "its answer still comes from its own conversation")

    def test_its_start_has_its_own_time_limits(self):
        """However long the first try took, the second one's start has the time any start has, and is tried under a new
        operation when the hub said nothing ran."""
        self.assertEqual(core_agent._start_asked({"created": 5.0}), 5.0)
        self.assertEqual(core_agent._start_asked({"created": 5.0, "again": 900.0}), 900.0)
        self.read()
        self.read(before="1000")
        with patch.object(self.h.app.agent, "_new_start_op", wraps=self.h.app.agent._new_start_op) as renewed:
            self.h.http.machine_offline = 1
            self.refuse()
            self.again()
        renewed.assert_called_once()

    def test_the_parts_kept_are_bounded(self):
        a, cur = self.h.app.agent, {}
        for i in range(core_agent.PARTS_MOST + 5):
            a._note_work(cur, {"tool_name": "kb_get", "tool_input": {"id": str(i)}, "tool_use_id": str(i)}, "tool_use")
        self.assertEqual(len(cur["reads"]), core_agent.PARTS_MOST)
        cur = {}
        a._note_work(cur, {"tool_name": "kb_get", "tool_input": {"id": "x" * 1000}, "tool_use_id": "1"}, "tool_use")
        self.assertEqual((cur["reads"], cur.get("acted")), ([], None))
        a._note_work(cur, {"tool_use_id": "1", "text": "x", "outcome": "ok"}, "tool_result")



class CutOffTest(Asked, unittest.TestCase):
    """A restart of Persona ended the turn, and Persona does not go on with it by itself."""

    def answered(self, run):
        self.h.tool("agent_reply", request=run["id"] + ".again", text="总结：……")
        self.h.http.end_turn(run["session_id"])
        wait_until(lambda: marks(self.h, self.m) == ["DONE"], what="✅")
        self.assertEqual(len(self.h.sent()), 1)
        self.assertEqual(len(self.h.http.starts()), 2)

    def test_one_that_had_only_read_is_done_again(self):
        self.use("task_get", {"id": "todo_example"})
        self.use(CID + "_search_messages", {"query": "上线"})
        self.read()
        self.h.http.cut(self.sid)
        prompt, run = self.again()
        self.assertIn('request 填 "%s.again"' % run["id"], prompt)
        self.assertNotIn("分段", prompt)
        with self.assertRaisesRegex(HubSideError, "已经交给另一个会话"):
            self.h.tool("agent_reply", request=run["id"], text="第一个会话晚到的答案")
        self.answered(run)

    def test_one_that_had_said_nothing_yet_is_done_again(self):
        self.h.http.cut(self.sid)
        self.answered(self.again()[1])

    def test_one_that_did_something_or_was_cut_off_twice_is_said_not_to_be_answered(self):
        self.h.http.cut(self.sid)
        _, run = self.again()
        self.h.http.cut(run["session_id"])
        self.assertEqual(self.not_again(CUT), 2)
        self.m = self.ask()
        run = running(self.h, self.m)
        self.use("Bash", {"command": "make"}, sid=run["session_id"], folded=False)
        self.h.http.cut(run["session_id"])
        wait_until(lambda: marks(self.h, self.m) == ["CrossMark"], what="❌")
        self.assertEqual(len(self.h.http.starts()), 3)

    def test_one_persona_goes_on_with_is_left_to_it(self):
        self.h.app.timing.agent_cut_wait = 30.0
        self.read()
        self.h.http.cut(self.sid)
        time.sleep(0.5)
        with self.h.http.lock:
            self.h.http.sessions[self.sid].update(working=True, cut_at="")
            self.h.http.add(self.sid, "assistant", "text", "总结好了")
            self.h.http.end_turn(self.sid)
        wait_until(lambda: marks(self.h, self.m) == ["DONE"], what="✅")
        self.assertEqual(len(self.h.http.starts()), 1)

    def test_a_computer_away_for_a_while_is_waited_for(self):
        self.read()
        with self.h.http.lock:
            self.h.http.sessions[self.sid].update(working=False, offline=True)
        time.sleep(1.0)
        self.assertEqual((run_of(self.h, self.m)["state"], self.h.sent(), len(self.h.http.starts())), ("running", [], 1))


class AutoCutOffTest(Asked, unittest.TestCase):
    """The same of an automatic reply to someone's @: nothing is said for it in their group, and no ❌ put."""

    def ask(self):
        self.h.app.store.autoreply_set(TEAM, True)
        return at_me(self.h)

    def ends_quietly(self, state):
        wait_until(lambda: run_of(self.h, self.m)["state"] == state, what="ended")
        wait_until(lambda: marks(self.h, self.m) == [], what="the 🤔 taken back")
        time.sleep(0.2)
        self.assertEqual((marks(self.h, self.m), self.h.sent(), len(self.h.http.starts())), ([], [], 1))

    def test_one_that_had_only_read_is_done_again(self):
        self.use("task_list", {})
        self.h.http.cut(self.sid)
        _, run = self.again()
        self.h.tool("agent_reply", request=run["id"] + ".again", text="明天能好")
        self.h.http.end_turn(run["session_id"])
        wait_until(lambda: marks(self.h, self.m) == ["DONE"], what="✅")
        self.assertEqual(len(self.h.sent()), 1)

    def test_one_that_did_something_ends_at_once(self):
        self.use("Bash", {"command": "make"}, folded=False)
        self.h.http.cut(self.sid)
        self.ends_quietly("done")

    def test_one_never_answered_gets_no_cross_when_its_time_is_up(self):
        self.h.app.timing.agent_timeout = 0.1
        self.ends_quietly("timeout")


if __name__ == "__main__":
    unittest.main()

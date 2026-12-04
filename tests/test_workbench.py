"""Agent 工作台 (workbench.py): the user's own group, one topic per Agent the hub lists. Off by default; while off (or
pointed nowhere) /agent, Persona's 渠道 and the rest go on exactly as before. On: a status topic per Agent, edited in
place; the user's lines in a topic go to its Agent and the answer comes back there in pieces; with 话题里作答 a
question the Agent waits on is put in the topic and a reply answers it; with 工作台指令 /ls, /tail and /stop are
answered without a model."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import datetime as dt
import json
import os
import time
import unittest

from harness import CID, ROOT, Harness, wait_until
from openmate_core import workbench as wbmod
from openmate_core.backend import Chat
from openmate_core.fixture import FixtureWorld

DESK = "chat_example_desk"
SOLO = "chat_example_solo"
TEAM = "chat_example_team"
MID, SID = "mac-a", "sess-a"


def iso(seconds_ago: float) -> str:
    return dt.datetime.fromtimestamp(time.time() - seconds_ago, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def agent_row(sid=SID, mid=MID, **kw) -> dict:
    row = {"session_id": sid, "machine_id": mid, "title": "修复登录", "space_name": "persona", "branch": "fix/login",
           "state": "working", "status": "working", "state_since": iso(60), "updated_at": iso(30),
           "activity": "在跑测试", "agent": "claude", "model": "claude-opus-5-5", "effort": "xhigh"}
    row.update(kw)
    return row


def manifest():
    with open(os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"), encoding="utf-8") as f:
        return json.load(f)


def world_with_desk() -> FixtureWorld:
    world = FixtureWorld()
    world.add_chat(Chat(DESK, "group", "示例工作台", members=1))
    world.make(DESK, "me", "这个群只有我自己", ago=3000)
    world.add_chat(Chat(SOLO, "group", "示例渠道群", members=1))
    world.make(SOLO, "me", "渠道", ago=3000)
    return world


def desk(test, rows=None, **cfg) -> Harness:
    """A signed-in run with the desk on (its group: DESK) and one working Agent listed."""
    world = world_with_desk()
    config = {"agent": True, "workbench": True, "workbench_chat": DESK}
    config.update(cfg)
    h = Harness(test, config=config, world=world, initialize=False)
    h.http.add_agent(SID, machine=MID, working=True)
    h.http.add(SID, "user", "text", "帮我修一下登录")
    h.http.agent_list = list(rows) if rows is not None else [agent_row()]
    h.initialize()
    h.sign_in()
    wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
    return h


def topic(h, sid=SID, mid=MID) -> dict:
    return wait_until(lambda: (lambda t: t if t and t.get("root_id") else None)(
        h.app.store.wb_topics(DESK).get((mid, sid))), what="the Agent's topic")


def sent_in(h, root) -> list:
    return [s for s in h.sent() if s["chat"] == DESK and s["root"] == root]


def text_of(h, mid) -> str:
    return [s for s in h.sent() if s["id"] == mid][-1]["text"]


def say(h, text, root=None, chat=DESK):
    if root:
        return h.world.push(chat, "me", text, root_id=root, parent_id=root, placement="thread")
    return h.world.push(chat, "me", text)


def agents_reads(h) -> int:
    with h.http.lock:
        return sum(1 for r in h.http.requests if r["path"] == "/api/v1/sessions" and r["query"].get("agents_only"))


# ---------------------------------------------------------------- pieces of an answer

class SplitTest(unittest.TestCase):
    def test_short_is_one_piece(self):
        self.assertEqual(wbmod.split_reply("你好\n世界"), ["你好\n世界"])
        self.assertEqual(wbmod.split_reply("  \n"), [])

    def test_each_piece_within_both_budgets(self):
        text = "\n".join("第 %d 行：%s" % (i, "汉字" * (i % 40)) for i in range(400))
        pieces = wbmod.split_reply(text, 500, 900)
        self.assertGreater(len(pieces), 3)
        for p in pieces:
            self.assertLessEqual(len(p), 500)
            self.assertLessEqual(len(p.encode("utf-8")), 900, "UTF-8 bytes too: Chinese is 3 bytes a character")
        self.assertEqual("\n".join(pieces), text, "cut between lines, nothing lost or doubled")

    def test_code_block_closed_and_opened_again(self):
        code = "\n".join("x_%d = compute(%d)" % (i, i) for i in range(60))
        text = "前面的说明\n```python\n%s\n```\n后面的结论" % code
        pieces = wbmod.split_reply(text, 300, 3000)
        self.assertGreater(len(pieces), 2)
        for p in pieces:
            fences = [l for l in p.split("\n") if l.startswith("```")]
            self.assertEqual(len(fences) % 2, 0, "every piece closes the blocks it opens: %r" % p)
        for p in pieces[1:-1]:
            self.assertTrue(p.startswith("```python\n"), "a piece in the block opens it again with its language")
        self.assertTrue(pieces[-1].endswith("后面的结论"))
        body = [l for p in pieces for l in p.split("\n") if l.startswith("x_")]
        self.assertEqual(body, code.split("\n"), "every code line once, in order")

    def test_a_line_longer_than_a_piece(self):
        pieces = wbmod.split_reply("开头\n" + "长" * 25 + "\n结尾", 10, 1000)
        self.assertEqual("".join(p.replace("\n", "") for p in pieces), "开头" + "长" * 25 + "结尾")
        self.assertTrue(all(len(p) <= 10 for p in pieces))


class AskTest(unittest.TestCase):
    def test_rev_is_the_hubs(self):
        # computed with Go's encoding/json (go1.21.4) as Persona's askRev does (server/internal/hub/push_payload.go)
        self.assertEqual(wbmod.ask_rev("要不要合并 <PR #12> & 发版？", ["合并", '先不合"等等"', "a\nb\tc"], False), "468455f884b9")
        self.assertEqual(wbmod.ask_rev("Pick one line", ["x/y", "😀 emoji", "</script>"], True), "1539d074327d")
        self.assertEqual(wbmod.ask_rev("", [], False), "30225f243c85")

    def test_how_each_kind_is_answered(self):
        q = {"id": "i", "kind": "question", "questions": [{"question": "用哪个？", "options": [{"label": "甲"}, {"label": "乙"}]}]}
        text, data = wbmod.ask_view(q)
        self.assertIn("1. 甲", text)
        self.assertEqual(wbmod.parse_answer("2", data), {"choose": [1]})
        self.assertIsNone(wbmod.parse_answer("1,2", data), "one choice only")
        self.assertIsNone(wbmod.parse_answer("3", data), "no such option")
        self.assertEqual(wbmod.parse_answer("都不要", data), {"resolve": {"answers": {"用哪个？": "都不要"}}})
        _, multi = wbmod.ask_view({"kind": "question", "questions": [{"question": "选", "multi_select": True,
                                                                      "options": [{"label": "a"}, {"label": "b"}]}]})
        self.assertEqual(wbmod.parse_answer("1，2", multi), {"choose": [0, 1]})
        _, perm = wbmod.ask_view({"kind": "permission", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
        self.assertEqual(wbmod.parse_answer("y", perm), {"resolve": {"allow": True}})
        self.assertEqual(wbmod.parse_answer("n 先别删", perm), {"resolve": {"allow": False, "message": "先别删"}})
        self.assertIsNone(wbmod.parse_answer("等一下", perm))
        _, plan = wbmod.ask_view({"kind": "plan", "plan": "1. 改代码"})
        self.assertEqual(wbmod.parse_answer("同意", plan), {"resolve": {"approve": True}})
        self.assertEqual(wbmod.parse_answer("n 再细一点", plan), {"resolve": {"approve": False, "feedback": "再细一点"}})
        _, form = wbmod.ask_view({"kind": "question", "fields": [{"key": "pw", "label": "密码", "secret": True}],
                                  "questions": [{"question": "登录", "options": [{"label": "好"}]}]})
        self.assertEqual(form["how"], "app")
        self.assertIsNone(wbmod.parse_answer("1", form), "a card with fields is the app's")


# ---------------------------------------------------------------- off: as before

class OffByDefaultTest(unittest.TestCase):
    def test_manifest_switches_default_off(self):
        props = manifest()["configuration"]["properties"]
        for key in ("workbench", "workbench_asks", "workbench_commands"):
            self.assertIs(props[key]["default"], False, key)
        self.assertNotIn("default", props["workbench_chat"])
        self.assertIn("x-confirm", props["workbench"])
        wechat = os.path.join(ROOT, "extensions", "openmate-wechat", "persona-extension.json")
        with open(wechat, encoding="utf-8") as f:
            self.assertFalse([k for k in json.load(f)["configuration"]["properties"] if k.startswith("workbench")])

    def test_off_nothing_read_and_agent_as_before(self):
        """Off (the group even named): no Agents read, no topic, and /agent in that group starts its run as before."""
        world = world_with_desk()
        h = Harness(self, config={"agent": True, "workbench_chat": DESK, "agent_ack_reaction": ""}, world=world)
        h.http.agent_list = [agent_row()]
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        self.assertIsNone(h.app.workbench._thread, "no loop while off")
        m = say(h, "/agent 看看登录为什么失败")
        wait_until(lambda: h.http.starts(), what="the /agent conversation started")
        time.sleep(0.3)
        self.assertEqual(agents_reads(h), 0)
        self.assertEqual(h.http.interactions_asked(), 0)
        self.assertEqual(h.app.store.wb_topics(DESK), {})
        self.assertEqual([s for s in h.sent() if s["chat"] == DESK and s["text"].startswith("🟡")], [])
        self.assertIn("Agent 工作台：没有开启", h.tool("status"))
        self.assertEqual(len(h.http.starts()), 1)
        self.assertIn("看看登录为什么失败", h.http.starts()[0]["body"]["prompt"])
        self.assertTrue(m.id)

    def test_on_without_a_group_does_nothing(self):
        h = Harness(self, config={"agent": True, "workbench": True}, world=world_with_desk())
        h.sign_in()
        time.sleep(0.3)
        self.assertIsNone(h.app.workbench._thread)
        self.assertEqual(agents_reads(h), 0)
        self.assertIn("还没有填「工作台话题群」", h.tool("status"))

    def test_the_channel_chat_is_never_the_desk(self):
        """The desk pointed at the 「Persona 渠道会话」: the channel keeps every line there, no topic is opened."""
        h = desk(self, channel_chat=SOLO, workbench_chat=SOLO)
        say(h, "/agent 你好", chat=SOLO)
        wait_until(lambda: h.hub.received, what="handed to Persona's channel")
        time.sleep(0.3)
        self.assertEqual(h.app.store.wb_topics(SOLO), {})
        self.assertEqual(agents_reads(h), 0)
        self.assertIn("同一个会话", h.tool("status"))

    def test_on_other_chats_and_the_desks_main_stream_stay_agents(self):
        h = desk(self, agent_ack_reaction="")
        topic(h)
        say(h, "/agent 查一下周报", chat=TEAM)
        say(h, "/agent 群里主消息也照旧")
        wait_until(lambda: len(h.http.starts()) >= 2, what="both /agent conversations started")
        self.assertEqual(h.http.messages_to(MID, SID), [], "nothing handed to the Agent")


# ---------------------------------------------------------------- on

class DeskTest(unittest.TestCase):
    def test_topic_status_opened_and_edited_in_place(self):
        h = desk(self)
        t = topic(h)
        first = text_of(h, t["root_id"])
        self.assertTrue(first.startswith("🟡 执行中｜修复登录"), first)
        for words in ("项目 persona", "分支 fix/login", "claude code", "Opus 5.5", "电脑 mac-a", "最近指令：帮我修一下登录",
                      "在这个话题里回复，就是发给这个 Agent"):
            self.assertIn(words, first)
        h.http.agent_list = [agent_row(state="needs_you", pending_interactions=1)]
        wait_until(lambda: text_of(h, t["root_id"]).startswith("🟠 等你确认"), what="edited to 等你确认")
        h.http.agent_list = [agent_row(state="idle", status="done")]
        wait_until(lambda: text_of(h, t["root_id"]).startswith("🟢 待命"), what="edited to 待命")
        h.http.agent_list = []
        wait_until(lambda: text_of(h, t["root_id"]).startswith("⚫ 已结束｜修复登录"), what="edited to 已结束")
        roots = [s for s in h.sent() if s["chat"] == DESK and not s["root"]]
        self.assertEqual(len(roots), 1, "one topic, edited in place")
        self.assertEqual(h.http.messages_to(MID, SID), [], "its own messages are never handed to the Agent")
        self.assertTrue([r for r in h.hub.sent_records if r.get("setting") == "workbench"], "told to the ledger")

    def test_the_same_state_is_edited_at_most_every_few_minutes(self):
        h = desk(self)
        t = topic(h)
        edits = len(h.world.edits)
        h.http.agent_list = [agent_row(activity="在改另一个文件", updated_at=iso(1))]
        time.sleep(0.4)
        self.assertEqual(len(h.world.edits), edits, "only the activity changed: not edited yet")
        h.http.agent_list = [agent_row(state="idle", status="done", updated_at=iso(1))]
        wait_until(lambda: text_of(h, t["root_id"]).startswith("🟢 待命"), what="a new state: edited at once")

    def test_quiet_agents_from_before_get_no_topic(self):
        old = agent_row("sess-old", state="idle", status="done", state_since=iso(86400), updated_at=iso(86400))
        h = desk(self, rows=[agent_row(), old])
        topic(h)
        time.sleep(0.3)
        self.assertNotIn((MID, "sess-old"), h.app.store.wb_topics(DESK))
        h.http.agent_list = [agent_row(), dict(old, state="working", status="working", updated_at=iso(1))]
        h.http.add_agent("sess-old", machine=MID)
        topic(h, sid="sess-old")

    def test_a_line_goes_to_the_agent_and_its_answer_comes_back(self):
        h = desk(self)
        root = topic(h)["root_id"]
        m = say(h, "把测试也跑一遍", root=root)
        msgs = wait_until(lambda: h.http.messages_to(MID, SID), what="handed to the Agent")
        self.assertEqual(msgs[0]["body"]["text"], "把测试也跑一遍")
        self.assertTrue(msgs[0]["body"]["client_msg_id"].startswith("openmate-wb-"))
        wait_until(lambda: (DESK, m.id, "THINKING") in h.world.reactions, what="the ack")
        h.http.add(SID, "assistant", "text", "**测试都过了**，一共 12 个。")
        h.http.end_turn(SID)
        reply = wait_until(lambda: [s for s in sent_in(h, root) if "测试都过了" in s["text"]], what="the answer")
        self.assertIn("🤖 AI 回复", reply[0]["text"])
        self.assertIn("Opus 5.5", reply[0]["text"])
        self.assertTrue(reply[0]["rich"], "formatted")
        self.assertEqual(reply[0]["reply_to"], root)
        wait_until(lambda: (DESK, m.id, "DONE") in h.world.reactions, what="the done mark")
        self.assertNotIn((DESK, m.id, "THINKING"), h.world.reactions)
        time.sleep(0.3)
        self.assertEqual(len(h.http.messages_to(MID, SID)), 1, "the answer's echo is not handed back")
        self.assertEqual(len([s for s in sent_in(h, root) if "测试都过了" in s["text"]]), 1, "once")

    def test_a_long_answer_in_pieces_plain_when_the_format_is_refused(self):
        h = desk(self)
        root = topic(h)["root_id"]
        say(h, "给我完整的代码", root=root)
        wait_until(lambda: h.http.messages_to(MID, SID), what="handed over")
        code = "\n".join("line_%04d = %d  # 中文注释" % (i, i) for i in range(900))
        h.http.add(SID, "assistant", "text", "代码如下：\n```python\n%s\n```\n完。" % code)
        h.world.format_ok = False
        h.http.end_turn(SID)
        pieces = wait_until(lambda: (lambda ps: ps if ps and "完。" in ps[-1]["text"] else None)(
            [s for s in sent_in(h, root) if "🤖 AI 回复" in s["text"]]), timeout=8, what="every piece")
        n = len(pieces)
        self.assertGreater(n, 2)
        for i, p in enumerate(pieces, 1):
            self.assertIn("（%d/%d）" % (i, n), p["text"])
            self.assertLessEqual(len(p["text"]), wbmod.REPLY_CHARS)
            self.assertLessEqual(len(p["text"].encode("utf-8")), wbmod.REPLY_BYTES)
            self.assertEqual(len([l for l in p["text"].split("\n") if l.startswith("```")]) % 2, 0)
            self.assertFalse(p["rich"], "the format refused: plain text")
        got = [l for p in pieces for l in p["text"].split("\n") if l.startswith("line_")]
        self.assertEqual(got, code.split("\n"))


class AsksTest(unittest.TestCase):
    def question(self=None, **kw):
        ix = {"id": "ix-q", "kind": "question", "machine_id": MID, "session_id": SID, "created_at": iso(5),
              "questions": [{"question": "用哪个方案？", "options": [{"label": "方案甲"},
                                                                {"label": "方案乙", "description": "改动小"}]}]}
        ix.update(kw)
        return ix

    def test_off_no_question_is_put_and_lines_go_to_the_agent(self):
        h = desk(self)
        root = topic(h)["root_id"]
        h.http.interactions = [self.question()]
        say(h, "2", root=root)
        wait_until(lambda: h.http.messages_to(MID, SID), what="handed to the Agent as a line")
        self.assertEqual(h.http.interactions_asked(), 0)
        self.assertEqual(h.http.answers, [])

    def test_a_number_chooses_with_the_questions_rev(self):
        h = desk(self, workbench_asks=True)
        root = topic(h)["root_id"]
        h.http.interactions = [self.question()]
        ask = wait_until(lambda: h.app.store.wb_ask(DESK, "ix-q"), what="the question in its topic")
        card = text_of(h, ask["message_id"])
        self.assertIn("用哪个方案？", card)
        self.assertIn("1. 方案甲", card)
        self.assertIn("2. 方案乙：改动小", card)
        m = say(h, "2", root=root)
        ans = wait_until(lambda: h.http.answers, what="answered")
        self.assertEqual(ans[0]["how"], "choose")
        body = ans[0]["body"]
        self.assertEqual((body["option"], body["rev"]), (1, wbmod.ask_rev("用哪个方案？", ["方案甲", "方案乙"], False)))
        wait_until(lambda: text_of(h, ask["message_id"]) == "✅ 已作答：方案乙", what="the question marked answered")
        wait_until(lambda: (DESK, m.id, "DONE") in h.world.reactions, what="the done mark")
        self.assertEqual(h.http.messages_to(MID, SID), [], "an answer is not a line for the Agent")
        self.assertEqual(h.app.store.wb_ask(DESK, "ix-q")["state"], "answered")
        time.sleep(0.3)
        self.assertNotIn((DESK, ask["message_id"]), h.world.recalls, "answered here: not taken back")

    def test_ask_changed_answers_by_label_when_the_question_is_the_same(self):
        h = desk(self, workbench_asks=True)
        root = topic(h)["root_id"]
        h.http.interactions = [self.question()]
        wait_until(lambda: h.app.store.wb_ask(DESK, "ix-q"), what="the question")
        h.http.answer_status["ix-q"] = (409, "ask_changed")
        say(h, "1", root=root)
        wait_until(lambda: len(h.http.answers) >= 2, what="answered again by label")
        h.http.answer_status.clear()
        self.assertEqual(h.http.answers[1]["how"], "resolve")

    def test_approval_y_n_and_a_refusal(self):
        h = desk(self, workbench_asks=True)
        root = topic(h)["root_id"]
        perm = {"id": "ix-p", "kind": "permission", "machine_id": MID, "session_id": SID, "created_at": iso(5),
                "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}}
        h.http.interactions = [perm]
        ask = wait_until(lambda: h.app.store.wb_ask(DESK, "ix-p"), what="the approval in its topic")
        self.assertIn("rm -rf build", text_of(h, ask["message_id"]))
        say(h, "随便说点", root=root)
        wait_until(lambda: [s for s in sent_in(h, root) if "等你确认的问题" in s["text"]], what="told how to answer")
        self.assertEqual(h.http.answers, [])
        self.assertEqual(h.http.messages_to(MID, SID), [])
        h.http.answer_status["ix-p"] = (403, "owner_only")
        say(h, "y", root=root)
        wait_until(lambda: [s for s in sent_in(h, root) if "Persona 不让扩展替你做这个决定" in s["text"]], what="refused")
        h.http.answer_status.clear()
        say(h, "n 先别删", root=root)
        wait_until(lambda: len(h.http.answers) >= 2, what="declined")
        self.assertEqual(h.http.answers[-1]["body"], {"allow": False, "message": "先别删"})

    def test_answered_elsewhere_is_taken_back(self):
        h = desk(self, workbench_asks=True)
        topic(h)
        h.http.interactions = [self.question()]
        ask = wait_until(lambda: h.app.store.wb_ask(DESK, "ix-q"), what="the question")
        h.http.history.append({"interaction": self.question(), "status": "resolved"})
        h.http.interactions = []
        wait_until(lambda: (DESK, ask["message_id"]) in h.world.recalls, what="taken back")
        wait_until(lambda: h.app.store.wb_ask(DESK, "ix-q")["state"] == "recalled", what="marked taken back")
        self.assertEqual(h.http.answers, [], "nothing answered from here")


class CommandsTest(unittest.TestCase):
    def test_off_commands_are_lines(self):
        h = desk(self)
        root = topic(h)["root_id"]
        say(h, "/tail", root=root)
        msgs = wait_until(lambda: h.http.messages_to(MID, SID), what="handed over")
        self.assertEqual(msgs[0]["body"]["text"], "/tail")

    def test_ls_tail_stop_without_a_model(self):
        h = desk(self, workbench_commands=True)
        root = topic(h)["root_id"]
        ls = say(h, "/ls")
        out = wait_until(lambda: [s for s in h.sent() if s["chat"] == DESK and s["reply_to"] == ls.id], what="/ls")
        self.assertIn("执行中 1", out[0]["text"])
        self.assertIn("🟡 修复登录 — persona · fix/login", out[0]["text"])
        h.http.screens[SID] = {"text": "$ make test\nok  12 passed", "status": "working"}
        tail = say(h, "/tail 5", root=root)
        out = wait_until(lambda: [s for s in h.sent() if s["reply_to"] == tail.id], what="/tail")
        self.assertIn("```\n$ make test\nok  12 passed\n```", out[0]["text"])
        self.assertTrue(out[0]["rich"])
        with h.http.lock:
            self.assertEqual([r["query"].get("lines") for r in h.http.requests if r["path"].endswith("/screen")], ["5"])
        h.http.screens.pop(SID)
        h.http.add(SID, "assistant", "text", "正在看日志")
        tail2 = say(h, "/tail", root=root)
        out = wait_until(lambda: [s for s in h.sent() if s["reply_to"] == tail2.id], what="/tail without a screen")
        self.assertIn("读不到终端画面", out[0]["text"])
        self.assertIn("Agent：正在看日志", out[0]["text"])
        stop = say(h, "/stop", root=root)
        wait_until(lambda: h.http.posts("/api/v1/sessions/%s/%s/interrupt" % (MID, SID)), what="interrupted")
        wait_until(lambda: [s for s in h.sent() if s["reply_to"] == stop.id], what="told")
        self.assertEqual(h.http.messages_to(MID, SID), [], "commands never go to the Agent")
        self.assertEqual(h.http.starts(), [], "nor to a model")


class RobustnessTest(unittest.TestCase):
    """What the first review found: nothing done for an account signed out since, no second topic for a send whose
    outcome is not known, an answer that did not all go out sent again, a take-back tried again."""

    def test_nothing_acted_on_for_the_account_before(self):
        h = desk(self, workbench_asks=True, workbench_commands=True)
        t = topic(h)
        h.http.interactions = [AsksTest.question(None)]
        wait_until(lambda: h.app.store.wb_ask(DESK, "ix-q"), what="the question")
        old = h.app.account_epoch() - 1  # as if another account signed in after the line was heard
        row = {"id": "msg_example_old", "chat_id": DESK, "root_id": t["root_id"], "parent_id": t["root_id"]}
        wb = h.app.workbench
        wb._answer(DESK, row, t, "1", old)
        wb._command(DESK, row, t, "/stop", old)
        self.assertEqual(h.http.answers, [])
        self.assertEqual(h.http.posts("/interrupt"), [])
        self.assertEqual(h.http.messages_to(MID, SID), [])

    def test_a_topic_whose_send_is_not_known_is_not_sent_again(self):
        world = world_with_desk()
        world.send_fail_always = "uncertain"
        h = Harness(self, config={"agent": True, "workbench": True, "workbench_chat": DESK}, world=world,
                    initialize=False)
        h.http.add_agent(SID, machine=MID)
        h.http.agent_list = [agent_row()]
        h.initialize()
        h.sign_in()
        row = wait_until(lambda: h.app.store.wb_topics(DESK).get((MID, SID)), what="the topic noted as unsure")
        self.assertEqual(row["root_id"], "")
        self.assertTrue(row["data"].get("unsure"))
        time.sleep(0.4)
        world.send_fail_always = None
        time.sleep(0.3)
        self.assertEqual([s for s in h.sent() if s["text"].startswith("🟡")], [], "never sent again")
        echo = world.push(DESK, "me", row["text"])  # the first one did go out after all: its echo
        got = wait_until(lambda: h.app.store.wb_topics(DESK)[(MID, SID)]["root_id"], what="adopted")
        self.assertEqual(got, echo.id)
        self.assertEqual(h.http.messages_to(MID, SID), [], "its echo is not a line for the Agent")
        owner = h.app._owner
        self.assertIsNotNone(h.app.store.send_get("workbench:topic:%s:%s:%s@%s" % (DESK, MID, SID, owner)),
                             "the journal's key is the account's own")

    def test_an_answer_that_did_not_go_out_is_sent_again(self):
        h = desk(self)
        root = topic(h)["root_id"]
        m = say(h, "再看一眼", root=root)
        wait_until(lambda: h.http.messages_to(MID, SID), what="handed over")
        h.world.send_fail_always = "rejected"
        h.http.add(SID, "assistant", "text", "看过了，没问题")
        h.http.end_turn(SID)
        wait_until(lambda: (h.app.store.wb_turn(DESK, m.id) or {}).get("data", {}).get("post_tries"),
                   what="the first try failed")
        h.world.send_fail_always = None
        reply = wait_until(lambda: [s for s in sent_in(h, root) if "看过了，没问题" in s["text"]], what="sent again")
        self.assertEqual(len(reply), 1)
        wait_until(lambda: h.app.store.wb_turn(DESK, m.id)["state"] == "posted", what="posted")
        wait_until(lambda: (DESK, m.id, "DONE") in h.world.reactions, what="the done mark")

    def test_a_take_back_that_failed_is_tried_again(self):
        h = desk(self, workbench_asks=True)
        topic(h)
        h.http.interactions = [AsksTest.question(None)]
        ask = wait_until(lambda: h.app.store.wb_ask(DESK, "ix-q"), what="the question")
        h.world.recall_fail = h.world.edit_fail = True
        h.http.history.append({"interaction": AsksTest.question(None), "status": "resolved"})
        h.http.interactions = []
        wait_until(lambda: (h.app.store.wb_ask(DESK, "ix-q")["data"] or {}).get("tries"), what="a failed try")
        self.assertEqual(h.app.store.wb_ask(DESK, "ix-q")["state"], "open")
        h.world.recall_fail = h.world.edit_fail = False
        wait_until(lambda: (DESK, ask["message_id"]) in h.world.recalls, what="taken back at last")
        wait_until(lambda: h.app.store.wb_ask(DESK, "ix-q")["state"] == "recalled", what="marked")

    def test_a_reply_answers_the_question_it_quotes(self):
        h = desk(self, workbench_asks=True)
        root = topic(h)["root_id"]
        first = AsksTest.question(None, id="ix-1")
        h.http.interactions = [first]
        a1 = wait_until(lambda: h.app.store.wb_ask(DESK, "ix-1"), what="the first question")
        second = AsksTest.question(None, id="ix-2", created_at=iso(1))
        h.http.interactions = [first, second]
        wait_until(lambda: h.app.store.wb_ask(DESK, "ix-2"), what="the second question")
        h.world.push(DESK, "me", "1", root_id=root, parent_id=a1["message_id"], placement="thread")
        ans = wait_until(lambda: h.http.answers, what="answered")
        self.assertEqual(ans[0]["id"], "ix-1", "the one quoted, not the newest")


if __name__ == "__main__":
    unittest.main()

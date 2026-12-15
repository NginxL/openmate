"""What agent_routes and agent_models may say besides where a request starts (routing.py), all off until a line asks:
which conversation a route's requests go on in (conv=), its acknowledgement (ack=), how a start is retried and what it
falls back to (fallback=, retries=, backoff=, cooldown=); the list of routes (agent_routes_command); and the words for
a conversation start the hub refused with a code. Feishu's: WeChat says a refused start as before."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import time
import unittest

from harness import Harness, wait_until
from openmate_core import routing
from openmate_core.agent import CONV_META, parse_models, parse_routes
from openmate_core.hub import HubError
from test_agent import agent, ask, run_of, running, started

TEAM, CHATTER, DM = "chat_example_team", "chat_example_chatter", "chat_example_dm_a"
FALLBACK = "主路由「%s」当前不可用，已自动降级到「%s」（如需中止请回复 /stop）"


def said(h, words):
    return [s for s in h.sent() if words in s["text"]]


def failed(h, msg):
    run = wait_until(lambda: (lambda r: r if r and r["state"] == "failed" else None)(run_of(h, msg)), what="failed")
    wait_until(lambda: said(h, run["error"][:12]), what="the failure said")  # (before the run ends: no send cut off)
    return run


def refuse(code, status=409, **more):
    return status, dict({"error": "hub 自己的一句话 /Users/someone/.config", "code": code}, **more)


def sends(h):
    return h.http.posts("/messages")


class PlainNameTest(unittest.TestCase):
    def test_only_a_bare_name_is_left(self):
        for raw, name in (("/Users/someone/bin/my-launcher", "my-launcher"), ("~/work/tools/coder", "coder"),
                          ("示例 MacBook Pro", "示例 MacBook Pro"), ("gpt-6.2-sol", "gpt-6.2-sol"),
                          ("studio.example.com", ""), ("mac-mini.local", ""), ("10.1.2.3 书房电脑", "书房电脑"),
                          ("看 https://example.com/x?y=1 这里", "看 这里"), ("**粗体** `code` @someone", "粗体 code someone"),
                          ("[链接](http://example.com/a)", "链接"), ("fe80::1ff:fe23:4567:890a 机器", "机器"),
                          ("dev_mac.local", ""), ("mac.本地", ""), ("书房 studio_2.example.org", "书房"),
                          (None, ""), ("a\nb", "a b")):
            self.assertEqual(routing.plain_name(raw), name, raw)
        self.assertEqual(len(routing.plain_name("长" * 100)), 40)


class RefusalWordsTest(unittest.TestCase):
    def test_every_code_says_what_to_do_and_never_to_wait(self):
        for code in routing.REFUSALS:
            status = 503 if code == "terminal_not_ready" else 409
            words = routing.refusal_words(HubError(status, "hub 的原话", code, data={
                "machine_name": "书房电脑", "launcher": "coder", "model": "gpt-6.2-sol", "user_message": "电脑那边的话",
                "detail": "/Users/someone/detail"}))
            self.assertTrue(words.startswith("这次没能开始处理（错误码 %s）：" % code), words)
            self.assertNotIn("稍后再试", words)
            self.assertIn("请", words, "what to do")
            for leak in ("hub 的原话", "电脑那边的话", "/Users", "detail"):
                self.assertNotIn(leak, words)
            if "{m}" in routing.REFUSALS[code]:
                self.assertIn("书房电脑", words)

    def test_the_computer_without_a_name_is_the_target_computer(self):
        words = routing.refusal_words(HubError(409, "x", "machine_pending", data={"machine_name": "mac-mini.local"}))
        self.assertIn("目标电脑还没有确认", words)

    def test_names_from_the_answer_are_bare(self):
        words = routing.refusal_words(HubError(409, "x", "model_not_offered", data={
            "launcher": "/Users/someone/bin/coder", "model": "**gpt-6.2-sol**",
            "available_models": ["gpt-6.2-astra", "https://example.com/models", "@someone", "C:\\models\\local-one"]}))
        self.assertEqual(words, "这次没能开始处理（错误码 model_not_offered）：启动器「coder」不提供模型「gpt-6.2-sol」，"
                                "它有：gpt-6.2-astra、someone、local-one。请在扩展设置里换一个模型，再重新发送。")
        words = routing.refusal_words(HubError(409, "x", "codex_invalid_config_model", data={
            "machine_name": "书房电脑", "model": "o9", "suggestion": "gpt-6.2-sol"}))
        self.assertIn("模型「o9」用不了，可以改成「gpt-6.2-sol」", words)

    def test_other_answers_are_none_of_these(self):
        self.assertIsNone(routing.refusal_words(HubError(409, "x", "dialog_open")))
        self.assertIsNone(routing.refusal_words(HubError(502, "x", "no_machine")), "only 409")
        self.assertIsNone(routing.refusal_words(HubError(503, "x", "launcher_missing")), "503 only for terminal_not_ready")


class RefusedStartTest(unittest.TestCase):
    def test_a_coded_refusal_is_said_with_its_code_and_what_to_do(self):
        h = agent(self)
        h.http.start_script = [refuse("claude_missing", machine_name="书房电脑", detail="exit 127 /Users/someone",
                                      user_message="电脑那边的话")]
        m = ask(h, "/agent 帮我看看")
        run = failed(h, m)
        self.assertEqual(run["error"], "这次没能开始处理（错误码 claude_missing）：书房电脑上还没有装 Claude Code，或者启动器找不到它。"
                                       "请先在这台电脑上装好，再重新发送。")
        text = wait_until(lambda: said(h, "错误码 claude_missing"), what="said")[0]["text"]
        for leak in ("hub 自己的一句话", "/Users", "电脑那边的话", "exit 127"):
            self.assertNotIn(leak, text)
        self.assertEqual(len(h.http.starts()), 1, "a refusal is not asked again")

    def test_a_503_terminal_not_ready_too(self):
        h = agent(self)
        h.http.start_script = [refuse("terminal_not_ready", status=503, machine_name="书房电脑")]
        m = ask(h, "/agent 帮我看看")
        self.assertIn("错误码 terminal_not_ready", failed(h, m)["error"])
        self.assertEqual(len(h.http.starts()), 1)

    def test_any_other_refusal_is_said_as_before(self):
        h = agent(self)
        h.http.start_script = [(409, {"error": "别的原因", "code": "some_new_code"})]
        m = ask(h, "/agent 帮我看看")
        self.assertEqual(failed(h, m)["error"], "没能启动 Agent：别的原因")

    def test_a_follow_up_s_refusal_is_said_as_before(self):
        h = agent(self)
        first = ask(h, "/agent 先问")
        run = running(h, first)
        h.tool("agent_reply", request=run["id"], text="答")
        h.http.send_refused[run["session_id"]] = (409, "no_machine", "none")
        m = ask(h, "/agent 接着问", root_id=first.id, thread_id=first.id)
        self.assertNotIn("错误码", failed(h, m)["error"], "only a conversation start's refusal")
        self.assertEqual(len(h.http.starts()), 1, "and never a new conversation without its context")

    def test_wechat_says_it_as_before(self):
        from test_wechat_platform import wechat
        h = wechat(self)
        self.assertFalse(h.app.agent.refusal_codes)
        h.http.start_script = [(409, {"error": "还没有电脑", "code": "no_machine"})]
        m = ask(h, "/agent 帮我看看", chat=DM)
        self.assertEqual(failed(h, m)["error"], "没能启动 Agent：还没有电脑")


class ParseTest(unittest.TestCase):
    def test_lines_without_the_options_are_as_they_were(self):
        self.assertEqual(parse_routes(["/c launcher=L1 machine=M1"]), [{"prefix": "/c", "launcher": "L1", "machine": "M1"}])
        self.assertEqual(parse_models(["opus=claude-opus-5-5 high launcher=L"]),
                         {"opus": {"alias": "opus", "model": "claude-opus-5-5", "effort": "high", "launcher": "L"}})

    def test_a_route_s_options(self):
        r = parse_routes(["/w conv=chat group=Proj ttl=2 reset=--new fallback=/c,opus retries=2 backoff=1-5 "
                          "cooldown=60 ack=收到，马上看 一下"])[0]
        self.assertEqual((r["conv"], r["group"], r["ttl"], r["reset"], r["ack"]), ("chat", "proj", 2.0, "--new", "收到，马上看 一下"))
        self.assertEqual(r["policy"], {"fallback": ["/c", "opus"], "retries": 2, "backoff": (1.0, 5.0), "cooldown": 60.0})
        self.assertEqual((r["launcher"], r["machine"]), ("", ""), "a line with conv= needs neither")
        self.assertEqual(parse_routes(["/g conv=global"])[0]["conv"], "global")
        self.assertEqual(parse_routes(["/m conv=message"])[0]["conv"], "", "each request its own, said so")

    def test_lines_that_are_not_usable_are_left_out(self):
        with self.assertLogs("openmate.agent", level="WARNING"):
            self.assertEqual(parse_routes([
                "/a conv=everywhere", "/b ttl=3 launcher=L", "/c group=g launcher=L", "/d conv=global ttl=3",
                "/e launcher=L retries=9", "/f launcher=L backoff=5-1", "/g launcher=L fallback=", "/h launcher=L ack=/stop",
                "/i launcher=L ack=" + "长" * 81, "/j conv=chat reset=/new", "/k retries=1", "/l launcher=L retries=1 retries=2",
            ]), [])
            self.assertEqual(parse_models(["opus=claude-opus-5-5 retries=x", "s=claude-sonnet-5-5 conv=global"]), {})

    def test_a_fallback_that_names_nothing_is_left_out(self):
        with self.assertLogs("openmate.agent", level="WARNING"):
            h = agent(self, agent_routes=["/c launcher=L1 fallback=/nowhere,/d,/c", "/d launcher=L2"])
        self.assertEqual(h.app.agent.routes[0]["policy"]["fallback"], ["/d"])


class FailoverTest(unittest.TestCase):
    ROUTES = ["/c launcher=L1 fallback=/d cooldown=30", "/d launcher=L2"]

    def test_without_a_policy_a_failure_that_may_pass_is_said_as_before(self):
        h = agent(self, agent_routes=["/c launcher=L1", "/d launcher=L2"])
        h.http.start_script = [(429, {"error": "太频繁", "code": "rate_limited"})]
        m = ask(h, "/c 帮我看看")
        self.assertEqual(failed(h, m)["error"], "没能启动 Agent：太频繁")
        self.assertEqual(len(h.http.starts()), 1)
        self.assertNotIn("fo", run_of(h, m))

    def test_a_failure_that_may_pass_is_tried_again_under_the_same_operation(self):
        h = agent(self, agent_models=["opus=claude-opus-5-5 retries=2 backoff=0.1-0.2"])
        h.http.start_script = [(429, {"error": "太频繁", "code": "rate_limited"}),
                               (529, {"error": "过载", "code": "overloaded"})]
        m = ask(h, "/agent opus 帮我看看")
        running(h, m)
        starts = h.http.starts()
        self.assertEqual(len(starts), 3)
        self.assertEqual(len({s["op"] for s in starts}), 1, "one operation however often it is tried")
        self.assertEqual(said(h, "自动降级"), [])

    def test_no_more_tries_than_asked(self):
        h = agent(self, agent_models=["opus=claude-opus-5-5 retries=1 backoff=0.1-0.1"])
        h.http.start_script = [(429, {"error": "太频繁", "code": "rate_limited"})] * 3
        m = ask(h, "/agent opus 帮我看看")
        self.assertIn("已经按设置重试过", failed(h, m)["error"])
        self.assertEqual(len(h.http.starts()), 2)

    def test_retry_after_is_kept_up_to_the_upper_bound(self):
        self.assertEqual(routing.backoff_wait({"backoff": (1.0, 30.0)}, 1, retry_after=7.0), 7.0)
        self.assertEqual(routing.backoff_wait({"backoff": (1.0, 30.0)}, 1, retry_after=90.0), 30.0)
        waits = [routing.backoff_wait({"backoff": (1.0, 30.0)}, n, rand=lambda: 1.0) for n in range(1, 8)]
        self.assertEqual(waits, [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0], "doubled, never above the upper bound")
        self.assertEqual(routing.backoff_wait({"backoff": (4.0, 30.0)}, 1, rand=lambda: 0.0), 2.0, "with jitter")
        h = agent(self, agent_models=["opus=claude-opus-5-5 retries=1 backoff=5-5"])
        h.http.start_script = [(429, {"error": "太频繁", "code": "rate_limited"}, {"Retry-After": "0.3"})]
        at = time.monotonic()
        running(h, ask(h, "/agent opus 帮我看看"))
        self.assertTrue(0.25 <= time.monotonic() - at < 3.0, "the answer's Retry-After, not the 5 seconds of the line")

    def test_what_may_have_been_delivered_is_neither_tried_again_nor_moved(self):
        h = agent(self, agent_routes=["/c launcher=L1 fallback=/d retries=3 backoff=0.1-0.1", "/d launcher=L2"])
        h.http.start_script = [(502, {"error": "不知道", "code": "internal", "delivered": "unknown"})]
        ask(h, "/c 帮我看看")
        started(h)
        time.sleep(0.6)
        self.assertEqual([s["body"]["launcher"] for s in h.http.starts() if s["body"].get("launcher") == "L2"], [])
        self.assertEqual(len({s["op"] for s in h.http.starts()}), 1)
        self.assertEqual(said(h, "自动降级"), [])

    def test_a_refusal_goes_to_the_next_candidate_and_the_chat_is_told_first(self):
        h = agent(self, agent_routes=self.ROUTES)
        h.http.start_by_launcher["L1"] = refuse("launcher_missing", launcher="L1")
        m = ask(h, "/c 帮我看看")
        run = running(h, m)
        starts = h.http.starts()
        self.assertEqual([s["body"]["launcher"] for s in starts], ["L1", "L2"], "a refusal is not tried again")
        self.assertNotEqual(starts[0]["op"], starts[1]["op"], "another candidate: another operation")
        note = wait_until(lambda: said(h, "自动降级"), what="told")
        self.assertEqual(len(note), 1)
        self.assertTrue(note[0]["text"].startswith(FALLBACK % ("L1", "L2")), note[0]["text"])
        self.assertEqual(note[0]["reply_to"], m.id, "where the request's own notices go")
        h.tool("agent_reply", request=run["id"], text="结果在这里")
        texts = [s["text"] for s in h.sent()]
        self.assertLess(next(i for i, t in enumerate(texts) if "自动降级" in t),
                        next(i for i, t in enumerate(texts) if "结果在这里" in t), "before the answer")
        # the candidate that failed cools: the next request goes straight to the one that worked
        m2 = ask(h, "/c 再来一个")
        running(h, m2)
        self.assertEqual([s["body"]["launcher"] for s in h.http.starts()], ["L1", "L2", "L2"])
        self.assertEqual(len(wait_until(lambda: (lambda x: x if len(x) == 2 else None)(said(h, "自动降级")), what="told")), 2)

    def test_a_named_503_is_tried_again_then_moved(self):
        h = agent(self, agent_routes=["/c launcher=L1 fallback=/d retries=1 backoff=0.1-0.1", "/d launcher=L2"])
        h.http.start_by_launcher["L1"] = refuse("terminal_not_ready", status=503, machine_name="书房电脑")
        running(h, ask(h, "/c 帮我看看"))
        self.assertEqual([s["body"]["launcher"] for s in h.http.starts()], ["L1", "L1", "L2"])

    def test_a_cooled_candidate_is_tried_again_after_its_cooldown(self):
        h = agent(self, agent_routes=["/c launcher=L1 fallback=/d cooldown=0", "/d launcher=L2"])
        h.http.start_by_launcher["L1"] = refuse("launcher_missing")
        running(h, ask(h, "/c 帮我看看"))
        del h.http.start_by_launcher["L1"]
        running(h, ask(h, "/c 再来一个"))
        self.assertEqual([s["body"]["launcher"] for s in h.http.starts()], ["L1", "L2", "L1"])

    def test_a_follow_up_in_the_thread_stays_with_the_one_that_worked(self):
        h = agent(self, agent_routes=self.ROUTES)
        h.http.start_by_launcher["L1"] = refuse("launcher_missing")
        m = ask(h, "/c 帮我看看")
        run = running(h, m)
        h.tool("agent_reply", request=run["id"], text="答")
        ask(h, "/c 接着做", root_id=m.id, thread_id=m.id)
        sent = wait_until(lambda: sends(h), what="the follow-up sent")
        self.assertIn(run["session_id"], sent[0]["path"], "the conversation the fallback started")
        self.assertEqual(len(h.http.starts()), 2)

    def test_another_alias_in_the_thread_starts_on_its_own_model(self):
        h = agent(self, agent_models=["opus=claude-opus-5-5 fallback=sonnet", "fast=claude-haiku-5-5 fallback=sonnet",
                                      "sonnet=claude-sonnet-5-5"])
        h.http.start_script = [refuse("model_not_offered", model="claude-opus-5-5")]
        m = ask(h, "/agent opus 帮我看看")
        run = running(h, m)
        h.tool("agent_reply", request=run["id"], text="答")
        running(h, ask(h, "/agent fast 换个模型看", root_id=m.id, thread_id=m.id))
        self.assertEqual([s["body"].get("model") for s in h.http.starts()],
                         ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"])
        self.assertEqual(len(said(h, "自动降级")), 1, "the other alias did not fall back")

    def test_retry_after_as_a_date_is_the_time_until_then(self):
        from email.utils import formatdate
        from openmate_core.hub import _date_wait
        now = 1_800_000_000.0
        self.assertAlmostEqual(_date_wait(formatdate(now + 12, usegmt=True), now), 12.0, places=3)
        self.assertEqual(_date_wait(formatdate(now - 60, usegmt=True), now), 0.0)
        for bad in ("soon", "", None):
            self.assertEqual(_date_wait(bad, now), 0.0)

    def test_the_labels_are_bare_names(self):
        h = agent(self, agent_routes=["/c launcher=/Users/someone/bin/L1 fallback=fast", "/d launcher=L2"],
                  agent_models=["fast=claude-sonnet-5-5 high launcher=https://example.com/x"])
        h.http.start_by_launcher["/Users/someone/bin/L1"] = refuse("launcher_incompatible")
        running(h, ask(h, "/c 帮我看看"))
        text = wait_until(lambda: said(h, "自动降级"), what="told")[0]["text"]
        self.assertTrue(text.startswith(FALLBACK % ("L1", "Sonnet 5.5（high）")), text)
        for leak in ("/Users", "example.com", "http"):
            self.assertNotIn(leak, text)

    def test_a_model_alias_falls_back_to_another(self):
        h = agent(self, agent_models=["opus=claude-opus-5-5 high fallback=sonnet", "sonnet=claude-sonnet-5-5"])
        h.http.start_script = [refuse("model_not_offered", model="claude-opus-5-5", delivered="none", retryable=False)]
        m = ask(h, "/agent opus 帮我看看")
        running(h, m)
        bodies = [s["body"] for s in h.http.starts()]
        self.assertEqual([(b.get("model"), b.get("effort")) for b in bodies],
                         [("claude-opus-5-5", "high"), ("claude-sonnet-5-5", None)])
        self.assertTrue(bodies[1]["prompt"].endswith("\n帮我看看"))
        text = wait_until(lambda: said(h, "自动降级"), what="told")[0]["text"]
        self.assertTrue(text.startswith(FALLBACK % ("Opus 5.5（high）", "Sonnet 5.5")), text)

    def test_when_every_candidate_refuses_the_last_refusal_is_said(self):
        h = agent(self, agent_routes=self.ROUTES)
        h.http.start_by_launcher.update(L1=refuse("launcher_missing", launcher="L1"), L2=refuse("not_logged_in", machine_name="书房电脑"))
        m = ask(h, "/c 帮我看看")
        self.assertIn("错误码 not_logged_in", failed(h, m)["error"])
        self.assertEqual([s["body"]["launcher"] for s in h.http.starts()], ["L1", "L2"])
        self.assertEqual(said(h, "自动降级"), [], "nothing started: nothing fell back")

    def test_a_follow_up_that_fails_never_opens_a_conversation_without_its_context(self):
        h = agent(self, agent_routes=self.ROUTES)
        m = ask(h, "/c 帮我看看")
        run = running(h, m)
        h.tool("agent_reply", request=run["id"], text="答")
        h.http.send_refused[run["session_id"]] = (409, "dialog_open", "none")
        m2 = ask(h, "/c 接着做", root_id=m.id, thread_id=m.id)
        failed(h, m2)
        self.assertEqual(len(h.http.starts()), 1)
        self.assertEqual(said(h, "自动降级"), [])


class ConversationTest(unittest.TestCase):
    def answer(self, h, m, text="答"):
        run = running(h, m)
        h.tool("agent_reply", request=run["id"], text=text)
        return run

    def test_without_conv_each_request_has_its_own_as_before(self):
        h = agent(self, agent_routes=["/w launcher=L1"])
        self.answer(h, ask(h, "/w 第一件"))
        self.answer(h, ask(h, "/w 第二件", chat=DM))
        self.assertEqual(len(h.http.starts()), 2)
        self.assertEqual(sends(h), [])
        self.assertIsNone(run_of(h, ask(h, "/w 第三件")).get("conv_key"))

    def test_global_one_conversation_everywhere_and_the_answers_go_back_where_asked(self):
        h = agent(self, agent_routes=["/w conv=global"])
        first = ask(h, "/w 第一件")
        run = self.answer(h, first, "第一件的答案")
        second = ask(h, "/w 第二件", chat=DM)
        run2 = running(h, second)
        self.assertEqual(run2["session_id"], run["session_id"])
        self.assertEqual(len(h.http.starts()), 1)
        self.assertTrue(sends(h)[0]["body"]["text"].endswith("\n第二件"))
        h.tool("agent_reply", request=run2["id"], text="第二件的答案")
        by_text = {s["text"].split("\n")[0]: s for s in h.sent()}
        self.assertEqual((by_text["第一件的答案"]["chat"], by_text["第一件的答案"]["reply_to"]), (TEAM, first.id))
        self.assertEqual(by_text["第二件的答案"]["chat"], DM, "the answer goes back where it was asked")

    def test_commands_of_one_group_share_it(self):
        h = agent(self, agent_routes=["/w conv=global group=proj", "/r conv=global group=proj", "/x conv=global"])
        run = self.answer(h, ask(h, "/w 第一件"))
        self.assertEqual(running(h, ask(h, "/r 第二件", chat=CHATTER))["session_id"], run["session_id"])
        self.assertNotEqual(running(h, ask(h, "/x 别的命令"))["session_id"], run["session_id"])
        self.assertEqual(len(h.http.starts()), 2)

    def test_chat_one_per_chat_kept_over_a_restart_until_its_ttl(self):
        h = agent(self, agent_routes=["/w conv=chat ttl=2"])
        run = self.answer(h, ask(h, "/w 第一件"))
        self.assertEqual(running(h, ask(h, "/w 同一个群的另一条"))["session_id"], run["session_id"])
        other = self.answer(h, ask(h, "/w 别的会话", chat=DM))
        self.assertNotEqual(other["session_id"], run["session_id"])
        self.assertEqual(len(h.http.starts()), 2)
        h2 = h.restart()
        h2.sign_in()
        wait_until(lambda: h2.app._catchup_done.is_set(), what="catch-up")
        self.assertEqual(running(h2, ask(h2, "/w 重启之后"))["session_id"], run["session_id"])
        self.assertEqual(len(h2.http.starts()), 2, "a restart keeps the chat's conversation")
        key = CONV_META + "c:/w:" + TEAM
        kept = json.loads(h2.app.store.meta_get(key))
        h2.app.store.meta_set(key, json.dumps(dict(kept, at=time.time() - 2 * 3600 - 5)))  # last asked over 2 hours ago
        fresh = running(h2, ask(h2, "/w 过期之后"))
        self.assertNotEqual(fresh["session_id"], run["session_id"])
        self.assertEqual(len(h2.http.starts()), 3)
        self.assertEqual(running(h2, ask(h2, "/w 接着新的"))["session_id"], fresh["session_id"])

    def test_the_conversation_outlives_its_run(self):
        h = agent(self, agent_routes=["/w conv=global"])
        run = self.answer(h, ask(h, "/w 第一件"))
        with h.app.store._lock:
            h.app.store._db.execute("DELETE FROM runs")
            h.app.store._db.commit()
        self.assertEqual(running(h, ask(h, "/w 很久以后"))["session_id"], run["session_id"])
        self.assertEqual(len(h.http.starts()), 1)
        self.assertIn("persona-context", sends(h)[0]["body"]["text"], "with its context, as any follow-up")

    def test_the_reset_flag_starts_a_new_one(self):
        h = agent(self, agent_routes=["/w conv=chat reset=--new"])
        run = self.answer(h, ask(h, "/w 第一件"))
        fresh = running(h, ask(h, "/w --new 重新来"))
        self.assertNotEqual(fresh["session_id"], run["session_id"])
        prompt = h.http.starts()[1]["body"]["prompt"]
        self.assertTrue(prompt.endswith("\n重新来"), "the flag is not part of the request")
        self.assertEqual(running(h, ask(h, "/w 接着新的"))["session_id"], fresh["session_id"])
        self.assertEqual(running(h, ask(h, "/w --newer 不是标记"))["session_id"], fresh["session_id"])

    def test_a_conversation_deleted_in_persona_is_replaced(self):
        h = agent(self, agent_routes=["/w conv=global"])
        run = self.answer(h, ask(h, "/w 第一件"))
        h.http.send_refused[run["session_id"]] = (410, "conversation_deleted", "none")
        fresh = running(h, ask(h, "/w 第二件"))
        self.assertNotEqual(fresh["session_id"], run["session_id"])
        self.assertEqual(running(h, ask(h, "/w 第三件", chat=DM))["session_id"], fresh["session_id"])

    def test_the_acknowledgement_goes_under_the_request_and_never_in_the_way(self):
        h = agent(self, agent_routes=["/w launcher=L1 ack=收到，这就看"])
        m = ask(h, "/w 第一件")
        running(h, m)
        ack = wait_until(lambda: said(h, "收到，这就看"), what="the acknowledgement")
        self.assertEqual((len(ack), ack[0]["reply_to"]), (1, m.id))
        h.world.send_fail = "rejected"
        m2 = ask(h, "/w 第二件")
        running(h, m2)
        self.assertEqual(len(said(h, "收到，这就看")), 1, "one that could not be sent: the request is handed over all the same")
        self.assertEqual(len(h.http.starts()), 2)

    def test_no_acknowledgement_under_a_request_taken_back(self):
        from unittest.mock import patch
        h = agent(self, agent_routes=["/w launcher=L1 ack=收到，这就看"])
        with patch.object(h.app.backend, "message_gone", return_value=True, create=True):
            m = ask(h, "/w 第一件")
            wait_until(lambda: (run_of(h, m) or {}).get("state") not in (None, "starting"), what="the run ended")
        time.sleep(0.2)
        self.assertEqual(said(h, "收到，这就看"), [])

    def test_another_account_forgets_the_conversations(self):
        h = agent(self, agent_routes=["/w conv=global"])
        self.answer(h, ask(h, "/w 第一件"))
        self.assertTrue(h.app.store.meta_get(CONV_META + "g:/w"))
        h.app.store.wipe_account_data("user_example_other")
        self.assertEqual(h.app.store.meta_get(CONV_META + "g:/w"), "")


class RoutesCommandTest(unittest.TestCase):
    CONFIG = dict(agent_routes=["/c launcher=/Users/someone/bin/L1 machine=mac-secret-2 fallback=/d,opus retries=2",
                                "/d launcher=L2 conv=global"],
                  agent_models=["opus=claude-opus-5-5 high", "fast=claude-sonnet-5-5 launcher=L3 fallback=opus"],
                  agent_prefix_aliases=["/a"], agent_machine="mac-secret-1", agent_cdx=True)

    def test_off_by_default_nothing_takes_the_command(self):
        h = agent(self, **self.CONFIG)
        self.assertEqual(h.app.agent.routes_command, "")
        n = len(h.sent())
        ask(h, "/rt")
        time.sleep(0.4)
        self.assertEqual((len(h.sent()), h.http.starts()), (n, []))

    def test_the_list_is_said_where_a_stop_s_notice_goes_and_starts_nothing(self):
        h = agent(self, agent_routes_command="/rt", **self.CONFIG)
        m = ask(h, "/rt")
        s = wait_until(lambda: said(h, "当前路由"), what="the list")[0]
        self.assertEqual(s["reply_to"], m.id)
        lines = s["text"].split("\n")
        self.assertIn("！（也认 /agent、/a）：默认启动器", lines)
        self.assertIn("/cdx：codex · GPT-6.2 Sol（ultra）", lines)
        self.assertIn("/c：L1；重试 2 次；备选：/d → opus", lines)
        self.assertIn("/d：L2；对话：全局共用一个对话", lines)
        self.assertIn("opus：Opus 5.5（high）", lines)
        self.assertIn("fast：L3 · Sonnet 5.5；备选：opus", lines)
        for leak in ("mac-secret", "/Users", "someone"):
            self.assertNotIn(leak, s["text"])
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [], "no conversation, no model")
        h.app.agent.on_message(h.app.store.message(TEAM, m.id))  # delivered again: said once
        time.sleep(0.2)
        self.assertEqual(len(said(h, "当前路由")), 1)

    def test_only_the_user_s_own_command_alone(self):
        h = agent(self, agent_routes_command="/rt", **self.CONFIG)
        h.world.push(TEAM, "user_example_a", "/rt")
        ask(h, "/rt 带了参数")
        ask(h, "说一下 /rt")
        time.sleep(0.4)
        self.assertEqual(said(h, "当前路由"), [])
        self.assertEqual(h.http.starts(), [], "nor a request")

    def test_a_command_another_one_has_is_off(self):
        for taken in ("/stop", "/agent", "/a", "/c", "/cdx", "rt", "/r t"):
            with self.assertLogs("openmate.agent", level="WARNING"):
                h = agent(self, agent_routes_command=taken, **self.CONFIG)
            self.assertEqual(h.app.agent.routes_command, "", taken)

    def test_wechat_has_no_such_setting(self):
        from test_wechat_platform import wechat
        h = wechat(self, agent_routes_command="/rt", agent_routes=["/w conv=global"])
        self.assertEqual((h.app.agent.routes_command, h.app.agent.routes), ("", []))


class DefaultsTest(unittest.TestCase):
    def test_nothing_is_on_until_a_line_asks(self):
        h = Harness(self)
        a = h.app.agent
        self.assertEqual((a.routes, a.models, a.routes_command), ([], {}, ""))
        props = h.app.manifest["configuration"]["properties"]
        self.assertEqual((props["agent_routes"]["default"], props["agent_models"]["default"],
                          props["agent_routes_command"]["default"]), ([], [], ""))

    def test_a_request_without_a_policy_has_none(self):
        h = agent(self, agent_routes=["/c launcher=L1"], agent_models=["opus=claude-opus-5-5"])
        for text in ("/agent 普通", "/c 路由", "/agent opus 简称"):
            run = running(h, ask(h, text))
            for key in ("fo", "conv_key", "route_ack", "fo_used"):
                self.assertNotIn(key, run, text)


if __name__ == "__main__":
    unittest.main()

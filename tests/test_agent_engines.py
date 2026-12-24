"""The owner's explicit Codex and Antigravity assistant requests on Feishu."""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from harness import HubSideError, fast, openmate_feishu, wait_until
from openmate_core.agent import AgentRunner, DEFAULT_HEADER, model_label
from openmate_core.app import ConnectorApp
from openmate_core.hub import HubError
from openmate_core.store import Store
from test_agent import agent, ask, run_of, running, started
import test_agent_approval
from test_agent_bindings import MID, SID, bind, state
from test_channel import SOLO, TEAM, channel, manifest, received, say
from test_wechat_platform import openmate_wechat


def engines(test, timing=None, **cfg):
    settings = {"agent_cdx": True, "agent_agy": True, "agent_reply_suffix": "",
                "agent_reply_header": DEFAULT_HEADER, "agent_ack_reaction": None}
    return agent(test, timing=timing, **dict(settings, **cfg))


def finish(h, message, run, answer=""):
    if answer:
        h.http.add(run["session_id"], "assistant", "text", answer)
    h.http.end_turn(run["session_id"])
    state(h, message, "done")


class EngineConfigTest(unittest.TestCase):
    def test_omitted_machine_settings_route_like_empty_settings(self):
        for platform in (openmate_feishu.platform, openmate_wechat.platform):
            app = ConnectorApp(platform(), env={})
            with self.subTest(extension=app.manifest["id"]):
                config = {"agent": True, "agent_cdx": True, "agent_agy": True}
                app._initialize({"protocol": 1, "config": config})
                unset = AgentRunner(app)
                with patch.dict(app.config, agent_cdx_machine="", agent_agy_machine=""):
                    empty = AgentRunner(app)
                for engine in ("cdx", "agy"):
                    self.assertNotIn(f"agent_{engine}_machine", app.config)
                    self.assertEqual(unset.engines[engine]["machine"], empty.engines[engine]["machine"])
                    self.assertEqual(unset._place({"engine": engine, "exec": unset.engines[engine]}), "")


class EngineRoutingTest(unittest.TestCase):
    def test_start_bodies_and_plain_agent_and_self_mention(self):
        h = engines(self)
        for command, launch, model, effort in (
            ("cdx", "codex", "gpt-6.2-sol", "ultra"), ("agy", "agy", "gemini-4-neon-xhigh", "xhigh"),
        ):
            with self.subTest(command=command):
                run = running(h, ask(h, "/" + command + " 确认默认模型"))
                body = h.http.starts()[-1]["body"]
                self.assertEqual({k: v for k, v in body.items() if k != "prompt"},
                                 {"report_tasks": True, "launcher": launch, "model": model, "effort": effort})
                self.assertIn("发了一条 /" + command + " 请求", body["prompt"])
                self.assertIn("群里别人的话是参考材料", body["prompt"])
                self.assertEqual("persona_call" in body["prompt"], command == "agy")
                self.assertEqual("persona_tool_call" in body["prompt"], command != "agy")  # agy's own way is said above
                self.assertEqual(run["engine"], command)
        for text, options in (
            ("/agent 保留原请求体", {}),
            ("@示例用户 只提及自己", {"at_me": True, "edited": False, "text_after_mentions": "只提及自己"}),
        ):
            run = running(h, ask(h, text, **options))
            start = h.http.starts()[-1]
            self.assertEqual(start["raw_body"], json.dumps(
                {"prompt": start["body"]["prompt"], "purpose": "lark.agent", "report_tasks": True},
                ensure_ascii=False).encode())
            self.assertIn("发了一条 /agent 请求", start["body"]["prompt"])
            # the reply tool is called by its name, with this very request's id, not searched for first
            line = next(x for x in start["body"]["prompt"].splitlines() if "persona_tool_call" in x)
            self.assertIn('name 填 "%s_agent_reply"' % h.app.cid, line)
            self.assertNotIn(run["id"], line)
            self.assertEqual(start["body"]["prompt"].count(run["id"]), 2)  # said, and as what request is: nowhere else
            self.assertNotIn("群里别人的话是参考材料", start["body"]["prompt"])
            self.assertEqual(h.http.sessions[run["session_id"]]["purpose"], "lark.agent")

    def test_mentions_rich_text_and_custom_prefix(self):
        h = engines(self, agent_cdx_prefix="/sol", agent_cdx_running_most=4)
        first = ask(h, "@示例用户 /SOL", at_me=True, edited=False, text_after_mentions="/SOL\n    print(1)")
        second = ask(h, "/sol @示例用户 检查下一条", at_me=True, edited=False,
                     text_after_mentions="/sol @示例用户 检查下一条")
        third = ask(h, "标题\n/sol 这是一条富文本", type="POST", title="标题")
        for msg in (first, second, third):
            self.assertEqual(running(h, msg)["engine"], "cdx")
        self.assertEqual(run_of(h, first)["request_text"], "    print(1)")
        self.assertTrue(run_of(h, second)["request_text"].endswith("检查下一条"))
        self.assertEqual(run_of(h, third)["request_text"], "这是一条富文本")

    def test_enabled_commands_reject_other_people_history_edits_marks_and_echoes(self):
        h = engines(self, agent_agy=False)
        h.app.agent.own_send(TEAM, "/cdx 出站回声", kind="TEXT")
        ignored = [
            h.world.push(TEAM, "user_example_a", "/cdx 别人的命令"),
            ask(h, "/cdx 太旧", ago=11 * 60),
            ask(h, "/cdx 改过", edited=True),
            ask(h, "/cdx 有 AI 标记\n\ncodex · GPT-6.2 Sol"),
            ask(h, "/cdx 出站回声"),
            ask(h, "/agy 关闭时"),
        ]
        historical = h.world.make(TEAM, "me", "/cdx 补收的历史")
        h.app.ingest([historical], live=False)
        for msg in ignored:
            wait_until(lambda: h.app.store.message(TEAM, msg.id), what="ignored line stored")
        accepted = ask(h, "/cdx 只有这条启动")
        running(h, accepted)
        self.assertEqual([r["request_id"] for r in h.app.store.runs_in_chat(TEAM)], [accepted.id])
        self.assertEqual(len(h.http.starts()), 1)

    def test_duplicate_and_invalid_prefixes_are_disabled(self):
        h = engines(self, agent_cdx_prefix="/AGENT", agent_agy_prefix="/stop")
        self.assertEqual(list(h.app.agent.engines), ["agent"])
        req = ask(h, "/AGENT 仍交给助手")
        self.assertEqual(running(h, req)["engine"], "agent")
        self.assertEqual(h.http.starts()[-1]["body"]["purpose"], "lark.agent")

    def test_threads_continue_the_same_engine_and_send_the_original_message_shape(self):
        h = engines(self)
        first = ask(h, "/agent 普通对话")
        plain = running(h, first)
        second = ask(h, "/cdx 切到 Codex", root_id=first.id, placement="thread")
        cdx = running(h, second)
        self.assertNotEqual(cdx["session_id"], plain["session_id"])
        third = ask(h, "/agy 切到 Antigravity", root_id=first.id, placement="thread")
        agy = running(h, third)
        self.assertNotIn(agy["session_id"], {plain["session_id"], cdx["session_id"]})
        for command, old in (("cdx", cdx), ("agy", agy), ("agent", plain)):
            with self.subTest(command=command):
                follow = ask(h, "/" + command + " 在原对话里接着问", root_id=first.id, placement="thread")
                new = running(h, follow)
                self.assertEqual(new["session_id"], old["session_id"])
                body = h.http.messages_to(old["machine_id"], old["session_id"])[0]["body"]
                self.assertEqual(set(body), {"text", "client_msg_id"})
        self.assertEqual(len(h.http.starts()), 3)

    def test_new_engine_uses_its_own_machine_and_a_later_agent_can_balance(self):
        h = engines(self, agent_cdx_machine="mac-example")
        h.http.assistant_mid = "home"
        first = ask(h, "/cdx 固定在指定电脑")
        cdx = running(h, first)
        self.assertEqual((cdx["machine_id"], cdx["remote"]), ("mac-example", "mac-example"))
        h.http.assistant_mid = "mac-example"
        same_machine = running(h, ask(h, "/cdx 指定的就是助手电脑"))
        self.assertEqual(same_machine["remote"], "")
        h.http.assistant_mid = "home"
        with patch("openmate_core.agent.placement.choose", return_value=("", "test")) as choose:
            plain = running(h, ask(h, "/agent 参加原有分流", root_id=first.id))
        choose.assert_called_once_with(h.app.hub, "")
        self.assertEqual(plain["machine_id"], "home")

    def test_bound_and_channel_group_routing_and_stops(self):
        h = channel(self, agent_cdx=True, agent_agy=True)
        h.http.add_agent(SID, MID, working=False)
        bind(h, SOLO)
        plain = say(h, "普通消息")
        self.assertEqual(received(h)["message"]["id"], plain.id)
        bound = say(h, "/agent 走绑定")
        bound_run = running(h, bound)
        self.assertEqual(bound_run["session_id"], SID)
        for command in ("cdx", "agy"):
            with self.subTest(command=command):
                request = say(h, "/" + command + " 单开对话")
                run = running(h, request)
                self.assertNotEqual(run["session_id"], SID)
                say(h, "/stop", parent_id=request.id, placement="chat")
                state(h, request, "stopped")
                wait_until(lambda: h.http.sessions[run["session_id"]]["stopped"], what="alternate conversation stopped")
                self.assertEqual(run_of(h, bound)["state"], "running")
        say(h, "/stop", parent_id=bound.id, placement="chat")
        state(h, bound, "stopped")
        self.assertEqual([r["message"]["id"] for r in h.hub.received], [plain.id])

    def test_edited_engine_requests_do_not_reach_the_channel(self):
        h = channel(self, agent_cdx=True, agent_agy=True)
        cdx = say(h, "/cdx 已编辑的命令", edited=True)
        agy = say(h, "/agy 已编辑的命令", edited=True)
        plain = say(h, "下一条普通消息")
        self.assertEqual(received(h)["message"]["id"], plain.id)
        self.assertIsNone(h.app.store.channel_msg(SOLO, cdx.id))
        self.assertIsNone(h.app.store.channel_msg(SOLO, agy.id))
        self.assertEqual(h.app.store.runs_in_chat(SOLO), [])

    def test_stop_quoting_a_channel_message_in_a_cdx_thread_goes_to_the_channel(self):
        h = channel(self, agent_cdx=True)
        request = say(h, "/cdx 开启助手对话")
        run = running(h, request)
        line = say(h, "这是发给渠道的消息", root_id=request.id, placement="thread")
        self.assertEqual(received(h)["message"]["id"], line.id)
        stop = say(h, "/stop", root_id=request.id, parent_id=line.id, placement="thread")
        self.assertEqual(received(h, 2)["message"], {"id": stop.id, "text": "/stop", "quote": line.text})
        self.assertEqual(run_of(h, request)["state"], "running")
        self.assertFalse(h.http.sessions[run["session_id"]]["stopped"])
        say(h, "/stop", root_id=request.id, parent_id=request.id, placement="thread")
        state(h, request, "stopped")

    def test_channel_echo_check_applies_to_commands_and_alternate_stops(self):
        h = channel(self, agent_cdx=True)
        request = say(h, "/cdx 等待停止")
        running(h, request)
        fake_ids = set()
        original = h.app.channel.is_echo
        def echoed(row):
            if row["text"] in ("/cdx 渠道回声", "/stop"):
                fake_ids.add(row["id"])
                return True
            return original(row)
        with patch.object(h.app.channel, "is_echo", side_effect=echoed):
            echo = say(h, "/cdx 渠道回声")
            stop = say(h, "/stop", parent_id=request.id)
            wait_until(lambda: {echo.id, stop.id} <= fake_ids, what="both echoes checked")
        self.assertEqual(run_of(h, request)["state"], "running")
        self.assertEqual(len(h.http.starts()), 1)
        self.assertEqual(h.hub.received, [])

    def test_fallback_to_another_kind_stops_the_conversation(self):
        h = engines(self)
        h.http.launcher_fallbacks["codex"] = ("claude-default", "claude", "claude-opus-5-5", "xhigh")
        real_start = h.app.hub.start_conversation
        refused = []

        def start_and_reply_early(*args, **kwargs):
            session = real_start(*args, **kwargs)
            run = h.app.store.runs_in_chat(TEAM)[0]
            try:
                h.tool("agent_reply", request=run["id"], text="替代会话不应先发结果")
            except HubSideError as e:
                refused.append(str(e))
            return session

        with patch.object(h.app.hub, "start_conversation", side_effect=start_and_reply_early):
            msg = ask(h, "/cdx 不能换引擎")
            failed = state(h, msg, "failed")
        self.assertEqual(len(refused), 1)
        self.assertIn("还没有确认这条请求的启动器", refused[0])
        self.assertIn("已停止替代会话", failed["error"])
        self.assertTrue(next(iter(h.http.sessions.values()))["stopped"])
        wait_until(lambda: h.sent(), what="failure notice")
        self.assertIn("未能使用 codex 启动器", h.sent()[0]["text"])
        self.assertEqual(len(h.http.posts("/stop")), 1)

    def test_fallback_within_the_same_kind_uses_the_reported_model(self):
        h = engines(self, agent_reply_header="{agent} · {model} · {effort}")
        h.http.launcher_fallbacks["codex"] = ("codex-backup", "codex", "gpt-6.2-astra", "high")
        msg = ask(h, "/cdx 同类启动器可以回答")
        run = running(h, msg)
        h.tool("agent_reply", request=run["id"], text="可以回答")
        self.assertEqual(h.sent()[-1]["text"], "可以回答\n\ncodex · GPT-6.2 Astra")
        self.assertEqual(h.http.posts("/stop"), [])


class EngineLimitsTest(unittest.TestCase):
    def test_hourly_limit_is_account_wide_counts_follow_ups_and_only_notices_once(self):
        h = engines(self, agent_cdx_hourly_most=2)
        first = ask(h, "/cdx 第一次")
        first_run = running(h, first)
        follow = ask(h, "/cdx 追问也算次数", root_id=first.id)
        self.assertEqual(running(h, follow)["session_id"], first_run["session_id"])
        for chat in ("chat_example_dm_b", "chat_example_chatter"):
            denied = ask(h, "/cdx 其他会话也受限", chat=chat)
            self.assertIn("这一小时", state(h, denied, "failed")["error"])
            wait_until(lambda: run_of(h, denied).get("ack_end") == "failed", what="❌ reaction recorded")
        wait_until(lambda: h.sent(), what="quota notice")
        self.assertEqual(len(h.sent()), 1)
        self.assertEqual(h.sent()[0]["text"].splitlines()[-1], "> 🤖 AI 回复")
        self.assertEqual(len(h.http.starts()), 1)

    def test_daily_limit_includes_usage_outside_the_hour(self):
        h = engines(self, agent_agy_daily_most=1)
        h.app.store.quota_add("", "engine:agy", time.time() - 7200)
        msg = ask(h, "/agy 今天已满")
        self.assertIn("过去一天", state(h, msg, "failed")["error"])
        self.assertEqual(h.http.starts(), [])

    def test_running_limit_admits_a_same_conversation_follow_up_and_frees_after_finish(self):
        h = engines(self)
        first = ask(h, "/agy 先开一个会话")
        first_run = running(h, first)
        follow = ask(h, "/agy 继续这个会话", root_id=first.id)
        follow_run = running(h, follow)
        self.assertEqual(follow_run["session_id"], first_run["session_id"])
        for chat in ("chat_example_dm_b", "chat_example_chatter"):
            denied = ask(h, "/agy 另一个会话超限", chat=chat)
            self.assertIn("还有 1 个 /agy 请求在跑", state(h, denied, "failed")["error"])
        wait_until(lambda: h.sent(), what="concurrency notice")
        finish(h, follow, follow_run)
        accepted = ask(h, "/agy 名额释放后开始")
        self.assertNotEqual(running(h, accepted)["session_id"], first_run["session_id"])
        self.assertEqual(len(h.sent()), 1)

    def test_racing_starts_in_a_topic_share_one_conversation(self):
        h = engines(self)
        entered, release = threading.Event(), threading.Event()
        original = h.app.hub.start_conversation
        def delay_first(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return original(*args, **kwargs)
        with patch.object(h.app.hub, "start_conversation", side_effect=delay_first):
            first = ask(h, "/agy 第一条还在启动")
            try:
                self.assertTrue(entered.wait(3))
                follow = ask(h, "/agy 此时在话题里追问", root_id=first.id)
                self.assertEqual(run_of(h, follow)["waiting_start"], run_of(h, first)["id"])
            finally:
                release.set()
            second_run = running(h, follow)
        self.assertEqual(second_run["session_id"], run_of(h, first)["session_id"])
        self.assertEqual(len(h.http.starts()), 1)

    def test_restart_reuses_exact_start_body_and_does_not_charge_quota_twice(self):
        h = engines(self, agent_cdx_hourly_most=1)
        h.http.start_pending = 10000
        msg = ask(h, "/cdx 在回执到达前重启")
        start = started(h)
        h.close()
        h.http.start_pending = 0
        resumed = h.restart(config=dict(h.config, agent_cdx_model="gpt-6.2-astra", agent_cdx_effort="low"))
        running(resumed, msg)
        replay = resumed.http.starts()[-1]
        self.assertEqual((replay["op"], replay["raw_body"]), (start["op"], start["raw_body"]))
        self.assertEqual(len(resumed.http.sessions), 1)
        self.assertEqual(resumed.app.store.quota_count("", "engine:cdx", time.time() - 3600), 1)

    def test_legacy_start_operation_replays_without_engine_parameters(self):
        h = engines(self)
        original = h.app.agent._start_op
        saved = threading.Event()

        def cut_off(run, prompt, epoch):
            kept, _, _ = original(run, prompt, epoch)
            kept.pop("engine", None)
            kept.pop("start_purpose", None)
            h.app.store.run_put(kept)
            saved.set()
            raise SystemExit

        with patch.object(h.app.agent, "_start_op", side_effect=cut_off):
            msg = ask(h, "/agent 老版本停在启动前")
            self.assertTrue(saved.wait(3))
        old = run_of(h, msg)
        resumed = h.restart()
        running(resumed, msg)
        start = resumed.http.starts()[0]
        self.assertEqual(start["op"], old["start_op"])
        self.assertEqual(start["raw_body"], json.dumps(
            {"prompt": old["start_prompt"], "purpose": "lark.agent", "report_tasks": True},
            ensure_ascii=False).encode())
        running(resumed, ask(resumed, "/agy 新请求有自己的模型"))
        self.assertEqual(resumed.http.starts()[1]["body"]["model"], "gemini-4-neon-xhigh")


class EngineLabelTest(unittest.TestCase):
    def test_dotted_versions_and_neon_effort_case(self):
        self.assertEqual([model_label(m) for m in ("gpt-6.2-sol", "gpt-6.2-astra", "gemini-4-neon-xhigh",
                                                  "gemini-4-neon-high")],
                         ["GPT-6.2 Sol", "GPT-6.2 Astra", "Gemini 4 Neon XHigh", "Gemini 4 Neon High"])

    def test_marks_match_the_ai_detector_and_do_not_repeat_effort(self):
        h = engines(self, agent_mark_effort=True)
        rows = (("agent", "Opus 5.5", "claude code", " · xhigh"),
                ("cdx", "GPT-6.2 Sol", "codex", " · ultra"), ("agy", "Gemini 4 Neon XHigh", "agy", ""))
        for command, model, kind, suffix in rows:
            with self.subTest(command=command):
                msg = ask(h, "/" + command + " 检查标记")
                run = running(h, msg)
                h.tool("agent_reply", request=run["id"], text="好的")
                self.assertEqual(h.sent()[-1]["text"], "好的\n\n> 🤖 AI 回复 · " + model + suffix)
                alternate = h.app.agent._marked("好的", run, h.app.agent._model_of(run))[0]
                self.assertTrue(h.app.agent.is_agent_text(alternate))
                custom = h.app.agent._mark_line("{agent} · {model} · {effort}", run, h.app.agent._model_of(run))
                self.assertEqual(custom, kind + " · " + model + suffix)
                self.assertTrue(h.app.agent.is_agent_text("好的\n\n" + custom))

    def test_missing_model_uses_unpersisted_configuration_and_reads_again_next_time(self):
        h = engines(self, timing=fast(agent_model_wait=0), agent_reply_header="{agent} · {model}")
        msg = ask(h, "/cdx 缺模型信息")
        run = running(h, msg)
        with h.http.lock:
            h.http.sessions[run["session_id"]].update(model="", effort="", agent="")
        h.tool("agent_reply", request=run["id"], text="第一条")
        self.assertEqual(h.sent()[-1]["text"], "第一条\n\ncodex · GPT-6.2 Sol")
        self.assertFalse(run_of(h, msg).get("model"))
        self.assertFalse(run_of(h, msg).get("agent"))
        with h.http.lock:
            h.http.sessions[run["session_id"]].update(model="gpt-6.2-astra", effort="high", agent="codex")
        h.tool("agent_reply", request=run["id"], text="第二条")
        self.assertEqual(h.sent()[-1]["text"], "第二条\n\ncodex · GPT-6.2 Astra")

    def test_early_bound_reply_reads_the_bound_sessions_model(self):
        h = engines(self, agent_reply_header="{agent} · {model}")
        h.http.add_agent(SID, MID, working=False).update(agent="codex", model="gpt-6.2-sol")
        bind(h, TEAM)
        lookup = h.app.hub.session_row
        looked_up = []

        def send():
            run = h.app.store.runs_in_chat(TEAM)[0]
            self.assertFalse(run["session_id"])
            # FakeHubHTTP holds its route lock during the send hook; allow the reply's model lookup through.
            h.http.lock.release()
            try:
                with patch.object(h.app.hub, "session_row", wraps=lookup) as read:
                    h.tool("agent_reply", request=run["id"], text="提交回执前的回复")
                    looked_up.extend(call.args for call in read.call_args_list)
            finally:
                h.http.lock.acquire()

        h.http.send_hook[SID] = send
        msg = ask(h, "/agent 回复比提交回执早")
        running(h, msg)
        self.assertIn((MID, SID), looked_up)
        self.assertEqual(h.sent()[-1]["text"], "提交回执前的回复\n\ncodex · GPT-6.2 Sol")

    def test_codex_ignores_narration_after_an_answer(self):
        h = engines(self)
        msg = ask(h, "/cdx 回合最后还有旁白")
        run = running(h, msg)
        h.http.add(run["session_id"], "assistant", "text", "这是答案", model="gpt-6.2-sol", ttft_ms=20)
        h.http.add(run["session_id"], "assistant", "text", "This is narration", narration=True)
        finish(h, msg, run)
        wait_until(lambda: h.sent(), what="Codex fallback")
        self.assertEqual(h.sent()[0]["text"], "这是答案\n\n> 🤖 AI 回复 · GPT-6.2 Sol")

    def test_agy_status_only_turn_uses_the_last_assistant_item(self):
        h = engines(self)
        msg = ask(h, "/agy 等回合结束")
        run = running(h, msg)
        h.http.finish_agy(run["session_id"], "I should think about the question.", "这是最后的答案")
        self.assertEqual(h.http.sessions[run["session_id"]]["items"][-2]["kind"], "thinking")
        state(h, msg, "done")
        wait_until(lambda: h.sent(), what="agy fallback")
        self.assertEqual(h.sent()[0]["text"], "这是最后的答案\n\n> 🤖 AI 回复 · Gemini 4 Neon XHigh")

    def test_agy_working_status_does_not_publish_a_thinking_item(self):
        h = engines(self)
        msg = ask(h, "/agy 等正式答案")
        run = running(h, msg)
        sid = run["session_id"]
        h.http.sessions[sid]["listed_state"] = "unread"
        h.http.add(sid, "assistant", "thinking", "I am still thinking.")
        wait_until(lambda: h.http.session_rows(), what="status read after thinking")
        time.sleep(2 * h.timing.agent_settle)
        self.assertEqual(run_of(h, msg)["state"], "running")
        self.assertEqual(h.sent(), [])
        h.http.add(sid, "assistant", "text", "这是正式答案")
        h.http.finish(sid)
        state(h, msg, "done")
        wait_until(lambda: h.sent(), what="agy fallback")
        self.assertIn("这是正式答案", h.sent()[0]["text"])

    def test_agy_thinking_alone_is_never_posted_as_an_answer(self):
        h = engines(self)
        msg = ask(h, "/agy 只有思考条目")
        run = running(h, msg)
        h.http.add(run["session_id"], "assistant", "thinking", "Private thinking summary.")
        h.http.finish(run["session_id"])
        self.assertFalse(state(h, msg, "done").get("fallback"))
        self.assertEqual(h.sent(), [])

    def test_agy_answer_arriving_between_the_transcript_and_status_reads_is_posted(self):
        h = engines(self)
        msg = ask(h, "/agy 等最后一段")
        run = running(h, msg)
        sid = run["session_id"]
        h.http.add(sid, "assistant", "text", "这是较早的一段话")
        wait_until(lambda: run_of(h, msg).get("answered"), what="earlier paragraph read")
        original = h.app.hub.session_row
        wrote_answer = False

        def finish_before_status(mid, session_id):
            nonlocal wrote_answer
            if session_id == sid and not wrote_answer:
                h.http.add(sid, "assistant", "text", "这是最后的答案")
                h.http.finish(sid)
                wrote_answer = True
            return original(mid, session_id)

        with patch.object(h.app.hub, "session_row", side_effect=finish_before_status):
            state(h, msg, "done")
            wait_until(lambda: h.sent(), what="agy fallback")
        self.assertEqual([s["text"] for s in h.sent()], ["这是最后的答案\n\n> 🤖 AI 回复 · Gemini 4 Neon XHigh"])


class EngineFailureTest(unittest.TestCase):
    def test_agy_notice_only_turn_fails_after_grace_and_releases_the_slot(self):
        h = engines(self)
        msg = ask(h, "/agy 模型报错")
        run = running(h, msg)
        sid = run["session_id"]
        notice = h.http.add(sid, "system", "notice", "  API Error: model unavailable\nPlease retry.  ")
        h.http.finish(sid)
        wait_until(lambda: run_of(h, msg)["last_seq"] == notice["seq"], what="system notice read")
        self.assertEqual(run_of(h, msg)["state"], "running")
        failed = state(h, msg, "failed")
        self.assertGreaterEqual(time.time() - failed["submitted"], 8 * h.timing.agent_settle)
        self.assertEqual(failed["error"], "这一轮结束了，但没有产生回复：API Error: model unavailable Please retry.")
        wait_until(lambda: h.sent(), what="failure notice")
        self.assertEqual(h.sent()[0]["text"], failed["error"] + "\n\n> 🤖 AI 回复 · Gemini 4 Neon XHigh")
        next_run = running(h, ask(h, "/agy 名额已释放", chat="chat_example_dm_b"))
        self.assertNotEqual(next_run["session_id"], sid)

    def test_cdx_turn_error_fails_before_the_grace_period(self):
        h = engines(self, timing=fast(agent_settle=0.3))
        original = h.app.hub.start_conversation

        def start_with_error(*args, **kwargs):
            session = original(*args, **kwargs)
            sid = session["session_id"]
            with h.http.lock:
                h.http.sessions[sid]["turn_error"] = "  Codex process exited  "
                h.http.finish(sid)
            return session

        with patch.object(h.app.hub, "start_conversation", side_effect=start_with_error):
            msg = ask(h, "/cdx 启动后报错")
            failed = state(h, msg, "failed")
        elapsed = time.time() - failed["submitted"]
        self.assertGreaterEqual(elapsed, h.timing.agent_settle)
        self.assertLess(elapsed, 8 * h.timing.agent_settle)
        self.assertEqual(failed["error"], "这一轮结束了，但没有产生回复：Codex process exited")

    def test_cdx_followup_ignores_the_previous_turn_error_on_a_lagging_row(self):
        h = engines(self, timing=fast(agent_settle=0.2))
        first = ask(h, "/cdx 第一条")
        run = running(h, first)
        sid = run["session_id"]
        error = "Codex process exited"
        h.http.add(sid, "assistant", "text", error, is_error=True)
        with h.http.lock:
            h.http.sessions[sid]["turn_error"] = error
        h.http.end_turn(sid)
        state(h, first, "done")
        wait_until(lambda: h.sent(), what="previous turn's answer")
        self.assertIn(error, h.sent()[0]["text"])

        original = h.app.hub.session_row
        submitted = threading.Event()
        reads = []

        def on_send():
            h.http.sessions[sid].pop("turn_error")
            submitted.set()

        def lagging_row(mid, session_id, **kw):
            row = original(mid, session_id, **kw)
            if session_id == sid and submitted.is_set():
                # Keep the previous row visible for two polls, still within the submission grace.
                if len(reads) < 2:
                    row = dict(row, status="done", state="unread", turn_error=error)
                reads.append(row["status"])
            return row

        h.http.send_hook[sid] = on_send
        with patch.object(h.app.hub, "session_row", side_effect=lagging_row):
            follow = ask(h, "/cdx 再试一次", root_id=first.id, placement="thread")
            wait_until(lambda: len(reads) >= 3 or run_of(h, follow)["state"] == "failed", what="row to catch up")
            current = run_of(h, follow)
            self.assertEqual(current["session_id"], sid)
            self.assertEqual(current["state"], "running", current.get("error"))
            self.assertEqual(reads[:3], ["done", "done", "working"])
            h.tool("agent_reply", request=current["id"], text="这是追问的答案")
            finish(h, follow, current)
        self.assertEqual([s["text"].splitlines()[0] for s in h.sent()], [error, "这是追问的答案"])

    def test_cdx_early_card_approval_restarts_confirmation_when_a_new_item_arrives(self):
        h = engines(self)
        msg = ask(h, "/cdx 需要批准的操作")
        run = running(h, msg)
        sid = run["session_id"]
        time.sleep(9 * h.timing.agent_settle)  # the card outlasts the submission grace
        original = h.app.hub.session_row
        reads = []
        outcome_seq = 0

        def lagging_row(mid, session_id, **kw):
            row = original(mid, session_id, **kw)
            if session_id == sid and outcome_seq and run_of(h, msg)["last_seq"] >= outcome_seq:
                if len(reads) < 2:
                    row = dict(row, status="done", state="unread")
                if not reads:
                    h.http.add(sid, "system", "notice", "Continuing after approval")
                reads.append(row["status"])
            return row

        with patch.object(h.app.hub, "session_row", side_effect=lagging_row):
            with h.http.lock:
                test_agent_approval.AnsweredAsTheTurnEndsTest.raced(h, run, outcome="approved")
                outcome_seq = h.http.sessions[sid]["items"][-1]["seq"]
            wait_until(lambda: len(reads) >= 3 or run_of(h, msg)["state"] == "failed", what="row to catch up")
            current = run_of(h, msg)
            self.assertEqual(current["state"], "running", current.get("error"))
            self.assertEqual(reads[:3], ["done", "done", "working"])
            finish(h, msg, run, answer="批准后做完了。")
        wait_until(lambda: h.sent(), what="answer after approval")
        self.assertEqual([s["text"] for s in h.sent()], ["批准后做完了。\n\n> 🤖 AI 回复 · GPT-6.2 Sol"])

    def test_working_turn_stays_running_even_after_grace_and_with_a_row_error(self):
        h = engines(self)
        msg = ask(h, "/agy 仍在运行")
        run = running(h, msg)
        sid = run["session_id"]
        with h.http.lock:
            h.http.sessions[sid]["turn_error"] = "Previous turn error"
        time.sleep(9 * h.timing.agent_settle)
        self.assertEqual(run_of(h, msg)["state"], "running")
        self.assertEqual(h.sent(), [])
        h.http.finish_agy(sid, "I can answer now.", "这是本轮答案")
        state(h, msg, "done")
        wait_until(lambda: h.sent(), what="agy fallback")
        self.assertEqual(h.sent()[0]["text"], "这是本轮答案\n\n> 🤖 AI 回复 · Gemini 4 Neon XHigh")


class EngineEndConfirmationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store_path = os.path.join(tmp.name, "openmate.db")
        self.hub = Mock()
        self.items = []
        self.hub.items.side_effect = lambda mid, sid, after_seq, **kw: {
            "items": [item for item in self.items if item["seq"] > after_seq]}
        self.hub.session_row.return_value = {"status": "done", "state": "unread"}
        self.hub.pending_interactions.return_value = []
        self.timing = fast(agent_settle=8, agent_timeout=600)
        clock = patch("openmate_core.agent.time", wraps=time)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.submitted = 1000
        self.clock.time.return_value = self.submitted
        self.posts = Mock(return_value="outbound-message")
        self.open_runner()

    def open_runner(self):
        self.store = Store(self.store_path)
        self.addCleanup(self.store.close)
        signed_in = threading.Event()
        signed_in.set()
        self.agent = AgentRunner(SimpleNamespace(config={"agent": True, "agent_reply_header": ""},
                                                 platform=SimpleNamespace(name="飞书"), backend=None,
                                                 hub=self.hub, store=self.store, timing=self.timing,
                                                 restored=signed_in, closing=threading.Event()))
        self.agent._post_once = self.posts

    def restart_at(self, elapsed_settles):
        self.store.close()
        self.clock.time.return_value = self.submitted + elapsed_settles * self.timing.agent_settle
        self.open_runner()

    def approval_items(self):
        self.items[:] = [
            {"seq": 1, "role": "user", "kind": "tool_result", "text": test_agent_approval.WAITING},
            {"seq": 2, "role": "assistant", "kind": "text", "text": "等待批准"},
            {"seq": 3, "role": "system", "kind": "turn_duration"},
        ]

    def approve(self):
        self.items.append({"seq": 4, "role": "user", "kind": "text",
                           "injected": {"kind": "system", "state": "approval_approved"}})

    def answer_after_approval(self):
        self.items += [
            {"seq": 5, "role": "assistant", "kind": "text", "text": "批准后做完了。"},
            {"seq": 6, "role": "system", "kind": "turn_duration"},
        ]

    def resume_held_card(self, engine="agent", *, approval_at=10, **fields):
        self.make_run(engine=engine, **fields)
        self.approval_items()
        self.hub.session_row.return_value["pending_interactions"] = 1
        self.assertTrue(self.poll(9)["card_hold"])

        self.approve()
        del self.hub.session_row.return_value["pending_interactions"]
        resumed = self.poll(approval_at)
        self.assertFalse(resumed["card_hold"])
        self.assertEqual(resumed["card_resumed"], self.submitted + approval_at * self.timing.agent_settle)

    def make_run(self, run_id="run", **fields):
        run = dict(id=run_id, request_id=run_id, chat_id="chat", thread_key="thread", machine_id=MID, session_id=SID,
                   engine="cdx", state="running", created=self.submitted, submitted=self.submitted, ours_seen=True,
                   replies=0, reply_inflight=0, last_seq=0)
        self.store.run_put(dict(run, **fields))

    def poll(self, elapsed_settles, run_id="run"):
        self.clock.time.return_value = self.submitted + elapsed_settles * self.timing.agent_settle
        self.agent._poll(self.store.run_get(run_id))
        return self.store.run_get(run_id)

    def assert_failed_with(self, run, reason):
        self.assertEqual(run["state"], "failed")
        self.assertEqual(run["error"], reason)
        self.assertEqual(self.posts.call_args.args[2], reason)

    def test_same_followup_error_is_reported_after_grace(self):
        raw = "  Codex process exited\nPlease retry. "
        self.make_run(continued="previous", prior_turn_error=self.agent._digest(raw), last_notice="Waiting to retry")
        self.hub.session_row.return_value["turn_error"] = raw
        for elapsed in (0, 1, 7, 8):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.posts.assert_not_called()
        self.assert_failed_with(self.poll(9), "这一轮结束了，但没有产生回复：Waiting to retry；Codex process exited Please retry.")

    def test_followup_quota_notice_precedes_stale_error(self):
        stale = "stream disconnected before completion"
        self.make_run(continued="previous", prior_turn_error=self.agent._digest(stale))
        self.hub.session_row.return_value["turn_error"] = stale
        self.items.append({"seq": 1, "role": "system", "kind": "notice", "text": "API Error: quota exhausted, resets 15:00"})
        for elapsed in (0, 1, 7, 8):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.assert_failed_with(self.poll(9), "这一轮结束了，但没有产生回复：API Error: quota exhausted, resets 15:00；" + stale)

    def test_followup_notice_containing_the_row_error_reports_it_once(self):
        error = "stream disconnected before completion"
        notice = "API Error: " + error + " (retry later)"
        self.make_run(continued="previous", prior_turn_error=self.agent._digest(error), last_notice=notice)
        self.hub.session_row.return_value["turn_error"] = error
        self.assertEqual(self.poll(8)["state"], "running")
        self.assert_failed_with(self.poll(9), "这一轮结束了，但没有产生回复：" + notice)

    def test_followup_row_error_containing_the_notice_reports_it_once(self):
        notice = "stream disconnected before completion"
        error = "API Error: " + notice + " (retry later)"
        self.make_run(continued="previous", prior_turn_error=self.agent._digest(error), last_notice=notice)
        self.hub.session_row.return_value["turn_error"] = error
        self.assertEqual(self.poll(8)["state"], "running")
        self.assert_failed_with(self.poll(9), "这一轮结束了，但没有产生回复：" + error)

    def test_long_followup_notice_leaves_room_for_the_start_of_the_row_error(self):
        error = "stream disconnected before completion: " + "details " * 30
        notice = "API Error: quota exhausted, resets 15:00. " + "details " * 30
        self.make_run(continued="previous", prior_turn_error=self.agent._digest(error))
        self.hub.session_row.return_value["turn_error"] = error
        self.items.append({"seq": 1, "role": "system", "kind": "notice", "text": notice})
        self.assertEqual(self.poll(8)["state"], "running")
        current = self.poll(9)
        prefix = "这一轮结束了，但没有产生回复："
        self.assertTrue(current["error"].startswith(prefix + "API Error: quota exhausted"))
        self.assertIn("；stream disconnected before completion", current["error"])
        self.assertLessEqual(len(current["error"]), len(prefix) + 200)
        self.assert_failed_with(current, current["error"])

    def test_new_followup_error_is_reported_before_grace(self):
        self.make_run(continued="previous", prior_turn_error=self.agent._digest("Previous error"), last_notice="Reconnecting")
        self.hub.session_row.return_value["turn_error"] = "Codex process exited"
        self.assertEqual(self.poll(0)["state"], "running")
        self.assert_failed_with(self.poll(1), "这一轮结束了，但没有产生回复：Codex process exited")

    def test_followup_without_a_baseline_waits_for_grace(self):
        self.make_run(engine="agy", continued="previous", prior_turn_error=None)
        self.hub.session_row.return_value["turn_error"] = "Model unavailable"
        for elapsed in (0, 1, 7, 8):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.posts.assert_not_called()
        self.assert_failed_with(self.poll(9), "这一轮结束了，但没有产生回复：Model unavailable")

    def test_unfinished_status_read_restarts_confirmation(self):
        self.make_run()
        done = self.hub.session_row.return_value
        self.hub.session_row.side_effect = [done, {"status": "working"}, done, done]
        for elapsed in (8, 9, 10):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.assert_failed_with(self.poll(11), "这一轮结束了，但没有产生回复。")

    def test_failed_status_read_restarts_confirmation(self):
        self.make_run()
        done = self.hub.session_row.return_value
        self.hub.session_row.side_effect = [done, HubError(503, "list unavailable"), done, done]
        for elapsed in (8, 9, 10):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.assert_failed_with(self.poll(11), "这一轮结束了，但没有产生回复。")

    def test_transcript_progress_restarts_confirmation(self):
        self.make_run()
        self.assertEqual(self.poll(8)["state"], "running")
        self.items.append({"seq": 1, "role": "system", "kind": "notice", "text": "Still cleaning up"})
        self.assertEqual(self.poll(9)["state"], "running")
        self.assert_failed_with(self.poll(10), "这一轮结束了，但没有产生回复：Still cleaning up")

    def test_early_card_approval_posts_the_answer_after_five_settles_of_row_lag(self):
        self.make_run(engine="agy")
        self.approval_items()
        self.approve()
        # The original turn is past its grace, and its row stays visible for five settles after approval.
        for elapsed in range(9, 14):
            current = self.poll(elapsed)
            self.assertEqual(current["state"], "running", current.get("error"))
        self.hub.session_row.return_value = {"status": "working"}
        self.assertEqual(self.poll(14)["state"], "running")
        self.posts.assert_not_called()

        self.answer_after_approval()
        self.hub.session_row.return_value = {"status": "done", "state": "unread"}
        self.assertEqual(self.poll(15)["state"], "done")
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[2], "批准后做完了。")

    def test_early_card_without_a_failure_signal_waits_for_grace_then_two_reads(self):
        self.make_run(last_notice="Notice from before approval")
        self.approval_items()
        self.approve()
        for elapsed in range(9, 18):
            with self.subTest(elapsed_since_approval=elapsed - 9):
                self.assertEqual(self.poll(elapsed)["state"], "running")
        self.posts.assert_not_called()
        self.assert_failed_with(self.poll(18), "这一轮结束了，但没有产生回复。")

    def test_early_card_grace_expires_when_the_clock_goes_back(self):
        self.make_run()
        self.approval_items()
        self.approve()
        self.assertEqual(self.poll(12)["state"], "running")
        # The outcome and the last status read are in the future after the clock is corrected.
        self.assertEqual(self.poll(9)["state"], "running")
        self.assert_failed_with(self.poll(10), "这一轮结束了，但没有产生回复。")

    def test_clock_rollback_restarts_end_confirmation_with_a_turn_error(self):
        self.make_run()
        self.approval_items()
        self.approve()
        self.hub.session_row.return_value["turn_error"] = "Codex process exited"
        self.assertEqual(self.poll(12)["state"], "running")
        # The error would confirm the end on this read if the pre-rollback read still counted.
        self.assertEqual(self.poll(9)["state"], "running")
        self.assert_failed_with(self.poll(10), "这一轮结束了，但没有产生回复：Codex process exited")

    def test_early_card_approval_survives_a_restart_while_the_row_lags(self):
        self.make_run()
        self.approval_items()
        self.approve()
        self.assertEqual(self.poll(9)["state"], "running")
        self.restart_at(10)  # one settle after the outcome
        for elapsed in (10, 11):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        # The old row stays visible until 2.6 settles after the outcome.
        self.hub.session_row.return_value = {"status": "working"}
        self.assertEqual(self.poll(11.6)["state"], "running")
        self.assertEqual(self.poll(12)["state"], "running")
        self.assertEqual(self.poll(14)["state"], "running")
        self.posts.assert_not_called()
        self.answer_after_approval()
        self.assertEqual(self.poll(15)["state"], "done")
        self.assertEqual(self.posts.call_args.args[2], "批准后做完了。")

    def test_failed_early_card_resume_still_fails_after_restart(self):
        self.make_run()
        self.approval_items()
        self.approve()
        self.hub.session_row.return_value["turn_error"] = "Codex process exited"
        self.assertEqual(self.poll(9)["state"], "running")
        self.restart_at(10)
        for elapsed in (10, 11):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.assert_failed_with(self.poll(12), "这一轮结束了，但没有产生回复：Codex process exited")

    def test_early_card_with_a_resumed_turn_notice_fails_on_the_short_grace(self):
        self.make_run()
        self.approval_items()
        self.approve()
        notice = "API Error: 529 overloaded"
        self.items.append({"seq": 5, "role": "system", "kind": "notice", "text": notice})
        for elapsed in (9, 10, 11):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.assert_failed_with(self.poll(12), "这一轮结束了，但没有产生回复：" + notice)

    def test_approved_held_card_fails_when_resumed_turn_ends_silently(self):
        self.make_run()
        self.approval_items()
        self.hub.session_row.return_value["pending_interactions"] = 1
        self.assertTrue(self.poll(9)["card_hold"])

        self.approve()
        self.hub.session_row.return_value = {"status": "done", "state": "unread", "turn_error": "Codex process exited"}
        self.assertEqual(self.poll(10)["state"], "running")
        self.restart_at(11)
        for elapsed in (11, 12):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.assert_failed_with(self.poll(13), "这一轮结束了，但没有产生回复：Codex process exited")
        self.assertEqual(self.store.runs_in_state(["running"]), [])

    def test_unbound_agent_held_card_checks_two_reads_after_restart(self):
        self.make_run(engine="agent")
        self.approval_items()
        self.items.pop(0)  # the pending card is visible in the row without a non-final tool result
        self.hub.session_row.return_value["pending_interactions"] = 1
        self.assertTrue(self.poll(9)["card_hold"])

        self.approve()
        self.hub.session_row.return_value = {"status": "done", "state": "unread", "turn_error": "Agent process exited"}
        self.assertEqual(self.poll(10)["state"], "running")
        self.restart_at(13)
        self.assertEqual(self.poll(13)["state"], "running")
        self.assert_failed_with(self.poll(14), "这一轮结束了，但没有产生回复：Agent process exited")

    def test_unbound_agent_held_card_posts_the_answer_after_five_settles_of_row_lag(self):
        self.resume_held_card()
        for elapsed in range(11, 15):
            self.poll(elapsed)
        self.hub.session_row.return_value = {"status": "working"}
        self.poll(15)
        self.answer_after_approval()
        self.hub.session_row.return_value = {"status": "done", "state": "unread"}
        current = self.poll(16)
        self.assertEqual(current["state"], "done", current.get("error"))
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[2], "批准后做完了。")

    def test_unbound_agent_second_early_card_posts_the_answer_after_two_stale_reads(self):
        self.resume_held_card()
        self.items += [
            {"seq": 5, "role": "assistant", "kind": "text", "text": "第一张批了，继续做"},
            {"seq": 6, "role": "user", "kind": "tool_result", "text": test_agent_approval.WAITING},
            {"seq": 7, "role": "assistant", "kind": "text", "text": "又要等批准"},
            {"seq": 8, "role": "system", "kind": "turn_duration"},
            {"seq": 9, "role": "user", "kind": "text", "injected": {"kind": "system", "state": "approval_approved"}},
        ]
        for elapsed in (30, 31):
            current = self.poll(elapsed)
            self.assertEqual(current["state"], "running", current.get("error"))
        self.hub.session_row.return_value = {"status": "working"}
        self.assertEqual(self.poll(32)["state"], "running")
        self.posts.assert_not_called()

        answer = "两张卡都批了，做完了。"
        self.items += [
            {"seq": 10, "role": "assistant", "kind": "text", "text": answer},
            {"seq": 11, "role": "system", "kind": "turn_duration"},
        ]
        self.hub.session_row.return_value = {"status": "done", "state": "unread"}
        self.assertEqual(self.poll(37)["state"], "done")
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[2], answer)

    def test_unbound_agent_held_card_accepts_a_late_tool_reply(self):
        self.resume_held_card()
        for elapsed in range(11, 15):
            self.poll(elapsed)
        self.hub.session_row.return_value = {"status": "working"}
        self.poll(15)
        self.poll(16)
        answer = "批准后做完了（工具）。"
        with patch.object(self.agent, "_send", return_value={"message_ref": "outbound-message"}) as send:
            self.assertIn("已回复到飞书", self.agent.reply_tool("run", answer))
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], answer)
        self.items.append({"seq": 5, "role": "system", "kind": "turn_duration"})
        self.hub.session_row.return_value = {"status": "done", "state": "unread"}
        current = self.poll(17)
        self.assertEqual((current["state"], current["replies"]), ("done", 1))
        self.posts.assert_not_called()

    def test_held_card_without_a_failure_signal_waits_for_grace_then_two_reads(self):
        self.resume_held_card(engine="cdx", last_notice="Notice from before approval")
        for elapsed in range(11, 19):
            with self.subTest(elapsed_since_approval=elapsed - 10):
                self.assertEqual(self.poll(elapsed)["state"], "running")
        self.posts.assert_not_called()
        self.assert_failed_with(self.poll(19), "这一轮结束了，但没有产生回复。")

    def test_resumed_card_grace_expires_when_the_clock_goes_back(self):
        self.resume_held_card()
        # Both reads are before the stored resume time, but the original request's grace has elapsed.
        self.assertEqual(self.poll(8)["state"], "running")
        self.assert_failed_with(self.poll(9), "这一轮结束了，但没有产生回复。")

    def test_overall_timeout_starts_at_the_first_poll_after_rollback(self):
        self.agent.app.platform.agent_session_bindings = True
        self.hub.session_row.return_value = {"status": "working"}
        window = self.timing.agent_timeout / self.timing.agent_settle
        rollback_at = window + 1
        future = self.submitted + (rollback_at + 8) * self.timing.agent_settle
        for field, fields in (
            ("card_resumed", {"card_resumed": future}),
            ("reconciled_at", {"reconciled_at": future}),
            ("submitted", {"submitted": future, "binding": {"id": "binding"}}),
            ("created", {"created": future, "card_resumed": self.submitted}),
        ):
            with self.subTest(field=field):
                self.make_run(run_id=field, **fields)
                self.assertEqual(self.poll(rollback_at, field)["state"], "running")
                self.assertEqual(self.poll(rollback_at + window, field)["state"], "running")
                self.assertEqual(self.poll(rollback_at + window + 1, field)["state"], "timeout")

    def test_overall_timeout_uses_submitted_only_for_bound_runs(self):
        self.agent.app.platform.agent_session_bindings = True
        self.hub.session_row.return_value = {"status": "working"}
        window = self.timing.agent_timeout / self.timing.agent_settle
        submitted = self.submitted + 2 * self.timing.agent_settle
        self.make_run("unbound", submitted=submitted)
        self.make_run("bound", submitted=submitted, binding={"id": "binding"})

        self.assertEqual(self.poll(window + 1, "unbound")["state"], "timeout")
        self.assertEqual(self.poll(window + 1, "bound")["state"], "running")
        self.assertEqual(self.poll(window + 3, "bound")["state"], "timeout")

    def test_long_card_hold_can_answer_after_clock_rollback(self):
        self.hub.session_row.return_value = {"status": "working"}
        self.resume_held_card(approval_at=100)  # Longer than the 75-settle overall limit.
        for elapsed in (99.5, 100.5, 101, 120):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.posts.assert_not_called()

        self.answer_after_approval()
        self.hub.session_row.return_value = {"status": "done", "state": "unread"}
        self.assertEqual(self.poll(121)["state"], "done")
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[2], "批准后做完了。")

    def test_short_card_hold_gets_a_full_timeout_window_after_clock_rollback(self):
        self.hub.session_row.return_value = {"status": "working"}
        self.resume_held_card(approval_at=50)
        rollback_at = 49.5
        deadline = rollback_at + self.timing.agent_timeout / self.timing.agent_settle
        for elapsed in (rollback_at, 50.5, 76, deadline):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.posts.assert_not_called()
        self.assertEqual(self.poll(deadline + 1 / self.timing.agent_settle)["state"], "timeout")

    def test_overall_timeout_starts_once_when_all_timestamps_are_in_the_future(self):
        self.hub.session_row.return_value = {"status": "working"}
        deadline = self.timing.agent_timeout / self.timing.agent_settle
        future = self.submitted + 8 * self.timing.agent_settle
        self.make_run(created=future, card_resumed=future)
        self.assertEqual(self.poll(0)["state"], "running")
        self.restart_at(4)
        # The saved start still applies after the restart and after the clock catches up.
        self.assertEqual(self.poll(deadline)["state"], "running")
        self.assertEqual(self.poll(deadline + 1)["state"], "timeout")

    def test_overall_timeout_keeps_the_second_rollback_start_across_restart(self):
        self.hub.session_row.return_value = {"status": "working"}
        future = self.submitted + 20 * self.timing.agent_settle
        self.make_run(created=future)
        self.assertEqual(self.poll(10)["state"], "running")
        self.assertEqual(self.poll(8)["state"], "running")
        self.restart_at(21)

        deadline = 8 + self.timing.agent_timeout / self.timing.agent_settle
        self.assertEqual(self.poll(deadline)["state"], "running")
        self.assertEqual(self.poll(deadline + 1)["state"], "timeout")

    def test_a_new_card_resume_restarts_the_overall_timeout_after_rollback(self):
        self.resume_held_card(created=self.submitted + 20 * self.timing.agent_settle)
        self.hub.session_row.return_value = {"status": "working"}
        deadline = 10 + self.timing.agent_timeout / self.timing.agent_settle
        self.assertEqual(self.poll(deadline)["state"], "running")
        self.assertEqual(self.poll(deadline + 1)["state"], "timeout")

    def test_held_card_with_a_resumed_turn_notice_fails_on_the_short_grace(self):
        self.resume_held_card()
        notice = "API Error: 529 overloaded"
        self.items.append({"seq": 5, "role": "system", "kind": "notice", "text": notice})
        for elapsed in (11, 12):
            self.assertEqual(self.poll(elapsed)["state"], "running")
        self.assert_failed_with(self.poll(13), "这一轮结束了，但没有产生回复：" + notice)

    def test_pending_card_still_waits_and_the_approved_turn_can_answer_after_restart(self):
        self.make_run()
        self.approval_items()
        self.hub.session_row.return_value.update(pending_interactions=1, turn_error="The earlier turn ended")
        self.assertTrue(self.poll(9)["card_hold"])
        for elapsed in (10, 11, 15):
            waiting = self.poll(elapsed)
            self.assertEqual(waiting["state"], "running")
            self.assertTrue(waiting["card_hold"])
        self.posts.assert_not_called()

        self.approve()
        self.hub.session_row.return_value = {"status": "working"}
        resumed = self.poll(16)
        self.assertFalse(resumed.get("card_hold"))
        self.assertTrue(resumed.get("card_resumed"))
        self.restart_at(17)
        self.assertEqual(self.poll(17)["state"], "running")
        self.posts.assert_not_called()
        self.answer_after_approval()
        self.hub.session_row.return_value = {"status": "done", "state": "unread"}
        self.assertEqual(self.poll(18)["state"], "done")
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[2], "批准后做完了。")


class EngineSettingsTest(unittest.TestCase):
    def test_manifests_share_opt_in_defaults_and_caps(self):
        for platform in ("feishu", "wechat"):
            with self.subTest(platform=platform):
                props = manifest("openmate-" + platform)["configuration"]["properties"]
                for name, limits in (("cdx", (6, 30, 2)), ("agy", (5, 20, 1))):
                    prefix = "agent_" + name
                    self.assertIs(props[prefix]["default"], False)
                    self.assertEqual([props[prefix + "_" + key + "_most"]["default"]
                                      for key in ("hourly", "daily", "running")], list(limits))
                self.assertNotIn("agent_model", props)
                self.assertNotIn("agent_effort", props)

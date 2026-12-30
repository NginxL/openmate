"""The Feishu package: its manifest against what the program does, and backend selection."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import re
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(os.path.dirname(EXT_DIR))
for p in (os.path.join(ROOT, "core"), EXT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import openmate_feishu  # noqa: E402
from openmate_core.app import ConnectorApp, config_defaults, packaged_manifest  # noqa: E402
from openmate_core.backend import BackendError  # noqa: E402
from openmate_core.fixture import FixtureBackend  # noqa: E402

with open(os.path.join(EXT_DIR, "persona-extension.json"), encoding="utf-8") as f:
    MANIFEST = json.load(f)
CONN = MANIFEST["contributes"]["connectors"][0]


# The icons a nav_page may name: Persona's NavIcon set (sdk/go/wire/wire_gen.go). Since nwverse/persona#16296 the web
# draws every one of them in the sidebar; a name outside the set is refused by the hub.
NAV_ICONS = set("""plugin chart gauge list bell doc calendar money extension person chat mail link folder star check warning
clock tag search settings branch commit code pull_request merge file home sofa light power fan thermometer droplet lock
unlock door window camera video play pause stop speaker music tv plug battery bolt sun moon cloud rain snow wind leaf car
location robot wifi shield trend_up trend_down wallet bank heart plus minus trash edit refresh share info""".split())


class ManifestTest(unittest.TestCase):
    def test_identity(self):
        self.assertEqual(MANIFEST["id"], "openmate-feishu")
        self.assertEqual(MANIFEST["name"], "飞书（OpenMate）")
        self.assertEqual(MANIFEST["publisher"], "NginxL")
        self.assertEqual(MANIFEST["homepage"], "https://github.com/NginxL/openmate")
        self.assertEqual(MANIFEST["engines"], {"persona": ">=202611220000", "extension_protocol": 1})  # usage (#12434)
        self.assertEqual(MANIFEST["activation_events"], ["on_startup"])
        self.assertTrue(re.match(r"^\d+\.\d+\.\d+$", MANIFEST["version"]))
        self.assertTrue(os.access(os.path.join(EXT_DIR, MANIFEST["runtime"]["command"]), os.X_OK))
        self.assertTrue(os.path.isfile(os.path.join(EXT_DIR, MANIFEST["icon"])))
        self.assertTrue(os.path.isfile(os.path.join(EXT_DIR, MANIFEST["contributes"]["assistant"][0]["instructions"])))

    def test_connector(self):
        self.assertEqual(CONN["id"], openmate_feishu.CONNECTOR_ID)
        self.assertEqual(CONN["capabilities"], ["status", "tools", "actions", "events", "inbox", "settle", "snapshot", "archive",
                                                 "history", "history_anchors", "history_local_anchors", "login", "threads",
                                                 "outbound_send", "items"])
        self.assertEqual(CONN["kinds"], ["dm", "mention", "group", "mail", "bot"])
        self.assertEqual(sorted(CONN["kind_descriptions"]), sorted(CONN["kinds"]))
        descs = list(CONN["kind_descriptions"].values())
        self.assertEqual(len(set(descs)), len(descs))
        for d in descs:
            self.assertTrue(d.startswith("类型："))
        self.assertEqual(CONN["poll_seconds"], 60)
        self.assertEqual(CONN["confirm_always"], ["matefeishu_*"])
        self.assertIs(CONN["sends_as_user"], True)  # /agent replies go out unconfirmed and are put in the ledger
        self.assertNotIn("matefeishu_send", CONN["agent_tools"])
        self.assertNotIn("matefeishu_send_dm", CONN["agent_tools"])
        self.assertIn("matefeishu_meetings", CONN["agent_tools"])

    def test_permissions(self):
        perms = MANIFEST["permissions"]
        self.assertEqual(sorted(perms["hub"]), ["agents.control", "agents.read", "assistant.ask",
                                                "extensions.call:openmate-wechat", "inbox.read", "kb.read", "machines.read",
                                                "notify", "style.read", "todos.read"])
        # machines.read: /agent's placement by load; style.read: the tone card a reply is written with (read-only)
        self.assertEqual(perms["network"], ["feishu.cn", "*.feishu.cn", "larksuite.com", "*.larksuite.com",
                                            "larkoffice.com", "*.larkoffice.com", "config:starkmesh_url:http",
                                            "config:hub_url:http"])
        props = MANIFEST["configuration"]["properties"]
        for entry in perms["network"]:
            if entry.startswith("config:"):
                field = entry.split(":")[1]
                self.assertEqual(props[field].get("format"), "uri", entry)
                self.assertNotIn("default", props[field], "the hub drops an extension whose network address has a default")
        self.assertNotIn("host_integrations", MANIFEST, "withdrawn by Persona: the market drops an extension that has it")
        # the sidebar's usage bars (StarkMesh's pool): the hub asks a usage contribution only with launcher_keys; the
        # answer never uses a launcher's key (StarkMeshPage.usage), and the hub has the usage point from 2026-11-21
        self.assertEqual(MANIFEST["contributes"]["usage"], [{"id": "starkmesh", "name": "StarkMesh"}])
        self.assertIs(perms["launcher_keys"], True)
        self.assertEqual(set(perms), {"hub", "network", "launcher_keys"}, "no other permission")

    def test_configuration(self):
        props = MANIFEST["configuration"]["properties"]
        engines = ["agent_" + engine + suffix for engine in ("cdx", "agy")
                   for suffix in ("", "_prefix", "_launcher", "_model", "_effort", "_machine",
                                  "_hourly_most", "_daily_most", "_running_most")]
        self.assertEqual(list(props), ["larkx_python", "larkx_commit", "region", "http_proxy", "agent", "agent_prefix",
                                       "agent_prefix_aliases", "agent_self_mention",
                                       "agent_machine", "agent_balance", "agent_launcher", "agent_models", *engines,
                                       "agent_forward", "agent_trusted_senders", "agent_trusted_chats", "agent_routes",
                                       "agent_chat_filters", "agent_routes_command", "agent_reply_in_thread", "agent_quoted_reply_target", "channel_chat",
                                       "agent_reply_header", "agent_mark_position",
                                       "agent_mark_effort",
                                       "agent_ack_reaction",
                                       "agent_done_reaction", "agent_fail_reaction",
                                       "auto_reply", "auto_reply_docs", "auto_reply_daily_most", "auto_reply_hourly_most",
                                       "auto_reply_header", "auto_reply_at_asker", "auto_reply_full",
                                       "auto_reply_in_thread", "agent_reply_suffix",
                                       "message_retention_days", "history_chats", "triage_rules", "inbox_triage_chats", "inbox_private_dms",
                                       "inbox_reply_text_ats", "inbox_read_reply", "inbox_exclude_chats",
                                       "inbox_exclude_direct_chats", "inbox_bot_kind", "sender_kinds",
                                       "lark_cli", "lark_cli_profile", "meetings", "meetings_kb", "meeting_transcript",
                                       "meetings_days", "approvals", "mail", "mail_inbox", "mail_kb", "mail_send",
                                       "starkmesh_url", "starkmesh_alerts", "starkmesh_alert_left",
                                       "needs_hours", "bookmarks", "messaging_pinned_only",
                                       "hub_url", "hub_account", "hub_write_mode",
                                       "hub_settle_remote_read", "hub_settle_own_reply",
                                       "hub_settle_done_mark", "hub_settle_own_reaction"])
        self.assertEqual([(s["name"], s.get("hint")) for s in MANIFEST["secrets"]],
                         [("starkmesh_key", "last4"), ("hub_read_token", "last4"), ("hub_write_token", "last4")])
        self.assertEqual(props["hub_write_mode"]["default"], "read_only")
        self.assertEqual([c["const"] for c in props["hub_write_mode"]["oneOf"]],
                         ["read_only", "confirm_only", "controlled_auto"])
        for k in ("hub_settle_remote_read", "hub_settle_own_reply", "hub_settle_done_mark", "hub_settle_own_reaction"):
            self.assertEqual(props[k]["type"], "boolean")
            self.assertIs(props[k]["default"], False)
        self.assertIn("config:starkmesh_url:http", MANIFEST["permissions"]["network"])
        self.assertIn("config:hub_url:http", MANIFEST["permissions"]["network"])
        self.assertNotIn("default", props["larkx_python"])
        self.assertEqual(config_defaults(MANIFEST).get("lark_cli_profile", ""), "", "lark-cli's default unless named")

        d = config_defaults(MANIFEST)
        self.assertEqual(props["starkmesh_url"]["format"], "uri")
        self.assertNotIn("starkmesh_url", d, "an address a network permission names is the user's to write: no default")
        self.assertEqual(props["starkmesh_alerts"]["type"], "boolean")
        self.assertIs(d["starkmesh_alerts"], False)
        line = props["starkmesh_alert_left"]
        self.assertEqual((line["type"], line["minimum"], line["maximum"], d["starkmesh_alert_left"]), ("integer", 5, 50, 10))
        self.assertEqual((d["auto_reply"], d["auto_reply_daily_most"], d["auto_reply_header"], d["auto_reply_at_asker"]),
                         (True, 20, "> 🤖 AI 代答 · {model} · {effort}", True))
        self.assertIs(d["messaging_pinned_only"], False, "Persona's Messages list as it is unless turned on")
        self.assertEqual(props["auto_reply_full"]["type"], "boolean")
        self.assertIs(d["auto_reply_full"], True)
        self.assertIs(openmate_feishu.platform().auto_reply_full, True)
        self.assertEqual(props["auto_reply_in_thread"]["type"], "boolean")
        self.assertIs(d["auto_reply_in_thread"], False, "group 代答 placed as before unless turned on")
        self.assertEqual(d["larkx_commit"], "97ad48e69e34bd8c78ee30f795b7c3759dd81659")
        self.assertTrue(re.match(props["larkx_commit"]["pattern"], d["larkx_commit"]))
        self.assertEqual([c["const"] for c in props["region"]["oneOf"]], ["feishu", "lark"])
        self.assertIs(d["agent"], False)
        self.assertIs(d["agent_forward"], True, "a follow-up goes to the task's Agent unless switched off")
        self.assertEqual(props["agent_machine"]["format"], "machine")
        self.assertEqual(props["agent_launcher"]["format"], "launcher")
        self.assertEqual((d["agent_reply_header"], d["agent_ack_reaction"], d["agent_reply_suffix"]),
                         ("> 🤖 AI 回复 · {model} · {effort}", "THINKING", ""))
        self.assertIs(d["agent_mark_effort"], False, "the mark names the model alone")
        self.assertEqual((props["history_chats"]["minimum"], props["history_chats"]["maximum"], d["history_chats"]), (0, 50, 20))
        self.assertLessEqual(props["triage_rules"]["maxLength"], 4000)
        self.assertEqual((d["inbox_triage_chats"], d["inbox_private_dms"]), ([], []), "off unless the user lists some")
        # the 2026-12-08 alignment: every new one off, or as before, unless the user sets it
        self.assertEqual((d["agent_prefix"], d["agent_prefix_aliases"], d["agent_models"]), ("/agent", [], []))
        self.assertEqual(d["agent_quoted_reply_target"], "request")
        self.assertEqual([c["const"] for c in props["agent_quoted_reply_target"]["oneOf"]], ["request", "quoted"])
        for key in ("inbox_reply_text_ats", "inbox_read_reply", "sender_kinds"):
            self.assertIs(d[key], False, key)
        pattern = re.compile(props["agent_prefix"]["pattern"])
        for ok in ("/agent", "助手", "/a", "ai:"):
            self.assertTrue(pattern.fullmatch(ok), ok)
        for bad in ("/", "a", "@me", "有 空格", "x" * 33):
            self.assertFalse(pattern.fullmatch(bad), bad)
        self.assertIn("http://", props["http_proxy"]["description"])
        self.assertNotIn("socks5://", props["http_proxy"]["description"])
        self.assertEqual(MANIFEST["configuration"]["type"], "object")


    def test_pages_and_cards(self):
        ui = {u["id"]: u for u in MANIFEST["contributes"]["ui"]}
        self.assertEqual({k: (u["placement"], u.get("icon"), u.get("opens")) for k, u in ui.items()}, {
            "openmate-today": ("nav_page", "sun", None), "today-card": ("overview_card", None, "openmate-today"),
            "openmate-agents": ("nav_page", "robot", None), "agents-card": ("overview_card", None, "openmate-agents"),
            "chats": ("nav_page", "chat", None), "calendar": ("nav_page", "calendar", None),
            "starkmesh": ("nav_page", "wallet", None), "starkmesh-card": ("overview_card", None, "starkmesh")})
        # Each page keeps its own shape in the sidebar's monochrome icons: no two of our pages share an icon, and each is
        # a NavIcon name (the hub refuses any other).
        nav = [u["icon"] for u in ui.values() if u["placement"] == "nav_page"]
        self.assertTrue(set(nav) <= NAV_ICONS, set(nav) - NAV_ICONS)
        # names the web draws as one picture (web/src/views/extensions/icon-map.ts ROW_ICON): plugin is extension's old
        # name, and file and doc are both the "read" glyph
        drawn = [{"plugin": "extension", "file": "doc"}.get(i, i) for i in nav]
        self.assertEqual(len(drawn), len(set(drawn)), nav)
        self.assertFalse(set(drawn) & {"list", "extension"}, "the plain list and extension icons look like every other extension's page")
        self.assertEqual(ui["starkmesh"]["title"], "中转站")
        self.assertTrue(all(1 <= len(u["title"]) <= 40 for u in ui.values()))
        # every contribution is drawn by the program (a missing one is an error on the Overview)
        from openmate_core.ui import UI

        app = types.SimpleNamespace(config={}, tz=None, hub=None, secrets={}, store=None, closing=None)
        drawn = UI(app, openmate_feishu.platform().ui_pages).pages
        self.assertEqual(sorted(k for k in ui if k not in drawn), [])
    def test_packaged_manifest_drops_source_only_fields(self):
        m = packaged_manifest(MANIFEST)
        self.assertNotIn("tags", m)
        self.assertNotIn("icon", m)
        self.assertEqual(m["contributes"], MANIFEST["contributes"])


class BackendSelectionTest(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("OPENMATE_BACKEND")
        self.addCleanup(self._restore)

    def _restore(self):
        if self.old is None:
            os.environ.pop("OPENMATE_BACKEND", None)
        else:
            os.environ["OPENMATE_BACKEND"] = self.old

    def test_fixture(self):
        os.environ["OPENMATE_BACKEND"] = "fixture"
        self.assertIsInstance(openmate_feishu.make_backend({}, "/tmp"), FixtureBackend)

    def test_larkagentx_is_the_default(self):
        os.environ.pop("OPENMATE_BACKEND", None)
        with self.assertRaises(BackendError) as e:
            openmate_feishu.make_backend({}, "/tmp")
        self.assertEqual(e.exception.kind, "config")
        self.assertIn("larkx_python", e.exception.message)
        if "larkx" in sys.modules:
            return  # another test module put a stand-in in place
        with self.assertRaises(BackendError) as e:
            openmate_feishu.make_backend({"larkx_python": sys.executable}, "/tmp")
        self.assertEqual(e.exception.kind, "config")
        self.assertIn("没有装 LarkAgentX", e.exception.message)  # this interpreter has no LarkAgentX

    def test_unknown(self):
        os.environ["OPENMATE_BACKEND"] = "nope"
        with self.assertRaises(BackendError):
            openmate_feishu.make_backend({}, "/tmp")

    def test_platform(self):
        p = openmate_feishu.platform()
        self.assertEqual((p.extension_id, p.connector_id, p.name, p.handle_kind, p.agent_purpose),
                         ("openmate-feishu", "matefeishu", "飞书", "lark", "lark.agent"))
        app = ConnectorApp(p, env={})
        self.assertEqual(app.manifest["id"], "openmate-feishu")


if __name__ == "__main__":
    unittest.main()

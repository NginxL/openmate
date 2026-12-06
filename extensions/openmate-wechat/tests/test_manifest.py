"""The WeChat extension's manifest: its sidebar page keeps an icon of its own."""
import json
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(os.path.dirname(HERE), "persona-extension.json"), encoding="utf-8") as f:
    MANIFEST = json.load(f)


class ManifestTest(unittest.TestCase):
    def test_full_automatic_replies_are_off_by_default(self):
        setting = MANIFEST["configuration"]["properties"]["auto_reply_full"]
        self.assertEqual(setting["type"], "boolean")
        self.assertIs(setting["default"], False)

    def test_the_pinned_program_is_the_version_of_its_source(self):
        """install.py fetches the matewechat-native this repository's source is: a new operation in the program is
        never shipped with the old program pinned."""
        import re
        import sys

        root = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
        for p in (os.path.join(root, "core"), os.path.dirname(HERE)):
            if p not in sys.path:
                sys.path.insert(0, p)
        from openmate_wechat import install

        with open(os.path.join(root, "native", "matewechat-native", "Cargo.toml"), encoding="utf-8") as f:
            source = re.search(r'(?m)^version = "([^"]+)"$', f.read()).group(1)
        self.assertEqual(install.VERSION, source)
        for asset in install.ASSETS.values():
            self.assertTrue(asset["name"].startswith("matewechat-native-%s-" % source), asset["name"])
            self.assertRegex(asset["sha256"], "^[0-9a-f]{64}$")

    def test_sidebar_page_icon(self):
        nav = {u["id"]: u["icon"] for u in MANIFEST["contributes"]["ui"] if u["placement"] == "nav_page"}
        # person: a NavIcon name (sdk/go/wire/wire_gen.go) that none of the Feishu extension's pages uses; the plain
        # list and extension icons look like every other extension's page in the monochrome sidebar
        self.assertEqual(nav, {"wechat-chats": "person"})
        self.assertNotIn(nav["wechat-chats"], {"list", "extension", "plugin"})


if __name__ == "__main__":
    unittest.main()

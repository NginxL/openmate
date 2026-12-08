"""Offline tests for the LarkAgentX import optimizations without protobuf."""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass
import ast
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
EXT = HERE.parent
sys.path[:0] = [str(EXT), str(EXT.parents[1] / "core")]

from openmate_core.backend import BackendError
from openmate_feishu import larkagentx, larkproto


class PrunerProcessTest(unittest.TestCase):
    def test_build_runs_pruner_with_isolated_python_and_bounded_io(self):
        def write_subset(argv, **kwargs):
            Path(argv[-1]).write_bytes(b"valid subset")

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source = directory / "lark_all_pb2.py"
            cmd_map = directory / "cmd_map.json"
            manifest = '[["messages.Keep"],[]]'
            path = directory / "lark_all-key.pb"
            with patch.object(subprocess, "run", side_effect=write_subset) as run:
                larkproto._build(source, cmd_map, manifest, path)

            output = Path(run.call_args.args[0][-1])
            pruner = Path(larkproto.__file__).with_name("larkprune.py")
            run.assert_called_once_with(
                [sys.executable, "-I", "-B", str(pruner), str(source), str(cmd_map), manifest, str(output)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=True, timeout=30,
            )
            self.assertEqual(output.parent.parent, directory)
            self.assertTrue(output.parent.name.startswith(".lark_all-"))
            self.assertEqual(output.name, path.name)
            self.assertEqual(path.read_bytes(), b"valid subset")
            self.assertFalse(output.parent.exists())


class IsolatedLarkx(unittest.TestCase):
    def setUp(self):
        self.enter(patch.dict(sys.modules))
        for name in tuple(sys.modules):
            if name == "larkx" or name.startswith("larkx."):
                del sys.modules[name]
        self.enter(patch.object(larkproto, "_shadow", None))
        temp = self.enter(tempfile.TemporaryDirectory())
        self.directory = Path(temp)
        self.enter(patch.object(sys, "path", [temp, *sys.path]))

    def enter(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value


class ProtoTest(IsolatedLarkx):
    NAME = "larkx.proto.lark_all_pb2"

    def setUp(self):
        super().setUp()
        package = self.directory / "larkx"
        self.proto_dir = package / "proto"
        self.proto_dir.mkdir(parents=True)
        (package / "__init__.py").touch()
        (self.proto_dir / "__init__.py").touch()
        self.proto = importlib.import_module("larkx.proto")
        self.source = self.proto_dir / "lark_all_pb2.py"
        self.source.write_text("from types import SimpleNamespace\n"
                               "DESCRIPTOR = object()\n"
                               "messages = SimpleNamespace(Keep=object(), Extra=object())\n", encoding="utf-8")
        self.cmd = self.proto_dir / "cmd_map.json"
        command_map = {name: {"resp": name + "Response"} for name in larkproto.API_REQUESTS}
        self.cmd.write_text(json.dumps({"by_req": command_map}), encoding="utf-8")
        self.data = self.directory / "data"
        self.cache = self.data / "cache"
        self.kept = object()
        self.build = self.enter(patch.object(larkproto, "_build", side_effect=self.build_subset))
        self.classes = self.enter(patch.object(larkproto, "_classes", side_effect=self.subset_classes))

    def build_subset(self, source, cmd_map, manifest, path):
        self.assertEqual((source, cmd_map), (self.source, self.cmd))
        self.assertEqual(json.loads(manifest), [list(larkproto.DIRECT_TYPES), list(larkproto.API_REQUESTS)])
        path.write_bytes(b"valid subset")

    def subset_classes(self, blob, roots):
        self.assertEqual(roots, (*larkproto.DIRECT_TYPES, *larkproto.API_REQUESTS,
                                 *(name + "Response" for name in larkproto.API_REQUESTS)))
        if blob != b"valid subset":
            raise KeyError("root missing")
        descriptor = types.SimpleNamespace(nested_types_by_name={"Keep": None}, enum_types_by_name={})
        return {"messages": types.SimpleNamespace(DESCRIPTOR=descriptor, Keep=self.kept)}

    def clear_subset(self):
        sys.modules.pop(self.NAME, None)
        del self.proto.lark_all_pb2

    def cache_file(self):
        return next(self.cache.glob("lark_all-*.pb"))

    def test_cache_reuses_same_key_and_discards_old_keys(self):
        larkproto.install(self.data)
        original = self.cache_file()
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        self.clear_subset()
        larkproto.install(self.data)
        self.assertEqual(self.build.call_count, 1)
        self.assertEqual(self.cache_file(), original)

        def changed_key(previous, build_count):
            self.clear_subset()
            larkproto.install(self.data)
            self.assertEqual(self.build.call_count, build_count)
            self.assertFalse(previous.exists())
            return self.cache_file()

        self.source.write_bytes(self.source.read_bytes() + b"\n")
        source_changed = changed_key(original, 2)
        self.cmd.write_bytes(self.cmd.read_bytes() + b"\n")
        cmd_changed = changed_key(source_changed, 3)
        with patch.object(larkproto, "DIRECT_TYPES", (*larkproto.DIRECT_TYPES, "messages.Extra")):
            changed_key(cmd_changed, 4)

    def test_pruner_source_and_version_each_invalidate_and_remove_old_cache(self):
        pruner = self.directory / "larkprune.py"
        pruner.write_bytes(b"# original pruner\n")
        with patch.object(larkproto, "_PRUNER", pruner):
            larkproto.install(self.data)
            original = self.cache_file()
            self.clear_subset()

            pruner.write_bytes(b"# revised pruner\n")
            larkproto.install(self.data)
            source_changed = self.cache_file()
            self.assertEqual(self.build.call_count, 2)
            self.assertNotEqual(source_changed, original)
            self.assertFalse(original.exists())
            self.clear_subset()

            with patch.object(larkproto, "PRUNER_VERSION", larkproto.PRUNER_VERSION + b"-test"):
                larkproto.install(self.data)
            self.assertEqual(self.build.call_count, 3)
            self.assertNotEqual(self.cache_file(), source_changed)
            self.assertFalse(source_changed.exists())

    def test_install_cleans_interrupted_build_files_and_directories_on_cache_hit(self):
        larkproto.install(self.data)
        current = self.cache_file()
        self.clear_subset()

        leftover_file = self.cache / ".lark_all-orphan-file"
        leftover_file.touch()
        leftover_dir = self.cache / ".lark_all-orphan-dir"
        leftover_dir.mkdir()
        (leftover_dir / ".lark_all-partial").touch()
        unrelated_file = self.cache / "lark_all-keep.tmp"
        unrelated_file.write_bytes(b"unrelated")
        unrelated_dir = self.cache / ".lark_all_other"
        unrelated_dir.mkdir()
        link = self.cache / ".lark_all-link"
        link.symlink_to(unrelated_dir, target_is_directory=True)

        larkproto.install(self.data)

        self.assertEqual(self.build.call_count, 1)
        self.assertTrue(larkproto.status()["installed"])
        self.assertCountEqual(self.cache.iterdir(), [current, unrelated_file, unrelated_dir, link])
        self.assertEqual(unrelated_file.read_bytes(), b"unrelated")

    def test_corrupt_cache_is_rebuilt(self):
        larkproto.install(self.data)
        path = self.cache_file()
        self.clear_subset()
        path.write_bytes(b"damaged")
        larkproto.install(self.data)
        self.assertEqual(self.build.call_count, 2)
        self.assertEqual(path.read_bytes(), b"valid subset")
        self.assertTrue(larkproto.status()["installed"])

    def test_invalid_rebuild_leaves_full_module_available(self):
        self.classes.side_effect = KeyError("root missing")
        with self.assertLogs("openmate.larkx", "WARNING"):
            larkproto.install(self.data)
        self.assertEqual(self.build.call_count, 2)
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertNotIn(self.NAME, sys.modules)
        self.assertNotIn("lark_all_pb2", vars(self.proto))
        self.assertIsNotNone(importlib.import_module(self.NAME).DESCRIPTOR)

    def test_pruner_timeout_leaves_full_module_available(self):
        self.build.side_effect = subprocess.TimeoutExpired("pruner", 30)
        with self.assertLogs("openmate.larkx", "WARNING") as warnings:
            larkproto.install(self.data)
        self.assertIn("TimeoutExpired", warnings.output[0])
        self.classes.assert_not_called()
        self.assertFalse(larkproto.status()["installed"])
        self.assertIsNotNone(importlib.import_module(self.NAME).DESCRIPTOR)

    def test_existing_module_or_parent_attribute_is_respected(self):
        fake = types.ModuleType(self.NAME)
        with patch.object(self.proto, "lark_all_pb2", fake, create=True):
            larkproto.install(self.data)
            self.assertIs(self.proto.lark_all_pb2, fake)
        sys.modules[self.NAME] = fake
        larkproto.install(self.data)
        self.assertIs(sys.modules[self.NAME], fake)
        self.build.assert_not_called()

    def test_fallback_is_sticky_in_old_module_and_namespace(self):
        larkproto.install(self.data)
        shadow = self.proto.lark_all_pb2
        namespace = shadow.messages
        self.assertIs(namespace.Keep, self.kept)
        with patch.object(importlib, "import_module", wraps=importlib.import_module) as load:
            with self.assertLogs("openmate.larkx", "WARNING") as warnings:
                extra = namespace.Extra
            real = sys.modules[self.NAME]
            self.assertIs(self.proto.lark_all_pb2, real)
            self.assertIs(shadow.messages, real.messages)
            self.assertIs(namespace.Keep, real.messages.Keep)
            self.assertIs(namespace.Extra, extra)
            self.assertIs(shadow.DESCRIPTOR, real.DESCRIPTOR)
            self.assertIsNone(getattr(shadow, "unknown", None))
        load.assert_called_once_with(self.NAME)
        self.assertEqual(len(warnings.output), 1)
        self.assertEqual(larkproto.status(), {"installed": False, "fallback": True, "reason": "messages.Extra"})

    def test_concurrent_misses_only_import_once(self):
        larkproto.install(self.data)
        shadow = self.proto.lark_all_pb2
        namespace = shadow.messages
        start = threading.Barrier(8, timeout=5)

        def lookup(index):
            start.wait()
            return shadow.DESCRIPTOR if index % 2 else namespace.Extra

        with patch.object(importlib, "import_module", wraps=importlib.import_module) as load:
            with self.assertLogs("openmate.larkx", "WARNING") as warnings:
                with ThreadPoolExecutor(max_workers=8) as workers:
                    values = list(workers.map(lookup, range(8)))
        real = sys.modules[self.NAME]
        self.assertEqual(values, [real.messages.Extra, real.DESCRIPTOR] * 4)
        load.assert_called_once_with(self.NAME)
        self.assertEqual(len(warnings.output), 1)

    def test_failed_import_restores_both_bindings_and_propagates(self):
        larkproto.install(self.data)
        shadow = self.proto.lark_all_pb2
        error = RuntimeError("import failed")

        def fail(name):
            self.assertNotIn(name, sys.modules)
            self.proto.lark_all_pb2 = None
            raise error

        with patch.object(importlib, "import_module", side_effect=fail):
            with self.assertRaises(RuntimeError) as caught:
                _ = shadow.DESCRIPTOR
        self.assertIs(caught.exception, error)
        self.assertIs(sys.modules[self.NAME], shadow)
        self.assertIs(self.proto.lark_all_pb2, shadow)
        self.assertEqual(larkproto.status(), {"installed": True, "fallback": False, "reason": None})
        self.assertIs(shadow.messages.Keep, self.kept)
        with self.assertLogs("openmate.larkx", "WARNING"):
            self.assertIsNotNone(shadow.DESCRIPTOR)

    def test_dunder_misses_do_not_import(self):
        larkproto.install(self.data)
        shadow = self.proto.lark_all_pb2
        with patch.object(importlib, "import_module") as load:
            self.assertFalse(hasattr(shadow, "__wrapped__"))
            self.assertFalse(hasattr(shadow.messages, "__wrapped__"))
        load.assert_not_called()


class StubTest(IsolatedLarkx):
    def make_package(self, source):
        package = self.directory / "larkx"
        package.mkdir(exist_ok=True)
        (package / "__init__.py").write_text(source, encoding="utf-8")
        return package

    def test_only_reexports_and_literal_dunders_are_allowed(self):
        self.assertTrue(larkproto._only_reexports(b'"doc"\nfrom .client import C\n__all__ = ["C"]\n'))
        self.assertTrue(larkproto._only_reexports(b""))
        for body in ("import os", "from other import x", "initialize()", "__all__ = names", "__all__ = set()",
                     "if True:\n    pass", "def run(): pass", "version = 1", "__version__ += 1", "a ="):
            with self.subTest(body=body):
                self.assertFalse(larkproto._only_reexports(body.encode()))

    def test_non_package_and_initializer_with_side_effects_are_skipped(self):
        (self.directory / "larkx.py").touch()
        larkproto.stub_package("larkx")
        self.assertNotIn("larkx", sys.modules)
        self.make_package("initialized = True\n")
        importlib.invalidate_caches()
        larkproto.stub_package("larkx")
        self.assertNotIn("larkx", sys.modules)
        self.assertTrue(importlib.import_module("larkx").initialized)

    def test_submodule_import_stays_lazy_and_missing_export_runs_init_once(self):
        package = self.make_package("from .client import Client\nfrom .storage import Storage\n__version__ = '2.0'\n")
        (package / "client.py").write_text("Client = object()\n", encoding="utf-8")
        (package / "storage.py").write_text("Storage = object()\n", encoding="utf-8")
        larkproto.stub_package("larkx")
        stub = sys.modules["larkx"]
        with patch.object(stub.__spec__.loader, "exec_module", wraps=stub.__spec__.loader.exec_module) as init:
            from larkx import client
            self.assertEqual(client.__name__, "larkx.client")
            self.assertFalse(hasattr(stub, "__wrapped__"))
            self.assertNotIn("larkx.storage", sys.modules)
            init.assert_not_called()
            self.assertIs(stub.Client, client.Client)
            self.assertEqual(stub.__version__, "2.0")
            self.assertIs(stub.Storage, sys.modules["larkx.storage"].Storage)
            self.assertIs(stub, sys.modules["larkx"])
            self.assertNotIn("__getattr__", vars(stub))
            self.assertIsNone(getattr(stub, "unknown", None))
            init.assert_called_once_with(stub)

    def test_child_import_failure_retries_after_removing_stub_and_children(self):
        package = self.make_package("from .setup import READY\n")
        (package / "setup.py").write_text("READY = True\n", encoding="utf-8")
        (package / "auth.py").write_text("from . import _setup_check\n", encoding="utf-8")
        (package / "_setup_check.py").write_text(
            "import larkx\nif 'READY' not in vars(larkx):\n    raise RuntimeError('requires regular initializer')\n",
            encoding="utf-8")
        for name in ("client", "media", "region"):
            (package / (name + ".py")).touch()
        (package / "proto").mkdir()
        for name in ("__init__", "builders", "decoders", "ids", "proto_pb2"):
            (package / "proto" / (name + ".py")).touch()

        self.enter(patch.dict(os.environ))
        self.enter(patch.object(sys, "path", [str(HERE / "fakelarkx"), *sys.path]))
        # Keep the temporary larkx ahead of fakelarkx while getting the latter's requests and websockets.
        sys.path.insert(0, str(self.directory))
        original_import = importlib.import_module
        discarded = []

        def watch(name):
            if name == "larkx.auth":
                discarded.append(sys.modules["larkx"])
                discarded.append(original_import("larkx.setup"))
            return original_import(name)

        with patch.object(importlib, "import_module", side_effect=watch):
            backend = larkagentx.load_larkx(str(self.directory), "feishu")
        self.assertEqual(backend.auth.__name__, "larkx.auth")
        self.assertTrue(sys.modules["larkx"].READY)
        self.assertEqual(len(discarded), 2)
        self.assertIsNot(sys.modules["larkx"], discarded[0])
        self.assertIsNot(sys.modules["larkx.setup"], discarded[1])

        for code, kind, message in (("import unavailable_test_dep", "config", "缺少 unavailable_test_dep"),
                                    ("raise RuntimeError('private details')", "unknown", "加载 LarkAgentX 时出错（RuntimeError）")):
            with self.subTest(kind=kind):
                for name in tuple(sys.modules):
                    if name == "larkx" or name.startswith("larkx."):
                        del sys.modules[name]
                (package / "setup.py").write_text(code + "\n", encoding="utf-8")
                with self.assertRaises(BackendError) as caught:
                    larkagentx.load_larkx(str(self.directory), "feishu")
                self.assertEqual(caught.exception.kind, kind)
                self.assertIn(message, str(caught.exception))


class ManifestTest(unittest.TestCase):
    def test_manifest_covers_backend_imports_and_requests_including_constants(self):
        tree = ast.parse(Path(larkagentx.__file__).read_bytes())
        direct = set()
        requests = set()
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)
                    and isinstance(node.value.value, ast.Name) and node.value.value.id == "lark_all_pb2"):
                direct.add(node.value.attr + "." + node.attr)
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and re.fullmatch(r"[a-z][a-z0-9_]*\.[A-Z]\w*Request", node.value)):
                requests.add(node.value)
        self.assertEqual(direct, set(larkproto.DIRECT_TYPES))
        self.assertEqual(requests, set(larkproto.API_REQUESTS))


if __name__ == "__main__":
    unittest.main()

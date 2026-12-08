"""Native and hub mode retain the pinned and newest other helpers, plus copies in use."""

from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import _runtmp  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[2] / "core"), str(HERE.parent)]

from openmate_core.backend import BackendError  # noqa: E402
from openmate_wechat import make_backend  # noqa: E402
from openmate_wechat import install  # noqa: E402


class InstallerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="om-native-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data with spaces"
        self.native = self.root / "native"
        self.payload = b"verified helper"
        self.current_asset = self.asset(install.VERSION, self.payload)
        assets = mock.patch.object(install, "asset", return_value=self.current_asset)
        assets.start()
        self.addCleanup(assets.stop)
        probe = mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, b"p123\0\nftxt\0n/usr/sbin/lsof\0\n", b""))
        self.probe = probe.start()
        self.addCleanup(probe.stop)

    @contextmanager
    def join_workers(self):
        workers = []
        start = threading.Thread.start

        def record(thread):
            start(thread)
            workers.append(thread)

        with mock.patch.object(threading.Thread, "start", record):
            try:
                yield workers
            finally:
                for worker in workers:
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())

    def install_path(self, installer=None):
        """Wait for the worker to finish cleanup too, after path() reports the verified helper ready."""
        with self.join_workers():
            return (installer or install.Installer(str(self.root))).path()

    @staticmethod
    def asset(version, data):
        return {"name": "matewechat-native-%s-darwin-arm64" % version, "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest()}

    def write_version(self, version, data=b"old helper"):
        binary = self.native / version / self.asset(version, data)["name"]
        binary.parent.mkdir(parents=True)
        binary.write_bytes(data)
        return binary

    def test_verified_current_keeps_only_the_numerically_latest_other_version(self):
        current = self.write_version(install.VERSION, self.payload)
        previous = self.write_version("0.1.10")
        old = self.write_version("0.1.9", b"nine")
        oldest = self.write_version("0.1.5", b"oldest")
        (self.native / "notes").mkdir()
        (self.native / "0.1.11").write_bytes(b"not a directory")
        (self.native / "0.1.12").symlink_to(current.parent, target_is_directory=True)

        installer = install.Installer(str(self.root))
        with self.assertLogs(install.log, level="INFO") as logs:
            self.assertEqual(self.install_path(installer), str(current))
            self.assertFalse(old.parent.exists())
            self.assertFalse(oldest.parent.exists())
        self.assertEqual(current.read_bytes(), self.payload)
        self.assertTrue(previous.is_file())
        self.assertTrue((self.native / "notes").is_dir())
        self.assertTrue((self.native / "0.1.11").is_file())
        self.assertTrue((self.native / "0.1.12").is_symlink())
        self.assertEqual(logs.output, ["INFO:openmate.wechat.install:matewechat-native removed versions "
                                       "0.1.5, 0.1.9 (10 bytes freed)"])

    def test_rollback_keeps_the_newest_other_even_when_it_is_newer_than_current(self):
        current = self.write_version(install.VERSION, self.payload)
        newer = self.write_version("99.0.0")
        intermediate = self.write_version("98.0.0")
        older = self.write_version("0.1.9")
        self.install_path()
        self.assertTrue(current.is_file())
        self.assertTrue(newer.is_file())
        self.assertFalse(intermediate.parent.exists())
        self.assertFalse(older.parent.exists())

    def test_hub_prunes_in_the_background_without_downloading_the_missing_pin(self):
        newest = self.write_version("0.1.9")
        old = self.write_version("0.1.5")
        with mock.patch.dict(os.environ, OPENMATE_BACKEND="native"), \
                mock.patch.object(install.urllib.request, "urlopen") as download:
            with self.join_workers() as workers:
                backend = make_backend({"hub_url": "http://127.0.0.1:9"}, str(self.root))
                self.addCleanup(backend.close)
        self.assertEqual(len(workers), 1)
        self.assertTrue(workers[0].daemon)
        self.assertTrue(newest.is_file())
        self.assertFalse(old.parent.exists())
        self.assertFalse((self.native / install.VERSION).exists())
        download.assert_not_called()

    def test_old_process_protects_its_directory_until_the_next_start(self):
        self.write_version(install.VERSION, self.payload)
        self.write_version("0.1.11")
        live = self.write_version("0.1.8")
        unused = self.write_version("0.1.9")
        stopped = self.probe.return_value
        alias = self.root / "native-alias"
        alias.symlink_to(self.native, target_is_directory=True)
        mapped = alias / live.parent.name / live.name
        self.probe.return_value = subprocess.CompletedProcess(
            [], 0, stopped.stdout + b"p321\0\nftxt\0n" + os.fsencode(mapped) + b"\0\n", b"")

        self.install_path()
        self.assertTrue(live.is_file())
        self.assertFalse(unused.parent.exists())

        self.probe.return_value = stopped
        self.install_path()
        self.assertFalse(live.parent.exists())

    def test_unavailable_process_inspection_keeps_old_versions(self):
        current = self.write_version(install.VERSION, self.payload)
        self.write_version("0.1.11")
        old = self.write_version("0.1.9")
        self.probe.side_effect = PermissionError("process inspection blocked")

        with self.assertLogs(install.log, level="WARNING") as logs:
            self.assertEqual(self.install_path(), str(current))
        self.assertIn("cleanup skipped", logs.output[0])
        self.assertTrue(old.is_file())

    def test_incomplete_or_unparseable_process_inspection_keeps_old_versions(self):
        self.write_version("0.1.11")
        old = self.write_version("0.1.9")
        good = self.probe.return_value.stdout
        for output, stderr in ((good, b"warning"), (b"", b""),
                               (good + b"ftxt\0nunknown\0\n", b""),
                               (good + b"fcwd\0n/path/with/\\xe6\0\n", b""),
                               (good + b"fcwd\0\n", b"")):
            with self.subTest(output=output, stderr=stderr):
                self.probe.return_value = subprocess.CompletedProcess([], 0, output, stderr)
                with self.assertLogs(install.log, level="WARNING") as logs:
                    install.prune_versions(str(self.native))
                self.assertIn("cleanup skipped", logs.output[0])
                self.assertTrue(old.is_file())
        self.assertEqual(self.probe.call_args.kwargs["env"]["LC_ALL"], "en_US.UTF-8")
        self.assertTrue(self.probe.call_args.kwargs["check"])
        self.assertIn("txt,cwd", self.probe.call_args.args[0])

    def test_a_linked_pin_leaves_old_versions_in_place(self):
        kept = self.write_version("0.1.11")
        old = self.write_version("0.1.9")
        pin = self.native / install.VERSION / self.current_asset["name"]
        pin.parent.mkdir()
        pin.symlink_to(old)
        install.prune_versions(str(self.native), str(pin))
        self.assertTrue(kept.is_file())
        self.assertTrue(old.is_file())
        self.probe.assert_not_called()

    def test_a_suffixed_pin_skips_cleanup_and_logs_once(self):
        self.write_version("0.1.11")
        old = self.write_version("0.1.9")
        with mock.patch.object(install, "VERSION", "0.1.13-beta"), \
                self.assertLogs(install.log, level="WARNING") as logs:
            install.prune_versions(str(self.native))
        self.assertEqual(len(logs.records), 1)
        self.assertTrue(old.is_file())
        self.probe.assert_not_called()

    def test_a_missing_pinned_version_is_installed_before_cleanup(self):
        previous = self.write_version("0.1.11")
        old = self.write_version("0.1.9")
        installer = install.Installer(str(self.root))

        def download(*args, **kwargs):
            self.assertTrue(old.is_file())
            return io.BytesIO(self.payload)

        with mock.patch.object(install.urllib.request, "urlopen", side_effect=download):
            self.assertEqual(Path(self.install_path(installer)).read_bytes(), self.payload)
        self.assertTrue(previous.is_file())
        self.assertFalse(old.parent.exists())

        # A rollback package pinned to the removed version can download it when its installed copy is missing.
        rollback = b"rollback helper"
        rollback_asset = self.asset("0.1.9", rollback)
        with mock.patch.multiple(install, VERSION="0.1.9", asset=mock.Mock(return_value=rollback_asset)), \
                mock.patch.object(install.urllib.request, "urlopen", return_value=io.BytesIO(rollback)) as fetch:
            self.assertEqual(Path(self.install_path()).read_bytes(), rollback)
        self.assertEqual(fetch.call_args.args[0].full_url,
                         install.URL.format(version="0.1.9", name=rollback_asset["name"]))

    def test_failed_verification_leaves_old_versions_in_place(self):
        self.write_version("0.1.11")
        old = self.write_version("0.1.9")
        installer = install.Installer(str(self.root))
        with mock.patch.object(install.urllib.request, "urlopen", return_value=io.BytesIO(b"bad")):
            with self.assertLogs(install.log, level="WARNING"):
                with self.assertRaisesRegex(BackendError, "校验不对"):
                    self.install_path(installer)
        self.assertTrue(old.is_file())
        self.assertFalse(Path(installer.target()).exists())
        self.probe.assert_not_called()

    def test_first_install_creates_a_missing_native_directory(self):
        with mock.patch.object(install.urllib.request, "urlopen", return_value=io.BytesIO(self.payload)):
            self.assertEqual(Path(self.install_path()).read_bytes(), self.payload)
        self.probe.assert_not_called()


class RunningVersionsTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "the native helper runs only on macOS")
    @unittest.skipUnless(os.path.isfile(install.LSOF), "lsof is not installed")
    def test_real_process_with_cwd_in_an_old_version(self):
        with tempfile.TemporaryDirectory(prefix="om-native-") as tmp:
            root = Path(tmp) / "数据 with spaces" / "native"
            old = root / "0.1.9"
            old.mkdir(parents=True)
            alias = Path(tmp) / "alias"
            alias.symlink_to(root, target_is_directory=True)
            with subprocess.Popen([sys.executable, "-I", "-c", "input()"], stdin=subprocess.PIPE, cwd=old) as worker:
                try:
                    self.assertIn(old.name, install._running_versions(str(alias)))
                finally:
                    worker.terminate()
                    worker.wait(timeout=5)

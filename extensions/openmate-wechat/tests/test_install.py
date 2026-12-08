"""The pinned WeChat helper keeps one rollback version and protects any running copy."""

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

    def install_path(self, installer=None):
        """Wait for the worker to finish cleanup too, after path() reports the verified helper ready."""
        workers = []
        start = threading.Thread.start

        def record(thread):
            start(thread)
            workers.append(thread)

        with mock.patch.object(threading.Thread, "start", record):
            try:
                return (installer or install.Installer(str(self.root))).path()
            finally:
                for worker in workers:
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())

    @staticmethod
    def asset(version, data):
        return {"name": "matewechat-native-%s-darwin-arm64" % version, "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest()}

    def write_version(self, version, data=b"old helper"):
        binary = self.native / version / self.asset(version, data)["name"]
        binary.parent.mkdir(parents=True)
        binary.write_bytes(data)
        return binary

    def test_verified_current_keeps_only_the_numerically_latest_previous_version(self):
        current = self.write_version(install.VERSION, self.payload)
        previous = self.write_version("0.1.10")
        old = self.write_version("0.1.9", b"nine")
        newer = self.write_version("99.0.0", b"newer")
        (self.native / "notes").mkdir()
        (self.native / "0.1.11").write_bytes(b"not a directory")
        (self.native / "0.1.12").symlink_to(current.parent, target_is_directory=True)

        installer = install.Installer(str(self.root))
        with self.assertLogs(install.log, level="INFO") as logs:
            self.assertEqual(self.install_path(installer), str(current))
            self.assertFalse(old.parent.exists())
            self.assertFalse(newer.parent.exists())
        self.assertEqual(current.read_bytes(), self.payload)
        self.assertTrue(previous.is_file())
        self.assertTrue((self.native / "notes").is_dir())
        self.assertTrue((self.native / "0.1.11").is_file())
        self.assertTrue((self.native / "0.1.12").is_symlink())
        self.assertEqual(logs.output, ["INFO:openmate.wechat.install:matewechat-native removed versions "
                                       "0.1.9, 99.0.0 (9 bytes freed)"])

    def test_old_process_protects_its_directory_until_the_next_start(self):
        self.write_version(install.VERSION, self.payload)
        self.write_version("0.1.11")
        live = self.write_version("0.1.8")
        unused = self.write_version("0.1.9")
        stopped = self.probe.return_value
        self.probe.return_value = subprocess.CompletedProcess(
            [], 0, stopped.stdout + b"p321\0\nftxt\0n" + os.fsencode(live.resolve()) + b"\0\n", b"")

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

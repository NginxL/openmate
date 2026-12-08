"""Backend startup repairs the old media symlink while preserving paths stored in the database."""

import errno
import os
import shutil
from pathlib import Path
from unittest.mock import patch

from test_backend import Base


class MediaRestoreTest(Base):
    def setUp(self):
        super().setUp()
        self.data = Path(self.dir) / "data"
        self.data.mkdir()
        self.root = self.data / "media"
        self.target = Path(self.dir).resolve() / "previous-cache" / "media"
        (self.target / "message").mkdir(parents=True)
        (self.target / "pic-inline.jpg").write_bytes(b"inline thumbnail")
        (self.target / "message" / "file.txt").write_bytes(b"attachment")
        self.root.symlink_to(self.target, target_is_directory=True)

    def assert_restored(self):
        self.assertFalse(self.root.is_symlink())
        self.assertFalse(self.target.exists())
        self.assertEqual((self.root / "pic-inline.jpg").read_bytes(), b"inline thumbnail")
        self.assertEqual((self.root / "message" / "file.txt").read_bytes(), b"attachment")

    def force_cross_device(self):
        rename = os.rename

        def cross_device(source, dest):
            if source == self.target:
                raise OSError(errno.EXDEV, "Cross-device link")
            return rename(source, dest)

        return patch("os.rename", side_effect=cross_device)

    def test_same_volume_renames_the_directory_and_keeps_media_paths(self):
        inode = self.target.stat().st_ino
        with self.assertLogs("openmate.wechat.media", "INFO") as logs:
            backend = self.backend()
        self.assert_restored()
        self.assertEqual(self.root.stat().st_ino, inode)
        self.assertEqual(backend.fetcher.root, str(self.root))
        self.assertEqual(len(logs.records), 1)
        self.backend()  # later starts leave the real directory in place
        self.assert_restored()
        self.assertEqual(self.root.stat().st_ino, inode)

    def test_cross_device_restores_the_verified_copy(self):
        with self.force_cross_device():
            self.backend()
        self.assert_restored()

    def test_wrong_copy_bytes_leave_the_original_and_link_intact(self):
        copytree = shutil.copytree

        def damage_copy(source, dest, *args, **kwargs):
            copied = copytree(source, dest, *args, **kwargs)
            if source == self.target:
                (dest / "pic-inline.jpg").write_bytes(b"INLiNE thumbnail")
            return copied

        with self.force_cross_device(), patch("shutil.copytree", side_effect=damage_copy):
            with self.assertRaisesRegex(OSError, "copy does not match"):
                self.backend()
        self.assertTrue(self.root.is_symlink())
        self.assertEqual((self.root / "pic-inline.jpg").read_bytes(), b"inline thumbnail")
        with self.force_cross_device():
            self.backend()
        self.assert_restored()

    def test_an_interrupted_publish_finishes_on_the_next_start(self):
        rename = os.rename

        def interrupt_publish(source, dest):
            if dest == self.root:
                raise KeyboardInterrupt
            return rename(source, dest)

        with patch("os.rename", side_effect=interrupt_publish), self.assertRaises(KeyboardInterrupt):
            self.backend()
        self.backend()
        self.assert_restored()

    def test_dangling_link_becomes_an_empty_local_directory(self):
        shutil.rmtree(self.target)
        self.backend()
        self.assertFalse(self.root.is_symlink())
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(self.target.exists())

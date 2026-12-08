"""Backend startup moves media into Persona's backup-excluded cache and preserves the old paths."""

import errno
import os
import shutil
import time
from pathlib import Path
from unittest.mock import patch

from test_backend import Base, wb


class MediaCacheTest(Base):
    def setUp(self):
        super().setUp()
        self.data = Path(self.dir) / "data"
        self.root = self.data / "media"
        self.cached = self.data / "cache" / "media"

    def assert_link(self):
        self.assertEqual(os.readlink(self.root), "cache/media")
        self.assertEqual(self.root.resolve(), self.cached.resolve())

    def test_real_directory_moves_by_rename_and_keeps_old_absolute_paths(self):
        self.root.mkdir(parents=True)
        old_path = self.root / "picture.jpg"
        old_path.write_bytes(b"picture")
        inode = self.root.stat().st_ino
        with self.assertLogs(wb.wm.log, "INFO") as logs:
            backend = self.backend()
        self.assert_link()
        self.assertEqual(self.cached.stat().st_ino, inode)
        self.assertEqual(backend.fetcher.root, str(self.root))
        self.assertEqual(old_path.read_bytes(), b"picture")
        self.assertEqual(len(logs.records), 1)
        self.assertIn(wb.wm.human_size(7), logs.output[0])

    def test_restart_with_cache_carried_over_by_persona_is_a_no_op(self):
        self.cached.mkdir(parents=True)
        extra = self.cached / "unreferenced.jpg"
        extra.write_bytes(b"file newer than the restored data")
        os.utime(extra, (1, 1))
        self.root.symlink_to("cache/media")
        inode = self.root.lstat().st_ino
        with patch("os.rename") as rename, patch("os.symlink") as symlink:
            self.backend()
        rename.assert_not_called()
        symlink.assert_not_called()
        self.assert_link()
        self.assertEqual(self.root.lstat().st_ino, inode)
        self.assertEqual((self.root / extra.name).read_bytes(), b"file newer than the restored data")

    def test_absolute_link_to_the_cache_becomes_relative(self):
        self.cached.mkdir(parents=True)
        (self.cached / "picture.jpg").write_bytes(b"picture")
        self.root.symlink_to(self.cached.resolve())

        self.backend()

        self.assert_link()
        self.assertEqual((self.root / "picture.jpg").read_bytes(), b"picture")

    def test_old_backup_with_only_identical_files_leaves_no_restored_directory(self):
        for folder in (self.root, self.cached):
            (folder / "message").mkdir(parents=True)
            for i in range(3):
                (folder / ("picture%d.jpg" % i)).write_bytes(b"picture")
            (folder / "message" / "file.txt").write_bytes(b"attachment")

        with self.assertLogs(wb.wm.log, "INFO") as logs:
            self.backend()

        self.assert_link()
        self.assertEqual(list(self.cached.parent.iterdir()), [self.cached])
        self.assertEqual(len(list(self.root.glob("picture*.jpg"))), 3)
        self.assertEqual((self.root / "message" / "file.txt").read_bytes(), b"attachment")
        self.assertNotIn("remaining restored entries kept", "\n".join(logs.output))

    def test_old_backup_merges_missing_files_and_keeps_both_versions_on_conflict(self):
        (self.root / "message").mkdir(parents=True)
        (self.root / "message" / "attachment.txt").write_bytes(b"restored attachment")
        (self.root / "message" / "shared.jpg").write_bytes(b"restored picture")
        (self.root / "message" / "same.jpg").write_bytes(b"same bytes")
        (self.cached / "message").mkdir(parents=True)
        (self.cached / "message" / "shared.jpg").write_bytes(b"current picture!")
        (self.cached / "message" / "same.jpg").write_bytes(b"same bytes")
        (self.cached / "newer.jpg").write_bytes(b"cache only")

        self.backend()
        self.assert_link()
        self.assertEqual((self.root / "message" / "attachment.txt").read_bytes(), b"restored attachment")
        self.assertEqual((self.root / "message" / "shared.jpg").read_bytes(), b"current picture!")
        self.assertEqual((self.root / "newer.jpg").read_bytes(), b"cache only")
        saved, = self.cached.parent.glob("media-restored-*/media/message/shared.jpg")
        self.assertEqual(saved.read_bytes(), b"restored picture")
        self.assertEqual(list(saved.parent.iterdir()), [saved])

    def test_restored_conflicts_age_out_after_thirty_days(self):
        self.root.mkdir(parents=True)
        (self.root / "picture.jpg").write_bytes(b"restored")
        self.cached.mkdir(parents=True)
        (self.cached / "picture.jpg").write_bytes(b"current")
        backend = self.backend()
        saved, = self.cached.parent.glob("media-restored-*")
        now = time.time()
        lifetime = 30 * 86400
        os.utime(saved, (now, now))

        self.assertEqual(backend.fetcher.prune(now=now + lifetime - 1), [])
        self.assertEqual((saved / "media" / "picture.jpg").read_bytes(), b"restored")
        self.assertEqual(backend.fetcher.prune(now=now + lifetime + 1), [])
        self.assertFalse(saved.exists())
        self.assertEqual((self.root / "picture.jpg").read_bytes(), b"current")

    def test_cache_symlink_is_left_untouched(self):
        self.root.mkdir(parents=True)
        (self.root / "picture.jpg").write_bytes(b"picture")
        elsewhere = Path(self.dir) / "elsewhere"
        elsewhere.mkdir()
        self.cached.parent.symlink_to(elsewhere)

        with self.assertLogs(wb.log, "WARNING") as logs:
            self.backend()

        self.assertIn("cache path is a symlink", logs.output[0])
        self.assertFalse(self.root.is_symlink())
        self.assertEqual((self.root / "picture.jpg").read_bytes(), b"picture")
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_regular_file_at_media_defers_migration(self):
        self.data.mkdir()
        self.root.write_bytes(b"keep")

        with self.assertLogs(wb.log, "WARNING") as logs:
            self.backend()

        self.assertIn("media path is not a directory", logs.output[0])
        self.assertEqual(self.root.read_bytes(), b"keep")
        self.assertFalse(self.cached.exists())

    def test_fetcher_directory_creation_failure_is_not_fatal(self):
        makedirs = os.makedirs

        def fail_for_media(path, *args, **kwargs):
            if Path(path) == self.root:
                raise OSError(errno.EACCES, "Cannot create media directory")
            return makedirs(path, *args, **kwargs)

        with patch("os.symlink", side_effect=OSError(errno.EACCES, "Cannot create link")), \
                patch("os.makedirs", side_effect=fail_for_media), self.assertLogs(wb.log, "WARNING"):
            backend = self.backend()

        self.assertEqual(backend.fetcher.root, str(self.root))
        self.assertFalse(os.path.lexists(self.root))

    def test_rename_failure_keeps_the_real_directory_and_startup_continues(self):
        self.root.mkdir(parents=True)
        old_path = self.root / "picture.jpg"
        old_path.write_bytes(b"picture")
        with patch("os.rename", side_effect=OSError(errno.EXDEV, "Cross-device link")) as rename, \
                self.assertLogs(wb.log, "WARNING") as logs:
            backend = self.backend()
        rename.assert_called_once_with(self.root, self.cached)
        self.assertEqual(len(logs.records), 1)
        self.assertFalse(self.root.is_symlink())
        self.assertFalse(self.cached.exists())
        self.assertEqual(old_path.read_bytes(), b"picture")
        self.assertEqual(backend.fetcher.root, str(self.root))

    def test_failed_link_after_merge_puts_moved_files_back(self):
        self.root.mkdir(parents=True)
        old_path = self.root / "restored.jpg"
        old_path.write_bytes(b"restored picture")
        self.cached.mkdir(parents=True)
        for folder in (self.root, self.cached):
            (folder / "shared.jpg").write_bytes(b"identical picture")
        with patch("os.symlink", side_effect=OSError(errno.ENOSPC, "Cannot create the media link")), \
                self.assertLogs(wb.log, "WARNING") as logs:
            self.backend()
        self.assertEqual(len(logs.records), 1)
        self.assertFalse(self.root.is_symlink())
        self.assertEqual(old_path.read_bytes(), b"restored picture")
        self.assertEqual((self.root / "shared.jpg").read_bytes(), b"identical picture")
        self.assertEqual(list(self.cached.iterdir()), [self.cached / "shared.jpg"])
        self.assertEqual(list(self.cached.parent.iterdir()), [self.cached])

    def test_failed_final_rename_leaves_no_empty_restored_directory(self):
        self.root.mkdir(parents=True)
        (self.root / "conflict.jpg").write_bytes(b"restored")
        self.cached.mkdir(parents=True)
        (self.cached / "conflict.jpg").write_bytes(b"cached")
        rename = os.rename

        def fail_root(source, dest):
            if source == self.root:
                raise OSError(errno.EACCES, "Cannot move the media directory")
            return rename(source, dest)

        with patch("os.rename", side_effect=fail_root), self.assertLogs(wb.log, "WARNING"):
            self.backend()

        self.assertEqual(list(self.cached.parent.iterdir()), [self.cached])
        self.assertEqual((self.root / "conflict.jpg").read_bytes(), b"restored")

    def test_restart_publishes_the_link_after_an_interrupted_move(self):
        self.root.mkdir(parents=True)
        (self.root / "picture.jpg").write_bytes(b"picture")
        with patch("os.symlink", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.backend()
        self.assertFalse(os.path.lexists(self.root))
        self.backend()
        self.assert_link()
        self.assertEqual((self.root / "picture.jpg").read_bytes(), b"picture")


class MediaRestoreTest(Base):
    def setUp(self):
        super().setUp()
        self.data = Path(self.dir) / "data"
        self.data.mkdir()
        self.root = self.data / "media"
        home = Path(self.dir).resolve() / "home"
        patcher = patch.object(Path, "home", return_value=home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.target = home / "Library" / "Caches" / "openmate-wechat" / "012345abcdef" / "media"
        (self.target / "message").mkdir(parents=True)
        (self.target / "pic-inline.jpg").write_bytes(b"inline thumbnail")
        (self.target / "message" / "file.txt").write_bytes(b"attachment")
        self.root.symlink_to(self.target, target_is_directory=True)
        self.staged = self.data / ".media-restoring"
        self.copying = self.data / ".media-restore-copying"

    def assert_restored(self):
        self.assertEqual(os.readlink(self.root), "cache/media")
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
        self.backend()  # later starts leave the link and target in place
        self.assert_restored()
        self.assertEqual(self.root.stat().st_ino, inode)

    def test_cross_device_restores_the_verified_copy(self):
        with self.force_cross_device(), patch("shutil.copytree", wraps=shutil.copytree) as copy:
            self.backend()
        copy.assert_any_call(self.target, self.copying, symlinks=True)
        self.assert_restored()

    def test_bad_copies_leave_the_original_and_link_intact(self):
        copytree = shutil.copytree

        def damage_copy(damage):
            def copy(source, dest, *args, **kwargs):
                copied = copytree(source, dest, *args, **kwargs)
                if source == self.target:
                    picture = dest / "pic-inline.jpg"
                    if damage == "wrong bytes":
                        picture.write_bytes(b"INLiNE thumbnail")
                    elif damage == "longer file":
                        picture.write_bytes(b"inline thumbnail plus more")
                    elif damage == "nested mismatch":
                        (dest / "message" / "file.txt").write_bytes(b"ATTACHMENT")
                    elif damage == "wrong type":
                        picture.unlink()
                        picture.symlink_to(source / picture.name)
                return copied
            return copy

        for damage in ("wrong bytes", "longer file", "nested mismatch", "wrong type"):
            with self.subTest(damage=damage), self.force_cross_device(), \
                    patch("shutil.copytree", side_effect=damage_copy(damage)):
                self.assert_repair_deferred("copy does not match")
                self.assertFalse(self.staged.exists())
                self.assertFalse(self.copying.exists())
        with self.force_cross_device():
            self.backend()
        self.assert_restored()

    def assert_repair_deferred(self, reason):
        with self.assertLogs(wb.log, level="WARNING") as logs:
            backend = self.backend()
        self.assertEqual(len(logs.records), 1)
        self.assertIn(reason, logs.output[0])
        self.assertEqual(backend.fetcher.root, str(self.root))
        self.assertTrue(self.root.is_symlink())
        self.assertEqual((self.root / "pic-inline.jpg").read_bytes(), b"inline thumbnail")

    def test_copy_failure_leaves_the_link_usable_and_startup_continues(self):
        def disk_full(source, dest, **kwargs):
            dest.mkdir()
            raise OSError(errno.ENOSPC, "No space left on device")

        with self.force_cross_device(), patch("shutil.copytree", side_effect=disk_full):
            self.assert_repair_deferred("No space left")
        self.assertFalse(self.copying.exists())
        with self.force_cross_device():
            self.backend()
        self.assert_restored()

    def test_failed_publish_puts_back_the_existing_link_and_its_target(self):
        rename = os.rename

        def fail_publish(source, dest):
            if dest == self.root:
                raise OSError(errno.ENOSPC, "Cannot publish the staged copy")
            return rename(source, dest)

        with patch("os.rename", side_effect=fail_publish):
            self.assert_repair_deferred("Cannot publish")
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
        self.assertTrue(self.staged.is_dir())
        self.assertFalse(self.root.exists())
        self.backend()
        self.assert_restored()

    def test_resuming_publishes_a_verified_stage_without_recopying(self):
        shutil.copytree(self.target, self.staged)
        inode = self.staged.stat().st_ino
        with self.force_cross_device(), patch("shutil.copytree") as copy:
            self.backend()
        copy.assert_not_called()
        self.assert_restored()
        self.assertEqual(self.root.stat().st_ino, inode)

    def test_stale_stage_is_rebuilt_on_start(self):
        shutil.copytree(self.target, self.staged)
        (self.staged / "message" / "file.txt").unlink()
        (self.target / "new.jpg").write_bytes(b"new after interruption")
        with self.force_cross_device():
            self.backend()
        self.assert_restored()
        self.assertEqual((self.root / "new.jpg").read_bytes(), b"new after interruption")

    def test_stage_with_a_file_missing_from_the_source_is_preserved(self):
        shutil.copytree(self.target, self.staged)
        (self.target / "message" / "file.txt").unlink()
        (self.target / "new.jpg").write_bytes(b"new after interruption")
        self.assert_repair_deferred("staging contains entries absent from the source")
        self.assertEqual(self.root.readlink(), self.target)
        self.assertEqual((self.target / "new.jpg").read_bytes(), b"new after interruption")
        self.assertEqual((self.staged / "message" / "file.txt").read_bytes(), b"attachment")
        self.assertFalse(self.copying.exists())

    def test_leftover_partial_copy_is_removed_before_retrying(self):
        self.copying.mkdir()
        (self.copying / "pic-inline.jpg").write_bytes(b"partial copy")
        with self.force_cross_device():
            self.backend()
        self.assert_restored()
        self.assertFalse(self.copying.exists())

    def test_link_to_a_shared_directory_is_untouched(self):
        shared = self.target.parent.with_name("shared") / "media"  # inside the cache tree, with a non-r2 name
        shared.mkdir(parents=True, mode=0o755)
        (shared / "keep.txt").write_bytes(b"another app's files")
        self.root.unlink()
        self.root.symlink_to(shared, target_is_directory=True)
        mode = shared.stat().st_mode
        self.backend()
        self.assertEqual(self.root.readlink(), shared)
        self.assertEqual((shared / "keep.txt").read_bytes(), b"another app's files")
        self.assertEqual(shared.stat().st_mode, mode)
        self.assertFalse(self.staged.exists())

    def test_links_outside_the_legacy_layout_are_untouched(self):
        wrong_name = self.target.with_name("attachments")
        wrong_cache = self.target.parents[2] / "other-cache" / self.target.parent.name / "media"
        redirected = self.target.with_name("redirected")
        for directory in (wrong_name, wrong_cache, redirected):
            directory.mkdir(parents=True)
            (directory / "keep.txt").write_bytes(b"keep")
        shutil.rmtree(self.target)
        self.target.symlink_to(redirected, target_is_directory=True)

        for name, link in (("wrong-name", wrong_name), ("wrong-cache", wrong_cache), ("redirect", self.target)):
            with self.subTest(name=name):
                data = self.data / name
                data.mkdir()
                root = data / "media"
                root.symlink_to(link, target_is_directory=True)
                wb.wm.restore_media_directory(str(root))
                self.assertEqual(root.readlink(), link)
                self.assertEqual((link / "keep.txt").read_bytes(), b"keep")
                self.assertFalse((data / ".media-restoring").exists())

    def test_link_to_an_ancestor_is_left_intact(self):
        data = self.target / "nested-data"
        data.mkdir()
        root = data / "media"
        root.symlink_to(self.target, target_is_directory=True)
        with self.assertRaisesRegex(OSError, "separate directory"):
            wb.wm.restore_media_directory(str(root))
        self.assertTrue(root.is_symlink())

    def test_link_at_the_staging_path_is_left_intact(self):
        self.staged.symlink_to(self.target, target_is_directory=True)
        self.assert_repair_deferred("staging path is a symlink")
        self.assertEqual(self.staged.readlink(), self.target)

    def test_restore_locks_the_data_directory_before_moving_a_cache(self):
        rename = os.rename
        with patch.object(wb.wm.fcntl, "flock", wraps=wb.wm.fcntl.flock) as lock:
            def locked_rename(source, dest):
                lock.assert_called_once()
                fd, op = lock.call_args.args
                self.assertEqual(os.fstat(fd).st_ino, self.data.stat().st_ino)
                self.assertEqual(op, wb.wm.fcntl.LOCK_EX)
                return rename(source, dest)

            with patch("os.rename", side_effect=locked_rename):
                self.backend()
        self.assert_restored()

    def test_dangling_legacy_link_gets_an_empty_cache(self):
        shutil.rmtree(self.target)
        self.backend()
        self.assertEqual(os.readlink(self.root), "cache/media")
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(self.target.exists())

"""Pictures, voice notes, videos, files and forwarded chat records in WeChat messages, against a fake
matewechat-native: what is fetched where, the text the core gets (local paths, or why not), what never leaves this
backend (the CDN keys, the inline bytes), the matewechat_media tool and media(ref)."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import base64
import errno
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from test_backend import Base  # noqa: E402

from openmate_core.backend import BackendError  # noqa: E402
from openmate_core.wire import RPCError  # noqa: E402
from openmate_wechat import media as wm  # noqa: E402
from openmate_wechat import media_tools  # noqa: E402
from openmate_wechat.native import NativeError  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"
SILK = b"\x02#!SILK_V3" + b"\x01\x00\x09"


def media_msg(mid, kind, media, chat="1@chatroom", sender="wxid_bob", origin="live", inline=None, mine=False):
    ev = {"event": "message", "origin": origin, "id": mid, "chat": chat, "group": chat.endswith("@chatroom"),
          "sender": sender, "mine": mine, "type": kind, "text": {"IMAGE": "[图片]", "AUDIO": "[语音]", "VIDEO": "[视频]",
                                                                  "CARD": "[聊天记录] 记录"}.get(kind, "[文件] x"),
          "at": int(time.time()), "at_me": False, "at_all": False, "parent": "", "quotable": False, "content": "",
          "msgsource": "", "media": media}
    if inline is not None:
        ev["inline"] = base64.b64encode(inline).decode()
    return ev


def image(mid="p1", mid_url="MID", **kw):
    m = {"kind": "image", "aes_key": KEY, "mid": mid_url, "thumb": "THUMB", "size": 1000, "width": 800, "height": 600}
    m.update(kw)
    return m


class MediaTest(Base):
    def run_events(self, events, until, voice_cmd=""):
        os.environ["MATEWECHAT_FAKE_EVENTS"] = json.dumps(events)
        from openmate_wechat import backend as wb

        b = wb.WeChatBackend(lambda wait=0: os.path.join(HERE, "fake_native.py"), os.path.join(self.dir, "data"),
                             voice_cmd=voice_cmd)
        self.addCleanup(b.close)
        kept = []
        b.on_history = kept.extend
        b.restore({"state": {"k": "v1"}})
        got, _, err = self.listen(b, lambda g, l, e: until(g, kept), timeout=10)
        self.assertEqual(err, [])
        return b, got, kept

    @staticmethod
    def texts(kept, mid):
        return [m.text for m in kept if m.id == mid]

    def test_a_live_picture_is_fetched_and_its_path_reaches_the_core(self):
        b, got, kept = self.run_events([media_msg("p1", "IMAGE", image())],
                                       lambda g, k: any("本地文件" in t for t in self.texts(k, "p1")))
        self.assertEqual([m.id for m in got], ["p1"])
        self.assertEqual(got[0].text, "[图片]", "handed over at once, before the fetch")
        self.assertEqual([x.ref for x in got[0].media], ["wx:p1"])
        text = self.texts(kept, "p1")[-1]
        path = os.path.join(self.dir, "data", "media", "p1.jpg")
        self.assertEqual(text, "[图片] 本地文件：" + path)
        with open(path, "rb") as f:
            self.assertTrue(f.read().startswith(b"\xff\xd8\xff"))
        asked = self.requests("media")[0]
        self.assertEqual((asked["quality"], asked["file_id"], asked["aes_key"]), ("standard", "MID", KEY))
        self.assertNotIn(KEY, text)
        self.assertEqual(b.history("1@chatroom")[0].text, text, "the conversation's history reads the same")
        # media(ref): the picture's bytes, for the conversation page and the knowledge base
        mime, data = b.media("wx:p1", 1 << 20)
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(data.startswith(b"\xff\xd8"))
        with self.assertRaises(BackendError) as c:
            b.media("wx:p1", 4)
        self.assertEqual(c.exception.kind, "too_large")

    def test_wechats_own_format_falls_back_to_the_thumbnail(self):
        b, _, kept = self.run_events([media_msg("p2", "IMAGE", image(mid_url="WXGF"))],
                                     lambda g, k: any("缩略图" in t for t in self.texts(k, "p2")))
        text = self.texts(kept, "p2")[-1]
        self.assertIn("本地文件（只有缩略图）：" + os.path.join(self.dir, "data", "media", "p2-thumb.jpg"), text)
        self.assertIn("wxgf", text)
        self.assertEqual([r["quality"] for r in self.requests("media")], ["standard", "thumbnail"])

    def test_an_expired_picture_says_so_and_keeps_the_inline_thumbnail(self):
        jpeg = b"\xff\xd8\xff\xe0inline"
        b, _, kept = self.run_events(
            [media_msg("p3", "IMAGE", image(mid_url="EXPIRED", thumb="EXPIRED"), inline=jpeg)],
            lambda g, k: any("过期" in t for t in self.texts(k, "p3")))
        text = self.texts(kept, "p3")[-1]
        self.assertIn("只有缩略图", text)
        self.assertIn("p3-inline.jpg", text)
        self.assertIn("原图没下载到：文件已过期", text)
        # the inline bytes and the keys stay out of the core; the inline bytes are not in the database either
        raw = sqlite3.connect(os.path.join(self.dir, "data", "wechat.db")).execute(
            "SELECT body FROM messages WHERE id='p3'").fetchone()[0]
        self.assertNotIn("inline", json.loads(raw))
        self.assertNotIn(base64.b64encode(jpeg).decode(), raw)

    def test_nothing_fetched_leaves_the_placeholder_with_the_reason(self):
        b, _, kept = self.run_events([media_msg("p4", "IMAGE", image(mid_url="EXPIRED", thumb="EXPIRED"))],
                                     lambda g, k: any("没能下载" in t for t in self.texts(k, "p4")))
        self.assertEqual(self.texts(kept, "p4")[-1], "[图片]（没能下载：文件已过期，微信服务器上取不到了）")
        with self.assertRaises(BackendError) as c:
            b.media("wx:p4", 1 << 20)
        self.assertEqual(c.exception.kind, "not_found")

    def test_an_old_program_is_named_as_the_reason(self):
        os.environ["MATEWECHAT_FAKE_NO_MEDIA"] = "1"
        _, _, kept = self.run_events([media_msg("p5", "IMAGE", image())],
                                     lambda g, k: any("没能下载" in t for t in self.texts(k, "p5")))
        self.assertIn("0.1.10", self.texts(kept, "p5")[-1])

    def test_a_voice_note_becomes_a_wav_and_its_words(self):
        script = os.path.join(self.dir, "stt.py")
        with open(script, "w") as f:
            f.write("import sys\nassert sys.argv[-1].endswith('.wav')\nprint('今晚八点开团')\n")
        voice = {"kind": "voice", "length": 13, "ms": 3000}
        _, _, kept = self.run_events([media_msg("v1", "AUDIO", voice, inline=SILK)],
                                     lambda g, k: any("转文字" in t for t in self.texts(k, "v1")),
                                     voice_cmd="%s -I %s" % (sys.executable, script))
        wav = os.path.join(self.dir, "data", "media", "v1.wav")
        self.assertEqual(self.texts(kept, "v1")[-1], "[语音 3 秒] 音频：%s；转文字：今晚八点开团" % wav)
        asked = self.requests("voice")[0]
        self.assertTrue(asked["silk"].endswith("v1.silk"), "the SILK that came in the message, no download")
        self.assertFalse(os.path.exists(asked["silk"]), "the SILK goes once it is WAV")

    def test_a_voice_note_without_inline_data_is_downloaded_and_says_no_words_without_a_command(self):
        _, _, kept = self.run_events([media_msg("v2", "AUDIO", {"kind": "voice", "length": 900, "ms": 1400})],
                                     lambda g, k: any("音频" in t for t in self.texts(k, "v2")))
        self.assertIn("没有转文字", self.texts(kept, "v2")[-1])
        asked = self.requests("voice")[0]
        self.assertEqual((asked["server_id"], asked["length"]), ("v2", 900))

    def test_voice_transcript_survives_a_missing_wav_and_failed_refetch(self):
        b = self.backend()
        voice = {"kind": "voice", "ms": 3000}
        b.store.add_message(media_msg("voice", "AUDIO", voice))
        wav = b.fetcher.path("voice", ".wav")
        with open(wav, "wb") as f:
            f.write(b"RIFF")
        transcript = "今晚八点开团"
        b.fetcher._set("voice", "done", {"audio": wav, "transcript": transcript}, "")
        os.unlink(wav)
        self.assertEqual(b.history("1@chatroom")[0].text, "[语音 3 秒] 转文字：" + transcript)

        _, st, text = b.fetch_media("voice")
        self.assertEqual(st["state"], "failed")
        self.assertIn("没有下载信息", text)
        self.assertIn("转文字：" + transcript, text)
        self.assertNotIn(wav, text)
        files, = b.store.db("SELECT files FROM media WHERE id=?", ("voice",), True)[0]
        self.assertEqual(json.loads(files), {"transcript": transcript})

    def test_redownloaded_voice_with_a_stored_transcript_shows_its_words(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})
        b.store.add_message(media_msg("voice", "AUDIO", {"kind": "voice", "length": 900, "ms": 3000}))
        wav = b.fetcher.path("voice", ".wav")
        transcript = "今晚八点开团"
        b.fetcher._set("voice", "done", {"audio": wav, "transcript": transcript}, "")

        _, state, text = b.fetch_media("voice")

        self.assertEqual([r["server_id"] for r in self.requests("voice")], ["voice"])
        self.assertTrue(os.path.isfile(wav))
        self.assertEqual(state["files"], {"audio": wav, "transcript": transcript})
        self.assertEqual(text, "[语音 3 秒] 音频：%s；转文字：%s" % (wav, transcript))

    def test_voice_transcript_survives_an_unexpected_fetch_error(self):
        b = self.backend()
        b.store.add_message(media_msg("voice", "AUDIO", {"kind": "voice", "ms": 3000}))
        transcript = "今晚八点开团"
        wav = b.fetcher.path("voice", ".wav")
        b.fetcher._set("voice", "done", {"audio": wav, "transcript": transcript}, "")

        with patch.object(b.fetcher, "fetch", side_effect=RuntimeError), self.assertLogs(wm.log, "ERROR"):
            _, state, text = b.fetch_media("voice")

        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["files"], {"transcript": transcript})
        self.assertIn("转文字：" + transcript, text)
        self.assertIn("下载出错：RuntimeError", text)

    def test_a_video_gives_its_cover_and_the_video_within_the_limit(self):
        small = {"kind": "video", "aes_key": KEY, "url": "VID", "thumb": "TH", "size": 2048, "seconds": 9}
        big = dict(small, size=wm.MOST + 1)
        _, _, kept = self.run_events([media_msg("d1", "VIDEO", small), media_msg("d2", "VIDEO", big)],
                                     lambda g, k: self.texts(k, "d1") and self.texts(k, "d2"))
        d1, d2 = self.texts(kept, "d1")[-1], self.texts(kept, "d2")[-1]
        root = os.path.join(self.dir, "data", "media")
        self.assertTrue(d1.startswith("[视频 9 秒] 封面：%s；视频：%s" % (os.path.join(root, "d1-cover.jpg"),
                                                                    os.path.join(root, "d1.mp4"))), d1)
        self.assertIn("封面：" + os.path.join(root, "d2-cover.jpg"), d2)
        self.assertIn("超过 25 MB 上限，没有下载", d2)
        self.assertNotIn("VID", [r["file_id"] for r in self.requests("media") if r["path"].endswith("d2.mp4")])

    def test_a_file_keeps_its_name_and_a_too_big_one_says_so(self):
        f1 = {"kind": "file", "name": "../攻略.pdf", "ext": "pdf", "size": 12, "url": "F", "aes_key": KEY}
        f2 = dict(f1, size=wm.MOST + 1)
        _, _, kept = self.run_events([media_msg("f1", "FILE", f1), media_msg("f2", "FILE", f2)],
                                     lambda g, k: self.texts(k, "f1") and self.texts(k, "f2"))
        path = os.path.join(self.dir, "data", "media", "f1", "_攻略.pdf")
        self.assertEqual(self.texts(kept, "f1")[-1], "[文件] ../攻略.pdf（12 字节） 本地文件：" + path)
        self.assertTrue(os.path.isfile(path))
        self.assertIn("超过 25 MB 上限", self.texts(kept, "f2")[-1])

    def test_a_forwarded_chat_record_is_text_at_once(self):
        record = {"kind": "record", "title": "群聊的聊天记录", "items": [
            {"type": "1", "who": "Bob", "when": "2026-11-17 20:01", "text": "今晚打本"},
            {"type": "2", "who": "Ann"},
            {"type": "8", "who": "Ann", "title": "攻略.pdf"}]}
        _, got, _ = self.run_events([media_msg("r1", "CARD", record)], lambda g, k: g)
        self.assertEqual(got[0].text, "[聊天记录] 群聊的聊天记录（3 条）：\nBob（2026-11-17 20:01）：今晚打本\n"
                                      "Ann：[图片]\nAnn：[文件] 攻略.pdf")
        self.assertEqual(got[0].media, [])
        self.assertEqual(self.requests("media"), [])

    def test_caught_up_media_is_fetched_too(self):
        _, got, kept = self.run_events([media_msg("p6", "IMAGE", image(), origin="catchup")],
                                       lambda g, k: any("本地文件" in t for t in self.texts(k, "p6")))
        self.assertEqual(got, [], "history only")
        self.assertEqual(self.texts(kept, "p6")[0], "[图片]")

    def test_the_media_tool(self):
        b, _, _ = self.run_events([media_msg("p7", "IMAGE", image())],
                                  lambda g, k: any("本地文件" in t for t in self.texts(k, "p7")))
        b.store.add_message({"event": "message", "id": "old1", "chat": "1@chatroom", "type": "IMAGE", "text": "[图片]",
                             "at": 1, "sender": "wxid_bob"})

        class App:
            backend = b
            signed_in = True

        schema, run = media_tools(App())["matewechat_media"]
        self.assertEqual(schema["input_schema"]["required"], ["message"])
        self.assertIn("本地文件：" + os.path.join(self.dir, "data", "media", "p7.jpg"), run({"message": "p7"}))
        n = len(self.requests("media"))
        run({"message": "p7", "again": True})
        self.assertEqual(len(self.requests("media")), n + 1, "again fetches again")
        self.assertIn("没有留下下载信息", run({"message": "old1"}))
        with self.assertRaises(RPCError):
            run({"message": "nope"})

    def test_local_copies_age_out(self):
        b, _, kept = self.run_events([media_msg("p8", "IMAGE", image())],
                                     lambda g, k: any("本地文件" in t for t in self.texts(k, "p8")))
        path = os.path.join(self.dir, "data", "media", "p8.jpg")
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(b.fetcher.prune(now=time.time() + (wm.MEDIA_KEEP_DAYS + 1) * 86400), ["p8"])
        self.assertFalse(os.path.exists(path))
        self.assertIn("本地副本已按 30 天清理", b.history("1@chatroom")[0].text)

    def test_a_wiped_cache_is_recreated_and_old_media_is_fetched_on_demand(self):
        b, _, _ = self.run_events([media_msg("wiped", "IMAGE", image())],
                                  lambda g, k: any("本地文件" in t for t in self.texts(k, "wiped")))
        root = b.fetcher.root
        path = os.path.join(root, "wiped.jpg")
        b.close()
        cache = os.path.join(self.dir, "data", "cache")
        self.assertEqual(os.readlink(root), "cache/media")
        shutil.rmtree(cache)
        os.mkdir(cache)  # the restored link outlived the old cache
        self.assertFalse(os.path.exists(root))

        b = self.backend()
        self.assertEqual(os.readlink(root), "cache/media")
        self.assertTrue(os.path.isdir(os.path.join(cache, "media")))
        self.assertEqual(os.listdir(root), [])
        self.assertEqual(b.history("1@chatroom")[0].text, "[图片]")
        b.restore({"state": {"k": "v1"}})
        n = len(self.requests("media"))
        mime, data = b.media("wx:wiped", 1 << 20)
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(data.startswith(b"\xff\xd8\xff"))
        self.assertEqual(len(self.requests("media")), n + 1)
        self.assertEqual(b.fetcher.state("wiped")["files"]["image"], path)
        self.assertTrue(os.path.isfile(os.path.join(cache, "media", "wiped.jpg")))

    def test_a_missing_video_is_fetched_even_when_its_cover_remains(self):
        video = {"kind": "video", "aes_key": KEY, "url": "VID", "thumb": "TH", "size": 2048, "seconds": 9}
        b, _, _ = self.run_events([media_msg("partial", "VIDEO", video)],
                                  lambda g, k: any("视频：" in t for t in self.texts(k, "partial")))
        os.unlink(b.fetcher.state("partial")["files"]["video"])
        text = b.history("1@chatroom")[0].text
        self.assertIn("封面：", text)
        self.assertNotIn("视频：", text)
        release = threading.Event()
        fetch = b.fetcher.fetch

        def blocked_fetch(mid, media):
            release.wait(timeout=10)
            return fetch(mid, media)

        with patch.object(b.fetcher, "fetch", side_effect=blocked_fetch):
            try:
                _, state, text = b.fetch_media("partial", wait=0)
                self.assertEqual(state["state"], "pending")
                self.assertIn("（正在下载）", text)
            finally:
                release.set()
                b.fetcher.wait("partial", 10)
        self.assertEqual(b.media("wx:partial", 1 << 20)[0], "video/mp4")

    def test_failed_video_refetch_preserves_the_cover_and_reason_then_retries(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})
        video = {"kind": "video", "aes_key": KEY, "url": "VID", "thumb": "TH"}
        call = b._native.call
        for error in ("network", "timeout"):
            with self.subTest(error=error):
                path, cover = self.keep_video_cover(b, error, video)
                why = "微信服务暂不可用"

                def fail(op, **params):
                    if op == "media" and params.get("quality") == "video":
                        raise NativeError(error, why)
                    return call(op, **params)

                with patch.object(b._native, "call", side_effect=fail):
                    with self.assertRaisesRegex(BackendError, why):
                        b.media("wx:" + error, 1 << 20)
                state = b.fetcher.state(error)
                self.assertEqual(state["files"], {"cover": cover})
                self.assertIn("视频没下载到：" + why, state["note"])

                self.assertEqual(b.media("wx:" + error, 1 << 20)[0], "video/mp4")
                self.assertEqual(b.fetcher.state(error)["files"], {"video": path, "cover": cover})

    def keep_video_cover(self, b, mid, video):
        b.store.add_message(media_msg(mid, "VIDEO", video))
        path = b.fetcher.path(mid, ".mp4")
        cover = b.fetcher.path(mid, "-cover.jpg")
        with open(cover, "wb") as f:
            f.write(b"\xff\xd8\xff")
        b.fetcher._set(mid, "done", {"video": path, "cover": cover}, "")
        return path, cover

    def test_permanent_video_refetch_failures_keep_the_cover_and_wait_for_again(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})
        video = {"kind": "video", "aes_key": KEY, "url": "VID", "thumb": "TH"}
        for mid, updates, reason, requests_per_fetch in (
            ("expired", {"url": "EXPIRED", "thumb": "EXPIRED"}, "视频没下载到：文件已过期", 2),
            ("no-url", {"url": ""}, "没有视频的下载信息", 1),
            ("over-limit", {"size": wm.MOST + 1}, "超过 25 MB 上限", 1),
        ):
            with self.subTest(reason=reason):
                _, cover = self.keep_video_cover(b, mid, dict(video, **updates))
                before = len(self.requests("media"))
                counts = []
                for _ in range(3):
                    with self.assertRaisesRegex(BackendError, reason):
                        b.media("wx:" + mid, 1 << 20)
                    counts.append(len(self.requests("media")) - before)
                self.assertEqual(counts, [requests_per_fetch] * 3)
                self.assertEqual(b.media("wx:" + mid + ":cover", 1 << 20)[0], "image/jpeg")
                self.assertEqual(len(self.requests("media")) - before, requests_per_fetch)
                _, state, text = b.fetch_media(mid, again=True)
                self.assertEqual(len(self.requests("media")) - before, requests_per_fetch * 2)
                self.assertEqual(state["files"], {"cover": cover})
                self.assertIn("封面：" + cover, text)
                self.assertIn(reason, text)

    def test_age_pruning_still_marks_a_missing_copy_as_gone(self):
        b = self.backend()
        b.fetcher._set("missing", "done", {"image": b.fetcher.path("missing", ".jpg")}, "")
        self.assertIsNone(b.fetcher.state("missing"))
        self.assertEqual(b.fetcher.prune(now=time.time() + (wm.MEDIA_KEEP_DAYS + 1) * 86400), ["missing"])
        self.assertEqual(b.fetcher.state("missing")["state"], "gone")

    def test_age_pruning_continues_after_restored_media_cleanup_fails(self):
        b = self.backend()
        picture = Path(b.fetcher.path("p1", ".jpg"))
        picture.write_bytes(b"old picture")
        b.fetcher._set("p1", "done", {"image": str(picture)}, "")
        now = time.time() + (wm.MEDIA_KEEP_DAYS + 1) * 86400
        error = OSError(errno.EACCES, "Cannot remove restored media")

        with patch.object(wm, "_remove_restored_media", side_effect=error), \
                self.assertLogs(wm.log, "WARNING") as logs:
            self.assertEqual(b.fetcher.prune(now=now), ["p1"])

        self.assertIn("restored media cleanup deferred", logs.output[0])
        self.assertFalse(picture.exists())
        self.assertEqual(b.fetcher.state("p1")["state"], "gone")

    def test_a_video_ref_gives_the_video_and_its_cover_has_its_own(self):
        small = {"kind": "video", "aes_key": KEY, "url": "VID", "thumb": "TH", "size": 2048, "seconds": 9}
        b, got, _ = self.run_events([media_msg("v1", "VIDEO", small)],
                                    lambda g, k: any("视频：" in t for t in self.texts(k, "v1")))
        self.assertEqual([x.ref for x in got[0].media], ["wx:v1", "wx:v1:cover"])
        self.assertEqual(b.media("wx:v1", 1 << 20)[0], "video/mp4", "the video's ref: the video, always")
        self.assertEqual(b.media("wx:v1:cover", 1 << 20)[0], "image/jpeg")

    def test_a_file_is_checked_against_the_size_and_md5_it_came_with(self):
        f = {"kind": "file", "name": "a.pdf", "ext": "pdf", "size": 13, "url": "F", "aes_key": KEY,
             "md5": "0123456789abcdef0123456789abcdef"}
        self.run_events([media_msg("f9", "FILE", f)], lambda g, k: self.texts(k, "f9"))
        asked = [r for r in self.requests("media") if r.get("quality") == "file"][0]
        self.assertEqual((asked["size"], asked["md5"]), (13, "0123456789abcdef0123456789abcdef"))

    def test_another_account_keeps_nothing_of_a_fetch_running_then(self):
        b, _, kept = self.run_events([media_msg("p5", "IMAGE", image())],
                                     lambda g, k: any("本地文件" in t for t in self.texts(k, "p5")))
        f = b.fetcher
        real = f.fetch

        def slow(mid, media):
            out = real(mid, media)
            f.reset()  # another account signs in while this one runs
            return out

        f.fetch = slow
        f.want("p6", image(), force=True)
        f.wait("p6", 5)
        time.sleep(0.2)
        self.assertNotEqual((f.state("p6") or {}).get("state"), "done", "no state written for the old account")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "data", "media", "p6.jpg")), "no file kept")

    def test_another_account_clears_the_cache_and_keeps_the_media_link(self):
        b, _, _ = self.run_events([media_msg("p5", "IMAGE", image())],
                                  lambda g, k: any("本地文件" in t for t in self.texts(k, "p5")))
        root = Path(b.fetcher.root)
        cached = root.parent / "cache" / "media"
        self.assertEqual(b.me, "wxid_me")
        self.assertTrue((cached / "p5.jpg").is_file())
        self.assertEqual(b.fetcher.state("p5")["state"], "done")
        restored = cached.parent / "media-restored-older" / "media"
        restored.mkdir(parents=True)
        (restored / "p5.jpg").write_bytes(b"restored picture")
        merge = cached.parent / ".media-merge-leftover"
        merge.mkdir()
        (merge / "p5.jpg").write_bytes(b"staged picture")
        unrelated = cached.parent / "unrelated" / "keep.txt"
        unrelated.parent.mkdir()
        unrelated.write_bytes(b"keep")

        switched = b.restore({"state": {"k": "v2", "who": "wxid_other"}})

        self.assertEqual(switched.id, "wxid_other")
        self.assertEqual(os.readlink(root), "cache/media")
        self.assertEqual(list(cached.iterdir()), [])
        self.assertEqual(list(cached.parent.glob("media-restored-*")), [])
        self.assertFalse(merge.exists())
        self.assertEqual(unrelated.read_bytes(), b"keep")
        self.assertEqual(b.history("1@chatroom"), [])
        self.assertEqual(b.store.db("SELECT id FROM media", (), True), [])

    def test_another_account_signs_in_when_clearing_media_fails(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})

        with patch.object(wm.shutil, "rmtree", side_effect=OSError(errno.ENOTEMPTY, "Directory not empty")) as remove, \
                self.assertLogs(wm.log, "WARNING") as logs:
            switched = b.restore({"state": {"k": "v2", "who": "wxid_other"}})

        remove.assert_called_once()
        self.assertEqual(switched.id, "wxid_other")
        self.assertEqual(b.store.get("account"), "wxid_other")
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Directory not empty", logs.output[0])

    def test_another_account_recreates_a_missing_cache(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})
        root = Path(b.fetcher.root)
        cache = root.parent / "cache"
        shutil.rmtree(cache)

        switched = b.restore({"state": {"k": "v2", "who": "wxid_other"}})

        self.assertEqual(switched.id, "wxid_other")
        self.assertEqual(os.readlink(root), "cache/media")
        self.assertEqual(list((cache / "media").iterdir()), [])

    def test_another_account_clears_a_real_media_directory(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})
        root = Path(b.fetcher.root)
        root.unlink()
        root.mkdir()
        (root / "old.jpg").write_bytes(b"old picture")

        switched = b.restore({"state": {"k": "v2", "who": "wxid_other"}})

        self.assertEqual(switched.id, "wxid_other")
        self.assertFalse(root.is_symlink())
        self.assertEqual(list(root.iterdir()), [])

    def test_another_account_leaves_external_media_links_alone(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})
        root = Path(b.fetcher.root)
        shared = Path(self.dir) / "shared"
        shared.mkdir()
        picture = shared / "keep.jpg"
        picture.write_bytes(b"shared picture")
        root.unlink()
        root.symlink_to(shared)
        restored_link = root.parent / "cache" / "media-restored-shared"
        restored_link.symlink_to(shared)

        with patch.object(wm.log, "warning") as warning:
            switched = b.restore({"state": {"k": "v2", "who": "wxid_other"}})

        warning.assert_not_called()
        self.assertEqual(switched.id, "wxid_other")
        self.assertEqual(root.readlink(), shared)
        self.assertEqual(restored_link.readlink(), shared)
        self.assertEqual(picture.read_bytes(), b"shared picture")

    def test_another_account_leaves_an_external_cache_link_alone(self):
        b = self.backend()
        b.restore({"state": {"k": "v1"}})
        root = Path(b.fetcher.root)
        cache = root.parent / "cache"
        shared = Path(self.dir) / "shared"
        for directory in (shared / "media", shared / "media-restored-shared" / "media"):
            directory.mkdir(parents=True)
            (directory / "keep.jpg").write_bytes(b"shared picture")
        shutil.rmtree(cache)
        cache.symlink_to(shared)

        switched = b.restore({"state": {"k": "v2", "who": "wxid_other"}})

        self.assertEqual(switched.id, "wxid_other")
        self.assertEqual(cache.readlink(), shared)
        self.assertEqual((shared / "media" / "keep.jpg").read_bytes(), b"shared picture")
        self.assertEqual((shared / "media-restored-shared" / "media" / "keep.jpg").read_bytes(), b"shared picture")

    def test_a_fetch_again_that_fails_keeps_the_copy_from_before(self):
        b, _, kept = self.run_events([media_msg("p7", "IMAGE", image())],
                                     lambda g, k: any("本地文件" in t for t in self.texts(k, "p7")))
        f = b.fetcher
        before = f.state("p7")["files"]
        f.fetch = lambda mid, media: wm.FetchResult({}, "没能下载：网络")
        f.want("p7", image(), force=True)
        f.wait("p7", 5)
        st = f.state("p7")
        self.assertEqual((st["state"], st["files"]), ("done", before))

    def test_beyond_the_total_the_oldest_copies_go(self):
        b, _, kept = self.run_events([media_msg("q1", "IMAGE", image()), media_msg("q2", "IMAGE", image())],
                                     lambda g, k: all(any("本地文件" in t for t in self.texts(k, m)) for m in ("q1", "q2")))
        f = b.fetcher
        f._room_at = 0.0
        size = os.path.getsize(os.path.join(self.dir, "data", "media", "q1.jpg"))
        gone = f.make_room(most=size + 1)  # room for one: the older one goes
        self.assertEqual(len(gone), 1)
        self.assertEqual(f.state(gone[0])["state"], "gone")


    def test_a_video_fetched_again_with_only_its_cover_keeps_the_video(self):
        small = {"kind": "video", "aes_key": KEY, "url": "VID", "thumb": "TH", "size": 2048, "seconds": 9}
        b, _, _ = self.run_events([media_msg("v2", "VIDEO", small)],
                                  lambda g, k: any("视频：" in t for t in self.texts(k, "v2")))
        f = b.fetcher
        old = f.state("v2")["files"]
        f.fetch = lambda mid, media: wm.FetchResult({"cover": old["cover"]}, "视频没能下载：网络")
        f.want("v2", small, force=True)
        f.wait("v2", 5)
        self.assertEqual(f.state("v2")["files"].get("video"), old["video"], "the video from before stays")
        self.assertEqual(b.media("wx:v2", 1 << 20)[0], "video/mp4")

    def test_room_is_never_made_from_a_message_being_fetched(self):
        b, _, _ = self.run_events([media_msg("r1", "IMAGE", image()), media_msg("r2", "IMAGE", image())],
                                  lambda g, k: all(any("本地文件" in t for t in self.texts(k, m)) for m in ("r1", "r2")))
        f = b.fetcher
        with f._cv:
            f._busy.update({"r1", "r2"})
        f._room_at = 0.0
        self.assertEqual(f.make_room(most=1), [], "both busy: nothing removed")
        with f._cv:
            f._busy.difference_update({"r1", "r2"})
        f._room_at = 0.0
        self.assertEqual(sorted(f.make_room(most=1)), ["r1", "r2"])


    def test_the_daily_clean_up_leaves_a_copy_fetched_again_alone(self):
        b, _, _ = self.run_events([media_msg("a1", "IMAGE", image())],
                                  lambda g, k: any("本地文件" in t for t in self.texts(k, "a1")))
        f = b.fetcher
        with f._cv:
            f._busy.add("a1")  # being fetched again as the clean-up runs
        self.assertEqual(f.prune(now=time.time() + (wm.MEDIA_KEEP_DAYS + 1) * 86400), [])
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "data", "media", "a1.jpg")))


class RecordTextTest(unittest.TestCase):
    def test_long_records_are_cut(self):
        items = [{"type": "1", "who": "A", "text": "x" * 10} for _ in range(wm.RECORD_LINES + 5)]
        text = wm.record_text({"title": "t", "items": items})
        self.assertIn("……还有 5 条", text)
        self.assertLessEqual(len(text), wm.RECORD_CHARS)

    def test_sniff_and_names(self):
        self.assertEqual(wm.sniff(b"\x89PNG\r\n\x1a\n...."), ("png", "image/png"))
        self.assertEqual(wm.sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 "), ("webp", "image/webp"))
        self.assertEqual(wm.sniff(b"wxgf"), ("", ""))
        self.assertEqual(wm.safe_name("../../etc/passwd", "f"), "_.._etc_passwd")
        self.assertEqual(wm.safe_name("  ", "f"), "f")


if __name__ == "__main__":
    unittest.main()

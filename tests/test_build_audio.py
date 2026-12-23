"""Tests for tools/build-audio.py: local-audio selection, reading-locked
extraction, spoken-hash cache reuse, live-site reuse and render
failure. A fake renderer and fake fetcher stand in for edge-tts and
the live site, so nothing here touches the network."""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("build_audio", ROOT / "tools" / "build-audio.py")
build_audio = importlib.util.module_from_spec(_spec)
sys.modules["build_audio"] = build_audio
_spec.loader.exec_module(build_audio)


def post(day, audio_url, body=None):
    body = body or ("<ruby>今日<rp>（</rp><rt>きょう</rt><rp>）</rp></ruby>も"
                    "<ruby>笑<rp>（</rp><rt>わら</rt><rp>）</rp></ruby>った。")
    audio = f"audio_url: {audio_url}\n" if audio_url else ""
    return (f"---\ntitle: Day {day}\nday: {day}\nkind: daily\n{audio}---\n\n"
            f"## 日文文章：題\n\n{body}\n\n"
            "> <span lang=\"zh-Hant\" data-translation>中文翻譯不朗讀。</span>\n")


class FakeRenderer:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def __call__(self, spoken, out):
        self.calls.append(spoken)
        if self.fail:
            raise RuntimeError("tts down")
        out.write_bytes(b"ID3-fake-mp3:" + spoken.encode("utf-8"))


class FakeFetcher:
    """url -> bytes mapping; unknown urls raise like a 404."""

    def __init__(self, files):
        self.files = files
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        if url not in self.files:
            raise OSError(f"404 {url}")
        return self.files[url]


class BuildAudioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.posts = root / "posts"
        self.cache = root / "cache"
        self.out = root / "public" / "audio"
        self.posts.mkdir()
        # Live reuse off unless a test opts in with its own env/fetcher.
        env = mock.patch.dict(os.environ,
                              {"BUILD_AUDIO_NO_LIVE_CACHE": "1"})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        (self.posts / name).write_text(text, encoding="utf-8")

    def test_selects_only_local_audio_posts(self):
        self.write("day-001-a.md", post(1, "https://pub.example.r2.dev/audio/day-001.mp3"))
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        self.write("day-006-c.md", post(6, None))
        selected = build_audio.select_posts(self.posts)
        self.assertEqual([s.filename for s in selected], ["day-005.mp3"])
        self.assertEqual(selected[0].url_day, 5)

    def test_malformed_local_audio_url_fails(self):
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/five.mp3"))
        with self.assertRaises(build_audio.BuildAudioError):
            build_audio.select_posts(self.posts)

    def test_renders_reading_locked_text_and_copies_to_out(self):
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        renderer = FakeRenderer()
        built = build_audio.build_audio(self.posts, self.cache, self.out, renderer)
        self.assertEqual(built, [self.out / "day-005.mp3"])
        # Ruby becomes its reading; the Chinese translation is not spoken.
        self.assertEqual(renderer.calls, ["きょうもわらった。"])
        self.assertTrue((self.out / "day-005.mp3").stat().st_size > 0)
        self.assertTrue((self.cache / "day-005.mp3.sha256").is_file())
        # Sidecar is deployed next to the mp3 for the next build's
        # live-site reuse.
        self.assertEqual(
            (self.out / "day-005.mp3.sha256").read_text(encoding="utf-8"),
            (self.cache / "day-005.mp3.sha256").read_text(encoding="utf-8"))

    def test_cache_reuse_skips_render_until_spoken_text_changes(self):
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        first = FakeRenderer()
        build_audio.build_audio(self.posts, self.cache, self.out, first)
        self.assertEqual(len(first.calls), 1)

        second = FakeRenderer()
        build_audio.build_audio(self.posts, self.cache, self.out, second)
        self.assertEqual(second.calls, [])  # sidecar hash matches: reused

        self.write("day-005-b.md", post(
            5, "/jasdoit-daily/audio/day-005.mp3",
            body="<ruby>明日<rp>（</rp><rt>あした</rt><rp>）</rp></ruby>も笑う。"))
        third = FakeRenderer()
        build_audio.build_audio(self.posts, self.cache, self.out, third)
        self.assertEqual(len(third.calls), 1)  # changed text re-renders

    def test_render_failure_retries_once_then_fails(self):
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        renderer = FakeRenderer(fail=True)
        with self.assertRaises(build_audio.BuildAudioError):
            build_audio.build_audio(self.posts, self.cache, self.out, renderer)
        self.assertEqual(len(renderer.calls), 2)
        self.assertFalse((self.out / "day-005.mp3").exists())

    def test_day_mismatch_between_front_matter_and_url_fails(self):
        self.write("day-005-b.md", post(6, "/jasdoit-daily/audio/day-005.mp3"))
        with self.assertRaises(build_audio.BuildAudioError):
            build_audio.build_audio(self.posts, self.cache, self.out, FakeRenderer())

    def live_env(self):
        env = mock.patch.dict(
            os.environ,
            {"BUILD_AUDIO_LIVE_BASE": "https://live.example/audio"})
        env.start()
        self.addCleanup(env.stop)
        # setUp disabled live reuse; re-enable for this test.
        os.environ.pop("BUILD_AUDIO_NO_LIVE_CACHE", None)

    def test_live_cache_hit_skips_render(self):
        self.live_env()
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        key = build_audio.cache_key("きょうもわらった。")
        live_mp3 = b"\xff\xfb\x90\x00" + b"live-frames"
        fetcher = FakeFetcher({
            "https://live.example/audio/day-005.mp3.sha256":
                (key + "\n").encode(),
            "https://live.example/audio/day-005.mp3": live_mp3,
        })
        renderer = FakeRenderer()
        built = build_audio.build_audio(
            self.posts, self.cache, self.out, renderer,
            live_fetcher=fetcher)
        self.assertEqual(renderer.calls, [])  # reused, not rendered
        self.assertEqual(built, [self.out / "day-005.mp3"])
        self.assertEqual((self.out / "day-005.mp3").read_bytes(), live_mp3)
        self.assertEqual(
            (self.out / "day-005.mp3.sha256").read_text(
                encoding="utf-8").strip(), key)
        self.assertEqual(fetcher.calls, [
            "https://live.example/audio/day-005.mp3.sha256",
            "https://live.example/audio/day-005.mp3"])

    def test_live_cache_hash_mismatch_renders_without_downloading_mp3(self):
        self.live_env()
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        fetcher = FakeFetcher({
            "https://live.example/audio/day-005.mp3.sha256": b"0" * 64,
            "https://live.example/audio/day-005.mp3": b"ID3-stale",
        })
        renderer = FakeRenderer()
        build_audio.build_audio(self.posts, self.cache, self.out, renderer,
                                live_fetcher=fetcher)
        self.assertEqual(len(renderer.calls), 1)
        # Only the sidecar was fetched; the stale mp3 was not.
        self.assertEqual(
            fetcher.calls,
            ["https://live.example/audio/day-005.mp3.sha256"])
        self.assertNotEqual((self.out / "day-005.mp3").read_bytes(),
                            b"ID3-stale")

    def test_live_cache_fetch_failure_falls_through_to_render(self):
        self.live_env()
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        fetcher = FakeFetcher({})  # everything 404s
        renderer = FakeRenderer()
        built = build_audio.build_audio(
            self.posts, self.cache, self.out, renderer,
            live_fetcher=fetcher)
        self.assertEqual(len(renderer.calls), 1)
        self.assertTrue(built[0].stat().st_size > 0)

    def test_live_cache_invalid_mp3_falls_through_to_render(self):
        self.live_env()
        self.write("day-005-b.md", post(5, "/jasdoit-daily/audio/day-005.mp3"))
        key = build_audio.cache_key("きょうもわらった。")
        fetcher = FakeFetcher({
            "https://live.example/audio/day-005.mp3.sha256": key.encode(),
            "https://live.example/audio/day-005.mp3": b"<html>not audio",
        })
        renderer = FakeRenderer()
        build_audio.build_audio(self.posts, self.cache, self.out, renderer,
                                live_fetcher=fetcher)
        self.assertEqual(len(renderer.calls), 1)

    def test_main_returns_zero_with_nothing_selected(self):
        self.write("day-001-a.md", post(1, "https://pub.example.r2.dev/audio/day-001.mp3"))
        rc = build_audio.main(
            ["--posts-dir", str(self.posts), "--cache-dir", str(self.cache),
             "--out-dir", str(self.out)], renderer=FakeRenderer())
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()

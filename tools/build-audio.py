#!/usr/bin/env python3
"""Build-time audio for GitHub Pages: render each post's mp3 into public/.

Posts from Day 5 on carry a local front-matter audio_url such as
`/jasdoit-daily/audio/day-005.mp3`. The mp3 is not committed and does
not live on R2: `npm run build` runs this after `hexo generate` (the
existing pages.yml is unchanged; the GitHub App integration cannot
edit workflow files), so the file is generated into `public/audio/`
and deployed with the site. Day 1-4 keep their external R2 audio_url
and are skipped here.

Spoken text is the reading-locked extraction shared with the engine
(tools/loop_support.extract_spoken: ruby replaced by its <rt> reading),
rendered with loop_support.VOICE via edge-tts. edge-tts is bootstrapped
on demand: only when a render is actually needed and the package is
not importable, it is pip-installed into the repo-local `.audio-deps/`
directory. Zero selected posts, local cache hits and live-site reuse
never install anything.

Rendered files are kept in a cache directory with a spoken-text sha256
sidecar, and the sidecar is deployed next to the mp3. CI has no cache
step, so on a local cache miss the previous deploy is consulted first:
if the live site's `audio/day-NNN.mp3.sha256` matches the current
spoken text, its mp3 is downloaded and reused instead of re-rendering
every earlier article on each deploy. Any live-fetch or validation
failure falls through to rendering. Each render gets one retry,
renders to a temp file first, and any selected post that cannot render
fails the build loudly instead of shipping a page with a dead player.

Live reuse base URL defaults to the production site; override with
BUILD_AUDIO_LIVE_BASE, disable with BUILD_AUDIO_NO_LIVE_CACHE=1.

Usage:
    python tools/build-audio.py [--posts-dir DIR] [--cache-dir DIR]
                                [--out-dir DIR]

Defaults are repo-relative: source/_posts, .audio-cache, public/audio.
Exit codes: 0 built (including nothing to build), 1 failure.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import loop_support

REPO_ROOT = Path(__file__).resolve().parent.parent
# Local audio_url shape: site root prefix is optional in the check so a
# future root change only edits posts, but the file name is fixed.
LOCAL_AUDIO_RE = re.compile(r"^/(?:[^/]+/)?audio/(day-(\d{3})\.mp3)$")
AUDIO_URL_RE = re.compile(r"^audio_url:\s*(.+?)\s*$", re.M)
EDGE_TTS_REQUIREMENT = "edge-tts==7.3.1"
DEPS_DIR = REPO_ROOT / ".audio-deps"
LIVE_BASE_DEFAULT = "https://xfalcons.github.io/jasdoit-daily/audio"


class BuildAudioError(Exception):
    """A selected post could not be rendered or is inconsistent."""


@dataclass(frozen=True)
class SelectedPost:
    path: Path
    filename: str  # day-NNN.mp3, from the audio_url
    url_day: int


def front_matter_audio_url(post_text: str) -> str | None:
    lines = post_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    try:
        fm_end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return None
    m = AUDIO_URL_RE.search("\n".join(lines[1:fm_end]))
    if not m:
        return None
    return m.group(1).strip().strip("\"'") or None


def select_posts(posts_dir: Path) -> list[SelectedPost]:
    """Posts whose audio_url is a local /audio/day-NNN.mp3 path.

    External URLs (the Day 1-4 R2 objects) and posts without an
    audio_url are skipped. A local path that does not match the
    day-NNN.mp3 shape is an error: it would 404 on the site."""
    selected = []
    seen = {}
    for path in sorted(posts_dir.glob("*.md")):
        url = front_matter_audio_url(path.read_text(encoding="utf-8"))
        if not url or url.startswith(("http://", "https://", "//")):
            continue
        m = LOCAL_AUDIO_RE.match(url)
        if not m:
            raise BuildAudioError(
                f"{path.name}: local audio_url {url!r} does not match "
                "/jasdoit-daily/audio/day-NNN.mp3")
        filename, url_day = m.group(1), int(m.group(2))
        if filename in seen:
            raise BuildAudioError(
                f"{path.name}: audio file {filename} also claimed by {seen[filename]}")
        seen[filename] = path.name
        selected.append(SelectedPost(path, filename, url_day))
    return selected


def ensure_edge_tts():
    """Import edge_tts, bootstrapping it into .audio-deps/ if needed.

    Only called when a render is actually required, so builds with
    nothing to render never pip-install anything."""
    try:
        import edge_tts
        return edge_tts
    except ImportError:
        pass
    deps = str(DEPS_DIR)
    if deps not in sys.path:
        sys.path.insert(0, deps)
    try:
        import edge_tts
        return edge_tts
    except ImportError:
        pass
    print(f"build-audio: installing {EDGE_TTS_REQUIREMENT} into {DEPS_DIR}",
          file=sys.stderr)
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install",
         "--disable-pip-version-check", "--target", deps,
         EDGE_TTS_REQUIREMENT])
    if proc.returncode != 0:
        raise BuildAudioError(
            f"pip install {EDGE_TTS_REQUIREMENT} failed "
            f"(exit {proc.returncode})")
    importlib.invalidate_caches()
    try:
        import edge_tts
        return edge_tts
    except ImportError as exc:
        raise BuildAudioError(
            f"edge_tts still not importable after install: {exc}") from exc


def render_with_edge_tts(spoken: str, out: Path) -> None:
    edge_tts = ensure_edge_tts()

    # edge-tts does not pick the proxy up from the environment for its
    # websocket; pass it explicitly. Unset in CI, where it connects
    # directly. (Its TLS context is certifi-based, so a MITM proxy CA
    # in SSL_CERT_FILE is not honored; that only affects local runs
    # behind such a proxy, not GitHub Actions.)
    proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
             or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))
    asyncio.run(edge_tts.Communicate(
        spoken, loop_support.VOICE, proxy=proxy,
        connect_timeout=20, receive_timeout=180).save(str(out)))


def live_base_url() -> str | None:
    if os.environ.get("BUILD_AUDIO_NO_LIVE_CACHE") == "1":
        return None
    base = os.environ.get("BUILD_AUDIO_LIVE_BASE", LIVE_BASE_DEFAULT)
    return base.rstrip("/") or None


def fetch_bytes(url: str, timeout: float = 20) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "jasdoit-daily build-audio"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def plausible_mp3(data: bytes) -> bool:
    if len(data) < 3:
        return False
    if data.startswith(b"ID3"):
        return True
    # MPEG audio frame sync: 11 set bits at the start of a frame.
    return data[0] == 0xFF and (data[1] & 0xE0) == 0xE0


def try_live_cache(post: SelectedPost, key: str, cache_dir: Path,
                   fetcher=None) -> bool:
    """Reuse the previous deploy's mp3 when its deployed sidecar hash
    matches the current spoken text. Any failure returns False so the
    caller renders instead; this never fails the build by itself."""
    base = live_base_url()
    if base is None:
        return False
    fetcher = fetcher or fetch_bytes
    sidecar_url = f"{base}/{post.filename}.sha256"
    mp3_url = f"{base}/{post.filename}"
    try:
        live_key = fetcher(sidecar_url).decode("utf-8").strip()
        if live_key != key:
            print(f"build-audio: {post.filename} live sidecar hash "
                  "differs; rendering", file=sys.stderr)
            return False
        data = fetcher(mp3_url)
        if not plausible_mp3(data):
            print(f"build-audio: {post.filename} live mp3 failed "
                  "validation; rendering", file=sys.stderr)
            return False
    except Exception as exc:
        print(f"build-audio: {post.filename} live cache unavailable "
              f"({exc}); rendering", file=sys.stderr)
        return False
    mp3 = cache_dir / post.filename
    tmp = cache_dir / (post.filename + ".live.tmp.mp3")
    tmp.write_bytes(data)
    os.replace(tmp, mp3)
    (cache_dir / (post.filename + ".sha256")).write_text(
        key + "\n", encoding="utf-8")
    return True


def cache_key(spoken: str) -> str:
    # Voice is part of the key so a voice change re-renders everything.
    return loop_support.sha256_hex(loop_support.VOICE + "\n" + spoken)


def ensure_cached(post: SelectedPost, spoken: str, cache_dir: Path, renderer,
                  live_fetcher=None) -> tuple[Path, bool]:
    """(cached mp3, reused?). Reuses the local cache, then the live
    site's deployed mp3, and only then renders via
    `renderer(spoken, out)` with one retry."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    mp3 = cache_dir / post.filename
    sidecar = cache_dir / (post.filename + ".sha256")
    key = cache_key(spoken)
    if (mp3.is_file() and mp3.stat().st_size > 0 and sidecar.is_file()
            and sidecar.read_text(encoding="utf-8").strip() == key):
        return mp3, True
    if try_live_cache(post, key, cache_dir, fetcher=live_fetcher):
        return mp3, True
    tmp = cache_dir / (post.filename + ".tmp.mp3")
    last_exc = None
    for attempt in (1, 2):
        try:
            tmp.unlink(missing_ok=True)
            renderer(spoken, tmp)
            if not tmp.is_file() or tmp.stat().st_size == 0:
                raise BuildAudioError("renderer produced no audio")
            os.replace(tmp, mp3)
            sidecar.write_text(key + "\n", encoding="utf-8")
            return mp3, False
        except Exception as exc:  # retry once, then fail the build
            last_exc = exc
            print(f"build-audio: {post.path.name} render attempt {attempt} "
                  f"failed: {exc}", file=sys.stderr)
    tmp.unlink(missing_ok=True)
    raise BuildAudioError(f"{post.path.name}: render failed after retry: {last_exc}")


def build_audio(posts_dir: Path, cache_dir: Path, out_dir: Path,
                renderer=None, live_fetcher=None) -> list[Path]:
    """Render/copy every selected post's mp3 into out_dir."""
    renderer = renderer or render_with_edge_tts
    built = []
    for post in select_posts(posts_dir):
        try:
            result = loop_support.extract_spoken(
                post.path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise BuildAudioError(f"{post.path.name}: {exc}") from exc
        if result.day != post.url_day:
            raise BuildAudioError(
                f"{post.path.name}: front-matter day {result.day} does not "
                f"match audio_url day {post.url_day}")
        if result.unannotated_kanji:
            print(f"build-audio: {post.path.name}: UNANNOTATED KANJI "
                  f"(TTS still guesses): {''.join(result.unannotated_kanji)}",
                  file=sys.stderr)
        cached, reused = ensure_cached(
            post, result.spoken, cache_dir, renderer,
            live_fetcher=live_fetcher)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / post.filename
        shutil.copyfile(cached, out)
        # Deploy the sidecar next to the mp3 so the next build (which
        # starts with an empty cache in CI) can reuse this file.
        shutil.copyfile(cache_dir / (post.filename + ".sha256"),
                        out_dir / (post.filename + ".sha256"))
        print(f"build-audio: {'reused' if reused else 'rendered'} "
              f"{post.filename} ({out.stat().st_size} bytes)")
        built.append(out)
    return built


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Render local-audio posts' mp3s into the built site")
    parser.add_argument("--posts-dir", type=Path,
                        default=REPO_ROOT / "source" / "_posts")
    parser.add_argument("--cache-dir", type=Path,
                        default=REPO_ROOT / ".audio-cache")
    parser.add_argument("--out-dir", type=Path,
                        default=REPO_ROOT / "public" / "audio")
    return parser.parse_args(argv)


def main(argv=None, renderer=None) -> int:
    args = parse_args(argv)
    if not args.posts_dir.is_dir():
        print(f"build-audio: posts dir not found: {args.posts_dir}", file=sys.stderr)
        return 1
    try:
        built = build_audio(args.posts_dir, args.cache_dir, args.out_dir,
                            renderer=renderer)
    except (BuildAudioError, OSError) as exc:
        print(f"build-audio: FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"build-audio: {len(built)} mp3(s) in {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

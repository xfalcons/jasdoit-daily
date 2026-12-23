"""Shared helpers for the daily-loop engine tools.

Owns the .env loader (real environment variables win over .env values),
the R2 audio key/URL builder (one function, spec section 4), the
gate-aligned spoken-text extractor (amendment 18), theme-table parsing,
and the model-vendor preflight (amendment 16). Stage policy lives in
daily-loop.py only; nothing here imports a stage tool's policy.
"""
from __future__ import annotations

import hashlib
import html
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

R2_PREFIX = "audio/"
VOICE = "ja-JP-NanamiNeural"
ANCHOR_RE = re.compile(r"Day\s*1\s*=\s*(\d{4})-(\d{2})-(\d{2})")
# Schedule anchors written in the theme table, e.g. "Day 1 = 2026-12-07"
# and, after the 2026-12 pause, "Day 5 = 2026-12-25". Only the first
# occurrence of each day counts, so later prose cannot move an anchor.
SCHEDULE_ANCHOR_RE = re.compile(r"Day\s*(\d{1,3})\s*=\s*(\d{4})-(\d{2})-(\d{2})")
DAY_FM_RE = re.compile(r"^day:\s*(\d+)\s*$", re.M)


class EmptySpokenText(ValueError):
    pass


def load_dotenv(repo_root: Path) -> None:
    """Populate os.environ from <repo_root>/.env without overwriting real
    environment variables; never prints or logs values."""
    path = repo_root / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.strip().strip("\"'")
        # Empty values stay unset so callers' `or DEFAULT` resolution wins.
        if key and value and key not in os.environ:
            os.environ[key] = value


def audio_key(day: int) -> str:
    return f"{R2_PREFIX}day-{day:03d}.mp3"


def public_audio_url(base: str | None, day: int) -> str | None:
    if not base:
        return None
    return base.rstrip("/") + "/" + audio_key(day)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
THINK_BLOCK_RE = re.compile(r"^\s*<think>.*?</think>\s*", re.S)


def chat_endpoint(env) -> tuple[str, int]:
    """(url, timeout seconds) for stage model calls. LLM_API_URL points them at
    any OpenAI-compatible server, such as a local Ollama for offline runs; a
    local model generates far slower, so it gets most of the 1200 s stage budget."""
    url = (env.get("LLM_API_URL") or "").strip()
    return (url, 1100) if url else (OPENROUTER_URL, 240)


CLI_SYSTEM = "You are a plain text-completion backend. Use no tools. Output only what the prompt asks for."


def _claude_argv(model, out):
    return ["claude", "-p", "--model", model, "--tools", "", "--setting-sources", "",
            "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
            "--system-prompt", CLI_SYSTEM]


def _codex_argv(model, out):
    argv = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-o", str(out)]
    return argv + ([] if model == "default" else ["-m", model]) + ["-"]


def _opencode_argv(model, out):
    model, _, variant = model.partition("@")
    return ["opencode", "run", "--pure", "-m", model, "--format", "json"] + (
        ["--variant", variant] if variant else [])


def _opencode_text(stdout: str) -> str:
    parts = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        part = event.get("part") or {}
        if event.get("type") == "step_finish" and part.get("reason") == "length":
            raise ValueError("opencode-cli hit the output limit; try a lower @variant")
        if event.get("type") == "text":
            parts.append(part.get("text") or "")
    return "".join(parts)


# Model slugs "<agent>-cli/<model>" run through a locally signed-in agent CLI
# instead of an HTTP API, prompt on stdin: (argv builder, answer reader).
CLI_AGENTS = {
    "claude-cli": (_claude_argv, lambda stdout, out: stdout),
    "codex-cli": (_codex_argv,
                  lambda stdout, out: out.read_text(encoding="utf-8") if out.exists() else ""),
    "opencode-cli": (_opencode_argv, lambda stdout, out: _opencode_text(stdout)),
}


def cli_agent(model_slug: str) -> str | None:
    vendor = vendor_of(model_slug or "")
    return vendor if vendor in CLI_AGENTS else None


def cli_complete(model_slug: str, prompt: str, timeout: int = 1100) -> str:
    """Run one prompt through a local agent CLI from an empty directory, so no
    repo instructions leak into the call. Failures raise OSError or ValueError,
    the same controlled transport errors as the HTTP path."""
    agent = cli_agent(model_slug)
    build, read = CLI_AGENTS[agent]
    model = model_slug.split("/", 1)[1]
    with tempfile.TemporaryDirectory(prefix="loop-cli-") as cwd:
        out = Path(cwd) / "answer.txt"
        try:
            proc = subprocess.run(build(model, out), input=prompt, cwd=cwd,
                                  capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"{agent} timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise OSError(f"{agent} exited {proc.returncode}: {proc.stderr.strip()[-400:]}")
        content = read(proc.stdout, out)
    content = THINK_BLOCK_RE.sub("", content)
    if not content.strip():
        raise ValueError(f"{agent} returned no answer")
    return content


def model_label(model_slug: str) -> str:
    return model_slug if cli_agent(model_slug) else f"{model_slug}@openrouter"


def completion_content(payload: object) -> str:
    """Validate an OpenRouter completion payload's shape and return its text.
    Every malformation (no choices, wrong types, empty content) raises
    ValueError so callers map it to the controlled transport exit."""
    if not isinstance(payload, dict):
        raise ValueError("completion response is not a JSON object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("completion response has no choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        # Local reasoning models can inline their reasoning ahead of the answer.
        content = THINK_BLOCK_RE.sub("", content)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty completion content")
    return content


def print_meta(payload: dict) -> None:
    print("META " + json.dumps(payload, ensure_ascii=False, sort_keys=True))


def parse_meta_line(line: str) -> dict | None:
    if not line.startswith("META "):
        return None
    try:
        return json.loads(line[len("META "):])
    except json.JSONDecodeError:
        return None


def vendor_of(model_slug: str) -> str | None:
    if "/" not in model_slug:
        return None
    head = model_slug.split("/", 1)[0].strip()
    return head or None


def vendors_distinct(gen_slug: str, verify_slug: str) -> bool:
    gen, verify = vendor_of(gen_slug), vendor_of(verify_slug)
    return gen is not None and verify is not None and gen != verify


@dataclass(frozen=True)
class ThemeRow:
    day: int
    title_ja: str
    focus: str


DAY_TABLE_HEADER_RE = re.compile(r"^\|\s*Day\s*\|\s*日文標題\s*\|\s*內容重點[^|]*\|\s*$")


def parse_theme_row(theme_text: str, day: int) -> ThemeRow | None:
    """The per-day row `| N | 日文標題 | 內容重點 |`, read only from tables
    under a `| Day | 日文標題 | 內容重點 |` header so other numbered tables
    (rotation order, phase overview) never match. Unfilled phases have no
    row for the day, which select reads as theme_row_missing."""
    in_day_table = False
    for line in theme_text.splitlines():
        if DAY_TABLE_HEADER_RE.match(line):
            in_day_table = True
            continue
        if not line.startswith("|"):
            in_day_table = False
            continue
        if not in_day_table:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 3 or cells[0] != str(day):
            continue
        title_ja, focus = cells[1], cells[2]
        if not title_ja or not focus or "待填" in title_ja + focus:
            return None
        return ThemeRow(day, title_ja, focus)
    return None


def theme_anchor(theme_text: str) -> tuple[int, int, int]:
    m = ANCHOR_RE.search(theme_text)
    if not m:
        raise ValueError("no 'Day 1 = YYYY-MM-DD' anchor in the theme table")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def theme_anchors(theme_text: str) -> dict[int, date]:
    """All `Day N = YYYY-MM-DD` schedule anchors in the theme table.

    The series paused after Day 4, so the table carries two anchors:
    Day 1 (the original 2026-12-07 start, covering the published
    Day 1-4) and Day 5 (the 2026-12-25 resume). A table with only a
    Day 1 anchor keeps the old single-anchor behaviour."""
    anchors: dict[int, date] = {}
    for m in SCHEDULE_ANCHOR_RE.finditer(theme_text):
        day = int(m.group(1))
        if day not in anchors:
            anchors[day] = date(int(m.group(2)), int(m.group(3)), int(m.group(4)))
    if 1 not in anchors:
        raise ValueError("no 'Day 1 = YYYY-MM-DD' anchor in the theme table")
    ordered = sorted(anchors.items())
    for (prev_day, prev_date), (day, when) in zip(ordered, ordered[1:]):
        if when < prev_date + timedelta(days=day - prev_day):
            raise ValueError(
                f"schedule anchor Day {day} = {when} is before Day {prev_day} "
                f"anchor {prev_date} plus {day - prev_day} days; "
                "update or remove the stale anchor")
    return anchors


def date_of_day(day: int, anchors: dict[int, date]) -> date:
    """Publish date of a day: the latest anchor at or before it, plus
    the offset from that anchor day. Days before the resume anchor
    keep their original dates; the pause gap belongs to no day."""
    anchor_day = max((d for d in anchors if d <= day), default=None)
    if anchor_day is None:
        raise ValueError(f"no schedule anchor at or before day {day}")
    return anchors[anchor_day] + timedelta(days=day - anchor_day)


def day_of_date(when: date, anchors: dict[int, date]) -> int | None:
    """Inverse of date_of_day; None for dates before Day 1 and for
    dates inside a pause gap between two anchors."""
    ordered = sorted(anchors.items())
    for i, (anchor_day, anchor_date) in enumerate(ordered):
        if when < anchor_date:
            return None
        next_anchor = ordered[i + 1] if i + 1 < len(ordered) else None
        day = anchor_day + (when - anchor_date).days
        if next_anchor is None or day < next_anchor[0]:
            return day
        if when < next_anchor[1]:
            return None  # pause gap: no day is scheduled here
    return None


def phase_of_day(day: int) -> int:
    return (day - 1) // 10 + 1


def length_band(day: int) -> tuple[int, int]:
    if day <= 40:
        return 250, 300
    if day <= 70:
        return 300, 350
    return 350, 400


def level_of_day(day: int) -> str:
    """JLPT level a day's post targets: N3 for all 100 days (operator
    decision 2026-12-24; only the length band still grows)."""
    return "N3"


@dataclass(frozen=True)
class SpokenText:
    day: int
    spoken: str
    unannotated_kanji: list[str]


_GATE = None


def _gate():
    """gate-post.py loaded without running it; it is stdlib-only at import."""
    global _GATE
    if _GATE is None:
        path = Path(__file__).resolve().parent / "gate-post.py"
        spec = importlib.util.spec_from_file_location("gate_post_shared", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _GATE = module
    return _GATE


def extract_spoken(post_text: str) -> SpokenText:
    """Reading-locked spoken text of the 日文文章 section with the gate's own
    visibility rules (fences, comments, blockquotes and their lazy
    continuations, headings excluded), ruby replaced by its <rt> reading,
    HTML entities decoded, then the kanji the voice would still guess."""
    g = _gate()
    text = post_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("no opening --- for front-matter")
    try:
        fm_end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ValueError("no closing --- for front-matter")
    m = DAY_FM_RE.search("\n".join(lines[1:fm_end]))
    if not m:
        raise ValueError("no day: in front-matter")
    day = int(m.group(1))

    sections, _, _ = g.detect_sections(lines[fm_end + 1:], offset=fm_end + 1)
    japanese = [s for s in sections if s.kind == "japanese"]
    if len(japanese) != 1:
        raise ValueError(f"expected 1 日文文章 section, found {len(japanese)}")
    kept = [
        sl for sl in japanese[0].lines
        if (not sl.hidden and not sl.quoted and sl.text.strip()
            and not g.HEADING_LINE_RE.match(sl.text))
    ]
    spoken = html.unescape("\n".join(g.ruby_to_reading(sl.text) for sl in kept))
    if not spoken.strip():
        raise EmptySpokenText("spoken text is empty")
    return SpokenText(day, spoken, sorted(set(g.KANJI_RE.findall(spoken))))

#!/usr/bin/env python3
"""Stage 4 of the daily loop: deterministic rule QA over daily posts.

Usage:
    uv run --with fugashi --with unidic-lite --with jamdict --with jamdict_data \
           --with pykakasi python tools/gate-post.py POST [POST ...] [--json PATH]

Reads each post and its stage-3 annotation report (data/annotations/<stem>.json,
resolved from the tree the post lives in), runs the §3 rule QA, and prints one
summary per post plus totals. --json additionally writes one deterministic
batch artifact (UTF-8, sorted keys, no timestamps or absolute paths). The gate
never edits posts or annotations.

Gold regression: every invocation replays tools/annotate-post.py over the gold
corpus (day-001 through the highest contiguous day present in source/_posts
with a committed report) inside a temporary tree and compares the regenerated
reports with the baselines byte-identically.

Verdict vocabulary per aidd-docs/plans/agent-loop-design.md §3: PASS / FLAG /
FAIL. Deterministic scope only: the cross-model verifier and the N3 vocabulary
comparison are external inputs the orchestrator combines, listed in
required_external.

Exit codes: 0 PASS, 1 usage error, 2 FAIL, 3 FLAG, 4 execution error.
A completed run (0/2/3) emits the full verdict and artifact; 1/4 do not.

The gate itself is stdlib-only. Gold replay re-executes the stage-3 annotator
with this interpreter, so the invocation needs the stage-3 packages.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import IntEnum
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple, Sequence

RUBY_RE = re.compile(r"<ruby>(?P<surf>.*?)<rp>.*?</rp><rt>(?P<rt>.*?)</rt><rp>.*?</rp></ruby>")
RP_RE = re.compile(r"<rp>.*?</rp>")
TAG_RE = re.compile(r"<[^>]+>")
RT_SCRIPT = re.compile(r"[ぁ-ゖァ-ヶー]+")
KANJI_RE = re.compile("[㐀-鿿々\U00020000-\U000323af豈-﫿]")
COUNT_RE = re.compile("[㐀-鿿々\U00020000-\U000323af豈-﫿ぁ-ゖァ-ヺー]")
DAY_STEM_RE = re.compile(r"day-(\d{3})-([a-z0-9-]+)")
MORE_MARKER = "<!-- more -->"
THEME_RE = re.compile(r"Day\s*1\s*=\s*(\d{4})-(\d{2})-(\d{2})")
# Schedule anchors ("Day 1 = ...", "Day 5 = ..." after the 2026-12
# pause); mirrors loop_support.SCHEDULE_ANCHOR_RE.
SCHEDULE_ANCHOR_RE = re.compile(r"Day\s*(\d{1,3})\s*=\s*(\d{4})-(\d{2})-(\d{2})")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
LIST_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FENCE_RUN_RE = re.compile(r"^ {0,3}(`+|~+)")
HEADING_LINE_RE = re.compile(r"^#{1,6}\s")
PROMPT_RE = re.compile(r"^\d+\.\s")

REQUIRED_EXTERNAL = ["cross_model", "n3_vocabulary"]
CONSUMED_FIELDS = (
    "layout", "learning", "kind", "day", "phase", "date", "lang",
    "reading_title", "level",
)

HARD = "hard"
SOFT = "soft"

# The sole check inventory and severity ledger; §3 is the authority.
CHECKS = {
    "post.contract": HARD,
    "intro.structure": HARD,
    "sections.required": HARD,
    "sections.unrecognized": SOFT,
    "body.structure": HARD,
    "length.maximum": HARD,
    "length.target_minimum": SOFT,
    "ruby.structure": HARD,
    "ruby.coverage": HARD,
    "translations.paragraphs": HARD,
    "recitation.excerpt": HARD,
    "recitation.grammar": SOFT,
    "vocabulary.cards": HARD,
    "grammar.point": HARD,
    "writing.sunday": HARD,
    "footer.attribution": HARD,
    "annotation.present": HARD,
    "annotation.contract": HARD,
    "annotation.freshness": HARD,
    "annotation.divergent": HARD,
    "annotation.low_confidence": SOFT,
    "gold.regression": HARD,
}


class ExitCode(IntEnum):
    PASS = 0
    USAGE = 1
    FAIL = 2
    FLAG = 3
    EXECUTION = 4


EXIT_OF_VERDICT = {"PASS": ExitCode.PASS, "FLAG": ExitCode.FLAG, "FAIL": ExitCode.FAIL}


class UsageError(Exception):
    pass


class ExecutionError(Exception):
    pass


def ev(kind: str, detail: str, **fields) -> dict:
    item = {"kind": kind, "detail": detail}
    item.update(fields)
    return item


def satisfied(check: str, *evidence) -> dict:
    return {"check": check, "severity": CHECKS[check], "state": "satisfied", "evidence": list(evidence)}


def issue(check: str, *evidence) -> dict:
    return {"check": check, "severity": CHECKS[check], "state": "issue", "evidence": list(evidence)}


def blocked(check: str, because: str) -> dict:
    return {"check": check, "severity": CHECKS[check], "state": "blocked", "because": because, "evidence": []}


def na(check: str, reason: str) -> dict:
    return {"check": check, "severity": CHECKS[check], "state": "not_applicable", "reason": reason, "evidence": []}


def reduce_verdict(results: Sequence[dict]) -> str:
    failed = [r for r in results if r["state"] == "issue"]
    if any(r["severity"] == HARD for r in failed):
        return "FAIL"
    if failed:
        return "FLAG"
    return "PASS"


RECITATION_BAND = (60, 100)  # reading-locked characters: two or three sentences to memorize
LENGTH_MAX_TOLERANCE_PCT = 10  # operator decision 2026-11-23: day-020 live run died at 305/300; gate passes up to this percent over the band maximum


# Mirrors loop_support.length_band, level_of_day and the schedule-anchor
# date mapping; tests assert they agree.
def length_band(day: int) -> tuple[int, int]:
    if day <= 40:
        return 250, 300
    if day <= 70:
        return 300, 350
    return 350, 400


def level_of_day(day: int) -> str:
    """JLPT level a day's post targets: N3 for all 100 days."""
    return "N3"


def parse_theme_anchors(theme_text: str) -> dict:
    """All `Day N = YYYY-MM-DD` anchors; first occurrence of each day."""
    anchors = {}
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


def date_of_day(day: int, anchors) -> date:
    """Publish date of a day from the latest anchor at or before it.
    `anchors` may be a plain date (single Day 1 anchor, old callers)."""
    if isinstance(anchors, date):
        anchors = {1: anchors}
    anchor_day = max((d for d in anchors if d <= day), default=None)
    if anchor_day is None:
        raise ValueError(f"no schedule anchor at or before day {day}")
    return anchors[anchor_day] + timedelta(days=day - anchor_day)


# --- post parsing -----------------------------------------------------------


@dataclass
class Post:
    stem: str
    day: int
    raw: bytes
    text: str
    lines: list  # body lines after front matter, split on \n only
    body_start: int  # 0-based index of lines[0] in the whole file, for absolute numbering
    scalars: dict
    fm_issues: list = field(default_factory=list)


def front_matter_value_issue(value: str):
    """Narrow YAML sanity for one consumed scalar; not a YAML parser."""
    if value[:1] in ("\"", "'") and (len(value) < 2 or not value.endswith(value[0])):
        return "unbalanced quotes"
    if value[:1] == "[" and not value.endswith("]"):
        return "unclosed flow sequence"
    if value[:1] == "{" and not value.endswith("}"):
        return "unclosed flow mapping"
    return None


def parse_front_matter(text: str) -> tuple:
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("no opening --- for front-matter")
    try:
        fm_end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ValueError("no closing --- for front-matter")
    key_re = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")
    scalars: dict = {}
    issues: list = []
    for no, line in enumerate(lines[1:fm_end], start=2):
        m = key_re.match(line)
        if not m:
            if ":" in line:
                issues.append(f"L{no}: colon line is not a key: value pair: {line.strip()[:60]!r}")
            continue
        key, value = m.group(1), m.group(2).strip()
        if key not in CONSUMED_FIELDS:
            continue
        if key in scalars:
            raise ValueError(f"duplicate front-matter key: {key}")
        problem = front_matter_value_issue(value)
        if problem:
            issues.append(f"L{no}: {key}: {problem}")
        scalars[key] = value.strip("\"'")
    return scalars, fm_end + 1, issues


def load_post(path: Path) -> Post:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ExecutionError(f"cannot read post {path}: {exc}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UsageError(f"{path}: not UTF-8: {exc}")
    # The publishing side treats \n as the only line break; normalize the
    # other two spellings so U+2028 and friends cannot fabricate structure.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    try:
        scalars, body_start, fm_issues = parse_front_matter(text)
    except ValueError as exc:
        raise UsageError(f"{path}: {exc}")
    if scalars.get("kind") != "daily":
        raise UsageError(
            f"{path}: unsupported profile kind={scalars.get('kind')!r}; this gate handles kind: daily only"
        )
    m = DAY_STEM_RE.fullmatch(path.stem)
    if not m:
        raise UsageError(f"{path}: stem does not match day-NNN-<slug>")
    return Post(
        stem=path.stem,
        day=int(m.group(1)),
        raw=raw,
        text=text,
        lines=text.split("\n")[body_start:],
        body_start=body_start,
        scalars=scalars,
        fm_issues=fm_issues,
    )


def contract_issues(post: Post, anchor) -> tuple:
    issues = [ev("observation", d) for d in post.fm_issues]
    day = None

    def mismatch(field, expected, observed):
        issues.append(ev("observation", f"{field}: expected {expected!r}, observed {observed!r}",
                         field=field, expected=expected, observed=observed))

    scalars = post.scalars
    if scalars.get("layout") != "post":
        mismatch("layout", "post", scalars.get("layout"))
    if scalars.get("learning") != "true":
        mismatch("learning", "true", scalars.get("learning"))
    if scalars.get("lang") != "zh-TW":
        mismatch("lang", "zh-TW", scalars.get("lang"))
    if not scalars.get("reading_title"):
        mismatch("reading_title", "<nonempty>", scalars.get("reading_title"))

    raw_day = scalars.get("day")
    try:
        fm_day = int(raw_day)
    except (TypeError, ValueError):
        fm_day = None
    if fm_day is None or not 1 <= fm_day <= 100:
        issues.append(ev("observation", f"day: expected 1-100, observed {raw_day!r}",
                         field="day", expected="1-100", observed=raw_day))
    elif fm_day != post.day:
        issues.append(ev("observation", f"day: expected {post.day} (filename), observed {fm_day}",
                         field="day", expected=post.day, observed=fm_day))
    else:
        day = fm_day

    raw_phase = scalars.get("phase")
    try:
        phase = int(raw_phase)
    except (TypeError, ValueError):
        phase = None
    if phase is None or not 1 <= phase <= 10:
        issues.append(ev("observation", f"phase: expected integer 1-10, observed {raw_phase!r}",
                         field="phase", expected="integer 1-10", observed=raw_phase))

    level = scalars.get("level")
    if day is not None:
        if level != level_of_day(day):
            mismatch("level", level_of_day(day), level)
    elif not level:
        mismatch("level", "<nonempty>", level)

    expected_date = date_of_day(day, anchor) if day is not None else None
    raw_dt = scalars.get("date")
    observed_date = None
    if raw_dt:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                observed_date = datetime.strptime(raw_dt, fmt).date()
                break
            except ValueError:
                continue
    if expected_date is None or observed_date != expected_date:
        issues.append(ev("observation",
                         f"date: expected {expected_date} (theme schedule anchors), observed {raw_dt!r}",
                         field="date", expected=str(expected_date), observed=raw_dt))
    return issues, day


# --- sections, blocks, spans -------------------------------------------------


class SourceLine(NamedTuple):
    no: int      # absolute 1-based line number
    text: str
    hidden: str  # "" when rendered; "fence" or "comment" when the site hides it
    quoted: bool # blockquote line or lazy continuation of one


def scan_source_lines(lines, offset: int = 0) -> list:
    """One pass of Markdown block context per line.

    A fence opens on a run of 3+ backticks or tildes and closes only on an
    equal-or-longer run of the same marker character. An HTML comment hides
    lines from its <!-- to the line containing -->. A nonblank line after a
    blockquote line continues that quote without repeating > (lazy
    continuation). Everything downstream reads visibility from this scan
    instead of re-deriving it."""
    out = []
    fence = None  # (marker char, opening run length)
    comment = False
    quoting = False
    for idx, text in enumerate(lines):
        no = offset + idx + 1
        if fence is not None:
            m = FENCE_RUN_RE.match(text)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= fence[1]:
                fence = None
            quoting = False
            out.append(SourceLine(no, text, "fence", False))
            continue
        if comment:
            if "-->" in text:
                comment = False
            quoting = False
            out.append(SourceLine(no, text, "comment", False))
            continue
        m = FENCE_OPEN_RE.match(text)
        if m:
            fence = (m.group(1)[0], len(m.group(1)))
            quoting = False
            out.append(SourceLine(no, text, "fence", False))
            continue
        stripped = text.lstrip()
        if stripped.startswith("<!--"):
            comment = "-->" not in text
            quoting = False
            out.append(SourceLine(no, text, "comment", False))
            continue
        if not text.strip():
            quoting = False
            out.append(SourceLine(no, text, "", False))
        elif stripped.startswith(">"):
            quoting = True
            out.append(SourceLine(no, text, "", True))
        else:
            out.append(SourceLine(no, text, "", quoting))
    return out


def unclosed_ruby(line: str) -> int:
    return line.count("<ruby") - line.count("</ruby>")


def ruby_to_reading(line: str) -> str:
    """Line with each ruby element replaced by its reading, leftover rp runs
    and other tags dropped, entities decoded. Hostile lines skip the ruby
    regex; their run already fails ruby.structure."""
    if unclosed_ruby(line) > 50:
        return TAG_RE.sub("", line)
    text = RUBY_RE.sub(lambda m: m.group("rt"), line)
    text = RP_RE.sub("", text)
    return TAG_RE.sub("", text)


def has_content(text: str) -> bool:
    """True when anything beyond whitespace and punctuation remains."""
    return bool(re.sub(r"[^\w]+", "", text))


def intro_prose_count(intro, marker_no) -> int:
    """Rendered, nonblank, non-heading, non-quote prose lines before the more
    marker. The marker line itself is an HTML comment, so it is not prose."""
    limit = marker_no if marker_no is not None else float("inf")
    return sum(
        1 for sl in intro
        if sl.no < limit and not sl.hidden and not sl.quoted
        and sl.text.strip() and not HEADING_LINE_RE.match(sl.text)
    )


@dataclass
class Section:
    kind: str
    heading_no: int
    heading: str
    lines: list  # SourceLine entries, in order


def classify_heading(label: str):
    if re.fullmatch(r"日文文章([:：].*)?", label):
        return "japanese"
    if label == "背誦段":
        return "recitation"
    if label == "重點單字":
        return "vocabulary"
    if label == "重點文法":
        return "grammar"
    if re.fullmatch(r"(週日寫作提示|寫作提示)([:：].*)?", label):
        return "writing"
    return "unrecognized"


def detect_sections(lines: Sequence[str], offset: int = 0):
    """Index H2 sections, more markers and intro over one block-context scan.
    Headings inside fences or HTML comments are content; the more marker is a
    single-line comment detected as a marker, never as prose."""
    sections: list = []
    intro: list = []
    more_markers: list = []
    current = None
    for sl in scan_source_lines(lines, offset):
        if not sl.hidden and sl.text.startswith("## "):
            label = re.sub(r"\s+#+\s*$", "", sl.text[3:].strip())
            current = Section(classify_heading(label), sl.no, label, [])
            sections.append(current)
            continue
        if sl.hidden == "comment" and sl.text.strip() == MORE_MARKER:
            more_markers.append(sl.no)
        if current is None:
            intro.append(sl)
        else:
            current.lines.append(sl)
    return sections, intro, more_markers


def split_blocks(section_lines: Sequence):
    """Split section content into blank-line-separated blocks.
    Each block: (kind, first_line_no, lines). kind: heading|quote|prose|other."""
    blocks = []
    acc: list = []
    first_no = None

    def flush():
        nonlocal acc, first_no
        if not acc:
            return
        head = acc[0].text
        if HEADING_LINE_RE.match(head):
            kind = "heading"
        elif head.lstrip().startswith(">"):
            kind = "quote"
        elif any(FENCE_OPEN_RE.match(sl.text) or LIST_LINE_RE.match(sl.text)
                 or sl.text.lstrip().startswith("|") for sl in acc):
            kind = "other"
        else:
            kind = "prose"
        blocks.append((kind, first_no, acc))
        acc = []
        first_no = None

    for sl in section_lines:
        if not sl.text.strip():
            flush()
            continue
        if first_no is None:
            first_no = sl.no
        acc.append(sl)
    flush()
    return blocks


class _SpanScanner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.spans = []
        self._open = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag == "span":
            d = dict(attrs)
            if d.get("lang") == "zh-Hant" and "data-translation" in d:
                self._open = True
                self._text = []

    def handle_data(self, data):
        if self._open:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "span" and self._open:
            self.spans.append("".join(self._text).strip())
            self._open = None


def translation_spans(quote_block_lines: Sequence):
    """Return the nonempty zh-Hant data-translation span texts of a blockquote block."""
    content = "\n".join(re.sub(r"^\s*>\s?", "", sl.text) for sl in quote_block_lines)
    scanner = _SpanScanner()
    scanner.feed(content)
    scanner.close()
    return [s for s in scanner.spans if s]


def recitation_result(japanese, recitation):
    """The 背誦段 is one paragraph copied verbatim (ruby markup included) from
    the 日文文章 prose, RECITATION_BAND characters long, followed by exactly
    one translation blockquote."""
    blocks = split_blocks(recitation.lines)
    evidence = []
    if [kind for kind, _, _ in blocks] != ["prose", "quote"]:
        evidence.append(ev("observation",
                           "expected one Japanese paragraph followed by one translation blockquote",
                           observed=[kind for kind, _, _ in blocks]))
        return issue("recitation.excerpt", *evidence)
    (_, no, prose_lines), (_, quote_no, quote_lines) = blocks
    if len(translation_spans(quote_lines)) != 1:
        evidence.append(ev("observation",
                           f"L{quote_no}: blockquote is not exactly one complete zh-Hant translation span",
                           line=quote_no))

    def squash(lines):
        return re.sub(r"\s+", "", "".join(sl.text for sl in lines))

    article = squash(sl for kind, _, block in split_blocks(japanese.lines) if kind == "prose" for sl in block)
    if squash(prose_lines) not in article:
        evidence.append(ev("observation",
                           f"L{no}: excerpt is not a verbatim passage of the 日文文章 (ruby included)",
                           line=no))
    minimum, maximum = RECITATION_BAND
    count = canonical_count(prose_lines)
    if not minimum <= count <= maximum:
        evidence.append(ev("length", f"{count} characters, expected {minimum}-{maximum}",
                           actual=count, minimum=minimum, maximum=maximum,
                           method="reading-locked-japanese-v1", line=no))
    return issue("recitation.excerpt", *evidence) if evidence else satisfied("recitation.excerpt")


# --- counting and ruby -------------------------------------------------------


GRAMMAR_QUOTE_MIN = 6


def corner_quotes(text: str) -> list:
    """Top-level 「…」 spans of text, nested quotes kept inside their parent."""
    quotes, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch == "「":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == "」" and depth:
            depth -= 1
            if depth == 0:
                quotes.append(text[start:i])
    return quotes


def spoken_key(text: str) -> str:
    return re.sub(r"[\s。]", "", ruby_to_reading(text))


def recitation_grammar_result(japanese, recitation, points):
    """Each grammar point's 用法說明 quotes its sentence from the 日文文章, and the
    背誦段 contains at least one of those sentences, so the passage a learner
    memorises drills the day's grammar. Compared in reading space."""
    article = spoken_key("".join(sl.text for kind, _, block in split_blocks(japanese.lines)
                                 if kind == "prose" for sl in block))
    excerpt = spoken_key("".join(sl.text for kind, _, block in split_blocks(recitation.lines)
                                 if kind == "prose" for sl in block))
    evidence, anchored = [], []
    for no, title, point_lines in points:
        usage = list_fields(point_lines).get("用法說明")
        text = "".join(sl.text for sl in usage[1]) if usage else ""
        keys = [k for k in map(spoken_key, corner_quotes(text))
                if len(k) >= GRAMMAR_QUOTE_MIN and k in article]
        if not keys:
            evidence.append(ev("observation",
                               f"L{no}: 用法說明 quotes no sentence of the 日文文章 for {ruby_to_reading(title)}",
                               line=no))
        anchored.append((title, keys))
    if not evidence and not any(k in excerpt for _, keys in anchored for k in keys):
        evidence.append(ev("observation",
                           "背誦段 contains none of the grammar points' quoted sentences",
                           grammar=[ruby_to_reading(t) for t, _ in anchored]))
    return issue("recitation.grammar", *evidence) if evidence else satisfied("recitation.grammar")


def canonical_count(section_lines: Sequence) -> int:
    """Reading-locked Japanese character count over rendered Japanese-section
    lines. Hidden blocks, blockquote translations (including lazy continuation),
    headings and punctuation contribute zero. HTML entities are decoded before
    counting because the site renders them as text."""
    chunks = []
    for sl in section_lines:
        if (sl.hidden or sl.quoted or not sl.text.strip()
                or HEADING_LINE_RE.match(sl.text)):
            continue
        if unclosed_ruby(sl.text) > 50:
            chunks.append(sl.text)
            continue
        # Order is load-bearing: substitute the <rt> reading for the whole ruby
        # element FIRST, then drop leftover <rp> runs, then strip other tags.
        # Removing <rp> first dismembers the RUBY_RE pattern and leaves bare bases.
        chunks.append(RUBY_RE.sub(lambda m: m.group("rt"), sl.text))
    text = RP_RE.sub("", "\n".join(chunks))
    text = TAG_RE.sub("", text)
    return len(COUNT_RE.findall(html.unescape(text)))


def ruby_structure_issues(post_lines: Sequence[str], offset: int = 0):
    issues = []
    for sl in scan_source_lines(post_lines, offset):
        line = sl.text
        if sl.hidden or ("<ruby" not in line and "</ruby>" not in line):
            continue
        if unclosed_ruby(line) > 50 or len(line) > 20000:
            issues.append(ev(
                "observation",
                f"L{sl.no}: ruby markup too dense or line too long to verify: {line.strip()[:60]}",
                line=sl.no, observed=line.strip()[:60]))
            continue
        matches = list(RUBY_RE.finditer(line))
        if line.count("<ruby") != len(matches) or line.count("</ruby>") != len(matches):
            issues.append(ev("observation", f"L{sl.no}: unbalanced ruby markup: {line.strip()[:60]}",
                             line=sl.no, observed=line.strip()[:60]))
            continue
        for m in matches:
            surface = re.sub(r"[ \t　]", "", m.group("surf"))
            rt = m.group("rt")
            if not surface or not rt or not RT_SCRIPT.fullmatch(rt):
                issues.append(ev("observation", f"L{sl.no}: invalid ruby element: {m.group(0)[:60]}",
                                 line=sl.no, observed=m.group(0)[:60]))
    return issues


def bare_kanji(section_lines: Sequence):
    out = []
    for sl in section_lines:
        if (sl.hidden or sl.quoted or not sl.text.strip()
                or HEADING_LINE_RE.match(sl.text)):
            continue
        if unclosed_ruby(sl.text) > 50:
            text = sl.text
        else:
            text = RUBY_RE.sub("", sl.text)
        text = RP_RE.sub("", text)
        text = TAG_RE.sub("", text)
        m = KANJI_RE.search(html.unescape(text))
        if m:
            out.append(ev("observation", f"L{sl.no}: bare kanji {m.group()} outside ruby coverage",
                          line=sl.no, character=m.group()))
    return out


def vocabulary_cards(section_lines: Sequence):
    """(line_no, title, card SourceLines) for each rendered H3 in the
    vocabulary section; fenced or commented-out H3s are not cards."""
    cards = []
    cur = None
    for sl in section_lines:
        if not sl.hidden and sl.text.startswith("### "):
            cur = (sl.no, re.sub(r"\s+#+\s*$", "", sl.text[4:].strip()), [])
            cards.append(cur)
        elif cur is not None:
            cur[2].append(sl)
    return cards


VOCAB_FIELDS = ("讀音", "解釋", "原句中的意思", "核心意思", "常見搭配／句型框架",
                "語感／語域", "自然例句", "造句模板", "回想題")
VERB_FIELDS = ("動詞分類", "辭書形")  # verbs carry both; other words neither
VOCAB_CARD_RANGE = (3, 5)
GRAMMAR_FIELDS = ("接續形式", "元素分解", "用法說明", "母語者語感", "例句", "相似／易混淆文法")
GRAMMAR_POINTS = 2
GRAMMAR_EXAMPLES = 3
FIELD_ITEM_RE = re.compile(r"^[-*+]\s+(.*)$")


def list_fields(lines: Sequence) -> dict:
    """label -> (line_no, [SourceLine...]) for each top-level list item of a
    card: `- 讀音：…` or `- **接續形式**` followed by nested lines. The label is
    the text before the first colon with bold markers dropped; the item's
    inline remainder and its nested lines are the field content."""
    fields: dict = {}
    current = None
    for sl in lines:
        if sl.hidden:
            continue
        m = FIELD_ITEM_RE.match(sl.text)
        if m:
            text = m.group(1).replace("**", "")
            parts = re.split(r"[：:]", text, maxsplit=1)
            label = parts[0].strip().replace("/", "／")
            rest = parts[1] if len(parts) > 1 else ""
            current = [sl.no, [SourceLine(sl.no, rest, sl.hidden, sl.quoted)]]
            fields.setdefault(label, current)
        elif HEADING_LINE_RE.match(sl.text):
            current = None
        elif current is not None and sl.text.strip():
            current[1].append(sl)
    return {label: (no, content) for label, (no, content) in fields.items()}


def example_has_pair(lines: Sequence) -> bool:
    """A Japanese sentence plus a nonempty zh-Hant translation span."""
    spans = translation_spans(lines)
    japanese = re.sub(r"<span[^>]*data-translation[^>]*>.*?</span>", "",
                      " ".join(sl.text for sl in lines))
    return any(has_content(s) for s in spans) and bool(re.search(r"[ぁ-ゖァ-ヶ一-鿿]", ruby_to_reading(japanese)))


def field_issues(no: int, what: str, fields: dict, required: Sequence[str],
                 example_fields: Sequence[str] = ()) -> list:
    issues = []
    for label in required:
        if label not in fields:
            issues.append(ev("observation", f"L{no}: {what} missing {label}", line=no, label=label))
            continue
        field_no, content = fields[label]
        if not has_content(ruby_to_reading(" ".join(sl.text for sl in content))):
            issues.append(ev("observation", f"L{field_no}: {what} {label} has no content",
                             line=field_no, label=label))
        elif label in example_fields and not example_has_pair(content):
            issues.append(ev("observation",
                             f"L{field_no}: {what} {label} needs a Japanese example and a translation span",
                             line=field_no, label=label))
    return issues


# --- annotation contract -----------------------------------------------------


VERDICT_SET = frozenset({"ok", "divergent", "low_confidence"})
SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _has_surrogate(obj) -> bool:
    if isinstance(obj, str):
        return bool(SURROGATE_RE.search(obj))
    if isinstance(obj, dict):
        return any(_has_surrogate(k) or _has_surrogate(v) for k, v in obj.items())
    if isinstance(obj, list):
        return any(_has_surrogate(v) for v in obj)
    return False


def decode_annotation(raw: bytes, post: Post):
    """Validate stage-3 schema 1 against this post. Returns (data, issues)."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [ev("observation", f"not valid UTF-8 JSON: {exc}")]
    issues = []

    def bad(detail, **fields):
        issues.append(ev("observation", detail, **fields))

    if not isinstance(data, dict):
        return None, [ev("observation", "report is not a JSON object")]
    if data.get("tool") != "annotate-post":
        bad(f"tool: expected 'annotate-post', observed {data.get('tool')!r}")
    schema = data.get("schema")
    if type(schema) is not int or schema != 1:
        bad(f"schema: expected 1, observed {schema!r}")
    if data.get("post") != post.stem:
        bad(f"post: expected {post.stem!r}, observed {data.get('post')!r}")
    ann_day = data.get("day")
    if type(ann_day) is not int or ann_day != post.day:
        bad(f"day: expected {post.day}, observed {ann_day!r}")
    sha = data.get("post_sha256")
    if not isinstance(sha, str) or not HASH_RE.fullmatch(sha):
        bad("post_sha256: expected 64 lowercase hex characters", observed=sha)

    counts = data.get("counts")
    count_keys = ("ruby", "regions", "ok", "ok_contextual", "ok_attested", "low_confidence", "divergent")
    if not isinstance(counts, dict) or any(type(counts.get(k)) is not int or counts.get(k) < 0 for k in count_keys):
        bad("counts: expected nonnegative integers for all shipped keys")
        counts = counts if isinstance(counts, dict) else {}
    else:
        if counts["ok"] != counts["ok_contextual"] + counts["ok_attested"]:
            bad("counts: ok != ok_contextual + ok_attested")

    findings = data.get("findings")
    if not isinstance(findings, list):
        bad("findings: expected a list")
        findings = []
    for i, f in enumerate(findings):
        if not isinstance(f, dict):
            bad(f"findings[{i}]: expected an object, observed {type(f).__name__}")
            continue
        if not {"line", "surface", "verdict", "reason"} <= set(f):
            bad(f"findings[{i}]: missing line/surface/verdict/reason")
            continue
        if type(f["line"]) is not int or f["line"] < 1:
            bad(f"findings[{i}].line: expected a positive integer, observed {f['line']!r}")
        if f.get("col") is not None and type(f.get("col")) is not int:
            bad(f"findings[{i}].col: expected an integer or null, observed {f['col']!r}")
        if not isinstance(f["surface"], str) or not f["surface"]:
            bad(f"findings[{i}].surface: expected a nonempty string, observed {f['surface']!r}")
        if f.get("rt") is not None and not isinstance(f.get("rt"), str):
            bad(f"findings[{i}].rt: expected a string or null, observed {f['rt']!r}")
        if f["verdict"] not in VERDICT_SET:
            bad(f"findings[{i}].verdict: expected one of {sorted(VERDICT_SET)}, observed {f['verdict']!r}")
        if not isinstance(f["reason"], str) or not f["reason"].strip():
            bad(f"findings[{i}].reason: expected a nonempty string, observed {f['reason']!r}")

    if _has_surrogate(data):
        bad("report contains lone surrogate code points that cannot serialize to UTF-8")

    if isinstance(counts, dict) and all(type(counts.get(k)) is int for k in ("divergent", "low_confidence")):
        has_divergent = any(isinstance(f, dict) and f.get("verdict") == "divergent" for f in findings)
        has_low = any(isinstance(f, dict) and f.get("verdict") == "low_confidence" for f in findings)
        if counts["divergent"] > 0 and not has_divergent:
            bad("counts.divergent > 0 but no divergent finding present")
        if has_divergent and counts["divergent"] == 0:
            bad("divergent finding present but counts.divergent is 0")
        if counts["low_confidence"] > 0 and not has_low:
            bad("counts.low_confidence > 0 but no low_confidence finding present")
        if has_low and counts["low_confidence"] == 0:
            bad("low_confidence finding present but counts.low_confidence is 0")
        if counts.get("ruby") == 0 and "<ruby" in "\n".join(post.lines):
            bad("counts.ruby is 0 but the post body contains ruby markup")
    if issues:
        return None, issues
    return data, []


def finding_detail(f: dict) -> str:
    at = f"@{f['col']}" if isinstance(f.get("col"), int) else ""
    rt = f.get("rt") if f.get("rt") is not None else "-"
    return f"L{f.get('line')} plain{at} {f.get('surface')} rt={rt}; {f.get('reason')}"


# --- gold corpus ---------------------------------------------------------------


@dataclass
class GoldMember:
    stem: str
    post_path: Path
    ann_path: Path
    post_bytes: bytes
    ann_bytes: bytes


def assemble_gold(repo_root: Path):
    """Membership is the contiguous day-001..N set actually present in the tree."""
    by_day: dict = {}
    ann_dir = repo_root / "data" / "annotations"
    for p in sorted((repo_root / "source" / "_posts").glob("day-*.md")):
        m = DAY_STEM_RE.fullmatch(p.stem)
        if m:
            by_day.setdefault(int(m.group(1)), []).append(p)
    members = []
    day = 1
    while day in by_day:
        group = by_day[day]
        if len(group) != 1:
            return None, [ev("observation",
                             f"day {day:03d}: {len(group)} daily posts in source/_posts",
                             day=day)]
        post_path = group[0]
        ann_path = ann_dir / f"{post_path.stem}.json"
        if not ann_path.is_file():
            return None, [ev("observation",
                             f"day {day:03d}: missing baseline report {ann_path.relative_to(repo_root)}",
                             day=day)]
        try:
            members.append(GoldMember(post_path.stem, post_path, ann_path,
                                      post_path.read_bytes(), ann_path.read_bytes()))
        except OSError as exc:
            raise ExecutionError(f"cannot read gold member {post_path.stem}: {exc}")
        day += 1
    if not members:
        return None, [ev("observation", "no gold corpus: source/_posts has no day-001 post")]
    return members, []


def corpus_digest(annotator_bytes: bytes, members: Sequence[GoldMember]) -> str:
    h = hashlib.sha256()
    h.update(b"gate-gold-v1\n")
    h.update(hashlib.sha256(annotator_bytes).hexdigest().encode())
    for m in sorted(members, key=lambda m: m.stem):
        h.update(m.stem.encode())
        h.update(hashlib.sha256(m.post_bytes).hexdigest().encode())
        h.update(hashlib.sha256(m.ann_bytes).hexdigest().encode())
    return h.hexdigest()


def replay_gold(annotator_bytes: bytes, members: Sequence[GoldMember]):
    """Re-run stage 3 in a throwaway tree; compare report bytes exactly.
    A replay that fails to complete (annotator crash, timeout, missing
    generated report) is an execution error, never a gold regression."""
    try:
        with tempfile.TemporaryDirectory(prefix="gate-gold-") as tmpname:
            tmp = Path(tmpname)
            (tmp / "tools").mkdir()
            (tmp / "source" / "_posts").mkdir(parents=True)
            (tmp / "tools" / "annotate-post.py").write_bytes(annotator_bytes)
            post_args = []
            for m in members:
                dest = tmp / "source" / "_posts" / m.post_path.name
                dest.write_bytes(m.post_bytes)
                post_args.append(str(dest))
            try:
                proc = subprocess.run(
                    [sys.executable, str(tmp / "tools" / "annotate-post.py")] + post_args,
                    capture_output=True,
                    timeout=600,
                )
            except subprocess.TimeoutExpired as exc:
                raise ExecutionError(f"gold replay annotator timed out after 600s: {exc}")
            # 0 all ok, 2 divergent, 3 low-confidence: all completed stage-3 runs.
            if proc.returncode not in (0, 2, 3):
                tail = proc.stderr.decode("utf-8", errors="replace")[-800:]
                raise ExecutionError(
                    f"gold replay annotator exited {proc.returncode} (expected 0/2/3): {tail}"
                )
            issues = []
            for m in members:
                generated = tmp / "data" / "annotations" / f"{m.stem}.json"
                if not generated.is_file():
                    raise ExecutionError(f"gold replay produced no report for {m.stem}; stage 3 did not complete")
                observed = generated.read_bytes()
                if observed != m.ann_bytes:
                    issues.append(ev(
                        "hash",
                        f"{m.stem}: baseline {hashlib.sha256(m.ann_bytes).hexdigest()[:12]}... "
                        f"!= replayed {hashlib.sha256(observed).hexdigest()[:12]}...",
                        member=m.stem,
                        expected_sha256=hashlib.sha256(m.ann_bytes).hexdigest(),
                        observed_sha256=hashlib.sha256(observed).hexdigest(),
                    ))
    except OSError as exc:
        raise ExecutionError(f"gold replay failed: {exc}")
    return issues


# --- post evaluation ----------------------------------------------------------


def evaluate_post(post: Post, ann_path: Path, anchor, gold_issues: Sequence[dict]) -> dict:
    results = {}

    contract, day = contract_issues(post, anchor)
    results["post.contract"] = (
        issue("post.contract", *contract) if contract else satisfied("post.contract")
    )

    sections, intro, more_markers = detect_sections(post.lines, offset=post.body_start)
    by_kind: dict = {}
    for s in sections:
        by_kind.setdefault(s.kind, []).append(s)

    first_h2 = sections[0].heading_no if sections else None
    intro_ok = True
    intro_evidence = []
    if len(more_markers) != 1:
        intro_ok = False
        intro_evidence.append(ev("observation", f"expected 1 {MORE_MARKER}, observed {len(more_markers)}",
                                 observed=len(more_markers)))
    elif first_h2 is None or more_markers[0] > first_h2:
        intro_ok = False
        at = more_markers[0]
        intro_evidence.append(ev("observation", f"{MORE_MARKER} at L{at} is not before the first section",
                                 line=at))
    if intro_prose_count(intro, more_markers[0] if more_markers else None) < 1:
        intro_ok = False
        intro_evidence.append(ev("observation", "no prose paragraph before the more marker"))
    results["intro.structure"] = (
        issue("intro.structure", *intro_evidence) if not intro_ok else satisfied("intro.structure")
    )

    order = ["japanese", "recitation", "vocabulary", "grammar"]
    section_evidence = []
    for kind, label in (("japanese", "日文文章"), ("recitation", "背誦段"),
                        ("vocabulary", "重點單字"), ("grammar", "重點文法")):
        found = by_kind.get(kind, [])
        if not found:
            section_evidence.append(ev("observation", f"missing ## {label} section"))
        elif len(found) > 1:
            at = ", ".join(f"L{s.heading_no}" for s in found)
            section_evidence.append(ev("observation", f"{len(found)} ## {label} sections ({at})",
                                       lines=[s.heading_no for s in found]))
    if all(len(by_kind.get(k, [])) == 1 for k in order):
        positions = [by_kind[k][0].heading_no for k in order]
        if positions != sorted(positions):
            section_evidence.append(ev("observation", "required sections out of template order"))
    results["sections.required"] = (
        issue("sections.required", *section_evidence) if section_evidence else satisfied("sections.required")
    )

    unknown = by_kind.get("unrecognized", [])
    results["sections.unrecognized"] = (
        issue("sections.unrecognized", *[
            ev("observation", f'unrecognized H2 "{s.heading}" at L{s.heading_no}', line=s.heading_no)
            for s in unknown
        ]) if unknown else satisfied("sections.unrecognized")
    )

    japanese = by_kind.get("japanese", [None])[0]
    if japanese is None:
        for check in ("body.structure", "length.maximum", "length.target_minimum",
                      "translations.paragraphs", "ruby.coverage"):
            results[check] = blocked(check, "sections.required")
    else:
        blocks = split_blocks(japanese.lines)
        body_evidence = []
        prose_blocks = [b for b in blocks if b[0] == "prose"]
        if not prose_blocks:
            body_evidence.append(ev("observation", "no prose paragraphs in the Japanese section"))
        for kind, no, _ in blocks:
            if kind == "other":
                body_evidence.append(ev("observation", f"L{no}: unsupported block structure in the Japanese section",
                                        line=no))
        prev_kind = None
        for kind, no, _ in blocks:
            if kind == "quote" and prev_kind != "prose":
                body_evidence.append(ev("observation", f"L{no}: orphan translation blockquote", line=no))
            prev_kind = kind
        results["body.structure"] = (
            issue("body.structure", *body_evidence) if body_evidence else satisfied("body.structure")
        )

        ruby_issues = ruby_structure_issues(post.lines, offset=post.body_start)
        results["ruby.structure"] = (
            issue("ruby.structure", *ruby_issues) if ruby_issues else satisfied("ruby.structure")
        )

        count = canonical_count(japanese.lines)
        minimum, maximum = length_band(day if day is not None else post.day)
        length_ev = ev("length", f"{count}/{maximum} characters", actual=count,
                       minimum=minimum, maximum=maximum, method="reading-locked-japanese-v1")
        if ruby_issues:
            results["length.maximum"] = blocked("length.maximum", "ruby.structure")
            results["length.target_minimum"] = blocked("length.target_minimum", "ruby.structure")
        else:
            tolerated = maximum + maximum * LENGTH_MAX_TOLERANCE_PCT // 100
            if count > tolerated:
                results["length.maximum"] = issue("length.maximum", length_ev)
            elif count > maximum:
                results["length.maximum"] = satisfied(
                    "length.maximum",
                    ev("length",
                       f"{count}/{maximum} characters (within {LENGTH_MAX_TOLERANCE_PCT}% tolerance)",
                       actual=count, minimum=minimum, maximum=maximum, method="reading-locked-japanese-v1"),
                )
            else:
                results["length.maximum"] = satisfied("length.maximum", length_ev)
            low_ev = ev("length", f"{count}/{minimum} characters", actual=count,
                        minimum=minimum, maximum=maximum, method="reading-locked-japanese-v1")
            results["length.target_minimum"] = (
                issue("length.target_minimum", low_ev) if count < minimum
                else satisfied("length.target_minimum", low_ev)
            )

        results["ruby.coverage"] = (
            blocked("ruby.coverage", "ruby.structure") if ruby_issues
            else (lambda bare: issue("ruby.coverage", *bare) if bare else satisfied("ruby.coverage"))(bare_kanji(japanese.lines))
        )

        translation_evidence = []
        for i, (kind, no, block_lines) in enumerate(blocks):
            if kind != "prose":
                continue
            following = blocks[i + 1] if i + 1 < len(blocks) else None
            if following is None or following[0] != "quote":
                translation_evidence.append(ev(
                    "observation",
                    f"L{no}: paragraph has no following translation blockquote",
                    line=no,
                ))
            elif len(translation_spans(following[2])) != 1:
                translation_evidence.append(ev(
                    "observation",
                    f"L{following[1]}: blockquote is not exactly one complete zh-Hant translation span",
                    line=following[1],
                ))
        results["translations.paragraphs"] = (
            issue("translations.paragraphs", *translation_evidence)
            if translation_evidence else satisfied("translations.paragraphs")
        )

    recitations = by_kind.get("recitation", [])
    if japanese is None or len(recitations) != 1:
        results["recitation.excerpt"] = blocked("recitation.excerpt", "sections.required")
    else:
        results["recitation.excerpt"] = recitation_result(japanese, recitations[0])

    vocab = by_kind.get("vocabulary", [None])[0]
    if vocab is None:
        results["vocabulary.cards"] = blocked("vocabulary.cards", "sections.required")
    else:
        vocab_evidence = []
        cards = vocabulary_cards(vocab.lines)
        for no, title, card_lines in cards:
            if not has_content(ruby_to_reading(title)):
                vocab_evidence.append(ev("observation", f"L{no}: card heading has no word", line=no))
            vocab_evidence.extend(field_issues(no, "card", list_fields(card_lines), VOCAB_FIELDS,
                                               example_fields=("自然例句",)))
            fields = list_fields(card_lines)
            verb = [label for label in VERB_FIELDS if label in fields]
            if verb and len(verb) != len(VERB_FIELDS):
                missing = [label for label in VERB_FIELDS if label not in fields]
                vocab_evidence.append(ev("observation", f"L{no}: verb card missing {', '.join(missing)}",
                                         line=no))
        low, high = VOCAB_CARD_RANGE
        if not low <= len(cards) <= high:
            vocab_evidence.append(ev("observation", f"expected {low}-{high} word cards, observed {len(cards)}",
                                     observed=len(cards)))
        results["vocabulary.cards"] = (
            issue("vocabulary.cards", *vocab_evidence) if vocab_evidence else satisfied("vocabulary.cards")
        )

    grammar = by_kind.get("grammar", [None])[0]
    if grammar is None:
        results["grammar.point"] = blocked("grammar.point", "sections.required")
    else:
        grammar_evidence = []
        points = vocabulary_cards(grammar.lines)
        if len(points) != GRAMMAR_POINTS:
            grammar_evidence.append(ev("observation",
                                       f"expected {GRAMMAR_POINTS} grammar H3 points, observed {len(points)}",
                                       observed=len(points)))
        for no, title, point_lines in points:
            fields = list_fields(point_lines)
            grammar_evidence.extend(field_issues(no, "grammar point", fields, GRAMMAR_FIELDS,
                                                 example_fields=("相似／易混淆文法",)))
            examples = fields.get("例句")
            if examples is not None:
                items = [sl for sl in examples[1] if LIST_LINE_RE.match(sl.text)]
                if len(items) < GRAMMAR_EXAMPLES:
                    grammar_evidence.append(ev("observation",
                                               f"L{examples[0]}: expected {GRAMMAR_EXAMPLES} example items, "
                                               f"observed {len(items)}", line=examples[0]))
                for sl in items:
                    if not example_has_pair([sl]):
                        grammar_evidence.append(ev("observation",
                                                   f"L{sl.no}: example needs a Japanese sentence and a "
                                                   "translation span", line=sl.no))
        results["grammar.point"] = (
            issue("grammar.point", *grammar_evidence) if grammar_evidence else satisfied("grammar.point")
        )
        if japanese is not None and len(recitations) == 1:
            results["recitation.grammar"] = recitation_grammar_result(japanese, recitations[0], points)

    if "recitation.grammar" not in results:
        results["recitation.grammar"] = blocked("recitation.grammar", "sections.required")

    writing = by_kind.get("writing", [])
    expected_date = date_of_day(post.day, anchor)
    is_sunday = expected_date.weekday() == 6
    if day is None:
        results["writing.sunday"] = blocked("writing.sunday", "post.contract")
    elif not writing and not is_sunday:
        results["writing.sunday"] = na("writing.sunday", f"{expected_date} is not a Sunday")
    elif not writing:
        results["writing.sunday"] = issue(
            "writing.sunday",
            ev("observation", f"{expected_date} is a Sunday: writing section missing"),
        )
    else:
        prompts = []
        prompt_evidence = []
        for sl in writing[0].lines:
            if sl.hidden:
                continue
            m = PROMPT_RE.match(sl.text)
            if not m:
                continue
            prompts.append(sl.no)
            if not has_content(sl.text[m.end():]):
                prompt_evidence.append(ev(
                    "observation",
                    f"L{sl.no}: writing prompt has no content beyond its number",
                    line=sl.no,
                ))
        if 5 <= len(prompts) <= 8 and not prompt_evidence:
            results["writing.sunday"] = satisfied(
                "writing.sunday",
                ev("observation", f"{len(prompts)} writing prompts", prompts=len(prompts)),
            )
        else:
            count_evidence = []
            if not 5 <= len(prompts) <= 8:
                count_evidence.append(ev(
                    "observation",
                    f"L{writing[0].heading_no}: writing section has {len(prompts)} prompts, expected 5-8",
                    line=writing[0].heading_no, prompts=len(prompts),
                ))
            results["writing.sunday"] = issue("writing.sunday", *(count_evidence + prompt_evidence))

    body_src = list(intro) + [sl for s in sections for sl in s.lines]
    nonblank = [sl for sl in body_src if not sl.hidden and sl.text.strip()]
    last_no, last_line = (nonblank[-1].no, nonblank[-1].text) if nonblank else (0, "")
    results["footer.attribution"] = (
        satisfied("footer.attribution")
        if "JMdict" in last_line and "EDRDG" in last_line
        else issue("footer.attribution",
                   ev("observation", f"L{last_no}: final line does not name JMdict and EDRDG", line=last_no))
    )

    try:
        annotation_raw = ann_path.read_bytes() if ann_path.is_file() else None
    except OSError as exc:
        raise ExecutionError(f"cannot read annotation {ann_path}: {exc}")
    if annotation_raw is None:
        results["annotation.present"] = issue(
            "annotation.present",
            ev("observation", f"annotation report not found: {ann_path.name}"),
        )
        for check in ("annotation.contract", "annotation.freshness",
                      "annotation.divergent", "annotation.low_confidence"):
            results[check] = blocked(check, "annotation.present")
    else:
        results["annotation.present"] = satisfied("annotation.present")
        data, contract = decode_annotation(annotation_raw, post)
        if data is None:
            results["annotation.contract"] = issue("annotation.contract", *contract)
            for check in ("annotation.freshness", "annotation.divergent", "annotation.low_confidence"):
                results[check] = blocked(check, "annotation.contract")
        else:
            results["annotation.contract"] = satisfied("annotation.contract")
            current = hashlib.sha256(post.raw).hexdigest()
            recorded = data["post_sha256"]
            if current != recorded:
                results["annotation.freshness"] = issue(
                    "annotation.freshness",
                    ev("hash", f"annotation post_sha256 {recorded} != sha256(post) {current}",
                       resource=post.stem, expected_sha256=recorded, observed_sha256=current),
                )
                results["annotation.divergent"] = blocked("annotation.divergent", "annotation.freshness")
                results["annotation.low_confidence"] = blocked("annotation.low_confidence", "annotation.freshness")
            else:
                results["annotation.freshness"] = satisfied(
                    "annotation.freshness",
                    ev("hash", f"post_sha256 {current}", resource=post.stem,
                       expected_sha256=current, observed_sha256=current),
                )
                counts = data["counts"]
                findings = data["findings"]
                if counts["divergent"] > 0:
                    results["annotation.divergent"] = issue(
                        "annotation.divergent",
                        *[ev("finding", finding_detail(f), finding=f) for f in findings
                          if f.get("verdict") == "divergent"],
                    )
                else:
                    results["annotation.divergent"] = satisfied("annotation.divergent")
                if counts["low_confidence"] > 0:
                    results["annotation.low_confidence"] = issue(
                        "annotation.low_confidence",
                        *[ev("finding", finding_detail(f), finding=f) for f in findings
                          if f.get("verdict") == "low_confidence"],
                    )
                else:
                    results["annotation.low_confidence"] = satisfied("annotation.low_confidence")

    if gold_issues:
        results["gold.regression"] = issue("gold.regression", *gold_issues)
    else:
        results["gold.regression"] = satisfied("gold.regression")

    ordered = [results[check] for check in CHECKS if check in results]
    return {
        "stem": post.stem,
        "day": day,
        "post_sha256": hashlib.sha256(post.raw).hexdigest(),
        "annotation_sha256": (
            hashlib.sha256(annotation_raw).hexdigest() if annotation_raw is not None else None
        ),
        "verdict": reduce_verdict(ordered),
        "checks": ordered,
    }


# --- reporting -----------------------------------------------------------------


def encode_report(report: dict) -> bytes:
    return (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def write_json(destination: Path, payload: bytes, protected: Sequence[Path]) -> None:
    resolved = destination.resolve()
    for p in protected:
        if resolved == p.resolve():
            raise ExecutionError(f"--json destination aliases an input: {destination}")
    # An exclusive random temp name in the destination directory: a fixed
    # <dest>.gate-tmp could be occupied by a symlink aimed at an input.
    for _ in range(8):
        tmp = destination.parent / f".{destination.name}.{os.urandom(8).hex()}.gate-tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        break
    else:
        raise ExecutionError(f"cannot create a fresh temp file beside {destination}")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.replace(tmp, destination)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ExecutionError(f"cannot write {destination}: {exc}")


def print_summary(report: dict) -> None:
    for post in report["posts"]:
        count = maximum = None
        for check in post["checks"]:
            if check["check"] == "length.maximum" and check["state"] in ("satisfied", "issue"):
                for e in check["evidence"]:
                    if e["kind"] == "length":
                        count, maximum = e["actual"], e["maximum"]
        suffix = f" ({count}/{maximum} characters)" if count is not None else ""
        print(f"{post['stem']}: {post['verdict']}{suffix}")
        for check in post["checks"]:
            if check["state"] != "issue":
                continue
            label = "FAIL" if check["severity"] == HARD else "FLAG"
            for e in check["evidence"]:
                print(f"  {label} {check['check']}: {e['detail']}")
    gold = report["gold"]
    if gold["state"] == "satisfied":
        print(f"gold replay: {gold['members']} posts byte-identical")
    else:
        print(f"gold replay: RED")
        for e in gold["issues"]:
            print(f"  {e['detail']}")
    counts = {"PASS": 0, "FLAG": 0, "FAIL": 0}
    for post in report["posts"]:
        counts[post["verdict"]] += 1
    n = len(report["posts"])
    print(f"TOTAL {n} post{'' if n == 1 else 's'}: "
          f"{counts['PASS']} PASS, {counts['FLAG']} FLAG, {counts['FAIL']} FAIL")
    print(f"required external: {', '.join(REQUIRED_EXTERNAL)}")


# --- CLI ------------------------------------------------------------------------


def parse_args(argv: Sequence[str]):
    posts = []
    json_path = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            i += 1
            if i >= len(argv):
                raise UsageError("--json requires a path")
            json_path = Path(argv[i])
        elif arg.startswith("--"):
            raise UsageError(f"unknown option: {arg}")
        elif arg:
            posts.append(Path(arg))
        i += 1
    if not posts:
        raise UsageError("usage: gate-post.py POST [POST ...] [--json PATH]")
    seen = {}
    for p in posts:
        seen.setdefault(str(p.resolve()), p)
    return sorted(seen.values(), key=lambda p: p.stem), json_path


def find_annotation(repo_root: Path, post_path: Path) -> Path:
    """Annotation lives in the data/annotations directory of the tree the post
    belongs to; fall back to this gate's own repository root."""
    name = f"{post_path.stem}.json"
    for base in [post_path.resolve().parent, *post_path.resolve().parents]:
        candidate = base / "data" / "annotations" / name
        if candidate.is_file():
            return candidate
    return repo_root / "data" / "annotations" / name


def main(argv: Sequence[str]) -> int:
    try:
        post_paths, json_path = parse_args(argv)
        repo_root = Path(__file__).resolve().parent.parent
        theme_path = repo_root / "aidd-docs" / "references" / "japanese-theme-rotation.md"
        try:
            theme_bytes = theme_path.read_bytes()
        except OSError as exc:
            raise ExecutionError(f"cannot read theme schedule {theme_path}: {exc}")
        try:
            anchor = parse_theme_anchors(theme_bytes.decode("utf-8", errors="replace"))
        except ValueError:
            raise ExecutionError(f"no 'Day 1 = YYYY-MM-DD' anchor in {theme_path}")

        posts = []
        for path in post_paths:
            if not path.is_file():
                raise UsageError(f"no such post: {path}")
            posts.append(load_post(path))

        annotator_path = repo_root / "tools" / "annotate-post.py"
        try:
            annotator_bytes = annotator_path.read_bytes()
        except OSError as exc:
            raise ExecutionError(f"cannot read {annotator_path}: {exc}")

        members, gold_assembly_issues = assemble_gold(repo_root)
        if members:
            gold_issues = gold_assembly_issues + replay_gold(annotator_bytes, members)
            digest = corpus_digest(annotator_bytes, members)
            gold_state = "satisfied" if not gold_issues else "issue"
        else:
            gold_issues = gold_assembly_issues
            digest = None
            gold_state = "issue"

        post_reports = [
            evaluate_post(post, find_annotation(repo_root, path), anchor, gold_issues)
            for post, path in zip(posts, post_paths)
        ]
        all_results = [c for p in post_reports for c in p["checks"]]
        try:
            gate_bytes = Path(__file__).read_bytes()
        except OSError as exc:
            raise ExecutionError(f"cannot read the gate itself: {exc}")
        report = {
            "tool": "gate-post",
            "schema": 1,
            "scope": "deterministic",
            "verdict": reduce_verdict(all_results),
            "gate_sha256": hashlib.sha256(gate_bytes).hexdigest(),
            "theme_sha256": hashlib.sha256(theme_bytes).hexdigest(),
            "required_external": list(REQUIRED_EXTERNAL),
            "gold": {
                "state": gold_state,
                "members": len(members) if members else 0,
                "corpus_digest": digest,
                "issues": gold_issues,
            },
            "posts": post_reports,
        }
        print_summary(report)
        if json_path is not None:
            protected = [theme_path, annotator_path, Path(__file__).resolve()]
            for path in post_paths:
                protected.append(path)
                protected.append(find_annotation(repo_root, path))
            if members:
                protected.extend(m.post_path for m in members)
                protected.extend(m.ann_path for m in members)
            write_json(json_path, encode_report(report), protected)
    except UsageError as exc:
        print(f"gate-post: {exc}", file=sys.stderr)
        return int(ExitCode.USAGE)
    except ExecutionError as exc:
        print(f"gate-post: {exc}", file=sys.stderr)
        return int(ExitCode.EXECUTION)
    return int(EXIT_OF_VERDICT[report["verdict"]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

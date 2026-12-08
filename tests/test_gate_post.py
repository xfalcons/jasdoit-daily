"""Tests for the stage-4 gate's canonical counter, block context, entities,
front-matter validation, and annotation contract.

Run from the repository root: python3 -m unittest tests.test_gate_post
"""
import hashlib
import importlib.util
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("gate_post", ROOT / "tools" / "gate-post.py")
gate = importlib.util.module_from_spec(_spec)
sys.modules["gate_post"] = gate
_spec.loader.exec_module(gate)


def japanese_lines(post_name):
    post = gate.load_post(ROOT / "tests" / "fixtures" / "posts" / post_name)
    sections, _, _ = gate.detect_sections(post.lines, offset=post.body_start)
    japanese = [s for s in sections if s.kind == "japanese"]
    assert len(japanese) == 1, post_name
    return japanese[0].lines


def src(lines):
    return gate.scan_source_lines(lines)


class CanonicalCountTest(unittest.TestCase):
    def test_corpus_fixtures_days_14_to_17(self):
        expected = {
            "day-014-te-de-oboeru.md": 284,
            "day-015-wasureru-no-wa-atarimae.md": 294,
            "day-016-junbi-ga-totonowanakutemo.md": 266,
            "day-017-onaji-shippai.md": 279,
        }
        for name, count in expected.items():
            with self.subTest(post=name):
                self.assertEqual(gate.canonical_count(japanese_lines(name)), count)

    def test_headings_translations_punctuation_contribute_zero(self):
        lines = src([
            "### <ruby>見出<rp>（</rp><rt>みだ</rt><rp>）</rp></ruby>し漢字",
            "",
            "> <span lang=\"zh-Hant\" data-translation>漢字翻譯，全形標點。</span>",
            "",
            "こんにちは。「Hello, world」、ｱｲｳｴｵ 123",
        ])
        self.assertEqual(gate.canonical_count(lines), 5)

    def test_ruby_contributes_reading_not_base(self):
        lines = src(["<ruby>一日<rp>（</rp><rt>いちにち</rt><rp>）</rp></ruby>"])
        self.assertEqual(gate.canonical_count(lines), 4)

    def test_hash_without_space_is_prose_and_counts(self):
        self.assertEqual(gate.canonical_count(src(["#漢字"])), 2)
        self.assertEqual(len(gate.bare_kanji(src(["#漢字"]))), 1)

    def test_lazy_continuation_of_quote_is_excluded(self):
        lines = src(["> 訳文", "漢字の続きは引用の一部"])
        self.assertEqual(gate.canonical_count(lines), 0)
        self.assertEqual(gate.bare_kanji(lines), [])

    def test_numeric_entities_count_and_flag_bare_kanji(self):
        lines = src(["&#x6f22;&#x304b;&#x3093;だ"])
        self.assertEqual(gate.canonical_count(lines), 4)
        bare = gate.bare_kanji(lines)
        self.assertEqual(len(bare), 1)
        self.assertEqual(bare[0]["character"], "漢")

    def test_decoded_entity_in_bare_kanji_is_flagged(self):
        bare = gate.bare_kanji(src(["です&#x6f22;ね"]))
        self.assertEqual(len(bare), 1)
        self.assertEqual(bare[0]["character"], "漢")


class SectionDetectionTest(unittest.TestCase):
    def detect(self, lines):
        return gate.detect_sections(lines)

    def test_fenced_heading_is_not_a_section(self):
        lines = [
            "```",
            "## 日文文章：fenced",
            "```",
            "## 重點單字",
        ]
        sections, _, _ = self.detect(lines)
        kinds = [s.kind for s in sections]
        self.assertEqual(kinds, ["vocabulary"])

    def test_four_backtick_fence_not_closed_by_three(self):
        lines = [
            "````text",
            "```",
            "## 日文文章：still fenced",
            "````",
            "## 重點單字",
        ]
        sections, _, _ = self.detect(lines)
        self.assertEqual([s.kind for s in sections], ["vocabulary"])

    def test_tilde_fence_not_closed_by_backticks(self):
        lines = [
            "~~~",
            "## 日文文章：fenced",
            "```",
            "~~~",
            "## 重點文法",
        ]
        sections, _, _ = self.detect(lines)
        self.assertEqual([s.kind for s in sections], ["grammar"])

    def test_comment_block_hides_headings(self):
        lines = [
            "<!--",
            "## 日文文章：hidden",
            "-->",
            "## 重點單字",
        ]
        sections, _, _ = self.detect(lines)
        self.assertEqual([s.kind for s in sections], ["vocabulary"])

    def test_quoted_heading_is_not_a_section(self):
        lines = [
            "> ## 日文文章：quoted",
            "## 重點文法",
        ]
        sections, _, _ = self.detect(lines)
        kinds = [s.kind for s in sections]
        self.assertEqual(kinds, ["grammar"])

    def test_duplicate_sections_are_all_kept(self):
        lines = [
            "## 日文文章：first",
            "## 日文文章：second",
        ]
        sections, _, _ = self.detect(lines)
        japanese = [s for s in sections if s.kind == "japanese"]
        self.assertEqual(len(japanese), 2)

    def test_recognized_sections_keep_absolute_line_numbers(self):
        lines = ["intro", "", "<!-- more -->", "", "## 日文文章：x", "body", "## 重點單字"]
        sections, intro, more = self.detect(lines)
        self.assertEqual([s.kind for s in sections], ["japanese", "vocabulary"])
        self.assertEqual([s.heading_no for s in sections], [5, 7])
        self.assertEqual(more, [3])

    def test_fenced_h3_is_not_a_vocabulary_card(self):
        lines = src(["### 本物", "```", "### fake", "```", "- 自然例句：x"])
        cards = gate.vocabulary_cards(lines)
        self.assertEqual([c[1] for c in cards], ["本物"])

    def test_more_marker_is_not_intro_prose(self):
        _, intro, more = self.detect(["<!-- more -->", "", "## 日文文章：x"])
        self.assertEqual(gate.intro_prose_count(intro, more[0]), 0)
        _, intro2, more2 = self.detect(["導言段落。", "", "<!-- more -->"])
        self.assertEqual(gate.intro_prose_count(intro2, more2[0]), 1)

    def test_comment_only_intro_is_not_prose(self):
        _, intro, more = self.detect(["<!-- hidden commentary -->", "<!-- more -->"])
        self.assertEqual(gate.intro_prose_count(intro, more[0]), 0)


class RubyGuardTest(unittest.TestCase):
    def test_unclosed_ruby_swarm_is_flagged_without_regex(self):
        line = "<ruby>未閉" * 60
        issues = gate.ruby_structure_issues([line])
        self.assertEqual(len(issues), 1)
        self.assertIn("too dense", issues[0]["detail"])


class LineSplitTest(unittest.TestCase):
    FM = (
        "---\n"
        "layout: post\nlearning: true\nkind: daily\nday: 18\nphase: 2\n"
        "lang: zh-TW\nreading_title: t\n"
        "---\n"
    )

    def load(self, body: str, stem: str = "day-018-x.md"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / stem
            path.write_text(self.FM + body, encoding="utf-8")
            return gate.load_post(path)

    def test_u2028_does_not_split_lines(self):
        post = self.load("第一行" + chr(0x2028) + "同一行\n\nfooter")
        self.assertEqual([l for l in post.lines if l.strip()], ["第一行" + chr(0x2028) + "同一行", "footer"])

    def test_crlf_is_normalized(self):
        post = self.load("行一\r\n行二\r\n")
        self.assertEqual(post.lines[0], "行一")
        self.assertEqual(post.lines[1], "行二")


class FrontMatterTest(unittest.TestCase):
    def parse(self, fm_body: str):
        return gate.parse_front_matter("---\n" + fm_body + "---\n")

    def test_unbalanced_quote_on_consumed_key_is_surfaced(self):
        scalars, _, issues = self.parse("layout: \"post\n")
        self.assertEqual(scalars.get("layout"), "post")
        self.assertTrue(any("unbalanced quotes" in i for i in issues))

    def test_unclosed_flow_on_consumed_key_is_surfaced(self):
        _, _, issues = self.parse("reading_title: [unclosed\n")
        self.assertTrue(any("unclosed flow" in i for i in issues))

    def test_colon_line_without_key_syntax_is_surfaced(self):
        _, _, issues = self.parse("  - bad item: x\n")
        self.assertTrue(any("not a key: value pair" in i for i in issues))

    def test_valid_front_matter_has_no_issues(self):
        scalars, _, issues = self.parse("layout: post\nday: 18\nphase: 2\ncategories:\n  - 日語學習\n")
        self.assertEqual(issues, [])
        self.assertEqual(scalars.get("layout"), "post")

    def test_phase_out_of_range_is_a_contract_issue(self):
        post = gate.Post(stem="day-018-x", day=18, raw=b"", text="", lines=[], body_start=10,
                         scalars={"phase": 999})
        issues, _ = gate.contract_issues(post, gate.date(2026, 11, 4))
        self.assertTrue(any("integer 1-10" in e["detail"] for e in issues))


class AnnotationContractTest(unittest.TestCase):
    def make_post(self, lines=None):
        return gate.Post(stem="day-017-x", day=17, raw=b"x", text="", lines=lines or [], body_start=0,
                         scalars={})

    def make_report(self, counts=None, findings=None):
        counts = {"ruby": 1, "regions": 1, "ok": 1, "ok_contextual": 1, "ok_attested": 0,
                  "low_confidence": 0, "divergent": 0, **(counts or {})}
        return {
            "tool": "annotate-post", "schema": 1, "post": "day-017-x", "day": 17,
            "post_sha256": "a" * 64, "counts": counts,
            "findings": findings if findings is not None else [],
        }

    def decode(self, report, post=None):
        return gate.decode_annotation(json.dumps(report).encode("utf-8"), post or self.make_post())

    def test_valid_report_passes(self):
        data, issues = self.decode(self.make_report())
        self.assertEqual(issues, [])
        self.assertEqual(data["counts"]["ruby"], 1)

    def test_divergent_finding_with_zero_count_fails(self):
        finding = {"line": 5, "col": None, "surface": "x", "rt": None,
                   "verdict": "divergent", "reason": "no_support", "evidence": {}}
        data, issues = self.decode(self.make_report(findings=[finding]))
        self.assertIsNone(data)
        self.assertTrue(any("counts.divergent is 0" in e["detail"] for e in issues))

    def test_divergent_count_without_finding_fails(self):
        data, issues = self.decode(self.make_report(counts={"divergent": 1}))
        self.assertIsNone(data)
        self.assertTrue(any("no divergent finding" in e["detail"] for e in issues))

    def test_zero_ruby_count_on_ruby_post_fails(self):
        post = self.make_post(lines=["<ruby>漢<rt>かん</rt></ruby>"])
        data, issues = self.decode(self.make_report(counts={"ruby": 0}), post)
        self.assertIsNone(data)
        self.assertTrue(any("body contains ruby markup" in e["detail"] for e in issues))

    def test_finding_entry_types_are_validated(self):
        bad = [
            {"line": {}, "surface": "x", "verdict": "divergent", "reason": "no_support"},
            {"line": 3, "col": "7", "surface": "x", "verdict": "divergent", "reason": "no_support"},
            {"line": 3, "surface": [], "verdict": "divergent", "reason": "no_support"},
            {"line": 3, "surface": "x", "rt": 9, "verdict": "divergent", "reason": "no_support"},
            {"line": 3, "surface": "x", "verdict": "wrong", "reason": "no_support"},
            {"line": 3, "surface": "x", "verdict": "divergent", "reason": ""},
        ]
        for finding in bad:
            with self.subTest(finding=finding):
                data, issues = self.decode(self.make_report(
                    counts={"divergent": 1}, findings=[finding]))
                self.assertIsNone(data)

    def test_lone_surrogate_reason_is_rejected(self):
        finding = {"line": 3, "col": None, "surface": "x", "rt": None,
                   "verdict": "divergent", "reason": "bad \ud800", "evidence": {}}
        raw = json.dumps(self.make_report(counts={"divergent": 1}, findings=[finding])).encode("utf-8")
        data, issues = gate.decode_annotation(raw, self.make_post())
        self.assertIsNone(data)
        self.assertTrue(any("surrogate" in e["detail"] for e in issues))


class RecitationExcerptTest(unittest.TestCase):
    FIXTURE = ROOT / "tests" / "fixtures" / "day-019-chiisana-shouri-wo-iwau.md"

    def check(self, mutate=lambda text: text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / self.FIXTURE.name
            path.write_text(mutate(self.FIXTURE.read_text(encoding="utf-8")), encoding="utf-8")
            post = gate.load_post(path)
        sections, _, _ = gate.detect_sections(post.lines, offset=post.body_start)
        by_kind = {s.kind: s for s in sections}
        return gate.recitation_result(by_kind["japanese"], by_kind["recitation"])

    def recitation_line(self, text):
        lines = text.split("\n")
        return lines[lines.index("## 背誦段") + 2]

    def test_verbatim_excerpt_passes(self):
        self.assertEqual(self.check()["state"], "satisfied")

    def test_changed_ruby_fails(self):
        def mutate(text):
            line = self.recitation_line(text)
            return text.replace("\n" + line + "\n", "\n" + line.replace("<rt>なかま</rt>", "<rt>なかよし</rt>") + "\n")
        result = self.check(mutate)
        self.assertEqual(result["state"], "issue")
        self.assertIn("verbatim", result["evidence"][0]["detail"])

    def test_too_short_excerpt_fails(self):
        def mutate(text):
            line = self.recitation_line(text)
            return text.replace("\n" + line + "\n", "\n" + line.split("。")[0] + "。\n")
        result = self.check(mutate)
        self.assertEqual(result["state"], "issue")
        self.assertEqual(result["evidence"][0]["kind"], "length")

    def test_missing_translation_fails(self):
        def mutate(text):
            head, tail = text.split("## 背誦段", 1)
            body, rest = tail.split("## 重點單字", 1)
            body = "\n".join(l for l in body.split("\n") if not l.startswith(">"))
            return head + "## 背誦段" + body + "## 重點單字" + rest
        self.assertEqual(self.check(mutate)["state"], "issue")


class VocabularyGrammarFormatTest(unittest.TestCase):
    FIXTURE = ROOT / "tests" / "fixtures" / "day-019-chiisana-shouri-wo-iwau.md"

    def report(self, mutate=lambda text: text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / self.FIXTURE.name
            raw = mutate(self.FIXTURE.read_text(encoding="utf-8")).encode("utf-8")
            path.write_bytes(raw)
            ann = Path(tmp) / f"{self.FIXTURE.stem}.json"
            ann.write_text(json.dumps({
                "tool": "annotate-post", "schema": 1, "post": self.FIXTURE.stem, "day": 19,
                "post_sha256": hashlib.sha256(raw).hexdigest(),
                "counts": {"ruby": 1, "regions": 1, "ok": 1, "ok_contextual": 1, "ok_attested": 0,
                           "low_confidence": 0, "divergent": 0},
                "findings": [],
            }), encoding="utf-8")
            report = gate.evaluate_post(gate.load_post(path), ann, gate.date(2026, 11, 4), [])
        return {c["check"]: c for c in report["checks"]}

    def details(self, check):
        return " | ".join(e["detail"] for e in check["evidence"])

    def test_fixture_format_passes(self):
        checks = self.report()
        self.assertEqual(checks["vocabulary.cards"]["state"], "satisfied")
        self.assertEqual(checks["grammar.point"]["state"], "satisfied")

    def test_missing_vocab_field_fails(self):
        checks = self.report(lambda t: t.replace("- 回想題：「多虧有你在」", "- 備註：「多虧有你在」", 1))
        self.assertEqual(checks["vocabulary.cards"]["state"], "issue")
        self.assertIn("missing 回想題", self.details(checks["vocabulary.cards"]))

    def test_verb_card_needs_both_verb_fields(self):
        checks = self.report(lambda t: t.replace("- 辭書形：", "- 備註：", 1))
        self.assertIn("verb card missing 辭書形", self.details(checks["vocabulary.cards"]))

    def test_example_without_translation_fails(self):
        checks = self.report(lambda t: t.replace(
            '<span lang="zh-Hant" data-translation>旅行我想跟夥伴一起去。</span>', "", 1))
        self.assertIn("自然例句 needs a Japanese example", self.details(checks["vocabulary.cards"]))

    def test_too_few_cards_fails(self):
        def drop_two(text):
            head, rest = text.split("### <ruby>存在", 1)
            return head + rest[rest.index("## 重點文法"):]
        checks = self.report(drop_two)
        self.assertIn("expected 3-5 word cards, observed 1", self.details(checks["vocabulary.cards"]))

    def test_single_grammar_point_fails(self):
        checks = self.report(lambda t: t[:t.index("### 〜かもしれない")] + t[t.index("## 週日寫作提示"):])
        self.assertIn("expected 2 grammar H3 points, observed 1", self.details(checks["grammar.point"]))

    def test_grammar_needs_three_examples(self):
        checks = self.report(lambda t: t.replace(
            "  - （ビジネス）<ruby>部長", "  （ビジネス）<ruby>部長", 1))
        self.assertIn("expected 3 example items, observed 2", self.details(checks["grammar.point"]))

    def test_confusable_grammar_needs_contrast_example(self):
        checks = self.report(lambda t: t.replace(
            '<span lang="zh-Hant" data-translation>我請朋友幫了忙。</span>', "", 1))
        self.assertIn("相似／易混淆文法 needs a Japanese example", self.details(checks["grammar.point"]))


class RecitationGrammarTest(unittest.TestCase):
    FIXTURE = ROOT / "tests" / "fixtures" / "day-019-chiisana-shouri-wo-iwau.md"

    def check(self, mutate=lambda text: text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / self.FIXTURE.name
            path.write_text(mutate(self.FIXTURE.read_text(encoding="utf-8")), encoding="utf-8")
            post = gate.load_post(path)
        sections, _, _ = gate.detect_sections(post.lines, offset=post.body_start)
        by_kind = {s.kind: s for s in sections}
        points = gate.vocabulary_cards(by_kind["grammar"].lines)
        return gate.recitation_grammar_result(by_kind["japanese"], by_kind["recitation"], points)

    def test_recitation_with_a_grammar_sentence_passes(self):
        self.assertEqual(self.check()["state"], "satisfied")

    def test_recitation_without_any_grammar_sentence_fails(self):
        def mutate(text):
            return text.replace("んでくれる<ruby>人<rp>（</rp><rt>ひと</rt><rp>）</rp></ruby>たち」表示別人",
                                "んでくれているかもしれません」表示別人")
        result = self.check(mutate)
        self.assertEqual(result["state"], "issue")
        self.assertIn("背誦段 contains none", result["evidence"][0]["detail"])

    def test_usage_quote_missing_from_article_fails(self):
        result = self.check(lambda text: text.replace("かもしれません」表示", "かもしれない」表示"))
        self.assertEqual(result["state"], "issue")
        self.assertIn("quotes no sentence", result["evidence"][0]["detail"])

    def test_nested_corner_quotes_stay_in_their_parent(self):
        self.assertEqual(gate.corner_quotes("原句「「ありがとう」と言う」表示"), ["「ありがとう」と言う"])


class LengthMaximumToleranceTest(unittest.TestCase):
    FIXTURE = ROOT / "tests" / "fixtures" / "day-019-chiisana-shouri-wo-iwau.md"
    ANCHOR = gate.date(2026, 11, 4)

    def gated_report(self, count):
        lines = self.FIXTURE.read_text(encoding="utf-8").split("\n")
        start = next(i for i, l in enumerate(lines) if l.startswith("## 日文文章"))
        end = next(i for i, l in enumerate(lines) if l.startswith("## 背誦段"))
        prose = [i for i in range(start, end)
                 if lines[i].strip() and not lines[i].startswith(("#", ">"))]
        parts = [count // len(prose)] * len(prose)
        parts[-1] += count - sum(parts)
        for i, n in zip(prose, parts):
            lines[i] = "あ" * n
        lines[end + 2] = "あ" * 80  # keep the recitation a verbatim excerpt
        lines = [re.sub(r"本文「.*?」表示", "本文「" + "あ" * 6 + "」表示", l) for l in lines]
        with tempfile.TemporaryDirectory() as tmp:
            post_path = Path(tmp) / self.FIXTURE.name
            raw = "\n".join(lines).encode("utf-8")
            post_path.write_bytes(raw)
            report = {
                "tool": "annotate-post", "schema": 1, "post": self.FIXTURE.stem, "day": 19,
                "post_sha256": hashlib.sha256(raw).hexdigest(),
                "counts": {"ruby": 1, "regions": 1, "ok": 1, "ok_contextual": 1, "ok_attested": 0,
                           "low_confidence": 0, "divergent": 0},
                "findings": [],
            }
            ann_path = Path(tmp) / f"{self.FIXTURE.stem}.json"
            ann_path.write_text(json.dumps(report), encoding="utf-8")
            return gate.evaluate_post(gate.load_post(post_path), ann_path, self.ANCHOR, [])

    def length_check(self, report):
        return next(c for c in report["checks"] if c["check"] == "length.maximum")

    def test_count_at_tolerated_bound_still_passes(self):
        report = self.gated_report(330)
        self.assertEqual(report["verdict"], "PASS")
        check = self.length_check(report)
        self.assertEqual(check["state"], "satisfied")
        self.assertEqual(check["evidence"][0]["actual"], 330)
        self.assertEqual(check["evidence"][0]["maximum"], 300)

    def test_count_one_over_tolerated_bound_fails(self):
        report = self.gated_report(331)
        self.assertEqual(report["verdict"], "FAIL")
        check = self.length_check(report)
        self.assertEqual(check["state"], "issue")
        self.assertEqual(check["severity"], "hard")

    def test_overage_within_tolerance_passes_with_detail(self):
        report = self.gated_report(305)
        self.assertEqual(report["verdict"], "PASS")
        check = self.length_check(report)
        self.assertEqual(check["state"], "satisfied")
        self.assertIn("within 10% tolerance", check["evidence"][0]["detail"])


if __name__ == "__main__":
    unittest.main()

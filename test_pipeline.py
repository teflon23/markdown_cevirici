"""Regression checks for word loss, table corruption, noise, and release gating."""
from __future__ import annotations

from dataclasses import asdict
import gzip
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from pdf_to_markdown import (TOP_PAGE_NUMBER, Block, Config, Layout, Style, Word, assemble_blocks,
                             emitted_text, escape_text, extract_tables, heading_level, label_titles, link_table, read_words,
                             lines_of, release, separate_footnotes, separate_noise, sha256,
                             text_blocks, validate_record, verify)


def word(i: int, text: str, x: float = 10, y: float = 20) -> Word:
    return Word(id=i, text=text, x0=x, x1=x+10, top=y, bottom=y+10)


class PipelineTests(unittest.TestCase):
    def test_source_syntax_cannot_become_markup(self) -> None:
        values = [r"a|b", r"a\|b", "<script>", "&amp;", "**bold**", "[x](url)", "�", "ﬁ", "#"]
        words = [word(i, text) for i, text in enumerate(values)]
        block = Block("text", words, escape_text(" ".join(values)), (0, 0, 100, 20))
        self.assertEqual(emitted_text(asdict(block)), " ".join(values))

    def test_leading_numbered_text_roundtrip(self) -> None:
        for value in ["1. List of obligations", "- condition", "+ amendment"]:
            block = Block("text", [word(0, value)], escape_text(value), (0, 0, 100, 20))
            self.assertEqual(emitted_text(asdict(block)), value)

    def test_loss_and_duplicate_detection(self) -> None:
        w = word(0, "obligation")
        record = {"words": [w], "blocks": [], "excluded": []}
        self.assertTrue(validate_record(record))
        block = asdict(Block("text", [w], "obligation", (0, 0, 20, 20)))
        record["blocks"] = [block]
        self.assertFalse(validate_record(record))
        record["blocks"] = [block, block]
        self.assertTrue(validate_record(record))

    def test_serialized_word_reordering_is_detected(self) -> None:
        words = [word(0, "shall"), word(1, "not")]
        block = asdict(Block("text", words, "not shall", (0, 0, 20, 20)))
        self.assertIn("markdown_serialization_content_or_order_failure",
                      validate_record({"words": words, "blocks": [block], "excluded": []}))

    def test_word_identity_mutation_is_detected(self) -> None:
        block = asdict(Block("text", [word(0, "may")], "may", (0, 0, 20, 20)))
        self.assertIn("source_word_identity_failure", validate_record(
            {"words": [word(0, "must")], "blocks": [block], "excluded": []}))

    def test_body_page_like_numbers_are_kept(self) -> None:
        words = [word(0, "25", y=300), word(1, "99", y=960)]
        kept, removed = separate_noise(words, 1000, set(), Config())
        self.assertEqual([w["text"] for w in kept], ["25"])
        self.assertEqual(removed[0]["words"][0]["text"], "99")

    def test_footnote_marker_is_not_a_page_number(self) -> None:
        words = [word(0, "3", x=70, y=723), word(1, "51", x=293, y=760)]
        kept, removed = separate_noise(words, 842, set(), Config(), width=595)
        self.assertEqual([w["text"] for w in kept], ["3"])
        self.assertEqual([w["text"] for e in removed for w in e["words"]], ["51"])

    def test_superscript_joins_its_physical_line(self) -> None:
        marker = Word(id=0, text="3", x0=70, x1=74, top=722.7, bottom=729.66)
        body = Word(id=1, text="Footnote", x0=77, x1=110, top=724.824, bottom=733.824)
        self.assertEqual(lines_of([marker, body], 3), [[marker, body]])

    def test_repeated_body_text_is_not_margin_noise(self) -> None:
        words = [word(0, "JOINT", y=300), word(1, "COMMITTEE", x=30, y=300)]
        kept, removed = separate_noise(words, 1000, {"top:JOINT COMMITTEE"}, Config())
        self.assertEqual(len(kept), 2)
        self.assertEqual(removed, [])

    def test_legal_hierarchy(self) -> None:
        context: dict[str, str] = {}
        values = ["CHAPTER II", "Article 25.2", "(1) obligation", "(g) condition", "(iii) detail"]
        blocks = [Block("text", [word(i, v)], "", (0, i*20, 100, i*20+10)) for i, v in enumerate(values)]
        assemble_blocks(blocks, context, [])
        self.assertEqual([b.metadata["level"] for b in blocks], [1, 2, 3, 4, 5])
        self.assertEqual(blocks[-1].context["2"], "Article 25.2")
        self.assertEqual(blocks[-1].context["4"], "(g)")
        self.assertEqual(emitted_text(asdict(blocks[-1])), "(iii) detail")
        self.assertIsNone(heading_level("Article 2 requires compliance.", {}))

    @staticmethod
    def table_page(merged: bool = False) -> SimpleNamespace:
        rows = [SimpleNamespace(cells=[(0, 0, 50, 40), (50, 0, 100, 40)]),
                SimpleNamespace(cells=[(0, 40, 100 if merged else 50, 80),
                                       None if merged else (50, 40, 100, 80)])]
        table = SimpleNamespace(rows=rows, columns=[0, 1], bbox=(0, 0, 100, 80))
        page = SimpleNamespace(find_tables=lambda settings: [table])
        page.filter = lambda predicate: page
        return page

    def test_multiline_cell_and_pipe_roundtrip(self) -> None:
        words = [word(0, "a|b"), word(1, "second", y=31), word(2, "right", x=60), word(3, "last", y=50)]
        issues: list[str] = []
        blocks, remainder = extract_tables(self.table_page(), words, Config(), issues)
        self.assertFalse(remainder)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(len(blocks[0].markdown.splitlines()), 4)
        self.assertEqual(emitted_text(asdict(blocks[0])), "a|b second right last")
        self.assertFalse(validate_record({"words": words, "blocks": [asdict(blocks[0])], "excluded": []}))

    def test_merged_cell_never_duplicates_words(self) -> None:
        words = [word(0, "left"), word(1, "right", x=60), word(2, "merged", x=60, y=50)]
        issues: list[str] = []
        blocks, _ = extract_tables(self.table_page(True), words, Config(), issues)
        self.assertIn("merged_or_missing_table_cell", issues)
        self.assertEqual(blocks[0].markdown.count("merged"), 1)
        self.assertFalse(validate_record({"words": words, "blocks": [asdict(blocks[0])], "excluded": []}))

    def test_unowned_table_word_falls_back(self) -> None:
        page = self.table_page()
        table = page.find_tables({})[0]
        table.rows[0].cells[1] = None
        issues: list[str] = []
        words = [word(0, "preserve", x=60)]
        blocks, remaining = extract_tables(page, words, Config(), issues)
        self.assertEqual(blocks, [])
        self.assertEqual(remaining, words)
        self.assertIn("ambiguous_table_ownership_fallback_to_text", issues)

    def make_output(self, root: Path) -> dict[str, object]:
        (root / "source.pdf").write_bytes(b"source fixture; no PDF parsing in this unit test")
        (root / "candidate.md").write_bytes(b"must\n\n")
        block = asdict(Block("text", [word(0, "must")], "must", (0, 0, 20, 20), end=6))
        with gzip.open(root / "evidence.jsonl.gz", "wt", encoding="utf-8") as out:
            out.write(json.dumps({"page": 1, "words": [word(0, "must")], "blocks": [block], "excluded": []})+"\n")
        report = {"status": "review_required", "pages": [{"page": 1}],
                  "source_sha256": sha256(root / "source.pdf"), "candidate_sha256": sha256(root / "candidate.md"),
                  "evidence_sha256": sha256(root / "evidence.jsonl.gz")}
        (root / "report.json").write_text(json.dumps(report), encoding="utf-8")
        return report

    def test_tampered_markdown_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_output(root)
            verify(root)
            (root / "candidate.md").write_text("may\n\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Artifact changed"):
                verify(root)

    def test_incomplete_run_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "RUNNING.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                verify(root)

    def test_release_requires_all_page_approvals(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = self.make_output(root)
            review = {**report, "reviewer": "Test reviewer", "pages": [{"page": 1, "approved": False, "note": ""}]}
            path = root / "review.json"
            path.write_text(json.dumps(review))
            with self.assertRaisesRegex(ValueError, "explicit approval"):
                release(root, path)
            self.assertFalse((root / "ready.md").exists())
            review["pages"] = [{"page": 1, "approved": True, "note": "Checked source against output."}]
            path.write_text(json.dumps(review))
            self.assertEqual(release(root, path), 0)
            self.assertEqual((root / "ready.md").read_bytes(), (root / "candidate.md").read_bytes())


class TurkishLegislationTests(unittest.TestCase):
    """Türkçe mevzuat işaretleri; örnekler 6331 sayılı Kanunun resmi PDF'inden."""

    @staticmethod
    def line(first_id: int, value: str, y: float) -> list[Word]:
        return [word(first_id + i, text, x=20 + i * 40, y=y)
                for i, text in enumerate(value.split())]

    def test_structure_levels(self) -> None:
        cases = {
            "BİRİNCİ BÖLÜM": 1,
            "YİRMİ BİRİNCİ BÖLÜM": 1,
            "MADDE 4 – (1) İşveren, çalışanların": 2,
            "MADDE 24/A- (Ek: 25/1/2024-7495/9 md.)": 2,
            "GEÇİCİ MADDE 10 – (Ek: 28/11/2017-7061/104 md.)": 2,
            "EK MADDE 1 – (Ek: 2/7/2018-KHK-703/210 md.)": 2,
            "(2) İşyeri dışındaki uzman": 3,
            "ç) Çalışana görev verirken,": 4,
            "ğ) Çalışanlara uygun talimatlar vermek.": 4,
            "1) İşe girişlerinde.": 4,
        }
        for value, level in cases.items():
            with self.subTest(value=value):
                self.assertEqual(heading_level(value, {}), level)
        self.assertEqual(heading_level("1) İşe girişlerinde.", {"4": "b)"}), 5)

    def test_inline_references_are_not_headings(self) -> None:
        for value in ["12 nci maddede belirtilen ciddi ve yakın tehlike",
                      "Bu Kanunun 25 inci maddesine göre",
                      "Madde 5 – küçük harfli yazım tanınmaz",
                      "İkinci Bölüm", "BÖLÜM", "ÜÇÜNCÜ BÖLÜMDE"]:
            with self.subTest(value=value):
                self.assertIsNone(heading_level(value, {}))

    def test_article_body_keeps_source_text_and_context(self) -> None:
        context: dict[str, str] = {}
        values = ["BİRİNCİ BÖLÜM", "MADDE 3 – (1) Bu Kanunun uygulanmasında;",
                  "a) Bakanlık: Çalışma ve Sosyal Güvenlik Bakanlığını,",
                  "GEÇİCİ MADDE 2 – (1) 4857 sayılı Kanunun"]
        blocks = [Block("text", self.line(i * 100, v, i * 20), "", (0, i*20, 100, i*20+10))
                  for i, v in enumerate(values)]
        assemble_blocks(blocks, context, [])
        self.assertEqual([b.metadata["level"] for b in blocks], [1, 2, 4, 2])
        self.assertEqual(blocks[1].markdown, "## MADDE 3 –\n\n(1) Bu Kanunun uygulanmasında;")
        self.assertEqual(blocks[1].context, {"1": "BİRİNCİ BÖLÜM", "2": "MADDE 3", "3": "(1)"})
        self.assertEqual(blocks[2].context,
                         {"1": "BİRİNCİ BÖLÜM", "2": "MADDE 3", "3": "(1)", "4": "a)"})
        self.assertEqual(blocks[3].context, {"1": "BİRİNCİ BÖLÜM", "2": "GEÇİCİ MADDE 2", "3": "(1)"})
        for block, value in zip(blocks, values):
            self.assertEqual(emitted_text(asdict(block)), value)

    def test_wrapped_article_line_is_not_split(self) -> None:
        words = (self.line(0, "BİRİNCİ BÖLÜM", 0)
                 + self.line(10, "Amaç, Kapsam ve Tanımlar", 14)
                 + self.line(20, "MADDE 1 – (1) Bu Kanunun amacı;", 28)
                 + self.line(40, "işyerlerinde iş sağlığı ve güvenliğinin", 42))
        texts = [" ".join(w["text"] for w in b.words)
                 for b in text_blocks(words, Config(), [])]
        self.assertEqual(texts, ["BİRİNCİ BÖLÜM", "Amaç, Kapsam ve Tanımlar",
                                 "MADDE 1 – (1) Bu Kanunun amacı; "
                                 "işyerlerinde iş sağlığı ve güvenliğinin"])

    def test_digit_one_after_item_k_is_flagged_not_corrected(self) -> None:
        issues: list[str] = []
        values = ["k) Kurul: İş sağlığı ve güvenliği kurulunu,",
                  "1) Meslek hastalığı: Mesleki risklere"]
        blocks = [Block("text", self.line(i * 100, v, i * 20), "", (0, i*20, 100, i*20+10))
                  for i, v in enumerate(values)]
        assemble_blocks(blocks, {}, issues)
        self.assertIn("ambiguous_digit_one_or_letter_l_marker", issues)
        self.assertEqual(emitted_text(asdict(blocks[1])), values[1])


class TurkishLayoutTests(unittest.TestCase):
    """Satır konumu ve yazı tipine dayanan kurallar; örnekler iki farklı 6331 PDF'inden."""

    LEFT = 100.0
    INDENT = 130.0

    @staticmethod
    def page(*lines: tuple[str, float, float, bool]) -> tuple[list[Word], dict[int, Style]]:
        """Her satır: (metin, x0, punto, kalın)."""
        words: list[Word] = []
        styles: dict[int, Style] = {}
        for row, (value, x0, size, bold) in enumerate(lines):
            for column, text in enumerate(value.split()):
                item = word(len(words), text, x=x0 + column * 12, y=100 + row * 13)
                styles[item["id"]] = Style(size=size, bold=bold, italic=False)
                words.append(item)
        return words, styles

    def test_top_page_number_needs_repetition_and_position(self) -> None:
        for value in ["11647", "11652-1", "11667/11682-1"]:
            words = [word(0, value, x=290, y=70), word(1, "metin", x=100, y=300)]
            kept, removed = separate_noise(words, 842, {TOP_PAGE_NUMBER}, Config(), 595)
            self.assertEqual([w["text"] for w in kept], ["metin"])
            self.assertEqual(removed[0]["reason"], "top_page_number")
            self.assertEqual(len(separate_noise(words, 842, set(), Config(), 595)[0]), 2)
        left = [word(0, "11647", x=100, y=70), word(1, "metin", x=100, y=300)]
        self.assertEqual(len(separate_noise(left, 842, {TOP_PAGE_NUMBER}, Config(), 595)[0]), 2)

    def test_typed_separator_footnotes_leave_article_context(self) -> None:
        words, styles = self.page(
            ("MADDE 7 – (1) Destek sağlanabilir:", self.INDENT, 9, False),
            ("b) Giderler finanse edilir.", self.INDENT, 9, False),
            ("––––––––––", self.LEFT, 8, False),
            ("(1) 6745 sayılı Kanunun (a) bendinin", self.LEFT, 8, False),
            ("(1) numaralı alt bendinde değiştirilmiştir.", self.LEFT + 14, 8, False),
            ("(2) 7033 sayılı Kanunun 86 ncı maddesi", self.LEFT, 8, False))
        body, notes, separator = separate_footnotes(words, styles, [], Layout(body_size=9), Config())
        self.assertEqual([n.metadata["number"] for n in notes], [1, 2])
        self.assertEqual([w["text"] for w in separator], ["––––––––––"])
        context: dict[str, str] = {}
        blocks = text_blocks(body, Config(), [], self.LEFT) + notes
        assemble_blocks(blocks, context, [])
        self.assertEqual(context, {"2": "MADDE 7", "3": "(1)", "4": "b)"})
        self.assertEqual([b.context for b in notes], [{}, {}])
        self.assertTrue(notes[0].markdown.startswith("> (1) 6745"))
        record = {"words": words, "blocks": [asdict(b) for b in blocks],
                  "excluded": [{"reason": "footnote_separator", "words": separator}]}
        self.assertEqual(validate_record(record), [])

    def test_drawn_rule_footnotes_require_smaller_type(self) -> None:
        lines = [("b) Giderler finanse edilir.", self.INDENT, 12, False),
                 ("3 6552 sayılı Kanunun", self.LEFT, 11, False),
                 ("4 7538 sayılı Kanunun", self.LEFT, 11, False)]
        words, styles = self.page(*lines)
        layout = Layout(body_size=12)
        body, notes, _ = separate_footnotes(words, styles, [111.5], layout, Config())
        self.assertEqual([n.metadata["number"] for n in notes], [3, 4])
        self.assertEqual(len(body), 4)
        self.assertEqual(separate_footnotes(words, styles, [], layout, Config())[1], [])
        same_size = {i: Style(size=12, bold=False, italic=False) for i in styles}
        self.assertEqual(separate_footnotes(words, same_size, [111.5], layout, Config())[1], [])

    def test_marker_at_margin_is_running_text(self) -> None:
        words, _ = self.page(
            ("b) 6 ncı maddesinin (b), (c) ve", self.INDENT, 9, False),
            ("(d) bentlerinde belirtilen yükümlülükleri", self.LEFT, 9, False),
            ("c) 8 inci maddesinin", self.INDENT, 9, False))
        issues: list[str] = []
        blocks = text_blocks(words, Config(), issues, self.LEFT)
        assemble_blocks(blocks, {}, issues)
        self.assertEqual([b.context["4"] for b in blocks], ["b)", "c)"])
        self.assertIn("(c) ve (d) bentlerinde", emitted_text(asdict(blocks[0])))
        self.assertIn("marker_at_margin_kept_as_running_text", issues)
        # Sayfa başında devam eden cümle: blok işaretle başlasa da başlık olmaz.
        words, _ = self.page(("(1) numaralı alt bendinde", self.LEFT, 9, False))
        blocks = text_blocks(words, Config(), [], self.LEFT)
        context = {"2": "MADDE 38", "3": "(2)"}
        assemble_blocks(blocks, context, [])
        self.assertEqual((blocks[0].kind, context["3"]), ("text", "(2)"))

    def test_titles_belong_to_the_article_they_name(self) -> None:
        words, styles = self.page(
            ("(4) Maliyeti çalışanlara yansıtamaz.", self.INDENT, 9, False),
            ("BEŞİNCİ BÖLÜM", 240, 9, True),
            ("Çeşitli ve Geçici Hükümler", 220, 9, True),
            ("Ulusal İş Sağlığı Konseyi10", self.INDENT, 9, True),
            ("MADDE 21 – (1) Ülke genelinde", self.INDENT, 9, False),
            ("(2) Konsey kurulmuştur.", self.INDENT, 9, False),
            ("Tahliye", self.INDENT, 9, True),
            ("MADDE 22 – (1) İşveren;", self.INDENT, 9, False))
        blocks = text_blocks(words, Config(), [], self.LEFT)
        label_titles(blocks, styles, [])
        assemble_blocks(blocks, {"1": "DÖRDÜNCÜ BÖLÜM", "2": "MADDE 20"}, [])
        self.assertEqual([b.kind for b in blocks],
                         ["heading", "heading", "section_title", "article_title", "heading",
                          "heading", "article_title", "heading"])
        self.assertEqual(blocks[1].metadata["title"], "Çeşitli ve Geçici Hükümler")
        self.assertEqual(blocks[4].metadata["title"], "Ulusal İş Sağlığı Konseyi")
        self.assertEqual(blocks[3].markdown, "Ulusal İş Sağlığı Konseyi10")
        self.assertEqual(blocks[6].context, {"1": "BEŞİNCİ BÖLÜM", "2": "MADDE 22"})

    def test_title_at_page_end_is_flagged(self) -> None:
        words, styles = self.page(("(2) Konsey kurulmuştur.", self.INDENT, 9, False),
                                  ("Tahliye", self.INDENT, 9, True))
        issues: list[str] = []
        label_titles(text_blocks(words, Config(), [], self.LEFT), styles, issues)
        self.assertEqual(issues, ["title_at_page_end_requires_review"])


class TurkishAnnexTests(unittest.TestCase):
    """Yönetmelik ekleri; örnekler İş Ekipmanları (18318) ve Risk Değerlendirmesi (16925) PDF'lerinden."""

    LEFT = TurkishLayoutTests.LEFT
    INDENT = TurkishLayoutTests.INDENT

    def convert_lines(self, *lines: tuple[str, float, float, bool],
                      context: dict[str, str]) -> list[Block]:
        words, styles = TurkishLayoutTests.page(*lines)
        blocks = text_blocks(words, Config(), [], self.LEFT)
        label_titles(blocks, styles, [])
        assemble_blocks(blocks, context, [])
        for block in blocks:
            self.assertEqual(emitted_text(asdict(block)), " ".join(w["text"] for w in block.words))
        return blocks

    def test_annex_replaces_article_context(self) -> None:
        blocks = self.convert_lines(
            ("EK - I", 280, 9, True),
            ("ASGARİ GEREKLER", 270, 9, True),
            ("1. Genel hususlar", self.INDENT, 9, True),
            ("1.1. Bu ekte belirtilen hususlar uygulanır.", self.INDENT, 9, False),
            ("2.2.4. 29/6/2016 tarihli Yönetmelik", self.INDENT, 9, False),
            ("a) Sağlam yapıda olur,", self.INDENT, 9, False),
            context={"1": "DÖRDÜNCÜ BÖLÜM", "2": "MADDE 17", "3": "(1)"})
        self.assertEqual([list(b.context.values()) for b in blocks],
                         [["EK-I"], ["EK-I"], ["EK-I", "1."], ["EK-I", "1.", "1.1."],
                          ["EK-I", "1.", "2.2.4."], ["EK-I", "1.", "2.2.4.", "a)"]])
        self.assertEqual(blocks[0].metadata["title"], "ASGARİ GEREKLER")
        self.assertEqual(blocks[3].markdown, "### 1.1.\n\nBu ekte belirtilen hususlar uygulanır.")

    def test_annex_heading_forms(self) -> None:
        for value in ["EK - I", "EK-III (Değişik:RG-23/12/2025-33116)", "Ek-1", "EK 2"]:
            with self.subTest(value=value):
                self.assertEqual(heading_level(value, {}), 1)
        for value in ["EK-II’de belirtilen hususlara", "EK-III’ün 1.1 inci maddesi", "EK VE DEĞİŞİKLİK"]:
            with self.subTest(value=value):
                self.assertIsNone(heading_level(value, {}))

    def test_missing_dot_or_space_is_recognized_not_repaired(self) -> None:
        blocks = self.convert_lines(
            ("4.4.1 (Değişik:RG-18/2/2022-31754) İple erişim", self.INDENT, 9, False),
            ("donanımı kullanılarak yapılan çalışmalarda", self.LEFT, 9, False),
            ("4.1.3.1.Risk değerlendirmesi göz önünde", self.INDENT, 9, False),
            context={"1": "EK-II", "2": "4."})
        self.assertEqual([b.context["3"] for b in blocks], ["4.4.1.", "4.1.3.1."])
        self.assertTrue(blocks[0].markdown.startswith("### 4.4.1\n\n(Değişik"))
        self.assertFalse(blocks[1].markdown.startswith("#"))

    def test_decimal_numbers_outside_turkish_structure_are_unchanged(self) -> None:
        self.assertIsNone(heading_level("1.1. Definitions", {}))
        self.assertEqual(heading_level("1.1 Definitions", {}), 2)
        annex = {"1": "EK-I", "2": "1."}
        for value in ["4.1.1’de belirtilen", "30.11.2012 Tarihli", "1,25 Katı"]:
            with self.subTest(value=value):
                self.assertIsNone(heading_level(value, annex))

    def test_section_name_need_not_be_bold(self) -> None:
        blocks = self.convert_lines(
            ("ÜÇÜNCÜ BÖLÜM", self.LEFT, 9, False),
            ("Risk Değerlendirmesi Aşamaları", self.LEFT, 9, False),
            ("Risk değerlendirmesi", self.INDENT, 9, True),
            ("MADDE 7 – (1) Risk değerlendirmesi yapılır.", self.INDENT, 9, False), context={})
        self.assertEqual([b.kind for b in blocks], ["heading", "section_title", "article_title", "heading"])
        self.assertEqual(blocks[0].metadata["title"], "Risk Değerlendirmesi Aşamaları")

    def test_titles_cross_page_boundary(self) -> None:
        words, styles = TurkishLayoutTests.page(("Dokümantasyonun yenilenmesi", self.INDENT, 9, True))
        last = text_blocks(words, Config(), [], self.LEFT)
        label_titles(last, styles, [])
        words, styles = TurkishLayoutTests.page(("MADDE 12 – (1) Risk değerlendirmesi;", self.INDENT, 9, False))
        first = text_blocks(words, Config(), [], self.LEFT)
        label_titles(first, styles, [], last[-1])
        self.assertEqual(first[0].metadata["title"], "Dokümantasyonun yenilenmesi")

    def test_italic_notes_after_typed_rule_end_before_annex(self) -> None:
        words, styles = TurkishLayoutTests.page(
            ("MADDE 17 – (1) Bu Yönetmelik hükümlerini Bakan yürütür.", self.INDENT, 9, False),
            ("____________", self.INDENT, 9, False),
            ("(1) Bu değişiklik yayımı tarihinde", self.INDENT, 9, False),
            ("yürürlüğe girer.", self.LEFT, 9, False),
            ("EK - I", 280, 9, True))
        rows = sorted({w["top"] for w in words})
        layout = Layout(body_size=9)
        self.assertEqual(separate_footnotes(words, styles, [], layout, Config())[1], [])
        for item in words:
            if item["top"] in rows[2:4]:
                styles[item["id"]]["italic"] = True
        body, notes, _ = separate_footnotes(words, styles, [], layout, Config())
        self.assertEqual([n.metadata["number"] for n in notes], [1])
        self.assertEqual(" ".join(w["text"] for w in body[-3:]), "EK - I")

    def test_execution_article_closes_article_context(self) -> None:
        context: dict[str, str] = {"1": "DÖRDÜNCÜ BÖLÜM"}
        blocks = self.convert_lines(
            ("MADDE 17 – (1) Bu Yönetmelik hükümlerini Çalışma Bakanı yürütür.", self.INDENT, 9, False),
            context=context)
        self.assertEqual(blocks[0].context["2"], "MADDE 17")
        self.assertEqual(context, {"1": "DÖRDÜNCÜ BÖLÜM"})



class PageBreakTableTests(unittest.TestCase):
    """Sayfada bölünen tablolar; örnekler İş Ekipmanları (18318) EK-III tablolarından."""

    HEIGHT = 842.0

    def table(self, rows: list[tuple[float, float, list[str]]], bold_rows: tuple[int, ...] = (),
              x: tuple[float, ...] = (100, 200, 300)) -> tuple[list[Block], list[Word], list[str]]:
        """Her satır: (üst, alt, hücre metinleri); boş metin boş hücredir."""
        words: list[Word] = []
        styles: dict[int, Style] = {}
        frames = []
        for r, (top, bottom, texts) in enumerate(rows):
            cells = [(x[c], top, x[c+1], bottom) for c in range(len(texts))]
            frames.append(SimpleNamespace(cells=cells, bbox=(x[0], top, x[-1], bottom)))
            for c, value in enumerate(texts):
                for i, text in enumerate(value.split()):
                    item = word(len(words), text, x=x[c] + 5 + i * 12, y=max(top, 30) + 1)
                    styles[item["id"]] = Style(size=9, bold=r in bold_rows, italic=False)
                    words.append(item)
        found = SimpleNamespace(rows=frames, columns=list(x[:-1]),
                                bbox=(x[0], rows[0][0], x[-1], rows[-1][1]))
        page = SimpleNamespace(height=self.HEIGHT, find_tables=lambda settings: [found])
        page.filter = lambda test: page
        issues: list[str] = []
        blocks, remaining = extract_tables(page, words, Config(), issues, styles)
        for block in blocks:
            self.assertEqual(emitted_text(asdict(block)), " ".join(w["text"] for w in block.words))
        return blocks, remaining, issues

    def test_bold_first_row_becomes_header(self) -> None:
        rows = [(100, 140, ["EKİPMAN ADI", "KONTROL"]), (140, 180, ["Forklift", "1 Yıl"])]
        block = self.table(rows, bold_rows=(0,))[0][0]
        self.assertEqual(block.markdown.splitlines()[0], "| EKİPMAN ADI | KONTROL |")
        self.assertEqual(block.metadata["header"], ["EKİPMAN ADI", "KONTROL"])
        for bold_rows in [(), (0, 1)]:
            with self.subTest(bold_rows=bold_rows):
                block = self.table(rows, bold_rows=bold_rows)[0][0]
                self.assertTrue(block.markdown.startswith("| Column 1 | Column 2 |"))
                self.assertNotIn("header", block.metadata)

    def test_single_row_is_kept_only_at_page_edge(self) -> None:
        cut = self.table([(10, 61, ["Endüstriyel kapılar", "1 Yıl"])])
        self.assertEqual((len(cut[0]), cut[1]), (1, []))
        middle = self.table([(400, 440, ["Endüstriyel kapılar", "1 Yıl"])])
        self.assertEqual((middle[0], len(middle[1])), ([], 4))

    def test_cut_row_inherits_header_and_caption(self) -> None:
        old = self.table([(686, 773, ["EKİPMAN ADI", "KONTROL"]), (796, 847, ["", "Standartlarda süre"])],
                         bold_rows=(0,))[0][0]
        old.metadata["caption"] = "Tablo-5: Endüstriyel raflar"
        new = self.table([(10, 61, ["Endüstriyel kapılar", "belirtilmemişse 1 Yıl"])])[0][0]
        issues: list[str] = []
        link_table(new, old, self.HEIGHT, issues)
        self.assertTrue(new.metadata["continues_previous_page"] and new.metadata["first_row_continues"])
        self.assertEqual(new.metadata["header"], ["EKİPMAN ADI", "KONTROL"])
        self.assertEqual(new.metadata["caption"], "Tablo-5: Endüstriyel raflar")
        self.assertEqual(issues, ["table_row_continues_from_previous_page"])

    def test_row_moved_whole_leaves_no_empty_row_and_is_not_joined(self) -> None:
        old = self.table([(700, 805, ["Elektrik", "1 Yıl"]), (805, 900, ["", ""])])[0][0]
        self.assertEqual(old.metadata["rows"], 1)
        new = self.table([(20, 115, ["Paratoner", "1 Yıl"]), (115, 148, ["Akümülatör", "1 Yıl"])])[0][0]
        link_table(new, old, self.HEIGHT, [])
        self.assertTrue(new.metadata["continues_previous_page"])
        self.assertNotIn("first_row_continues", new.metadata)

    def test_cut_header_is_completed(self) -> None:
        old = self.table([(743, 835, ["EKİPMAN ADI", "DÖNEM (Azami"])], bold_rows=(0,))[0][0]
        new = self.table([(-42, 50, ["", "Süre)"]), (50, 72, ["Kren", "1 Yıl"])])[0][0]
        link_table(new, old, self.HEIGHT, [])
        self.assertEqual(new.metadata["header"], ["EKİPMAN ADI", "DÖNEM (Azami Süre)"])
        self.assertTrue(new.metadata["first_row_completes_header"])

    def test_different_columns_are_a_different_table(self) -> None:
        old = self.table([(700, 740, ["a", "b"]), (740, 830, ["c", "d"])])[0][0]
        new = self.table([(10, 100, ["e", "f"]), (100, 140, ["g", "h"])], x=(100, 230, 300))[0][0]
        link_table(new, old, self.HEIGHT, [])
        self.assertNotIn("continues_previous_page", new.metadata)

    def test_caption_names_the_table_even_across_pages(self) -> None:
        words, styles = TurkishLayoutTests.page(("Tablo-4: Tezgâhların kontrol süreleri", 200, 9, True))
        caption = text_blocks(words, Config(), [], 100)
        label_titles(caption, styles, [])
        self.assertEqual(caption[0].kind, "table_title")
        table = self.table([(28, 115, ["a", "b"]), (115, 148, ["c", "d"])])[0]
        label_titles(table, {}, [], caption[0])
        self.assertEqual(table[0].metadata["caption"], "Tablo-4: Tezgâhların kontrol süreleri")

    def test_space_characters_decide_word_boundaries(self) -> None:
        calls: list[dict[str, object]] = []
        for text, flow in [("süre bir yıl", True), ("aralıksızmetin", False)]:
            page = SimpleNamespace(chars=[{"text": c} for c in text],
                                   extract_words=lambda **options: calls.append(options) or [])
            read_words(page)
            self.assertEqual(calls[-1]["use_text_flow"], flow)
            self.assertEqual(calls[-1]["x_tolerance_ratio"], 0.35 if flow else None)



if __name__ == "__main__":
    unittest.main()
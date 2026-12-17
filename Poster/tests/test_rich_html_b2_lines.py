"""B2 (ТЗ v3 §3): полноценные пустые строки в Rich HTML.

Красная база задокументирована probe'ами (ops/notes/b2_baseline.txt,
b2_baseline2.txt):

- ``A\\n\\nB``       -> ``<p>A</p><p>B</p>``  (пустая строка схлопнута
  в межабзацный отступ — дефект);
- ``<b>A\\n</b>\\nB`` -> ``<p><b>A</b></p><p><b>B</b></p>`` (B ошибочно
  жирный);
- ``A\\n<b>\\nB</b>`` -> ``<p>A</p><p>B</p>`` (тег <b> потерян);
- соседние canonical <p> сливаются; spacer у границы настоящего блока
  отсутствует.

Целевая семантика §3.1: один ``<p>`` на непрерывный inline-участок,
каждый исходный перенос — ``<br>`` в своей позиции. §3.2 (P1): за каждый
дополнительный пустой интервал между настоящими блоками — отдельный
``<p><br></p>``.

Guard'ы (уже зелёные, не должны сломаться): пустая подпись `''`,
`<pre>` с ведущими/конечными пустыми строками, цитата с ``<br>`` и
``expandable``, подсчёт блоков/глубины.
"""

from __future__ import annotations

import unittest

from announcement_format import build_delivery_plan
from rich_html import (
    convert_announcement_rich_html,
    count_rich_blocks,
    max_rich_depth,
)

# Обязательные примеры §3.1 (точная сериализация; эквивалентная форма
# допустима только с сохранением порядка тегов/переносов).
SECTION_31_EXAMPLES = [
    ("A", "<p>A</p>"),
    ("A\nB", "<p>A<br>B</p>"),
    ("A\n\nB", "<p>A<br><br>B</p>"),
    ("A\n\n\nB", "<p>A<br><br><br>B</p>"),
    ("<b>A</b>\n\n<i>B</i>", "<p><b>A</b><br><br><i>B</i></p>"),
    ("<b>A\n\nB</b>", "<p><b>A<br><br>B</b></p>"),
    ("<b>A\n</b>\nB", "<p><b>A<br></b><br>B</p>"),
    ("A\n<b>\nB</b>", "<p>A<br><b><br>B</b></p>"),
    ("A&lt;img&gt;\n\nB", "<p>A&lt;img&gt;<br><br>B</p>"),
]


class RichNewlineAssemblyTests(unittest.TestCase):
    """§3.1: материализация каждого переноса в inline-участке."""

    def test_section_31_examples(self) -> None:
        for source, expected in SECTION_31_EXAMPLES:
            with self.subTest(source=source):
                self.assertEqual(convert_announcement_rich_html(source, ()), expected)

    def test_crlf_normalized_like_lf(self) -> None:
        self.assertEqual(
            convert_announcement_rich_html("A\r\n\r\nB", ()),
            "<p>A<br><br>B</p>",
        )
        self.assertEqual(
            convert_announcement_rich_html("A\r\rB", ()),
            "<p>A<br><br>B</p>",
        )

    def test_tag_events_on_blank_line_kept(self) -> None:
        # Закрывающие/открывающие события на пустой строке не теряются:
        # область действия <b> переживает пустую строку (§3.1 п.1).
        self.assertEqual(
            convert_announcement_rich_html("<b>A\n\nB</b>", ()),
            "<p><b>A<br><br>B</b></p>",
        )

    def test_no_empty_paragraph_from_closing_tags_only(self) -> None:
        # Висячий закрывающий тег (canonical HTML его не порождает) не
        # создаёт «пустого абзаца» и не влияет на переносы: пустая строка
        # между A и B материализуется как обычно (§3.1 п.1, п.4).
        self.assertEqual(
            convert_announcement_rich_html("A\n</b>\nB", ()),
            "<p>A<br><br>B</p>",
        )


class RichPreservedContractsTests(unittest.TestCase):
    """Guard'ы: уже корректные контракты не ломаются новой сборкой."""

    def test_empty_signature_stays_empty(self) -> None:
        self.assertEqual(convert_announcement_rich_html("", ()), "")
        self.assertEqual(convert_announcement_rich_html("   ", ()), "")
        self.assertEqual(convert_announcement_rich_html("<p></p>", ()), "")

    def test_pre_keeps_inner_blank_lines(self) -> None:
        # Граница inline→block с N=2 переносами: spacer по §3.2 P1
        # (пример ТЗ A\n\n<pre>x</pre> → <p>A</p><p><br></p><pre>…);
        # внутренние пустые строки pre сохраняются дословно.
        self.assertEqual(
            convert_announcement_rich_html("A\n\n<pre>\n\nx\n\n</pre>", ()),
            "<p>A</p><p><br></p><pre>\n\nx\n\n</pre>",
        )

    def test_blockquote_keeps_blank_lines_as_br(self) -> None:
        self.assertEqual(
            convert_announcement_rich_html("<blockquote>A\n\nB</blockquote>", ()),
            "<blockquote>A<br><br>B</blockquote>",
        )

    def test_blockquote_expandable_attr_kept(self) -> None:
        self.assertEqual(
            convert_announcement_rich_html(
                "<blockquote expandable>A\n\nB</blockquote>", ()
            ),
            "<blockquote expandable>A<br><br>B</blockquote>",
        )

    def test_counter_depth_on_handwritten_html(self) -> None:
        # Чистый контракт счётчика: max_rich_depth честно считает глубину
        # рукописного Rich HTML (void-теги вложенности не создают).
        # Смешивать его с конвертером нельзя: конвертер исторически
        # расплющивает вложенные цитаты (canonical allowlist их не
        # порождает — вне объёма ТЗ; probe ops/notes/b2_depth_probe.json).
        html = "<blockquote>a<blockquote>b<pre>x</pre></blockquote></blockquote>"
        self.assertEqual(max_rich_depth(html), 3)


class RichBlockBoundarySpacersTests(unittest.TestCase):
    """§3.2 (P1): spacer <p><br></p> у границы настоящего блока."""

    def test_one_blank_line_before_block_gets_one_spacer(self) -> None:
        # A\n\n<pre>x</pre>: один пустой интервал → один spacer (§3.2).
        self.assertEqual(
            convert_announcement_rich_html("A\n\n<pre>x</pre>", ()),
            "<p>A</p><p><br></p><pre>x</pre>",
        )

    def test_two_blank_lines_before_block_get_two_spacers(self) -> None:
        self.assertEqual(
            convert_announcement_rich_html("A\n\n\n<pre>x</pre>", ()),
            "<p>A</p><p><br></p><p><br></p><pre>x</pre>",
        )

    def test_single_newline_before_block_no_spacer(self) -> None:
        # N=1 (простая граница) — без spacer (§3.1 п.3).
        self.assertEqual(
            convert_announcement_rich_html("A\n<pre>x</pre>", ()),
            "<p>A</p><pre>x</pre>",
        )

    def test_spacer_after_block_to_text(self) -> None:
        # Граница block → inline с пустой строкой — spacer перед следующим <p>.
        self.assertEqual(
            convert_announcement_rich_html("<pre>x</pre>\n\nB", ()),
            "<pre>x</pre><p><br></p><p>B</p>",
        )

    def test_spacer_between_two_blocks(self) -> None:
        # Граница block → block без пустых строк (N=0): сам структурный
        # переход заменяет перенос, spacer не нужен (§3.1 п.3, §3.2 P1).
        self.assertEqual(
            convert_announcement_rich_html("<pre>x</pre>\n<pre>y</pre>", ()),
            "<pre>x</pre><pre>y</pre>",
        )


class RichLimitsTests(unittest.TestCase):
    """Лимиты (§3.2): 500 блоков, глубина, интеграция с планом доставки."""

    def test_five_hundred_real_blocks_counted(self) -> None:
        # Настоящие блоки (цитаты), не «много \n\n в одном <p>».
        source = "".join(f"<blockquote>Блок {i}</blockquote>\n\n" for i in range(500))
        html = convert_announcement_rich_html(source.rstrip("\n"), ())
        self.assertGreaterEqual(count_rich_blocks(html), 500)

    def test_delivery_plan_rich_payload_keeps_blank_lines(self) -> None:
        # >4096 видимых символов с пустыми строками → Rich; в payload
        # пустые строки материализованы <br><br>, а не границами абзацев.
        text = "Заголовок\n\n" + "Строка контента с текстом.\n\n" * 420
        plan = build_delivery_plan(text, ())
        payload = plan.rich_payload
        assert payload is not None  # mypy: сужение после assertIsNotNone
        rich_html = payload["html"]
        self.assertIn("<br><br>", rich_html)
        self.assertIn("Заголовок", rich_html)


if __name__ == "__main__":
    unittest.main()

"""Преобразование канонического HTML «Лекала» в Rich HTML Telegram.

Канонический безопасный HTML (utils/tg_html.py + template_compiler.py) —
источник истины; конвертер работает ТОЛЬКО на транспортном уровне (ТЗ §6):
значения кирпичиков и замороженный payload не изменяются, обратный переход
в обычное сообщение всегда идёт от исходного канонического HTML.

Вход — доверенный канонический HTML: теги уже проверены allow-листом
`utils/tg_html.py`, текст узлов экранирован. Выход — Rich HTML: явные
`<p>`/`<br>` вместо `\n` (ТЗ §6.2), переоткрытие форматирования на границах
абзацев (ТЗ §6.3.5), медиа-префикс только из доверенного списка фотографий.

Пользовательский текст, похожий на разметку (`<tg-button>`, `<script>`,
`<img>`, `<tg-collage>`), в каноническом HTML уже экранирован как сущности —
конвертер сохраняет его текстом узлов и сам создаёт структурные элементы
исключительно из доверенных данных (ТЗ §6.3).

Только stdlib: модуль не зависит от Telegram-транспорта и БД (дно графа
импортов).
"""

from __future__ import annotations

import html as html_module
from html.parser import HTMLParser
from typing import Any, Sequence

# Невидимые символы (маркер пустой подписи `delivery.EMPTY_CAPTION_TEXT`,
# word joiner, BOM). Строка только из них считается пустой — семантика
# `delivery.visible_text`, продублирована локально, чтобы rich_html оставался
# без внутренних зависимостей проекта.
_INVISIBLE_CHARS = ("\u200b", "\u2060", "\ufeff")

# Строчные элементы канонического HTML (utils/tg_html.py: 424–460) — все
# имеют прямые аналоги в Rich HTML (сверено с botapi.txt 2026-12-16).
_INLINE_TAGS = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "ins",
        "s",
        "strike",
        "del",
        "code",
        "a",
        "tg-spoiler",
        "span",
        "tg-emoji",
        "tg-time",
    }
)

# Блочные элементы канонического HTML.
_BLOCK_TAGS = frozenset({"blockquote", "pre"})

# Пустые (void) элементы: эмиссия самозакрывающимся тегом, в стек не идут.
# В каноническом HTML их нет — чисто защитная ветка.
_VOID_TAGS = frozenset({"br", "img"})


def _is_blank(text: str) -> bool:
    """Строка без видимого содержимого (невидимые маркеры не считаются)."""
    value = text
    for char in _INVISIBLE_CHARS:
        value = value.replace(char, "")
    return value.strip() == ""


def _escape_text(text: str) -> str:
    """Текст узла: `&`, `<`, `>` экранируются, кавычки остаются литеральными."""
    return html_module.escape(text, quote=False)


def _render_attrs(attrs: Sequence[tuple[str, str | None]]) -> str:
    """Атрибуты канонического тега (уже allow-листом): None — булев флаг."""
    parts: list[str] = []
    for name, value in attrs:
        if value is None:
            parts.append(f" {name}")
        else:
            parts.append(f' {name}="{html_module.escape(value, quote=True)}"')
    return "".join(parts)


class _Tokenizer(HTMLParser):
    """Плоский поток событий доверенного канонического HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.events: list[tuple] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.events.append(("open", tag, tuple(attrs)))

    def handle_endtag(self, tag: str) -> None:
        self.events.append(("close", tag))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.events.append(("open", tag, tuple(attrs)))
        self.events.append(("close", tag))

    def handle_data(self, data: str) -> None:
        if data:
            self.events.append(("text", data))


def _tokenize(canonical_html: str) -> list[tuple]:
    tokenizer = _Tokenizer()
    tokenizer.feed(canonical_html)
    return tokenizer.events


def _split_lines(events: list[tuple]) -> list[list[tuple]]:
    """
    Делит поток событий на строки по `\n` текстовых узлов.

    Канонический HTML собирается построчно (template_compiler.py ~700–770):
    `\n` — разделитель строк, а форматирование МОЖЕТ пересекать `\n` внутри
    тега — поэтому деление идёт по событиям, а не по сырому тексту.

    Внутри `<pre>` переносы — часть содержимого: текст не делится, весь блок
    остаётся в одной строке-корзине (raw-режим сборщика).
    """
    lines: list[list[tuple]] = [[]]
    pre_depth = 0
    for ev in events:
        kind = ev[0]
        if kind == "open" and ev[1] == "pre":
            pre_depth += 1
            lines[-1].append(ev)
            continue
        if kind == "close" and ev[1] == "pre":
            pre_depth = max(0, pre_depth - 1)
            lines[-1].append(ev)
            continue
        if kind == "text" and pre_depth == 0 and "\n" in ev[1]:
            for idx, part in enumerate(ev[1].split("\n")):
                if idx:
                    lines.append([])  # перенос строки → следующая строка
                if part:
                    lines[-1].append(("text", part))
            continue
        lines[-1].append(ev)
    return lines


def _line_is_blank(line: list[tuple]) -> bool:
    """Строка без видимого текста (теги без текста пустоту не создают)."""
    return not any(
        ev[0] == "text" and not _is_blank(ev[1]) for ev in line
    )


def _line_opens_block(line: list[tuple]) -> bool:
    """Первое содержательное событие строки — открытие блочного элемента.

    Для ленивого межстрочного <br>: если строка начинается блочным
    элементом (`<pre>`/`<blockquote>`), сам блок служит разделителем и
    дополнительный `<br>` не нужен (иначе получалось `<p>до<br></p>`).
    """
    for ev in line:
        kind = ev[0]
        if kind == "open":
            return ev[1] in _BLOCK_TAGS
        if kind == "text" and not _is_blank(ev[1]):
            return False
        # close-события и чистый пробел ответа не меняют: сканируем дальше
    return False


class _Assembler:
    """
    Сборка Rich HTML из строк событий.

    Правила (ТЗ §6.2, детерминированные):

    - абзац = максимальный прогон непустых строк, склеенный `<br>`;
    - один пустой интервал между контентом = граница абзаца;
    - каждый ДОПОЛНИТЕЛЬНЫЙ пустой интервал = ведущий `<br>` следующего
      абзаца (исходное количество переносов сохраняется);
    - форматирование, пересекающее границу абзаца, закрывается на флашe и
      переоткрывается в начале следующего абзаца (ТЗ §6.3.5);
    - внутри `<blockquote>` переносы → `<br>` (без вложенных `<p>`);
    - содержимое `<pre>` проходит как есть (переносы литеральны);
    - начальные/конечные пустые строки не переносятся в результат.
    """

    def __init__(self) -> None:
        self.out: list[str] = []
        self.paragraph: list[str] = []
        self.paragraph_open = False
        # Строчные теги, открытые прямо сейчас (внутри текущего абзаца/цитаты).
        self.open_stack: list[tuple[str, tuple]] = []
        # Стек, переживший границу абзаца или блока: закрыт, но будет
        # переоткрыт (форматирование через пустую строку / вокруг блока).
        self.carried: list[tuple[str, tuple]] = []
        self.empty_run = 0  # пустые строки между двумя содержательными
        self.quote_depth = 0
        self.quote_attrs: tuple = ()
        self.quote_buffer: list[str] = []
        self.quote_has_content = False
        self.pre_depth = 0

    # —— вспомогательные ——————————————————————————————————————————————

    def _emit(self, piece: str) -> None:
        (self.quote_buffer if self.quote_depth else self.paragraph).append(piece)

    def _emit_text(self, text: str) -> None:
        self._emit(_escape_text(text))

    def _emit_open(self, tag: str, attrs: tuple) -> None:
        self._emit(f"<{tag}{_render_attrs(attrs)}>")

    def _emit_close(self, tag: str) -> None:
        self._emit(f"</{tag}>")

    def _close_stack(self) -> None:
        for tag, _attrs in reversed(self.open_stack):
            self._emit_close(tag)

    def _flush_paragraph(self) -> None:
        if not self.paragraph_open:
            return
        self._close_stack()
        if self.paragraph:
            # Пустой абзац (например, перед открытием блочного элемента)
            # не создаёт элемента: границей служит сам блок.
            self.out.append("<p>" + "".join(self.paragraph) + "</p>")
        self.carried = list(self.open_stack)
        self.open_stack = []
        self.paragraph = []
        self.paragraph_open = False

    def _start_paragraph(self, padding_breaks: int) -> None:
        if padding_breaks > 0:
            self.paragraph.append("<br>" * padding_breaks)
        for tag, attrs in self.carried:
            self._emit_open(tag, attrs)
            self.open_stack.append((tag, attrs))
        self.carried = []
        self.paragraph_open = True

    def _close_inline(self, tag: str) -> None:
        """Закрытие строчного тега с автокоррекцией вложенности.

        Для сбалансированного канонического HTML это точное закрытие;
        защита на случай рассинхрона: закрываются все теги до совпадения
        включительно, охватывающие переоткрываются (вывод всегда корректен).
        """
        target = None
        for idx in range(len(self.open_stack) - 1, -1, -1):
            if self.open_stack[idx][0] == tag:
                target = idx
                break
        if target is None:
            return  # свободный закрывающий тег игнорируется
        popped = self.open_stack[target:]
        del self.open_stack[target:]
        for opened_tag, _attrs in reversed(popped):
            self._emit_close(opened_tag)
        for reopened_tag, attrs in popped[:-1]:
            self._emit_open(reopened_tag, attrs)
            self.open_stack.append((reopened_tag, attrs))

    # —— события ———————————————————————————————————————————————————————

    def _emit_events(self, line: list[tuple]) -> None:
        for ev in line:
            kind = ev[0]
            if self.pre_depth > 0:
                # Raw-режим: содержимое <pre> как есть (переносы литеральны).
                if kind == "open":
                    tag = ev[1]
                    self.out_and_quote_safe_open(tag, ev[2])
                elif kind == "close":
                    self.out.append(f"</{ev[1]}>")
                    if ev[1] == "pre":
                        self.pre_depth -= 1
                else:
                    self.out.append(_escape_text(ev[1]))
                continue
            if kind == "open":
                self._handle_open(ev[1], ev[2])
            elif kind == "close":
                self._handle_close(ev[1])
            else:
                self._emit_text(ev[1])

    def out_and_quote_safe_open(self, tag: str, attrs: tuple) -> None:
        """Открытие тега в raw-режиме (внутри <pre>): passthrough в выход."""
        self.out.append(f"<{tag}{_render_attrs(attrs)}>")

    def _handle_open(self, tag: str, attrs: tuple) -> None:
        if tag in _VOID_TAGS:
            # void: самозакрывающийся, в стек не идёт
            self._emit(f"<{tag}{_render_attrs(attrs)}/>")
            return
        if tag in _BLOCK_TAGS:
            # Граница блочного элемента: межстрочный <br> перед ним не
            # материализуется (решается в assemble через _line_opens_block) —
            # разделителем служит сам блок.
            if tag == "blockquote":
                self._flush_paragraph()
                self.quote_depth += 1
                self.quote_attrs = attrs
                self.quote_buffer = []
                self.quote_has_content = False
                return
            # pre: raw-режим начинается с этого тега
            self._flush_paragraph()
            self.pre_depth += 1
            self.out.append(f"<{tag}{_render_attrs(attrs)}>")
            return
        if tag in _INLINE_TAGS:
            self._emit_open(tag, attrs)
            self.open_stack.append((tag, attrs))
            return
        # Неизвестный тег (канонический HTML его не создаёт): развернуть,
        # сохранив текст узлов.
        return

    def _handle_close(self, tag: str) -> None:
        if self.pre_depth > 0:
            return  # обработано в raw-ветке _emit_events
        if tag == "blockquote" and self.quote_depth > 0:
            self._close_stack()  # защиты ради: неопечатанные строчные теги
            self.carried = list(self.open_stack)
            self.open_stack = []
            self.out.append(
                f"<blockquote{_render_attrs(self.quote_attrs)}>"
                + "".join(self.quote_buffer)
                + "</blockquote>"
            )
            self.quote_depth -= 1
            self.quote_buffer = []
            return
        if tag == "pre" and self.pre_depth > 0:
            return  # обработано в raw-ветке
        if tag in _INLINE_TAGS:
            self._close_inline(tag)
            return
        return

    # —— строки ————————————————————————————————————————————————————————

    def assemble(self, lines: list[list[tuple]]) -> str:
        while lines and _line_is_blank(lines[0]):
            lines.pop(0)
        while lines and _line_is_blank(lines[-1]):
            lines.pop()
        for line in lines:
            if _line_is_blank(line):
                if self.quote_depth > 0:
                    self.quote_buffer.append("<br>")
                else:
                    self.empty_run += 1
                continue
            if self.quote_depth > 0:
                if self.quote_buffer:
                    self.quote_buffer.append("<br>")
                self._emit_events(line)
                continue
            if self.paragraph_open:
                if self.empty_run == 0:
                    if not _line_opens_block(line):
                        # Межстрочный <br> материализуется только перед
                        # строчным содержимым; перед блочным элементом
                        # разделителем служит сам блок (дефект `<p>до<br></p>`).
                        self.paragraph.append("<br>")
                else:
                    self._flush_paragraph()
                    self._start_paragraph(max(0, self.empty_run - 1))
            else:
                self._start_paragraph(max(0, self.empty_run - 1))
            self.empty_run = 0
            self._emit_events(line)
        self._flush_paragraph()
        return "".join(self.out)


def _convert(canonical_html: str) -> str:
    """Канонический HTML → тело Rich HTML (без медиа-префикса)."""
    normalized = canonical_html.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return ""
    lines = _split_lines(_tokenize(normalized))
    return _Assembler().assemble(lines)


# —— медиа-префикс (ТЗ §5.2–5.4) ———————————————————————————————————————


def _img_ref(index: int) -> str:
    return f'<img src="tg://photo?id=photo_{index}"/>'


def rich_media_prefix(photos: Sequence[str]) -> str:
    """
    Первый блок Rich HTML из фотографий анонса.

    1 фото — одиночный photo block; 2+ — ОДИН нативный `<tg-collage>`
    (ТЗ §5.3 запрещает слайд-шоу, отдельные фото-блоки и склейку JPEG).
    Без фото — пустая строка (ТЗ §5.4: никаких пустых медиаэлементов).
    """
    if not photos:
        return ""
    if len(photos) == 1:
        return _img_ref(0)
    return "<tg-collage>" + "".join(
        _img_ref(index) for index in range(len(photos))
    ) + "</tg-collage>"


def rich_media_payload(photos: Sequence[str]) -> tuple[dict[str, Any], ...]:
    """
    Поле `media` для `InputRichMessage` (официальная схема Bot API).

    Идентификаторы детерминированы (`photo_0`, `photo_1`, …) и совпадают
    со ссылками `tg://photo?id=…` в HTML; `media.media` — фактический
    Telegram file_id. Идентификаторы уникальны, 1–64 символа A-Za-z0-9_-.
    """
    return tuple(
        {"id": f"photo_{index}", "media": {"type": "photo", "media": file_id}}
        for index, file_id in enumerate(photos)
    )


def convert_announcement_rich_html(
    canonical_html: str, photos: Sequence[str]
) -> str:
    """Полный Rich HTML анонса: медиа-префикс + текст ниже фотографий."""
    return rich_media_prefix(photos) + _convert(canonical_html)


# —— структурные измерения итогового Rich HTML (ТЗ §14) —————————————————

_RICH_BLOCK_TAGS = frozenset({"p", "blockquote", "pre", "tg-collage", "img"})


def count_rich_blocks(rich_html: str) -> int:
    """Число блоков Rich HTML: абзацы, цитаты, pre, коллаж, медиа-элементы."""
    parser = _Tokenizer()
    parser.feed(rich_html)
    return sum(
        1 for ev in parser.events if ev[0] == "open" and ev[1] in _RICH_BLOCK_TAGS
    )


def max_rich_depth(rich_html: str) -> int:
    """Максимальная вложенность тегов (форматирование + блоки).

    Void-теги (`<br>`, `<img/>`) вложенности не создают: открывающий тег
    `<br>` парсится как start без end и иначе завышал бы глубину.
    """
    parser = _Tokenizer()
    parser.feed(rich_html)
    depth = 0
    deepest = 0
    for ev in parser.events:
        if ev[0] == "open" and ev[1] not in _VOID_TAGS:
            depth += 1
            deepest = max(deepest, depth)
        elif ev[0] == "close" and ev[1] not in _VOID_TAGS:
            depth = max(0, depth - 1)
    return deepest

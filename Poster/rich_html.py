"""Преобразование канонического HTML «Лекала» в Rich HTML Telegram.

Канонический безопасный HTML (utils/tg_html.py + template_compiler.py) —
источник истины; конвертер работает ТОЛЬКО на транспортном уровне (ТЗ §6):
значения кирпичиков и замороженный payload не изменяются, обратный переход
в обычное сообщение всегда идёт от исходного канонического HTML.

Вход — доверенный канонический HTML: теги уже проверены allow-листом
`utils/tg_html.py`, текст узлов экранирован. Выход — Rich HTML: один `<p>`
на непрерывный inline-участок, каждый исходный перенос — явный `<br>` в
своей позиции (ТЗ §3.1), переоткрытие форматирования после границ (ТЗ
§6.3.5), медиа-префикс только из доверенного списка фотографий.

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


def _newline_events(events: list[tuple]) -> list[tuple]:
    """
    Текстовые узлы → события с явным переносом (ТЗ §3.1).

    Каждый исходный `\\n` текстового узла вне `<pre>` материализуется
    отдельным событием ``("newline",)`` в своей позиции; внутри `<pre>`
    переносы — часть содержимого и проходят как есть. Второй перенос из
    void-тегов не возникает: break вводят только текстовые узлы
    (`_Tokenizer` не порождает событий из `<br>`).
    """
    result: list[tuple] = []
    pre_depth = 0
    for ev in events:
        kind = ev[0]
        if kind == "open" and ev[1] == "pre":
            pre_depth += 1
            result.append(ev)
            continue
        if kind == "close" and ev[1] == "pre":
            pre_depth = max(0, pre_depth - 1)
            result.append(ev)
            continue
        if kind == "text" and pre_depth == 0:
            for idx, part in enumerate(ev[1].split("\n")):
                if idx:
                    result.append(("newline",))
                if part:
                    result.append(("text", part))
            continue
        result.append(ev)
    return result


class _Assembler:
    """
    Сборка Rich HTML из потока событий (ТЗ §3.1, детерминированная).

    Стратегия «одного ``<p>``»: один абзац на непрерывный inline-участок
    между настоящими блочными элементами; каждый исходный перенос
    материализуется ``<br>`` в своей позиции («пустая строка» — два
    соседних ``<br>``). Отложенные события (переносы, открывающие и
    закрывающие теги) воспроизводятся строго в исходном порядке при
    следующем содержательном событии: текст после ``</b>`` не становится
    жирным, тег на пустой строке не теряется (§3.1 п.1).

    Границы настоящих блоков (§3.2 P1): структурный переход поглощает один
    исходный перенос, каждый ДОПОЛНИТЕЛЬНЫЙ пустой интервал между блоками —
    отдельный ``<p><br></p>`` (N=0/1 — без spacer'ов, §3.1 п.3).

    ``<pre>`` — raw-режим: содержимое как есть, переносы литеральны.
    ``<blockquote>`` — каждый перенос один ``<br>``; строчный стек,
    пересекающий границу абзаца или блока, закрывается и переоткрывается
    (§3.1 п.2). Начальные/конечные пустые строки не переносятся в результат
    (внешний trim); абзац без видимого текста не создаётся.
    """

    def __init__(self) -> None:
        self.out: list[str] = []
        self.paragraph: list[str] = []
        self.paragraph_open = False
        self.paragraph_has_text = False
        # Строчные теги, открытые прямо сейчас (внутри текущего абзаца).
        self.open_stack: list[tuple[str, tuple]] = []
        # Стек, переживший границу абзаца или блока: закрыт, но будет
        # переоткрыт в начале следующего абзаца.
        self.carried: list[tuple[str, tuple]] = []
        # Отложенные события текущего inline-участка (переносы и теги,
        # §3.1 п.3): воспроизводятся в исходном порядке при следующем
        # содержательном событии или учитываются на границе блока.
        self.pending: list[tuple] = []
        self.saw_content = False  # видимый контент уже выводился (внешний trim)
        self.after_block = False  # только что закрылся настоящий блок
        self.quote_depth = 0
        self.quote_attrs: tuple = ()
        self.quote_buffer: list[str] = []
        self.pre_depth = 0

    # —— вспомогательные ———————————————————————————————————————

    def _emit(self, piece: str) -> None:
        (self.quote_buffer if self.quote_depth else self.paragraph).append(piece)

    def _emit_text(self, text: str) -> None:
        self._emit(_escape_text(text))
        if not _is_blank(text):
            self.saw_content = True
            self.paragraph_has_text = True

    def _emit_open(self, tag: str, attrs: tuple) -> None:
        self._emit(f"<{tag}{_render_attrs(attrs)}>")

    def _emit_close(self, tag: str) -> None:
        self._emit(f"</{tag}>")

    def _close_stack(self) -> None:
        for tag, _attrs in reversed(self.open_stack):
            self._emit_close(tag)

    def _open_paragraph(self) -> None:
        """Открыть абзац, переоткрыв переносимый строчный стек."""
        if self.paragraph_open:
            return
        for tag, attrs in self.carried:
            self._emit_open(tag, attrs)
            self.open_stack.append((tag, attrs))
        self.carried = []
        self.paragraph_open = True

    def _flush_paragraph(self) -> None:
        if not self.paragraph_open:
            return
        self._close_stack()
        if self.paragraph_has_text:
            self.out.append("<p>" + "".join(self.paragraph) + "</p>")
        # Абзац без видимого текста (только теги/пробельные узлы) элемента
        # не создаёт — контракт пустой подписи и внешний trim сохраняются.
        self.carried = list(self.open_stack)
        self.open_stack = []
        self.paragraph = []
        self.paragraph_open = False
        self.paragraph_has_text = False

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

    # —— отложенные события (§3.1 п.3) —————————————————————————

    def _replay_pending(self) -> None:
        """Воспроизвести отложенные события в исходном порядке."""
        pending, self.pending = self.pending, []
        for ev in pending:
            if ev[0] == "newline":
                if self.quote_depth:
                    self.quote_buffer.append("<br>")
                else:
                    self._open_paragraph()
                    self.paragraph.append("<br>")
            elif ev[0] == "open":
                self._open_paragraph()
                if ev[1] in _VOID_TAGS:
                    self._emit(f"<{ev[1]}{_render_attrs(ev[2])}/>")
                else:
                    self._emit_open(ev[1], ev[2])
                    self.open_stack.append((ev[1], ev[2]))
            else:
                self._close_inline(ev[1])

    def _before_content(self) -> None:
        """Подготовка к содержательному событию (текст, тег, void)."""
        if not self.pending:
            self.after_block = False
            return
        if not self.saw_content:
            # Внешний trim: ведущие пустые строки не переносятся в
            # результат; теги на них не теряются (проиграются дальше).
            self.pending = [ev for ev in self.pending if ev[0] != "newline"]
            if not self.pending:
                self.after_block = False
                return
        if self.after_block and all(ev[0] == "newline" for ev in self.pending):
            # block → inline (§3.1 п.3): переход поглощает один перенос,
            # каждый дополнительный — отдельный spacer (§3.2 P1).
            for _ in range(len(self.pending) - 1):
                self.out.append("<p><br></p>")
            self.pending = []
            self.after_block = False
            return
        self._replay_pending()
        self.after_block = False

    # —— события ———————————————————————————————————————————————

    def _inline_open(self, tag: str, attrs: tuple) -> None:
        if self.quote_depth:
            self._emit_open(tag, attrs)
            self.open_stack.append((tag, attrs))
            return
        if self.pending:
            self.pending.append(("open", tag, attrs))  # §3.1 п.3: порядок
            return
        self._open_paragraph()
        self._emit_open(tag, attrs)
        self.open_stack.append((tag, attrs))

    def _void(self, tag: str, attrs: tuple) -> None:
        if self.quote_depth:
            self._emit(f"<{tag}{_render_attrs(attrs)}/>")
            return
        if self.pending:
            self.pending.append(("open", tag, attrs))
            return
        self._open_paragraph()
        self._emit(f"<{tag}{_render_attrs(attrs)}/>")
        self.saw_content = True

    def _inline_close(self, tag: str) -> None:
        if self.quote_depth:
            self._close_inline(tag)
            return
        if self.pending:
            self.pending.append(("close", tag))
            return
        self._close_inline(tag)

    def _text(self, text: str) -> None:
        if self.quote_depth:
            self._emit_text(text)
            return
        if not self.paragraph_open and not self.open_stack and _is_blank(text):
            return  # пробельный узел вне абзаца не открывает абзац
        self._before_content()
        self._open_paragraph()
        self._emit_text(text)

    def _open_block(self, tag: str, attrs: tuple) -> None:
        # Отложенные теги материализуются в ТЕКУЩЕМ абзаце (их позиция —
        # до блока); первый отложенный перенос поглощает структурный
        # переход, каждый дополнительный — spacer (§3.2 P1).
        pending, self.pending = self.pending, []
        if not self.saw_content:
            pending = [ev for ev in pending if ev[0] != "newline"]
        spacers = 0
        consumed_one = False
        for ev in pending:
            if ev[0] == "newline":
                if not consumed_one:
                    consumed_one = True
                else:
                    spacers += 1
            elif ev[0] == "open":
                self._open_paragraph()
                if ev[1] in _VOID_TAGS:
                    self._emit(f"<{ev[1]}{_render_attrs(ev[2])}/>")
                else:
                    self._emit_open(ev[1], ev[2])
                    self.open_stack.append((ev[1], ev[2]))
            else:
                self._close_inline(ev[1])
        self._flush_paragraph()
        for _ in range(spacers):
            self.out.append("<p><br></p>")
        self.after_block = False
        self.saw_content = True
        if tag == "blockquote":
            # Открывающий тег цитаты эмитится ровно один раз — в
            # _close_block вместе с буфером; немедленная эмиссия здесь
            # давала бы двойной <blockquote> в выводе.
            self.quote_depth += 1
            self.quote_attrs = attrs
            self.quote_buffer = []
        else:
            self.out.append(f"<{tag}{_render_attrs(attrs)}>")
            self.pre_depth += 1

    def _close_block(self, tag: str) -> None:
        if tag == "blockquote" and self.quote_depth:
            self._close_stack()  # защиты ради: неопечатанные строчные теги
            self.out.append(
                f"<blockquote{_render_attrs(self.quote_attrs)}>"
                + "".join(self.quote_buffer)
                + "</blockquote>"
            )
            self.quote_depth -= 1
            self.quote_buffer = []
            self.open_stack = []
            self.after_block = True
            return
        if tag == "pre" and self.pre_depth:
            self.pre_depth -= 1
            self.out.append("</pre>")
            self.after_block = True

    def assemble(self, events: list[tuple]) -> str:
        for ev in events:
            kind = ev[0]
            if self.pre_depth:
                # Raw-режим: содержимое <pre> как есть (переносы литеральны).
                if kind == "open":
                    self.out.append(f"<{ev[1]}{_render_attrs(ev[2])}>")
                    if ev[1] == "pre":
                        self.pre_depth += 1
                elif kind == "close":
                    self.out.append(f"</{ev[1]}>")
                    if ev[1] == "pre":
                        self.pre_depth -= 1
                        self.after_block = True
                elif kind == "text":
                    self.out.append(_escape_text(ev[1]))
                else:  # ("newline",) внутри pre не возникает; защита:
                    self.out.append("\n")
                continue
            if kind == "open":
                tag = ev[1]
                if tag in _BLOCK_TAGS:
                    self._open_block(tag, ev[2])
                elif tag in _INLINE_TAGS:
                    self._inline_open(tag, ev[2])
                elif tag in _VOID_TAGS:
                    self._void(tag, ev[2])
                # неизвестный тег: развернуть, сохранив текст узлов
            elif kind == "close":
                tag = ev[1]
                if tag in _BLOCK_TAGS:
                    self._close_block(tag)
                elif tag in _INLINE_TAGS or tag in _VOID_TAGS:
                    self._inline_close(tag)
                # неизвестный тег игнорируется; void не создаёт второй break
            elif kind == "text":
                self._text(ev[1])
            else:  # ("newline",)
                if self.quote_depth:
                    self.quote_buffer.append("<br>")
                else:
                    self.pending.append(("newline",))
        self._flush_paragraph()
        return "".join(self.out)


def _convert(canonical_html: str) -> str:
    """Канонический HTML → тело Rich HTML (без медиа-префикса)."""
    normalized = canonical_html.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return ""
    return _Assembler().assemble(_newline_events(_tokenize(normalized)))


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
    return (
        "<tg-collage>"
        + "".join(_img_ref(index) for index in range(len(photos)))
        + "</tg-collage>"
    )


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


def convert_announcement_rich_html(canonical_html: str, photos: Sequence[str]) -> str:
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

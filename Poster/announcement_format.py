"""Единый план доставки анонса: автоматический выбор формата.

ТЗ §2/§4: формат — технический производный от содержимого (фотографии ×
длина видимого текста), без ручного выбора, без настройки пользователя и
без нового типа шаблона. Переход работает в обе стороны: план строится
заново при каждом изменении анонса.

Единая матрица (ТЗ §2.1; ровно 4096/1024 остаются в обычном формате):

| Фото | Длина видимого текста | Формат |
|---|---|---|
| 0   | <= 4096 | TEXT  |
| 0   | > 4096  | RICH  |
| 1   | <= 1024 | PHOTO |
| 1   | > 1024  | RICH  |
| 2–10 | <= 1024 | ALBUM |
| 2–10 | > 1024  | RICH  |

Клавиатурный контракт (ТЗ §9): TEXT/PHOTO/RICH несут inline-клавиатуру на
контенте (отдельная панель не нужна), ALBUM требует отдельной панели.

Модуль не зависит от обработчиков Telegram и БД: только измерение длины
(template_compiler/announcement_wizard) и конвертер Rich HTML (rich_html).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence

from announcement_wizard import visible_announcement_text
from delivery import ANNOUNCEMENT_PHOTO_LIMIT, media_batches
from rich_html import (
    convert_announcement_rich_html,
    count_rich_blocks,
    max_rich_depth,
    rich_media_payload,
)
from template_compiler import (
    ANNOUNCEMENT_CAPTION_LIMIT,
    ANNOUNCEMENT_TEXT_LIMIT,
    visible_text_length,
)

# Официальные лимиты Rich Message (Bot API, core.telegram.org/bots/api
# #rich-message-limits; сверено дословно с botapi.txt 2026-12-16):
# до 32768 UTF-8 СИМВОЛОВ текста (не байтов и не UTF-16 units — ТЗ §3.1),
# до 500 блоков, до 16 уровней вложенности, до 50 медиафайлов.
RICH_TEXT_LIMIT = 32768
RICH_BLOCK_LIMIT = 500
RICH_DEPTH_LIMIT = 16
RICH_MEDIA_LIMIT = 50

__all__ = [
    "ANNOUNCEMENT_CAPTION_LIMIT",
    "ANNOUNCEMENT_PHOTO_LIMIT",
    "ANNOUNCEMENT_TEXT_LIMIT",
    "RICH_BLOCK_LIMIT",
    "RICH_DEPTH_LIMIT",
    "RICH_MEDIA_LIMIT",
    "RICH_TEXT_LIMIT",
    "AnnouncementDeliveryPlan",
    "AnnouncementFormat",
    "AnnouncementPhotoLimitError",
    "AnnouncementRichLimitError",
    "RichCapacityCheck",
    "build_delivery_plan",
    "check_rich_capacity",
    "choose_announcement_format",
    "rich_capacity_refusal",
    "rich_text_length",
]


class AnnouncementFormat(str, Enum):
    """Формат фактического сообщения анонса (ТЗ §4)."""

    TEXT = "text"
    PHOTO = "photo"
    ALBUM = "album"
    RICH = "rich"


class AnnouncementPhotoLimitError(ValueError):
    """Больше фотографий, чем разрешено продуктом (лимит не меняется)."""

    def __init__(self, photo_count: int) -> None:
        self.photo_count = photo_count
        super().__init__(
            f"Too many announcement photos: {photo_count} "
            f"> {ANNOUNCEMENT_PHOTO_LIMIT}."
        )


@dataclass(frozen=True)
class RichCapacityCheck:
    """Проверка помещаемости анонса в Rich Message (ТЗ §14)."""

    fits: bool
    reason: str | None  # "text" | "blocks" | "depth" | "media" | None
    text_length: int  # кодовые точки видимого текста (метрика Bot API)
    block_count: int
    max_depth: int
    media_count: int


class AnnouncementRichLimitError(ValueError):
    """
    Анонс не помещается даже в Rich Message: доставить нельзя (ТЗ §14).

    Не «слишком длинный для обычного сообщения» (это условие переключения
    формата), а реальный блокер: превышен лимит самого Rich Message.
    """

    def __init__(self, check: RichCapacityCheck) -> None:
        self.check = check
        super().__init__(
            f"Announcement exceeds Rich Message limits: {check.reason}."
        )


def rich_text_length(rendered_html: str) -> int:
    """Длина видимого текста в кодовых точках (метрика Rich Message).

    Спецификация считает UTF-8 СИМВОЛЫ, а не байты и не UTF-16 units
    (ТЗ §3.1): len(str) в Python — кодовые точки Unicode, emoji вне BMP
    считаются одним символом.
    """
    return len(visible_announcement_text(rendered_html))


def choose_announcement_format(
    visible_length: int, photo_count: int
) -> AnnouncementFormat:
    """
    Матрица ТЗ §2.1: формат по числу фото и длине видимого текста.

    `visible_length` — в единицах UTF-16 (метрика обычных сообщений
    Telegram, `template_compiler.visible_text_length`); пороги 4096/1024
    применяются к ней же, чтобы сохранить совместимость с действующим
    поведением. Превышение порога — НЕ ошибка, а условие перехода в RICH.
    """
    if photo_count > ANNOUNCEMENT_PHOTO_LIMIT:
        raise AnnouncementPhotoLimitError(photo_count)
    limit = ANNOUNCEMENT_TEXT_LIMIT if photo_count == 0 else ANNOUNCEMENT_CAPTION_LIMIT
    if visible_length > limit:
        return AnnouncementFormat.RICH
    if photo_count == 0:
        return AnnouncementFormat.TEXT
    if photo_count == 1:
        return AnnouncementFormat.PHOTO
    return AnnouncementFormat.ALBUM


def check_rich_capacity(
    rich_html: str,
    *,
    text_length_codepoints: int,
    media_count: int,
) -> RichCapacityCheck:
    """
    Помещается ли готовый Rich HTML в лимиты Bot API (ТЗ §14).

    Проверяет не только длину: блоки, вложенность, число медиа. Причина
    превышения возвращается конкретной — пользовательский интерфейс
    показывает её без технического JSON (ТЗ §13.1).
    """
    block_count = count_rich_blocks(rich_html)
    depth = max_rich_depth(rich_html)
    reason: str | None = None
    if text_length_codepoints > RICH_TEXT_LIMIT:
        reason = "text"
    elif block_count > RICH_BLOCK_LIMIT:
        reason = "blocks"
    elif depth > RICH_DEPTH_LIMIT:
        reason = "depth"
    elif media_count > RICH_MEDIA_LIMIT:
        reason = "media"
    return RichCapacityCheck(
        fits=reason is None,
        reason=reason,
        text_length=text_length_codepoints,
        block_count=block_count,
        max_depth=depth,
        media_count=media_count,
    )


_RICH_REFUSAL_DETAILS = {
    "text": "Слишком длинный текст.",
    "blocks": "Слишком много блоков текста.",
    "depth": "Слишком глубокая вложенность форматирования.",
    "media": "Слишком много фотографий.",
}


def rich_capacity_refusal(reason: str | None) -> str:
    """
    Понятный текст отказа для содержимого, не помещающегося даже в Rich
    Message (ТЗ §13.1): без технического JSON, по возможности с конкретной
    причиной превышения. Используется и store (заморозка payload), и
    живым блоком (синхронизация предпросмотра).
    """
    if reason is None:
        detail = "Сократите текст или количество абзацев."
    else:
        detail = _RICH_REFUSAL_DETAILS.get(
            reason, "Сократите текст или количество абзацев."
        )
    return (
        "Анонс не помещается даже в расширенный формат Telegram. "
        f"{detail} Ваши данные сохранены."
    )


@dataclass(frozen=True)
class AnnouncementDeliveryPlan:
    """
    Единый план доставки (ТЗ §4).

    `html` — канонический HTML (источник истины, НЕ преобразованный);
    `rich_payload` — готовый dict для `sendRichMessage` ({"html", "media"}),
    только для формата RICH. Операции и ожидаемые message_id:

    - TEXT/PHOTO/RICH: одна операция, одно сообщение-контент;
    - ALBUM: по одному вызову на партию медиа (`delivery.media_batches`),
      по одному сообщению на каждое фото.
    """

    format: AnnouncementFormat
    html: str
    photos: tuple[str, ...]
    visible_length: int  # UTF-16 units — метрика обычных сообщений
    operation_count: int
    expected_message_count: int
    carries_keyboard: bool
    needs_control_panel: bool
    rich_payload: dict[str, Any] | None


def _carries_keyboard(fmt: AnnouncementFormat) -> bool:
    """Клавиатура на контенте: всё, кроме ALBUM (ТЗ §9)."""
    return fmt is not AnnouncementFormat.ALBUM


def _needs_control_panel(fmt: AnnouncementFormat) -> bool:
    """Отдельная панель: только ALBUM; RICH с 10 фото остаётся одним сообщением."""
    return fmt is AnnouncementFormat.ALBUM


def build_delivery_plan(
    rendered_html: str, photos: Sequence[str]
) -> AnnouncementDeliveryPlan:
    """
    Канонический HTML + фотографии → план доставки (ТЗ §2.1).

    Бросает `AnnouncementPhotoLimitError` (фотографий больше 10) или
    `AnnouncementRichLimitError` (содержимое не помещается даже в Rich
    Message). Превышение 4096/1024 ошибкой НЕ является — это переход в RICH.
    """
    photos_tuple = tuple(photos)
    visible_length = visible_text_length(rendered_html)
    fmt = choose_announcement_format(visible_length, len(photos_tuple))

    rich_payload: dict[str, Any] | None = None
    if fmt is AnnouncementFormat.RICH:
        rich_html_text = convert_announcement_rich_html(
            rendered_html, photos_tuple
        )
        capacity = check_rich_capacity(
            rich_html_text,
            text_length_codepoints=rich_text_length(rendered_html),
            media_count=len(photos_tuple),
        )
        if not capacity.fits:
            raise AnnouncementRichLimitError(capacity)
        rich_payload = {"html": rich_html_text}
        if photos_tuple:
            # ТЗ §5.4: Rich Message без фото не содержит пустого медиаэлемента
            # — ключ `media` отсутствует (валидатор транспорта требует None
            # или непустой список).
            rich_payload["media"] = list(rich_media_payload(photos_tuple))
        operation_count = 1
        expected_message_count = 1
    elif fmt is AnnouncementFormat.ALBUM:
        operation_count = len(media_batches(len(photos_tuple)))
        expected_message_count = len(photos_tuple)
    else:  # TEXT / PHOTO
        operation_count = 1
        expected_message_count = 1

    return AnnouncementDeliveryPlan(
        format=fmt,
        html=rendered_html,
        photos=photos_tuple,
        visible_length=visible_length,
        operation_count=operation_count,
        expected_message_count=expected_message_count,
        carries_keyboard=_carries_keyboard(fmt),
        needs_control_panel=_needs_control_panel(fmt),
        rich_payload=rich_payload,
    )

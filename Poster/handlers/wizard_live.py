# handlers/wizard_live.py
"""
Poster 2.0: живой верхний блок анонса (S3 — текст, S4 — медиаблок).

Логический верхний блок — это настоящий анонс, который стоит в чате ВЫШЕ
единственного служебного экрана. Он может состоять из нескольких сообщений
Telegram, когда у анонса есть фотографии:

- собрать текст тем же `template_compiler.render_announcement`, что и
  итоговая отправка (одна точка правды для live/final);
- отправить его ДО нижнего вопроса (S3 п.2), в том числе техническую `.`,
  если видимый текст пуст и фотографий нет;
- с фото — отправить фотографии партиями 2–10 и текст ровно один раз
  подписью ПЕРВОГО элемента (2.5, §19/§22; фото над текстом больше нет);
- после каждого ответа отредактировать существующий блок
  (`editMessageText` / `editMessageCaption`), а не создавать новый;
- если блок изменился по составу (появились/исчезли фото) — отправить
  новую версию, а прошлую удалять ТОЛЬКО после подтверждённого успеха;
- восстановить адреса из БД после рестарта: повторного снимка и дублей нет.

Медиа-группу нельзя «дополнить»: `editMessageCaption` меняет только
подпись, поэтому смена набора фото пересобирает блок. Номер и адреса
подтверждённых сообщений хранит `live_message_ids_json` — миграция для
этого уже есть (S1).

Клавиатуры верхний блок не содержит: кнопки живут только на служебном
экране, иначе готовый анонс нельзя было бы скопировать.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from telegram.error import TelegramError

from announcement_format import (
    AnnouncementFormat,
    AnnouncementRichLimitError,
    build_delivery_plan,
    rich_capacity_refusal,
)
from announcement_store import (
    ALLOWED_DELIVERY_FORMATS,
    AnnouncementError,
    AnnouncementStageError,
    build_announcement_render_payload,
    set_announcement_live_message_ids,
)
from handlers import rich_transition_notice
from database import SessionLocal
from delivery import (
    LIVE_LINK_PREVIEW,
    caption_message_id,
    delivery_fingerprint,
    media_batches,
    send_announcement_post,
)
from models import AnnouncementDraft
from rich_message import edit_rich_message
from template_compiler import render_announcement
from utils.parsers import app_today

if TYPE_CHECKING:  # pragma: no cover — только для типов, без циклического импорта
    from telegram import Bot

logger = logging.getLogger(__name__)

# Где в `user_data` лежит служебное состояние живого блока: отпечаток уже
# показанной версии, фактический состав его фото, формат сообщения и
# прогресс частичной отправки. В БД того же не было (схема не менялась):
# после рестарта блок считался актуальным по количеству message_id, состав
# фото оставался неизвестным. Теперь формат, состав и отпечаток дублируются
# в БД (`live_message_format`/`live_photos_json`/`live_fingerprint`, миграция
# v4): после рестарта состав известен достоверно, а «додумывание» по счётчику
# отключено.
LIVE_STATE_KEY = "announcement_live_state"
LIVE_PROGRESS_KEY = "announcement_live_progress"


@dataclass(frozen=True)
class LiveBlock:
    """Результат синхронизации: адреса верхнего блока и отправленный текст."""

    message_ids: tuple[int, ...]
    text: str
    # Сколько сообщений пришлось отправить заново (0 — отредактировали).
    replaced: int = 0
    # Сколько фото в показанном блоке (для финализации и порядка в чате).
    photo_count: int = 0
    # Отпечаток показанного содержимого: по нему финал узнаёт свою версию.
    fingerprint: str = ""
    # Фактический состав фото показанного блока (порядок отправки). Счётчика
    # недостаточно: подпись правится у того же сообщения, поэтому при том же
    # числе сообщений набор `file_id` мог измениться. `None` — состав
    # неизвестен (например, блок восстановлен из БД после рестарта).
    file_ids: tuple[str, ...] | None = None
    # Формат фактически показанного сообщения (ТЗ §11.1): TEXT/PHOTO/ALBUM/
    # RICH. None — формат неизвестен (блок восстановлен из БД после
    # рестарта старой версии): тогда правка на месте не выполняется, блок
    # пересобирается по актуальному плану.
    format: AnnouncementFormat | None = None

    @property
    def has_media(self) -> bool:
        return self.photo_count > 0


def render_live_text(
    *,
    telegram_user_id: int,
    draft_id: int,
    has_photos: bool = False,
    session_factory=None,
    today: date | None = None,
) -> str:
    """
    Собирает текст верхнего блока из текущего черновика.

    Использует тот же `render_announcement`, что и итоговая отправка: живой
    блок и готовый анонс не могут разойтись. Техническая `.` появляется
    только при полностью пустом видимом тексте и отсутствии фото; значения
    кирпичиков не меняются.

    `today` — дата операции (Poster 2.6.1 §9.2); по умолчанию — `app_today()`
    в момент сборки. Один вызов использует одно значение: принятая дата
    доходит и до условных частей, и до валидации кирпичиков при рендере.
    """
    factory = session_factory or SessionLocal
    if today is None:
        today = app_today()
    with factory() as session:
        payload = build_announcement_render_payload(
            session,
            actor_telegram_user_id=telegram_user_id,
            draft_id=draft_id,
            today=today,
        )
    return render_announcement(
        payload.tokens_by_text,
        payload.values_by_id,
        payload.definitions_by_id,
        has_photos=has_photos,
        use_extended=payload.use_extended,
        today=today,
    )


def current_live_ids(details) -> tuple[int, ...]:
    """Адреса живого блока из состояния черновика (порядок сохранён)."""
    return tuple(getattr(details, "live_message_ids", ()) or ())


def expected_message_ids(photo_count: int) -> int:
    """
    Сколько message_id вернёт доставка блока.

    Считать надо СООБЩЕНИЯ, а не вызовы Telegram: `sendMediaGroup` отвечает
    по сообщению на каждое вложение, поэтому альбом из 10 фото даёт 10 id при
    одном вызове. Без фото (и при пустом блоке) сообщение одно.
    """
    return sum(media_batches(photo_count)) or 1


def live_state(user_data: dict) -> dict:
    state = user_data.get(LIVE_STATE_KEY)
    return state if isinstance(state, dict) else {}


def remember_live_state(user_data: dict, *, draft_id: int, block: LiveBlock) -> None:
    """Запоминает, какая именно версия показана (до рестарта процесса)."""
    user_data[LIVE_STATE_KEY] = {
        "draft_id": int(draft_id),
        "fingerprint": block.fingerprint,
        "ids": list(block.message_ids),
        "photo_count": block.photo_count,
        # Состав фото нужен отдельно от счётчика: правка подписи не меняет
        # число сообщений, и по одному `photo_count` финал не отличил бы
        # «F-1» от «F-1 + F-2». None — состав показанного блока неизвестен.
        "file_ids": (None if block.file_ids is None else list(block.file_ids)),
        # Формат показанного сообщения (ТЗ §11.1): с ним после рестарта
        # решается «править на месте или пересобрать» без переинтерпретации.
        "format": block.format.value if block.format is not None else None,
    }


def forget_live_state(user_data: dict) -> None:
    user_data.pop(LIVE_STATE_KEY, None)
    user_data.pop(LIVE_PROGRESS_KEY, None)


def live_matches(user_data: dict, *, draft_id: int, fingerprint: str) -> bool:
    """Совпадает ли показанная версия с ожидаемым содержимым (в сессии)."""
    state = live_state(user_data)
    return (
        int(state.get("draft_id") or 0) == int(draft_id)
        and bool(fingerprint)
        and state.get("fingerprint") == fingerprint
    )


def shown_file_ids(
    user_data: dict | None, *, draft_id: int, message_ids: tuple[int, ...]
) -> tuple[str, ...] | None:
    """
    Состав фото, который РЕАЛЬНО показан в блоке (None — неизвестен).

    Счётчика сообщений недостаточно: `editMessageCaption` правит подпись того
    же сообщения, поэтому при том же числе сообщений набор `file_id` мог
    измениться (1 фото «F-1» → 1 фото «F-1 + F-2»). Поэтому фактический
    состав запоминается в `user_data` при каждой подтверждённой отправке.

    None возвращается, когда доказательств нет: состояние относится к другому
    черновику, адреса блока уже другие (например, после рестарта процесса
    `user_data` пуст и блок известен только по `live_message_ids_json`). Тогда
    остаётся прежняя проверка по числу сообщений — это известное ограничение
    восстановления из БД, схема ради него не меняется.
    """
    if user_data is None:
        return None
    state = live_state(user_data)
    if int(state.get("draft_id") or 0) != int(draft_id):
        return None
    if tuple(int(item) for item in state.get("ids") or ()) != tuple(message_ids):
        return None
    stored = state.get("file_ids")
    if not isinstance(stored, (list, tuple)):
        return None
    return tuple(str(item) for item in stored)


def shown_live_format(
    user_data: dict | None,
    *,
    draft_id: int,
    message_ids: tuple[int, ...],
    session_factory=None,
) -> AnnouncementFormat | None:
    """
    Формат сообщения, реально показанного в блоке (None — неизвестен).

    Источники достоверного формата: состояние сессии (`LIVE_STATE_KEY`) и БД
    (`live_message_format`, миграция v4). Unknown-формат никогда не
    «додумывается» по числу message_id (ТЗ §11.1): правка на месте для
    неизвестного формата не выполняется, блок пересобирается по плану.
    """
    if user_data is not None:
        state = live_state(user_data)
        if int(state.get("draft_id") or 0) == int(draft_id) and tuple(
            int(item) for item in state.get("ids") or ()
        ) == tuple(message_ids):
            stored = state.get("format")
            if isinstance(stored, str) and stored in ALLOWED_DELIVERY_FORMATS:
                return AnnouncementFormat(stored)
            if stored is None:
                return None
    # БД: формат пишется тем же UPDATE, что и адреса, поэтому совпадение
    # адресов делает формат достоверным.
    factory_format = _persisted_live_format(
        draft_id=draft_id,
        message_ids=message_ids,
        session_factory=session_factory,
    )
    return factory_format


def _persisted_live_format(
    *, draft_id: int, message_ids: tuple[int, ...], session_factory=None
) -> AnnouncementFormat | None:
    """
    Читает формат живого блока из БД; None — неизвестен.

    Прямой запрос строки черновика (без actor-механики store): формат
    читается для той же записи, адреса которой совпадают, поэтому
    достоверен (пишется тем же UPDATE, что и адреса).
    """
    from announcement_store import _live_ids_from_json

    factory = session_factory or SessionLocal
    try:
        with factory() as session:
            row = session.get(AnnouncementDraft, draft_id)
    except Exception:  # noqa: BLE001 — отсутствие доступа не ломает синхронизацию
        return None
    if row is None:
        return None
    if tuple(_live_ids_from_json(row.live_message_ids_json)) != tuple(message_ids):
        return None
    if not row.live_message_format:
        return None
    try:
        return AnnouncementFormat(row.live_message_format)
    except ValueError:
        return None


def _persist_ids(
    *,
    telegram_user_id: int,
    draft_id: int,
    message_ids: tuple[int, ...],
    revision: int | None,
    session_factory=None,
    live_format: AnnouncementFormat | None = None,
    live_photos: tuple[str, ...] | None = None,
    live_fingerprint: str | None = None,
) -> tuple[tuple[int, ...], bool]:
    """
    Пишет подтверждённые адреса в БД вместе с метаданными показанного блока
    (формат, состав фото, отпечаток) ОДНИМ UPDATE (ТЗ §11.1).

    Сбой записи не отменяет уже показанный пользователю блок: он остаётся
    в чате, а следующий ответ попробует сохранить адреса снова. Возвращается
    пара: актуальный набор адресов (при сбое — переданный) и признак
    успешной фиксации (`False` — запись не прошла; переданные адреса сами
    по себе записью не являются).
    """
    factory = session_factory or SessionLocal
    try:
        with factory() as session:
            updated = set_announcement_live_message_ids(
                session,
                actor_telegram_user_id=telegram_user_id,
                draft_id=draft_id,
                message_ids=message_ids,
                expected_revision=revision,
                live_message_format=(
                    live_format.value if live_format is not None else None
                ),
                live_photos=list(live_photos) if live_photos is not None else None,
                live_fingerprint=live_fingerprint,
            )
    except AnnouncementError as exc:
        logger.info("Не удалось сохранить адреса живого блока #%s: %s", draft_id, exc)
        return message_ids, False
    return tuple(updated.live_message_ids), True


def _sync_rich_transition_event(
    user_data: dict | None,
    *,
    actor_id: int,
    chat_id: int,
    draft_id: int,
    revision: int | None,
    new_format: AnnouncementFormat,
    persisted_ids: tuple[int, ...],
    previous_format: AnnouncementFormat | None,
    session_factory=None,  # noqa: ARG001 — единая сигнатура точек интеграции
) -> None:
    """
    Ведёт pending-уведомление ordinary→Rich после ПОДТВЕРЖДЁННОЙ фиксации
    живого блока (ТЗ v3 §4.2).

    Прежний формат здесь уже достоверен: `shown_live_format` вернул его по
    набору адресов, совпадающему с зафиксированными. Первый показ сразу
    Rich / неизвестный прежний формат (рестарт) и повтор Rich→Rich — не
    переход ordinary→Rich, события нет. Подтверждённый возврат в обычный
    формат снимает pending-запись маршрута.
    """
    if user_data is None:
        return
    if new_format is AnnouncementFormat.RICH:
        if previous_format is None or previous_format is AnnouncementFormat.RICH:
            return
        rich_transition_notice.record_transition(
            user_data,
            actor_id=actor_id,
            chat_id=chat_id,
            draft_id=draft_id,
            kind=rich_transition_notice.KIND_LIVE,
            message_ids=persisted_ids,
            revision=revision,
        )
        return
    if previous_format is AnnouncementFormat.RICH:
        rich_transition_notice.clear_for_route(
            user_data, actor_id=actor_id, chat_id=chat_id, draft_id=draft_id
        )


def _is_not_modified(exc: BaseException) -> bool:
    return "message is not modified" in str(exc).lower()


async def _edit_text_block(
    bot: "Bot", chat_id: int, message_ids: tuple[int, ...], text: str
) -> bool:
    """Правит текстовый блок; True — содержимое уже актуально."""
    try:
        await bot.edit_message_text(
            text=text,
            chat_id=chat_id,
            message_id=message_ids[0],
            parse_mode="HTML",
            reply_markup=None,
            link_preview_options=LIVE_LINK_PREVIEW,
        )
    except TelegramError as exc:
        if _is_not_modified(exc):
            logger.info("Живой блок уже актуален (message is not modified).")
            return True
        logger.info("Живой блок не отредактирован (%s) — отправляю новую версию.", exc)
        return False
    return True


async def _edit_caption(
    bot: "Bot", chat_id: int, message_id: int | None, text: str
) -> bool:
    """
    Правит подпись сообщения-носителя текста (spec §19–22).

    С 2.5 текст живёт в caption ПЕРВОГО элемента альбома, поэтому `message_id`
    приходит из `delivery.caption_message_id`; None — править нечего, блок
    пересобирается новой отправкой.
    """
    if message_id is None:
        return False
    try:
        await bot.edit_message_caption(
            chat_id=chat_id,
            message_id=message_id,
            caption=text or None,
            parse_mode="HTML" if text else None,
        )
    except TelegramError as exc:
        if _is_not_modified(exc):
            logger.info("Подпись живого блока уже актуальна.")
            return True
        logger.info("Подпись живого блока не изменена (%s) — пересобираю.", exc)
        return False
    return True


async def _delete_old(bot: "Bot", chat_id: int, old_ids: tuple[int, ...]) -> None:
    """Удаляет прошлую версию блока best-effort (только после успеха новой)."""
    for message_id in old_ids:
        if int(message_id) <= 0:
            # 0/минус — не адрес сообщения: Telegram API ответит Bad Request.
            logger.debug("Прошлая версия блока (%s): id не настоящий.", message_id)
            continue
        try:
            await bot.delete_message(chat_id, message_id)
        except Exception as exc:  # noqa: BLE001 — удаление не сбой доставки
            logger.info(
                "Прошлая версия живого блока (%s) не удалена: %s", message_id, exc
            )


async def sync_live_block(
    bot: "Bot",
    chat_id: int,
    *,
    telegram_user_id: int,
    draft_id: int,
    revision: int | None = None,
    known_ids: tuple[int, ...] = (),
    text: str | None = None,
    has_photos: bool = False,
    photos: tuple[str, ...] = (),
    force_recreate: bool = False,
    user_data: dict | None = None,
    session_factory=None,
) -> LiveBlock:
    """
    Показывает актуальный верхний блок: правит существующий или отправляет.

    Порядок сообщений в чате: сначала верхний блок, затем служебный экран —
    поэтому вызывающий код обновляет живой блок ДО отрисовки вопроса.

    Правила замены:

    - текст без фото: `editMessageText` (неизменённый текст — успех);
    - медиаблок: `editMessageCaption` ПЕРВОГО элемента, но ТОЛЬКО когда
      фактический состав показанных фото совпадает с текущим payload.
      Счётчика сообщений недостаточно: подпись правится у того же сообщения,
      поэтому при том же числе сообщений набор `file_id` мог измениться
      (дефект U2b: из «F-1» получался «F-1 + F-2» на бумаге, а в чате
      оставался один «F-1»);
    - состав изменился (фото добавились/удалились) или править нечего —
      отправляется новая версия, и только после её успеха прошлые адреса
      удаляются. До успеха старая версия остаётся в чате.
    """
    file_ids = tuple(str(item) for item in photos if item)
    has_photos = bool(has_photos or file_ids)
    if text is None:
        text = render_live_text(
            telegram_user_id=telegram_user_id,
            draft_id=draft_id,
            has_photos=has_photos,
            session_factory=session_factory,
        )
    # ТЗ §2.1: формат — технический производный содержимого. Строим единый
    # план доставки; превышение 4096/1024 — не отказ, а переход в RICH.
    try:
        plan = build_delivery_plan(text, file_ids)
    except AnnouncementRichLimitError:
        raise AnnouncementStageError(rich_capacity_refusal(None)) from None
    fingerprint = delivery_fingerprint(text, file_ids)
    ids = tuple(known_ids)
    can_edit = bool(ids) and not force_recreate
    shown_format = shown_live_format(
        user_data,
        draft_id=draft_id,
        message_ids=ids,
        session_factory=session_factory,
    )
    shown = (
        shown_file_ids(user_data, draft_id=draft_id, message_ids=ids)
        if can_edit
        else None
    )

    # Правка на месте — только при доказанной поддержке: формат показанного
    # блока известен и совпадает с новым планом (ТЗ §8.1/§8.2). Unknown-формат
    # (старая запись, рестарт) всегда пересобирается по актуальному плану.
    can_edit = can_edit and shown_format is plan.format
    if (
        can_edit
        and plan.format in (AnnouncementFormat.PHOTO, AnnouncementFormat.ALBUM)
        and shown is None
    ):
        # Состав показанных фото неизвестен (рестарт): правка подписи могла
        # бы оставить в чате чужие снимки (дефект U2b). Пересобираем блок
        # по актуальному плану (ТЗ §11.4).
        can_edit = False
    if (
        can_edit
        and shown is not None
        and shown != file_ids
        and plan.format is not AnnouncementFormat.RICH
    ):
        # Та же пара «число сообщений / число фото», но другой набор снимков:
        # правка подписи оставила бы старые снимки в чате. Пересобираем блок.
        logger.info(
            "Состав фото живого блока #%s изменился (%s → %s) — пересобираю.",
            draft_id,
            len(shown),
            len(file_ids),
        )
        can_edit = False
    if can_edit and plan.format is not AnnouncementFormat.RICH:
        if not file_ids:
            if await _edit_text_block(bot, chat_id, ids, text):
                return LiveBlock(
                    message_ids=ids,
                    text=text,
                    fingerprint=fingerprint,
                    photo_count=0,
                    file_ids=(),
                    format=AnnouncementFormat.TEXT,
                )
        elif await _edit_caption(bot, chat_id, caption_message_id(ids), text):
            # Подпись правится и пустой: у сообщения с фото это «уже
            # актуально», а у ТЕКСТОВОГО блока Telegram отвечает «there is no
            # caption in the message». Так блок без фото заменяется
            # медиаблоком, а не признаётся готовым постом (дефект S4-1:
            # текстовая `.` оставалась в чате, хотя появилось фото).
            return LiveBlock(
                message_ids=ids,
                text=text,
                fingerprint=fingerprint,
                photo_count=len(file_ids),
                file_ids=(
                    # Состав подтверждён, только если он был известен ДО
                    # правки; иначе (рестарт) он остаётся неизвестным.
                    file_ids
                    if shown is not None
                    else None
                ),
                format=plan.format,
            )
    elif can_edit and plan.format is AnnouncementFormat.RICH:
        # Rich → Rich: правка существующего Rich Message на месте через
        # `editMessageText` с `rich_message` (ТЗ §8.1); message_id сохраняется.
        rich_payload = plan.rich_payload or {}
        try:
            await edit_rich_message(bot, chat_id, ids[0], rich_payload)
            return LiveBlock(
                message_ids=ids,
                text=text,
                fingerprint=fingerprint,
                photo_count=len(file_ids),
                file_ids=file_ids,
                format=AnnouncementFormat.RICH,
            )
        except TelegramError as exc:
            # «message is not modified» — не ошибка: то же содержимое.
            if "not modified" in str(exc).lower():
                return LiveBlock(
                    message_ids=ids,
                    text=text,
                    fingerprint=fingerprint,
                    photo_count=len(file_ids),
                    file_ids=file_ids,
                    format=AnnouncementFormat.RICH,
                )
            logger.info(
                "Правка Rich Message #%s не удалась (%s) — пересобираю блок.",
                draft_id,
                exc,
            )

    progress: dict | None = None
    if user_data is not None:
        stored = user_data.get(LIVE_PROGRESS_KEY)
        if not isinstance(stored, dict) or force_recreate:
            # Пересборка с нуля: остатки прошлой попытки не должны «дослать»
            # старые адреса вместо нового блока.
            stored = {}
            user_data[LIVE_PROGRESS_KEY] = stored
        progress = stored

    def _on_progress(snapshot: dict) -> None:
        # Частичная отправка: фиксируем подтверждённые адреса, чтобы после
        # сбоя не отправлять их второй раз в этой сессии. Метаданные формата
        # здесь не пишутся: событие перехода ставится только после полной
        # подтверждённой фиксации (см. ниже).
        confirmed = tuple(int(mid) for mid in snapshot.get("ids") or [])
        if confirmed:
            _persist_ids(
                telegram_user_id=telegram_user_id,
                draft_id=draft_id,
                message_ids=confirmed,
                revision=revision,
                session_factory=session_factory,
            )

    sent = await send_announcement_post(
        bot,
        chat_id,
        text,
        list(file_ids),
        progress=progress,
        on_progress=_on_progress if progress is not None else None,
        live=True,
    )
    new_ids = tuple(int(mid) for mid in sent)
    if not new_ids:
        # Telegram не вернул message_id: блок не подтверждён, старый цел.
        # Показанным остаётся прежний состав (если он был известен).
        return LiveBlock(
            message_ids=ids,
            text=text,
            replaced=len(ids),
            photo_count=len(shown) if shown is not None else 0,
            file_ids=shown,
            # Формат не подтверждён: остаётся прежним (если был известен).
            format=shown_format,
        )
    stored_ids, persisted = _persist_ids(
        telegram_user_id=telegram_user_id,
        draft_id=draft_id,
        message_ids=new_ids,
        revision=revision,
        session_factory=session_factory,
        live_format=plan.format,
        live_photos=file_ids,
        live_fingerprint=fingerprint,
    )
    if not persisted:
        # CAS не подтверждён (например, проиграна гонка revision): блок в
        # чате остаётся, но фиксация формата/адресов не наша — событие
        # перехода не ставится и более новая версия не удаляется.
        return LiveBlock(
            message_ids=new_ids,
            text=text,
            replaced=0,
            photo_count=len(file_ids),
            fingerprint=fingerprint,
            file_ids=file_ids,
            format=plan.format,
        )
    replaced = [old for old in ids if old not in stored_ids]
    if replaced:
        await _delete_old(bot, chat_id, tuple(replaced))
    if user_data is not None:
        user_data.pop(LIVE_PROGRESS_KEY, None)
    _sync_rich_transition_event(
        user_data,
        actor_id=telegram_user_id,
        chat_id=chat_id,
        draft_id=draft_id,
        revision=revision,
        new_format=plan.format,
        persisted_ids=stored_ids,
        previous_format=shown_format,
        session_factory=session_factory,
    )
    return LiveBlock(
        message_ids=stored_ids,
        text=text,
        replaced=len(replaced),
        photo_count=len(file_ids),
        fingerprint=fingerprint,
        file_ids=file_ids,
        format=plan.format,
    )

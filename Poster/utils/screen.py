# utils/screen.py
"""
Единый интерфейсный экран приложения (Stage 11).

Пользователь видит одно постоянное сообщение-экран, которое перерисовывается
через editMessageText, а не создаётся заново. Временные сообщения (ввод
пользователя, подсказки, медиа-превью) отслеживаются и удаляются
best-effort — только после надёжного сохранения данных.

Состояние UI хранится в двух местах:
- user_data (оперативно, PTB) — chat/message_id экрана, списки временных
  сообщений и превью;
- таблица user_states (SQLite) — message_id экрана и JSON-снимок WIP:
  выживает при рестарте процесса (см. models.UserState).

Экраны шлются с LinkPreviewOptions(is_disabled=True): сводка поста может
содержать ссылки, превью не должно раздувать интерфейсное сообщение.
"""

import asyncio
import json
import logging
from typing import Any, cast

from telegram import (
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from database import SessionLocal
from models import (
    AdminSession,
    BrickSession,
    PlaceSession,
    TemplateSession,
    UserState,
    utcnow,
)
from utils import tg_context as ctx
from utils.section_pause import PAUSED_KEY
from utils.ui_texts import tr

logger = logging.getLogger(__name__)

# U1b: служебный экран не разворачивает превью ссылок (PTB 22.8: современная
# форма параметра вместо устаревшего disable_web_page_preview).
SCREEN_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Текст служебного сообщения, снимающего reply-клавиатуру старых версий
# (R1, дефект №23). Сообщение сразу удаляется, поэтому видит его только
# клиент в момент доставки. Строка — в каталоге config/ui_texts.yaml.
LEGACY_KEYBOARD_RESET_TEXT = tr("screen.legacy_keyboard_reset")
LEGACY_KEYBOARD_RESET_KEY = "legacy_reply_keyboard_dropped"

# Poster 2.5 §53: Rich Message справки — временный служебный экран. Rich
# Message нельзя перерисовать в обычный текст, поэтому его message_id живёт
# ОТДЕЛЬНО от `screen` и удаляется, когда пользователь уходит на любой другой
# экран (или возвращается в меню). Сейчас Rich Message использует только
# справка (§46), но ключ общий: любой будущий Rich-экран получит ту же
# очистку без второго механизма.
RICH_TEMP_KEY = "help_rich_message_id"

# §53: id временного Rich Message переживает рестарт процесса — иначе справка
# с кнопкой «🏠 В меню» осталась бы в чате рядом с новым экраном (две
# конкурирующие клавиатуры), а удалить её было бы нечем. Отдельного столбца в
# `user_states` нет и он не нужен: `create_all` не добавляет колонки в живую
# базу (для этого понадобилась бы миграция), а `payload` — уже существующий
# JSON-снимок интерфейсного состояния (рядом с `announcement_resume`).
RICH_TEMP_PAYLOAD_KEY = "rich_temp"
RICH_TEMP_CHAT_KEY = "rich_temp_chat"
FRESH_MENU_KEY = "fresh_menu"
PREVIEW_CHAT_KEY = "preview_messages_chat"

# Признак «состояние БД про Rich Message известно» (только user_data, не
# персистится): `drop_rich_temp` вызывается на КАЖДОМ экране, а лишний SELECT
# в SQLite ради заведомо отсутствующей записи не нужен. После рестарта
# признака нет — тогда ровно одно чтение решает, жива ли ещё справка.
RICH_TEMP_KNOWN_KEY = "rich_temp_db_known"


# —— экран (постоянное сообщение управления) ——————————————————————————


def remember_screen(user_data: dict, chat_id: int, message_id: int) -> None:
    """Запоминает текущий экран в user_data."""
    user_data["screen"] = {"chat_id": chat_id, "message_id": message_id}


def menu_lock(user_data: dict) -> asyncio.Lock:
    """Serialize fresh menus with the asynchronous album finalizer."""
    return user_data.setdefault("menu_lock", asyncio.Lock())


def screen_ref(user_data: dict) -> dict | None:
    """Идентификаторы текущего экрана (None — экрана ещё не было)."""
    ref = user_data.get("screen")
    return ref if isinstance(ref, dict) else None


async def render_screen(
    context: ContextTypes.DEFAULT_TYPE,
    user_data: dict,
    chat_id: int,
    text: str,
    reply_markup=None,
    *,
    user_id: int | None = None,
    contact_input: bool = False,
) -> bool:
    """
    Рисует экран: правит существующее сообщение, при неудаче создаёт новое.

    Обратно совместимый результат (ТЗ v3 §4.2): True — показ подтверждён
    (успешный edit либо доказанный «message is not modified» того же
    экрана, либо валидный ID нового экрана); False — подтверждения нет.
    Существующие вызывающие могут игнорировать результат.

    Неудаль редактирования (сообщение удалено, потеряно после рестарта,
    недоступно) — не ошибка для пользователя: создаётся новый экран.
    «Message is not modified» — экран уже актуален (повторное нажатие
    кнопки), проглатывается.

    Poster 2.5 §53: любой обычный экран вытесняет временное Rich Message
    (справку). Rich Message нельзя перерисовать в текст, поэтому он именно
    удаляется — иначе в чате остались бы две конкурирующие клавиатуры.
    `user_id` нужен, чтобы найти id справки в `user_states` после рестарта:
    в user_data его уже нет (см. `drop_rich_temp`).
    """
    bot = context.bot
    if not contact_input:
        await hide_contact_keyboard(bot, user_data, user_id, chat_id)
    # уход с Rich-экрана: временное сообщение больше не нужно
    await drop_rich_temp(bot, chat_id, user_data, user_id)
    ref = screen_ref(user_data)
    if ref and ref["chat_id"] == chat_id:
        try:
            result = await bot.edit_message_text(
                text=text,
                chat_id=ref["chat_id"],
                message_id=ref["message_id"],
                parse_mode="HTML",
                reply_markup=reply_markup,
                link_preview_options=SCREEN_LINK_PREVIEW,
            )
            # Ответ Telegram (если содержит chat.id) должен подтверждать тот
            # же адрес, иначе это не подтверждение нашего экрана.
            result_chat = getattr(result, "chat", None)
            result_chat_id = getattr(result_chat, "id", None)
            if result_chat_id is not None and int(result_chat_id) != int(chat_id):
                return False
            return True
        except TelegramError as e:
            if "message is not modified" in str(e).lower():
                logger.info("Экран уже актуален (message is not modified).")
                return True
            logger.info(f"Экран не отредактирован ({e}) — создаю новый.")
    message = await send_screen(bot, chat_id, text, reply_markup)
    mid = getattr(message, "message_id", None)
    if type(mid) is int and mid > 0:
        result_chat = getattr(message, "chat", None)
        result_chat_id = getattr(result_chat, "id", None)
        if result_chat_id is not None and int(result_chat_id) != int(chat_id):
            return False
        remember_screen(user_data, chat_id, mid)
        return True
    return False


async def send_screen(bot, chat_id: int, text: str, reply_markup) -> Message:
    """Send the same UI as render_screen, without touching any prior screen."""
    return await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        reply_markup=reply_markup,
        link_preview_options=SCREEN_LINK_PREVIEW,
    )


async def render_screen_from_update(
    update: Any, context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None
) -> None:
    """Рендер экрана по update (chat берётся из effective_chat)."""
    await render_screen(
        context,
        ctx.data(context),
        ctx.chat(update).id,
        text,
        reply_markup,
        user_id=ctx.user(update).id,
    )


# —— временные сообщения (best-effort очистка) —————————————————————————


def track_temp(user_data: dict, message: Message | None) -> None:
    """
    Запоминает временное сообщение (ввод пользователя, подсказка) для
    последующего удаления. Ничего не делает для None.
    """
    if message is None or not hasattr(message, "message_id"):
        return
    temps: list[int] = user_data.setdefault("temp_messages", [])
    if message.message_id not in temps:
        temps.append(message.message_id)


def track_failed_input(
    user_data: dict, field_key: str, message: Message | None
) -> None:
    """
    Запоминает НЕУДАЧНЫЙ ввод пользователя по полю (Stage 16, дефект №1).

    Сообщение остаётся в чате, пока пользователь видит ошибку; его id
    хранится в состоянии текущего сценария (user_data + снимок WIP) и
    удаляется, когда поле будет надёжно принято (см. forget_failed_inputs).
    """
    if message is None or not hasattr(message, "message_id"):
        return
    failed: dict = user_data.setdefault("failed_input_messages", {})
    ids: list = failed.setdefault(str(field_key), [])
    if message.message_id not in ids:
        ids.append(message.message_id)


def forget_failed_inputs(user_data: dict, field_key: str) -> list[int]:
    """
    Забирает и сбрасывает id неудачных вводов поля (значение принято).

    Возвращает ids для удаления best-effort; пустой список — если неудач
    не было. Вызывается ТОЛЬКО после подтверждённого сохранения состояния.
    """
    failed = user_data.get("failed_input_messages")
    if not isinstance(failed, dict):
        return []
    ids = failed.pop(str(field_key), None) or []
    if not failed:
        user_data.pop("failed_input_messages", None)
    return [int(mid) for mid in ids]


def track_preview(user_data: dict, message_ids: list[int]) -> None:
    """
    Запоминает сообщения текущего превью (текст/фото/альбом). Превью —
    временный результат: при следующем превью или переходе удаляется,
    стек старых версий не накапливается. Готовый пост сюда НЕ попадает.
    """
    user_data["preview_messages"] = [int(mid) for mid in message_ids]


async def replace_preview(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_data: dict,
    new_message_ids: list[int],
) -> None:
    """
    Заменяет превью: старые сообщения превью удаляются, новые запоминаются.

    Вызывается ТОЛЬКО после успешной отправки нового превью — при сбое
    отправки старое превью остаётся в чате (данные не теряются, кнопки
    действий продолжают работать). Удаление best-effort: неудача очистки
    не ломает диалог.
    """
    old_chat = user_data.pop(PREVIEW_CHAT_KEY, None)
    old = user_data.pop("preview_messages", None) or []
    track_preview(user_data, new_message_ids)
    user_data[PREVIEW_CHAT_KEY] = chat_id
    if old and old_chat in {None, chat_id}:
        await cleanup_messages(context.bot, chat_id, old)


async def cleanup_messages(bot, chat_id: int, message_ids: list[int]) -> None:
    """
    Удаляет сообщения best-effort: ошибки Telegram (уже удалено, слишком
    старое, запрет в чате) логируются и не прерывают сценарий — данные
    уже сохранены, диалог не должен ломаться из-за очистки.

    Неположительный `message_id` (0/минус) — не адрес сообщения, а признак
    «id ещё не получен»: Telegram API отвечает на такой запрос Bad Request,
    поэтому он пропускается без обращения к сети.
    """
    for message_id in message_ids:
        if int(message_id) <= 0:
            logger.debug("Сообщение %s не удаляем: id не настоящий.", message_id)
            continue
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramError as e:
            logger.info(f"Не удалось удалить сообщение {message_id}: {e}")


async def retire_screen(bot, chat_id: int, message_id: int) -> bool:
    """Delete an identified UI message or disable its buttons. False: retry later."""
    try:
        if await bot.delete_message(chat_id, message_id) is not False:
            return True
    except BadRequest as exc:
        if "not found" in str(exc).lower():
            return True
    except TelegramError:
        pass
    try:
        return (
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id, reply_markup=None
            )
            is not False
        )
    except BadRequest:
        return True  # Telegram says this edit cannot be made.
    except TelegramError:
        return False


async def drop_rich_temp(
    bot, chat_id: int, user_data: dict, user_id: int | None = None
) -> None:
    """
    Удаляет временное Rich Message (справку, §53) при уходе на другой экран.

    Rich Message нельзя отредактировать в обычный экран, поэтому
    единственная корректная замена — удаление. Удаление best-effort:
    отказ Telegram не мешает навигации, а message_id из состояния убирается
    в любом случае (повторная попытка удалить чужое сообщение не нужна).

    `user_id` передаётся там, где он известен. После рестарта процесса в
    user_data пусто, и id есть только в `user_states` (см.
    `remember_rich_temp`): без чтения оттуда справка осталась бы в чате
    живой кнопкой рядом с новым экраном — две конкурирующие клавиатуры
    (§53, дефект приёмки E).
    """
    if user_id is not None and not user_data.get(RICH_TEMP_KNOWN_KEY):
        payload = load_payload(user_id) or {}
        user_data[RICH_TEMP_KNOWN_KEY] = True
        user_data[RICH_TEMP_CHAT_KEY] = payload.get(RICH_TEMP_CHAT_KEY)
        if RICH_TEMP_KEY not in user_data:
            user_data[RICH_TEMP_KEY] = payload.get(RICH_TEMP_PAYLOAD_KEY)
    rich_chat = user_data.get(RICH_TEMP_CHAT_KEY)
    if rich_chat is not None and rich_chat != chat_id:
        return
    message_id = user_data.pop(RICH_TEMP_KEY, None)
    user_data.pop(RICH_TEMP_CHAT_KEY, None)
    if user_id is not None and message_id is not None:
        # Отметка снимается всегда: повторно удалять то же сообщение не нужно,
        # а «мусорный» id остался бы в payload навсегда.
        _forget_rich_temp(user_id)
    if message_id is None or rich_chat != chat_id:
        return  # Legacy IDs had no chat component; do not guess.
    await cleanup_messages(bot, chat_id, [int(message_id)])


async def drop_user_input(update: Any, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Удаляет временное сообщение ввода пользователя (команда, текст шага,
    фото) best-effort.

    Вызывается ТОЛЬКО после подтверждённого сохранения данных (поле принято
    в user_data + снимок WIP записан в БД): при сбое очистки диалог не
    ломается, а сообщение остаётся в чате — пользователь ничего не теряет.

    Не трогаются: сообщения бота (в т.ч. экран и посты — их сообщение
    приходит в callback-контексте), чужие сообщения и всё, что не является
    сообщением пользователя (атрибуты отсутствуют — guard'ы, а не ошибки).
    """
    message = getattr(update, "message", None)
    if message is None or getattr(update, "callback_query", None) is not None:
        return
    message_id = getattr(message, "message_id", None)
    if message_id is None:
        return
    from_user = getattr(message, "from_user", None)
    if from_user is not None and getattr(from_user, "is_bot", False):
        return
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if chat_id is None:
        return
    await cleanup_messages(context.bot, chat_id, [message_id])


async def cleanup_temps(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_data: dict
) -> None:
    """Удаляет все запомненные временные сообщения (ввод, подсказки)."""
    temps = user_data.pop("temp_messages", None) or []
    if temps:
        await cleanup_messages(context.bot, chat_id, temps)


async def cleanup_preview(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_data: dict
) -> None:
    """Удаляет сообщения текущего превью (медиа-предпросмотр)."""
    old_chat = user_data.pop(PREVIEW_CHAT_KEY, None)
    previews = user_data.pop("preview_messages", None) or []
    if previews and old_chat in {None, chat_id}:
        await cleanup_messages(context.bot, chat_id, previews)


# —— reply-клавиатура клиента (R1, дефект №23) ——————————————————————————


CONTACT_KEY = "contact_reply_keyboard"
CONTACT_BUTTON = tr("wizard.contact.button")


def contact_prompt(user_data: dict, user_id: int, chat_id: int) -> dict | None:
    # Cache negative lookups too: ordinary screen transitions need no DB read.
    if CONTACT_KEY not in user_data:
        user_data[CONTACT_KEY] = (load_payload(user_id) or {}).get(CONTACT_KEY)
    prompt = user_data[CONTACT_KEY]
    return (
        prompt if isinstance(prompt, dict) and prompt.get("chat") == chat_id else None
    )


async def show_contact_keyboard(update, context, target: dict) -> None:
    chat = ctx.chat(update)
    if chat.type != "private":
        return
    data, user_id = ctx.data(context), ctx.user(update).id
    if contact_prompt(data, user_id, chat.id):
        await hide_contact_keyboard(context.bot, data, user_id, chat.id, force=True)
    try:
        msg = await context.bot.send_message(
            chat_id=chat.id,
            text=tr("wizard.contact.prompt"),
            reply_markup=ReplyKeyboardMarkup([[CONTACT_BUTTON]], resize_keyboard=True),
            disable_notification=True,
        )
    except TelegramError as exc:
        logger.info("Contact keyboard unavailable: %s", exc)
        return  # Manual input and inline navigation remain available.
    data[CONTACT_KEY] = {"chat": chat.id, "message": msg.message_id, "target": target}
    save_payload_key(user_id, CONTACT_KEY, data[CONTACT_KEY])


async def hide_contact_keyboard(bot, data, user_id, chat_id, *, force=False) -> None:
    if user_id is None:
        return
    prompt = contact_prompt(data, user_id, chat_id)
    if not prompt:
        return
    try:
        msg = await bot.send_message(
            chat_id=chat_id,
            text=LEGACY_KEYBOARD_RESET_TEXT,
            reply_markup=ReplyKeyboardRemove(),
            disable_notification=True,
        )
    except TelegramError as exc:
        logger.info("Contact keyboard removal failed: %s", exc)
        if prompt:
            # Retry on the next exit, but never accept a press for a closed field.
            prompt.pop("target", None)
            save_payload_key(user_id, CONTACT_KEY, prompt)
        return
    ids = [msg.message_id]
    if prompt:
        ids.append(prompt["message"])
        if "hint" in prompt:
            ids.append(prompt["hint"])
        data[CONTACT_KEY] = None
        save_payload_key(user_id, CONTACT_KEY, None)
    data[LEGACY_KEYBOARD_RESET_KEY] = True
    await cleanup_messages(bot, chat_id, ids)


async def drop_legacy_reply_keyboard(
    update: Any, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Убирает «прилипшую» reply-клавиатуру старых версий бота.

    Кнопки «Создать пост»/«Черновики» остались только у клиентов, которые
    пользовались прежними версиями: Telegram хранит клавиатуру у себя, пока
    бот не пришлёт `ReplyKeyboardRemove`.

    Вызывается ТОЛЬКО на входах в актуальный UI (`/start`, главное меню,
    старт конструктора, `open_admin`), а не на каждом экране. Клавиатуру
    снимает только `send_message` (правка сообщения её не трогает), поэтому
    уходит отдельное служебное сообщение — и сразу удаляется best-effort:
    в чате не должно остаться ни следа, а inline-кнопки экрана не затрагиваются.
    Любая ошибка Telegram логируется и не ломает вход.

    Повторно не отправляется: Telegram держит клавиатуру, пока бот не пришлёт
    новый `ReplyKeyboardMarkup`. У временной кнопки контакта отдельный цикл.
    """
    user_data = ctx.data(context)
    chat_id = ctx.chat(update).id
    user_id = ctx.user(update).id
    if contact_prompt(user_data, user_id, chat_id):
        # One removal closes both keyboards, including after a cold start.
        await hide_contact_keyboard(context.bot, user_data, user_id, chat_id)
        return
    if user_data.get(LEGACY_KEYBOARD_RESET_KEY):
        return
    try:
        message = await context.bot.send_message(
            chat_id=chat_id,
            text=LEGACY_KEYBOARD_RESET_TEXT,
            reply_markup=ReplyKeyboardRemove(selective=False),
            disable_notification=True,
        )
    except Exception as e:  # noqa: BLE001 — вход не должен ломаться
        logger.info("Reply-клавиатура не снята (Telegram ошибся): %s", e)
        return
    user_data[LEGACY_KEYBOARD_RESET_KEY] = True
    message_id = getattr(message, "message_id", None)
    if message_id is not None:
        await cleanup_messages(context.bot, chat_id, [int(message_id)])


# —— долговременное состояние (таблица user_states) ————————————————————


def _dumps(payload: dict | None) -> str | None:
    if not payload:
        return None
    return json.dumps(payload, ensure_ascii=False)


def _loads(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def save_state(
    user_id: int,
    user_data: dict,
    chat_id: int,
    payload: dict | None,
    *,
    pause_sections: bool = False,
) -> bool:
    """
    Сохраняет снимок состояния: ref экрана + WIP-payload.

    Вызывается после каждого надёжно принятого изменения: в БД попадает
    только подтверждённо сохранённый WIP — поэтому очистка временных
    сообщений пользователя безопасна даже при аварийном рестарте.
    Ошибка БД не прерывает сценарий (логируется) — данные остаются в
    user_data и попробуются сохранить при следующем изменении.

    Возвращает True, если снимок подтверждённо записан (очистка временных
    сообщений разрешена), False — сбой БД (очистка откладывается).
    """
    session = SessionLocal()
    try:
        row = session.get(UserState, user_id)
        if row is None:
            row = UserState(user_id=user_id)
            session.add(row)
        row.chat_id = chat_id
        ref = screen_ref(user_data)
        row.screen_message_id = ref["message_id"] if ref else None
        row.payload = _dumps(payload)
        row.updated_at = utcnow()
        if pause_sections:
            for model in (PlaceSession, AdminSession, BrickSession, TemplateSession):
                section = cast(
                    AdminSession | BrickSession | PlaceSession | TemplateSession | None,
                    session.get(model, user_id),
                )
                if section is not None and (draft := _loads(section.payload)):
                    draft[PAUSED_KEY] = True
                    section.payload = json.dumps(draft, ensure_ascii=False)
        session.commit()
        return True
    except Exception as e:
        session.rollback()
        logger.error(f"Не удалось сохранить состояние пользователя {user_id}: {e}")
        return False
    finally:
        session.close()


def load_state(
    user_id: int, *, strict: bool = False
) -> tuple[dict | None, dict | None]:
    """
    Читает (screen_ref, payload) из user_states.

    Используется при восстановлении после рестарта: экран известен — /start
    отредактирует его, а не создаст новый; WIP непуст — можно продолжить.
    """
    session = SessionLocal()
    try:
        row = session.get(UserState, user_id)
        if row is None:
            return None, None
        ref = (
            {"chat_id": row.chat_id, "message_id": row.screen_message_id}
            if row.chat_id is not None and row.screen_message_id is not None
            else None
        )
        return ref, _loads(row.payload)
    except Exception as e:
        if strict:
            raise
        logger.error(f"Не удалось прочитать состояние пользователя {user_id}: {e}")
        return None, None
    finally:
        session.close()


def clear_payload(user_id: int) -> None:
    """Очищает WIP-снимок (пост завершён/сохранён/отменён). ref экрана остаётся."""
    session = SessionLocal()
    try:
        row = session.get(UserState, user_id)
        if row is not None:
            row.payload = None
            row.updated_at = utcnow()
            session.commit()
    except Exception as e:
        session.rollback()
        logger.error(f"Не удалось очистить WIP пользователя {user_id}: {e}")
    finally:
        session.close()


def hydrate_screen_ref(user_data: dict, user_id: int) -> dict | None:
    """
    Восстанавливает ref экрана из БД в user_data (после рестарта процесса).

    Возвращает ref, если он известен; user_data заполняется молча — вызывающий
    решает, как его использовать (обычно — рендер экрана через существующее
    сообщение).
    """
    ref, _payload = load_state(user_id)
    if ref:
        user_data["screen"] = ref
    return ref


def load_payload(user_id: int) -> dict | None:
    """Читает только WIP-payload (без ref экрана)."""
    _ref, payload = load_state(user_id)
    return payload


def save_screen_ref(user_id: int, user_data: dict, chat_id: int) -> None:
    """
    Сохраняет ref экрана в БД, НЕ трогая WIP-payload.

    Используется при отрисовке экранов вне диалога (главное меню, справка):
    экран должен пережить рестарт, а незавершённый пост — остаться в БД
    до явного завершения.
    """
    _ref, payload = load_state(user_id)
    save_state(user_id, user_data, chat_id, payload)


def _save_payload_only(user_id: int, payload: dict | None) -> bool:
    """
    Пишет payload в `user_states`, НЕ трогая ref экрана.

    Отдельная запись нужна служебным отметкам интерфейса (id временного
    Rich Message, §53): они меняются независимо от экрана, и перезапись
    `screen_message_id` из user_data была бы ложной. Сбой БД логируется и
    не прерывает сценарий; возвращает True при подтверждённой записи.
    """
    session = SessionLocal()
    try:
        row = session.get(UserState, user_id)
        if row is None:
            row = UserState(user_id=user_id)
            session.add(row)
        row.payload = _dumps(payload)
        row.updated_at = utcnow()
        session.commit()
        return True
    except Exception as e:
        session.rollback()
        logger.error(
            "Не удалось сохранить отметку интерфейса пользователя %s: %s",
            user_id,
            e,
        )
        return False
    finally:
        session.close()


def save_payload_key(user_id: int, key: str, value: object) -> bool:
    """
    Пишет ОДНУ отметку интерфейса в `user_states.payload`.

    Отметки (id временного сообщения, запись о незавершённой правке поля)
    меняются независимо от экрана и WIP-снимка конструктора: перезапись
    `screen_message_id` из `user_data` была бы ложной. `value=None` убирает
    ключ. Возвращает True при подтверждённой записи.
    """
    payload = load_payload(user_id) or {}
    if value is None:
        if key not in payload:
            return True
        payload.pop(key, None)
    else:
        payload[key] = value
    return _save_payload_only(user_id, payload or None)


def remember_rich_temp(
    user_id: int, user_data: dict, message_id: int, *, chat_id: int | None = None
) -> None:
    """
    Запоминает id временного Rich Message (справки) в user_data И в БД (§53).

    Rich Message нельзя отредактировать в обычный экран, поэтому после
    рестарта процесса его нужно УДАЛИТЬ — иначе рядом с новым экраном
    остаётся живая кнопка возврата (две конкурирующие клавиатуры). Отметка
    живёт в существующем `user_states.payload` рядом с resume-снимком
    конструктора: отдельного столбца (и миграции) не требуется, живые базы
    не меняются. Сбой БД не ломает справку: id остаётся хотя бы в user_data.
    """
    user_data[RICH_TEMP_KEY] = int(message_id)
    user_data[RICH_TEMP_CHAT_KEY] = chat_id
    # Состояние БД известно: следующий drop не должен читать её впустую.
    user_data[RICH_TEMP_KNOWN_KEY] = True
    payload = load_payload(user_id) or {}
    payload[RICH_TEMP_PAYLOAD_KEY] = int(message_id)
    if chat_id is not None:
        payload[RICH_TEMP_CHAT_KEY] = chat_id
    else:
        payload.pop(RICH_TEMP_CHAT_KEY, None)
    _save_payload_only(user_id, payload)


def load_rich_temp(user_id: int) -> int | None:
    """id временного Rich Message из `user_states.payload` (None — нет)."""
    payload = load_payload(user_id)
    if not payload:
        return None
    value = payload.get(RICH_TEMP_PAYLOAD_KEY)
    return int(value) if isinstance(value, int) else None


def _forget_rich_temp(user_id: int) -> None:
    """
    Снимает отметку временного Rich Message из `user_states.payload`.

    Вызывается, когда справка удалена (или уже удалена ранее): повторно
    удалять то же сообщение не нужно, а «мусорный» id остался бы в payload
    навсегда. Сбой БД логируется внутри `_save_payload_only`.
    """
    payload = load_payload(user_id)
    if not payload or RICH_TEMP_PAYLOAD_KEY not in payload:
        return
    payload.pop(RICH_TEMP_PAYLOAD_KEY, None)
    payload.pop(RICH_TEMP_CHAT_KEY, None)
    _save_payload_only(user_id, payload or None)


async def reanchor_screen(update: Any, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Пересоздаёт экран рядом с вводом пользователя (Stage 16, дефект №7).

    Вызывается при навигации ПОЛЬЗОВАТЕЛЬСКИМ СООБЩЕНИЕМ (команда или текст
    кнопки меню): сообщение-экран остаётся ВЫШЕ по чату, чем ввод, и ответ
    бота пользователь не видит. Перед отрисовкой нового экрана старое
    сообщение удаляется best-effort, ref очищается в user_data и в БД
    (WIP-payload сохраняется) — следующий render_screen создаёт НОВОЕ
    сообщение уже рядом с последним вводом пользователя.

    Callback-навигация (кнопки на экране) и сообщения НЕ новее экрана
    не пересоздают экран: он и так рядом с вводом — ничего не делается.
    Удаление best-effort: отказ Telegram не прерывает навигацию.
    """
    user_data = ctx.data(context)
    ref = screen_ref(user_data)
    if ref is None:
        # после рестарта процесса ref известен только БД — восстанавливаем
        ref = hydrate_screen_ref(user_data, ctx.user(update).id)
    if ref is None:
        return False
    if ref["chat_id"] != ctx.chat(update).id:
        return False
    if getattr(update, "callback_query", None) is not None:
        return False  # кнопки нажаты на самом экране — он и так рядом
    message = getattr(update, "effective_message", None)
    if message is None or message.message_id <= ref["message_id"]:
        return False  # сообщение не новее экрана — пересоздание не нужно

    await cleanup_messages(context.bot, ref["chat_id"], [ref["message_id"]])
    user_data.pop("screen", None)
    try:
        # ref в БД очищается с сохранением WIP-payload (отказ БД best-effort)
        user_id = ctx.user(update).id
        _ref, payload = load_state(user_id)
        save_state(user_id, user_data, ref["chat_id"], payload)
    except Exception as e:  # noqa: BLE001 — навигация не должна прерываться
        logger.info(f"Не удалось очистить ref экрана в БД ({e}) — продолжаем.")
    logger.info("Экран пересоздаётся рядом с вводом пользователя.")
    return True

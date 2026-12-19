# announcement_controls.py
"""
Poster 2.5, §18–22/§27: управление готовым анонсом.

У готового анонса НЕТ промежуточного экрана «✅ Анонс готов». Управление
живёт там же, где сам анонс:

- без фото и с одним фото — inline-клавиатура прямо на сообщении анонса
  (`sendMessage`/`sendPhoto` умеют нести `reply_markup`);
- с 2+ фото — одна отдельная панель управления: `sendMediaGroup` общей
  клавиатуры не принимает, а второе сообщение с полным текстом запрещено
  (§22). Панель — служебный экран (§5.1), переиспользуется редакторами
  (§27) и не дублирует текст анонса.

Кнопки всегда привязаны к КОНКРЕТНОМУ экземпляру (`announcement_instances`),
а не к черновику: после повторного открытия прежний экземпляр архивный, его
кнопки обязаны отвечать «устарело», а не открывать чужой редактор (§30–32).
Поэтому протокол callback — `anp_{action}:{instance_id}`, и он одинаков для
клавиатуры на сообщении, и для отдельной панели.
"""

from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from utils.ui_texts import tr

# Маркер записи панели в журнале FakeBot/тестах: как у экрана и живого блока,
# это отдельный экземпляр `LinkPreviewOptions`. Панель — служебное сообщение
# (§5.1), а не пост: `h.posts()` не должен считать её анонсом.
PANEL_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Префикс всех кнопок управления готовым анонсом. Отделён от `aw_`
# (конструктор): по нему обработчик отличает управление экземпляром от
# шагов мастера, даже если сообщение осталось в чате после рестарта.
PANEL_CALLBACK_PREFIX = "anp_"

# Действия панели. Полный редактор (§18): поля, доп. поля, фотографии,
# выход в меню. Имена короткие — callback_data ограничен 64 байтами.
ACTION_DATA = "data"
ACTION_PHOTOS = "photos"
ACTION_EXTRAS = "extras"
ACTION_MENU = "menu"
# «rich_info» — временная кнопка-уведомление ordinary→Rich (ТЗ v3 §4.4):
# на клавиатуре готового Rich она показывает только полный текст уведомления
# (`query.answer`), ничего не меняя. В набор действий клавиатуры PANEL_ACTIONS
# она НЕ входит (иначе ломается паритет состава кнопок §18–22), но парсер и
# фильтр обработчика принимают её как служебное действие панели; обработчик
# отвечает на неё до любых side effects (см. handlers/announcement_panel.py).
ACTION_RICH_INFO = "rich_info"
PANEL_ACTIONS = (
    ACTION_DATA,
    ACTION_PHOTOS,
    ACTION_EXTRAS,
    ACTION_MENU,
)
PANEL_CALLBACK_ACTIONS = (*PANEL_ACTIONS, ACTION_RICH_INFO)

# Фильтр обработчика: только известные действия и числовой id экземпляра.
# Строже `parse_panel_callback` он не заменяет: подделанный callback с тем же
# префиксом всё равно получит короткий ответ, а не доменную ошибку.
PANEL_CALLBACK_PATTERN = (
    rf"^{PANEL_CALLBACK_PREFIX}({'|'.join(PANEL_CALLBACK_ACTIONS)}):\d+$"
)

# Poster 2.5.3 §5: список ТЕКСТОВЫХ полей анонса. Он живёт не на отдельном
# экране, а на самом управлении: у 0–1 фото — клавиатурой сообщения анонса,
# у медиагруппы — текстом её единственной панели. Поэтому у протокола свой
# префикс: кнопки списка не являются действиями панели и разбираются
# отдельно (проверка экземпляра у них та же).
FIELD_CALLBACK_PREFIX = "anf_"
FIELD_ACTION_PAGE = "page"
FIELD_ACTION_SELECT = "sel"
FIELD_ACTION_BACK = "back"
FIELD_ACTIONS = (FIELD_ACTION_PAGE, FIELD_ACTION_SELECT, FIELD_ACTION_BACK)

# `anf_page:{instance_id}:{offset}`, `anf_sel:{instance_id}:{brick_id}`,
# `anf_back:{instance_id}` — id экземпляра обязателен, страница и кирпичик
# необязательны в зависимости от действия.
FIELD_CALLBACK_PATTERN = (
    rf"^{FIELD_CALLBACK_PREFIX}({'|'.join(FIELD_ACTIONS)}):\d+(?::\d+)?$"
)

# Poster 2.5.4 §1: ВВОД значения выбранного поля живёт на самом анонсе.
# Отдельного служебного сообщения-вопроса больше нет: клавиатура того же
# сообщения (0–1 фото) или единственной панели медиагруппы заменяется
# клавиатурой ввода. Свой префикс нужен, чтобы кнопки ввода работали после
# рестарта службы (когда состояния диалога нет) и не пересекались ни с `anp_`,
# ни с `anf_`, ни с `aw_` конструктора.
FIELD_INPUT_PREFIX = "anq_"
FIELD_INPUT_ACTION_BACK = "back"
FIELD_INPUT_ACTION_SKIP = "skip"
FIELD_INPUT_ACTION_TIME = "time"
FIELD_INPUT_ACTION_DAY = "day"
FIELD_INPUT_ACTION_CHOICE = "choice"
FIELD_INPUT_ACTION_CHOICE_DONE = "choice_done"
FIELD_INPUT_ACTION_CALENDAR = "cal"
FIELD_INPUT_ACTION_RANGE = "range"
FIELD_INPUT_ACTION_MONTH = "month"
FIELD_INPUT_ACTION_CALQUICK = "calquick"
# 2.5.4 §3: отмена НЕОПУБЛИКОВАННОЙ правки поля с экрана ошибки длины.
# Хвост несёт ревизию черновика: позднее/повторное нажатие после успешного
# сохранения не откатывает новое значение (см. `_cancel_field_length_edit`).
FIELD_INPUT_ACTION_CANCEL = "cancel"
# 2.5.5 §1: «Отменить» на клавиатуре ВВОДА поля (не экран ошибки длины).
# Отдельное действие, а не `cancel`: тот маршрут откатывает незавершённую
# правку по ревизии черновика, а здесь ничего не откатывается — прежнее
# значение остаётся, ввод просто прекращается. Хвоста у кнопки нет, поэтому
# нажатие не зависит от ревизии и не может «опоздать».
FIELD_INPUT_ACTION_ABORT = "abort"
FIELD_INPUT_ACTIONS = (
    FIELD_INPUT_ACTION_BACK,
    FIELD_INPUT_ACTION_SKIP,
    FIELD_INPUT_ACTION_TIME,
    FIELD_INPUT_ACTION_DAY,
    FIELD_INPUT_ACTION_CHOICE,
    FIELD_INPUT_ACTION_CHOICE_DONE,
    FIELD_INPUT_ACTION_CALENDAR,
    FIELD_INPUT_ACTION_RANGE,
    FIELD_INPUT_ACTION_MONTH,
    FIELD_INPUT_ACTION_CALQUICK,
    FIELD_INPUT_ACTION_CANCEL,
    FIELD_INPUT_ACTION_ABORT,
)

# `anq_back:{instance_id}:{brick_id}` и остальные действия списка ввода.
# Хвост (значение времени, дата, номер варианта, месяц) необязателен и
# разбирается по действию: у времени значение содержит двоеточие.
FIELD_INPUT_CALLBACK_PATTERN = (
    rf"^{FIELD_INPUT_PREFIX}({'|'.join(FIELD_INPUT_ACTIONS)}):\d+:\d+(?::[^\s:]+)*$"
)

# Ответ на кнопку устаревшего экземпляра (§32, сценарий Ж). Кнопка могла
# пережить архив, удаление записи или рестарт службы: пользователь получает
# только пояснение, без правки экранов и записей в БД.
STALE_INSTANCE_TEXT = tr("errors.stale.instance")


def panel_callback(action: str, instance_id: int) -> str:
    """
    `callback_data` кнопки управления (протокол §32, подготовка C3).

    В данных только действие и id экземпляра: черновик, чат и поколение
    восстанавливаются по экземпляру, поэтому устаревшая кнопка физически
    не может открыть чужой анонс.
    """
    if action not in PANEL_CALLBACK_ACTIONS:
        raise ValueError(f"Неизвестное действие панели анонса: {action!r}")
    return f"{PANEL_CALLBACK_PREFIX}{action}:{int(instance_id)}"


def parse_panel_callback(data: str | None) -> tuple[str, int] | None:
    """
    Разбирает `anp_{action}:{instance_id}`; None — данные не нашего формата.

    Строгий разбор нужен обработчику: подделанный или обрезанный callback
    должен получить короткий ответ, а не доменную ошибку.
    """
    raw = (data or "").strip()
    if not raw.startswith(PANEL_CALLBACK_PREFIX):
        return None
    parts = raw.split(":")
    if len(parts) != 2:
        return None
    action = parts[0][len(PANEL_CALLBACK_PREFIX) :]
    if action not in PANEL_CALLBACK_ACTIONS or not parts[1].isdigit():
        return None
    instance_id = int(parts[1])
    if instance_id <= 0:
        return None
    return action, instance_id


def field_callback(action: str, instance_id: int, value: int | None = None) -> str:
    """
    `callback_data` кнопки списка текстовых полей (2.5.3 §5).

    `value` — смещение страницы (`page`) или id кирпичика (`sel`); у
    «◀️ Назад» его нет. Как и у `anp_`, в данных только id экземпляра:
    черновик и чат восстанавливаются по записи, поэтому старая кнопка
    списка не может открыть чужой анонс.
    """
    if action not in FIELD_ACTIONS:
        raise ValueError(f"Неизвестное действие списка полей: {action!r}")
    base = f"{FIELD_CALLBACK_PREFIX}{action}:{int(instance_id)}"
    if action == FIELD_ACTION_BACK:
        return base
    if value is None:
        raise ValueError(f"Действию списка полей {action!r} нужен параметр.")
    return f"{base}:{int(value)}"


def parse_field_callback(data: str | None) -> tuple[str, int, int | None] | None:
    """
    Разбирает `anf_{action}:{instance_id}[:{value}]`.

    `None` — данные не нашего формата; подделанный callback получает тот же
    короткий ответ «устарело», что и кнопка архивного экземпляра.
    """
    raw = (data or "").strip()
    if not raw.startswith(FIELD_CALLBACK_PREFIX):
        return None
    parts = raw.split(":")
    if len(parts) not in {2, 3}:
        return None
    action = parts[0][len(FIELD_CALLBACK_PREFIX) :]
    if action not in FIELD_ACTIONS or not parts[1].isdigit():
        return None
    instance_id = int(parts[1])
    if instance_id <= 0:
        return None
    value: int | None = None
    if len(parts) == 3:
        if not parts[2].isdigit():
            return None
        value = int(parts[2])
    if action == FIELD_ACTION_BACK:
        return (action, instance_id, None) if value is None else None
    if value is None:
        return None
    return action, instance_id, value


def field_input_callback(
    action: str,
    instance_id: int,
    brick_id: int,
    *tail: object,
) -> str:
    """
    `callback_data` кнопки ВВОДА значения поля (2.5.4 §1).

    В данных только id экземпляра и кирпичика плюс хвост действия: черновик,
    ревизия и чат восстанавливаются по записи, поэтому клавиатура ввода
    продолжает работать после рестарта службы и не может открыть чужой
    анонс. Хвост (значение времени, дата, номер варианта, месяц) необязателен.
    """
    if action not in FIELD_INPUT_ACTIONS:
        raise ValueError(f"Неизвестное действие ввода поля: {action!r}")
    base = f"{FIELD_INPUT_PREFIX}{action}:{int(instance_id)}:{int(brick_id)}"
    parts = [base]
    for item in tail:
        if item is None:
            continue
        parts.append(str(item))
    return ":".join(parts)


def parse_field_input_callback(
    data: str | None,
) -> tuple[str, int, int, tuple[str, ...]] | None:
    """
    Разбирает `anq_{action}:{instance_id}:{brick_id}[:...]`.

    `None` — данные не нашего формата: подделанный callback получает тот же
    короткий ответ «устарело», что и кнопка архивного экземпляра.
    """
    raw = (data or "").strip()
    if not raw.startswith(FIELD_INPUT_PREFIX):
        return None
    parts = raw.split(":")
    if len(parts) < 3:
        return None
    action = parts[0][len(FIELD_INPUT_PREFIX) :]
    if action not in FIELD_INPUT_ACTIONS:
        return None
    if not parts[1].isdigit() or not parts[2].isdigit():
        return None
    instance_id = int(parts[1])
    brick_id = int(parts[2])
    if instance_id <= 0 or brick_id <= 0:
        return None
    return action, instance_id, brick_id, tuple(parts[3:])


def panel_keyboard(
    instance_id: int,
    *,
    photos_count: int = 0,
    extras_available: bool = True,
) -> InlineKeyboardMarkup:
    """
    Клавиатура управления экземпляром: ровно действия редактора (§18/§27).

    «Изменить» и «В меню» отдельными кнопками не дублируются: категории
    правки и есть управление, а выход в меню завершает работу с анонсом.
    Порядок повторяет экран правки, к которому привык автор: данные и фото
    в одной строке, дополнительные поля — ниже.

    `extras_available` — результат общего предиката
    (`announcement_store.extras_available`): у шаблона без расширенной
    версии/кандидатов кнопка «🧩 Дополнительные поля» не показывается,
    иначе она открывала бы пустой экран (Poster 2.5.2 §4).
    """
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                tr("buttons.finished.data"),
                callback_data=panel_callback(ACTION_DATA, instance_id),
            ),
            InlineKeyboardButton(
                tr("buttons.finished.photos", count=photos_count),
                callback_data=panel_callback(ACTION_PHOTOS, instance_id),
            ),
        ]
    ]
    if extras_available:
        rows.append(
            [
                InlineKeyboardButton(
                    tr("buttons.finished.extras_edit"),
                    callback_data=panel_callback(ACTION_EXTRAS, instance_id),
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.finished.main_menu"),
                callback_data=panel_callback(ACTION_MENU, instance_id),
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def rich_info_notice_text() -> str:
    """Полный текст уведомления о переходе ordinary→Rich (ТЗ v3 §1)."""
    return tr("wizard.rich_transition.notice")


def rich_info_callback(instance_id: int) -> str:
    """`callback_data` кнопки-уведомления: `anp_rich_info:<instance_id>`."""
    return f"{PANEL_CALLBACK_PREFIX}{ACTION_RICH_INFO}:{int(instance_id)}"


def with_rich_notice(
    keyboard: InlineKeyboardMarkup | None,
    instance_id: int | None,
) -> InlineKeyboardMarkup | None:
    """
    Временная верхняя строка-уведомление на управлении готового Rich (§4.4).

    Уведомление — не часть публикуемого HTML и не отдельное сообщение:
    полная строка каталога становится label'ом первой кнопки существующей
    клавиатуры (`anp_rich_info:<instance_id>`), все прежние строки и порядок
    сохраняются. `None`/чужой экземпляр — клавиатура возвращается без изменений.
    """
    if keyboard is None or instance_id is None:
        return keyboard
    rows = [list(row) for row in keyboard.inline_keyboard]
    notice = InlineKeyboardButton(
        rich_info_notice_text(),
        callback_data=rich_info_callback(instance_id),
    )
    return InlineKeyboardMarkup([[notice], *rows])


def panel_text() -> str:
    """
    Текст отдельной панели управления (только для 2+ фото).

    Это служебная строка, а НЕ «✅ Анонс готов» и не копия анонса: панель
    лишь объясняет, к чему относятся кнопки ниже (§22).
    """
    return tr("wizard.panel.text")


async def send_panel(
    bot,
    chat_id: int,
    instance_id: int,
    *,
    photos_count: int = 0,
    extras_available: bool = True,
) -> int | None:
    """
    Отправляет ОДНУ панель управления для медиагруппы; возвращает её id.

    Панель — отдельная операция ПОСЛЕ доставки контента (§22): текст альбома
    уже ушёл caption'ом первого элемента, поэтому здесь только служебная
    строка и кнопки. `None` — Telegram не вернул сообщение; вызывающий слой
    не считает это сбоем доставки анонса.
    """
    message = await bot.send_message(
        chat_id=chat_id,
        text=panel_text(),
        parse_mode="HTML",
        reply_markup=panel_keyboard(
            instance_id,
            photos_count=photos_count,
            extras_available=extras_available,
        ),
        link_preview_options=PANEL_LINK_PREVIEW,
    )
    message_id = getattr(message, "message_id", None)
    return int(message_id) if message_id is not None else None

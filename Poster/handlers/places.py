# handlers/places.py
"""
Раздел «Места» (Stage 19B): поиск, карточка, создание и альтернативные имена.

Сценарий самостоятельный и НЕ меняет девятишаговый мастер поста: выбранное
место хранится только в ограниченном состоянии `place_sessions`. Никакого
скрытого создания места при поиске нет; создание и добавление названия —
только после явных действий пользователя.

Один экран (`utils.screen`) перерисовывается на месте. Callback-и проверяют
актуальную фазу и существование места: устаревшая/подменённая кнопка не
меняет данные. Текстовый ввод принимается только в явных фазах ожидания и
регистрируется ПОСЛЕ ConversationHandler мастера, поэтому не перехватывает
названия, даты и другие поля активного визарда.
"""

from __future__ import annotations

import logging
from html import escape as html_escape

from sqlalchemy import select
from sqlalchemy.orm import Session
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
from admin_state import clear_admin_session
from brick_state import clear_brick_session
from database import SessionLocal
from handlers.place_invite_screen import invite_copy_button, invite_url_text
from models import PlaceName, User
from permissions import can_manage_place
from place_edit_store import PlaceEditValueError, clean_address_text
from place_state import load_place_session, save_place_session
from place_store import (
    PlaceDetails,
    PlaceNameError,
    SearchResult,
    add_alternative_name,
    clean_display_name,
    create_place,
    find_name_conflicts,
    get_place_details,
    get_place_name,
    list_places,
    normalize_place_name,
    place_emoji,
    search_places,
    validate_place_city,
    validate_place_name,
)
from template_state import clear_template_session
from user_store import get_or_create_user
from utils import pagination, screen
from utils import tg_context as ctx
from utils.place_labels import place_title
from utils.ui_texts import tr, tr_safe
from utils.validators import normalize_url

logger = logging.getLogger(__name__)

# Poster 2.5 §14: единый размер страницы для всех длинных списков.
PLACES_PAGE_SIZE = pagination.PAGE_SIZE
SEARCH_PAGE_SIZE = pagination.PAGE_SIZE
NAMES_PAGE_SIZE = pagination.PAGE_SIZE
CARD_ALIASES_LIMIT = 5
BUTTON_TEXT_LIMIT = 60

TEXT_INPUT_PHASES = {
    "search_input",
    "create_input",
    "create_city_input",
    # Poster 2.5: необязательные шаги мастера — адрес и ссылка.
    "create_address_input",
    "create_url_input",
    "alias_input",
    "pick_search_input",
    "manage_search_input",
}

PHASES = {
    "hub",
    "search_input",
    "search_results",
    "all_places",
    "create_input",
    "create_check",
    # Poster 2.0 U1a: последовательный вопрос о городе при регистрации.
    "create_city_input",
    # Poster 2.5: необязательные адрес и ссылка площадки.
    "create_address_input",
    "create_url_input",
    "existing_choice",
    "confirm",
    "names",
    "alias_input",
    "alias_warning",
    "admin_request",
    "confirmed",
    # Poster 2.0 S2: выбор площадки для немедленного старта анонса.
    "pick",
    "pick_search_input",
    "pick_search_results",
    # Poster 2.1 R2: справочник «Управление → Площадки» (без анонса).
    "manage_list",
    "manage_search_input",
    "manage_search_results",
    "manage_card",
    "manage_admin_request",
}


def _h(value: object) -> str:
    """HTML-экранирование; None в карточку не попадает (поля скрываются)."""
    return html_escape(str(value))


def _button_name(prefix: str, name: str) -> str:
    """
    Подпись inline-кнопки ограничена платформой (64 символа).

    Полное название всегда есть в тексте экрана; сокращается только подпись
    кнопки, поэтому данные не теряются.
    """
    available = max(BUTTON_TEXT_LIMIT - len(prefix), 1)
    if len(name) <= available:
        return prefix + name
    return prefix + name[: max(available - 1, 1)] + "…"


def _place_title(name: str, city: str | None) -> str:
    """
    «Название · Город» для списков (Poster 2.0 U1a).

    Общее правило живёт в `utils.place_labels`: им же пользуется визард
    анонса, поэтому списки не расходятся в формате строки.
    """
    return place_title(name, city)


def _short(value: object, limit: int = 100) -> str:
    """Короткая подпись для пояснения; полное название остаётся в карточке."""
    text = str(value)
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 1)] + "…"


def _safe_link(url: str) -> str:
    """Ссылка — только http(s); иначе показываем как обычный текст."""
    if url.lower().startswith(("http://", "https://")):
        return f'<a href="{_h(url)}">{_h(url)}</a>'
    return _h(url)


def _admin_request_text(details: PlaceDetails) -> str:
    """Объяснение кнопки «Я админ места»; заявка не создаётся."""
    contact = config.SUPERADMIN_CONTACT_URL
    if contact:
        contact_line = tr_safe(
            "places.admin_request.kontakt_superadministratora_poster",
            contact=_safe_link(contact),
        )
    else:
        contact_line = tr("places.admin_request.kontakt_administratora_poka_ukazan")
    return tr_safe(
        "places.admin_request.ya_admin_mesta_naznachit",
        canonical_name=_h(details.canonical_name),
        contact_line=contact_line,
    )


def _clamp_offset(offset: int, total: int, page_size: int) -> int:
    """Безопасная страница: не уходим в пустоту после удаления записей."""
    if total <= 0:
        return 0
    max_offset = ((total - 1) // page_size) * page_size
    return min(max(offset, 0), max_offset)


def _page_value(state: dict, key: str = "page") -> int:
    """Номер страницы из JSON: битое/отрицательное значение безопасно = 0."""
    try:
        value = int(state.get(key) or 0)
    except (TypeError, ValueError):
        return 0
    return max(value, 0)


def _ensure_user(session: Session, update: Update) -> User:
    """Внутренний users.id для авторства; username — лишь подсказка."""
    telegram_user = ctx.user(update)
    return get_or_create_user(
        session,
        telegram_user.id,
        username=getattr(telegram_user, "username", None),
        full_name=getattr(telegram_user, "full_name", None),
    )


def _new_hub() -> dict:
    return {"phase": "hub"}


def _failed_add(state: dict, update: Update) -> None:
    message = getattr(update, "message", None)
    message_id = getattr(message, "message_id", None)
    if message_id is None:
        return
    ids = state.setdefault("failed_inputs", [])
    if message_id not in ids:
        ids.append(int(message_id))


def _failed_take(state: dict) -> list[int]:
    raw = state.pop("failed_inputs", None) or []
    out: list[int] = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _card_name(details: PlaceDetails, state: dict):
    target = state.get("display_name_id")
    if isinstance(target, int):
        for item in details.names:
            if item.id == target:
                return item
    return next(item for item in details.names if item.is_canonical)


def _card_text(
    details: PlaceDetails, state: dict, *, completion_note: str | None = None
) -> str:
    selected = _card_name(details, state)
    canonical = next(item for item in details.names if item.is_canonical)
    if selected.is_canonical:
        text = f"📍 {_h(selected.name)}"
    else:
        text = f"📍 {_h(selected.name)}\n" + tr(
            "places.card.canonical", name=canonical.name
        )

    alternatives = [
        item
        for item in details.names
        if not item.is_canonical and item.id != selected.id
    ]
    if alternatives:
        shown = alternatives[:CARD_ALIASES_LIMIT]
        text += tr("admin.place.alternativnye_nazvaniya") + "\n".join(
            f"— {_h(item.name)}" for item in shown
        )
        if len(alternatives) > len(shown):
            text += tr(
                "places.card.esche_otkroyte_vybrat",
                value=len(alternatives) - len(shown),
            )
    if details.address:
        text += f"\n\n{tr('places.card.addresses', address=details.address)}"
    if details.url:
        # tr_safe: ссылка уже приведена к безопасному виду `_safe_link`.
        text += "\n" + tr_safe("places.card.link", url=_safe_link(details.url))
    # Poster 2.0 U1a: город есть у новых площадок; у старых записей его нет,
    # и пустое значение показывается явным «—», а не пропадает из карточки.
    text += "\n" + tr("places.card.city", city=details.city or "—")
    text += f"\n\n{tr('places.card.hint')}"
    return text


def _confirmation_text(details: PlaceDetails, state: dict) -> str:
    selected = _card_name(details, state)
    canonical = next(item for item in details.names if item.is_canonical)
    text = tr_safe("places.confirmation.mesto_vybrano", name=_h(selected.name))
    if not selected.is_canonical:
        text += "\n" + tr("places.card.canonical", name=canonical.name)
    return text + tr("places.confirmation.scenariy_vybora_mesta_zavershen")


def _result_label(result: SearchResult, *, check: bool = False) -> str:
    if result.category == "canonical_exact":
        return (
            tr("places.result_label.tochnoe_sovpadenie")
            if check
            else tr("places.result_label.tochnoe_nazvanie")
        )
    if result.category == "alias_exact":
        return (
            tr_safe(
                "places.result_label.tochnoe_sovpadenie_alternativnoe",
                matched_name=_h(_short(result.matched_name)),
            )
            if check
            else tr_safe(
                "places.result_label.alternativnoe_nazvanie",
                matched_name=_h(_short(result.matched_name)),
            )
        )
    if result.category == "canonical_partial":
        return tr_safe(
            "places.result_label.chastichnoe_sovpadenie",
            matched_name=_h(_short(result.matched_name)),
        )
    if result.category == "alias_partial":
        return tr_safe(
            "places.result_label.chastichnoe_sovpadenie_2",
            matched_name=_h(_short(result.matched_name)),
        )
    if result.category == "city":
        city = result.city or ""
        return tr_safe("places.result_label.sovpadenie_gorodu", city=_h(_short(city)))
    return tr_safe(
        "places.result_label.pohozhee_nazvanie",
        matched_name=_h(_short(result.matched_name)),
    )


def _hub_content() -> tuple[str, InlineKeyboardMarkup]:
    text = f"{tr('places.hub.title')}\n\n{tr('places.hub.intro')}"
    keyboard = InlineKeyboardMarkup(
        [
            # Poster 2.5.4 §4: поиск и добавление — ОДНОЙ строкой, как в
            # выборе площадки при создании анонса (2.5 §16). Ниже — список
            # всех мест и возврат, без изменений.
            [
                InlineKeyboardButton(
                    tr("buttons.places.search"), callback_data="pl_search"
                ),
                InlineKeyboardButton(tr("buttons.places.add"), callback_data="pl_add"),
            ],
            [InlineKeyboardButton(tr("buttons.places.all"), callback_data="pl_all")],
            [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="main_menu")],
        ]
    )
    return text, keyboard


def _all_places_content(
    session: Session, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    offset = _page_value(state)
    places, total = list_places(session, offset=max(offset, 0), limit=PLACES_PAGE_SIZE)
    # Poster 2.5 §14: исчезнувшая последняя страница заменяется новой
    # последней, а не пустым экраном с активными стрелками.
    safe_offset = _clamp_offset(offset, total, PLACES_PAGE_SIZE)
    if safe_offset != offset:
        offset = safe_offset
        places, total = list_places(session, offset=offset, limit=PLACES_PAGE_SIZE)
    state["page"] = offset

    if total == 0:
        text = tr("places.all.empty")
        empty_keyboard = [
            [InlineKeyboardButton(tr("buttons.places.add"), callback_data="pl_add")],
            [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="main_menu")],
        ]
        return text, InlineKeyboardMarkup(empty_keyboard)

    text = f"{tr('places.all.title', total=total)}\n\n"
    for index, item in enumerate(places, start=offset + 1):
        text += f"{index}. {_h(_place_title(item.canonical_name, item.city))}\n"

    keyboard: list[list[InlineKeyboardButton]] = []
    for index, item in enumerate(places, start=offset + 1):
        keyboard.append(
            [
                InlineKeyboardButton(
                    _button_name(
                        f"{index}. ",
                        _place_title(item.canonical_name, item.city),
                    ),
                    callback_data=f"pl_open:{item.place_id}",
                )
            ]
        )
    nav = pagination.nav_keyboard_for_offset(
        offset, total, "pl_page", page_size=PLACES_PAGE_SIZE
    )
    if nav:
        keyboard.append(nav)
    keyboard.append(
        [InlineKeyboardButton(tr("buttons.places.add"), callback_data="pl_add")]
    )
    keyboard.append(
        [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="pl_back")]
    )
    return text, InlineKeyboardMarkup(keyboard)


def _search_results_content(
    session: Session, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    query = str(state.get("query") or "")
    results = search_places(session, query)
    total = len(results)
    offset = _clamp_offset(_page_value(state), total, SEARCH_PAGE_SIZE)
    state["page"] = offset
    page_results = results[offset : offset + SEARCH_PAGE_SIZE]

    if not results:
        text = tr("places.search.empty", query=query)
        empty_keyboard = [
            [InlineKeyboardButton(tr("buttons.places.add"), callback_data="pl_add")],
            [
                InlineKeyboardButton(
                    tr("buttons.nav.retry_search"), callback_data="pl_search"
                )
            ],
            [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="pl_back")],
        ]
        return text, InlineKeyboardMarkup(empty_keyboard)

    text = f"{tr('places.search.title', query=query)}\n\n"
    for index, result in enumerate(page_results, start=offset + 1):
        text += (
            f"{index}. {_h(_place_title(result.canonical_name, result.city))} — "
            f"{_result_label(result)}\n"
        )

    keyboard: list[list[InlineKeyboardButton]] = []
    for index, result in enumerate(page_results, start=offset + 1):
        keyboard.append(
            [
                InlineKeyboardButton(
                    _button_name(
                        f"{index}. ",
                        _place_title(result.canonical_name, result.city),
                    ),
                    callback_data=f"pl_open:{result.place_id}",
                )
            ]
        )
    nav = pagination.nav_keyboard_for_offset(
        offset, total, "pl_spage", page_size=SEARCH_PAGE_SIZE
    )
    if nav:
        keyboard.append(nav)
    keyboard.append(
        [
            InlineKeyboardButton(
                tr("buttons.nav.retry_search"), callback_data="pl_search"
            )
        ]
    )
    keyboard.append(
        [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="pl_back")]
    )
    return text, InlineKeyboardMarkup(keyboard)


def _create_check_content(
    session: Session, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    candidate = str(state.get("candidate") or "")
    results = search_places(session, candidate)[:PLACES_PAGE_SIZE]
    text = (
        f"{tr('places.create_check.title')}\n\n"
        f"{tr('places.create_check.input', name=candidate)}\n\n"
    )
    keyboard: list[list[InlineKeyboardButton]] = []
    if results:
        text += f"{tr('places.create_check.possible')}\n"
        for index, result in enumerate(results, start=1):
            text += (
                f"{index}. {_h(_place_title(result.canonical_name, result.city))} — "
                f"{_result_label(result, check=True)}\n"
            )
            keyboard.append(
                [
                    InlineKeyboardButton(
                        _button_name(
                            f"{index}. ",
                            _place_title(result.canonical_name, result.city),
                        ),
                        callback_data=f"pl_open:{result.place_id}",
                    )
                ]
            )
        text += f"\n{tr('places.create_check.confirm')}"
    else:
        text += tr("places.create_check.none")
    keyboard.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.eto_novoe_mesto"), callback_data="pl_create_confirm"
            )
        ]
    )
    keyboard.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.ispravit_nazvanie"), callback_data="pl_create_edit"
            )
        ]
    )
    keyboard.append(
        [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="pl_back")]
    )
    return text, InlineKeyboardMarkup(keyboard)


def _create_optional_content(state: dict) -> tuple[str, InlineKeyboardMarkup]:
    """
    Необязательный шаг мастера создания (адрес/ссылка): значение или пропуск.

    Клавиатура одна для обоих шагов: «◀️ Назад» к предыдущему шагу и
    «⏭ Пропустить». Пропуск НЕ стирает уже сохранённое значение — оно
    просто остаётся в состоянии и попадает в `create_place`.
    """
    phase = str(state.get("phase") or "")
    name = str(state.get("candidate") or "")
    city = str(state.get("city") or "")
    if phase == "create_address_input":
        text = tr("places.create_address_input", name=name, city=city)
        current = state.get("address")
        if isinstance(current, str) and current:
            text += "\n\n" + tr("places.create_address_input.current", address=current)
    else:
        text = tr("places.create_url_input", name=name, city=city)
        current = state.get("url")
        if isinstance(current, str) and current:
            text += "\n\n" + tr("places.create_url_input.current", url=current)
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    tr("buttons.nav.back"), callback_data="pl_create_back"
                ),
                InlineKeyboardButton(
                    tr("buttons.wizard.skip"), callback_data="pl_create_skip"
                ),
            ]
        ]
    )
    return text, keyboard


def _existing_choice_content(
    details: PlaceDetails, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    candidate = str(state.get("candidate") or "")
    try:
        candidate_normalized = normalize_place_name(candidate)
    except PlaceNameError:
        candidate_normalized = ""
    already = any(
        normalize_place_name(item.name) == candidate_normalized
        for item in details.names
    )
    text = tr_safe(
        "places.existing_choice.vy_vybrali_suschestvuyuschee_mesto",
        canonical_name=_h(details.canonical_name),
        candidate=_h(candidate),
    )
    keyboard: list[list[InlineKeyboardButton]] = []
    if already:
        text += tr("places.existing_choice.vvedennoe_nazvanie_sovpadaet")
    else:
        text += tr("places.existing_choice.mozhno_sohranit_vvedennoe_nazvanie")
        keyboard.append(
            [
                InlineKeyboardButton(
                    tr("buttons.places.sohranit_alternativnoe"),
                    callback_data="pl_save_candidate",
                )
            ]
        )
    keyboard.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.otkryt_kartochku_bez_sohraneniya"),
                callback_data="pl_skip_candidate",
            )
        ]
    )
    keyboard.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.nazad_proverke"), callback_data="pl_back"
            )
        ]
    )
    return text, InlineKeyboardMarkup(keyboard)


def _names_content(
    details: PlaceDetails, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    total = len(details.names)
    offset = _clamp_offset(_page_value(state, "names_page"), total, NAMES_PAGE_SIZE)
    state["names_page"] = offset
    page = details.names[offset : offset + NAMES_PAGE_SIZE]
    selected = _card_name(details, state)

    text = tr_safe(
        "places.names.nazvaniya_mesta", canonical_name=_h(details.canonical_name)
    )
    for index, item in enumerate(page, start=offset + 1):
        marks: list[str] = []
        if item.is_canonical:
            marks.append(tr("places.names.kanonicheskoe"))
        if item.id == selected.id:
            marks.append(tr("places.names.vybrano"))
        suffix = f" — {', '.join(marks)}" if marks else ""
        text += f"{index}. {_h(item.name)}{suffix}\n"
    keyboard: list[list[InlineKeyboardButton]] = []
    for index, item in enumerate(page, start=offset + 1):
        mark = "✓ " if item.id == selected.id else ""
        keyboard.append(
            [
                InlineKeyboardButton(
                    _button_name(f"{mark}{index}. ", item.name),
                    callback_data=f"pl_name:{item.id}",
                )
            ]
        )
    nav = pagination.nav_keyboard_for_offset(
        offset, total, "pl_names", page_size=NAMES_PAGE_SIZE
    )
    if nav:
        keyboard.append(nav)
    keyboard.append(
        [
            InlineKeyboardButton(
                tr("buttons.admin.dobavit_nazvanie"), callback_data="pl_addname"
            )
        ]
    )
    keyboard.append(
        [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="pl_back")]
    )
    return text, InlineKeyboardMarkup(keyboard)


def _pending_alias_text(state: dict) -> str | None:
    """
    Название из предупреждения о конфликте — только если оно валидно.

    Фаза `alias_warning` восстанавливается из БД после рестарта, а ключ
    `pending_alias` мог не сохраниться (старый снимок WIP, частичная запись).
    `find_name_conflicts` на пустой строке бросает `PlaceNameError`, поэтому
    проверка стоит до него: `None` — названия нет, предупреждать не о чем.
    """
    raw = state.get("pending_alias")
    if not isinstance(raw, str):
        return None
    try:
        display = clean_display_name(raw)
        normalize_place_name(display)
    except PlaceNameError:
        return None
    return display


def _drop_alias_warning_keys(state: dict) -> None:
    """Сбрасывает ключи предупреждения о конфликте названия."""
    for key in ("pending_alias", "alias_origin"):
        state.pop(key, None)


def _alias_warning_content(
    session: Session, details: PlaceDetails, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    pending = _pending_alias_text(state) or ""
    conflicts = find_name_conflicts(session, pending, exclude_place_id=details.place_id)
    other = conflicts[0] if conflicts else None
    if other is None:
        text = tr_safe(
            "places.alias_warning.nazvanie_bolshe_konfliktuet", pending=_h(pending)
        )
    else:
        text = tr_safe(
            "places.alias_warning.pohozhee_nazvanie_u_drugogo",
            pending=_h(pending),
            matched_name=_h(other.matched_name),
            canonical_name=_h(other.canonical_name),
        )
    if len(conflicts) > 1:
        text += tr("places.alias_warning.pohozhih_mest", count_conflicts=len(conflicts))
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    tr("buttons.places.da_dobavit"), callback_data="pl_alias_force"
                )
            ],
            [
                InlineKeyboardButton(
                    tr("buttons.places.net_otmena"), callback_data="pl_alias_cancel"
                )
            ],
        ]
    )
    return text, keyboard


async def _show(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state: dict,
    text: str,
    keyboard: InlineKeyboardMarkup,
    *,
    notice: str | None = None,
    cleanup_ids: list[int] | None = None,
    drop_input: bool = False,
) -> bool:
    """
    Сохраняет состояние, рисует экран и только потом чистит ввод.

    Порядок важен: неудачный ввод остаётся в чате до подтверждённого
    сохранения нового состояния; принятый — удаляется best-effort.
    """
    user_id = ctx.user(update).id
    body = f"{notice}\n\n{text}" if notice else text
    saved = save_place_session(user_id, state)
    user_data = ctx.data(context)
    if screen.screen_ref(user_data) is None:
        screen.hydrate_screen_ref(user_data, user_id)
    chat_id = ctx.chat(update).id
    await screen.render_screen(
        context, user_data, chat_id, body, keyboard, user_id=user_id
    )
    # Устраняем окно Stage 17 для этого сценария: ref сохраняется сразу после
    # отправки/правки, не откладываясь до следующего действия.
    screen.save_screen_ref(user_id, user_data, chat_id)
    if saved:
        if cleanup_ids:
            await screen.cleanup_messages(
                context.bot, chat_id, sorted(set(cleanup_ids))
            )
        if drop_input:
            await screen.drop_user_input(update, context)
    return saved


async def _render_phase(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state: dict,
    *,
    notice: str | None = None,
    cleanup_ids: list[int] | None = None,
    drop_input: bool = False,
) -> bool:
    """Единая точка отрисовки текущей фазы (в т.ч. после рестарта)."""
    phase = str(state.get("phase") or "")
    if phase not in PHASES:
        state.clear()
        state.update(_new_hub())
        phase = "hub"
    telegram_user_id = ctx.user(update).id

    session = SessionLocal()
    try:
        if phase == "hub":
            text, keyboard = _hub_content()
        elif phase == "pick":
            text, keyboard = _pick_content(session, state)
        elif phase == "pick_search_input":
            text = tr("places.pick_search_input")
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            tr("buttons.places.k_spisku"), callback_data="pl_pick_back"
                        )
                    ]
                ]
            )
        elif phase == "pick_search_results":
            if not state.get("query"):
                state.clear()
                state.update(_new_pick())
                text, keyboard = _pick_content(session, state)
            else:
                text, keyboard = _pick_search_content(session, state)
        elif phase == "search_input":
            text = tr("places.search_input")
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            tr("buttons.nav.back"), callback_data="pl_back"
                        )
                    ]
                ]
            )
        elif phase == "search_results":
            if not state.get("query"):
                state.clear()
                state.update(_new_hub())
                text, keyboard = _hub_content()
            else:
                text, keyboard = _search_results_content(session, state)
        elif phase == "all_places":
            text, keyboard = _all_places_content(session, state)
        elif phase == "manage_list":
            text, keyboard = _manage_list_content(session, state)
        elif phase == "manage_search_input":
            text = tr("places.manage_search_input")
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            tr("buttons.places.k_spisku"), callback_data="plm_back"
                        )
                    ]
                ]
            )
        elif phase == "manage_search_results":
            if not state.get("query"):
                state["phase"] = "manage_list"
                text, keyboard = _manage_list_content(session, state)
            else:
                text, keyboard = _manage_search_content(session, state)
        elif phase == "manage_card":
            place_id = state.get("place_id")
            details = (
                get_place_details(session, int(place_id))
                if isinstance(place_id, int)
                else None
            )
            if details is None:
                notice = notice or tr(
                    "admin.render_phase.mesto_suschestvuet_bylo_udaleno"
                )
                text, keyboard = _manage_back_to_source(session, state)
            else:
                # Poster 2.6.2 §4: публичная карточка показывает ссылку
                # «создать анонс этой площадки». Ссылка одна на площадку и
                # не персональная; прав она не даёт.
                link = await _public_invite_link(context, session, details.place_id)
                text, keyboard = _manage_card_content(session, details, link=link)
        elif phase == "manage_admin_request":
            place_id = state.get("place_id")
            details = (
                get_place_details(session, int(place_id))
                if isinstance(place_id, int)
                else None
            )
            if details is None:
                notice = notice or tr(
                    "admin.render_phase.mesto_suschestvuet_bylo_udaleno"
                )
                text, keyboard = _manage_back_to_source(session, state)
            else:
                text = _admin_request_text(details)
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                tr("buttons.bricks.k_kartochke"),
                                callback_data="plm_back",
                            )
                        ]
                    ]
                )
        elif phase == "create_input":
            text = tr("places.create_input")
            if state.get("candidate"):
                text += "\n\n" + tr(
                    "places.create_input.current", name=state["candidate"]
                )
            if state.get("manage_mode"):
                text += "\n\n" + tr("places.create_input.manage_hint")
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            tr("buttons.nav.back"),
                            callback_data=(
                                "plm_back" if state.get("manage_mode") else "pl_back"
                            ),
                        )
                    ]
                ]
            )
        elif phase == "create_check":
            if not state.get("candidate"):
                state.clear()
                state.update(_new_hub())
                text, keyboard = _hub_content()
            else:
                text, keyboard = _create_check_content(session, state)
        elif phase == "create_city_input":
            text = tr(
                "places.create_city_input",
                name=str(state.get("candidate") or ""),
            )
            current_city = state.get("city")
            if isinstance(current_city, str) and current_city:
                text += "\n\n" + tr(
                    "places.create_city_input.current", city=current_city
                )
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            tr("buttons.nav.back"),
                            callback_data="pl_create_back",
                        )
                    ]
                ]
            )
        elif phase in {"create_address_input", "create_url_input"}:
            if not state.get("candidate") or not state.get("city"):
                # Снимок состояния без обязательных полей (старый/битый WIP):
                # шаг не из чего продолжать — безопасно возвращаем точку входа.
                manage_mode = bool(state.get("manage_mode"))
                state.clear()
                notice = notice or tr(
                    "places.create_place_from_state.nazvanie_mesta_poteryano_nachni"
                )
                if manage_mode:
                    state.update(_new_manage())
                    text, keyboard = _manage_list_content(session, state)
                else:
                    state.update(_new_hub())
                    text, keyboard = _hub_content()
            else:
                text, keyboard = _create_optional_content(state)
        elif phase == "admin_request":
            place_id = state.get("place_id")
            details = (
                get_place_details(session, int(place_id))
                if isinstance(place_id, int)
                else None
            )
            if details is None:
                state.clear()
                state.update(_new_hub())
                notice = notice or tr(
                    "admin.render_phase.mesto_suschestvuet_bylo_udaleno"
                )
                text, keyboard = _hub_content()
            else:
                text = _admin_request_text(details)
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                tr("buttons.places.nazad_kartochke"),
                                callback_data="pl_back",
                            )
                        ]
                    ]
                )
        elif phase in {"existing_choice", "confirm", "names", "alias_input"}:
            place_id = state.get("place_id")
            details = (
                get_place_details(session, int(place_id))
                if isinstance(place_id, int)
                else None
            )
            if details is None:
                state.clear()
                state.update(_new_hub())
                notice = notice or tr(
                    "admin.render_phase.mesto_suschestvuet_bylo_udaleno"
                )
                text, keyboard = _hub_content()
            elif phase == "existing_choice":
                text, keyboard = _existing_choice_content(details, state)
            elif phase == "confirm":
                text = _card_text(details, state)
                confirm_rows = [
                    [
                        InlineKeyboardButton(
                            tr("buttons.admin.podtverdit"),
                            callback_data=f"pl_confirm:{details.place_id}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            tr("buttons.places.vybrat_alternativnoe_nazvanie"),
                            callback_data="pl_names:0",
                        )
                    ],
                ]
                if not can_manage_place(session, telegram_user_id, details.place_id):
                    confirm_rows.append(
                        [
                            InlineKeyboardButton(
                                tr("buttons.places.ya_admin_mesta"),
                                callback_data=(f"pl_admin_request:{details.place_id}"),
                            )
                        ]
                    )
                confirm_rows.append(
                    [
                        InlineKeyboardButton(
                            tr("buttons.places.vernutsya_spisku"),
                            callback_data="pl_back",
                        )
                    ]
                )
                keyboard = InlineKeyboardMarkup(confirm_rows)
            elif phase == "names":
                text, keyboard = _names_content(details, state)
            else:  # alias_input
                text = tr_safe(
                    "places.render_phase.novoe_nazvanie_vvedite",
                    canonical_name=_h(details.canonical_name),
                )
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                tr("buttons.nav.back"), callback_data="pl_back"
                            )
                        ]
                    ]
                )
        elif phase == "alias_warning":
            place_id = state.get("place_id")
            details = (
                get_place_details(session, int(place_id))
                if isinstance(place_id, int)
                else None
            )
            pending_alias = _pending_alias_text(state)
            if details is None:
                state.clear()
                state.update(_new_hub())
                notice = notice or tr(
                    "admin.render_phase.mesto_suschestvuet_bylo_udaleno"
                )
                text, keyboard = _hub_content()
            elif pending_alias is None:
                # U3b: после рестарта/старого снимка WIP название могло не
                # сохраниться. Предупреждать не о чем — возвращаемся на
                # ближайший живой родительский экран вместо исключения.
                _drop_alias_warning_keys(state)
                state["phase"] = "confirm"
                state.setdefault("return_phase", "all_places")
                state.setdefault("return_page", 0)
                notice = notice or (
                    tr("places.render_phase.nazvanie_dobavleniya_sohranilos")
                )
                text = _card_text(details, state)
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                tr("buttons.places.vybrat_alternativnoe_nazvanie"),
                                callback_data="pl_names:0",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                tr("buttons.places.vernutsya_spisku"),
                                callback_data="pl_back",
                            )
                        ],
                    ]
                )
            else:
                text, keyboard = _alias_warning_content(session, details, state)
        elif phase == "confirmed":
            place_id = state.get("place_id")
            details = (
                get_place_details(session, int(place_id))
                if isinstance(place_id, int)
                else None
            )
            if details is None:
                state.clear()
                state.update(_new_hub())
                notice = notice or tr(
                    "admin.render_phase.mesto_suschestvuet_bylo_udaleno"
                )
                text, keyboard = _hub_content()
            else:
                text = _confirmation_text(details, state)
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                tr("buttons.places.k_mestam"), callback_data="pl_hub"
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                tr("buttons.admin.glavnoe_menyu"),
                                callback_data="main_menu",
                            )
                        ],
                    ]
                )
        else:  # pragma: no cover — PHASES уже проверен
            state.clear()
            state.update(_new_hub())
            text, keyboard = _hub_content()
    finally:
        session.close()

    return await _show(
        update,
        context,
        state,
        text,
        keyboard,
        notice=notice,
        cleanup_ids=cleanup_ids,
        drop_input=drop_input,
    )


async def _stale(update: Update, text: str | None = None) -> None:
    """Ответ на устаревшую кнопку: текст читается в момент нажатия."""
    await ctx.query(update).answer(text or tr("errors.stale.places"), show_alert=True)


# --- Poster 2.0 S2: выбор площадки для немедленного старта анонса -------------

PICK_PAGE_SIZE = pagination.PAGE_SIZE


def _pick_content(session: Session, state: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Список зарегистрированных площадок; тап по названию сразу начинает анонс."""
    offset = _page_value(state, "pick_page")
    places, total = list_places(session, offset=offset, limit=PICK_PAGE_SIZE)
    # Poster 2.5 §14: страница приводится к новой последней после удаления.
    safe_offset = _clamp_offset(offset, total, PICK_PAGE_SIZE)
    if safe_offset != offset:
        offset = safe_offset
        places, total = list_places(session, offset=offset, limit=PICK_PAGE_SIZE)
    state["pick_page"] = offset

    if total == 0:
        text = f"{tr('places.pick.title')}\n\n{tr('places.pick.empty')}"
        keyboard = InlineKeyboardMarkup(
            [
                # Poster 2.5 §16: поиск и создание — ОДНОЙ строкой под списком.
                [
                    InlineKeyboardButton(
                        tr("buttons.places.nayti_ploschadku"),
                        callback_data="pl_pick_search",
                    ),
                    InlineKeyboardButton(
                        tr("buttons.places.novaya_ploschadka"),
                        callback_data="pl_pick_add",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        tr("buttons.main.create_template"),
                        callback_data="pick_template",
                    )
                ],
                [
                    InlineKeyboardButton(
                        tr("buttons.nav.back"), callback_data="main_menu"
                    )
                ],
            ]
        )
        return text, keyboard

    text = f"{tr('places.pick.title')}\n\n{tr('places.pick.intro')}\n\n"
    for number, item in enumerate(places, start=offset + 1):
        text += f"{number}. {_h(_place_title(item.canonical_name, item.city))}\n"

    rows: list[list[InlineKeyboardButton]] = []
    for item in places:
        rows.append(
            [
                InlineKeyboardButton(
                    _button_name(
                        f"{place_emoji(item.emoji)} ",
                        _place_title(item.canonical_name, item.city),
                    ),
                    callback_data=f"pl_pick:{item.place_id}",
                )
            ]
        )
    nav = pagination.nav_keyboard_for_offset(
        offset, total, "pl_pickp", page_size=PICK_PAGE_SIZE
    )
    if nav:
        rows.append(nav)
    # Poster 2.5 §16: под списком `🔎 Найти площадку` | `➕ Новая площадка`
    # одной строкой, затем личный шаблон и последняя строка «◀️ Назад».
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.nayti_ploschadku"), callback_data="pl_pick_search"
            ),
            InlineKeyboardButton(
                tr("buttons.places.novaya_ploschadka"), callback_data="pl_pick_add"
            ),
        ]
    )
    # Poster 2.4.1 T3: единый вход в анонс — личный шаблон доступен отсюда же.
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.main.create_template"), callback_data="pick_template"
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="main_menu")]
    )
    return text, InlineKeyboardMarkup(rows)


def _pick_search_content(
    session: Session, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    """Результаты поиска площадки в режиме pick."""
    query = str(state.get("query") or "")
    results = search_places(session, query)
    total = len(results)
    offset = _clamp_offset(_page_value(state, "page"), total, SEARCH_PAGE_SIZE)
    state["page"] = offset
    page_results = results[offset : offset + SEARCH_PAGE_SIZE]
    if not results:
        text = tr("places.pick_search.empty", query=query)
        keyboard = InlineKeyboardMarkup(
            [
                # Poster 2.5 §16: поиск и создание — одной строкой и здесь.
                [
                    InlineKeyboardButton(
                        tr("buttons.places.nayti_ploschadku"),
                        callback_data="pl_pick_search",
                    ),
                    InlineKeyboardButton(
                        tr("buttons.places.novaya_ploschadka"),
                        callback_data="pl_pick_add",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        tr("buttons.main.create_template"),
                        callback_data="pick_template",
                    )
                ],
                [
                    InlineKeyboardButton(
                        tr("buttons.places.k_spisku"), callback_data="pl_pick_back"
                    )
                ],
            ]
        )
        return text, keyboard

    text = tr_safe("places.pick_search.ploschadki_zaprosu", query=_h(query))
    for number, result in enumerate(page_results, start=offset + 1):
        text += (
            f"{number}. {_h(_place_title(result.canonical_name, result.city))} — "
            f"{_result_label(result)}\n"
        )

    rows: list[list[InlineKeyboardButton]] = []
    for result in page_results:
        rows.append(
            [
                InlineKeyboardButton(
                    _button_name(
                        f"{place_emoji(result.emoji)} ",
                        _place_title(result.canonical_name, result.city),
                    ),
                    callback_data=f"pl_pick:{result.place_id}",
                )
            ]
        )
    nav = pagination.nav_keyboard_for_offset(
        offset, total, "pl_picksp", page_size=SEARCH_PAGE_SIZE
    )
    if nav:
        rows.append(nav)
    # Poster 2.5 §16: под результатами — те же строки, что в списке:
    # `🔎 Найти площадку` | `➕ Новая площадка`, личный шаблон, «◀️ К списку».
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.nayti_ploschadku"), callback_data="pl_pick_search"
            ),
            InlineKeyboardButton(
                tr("buttons.places.novaya_ploschadka"), callback_data="pl_pick_add"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.main.create_template"), callback_data="pick_template"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.k_spisku"), callback_data="pl_pick_back"
            )
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def _new_pick() -> dict:
    return {"phase": "pick", "pick_page": 0}


def _pick_return_context(state: dict) -> dict:
    """
    Контекст экрана пикера площадок для возврата (Poster 2.5 §15–16).

    Запоминаем, откуда именно начали действие: полный список с его страницей
    или результаты поиска с запросом и страницей. Возврат восстанавливает
    ровно этот экран, а не первую страницу общего списка.
    """
    phase = state.get("phase")
    if phase == "pick_search_results":
        query = state.get("query")
        if isinstance(query, str) and query:
            return {
                "return_phase": "pick_search_results",
                "return_query": query,
                "return_page": _page_value(state),
                "return_pick_page": _page_value(state, "pick_page"),
            }
    if phase in {"pick", "pick_search_input", "pick_search_results"}:
        return {
            "return_phase": "pick",
            "return_page": 0,
            "return_pick_page": _page_value(state, "pick_page"),
        }
    return {}


# --- Poster 2.1 R2: справочник «Управление → Площадки» ----------------------


MANAGE_LIST_PHASES = frozenset(
    {
        "manage_list",
        "manage_search_input",
        "manage_search_results",
        "manage_card",
    }
)

# Фазы, которые существуют только в справочнике «Управление → Площадки».
# Нужны, чтобы обычный раздел «Места» не открывался по сохранённой сессии
# справочника и чтобы «назад» справочника не отвечал «Кнопка устарела».
MANAGE_ONLY_PHASES = MANAGE_LIST_PHASES | {"manage_admin_request"}


def _new_manage() -> dict:
    """Состояние справочника площадок (отдельно от выбора для анонса)."""
    return {"phase": "manage_list", "page": 0}


def _drop_manage_mode(state: dict) -> None:
    """
    Сбрасывает режим справочника при выходе в обычный сценарий «Места».

    Иначе `manage_mode` из «Управление → Площадки → Добавить место» протекал
    в общие экраны: «◀️ Назад» отправляла `plm_back` вместо `pl_back` и
    уводила в справочник.
    """
    state.pop("manage_mode", None)


def _manage_list_content(
    session: Session, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    """Список площадок справочника: пагинация как в «Все места»."""
    offset = _page_value(state)
    places, total = list_places(session, offset=max(offset, 0), limit=PLACES_PAGE_SIZE)
    # Poster 2.5 §14: исчезнувшая последняя страница заменяется новой
    # последней (тот же инвариант, что в «Все места»).
    safe_offset = _clamp_offset(offset, total, PLACES_PAGE_SIZE)
    if safe_offset != offset:
        offset = safe_offset
        places, total = list_places(session, offset=offset, limit=PLACES_PAGE_SIZE)
    state["page"] = offset

    if total == 0:
        text = tr("places.manage.empty")
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        tr("buttons.places.add"), callback_data="plm_add"
                    )
                ],
                [InlineKeyboardButton(tr("buttons.nav.back"), callback_data="manage")],
            ]
        )
        return text, keyboard

    text = f"{tr('places.manage.title', total=total)}\n\n"
    for index, item in enumerate(places, start=offset + 1):
        text += f"{index}. {_h(_place_title(item.canonical_name, item.city))}\n"
    text += f"\n{tr('places.manage.hint')}"

    rows: list[list[InlineKeyboardButton]] = []
    for index, item in enumerate(places, start=offset + 1):
        rows.append(
            [
                InlineKeyboardButton(
                    _button_name(
                        f"{index}. {place_emoji(item.emoji)} ",
                        _place_title(item.canonical_name, item.city),
                    ),
                    callback_data=f"plm_open:{item.place_id}",
                )
            ]
        )
    nav = pagination.nav_keyboard_for_offset(
        offset, total, "plm_page", page_size=PLACES_PAGE_SIZE
    )
    if nav:
        rows.append(nav)
    rows.append(
        # ТЗ §1.1: «Найти место» и «Добавить место» — одной строкой.
        [
            InlineKeyboardButton(
                tr("buttons.places.search"), callback_data="plm_search"
            ),
            InlineKeyboardButton(tr("buttons.places.add"), callback_data="plm_add"),
        ]
    )
    rows.append([InlineKeyboardButton(tr("buttons.nav.back"), callback_data="manage")])
    return text, InlineKeyboardMarkup(rows)


def _manage_search_content(
    session: Session, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    """Результаты поиска в справочнике: только открытие карточки."""
    query = str(state.get("query") or "")
    results = search_places(session, query)
    total = len(results)
    offset = _clamp_offset(_page_value(state), total, SEARCH_PAGE_SIZE)
    state["page"] = offset
    page_results = results[offset : offset + SEARCH_PAGE_SIZE]

    if not results:
        text = tr("places.search.empty", query=query)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        tr("buttons.places.add"), callback_data="plm_add"
                    )
                ],
                [
                    InlineKeyboardButton(
                        tr("buttons.nav.retry_search"), callback_data="plm_search"
                    )
                ],
                [
                    InlineKeyboardButton(
                        tr("buttons.places.k_spisku"), callback_data="plm_back"
                    )
                ],
            ]
        )
        return text, keyboard

    text = f"{tr('places.search.title', query=query)}\n\n"
    for index, result in enumerate(page_results, start=offset + 1):
        text += (
            f"{index}. {_h(_place_title(result.canonical_name, result.city))} — "
            f"{_result_label(result)}\n"
        )

    rows: list[list[InlineKeyboardButton]] = []
    for index, result in enumerate(page_results, start=offset + 1):
        rows.append(
            [
                InlineKeyboardButton(
                    _button_name(
                        f"{index}. {place_emoji(result.emoji)} ",
                        _place_title(result.canonical_name, result.city),
                    ),
                    callback_data=f"plm_open:{result.place_id}",
                )
            ]
        )
    nav = pagination.nav_keyboard_for_offset(
        offset, total, "plm_spage", page_size=SEARCH_PAGE_SIZE
    )
    if nav:
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.nav.retry_search"), callback_data="plm_search"
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(tr("buttons.places.k_spisku"), callback_data="plm_back")]
    )
    return text, InlineKeyboardMarkup(rows)


async def _public_invite_link(
    context: ContextTypes.DEFAULT_TYPE, session: Session, place_id: int
) -> str | None:
    """
    Deep link конструктора для публичной карточки (Poster 2.6.2 §4).

    Ссылка общая с административной карточкой и не даёт прав. Если её
    ещё нет, бот выпускает её при первом просмотре; повторные просмотры
    используют тот же токен. При ошибке карточка доступна без блока ссылки.
    """
    from place_invite_store import ensure_public_invite
    from utils.deep_links import deep_link

    try:
        invite = ensure_public_invite(session, place_id)
        return await deep_link(context, invite.token)
    except Exception as exc:  # noqa: BLE001 — ссылка не должна ронять карточку
        logger.info("Ссылка для площадки %s не показана: %s", place_id, exc)
        return None


def _manage_card_content(
    session: Session, details: PlaceDetails, *, link: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Карточка просмотра справочника для не-управляющих.

    Poster 2.4.1 T2: управляющий местом (и суперадмин) попадает сразу в
    полную административную карточку (`handlers.admin`), поэтому здесь
    остаётся только просмотр чужого места и объяснение «🛡 Я админ места».
    """
    alternatives = [item for item in details.names if not item.is_canonical]
    # Poster 2.6.2 §5.1: эмодзи места хранится в БД и виден в публичной
    # карточке; `📍` из шапки убран — его место занимает символ площадки.
    lines = [f"{place_emoji(details.emoji)} {_h(details.canonical_name)}", ""]
    lines.append(
        tr(
            "places.manage_card.alternativnye_nazvaniya",
            count_alternatives=len(alternatives),
        )
    )
    # Poster 2.0 U1a: город виден в карточке; у старых мест его нет.
    lines.append(
        tr_safe(
            "wizard.place_card.gorod", city=_h(details.city) if details.city else "—"
        )
    )
    lines.append(
        tr_safe(
            "wizard.place_card.adres",
            address=(
                _h(details.address)
                if details.address
                else tr("wizard.place_card.ne_ukazan")
            ),
        )
    )
    lines.append(
        tr_safe(
            "wizard.place_card.ssylka",
            url=(
                _safe_link(details.url)
                if details.url
                else tr("wizard.preview_summary_lines.ne_ukazana")
            ),
        )
    )
    lines.append("")
    lines.append(tr("places.manage_card.eto_prosmotr_spravochnika"))

    rows: list[list[InlineKeyboardButton]] = []
    if link:
        lines.append("")
        lines.append(tr("places.public.invite_title"))
        lines.append(invite_url_text(link))
        copy = invite_copy_button(tr("buttons.places.public_invite"), link)
        if copy is not None:
            rows.append([copy])
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.ya_admin_mesta"),
                callback_data=f"plm_admin_request:{details.place_id}",
            )
        ]
    )
    # ТЗ §2.1: «К списку» и «В меню» — одной строкой, действия прежние.
    rows.append(
        [
            InlineKeyboardButton(
                tr("buttons.places.k_spisku"), callback_data="plm_back"
            ),
            InlineKeyboardButton(
                tr("buttons.admin.glavnoe_menyu"), callback_data="main_menu"
            ),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def open_place_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    «📝 Создать анонс»: список площадок первым экраном.

    Поиск и добавление — отдельные кнопки, а не замена списка. Состояние
    раздела сбрасывается: это вход в создание анонса, а не справочник.
    """
    from handlers.announcement_wizard import leave_announcement
    from handlers.catalogs import clear_catalog_session
    from handlers.report import leave_private_form

    query = getattr(update, "callback_query", None)
    if query is not None:
        await query.answer()
    user_id = ctx.user(update).id
    await leave_announcement(update, context)
    leave_private_form(update)
    clear_catalog_session(user_id)
    clear_admin_session(user_id)
    clear_brick_session(user_id)
    clear_template_session(user_id)
    state = _new_pick()
    save_place_session(user_id, state)
    await _render_phase(update, context, state, drop_input=True)


async def open_place_picker_with_page(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    page: object = 0,
    *,
    phase: object = "pick",
    query: object = None,
    search_page: object = 0,
) -> None:
    """
    Возврат в выбор площадки с сохранённой позицией списка (Poster 2.4.1 T3).

    Вызывается из пикера личных шаблонов по «◀️ Назад»: страница выбора
    площадок сохраняется «по возможности» — битое значение безопасно
    превращается в первую страницу. Состояние шаблонов вызывающий очищает
    сам, здесь остаётся только сессия мест.

    Poster 2.5 §15–16: если пикер был открыт в результатах поиска, возврат
    восстанавливает тот же запрос и ту же страницу результатов; иначе —
    список площадок на сохранённой странице.
    """
    query_obj = getattr(update, "callback_query", None)
    if query_obj is not None:
        await query_obj.answer()
    await screen.reanchor_screen(update, context)
    user_id = ctx.user(update).id
    clear_admin_session(user_id)
    clear_brick_session(user_id)
    state = _new_pick()
    state["pick_page"] = _pick_page_value(page)
    if phase == "pick_search_results" and isinstance(query, str) and query:
        state["phase"] = "pick_search_results"
        state["query"] = query
        state["page"] = _pick_page_value(search_page)
    save_place_session(user_id, state)
    await _render_phase(update, context, state, drop_input=True)


def _pick_page_value(value: object) -> int:
    """Смещение сохранённой страницы: битое/отрицательное значение безопасно = 0."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


async def handle_pick_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Пагинация списка площадок в режиме pick."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "pick":
        await query.answer(tr("errors.stale.pick"), show_alert=True)
        return
    offset = _parse_offset(query.data or "", "pl_pickp:")
    if offset is None:
        await query.answer(tr("errors.stale.pick"), show_alert=True)
        return
    await query.answer()
    state["pick_page"] = offset
    await _render_phase(update, context, state)


async def handle_pick_search(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Поиск площадки в режиме pick — отдельное действие."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {
        "pick",
        "pick_search_input",
        "pick_search_results",
    }:
        await query.answer(tr("errors.stale.pick"), show_alert=True)
        return
    await query.answer()
    state["phase"] = "pick_search_input"
    state["page"] = 0
    await _render_phase(update, context, state)


async def handle_pick_search_page(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Пагинация результатов поиска площадок в режиме pick."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "pick_search_results":
        await query.answer(tr("errors.stale.pick"), show_alert=True)
        return
    offset = _parse_offset(query.data or "", "pl_picksp:")
    if offset is None:
        await query.answer(tr("errors.stale.pick"), show_alert=True)
        return
    await query.answer()
    state["page"] = offset
    await _render_phase(update, context, state)


async def handle_pick_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Возврат из поиска площадок к полному списку."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {
        "pick_search_input",
        "pick_search_results",
    }:
        await query.answer(tr("errors.stale.pick"), show_alert=True)
        return
    await query.answer()
    # Poster 2.5 §15: страница полного списка не сбрасывается на первую —
    # поиск открывали именно с неё.
    pick_page = _page_value(state, "pick_page")
    state.clear()
    state.update(_new_pick())
    state["pick_page"] = pick_page
    await _render_phase(update, context, state)


def _parse_offset(data: str, prefix: str) -> int | None:
    if not data.startswith(prefix):
        return None
    try:
        return max(int(data[len(prefix) :]), 0)
    except (TypeError, ValueError):
        return None


async def handle_pick_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«➕ Новая площадка» в режиме pick: создание с автозапуском анонса."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {
        "pick",
        "pick_search_input",
        "pick_search_results",
    }:
        await query.answer(tr("errors.stale.pick"), show_alert=True)
        return
    await query.answer()
    # Poster 2.5 §16: сохраняем контекст исходного действия (список/поиск и
    # страницу), чтобы возврат из мастера создания вёл в тот же экран пикера.
    # `pick_mode` остаётся: после создания площадки анонс запускается сам.
    return_context = _pick_return_context(state)
    state.clear()
    state.update({"phase": "create_input", "pick_mode": True})
    state.update(return_context)
    await _render_phase(update, context, state, drop_input=True)


async def _auto_start_pick_announcement(
    update: Update, context: ContextTypes.DEFAULT_TYPE, place_id: int
) -> None:
    """
    Автозапуск анонса после создания площадки (Poster 2.0 S2).

    Создание идёт в обработчике справочника, а конструктор — отдельный
    ConversationHandler, поэтому состояние диалога выставляется явно.
    """
    from handlers.announcement_wizard import (
        remember_conversation_state,
        start_place_announcement_pick,
    )

    state = await start_place_announcement_pick(update, context, place_id)
    remember_conversation_state(update, context, state)


# --- Poster 2.1 R2: справочник «Управление → Площадки» ----------------------


async def open_places_manage(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    «Управление → Площадки»: справочник, а НЕ выбор места для анонса.

    Сохранённая фаза pick не восстанавливается: раздел всегда открывается
    списком, тап по площадке ведёт в карточку, а не в конструктор (дефект №26).
    """
    query = getattr(update, "callback_query", None)
    if query is not None:
        await query.answer()
    await screen.reanchor_screen(update, context)
    user_id = ctx.user(update).id
    clear_admin_session(user_id)
    clear_brick_session(user_id)
    clear_template_session(user_id)
    state = load_place_session(user_id, resume=True)
    if not isinstance(state, dict) or (
        state.get("phase") not in MANAGE_LIST_PHASES and not state.get("manage_mode")
    ):
        state = _new_manage()
    await _render_phase(update, context, state, drop_input=True)


async def open_manage_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    page: int = 0,
    query: str | None = None,
) -> None:
    """
    Возврат в список справочника «Управление → Площадки» на нужную страницу.

    Poster 2.4.1 T2: полная карточка места помнит, что её открыли из
    справочника, и «◀️ К списку мест» возвращает пользователя туда же, а не
    в список кабинета.

    Poster 2.5 §15: если карточку открыли из результатов поиска, возврат ведёт
    в те же результаты того же запроса и на ту же страницу.
    """
    user_id = ctx.user(update).id
    state = load_place_session(user_id)
    if not isinstance(state, dict):
        state = _new_manage()
    source = _manage_source_state(
        return_phase=("manage_search_results" if query else "manage_list"),
        return_query=query,
        page=page,
    )
    state.clear()
    state.update(source)
    await _render_phase(update, context, state)


async def handle_manage_page(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Пагинация списка площадок справочника."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "manage_list":
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    offset = _parse_offset(query.data or "", "plm_page:")
    if offset is None:
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    await query.answer()
    state["page"] = offset
    await _render_phase(update, context, state)


async def handle_manage_search(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Поиск в справочнике — отдельное действие, место не создаётся."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in MANAGE_LIST_PHASES:
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    await query.answer()
    state["phase"] = "manage_search_input"
    state["page"] = 0
    state.pop("query", None)
    await _render_phase(update, context, state)


async def handle_manage_search_page(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Пагинация результатов поиска справочника."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "manage_search_results":
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    offset = _parse_offset(query.data or "", "plm_spage:")
    if offset is None:
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    await query.answer()
    state["page"] = offset
    await _render_phase(update, context, state)


def _manage_return_context(state: dict) -> dict:
    """
    Контекст списка-источника справочника для возврата из карточки (2.5 §15).

    Карточка помнит, откуда её открыли: полный список (`manage_list`) или
    результаты поиска (`manage_search_results`), вместе со страницей и
    запросом. Без этого «◀️ К списку» сбрасывала поиск и страницу на первую.
    """
    phase = state.get("phase")
    if phase not in {"manage_list", "manage_search_results"}:
        return {}
    context: dict = {
        "return_phase": phase,
        "return_page": _page_value(state),
    }
    query = state.get("query")
    if phase == "manage_search_results" and isinstance(query, str) and query:
        context["return_query"] = query
    return context


def _manage_source_state(
    *, return_phase: object = "manage_list", return_query: object = None, page: int = 0
) -> dict:
    """
    Состояние экрана-источника справочника из сохранённого контекста (2.5 §15).

    Источник — либо полный список (`manage_list`), либо результаты поиска
    (`manage_search_results`) с прежним запросом; страница сохраняется в обоих
    случаях. Битые значения безопасно превращаются в первую страницу списка.
    """
    state = _new_manage()
    state["page"] = max(int(page), 0)
    if (
        return_phase == "manage_search_results"
        and isinstance(return_query, str)
        and return_query
    ):
        state["phase"] = "manage_search_results"
        state["query"] = return_query
    return state


def _manage_back_to_source(
    session: Session, state: dict
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Экран-источник справочника, когда сама карточка больше недоступна.

    Место удалено (или пропало из выдачи): вместо сброса на первую страницу
    возвращаемся в фактический источник — тот же список/поиск на той же
    странице (Poster 2.5 §15).
    """
    source = _manage_source_state(
        return_phase=state.get("return_phase"),
        return_query=state.get("return_query"),
        page=_page_value(state, "return_page"),
    )
    state.clear()
    state.update(source)
    if state["phase"] == "manage_search_results":
        return _manage_search_content(session, state)
    return _manage_list_content(session, state)


def _manage_visible_place_ids(session: Session, state: dict) -> set[int] | None:
    """
    Места, кнопки которых показаны в текущей фазе справочника.

    Для выдачи поиска список пересчитывается: устаревшая кнопка не откроет
    место, которого в актуальном результате уже нет. Для полного списка
    (`manage_list`) и карточки достаточно существования места.
    """
    if state.get("phase") != "manage_search_results":
        return None
    query = state.get("query")
    if not isinstance(query, str) or not query:
        return set()
    return {item.place_id for item in search_places(session, query)}


async def handle_manage_back(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    «Назад» справочника: карточка/поиск → список, список → «Управление».

    Фазы карточки, заявки на админа места и создания из справочника входят в
    allow-list: у каждого экрана раздела должна быть рабочая навигация, а не
    ответ «Кнопка устарела» и тупик (дефекты №26).

    Poster 2.5 A4: `create_city_input` из allow-list убран — на этом шаге
    мастера кнопка «◀️ Назад» отправляет `pl_create_back` (к предыдущему шагу
    мастера), а не `plm_back`, поэтому фаза здесь недостижима и лишь маскировала
    бы настоящие устаревшие нажатия. `create_input` остаётся: «➕ Добавить
    место» из справочника по-прежнему открывает ввод названия в режиме
    `manage_mode`.
    """
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    phase = state.get("phase") if state is not None else None
    allowed = MANAGE_ONLY_PHASES | {"create_input"}
    if (
        state is None
        or phase not in allowed
        or (phase == "create_input" and not state.get("manage_mode"))
    ):
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    if phase == "manage_list":
        # «Назад» из списка справочника — выход в «Управление»; open_manage
        # сам отвечает на callback, поэтому второй answer здесь не нужен.
        from handlers.main_menu import open_manage

        await open_manage(update, context)
        return
    await query.answer()
    if phase == "manage_admin_request":
        # «◀️ К карточке»: место то же, возвращаем карточку без сброса id.
        # Контекст списка-источника (return_*) остаётся в состоянии.
        state["phase"] = "manage_card"
        await _render_phase(update, context, state)
        return
    return_phase = state.get("return_phase")
    return_query = state.get("return_query")
    if return_phase in {"manage_list", "manage_search_results"}:
        # Poster 2.5 §15: возврат восстанавливает фактический источник —
        # тот же список/поиск на той же странице с тем же запросом.
        source = _manage_source_state(
            return_phase=return_phase,
            return_query=return_query,
            page=_page_value(state, "return_page"),
        )
        state.clear()
        state.update(source)
        await _render_phase(update, context, state)
        return
    state.clear()
    state.update(_new_manage())
    await _render_phase(update, context, state)


async def handle_manage_open(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Тап по площадке в справочнике: сразу ПОЛНАЯ карточка, не анонс.

    Poster 2.4.1 T2: двух карточек одной площадки больше нет. Управляющий
    местом (или суперадмин) попадает в административную карточку кабинета —
    тот же экран, что из «Кабинет → adm_place». Не-управляющему остаётся
    карточка просмотра справочника с объяснением «🛡 Я админ места».
    """
    query = ctx.query(update)
    user_id = ctx.user(update).id
    state = load_place_session(user_id)
    if state is None or state.get("phase") not in {
        "manage_list",
        "manage_search_results",
    }:
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    data = query.data or ""
    try:
        place_id = int(data[len("plm_open:") :])
    except (TypeError, ValueError):
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    session = SessionLocal()
    try:
        visible = _manage_visible_place_ids(session, state)
        details = get_place_details(session, place_id)
        manages = can_manage_place(session, user_id, place_id)
    finally:
        session.close()
    if visible is not None and place_id not in visible:
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    if details is None:
        await query.answer()
        state.clear()
        state.update(_new_manage())
        await _render_phase(
            update, context, state, notice=tr("alerts.admin.mesto_suschestvuet_udaleno")
        )
        return
    # Poster 2.5 §15: карточка помнит список-источник (фаза, страница, запрос),
    # чтобы «◀️ Назад» вернула туда же, а не на первую страницу без поиска.
    return_context = _manage_return_context(state)
    if manages:
        # Переход сам отвечает на callback: повторный `answer` на тот же
        # callback Telegram отклоняет.
        from handlers.admin import open_place_admin_card_from_manage

        await open_place_admin_card_from_manage(
            update,
            context,
            place_id,
            manage_page=_page_value(state),
            manage_phase=return_context.get("return_phase", "manage_list"),
            manage_query=return_context.get("return_query"),
        )
        return
    await query.answer()
    state["phase"] = "manage_card"
    state["place_id"] = place_id
    state.update(return_context)
    await _render_phase(update, context, state)


async def handle_manage_admin_request(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """«🛡 Я админ места»: только объяснение, роль не меняется."""
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "manage_card":
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    data = query.data or ""
    try:
        place_id = int(data[len("plm_admin_request:") :])
    except (TypeError, ValueError):
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    if state.get("place_id") != place_id:
        await query.answer(tr("errors.stale.manage"), show_alert=True)
        return
    user_id = ctx.user(update).id
    session = SessionLocal()
    try:
        details = get_place_details(session, place_id)
        manages = can_manage_place(session, user_id, place_id)
    finally:
        session.close()
    if details is None:
        await query.answer(
            tr("alerts.admin.mesto_suschestvuet_udaleno"), show_alert=True
        )
        return
    if manages:
        await query.answer(tr("alerts.places.u_est_prava_upravlenie"))
        await _render_phase(update, context, state)
        return
    await query.answer()
    state["phase"] = "manage_admin_request"
    await _render_phase(update, context, state)


async def handle_manage_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«➕ Добавить место» из справочника: создание без автозапуска анонса."""
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in (
        MANAGE_LIST_PHASES | {"manage_search_input"}
    ):
        await _stale(update, tr("errors.stale.manage"))
        return
    await ctx.query(update).answer()
    state.clear()
    state.update({"phase": "create_input", "manage_mode": True})
    await _render_phase(update, context, state)


async def open_places(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Вход в раздел: кнопка меню, /places или восстановление после рестарта."""
    query = getattr(update, "callback_query", None)
    if query is not None:
        await query.answer()
    await screen.reanchor_screen(update, context)
    # «Места» и кабинет/кирпичики — взаимоисключающие ветки: старый
    # административный ввод или конструктор не должен перехватывать текст.
    clear_admin_session(ctx.user(update).id)
    clear_brick_session(ctx.user(update).id)
    clear_template_session(ctx.user(update).id)
    state = load_place_session(ctx.user(update).id, resume=True)
    if not isinstance(state, dict) or state.get("phase") not in PHASES:
        state = _new_hub()
    elif state.get("phase") in MANAGE_ONLY_PHASES:
        # Сохранённая фаза справочника не возобновляется в обычном разделе.
        state = _new_hub()
    else:
        # Обычный раздел «Места» — не справочник: режим управления сбрасывается,
        # иначе кнопка «◀️ Назад» уводила бы в `plm_back`/справочник.
        _drop_manage_mode(state)
    await _render_phase(update, context, state, drop_input=True)


async def handle_hub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {"hub", "confirmed"}:
        await _stale(update)
        return
    await ctx.query(update).answer()
    await _render_phase(update, context, _new_hub())


async def handle_search_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {
        "hub",
        "search_input",
        "search_results",
        "all_places",
    }:
        await _stale(update)
        return
    await ctx.query(update).answer()
    state["phase"] = "search_input"
    state["page"] = 0
    await _render_phase(update, context, state)


async def handle_all_places(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {
        "hub",
        "all_places",
        "search_results",
    }:
        await _stale(update)
        return
    await ctx.query(update).answer()
    state["phase"] = "all_places"
    state["page"] = 0
    await _render_phase(update, context, state)


async def handle_add_place(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {
        "hub",
        "all_places",
        "search_results",
    }:
        await _stale(update)
        return
    await ctx.query(update).answer()
    state.clear()
    state.update({"phase": "create_input"})
    await _render_phase(update, context, state)


async def handle_places_page(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "all_places":
        await _stale(update)
        return
    data = query.data or ""
    try:
        offset = int(data[len("pl_page:") :])
    except (TypeError, ValueError):
        await _stale(update)
        return
    await query.answer()
    state["page"] = max(offset, 0)
    await _render_phase(update, context, state)


async def handle_search_page(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "search_results":
        await _stale(update)
        return
    data = query.data or ""
    try:
        offset = int(data[len("pl_spage:") :])
    except (TypeError, ValueError):
        await _stale(update)
        return
    await query.answer()
    state["page"] = max(offset, 0)
    await _render_phase(update, context, state)


def _visible_place_ids(session: Session, state: dict) -> set[int] | None:
    """
    Места, кнопки которых показаны в текущей фазе поиска/проверки.

    `None` — фаза не привязана к подмножеству (например, «Все места»):
    там достаточно существования места. Для поиска и проверки дублей
    список пересчитывается, поэтому кнопка от предыдущего запроса не
    откроет место, которого в актуальной выдаче уже нет.
    """
    phase = state.get("phase")
    if phase == "search_results":
        query = state.get("query")
        if not isinstance(query, str) or not query:
            return set()
        return {item.place_id for item in search_places(session, query)}
    if phase == "create_check":
        candidate = state.get("candidate")
        if not isinstance(candidate, str) or not candidate:
            return set()
        return {
            item.place_id
            for item in search_places(session, candidate)[:PLACES_PAGE_SIZE]
        }
    return None


async def handle_open_place(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {
        "all_places",
        "search_results",
        "create_check",
    }:
        await _stale(update)
        return
    data = query.data or ""
    try:
        place_id = int(data[len("pl_open:") :])
    except (TypeError, ValueError):
        await _stale(update)
        return
    session = SessionLocal()
    try:
        visible = _visible_place_ids(session, state)
        details = get_place_details(session, place_id)
    finally:
        session.close()
    if visible is not None and place_id not in visible:
        await _stale(update)
        return
    await query.answer()
    if details is None:
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.render_phase.mesto_suschestvuet_bylo_udaleno"),
        )
        return
    state["place_id"] = place_id
    state["display_name_id"] = details.canonical_name_id
    state["page"] = _page_value(state)
    if state.get("phase") == "create_check":
        state["phase"] = "existing_choice"
    else:
        state["return_phase"] = state.get("phase")
        state["return_page"] = state.get("page")
        state["phase"] = "confirm"
    await _render_phase(update, context, state)


async def handle_place_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None:
        await _stale(update)
        return
    data = query.data or ""
    try:
        place_id = int(data[len("pl_confirm:") :])
    except (TypeError, ValueError):
        await _stale(update)
        return
    phase = state.get("phase")
    if phase == "confirmed" and state.get("place_id") == place_id:
        await query.answer(tr("alerts.places.uzhe_podtverzhdeno"))
        await _render_phase(update, context, state)
        return
    if phase != "confirm" or state.get("place_id") != place_id:
        await _stale(update)
        return
    session = SessionLocal()
    try:
        details = get_place_details(session, place_id)
    finally:
        session.close()
    await query.answer()
    if details is None:
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.render_phase.mesto_suschestvuet_bylo_udaleno"),
        )
        return
    display_name_id = details.canonical_name_id
    target = state.get("display_name_id")
    if isinstance(target, int) and any(item.id == target for item in details.names):
        display_name_id = target
    state.clear()
    state.update(
        {
            "phase": "confirmed",
            "place_id": place_id,
            "display_name_id": display_name_id,
        }
    )
    await _render_phase(update, context, state)


async def handle_names(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {"confirm", "names"}:
        await _stale(update)
        return
    data = query.data or ""
    try:
        offset = int(data[len("pl_names:") :])
    except (TypeError, ValueError):
        await _stale(update)
        return
    await query.answer()
    state["phase"] = "names"
    state["names_page"] = max(offset, 0)
    await _render_phase(update, context, state)


async def handle_name_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "names":
        await _stale(update)
        return
    data = query.data or ""
    try:
        name_id = int(data[len("pl_name:") :])
    except (TypeError, ValueError):
        await _stale(update)
        return
    place_id = state.get("place_id")
    session = SessionLocal()
    try:
        details = (
            get_place_details(session, int(place_id))
            if isinstance(place_id, int)
            else None
        )
        item = (
            get_place_name(session, int(place_id), name_id)
            if isinstance(place_id, int)
            else None
        )
    finally:
        session.close()
    if details is None or item is None:
        await _stale(update)
        return
    await query.answer()
    state["display_name_id"] = name_id
    state["phase"] = "confirm"
    await _render_phase(update, context, state)


async def handle_add_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") not in {"confirm", "names"}:
        await _stale(update)
        return
    await ctx.query(update).answer()
    state["alias_return_phase"] = state.get("phase")
    state["phase"] = "alias_input"
    await _render_phase(update, context, state)


async def handle_admin_request(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Кнопка «Я админ места»: только объяснение, без заявки и без выдачи прав.

    Callback может быть подделан, поэтому место и текущая фаза проверяются,
    а роль никогда не меняется этим обработчиком.
    """
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "confirm":
        await _stale(update)
        return
    data = query.data or ""
    try:
        place_id = int(data[len("pl_admin_request:") :])
    except (TypeError, ValueError):
        await _stale(update)
        return
    if state.get("place_id") != place_id:
        await _stale(update)
        return

    session = SessionLocal()
    try:
        details = get_place_details(session, place_id)
        manages = can_manage_place(session, ctx.user(update).id, place_id)
    finally:
        session.close()
    if details is None:
        await query.answer()
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.render_phase.mesto_suschestvuet_bylo_udaleno"),
        )
        return
    if manages:
        await query.answer(tr("alerts.places.u_est_prava_upravlenie"))
        await _render_phase(update, context, state)
        return
    await query.answer()
    state["phase"] = "admin_request"
    await _render_phase(update, context, state)


async def handle_create_edit(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "create_check":
        await _stale(update)
        return
    await ctx.query(update).answer()
    state["phase"] = "create_input"
    await _render_phase(update, context, state)


# Poster 2.5: шаги мастера создания площадки. «Назад» ведёт к предыдущему
# шагу того же мастера, а не сразу на точку входа (название и город уже
# сохранены в состоянии и не теряются).
CREATE_WIZARD_BACK_PHASES = {
    "create_city_input": "create_check",
    "create_address_input": "create_city_input",
    "create_url_input": "create_address_input",
}


async def handle_create_back(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """«◀️ Назад» внутри мастера создания: к предыдущему шагу мастера."""
    state = load_place_session(ctx.user(update).id)
    phase = state.get("phase") if state is not None else None
    target = CREATE_WIZARD_BACK_PHASES.get(str(phase))
    if state is None or target is None:
        await _stale(update)
        return
    await ctx.query(update).answer()
    state["phase"] = target
    await _render_phase(update, context, state)


async def handle_create_skip(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    «⏭ Пропустить» на необязательном шаге мастера (Poster 2.5).

    Пропуск не стирает ранее введённое значение: адрес/ссылка просто
    остаются такими, какими были (при первом пропуске — NULL). На последнем
    шаге пропуск сразу сохраняет площадку — без экрана подтверждения.
    """
    state = load_place_session(ctx.user(update).id)
    phase = state.get("phase") if state is not None else None
    if state is None or phase not in {"create_address_input", "create_url_input"}:
        await _stale(update)
        return
    if phase == "create_address_input":
        await ctx.query(update).answer()
        # Пропуск после неудачного ввода адреса: прежнее ошибочное сообщение
        # больше не нужно — убираем его вместе с переходом дальше.
        cleanup = _failed_take(state)
        state["phase"] = "create_url_input"
        await _render_phase(update, context, state, cleanup_ids=cleanup)
        return

    city = state.get("city")
    if not isinstance(city, str) or not city:
        await ctx.query(update).answer()
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("places.create_place_from_state.nazvanie_mesta_poteryano_nachni"),
        )
        return
    await ctx.query(update).answer()
    cleanup = _failed_take(state)
    address = state.get("address")
    url = state.get("url")
    await _create_place_from_state(
        update,
        context,
        state,
        city=city,
        address=address if isinstance(address, str) and address else None,
        url=url if isinstance(url, str) and url else None,
        cleanup_ids=cleanup,
    )


async def _create_place_from_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state: dict,
    *,
    city: str,
    address: str | None = None,
    url: str | None = None,
    cleanup_ids: list[int] | None = None,
) -> None:
    """
    Создаёт место с городом, адресом и ссылкой (U1a, Poster 2.5).

    Город спрашивается ПОСЛЕ проверки дублей и ДО создания строки: место без
    города больше не появляется (инвариант владельца). Адрес и ссылка —
    необязательные поля: при пропуске передаётся None, и в базе остаётся
    NULL (никаких заглушек). Ошибка БД оставляет пользователя на текущем
    шаге мастера: экран не должен ломаться.
    """
    candidate = state.get("candidate")
    if not isinstance(candidate, str) or not candidate:
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("places.create_place_from_state.nazvanie_mesta_poteryano_nachni"),
        )
        return
    pick_mode = bool(state.get("pick_mode"))
    manage_mode = bool(state.get("manage_mode"))

    session = SessionLocal()
    try:
        user = _ensure_user(session, update)
        place = create_place(
            session,
            candidate,
            city=city,
            created_by_user_id=user.id,
            address=address,
            url=url,
        )
        place_id = int(place.id)
        canonical = session.scalar(
            select(PlaceName).where(
                PlaceName.place_id == place_id,
                PlaceName.is_canonical == 1,
            )
        )
        if canonical is None:  # pragma: no cover — контракт create_place
            raise RuntimeError("У нового места нет канонического названия")
        canonical_id = int(canonical.id)
    except PlaceNameError as exc:
        # Город не принят: остаёмся в фазе ввода, данные не теряются.
        await _render_phase(
            update,
            context,
            state,
            notice=tr("places.create_place_from_state.ne_udalos_sozdat_mesto", exc=exc),
        )
        return
    except Exception as e:  # noqa: BLE001 — экран должен остаться рабочим
        logger.error("Не удалось создать место: %s", e)
        await _render_phase(
            update,
            context,
            state,
            notice=tr("places.create_place_from_state.ne_udalos_sozdat_mesto_2"),
        )
        return
    finally:
        session.close()

    state.clear()
    state.update(
        {
            "phase": "confirm",
            "place_id": place_id,
            "display_name_id": canonical_id,
            "return_phase": "all_places",
            "return_page": 0,
        }
    )
    if pick_mode:
        # Poster 2.0 S2: создание площадки из «📝 Создать анонс» сразу
        # открывает анонс по её стандартному шаблону. Вопрос о городе уже
        # задан здесь; анонс не спрашивает его повторно.
        await _auto_start_pick_announcement(update, context, place_id)
        return
    if manage_mode:
        # Poster 2.1 R2: создание из справочника открывает КАРТОЧКУ места.
        # Стандартный шаблон уже создан в `create_place`; анонс не стартует.
        state.clear()
        state.update(_new_manage())
        state["phase"] = "manage_card"
        state["place_id"] = place_id
        await _render_phase(
            update,
            context,
            state,
            notice=(
                tr("places.create_place_from_state.mesto_dobavleno_vmeste_standart")
            ),
            cleanup_ids=cleanup_ids,
        )
        return
    await _render_phase(
        update,
        context,
        state,
        notice=tr("places.create_place_from_state.mesto_dobavleno_ono_srazu"),
        cleanup_ids=cleanup_ids,
    )


async def handle_create_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    «✅ Это новое место»: переход к вопросу о городе (Poster 2.0 U1a).

    Место создаётся не сразу: сначала пользователь отвечает на простой
    текстовый вопрос о городе. Дубль-проверка и подтверждение названия при
    этом уже пройдены — назад в «create_check» кнопка не возвращает.
    """
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "create_check":
        await _stale(update)
        return
    candidate = state.get("candidate")
    if not isinstance(candidate, str) or not candidate:
        await _stale(update)
        return
    await query.answer()
    cleanup = _failed_take(state)
    state["phase"] = "create_city_input"
    await _render_phase(
        update,
        context,
        state,
        cleanup_ids=cleanup,
        drop_input=True,
    )


async def handle_save_candidate(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "existing_choice":
        await _stale(update)
        return
    place_id = state.get("place_id")
    candidate = state.get("candidate")
    if not isinstance(place_id, int) or not isinstance(candidate, str) or not candidate:
        await _stale(update)
        return
    await query.answer()
    session = SessionLocal()
    try:
        user = _ensure_user(session, update)
        outcome = add_alternative_name(
            session,
            place_id,
            candidate,
            created_by_user_id=user.id,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось сохранить вариант названия: %s", e)
        await _render_phase(
            update,
            context,
            state,
            notice=tr("places.handle_save_candidate.ne_udalos_sohranit_nazvanie"),
        )
        return
    finally:
        session.close()

    if outcome.status == "place_missing":
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.render_phase.mesto_suschestvuet_bylo_udaleno"),
        )
        return
    if outcome.status == "conflict":
        state["phase"] = "alias_warning"
        state["pending_alias"] = outcome.display_name
        state["alias_origin"] = "candidate"
        await _render_phase(update, context, state)
        return
    state["display_name_id"] = outcome.name_id
    state["phase"] = "confirm"
    state.setdefault("return_phase", "all_places")
    state.setdefault("return_page", 0)
    state.pop("candidate", None)
    state.pop("alias_origin", None)
    state.pop("pending_alias", None)
    notice = (
        tr("places.handle_save_candidate.vvedennoe_nazvanie_sohraneno")
        if outcome.status == "created"
        else tr("places.handle_save_candidate.takoe_nazvanie_est_u")
    )
    await _render_phase(update, context, state, notice=notice)


async def handle_skip_candidate(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "existing_choice":
        await _stale(update)
        return
    await ctx.query(update).answer()
    state["display_name_id"] = None
    state["phase"] = "confirm"
    state.setdefault("return_phase", "all_places")
    state.setdefault("return_page", 0)
    state.pop("candidate", None)
    await _render_phase(update, context, state)


async def handle_alias_force(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = ctx.query(update)
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "alias_warning":
        await _stale(update)
        return
    place_id = state.get("place_id")
    pending = state.get("pending_alias")
    if not isinstance(place_id, int) or not isinstance(pending, str) or not pending:
        await _stale(update)
        return
    await query.answer()
    session = SessionLocal()
    try:
        user = _ensure_user(session, update)
        outcome = add_alternative_name(
            session,
            place_id,
            pending,
            created_by_user_id=user.id,
            force=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось добавить название после предупреждения: %s", e)
        await _render_phase(
            update,
            context,
            state,
            notice=tr("places.handle_alias_force.ne_udalos_dobavit_nazvanie"),
        )
        return
    finally:
        session.close()

    if outcome.status == "place_missing":
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.render_phase.mesto_suschestvuet_bylo_udaleno"),
        )
        return
    state["display_name_id"] = outcome.name_id
    state["phase"] = "confirm"
    for key in ("pending_alias", "alias_origin", "candidate"):
        state.pop(key, None)
    notice = (
        tr("places.handle_alias_force.alternativnoe_nazvanie_dobavleno")
        if outcome.status == "created"
        else tr("places.handle_save_candidate.takoe_nazvanie_est_u")
    )
    await _render_phase(update, context, state, notice=notice)


async def handle_alias_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None or state.get("phase") != "alias_warning":
        await _stale(update)
        return
    await ctx.query(update).answer()
    origin = state.get("alias_origin")
    state.pop("pending_alias", None)
    state.pop("alias_origin", None)
    state["phase"] = "existing_choice" if origin == "candidate" else "names"
    await _render_phase(update, context, state)


async def handle_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = load_place_session(ctx.user(update).id)
    if state is None:
        await _stale(update)
        return
    await ctx.query(update).answer()
    phase = state.get("phase")
    if phase == "search_results":
        state["phase"] = "search_input"
    elif phase == "manage_search_results":
        state["phase"] = "manage_search_input"
    elif phase == "manage_search_input":
        state["phase"] = "manage_list"
        state.pop("query", None)
    elif phase == "manage_admin_request":
        state["phase"] = "manage_card"
    elif phase in {"search_input", "all_places"}:
        state.clear()
        state.update(_new_hub())
    elif phase in {
        "create_input",
        "create_check",
        "create_city_input",
        "create_address_input",
        "create_url_input",
    }:
        if state.get("manage_mode"):
            state.clear()
            state.update(_new_manage())
        elif state.get("pick_mode"):
            # Poster 2.5 §16: выход из создания площадки возвращает в тот же
            # экран пикера (список/поиск и страница), а не в меню.
            return_phase = state.get("return_phase")
            return_query = state.get("return_query")
            return_page = _page_value(state, "return_page")
            return_pick_page = _page_value(state, "return_pick_page")
            state.clear()
            state.update(_new_pick())
            state["pick_page"] = return_pick_page
            if (
                return_phase == "pick_search_results"
                and isinstance(return_query, str)
                and return_query
            ):
                state["phase"] = "pick_search_results"
                state["query"] = return_query
                state["page"] = return_page
        else:
            state.clear()
            state.update(_new_hub())
    elif phase == "existing_choice":
        state["phase"] = "create_check"
    elif phase == "confirm":
        return_phase = state.get("return_phase")
        if return_phase == "search_results":
            state["phase"] = "search_results"
            state["page"] = _page_value(state, "return_page")
        elif return_phase == "all_places":
            state["phase"] = "all_places"
            state["page"] = _page_value(state, "return_page")
        else:
            state.clear()
            state.update(_new_hub())
    elif phase == "names":
        state["phase"] = "confirm"
    elif phase == "admin_request":
        state["phase"] = "confirm"
    elif phase == "alias_input":
        state["phase"] = (
            "names" if state.get("alias_return_phase") == "names" else "confirm"
        )
    elif phase == "alias_warning":
        origin = state.get("alias_origin")
        state.pop("pending_alias", None)
        state.pop("alias_origin", None)
        state["phase"] = "existing_choice" if origin == "candidate" else "names"
    elif phase == "confirmed":
        state.clear()
        state.update(_new_hub())
    else:
        state.clear()
        state.update(_new_hub())
    await _render_phase(update, context, state)


class PlaceTextHandler(MessageHandler):
    """
    Текстовый обработчик, который существует для PTB только при активной
    фазе ввода «Мест».

    Обычный MessageHandler(TEXT) в одной группе с главным меню перехватывал
    бы ЛЮБОЙ текст вне диалога поста (PTB останавливается на первом
    подходящем обработчике группы), и подсказка «Воспользуйтесь кнопками
    меню» перестала бы появляться. Поэтому check_update дополнительно
    проверяет сохранённую фазу сценария.
    """

    def check_update(self, update):
        matched = super().check_update(update)
        if not matched:
            return None
        user = getattr(update, "effective_user", None)
        if user is None:
            return None
        state = load_place_session(user.id)
        if not isinstance(state, dict):
            return None
        if state.get("phase") not in TEXT_INPUT_PHASES:
            return None
        return matched


async def handle_place_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Текст, принятый ТОЛЬКО в явной фазе ввода раздела «Места».

    Регистрация после ConversationHandler мастера гарантирует: активный шаг
    поста получает свои сообщения раньше и этот обработчик не вызывается.
    """
    state = load_place_session(ctx.user(update).id)
    if state is None:
        return
    phase = state.get("phase")
    if phase not in TEXT_INPUT_PHASES:
        return

    # Экран находится выше нового сообщения — переносим его вниз, чтобы
    # результат/ошибка были видны рядом с вводом (Stage 16).
    await screen.reanchor_screen(update, context)
    raw = ctx.message(update).text or ""

    if phase == "search_input":
        try:
            display_query = clean_display_name(raw)
            session = SessionLocal()
            try:
                search_places(session, display_query)
            finally:
                session.close()
        except PlaceNameError as exc:
            _failed_add(state, update)
            await _render_phase(update, context, state, notice=str(exc))
            return
        state["query"] = display_query
        state["phase"] = "search_results"
        state["page"] = 0
        cleanup = _failed_take(state)
        await _render_phase(
            update,
            context,
            state,
            cleanup_ids=cleanup,
            drop_input=True,
        )
        return

    if phase == "manage_search_input":
        try:
            display_query = clean_display_name(raw)
            session = SessionLocal()
            try:
                search_places(session, display_query)
            finally:
                session.close()
        except PlaceNameError as exc:
            _failed_add(state, update)
            await _render_phase(update, context, state, notice=str(exc))
            return
        state["query"] = display_query
        state["phase"] = "manage_search_results"
        state["page"] = 0
        cleanup = _failed_take(state)
        await _render_phase(
            update,
            context,
            state,
            cleanup_ids=cleanup,
            drop_input=True,
        )
        return

    if phase == "pick_search_input":
        try:
            display_query = clean_display_name(raw)
            session = SessionLocal()
            try:
                search_places(session, display_query)
            finally:
                session.close()
        except PlaceNameError as exc:
            _failed_add(state, update)
            await _render_phase(update, context, state, notice=str(exc))
            return
        state["query"] = display_query
        state["phase"] = "pick_search_results"
        state["page"] = 0
        cleanup = _failed_take(state)
        await _render_phase(
            update,
            context,
            state,
            cleanup_ids=cleanup,
            drop_input=True,
        )
        return

    if phase == "create_input":
        try:
            candidate = validate_place_name(raw)
        except PlaceNameError as exc:
            _failed_add(state, update)
            await _render_phase(update, context, state, notice=str(exc))
            return
        cleanup = _failed_take(state)
        state["candidate"] = candidate
        state["phase"] = "create_check"
        state["page"] = 0
        await _render_phase(
            update,
            context,
            state,
            cleanup_ids=cleanup,
            drop_input=True,
        )
        return

    if phase == "create_city_input":
        try:
            city = validate_place_city(raw)
        except PlaceNameError as exc:
            _failed_add(state, update)
            await _render_phase(update, context, state, notice=str(exc))
            return
        cleanup = _failed_take(state)
        # Poster 2.5: город принят, но площадка ещё не создана — мастер идёт
        # дальше, к необязательному адресу. Ввод города удаляется после
        # подтверждённого сохранения состояния.
        state["city"] = city
        state["phase"] = "create_address_input"
        await _render_phase(
            update,
            context,
            state,
            cleanup_ids=cleanup,
            drop_input=True,
        )
        return

    if phase == "create_address_input":
        try:
            address = clean_address_text(raw)
        except (PlaceNameError, PlaceEditValueError) as exc:
            # Адрес не принят: сообщение остаётся в чате до исправления.
            # В мастере нет кнопки «Удалить адрес» — пустой ввод подсказывает
            # «⏭ Пропустить», а не действие из карточки места.
            _failed_add(state, update)
            notice = str(exc)
            if isinstance(exc, PlaceEditValueError) and not raw.strip():
                notice = tr("places.create_address_input.empty")
            await _render_phase(update, context, state, notice=notice)
            return
        cleanup = _failed_take(state)
        state["address"] = address
        state["phase"] = "create_url_input"
        await _render_phase(
            update,
            context,
            state,
            cleanup_ids=cleanup,
            drop_input=True,
        )
        return

    if phase == "create_url_input":
        normalized = normalize_url(raw)
        if normalized is None:
            _failed_add(state, update)
            await _render_phase(
                update,
                context,
                state,
                notice=tr("places.create_url_input.invalid"),
            )
            return
        cleanup = _failed_take(state)
        message = getattr(update, "message", None)
        if message is not None and message.message_id is not None:
            cleanup.append(int(message.message_id))
        saved_city = state.get("city")
        if not isinstance(saved_city, str) or not saved_city:
            state.clear()
            state.update(_new_hub())
            await _render_phase(
                update,
                context,
                state,
                notice=tr(
                    "places.create_place_from_state.nazvanie_mesta_poteryano_nachni"
                ),
            )
            return
        state["url"] = normalized
        saved_address = state.get("address")
        await _create_place_from_state(
            update,
            context,
            state,
            city=saved_city,
            address=(
                saved_address
                if isinstance(saved_address, str) and saved_address
                else None
            ),
            url=normalized,
            cleanup_ids=cleanup,
        )
        return

    # alias_input
    place_id = state.get("place_id")
    if not isinstance(place_id, int):
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.render_phase.mesto_suschestvuet_bylo_udaleno"),
        )
        return
    try:
        display = validate_place_name(
            raw, what=tr("places.handle_place.alternativnoe_nazvanie")
        )
    except PlaceNameError as exc:
        _failed_add(state, update)
        await _render_phase(update, context, state, notice=str(exc))
        return
    session = SessionLocal()
    try:
        user = _ensure_user(session, update)
        outcome = add_alternative_name(
            session,
            place_id,
            display,
            created_by_user_id=user.id,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось добавить альтернативное название: %s", e)
        _failed_add(state, update)
        await _render_phase(
            update,
            context,
            state,
            notice=tr("places.handle_alias_force.ne_udalos_dobavit_nazvanie"),
        )
        return
    finally:
        session.close()

    if outcome.status == "place_missing":
        state.clear()
        state.update(_new_hub())
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.render_phase.mesto_suschestvuet_bylo_udaleno"),
        )
        return
    if outcome.status == "duplicate":
        _failed_add(state, update)
        await _render_phase(
            update,
            context,
            state,
            notice=tr("admin.edit_result_notice.takoe_nazvanie_est_u"),
        )
        return
    if outcome.status == "conflict":
        cleanup = _failed_take(state)
        state["phase"] = "alias_warning"
        state["pending_alias"] = outcome.display_name
        state["alias_origin"] = "names"
        await _render_phase(
            update,
            context,
            state,
            cleanup_ids=cleanup,
            drop_input=True,
        )
        return

    cleanup = _failed_take(state)
    state["display_name_id"] = outcome.name_id
    state["phase"] = "confirm"
    state.pop("alias_return_phase", None)
    await _render_phase(
        update,
        context,
        state,
        notice=tr("places.handle_alias_force.alternativnoe_nazvanie_dobavleno"),
        cleanup_ids=cleanup,
        drop_input=True,
    )


async def stale_place_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Неизвестная/подменённая кнопка: спиннер не висит, данные не меняются."""
    await _stale(update)


def places_handlers() -> list[BaseHandler]:
    """
    Обработчики раздела «Места».

    В bot.py регистрируются ПОСЛЕ ConversationHandler поста и ДО глобальных
    обработчиков главного меню: активный мастер получает свои тексты первым,
    а навигация вне мастера попадает сюда. Callback-префикс `pl_` уникален и
    не пересекается с кнопками визарда/черновиков.

    Режим pick (Poster 2.0 S2, единый вход в анонс с 2.4.1) — «📝 Создать
    анонс»: список площадок, поиск, добавление и «📝 Создать по личному
    шаблону»; тап по названию немедленно начинает анонс.
    Точка входа тапа (`pl_pick:<id>`) зарегистрирована в
    `announcement_wizard_handlers` как entry_point диалога конструктора.
    """
    return [
        CommandHandler("places", open_places),
        CallbackQueryHandler(open_places, pattern=r"^places$"),
        # Poster 2.0 S2: выбор площадки для немедленного старта анонса.
        CallbackQueryHandler(open_place_picker, pattern=r"^pick_place$"),
        CallbackQueryHandler(handle_pick_page, pattern=r"^pl_pickp:\d+$"),
        CallbackQueryHandler(handle_pick_search, pattern=r"^pl_pick_search$"),
        CallbackQueryHandler(handle_pick_search_page, pattern=r"^pl_picksp:\d+$"),
        CallbackQueryHandler(handle_pick_back, pattern=r"^pl_pick_back$"),
        CallbackQueryHandler(handle_pick_add, pattern=r"^pl_pick_add$"),
        # Poster 2.1 R2: справочник «Управление → Площадки» (без анонса).
        # Точка входа `manage_places` зарегистрирована в main_menu_handlers.
        CallbackQueryHandler(handle_manage_page, pattern=r"^plm_page:\d+$"),
        CallbackQueryHandler(handle_manage_search, pattern=r"^plm_search$"),
        CallbackQueryHandler(handle_manage_search_page, pattern=r"^plm_spage:\d+$"),
        CallbackQueryHandler(handle_manage_back, pattern=r"^plm_back$"),
        CallbackQueryHandler(handle_manage_open, pattern=r"^plm_open:\d+$"),
        # Poster 2.4.1 T2: plm_edit/plm_invite/plm_invite_regen/plm_card/plm_admins
        # больше не существуют — их маршруты переехали в полную карточку
        # кабинета. Устаревшие сообщения получают честный stale-ответ из
        # общего обработчика `^plm_` ниже (префикс `plm_` не попадает под
        # `^pl_`, поэтому нужен отдельный фолбэк).
        CallbackQueryHandler(
            handle_manage_admin_request, pattern=r"^plm_admin_request:\d+$"
        ),
        CallbackQueryHandler(handle_manage_add, pattern=r"^plm_add$"),
        CallbackQueryHandler(stale_place_callback, pattern=r"^plm_"),
        CallbackQueryHandler(handle_hub, pattern=r"^pl_hub$"),
        CallbackQueryHandler(handle_search_prompt, pattern=r"^pl_search$"),
        CallbackQueryHandler(handle_all_places, pattern=r"^pl_all$"),
        CallbackQueryHandler(handle_add_place, pattern=r"^pl_add$"),
        CallbackQueryHandler(handle_back, pattern=r"^pl_back$"),
        CallbackQueryHandler(handle_places_page, pattern=r"^pl_page:\d+$"),
        CallbackQueryHandler(handle_search_page, pattern=r"^pl_spage:\d+$"),
        CallbackQueryHandler(handle_open_place, pattern=r"^pl_open:\d+$"),
        CallbackQueryHandler(handle_place_confirm, pattern=r"^pl_confirm:\d+$"),
        CallbackQueryHandler(handle_admin_request, pattern=r"^pl_admin_request:\d+$"),
        CallbackQueryHandler(handle_names, pattern=r"^pl_names:\d+$"),
        CallbackQueryHandler(handle_name_choice, pattern=r"^pl_name:\d+$"),
        CallbackQueryHandler(handle_add_name, pattern=r"^pl_addname$"),
        CallbackQueryHandler(handle_create_edit, pattern=r"^pl_create_edit$"),
        CallbackQueryHandler(handle_create_confirm, pattern=r"^pl_create_confirm$"),
        # Poster 2.5: шаги мастера — возврат к предыдущему шагу и пропуск.
        CallbackQueryHandler(handle_create_back, pattern=r"^pl_create_back$"),
        CallbackQueryHandler(handle_create_skip, pattern=r"^pl_create_skip$"),
        CallbackQueryHandler(handle_save_candidate, pattern=r"^pl_save_candidate$"),
        CallbackQueryHandler(handle_skip_candidate, pattern=r"^pl_skip_candidate$"),
        CallbackQueryHandler(handle_alias_force, pattern=r"^pl_alias_force$"),
        CallbackQueryHandler(handle_alias_cancel, pattern=r"^pl_alias_cancel$"),
        PlaceTextHandler(filters.TEXT & ~filters.COMMAND, handle_place_text),
        CallbackQueryHandler(stale_place_callback, pattern=r"^pl_"),
    ]

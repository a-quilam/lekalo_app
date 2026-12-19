# utils/ui_texts.py
"""
Единый редактируемый каталог текстов интерфейса (Poster 2.2 U4a, дефект №10).

Владелец передаёт редактору ОДИН файл `config/ui_texts.yaml`, получает
исправленную версию и обновляет тексты интерфейса без правки Python-кода.

Устройство:

- `DEFAULTS` — вшитые дефолты. Это страховка: при отсутствующем, битом или
  неполном YAML бот работает на них, а не падает и не остаётся с половиной
  каталога.
- Файл читается один раз при импорте модуля (`reload_texts()` перечитывает
  явно, после правки YAML и перезапуска службы).
- `tr(key, **vars)` — единственная точка подстановки. Значения переменных
  ЭКРАНИРУЮТСЯ (`html.escape`), поэтому пользовательские данные не могут
  внедрить разметку. Шаблон экранируется целиком, кроме ключей с суффиксом
  `_html`: только они содержат доверенную Telegram-разметку (`<b>`, `<code>`).
- Ошибка подстановки (нет обязательной переменной, шаблон испорчен) не
  ломает отправку: в лог пишется ERROR, наружу уходит безопасный текст —
  вшитый дефолт этой же строки.
- `tr_safe` — исключение для значений, уже прошедших allow-list
  (`utils.tg_html.SafeHtml`): повторное экранирование испортило бы
  сохранённое форматирование. Используется точечно, с комментарием.
- `tr_plain` — подписи inline-кнопок: Telegram не разбирает разметку в
  подписи кнопки, поэтому значения подставляются как есть, без `html.escape`
  (иначе автор увидел бы `&lt;u&gt;` вместо `<u>`). Шаблон при этом, как и в
  `tr`, экранируется для обычных ключей. Для текстов сообщений использовать
  `tr`.

Валидация файла: синтаксис YAML, строковые значения, обязательные ключи и
совпадение набора переменных `{name}` с дефолтом. При любой ошибке файл
считается невалидным целиком: лог CRITICAL и работа на `DEFAULTS`
(бот остаётся живым, владелец видит причину в логах).

Проверка файла вручную: `.venv/bin/python -m utils.ui_texts`.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import yaml

from utils.tg_html import escape_html

logger = logging.getLogger(__name__)

# Путь по умолчанию: Poster/config/ui_texts.yaml (рядом с config.py).
DEFAULT_TEXTS_PATH = Path(__file__).resolve().parent.parent / "config" / "ui_texts.yaml"

# Переменная окружения для тестов и нестандартных развёртываний.
PATH_ENV_VARIABLE = "UI_TEXTS_PATH"

# Подстановка: {place}, {step}, {total}, {value}, {limit}, {photos}, ...
PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

# Ключи, без которых каталог считается неполным: это входные экраны бота.
# Если редактор случайно удалил один из них, файл признаётся невалидным —
# иначе бот запустился бы «наполовину» с чужим текстом.
REQUIRED_KEYS = frozenset({"menu.main", "menu.manage"})

# Вшитые дефолты. Значения совпадают с прежними литералами Python-кода
# буквально: U4a переносит тексты, а не переписывает формулировки.
DEFAULTS: dict[str, str] = {
    # --- главное меню -------------------------------------------------------
    "menu.main": "Здравствуйте! 👋\n\nЧто хотите сделать?",
    "menu.manage": (
        (
            "⚙️ Управление\n\n"
            "Здесь можно работать с площадками, шаблонами и кирпичиками. Раздел «🛡 Администрирование» доступен тем, кому владелец Poster выдал права."
        )
    ),
    "menu.outside.photo": (
        "Фото можно добавить при создании анонса, на шаге «Фотографии». "
        "Чтобы начать, нажмите «📝 Создать анонс»."
    ),
    "menu.outside.text": (
        "Выберите действие в меню. Продолжить работу с последним экраном — «◀️ Назад». Список команд — /help."
    ),
    "menu.cancel.place": "Выбор места отменён.",
    "menu.cancel.admin": "Действие в разделе администрирования отменено.",
    "menu.cancel.brick": "Работа с кирпичиком отменена. Изменения не сохранены.",
    "menu.cancel.template": "Работа с шаблонами отменена. Изменения не сохранены.",
    "menu.cancel.none": "Сейчас вы не создаёте анонс.",
    # --- справка ------------------------------------------------------------
    # Этап D (финальное задание 2026-11-08 §15.1): содержимое, заголовки и
    # порядок разделов Rich-страниц живут ТОЛЬКО в `config/rich_content.yaml`.
    # Здесь остаётся служебная плашка сбоя, не являющаяся содержимым.
    "help.rich.unavailable": (
        "Справку в этот раз открыть не удалось: Telegram отклонил "
        "структурированное сообщение. Попробуйте ещё раз чуть позже."
    ),
    # --- «О проекте» --------------------------------------------------------
    "about.rich.unavailable": (
        "Раздел «О проекте» в этот раз открыть не удалось: Telegram отклонил "
        "структурированное сообщение. Вернитесь к справке и попробуйте позже."
    ),
    # --- конструктор: вопрос, календарь, время ------------------------------
    "wizard.question.header": "🧩 Вопрос {step} из {total}: {title}",
    "wizard.question.description_html": "📝 <code>{description}</code>",
    "wizard.question.current_value": "Текущее значение: {value}",
    "wizard.question.skipped": (
        "Вы пропустили это поле. Его можно заполнить сейчас или перейти дальше."
    ),
    "wizard.question.missing": "Поле пока не заполнено.",
    "wizard.question.error": "⚠️ {message}",
    "wizard.status.valid": "заполнено",
    "wizard.status.skipped": "пропущено",
    "wizard.status.missing": "не заполнено",
    "wizard.status.from_reference": "из справочника",
    "wizard.hint.short_text": "Отправьте короткий текст одним сообщением.",
    "wizard.hint.long_text": "Отправьте текст одним сообщением. Можно в несколько строк.",
    "wizard.hint.date": (
        "Выберите дату в календаре или напишите её, например 31.12.2026."
    ),
    "wizard.hint.date_limits": "{base} Ограничения: {rules}",
    "wizard.hint.time": (
        "Напишите время, например 18:30 или 9:00. Можно выбрать кнопкой: {presets}."
    ),
    "wizard.hint.url": (
        "Отправьте ссылку, например https://…, t.me/… или адрес сайта. Ссылки с небезопасным типом адреса не принимаются."
    ),
    "wizard.hint.number": "Отправьте число цифрами, например 12.",
    "wizard.hint.number_limits": "{base} Ограничения: {rules}.",
    "wizard.hint.choice_single": "Нажмите кнопку с нужным вариантом.",
    "wizard.hint.choice_multiple": (
        "Отметьте один или несколько вариантов и нажмите «Готово»."
    ),
    "wizard.hint.fallback": "Укажите значение поля „{title}“.",
    "wizard.number_rule.integer": "целое число",
    "wizard.number_rule.range": "от {min} до {max}",
    "wizard.number_rule.min": "не меньше {min}",
    "wizard.number_rule.max": "не больше {max}",
    "wizard.number_rule.suffix": "подпись после числа: «{suffix}»",
    "wizard.date_rule.min": "не раньше {min_date}",
    "wizard.date_rule.max": "не позже {max_date}",
    "wizard.date_rule.horizon": "в пределах {months} мес.",
    # --- конструктор: шаг фотографий ---------------------------------------
    "wizard.photos.title": "📷 Фотографии анонса",
    # Фото-режим доставленного анонса (2.5.3 §6): информационные подписи.
    "wizard.photos.mode_empty": "📷 Пришлите фото",
    "wizard.photos.mode_more": "📷 Можно прислать ещё",
    # §16 финального задания 2026-11-08: короткая подсказка шага фотографий.
    "wizard.photos.hint": (
        "Пришлите картинки к анонсу. Рекомендуется одна картинка формата 1:1."
    ),
    "wizard.photos.counter": "Добавлено фото: {count} из {limit}.",
    "wizard.photos.limit": (
        "⚠️ В анонсе уже {limit} фото — больше добавить нельзя. Не добавлено новых фото: {rejected}. Ранее добавленные фото сохранены. Лишние фото можно удалить здесь."
    ),
    "wizard.photos.accepted_one": "✅ Добавлено фото: {count}.",
    "wizard.photos.accepted_many": "✅ Добавлено фото: {count}.",
    "wizard.photos.duplicate": "Это фото уже есть в анонсе. Повторно добавлять его не нужно.",
    "wizard.photos.rejected": "Фото не добавлено: {reason}",
    # --- 2.6.2 §3.4: «Фото площадки» на шаге фото --------------------------
    "wizard.photos.library_hint": (
        "В фототеке площадки снимков: {count}. Выбрано из неё: {picked}."
    ),
    "wizard.photo_library.title": "📷 Фото площадки",
    "wizard.photo_library.hint": (
        "Выбрано из фототеки: {picked} из {total}. "
        "Нажмите номер, чтобы выбрать или снять снимок. "
        "Всего в анонсе может быть не больше {limit} фото."
    ),
    "wizard.photo_library.limit": (
        "В анонсе уже {limit} фото — больше добавить нельзя. "
        "Снимите лишнее фото, чтобы выбрать другое."
    ),
    "wizard.photo_library.pustaya": ("В фототеке этой площадки пока нет снимков."),
    "wizard.photo_library.snyato": "Снимок {number} снят с анонса.",
    "wizard.photo_library.vybrano": "Снимок {number} выбран для анонса.",
    # --- конструктор: текстовые поля доставленного анонса (§5, 2.5.3) -------
    # Список полей живёт на самом управлении (клавиатура анонса/панель),
    # поэтому тело — только заголовок и одна подсказка, без перечня полей.
    "wizard.fields.title": "📝 Текстовые поля",
    "wizard.fields.hint": (
        "Выберите поле, чтобы изменить его. Изменение сразу обновляет анонс в чате."
    ),
    "wizard.fields.empty": "В этом анонсе нет текстовых полей для правки.",
    # {number} — позиция в списке, {title} — название, {status} — состояние.
    "wizard.fields.button": "{number}. {title} — {status}",
    # --- 2.5.4 §1: ввод значения поля на самом анонсе ---------------------
    # Подсказка — неактивная кнопка клавиатуры ввода (A1). Отдельного
    # сообщения «Теперь введите…» нет: подсказка уже в клавиатуре.
    "wizard.field_input.hint": "⏳ Ожидаю {title}",
    # A1: единственная кнопка навигации клавиатуры ввода. Ввод прекращается,
    # незавершённый текст отбрасывается, прежнее значение остаётся.
    "wizard.contact.button": "Отправить мой ник",
    "wizard.contact.prompt": "Введите контакт вручную или отправьте свой @ник кнопкой.",
    "wizard.contact.no_username": "У вас нет публичного @ника в Telegram. Введите контакт вручную или отмените ввод.",
    "wizard.field_input.cancel": "Отменить",
    # Тело единственной панели медиагруппы на время ввода (2+ фото): панель
    # — единственное место, где видно, какое поле ждёт значения.
    "wizard.field_input.panel": "✏️ Ввод: {title}\n\nВыберите вариант ниже или пришлите значение сообщением.",
    "wizard.field_input.panel_month": "✏️ Ввод: {title}\n\n{month} — выберите день или пришлите значение сообщением.",
    # Poster 2.5 §22: единственная служебная панель управления альбомом.
    "wizard.panel.text": (
        "🛠 Управление анонсом\n\nКнопки ниже относятся к анонсу выше."
    ),
    "wizard.extras.title": "🧩 Дополнительные поля",
    "wizard.extras.intro": (
        (
            "Эти поля относятся только к текущему анонсу. Шаблон останется прежним.\n"
            "Каждое изменение сразу обновляет анонс в чате: новая версия заменяет предыдущую."
        )
    ),
    "wizard.extras.empty": "Дополнительных полей пока нет.",
    # Poster 2.4 (P2): у снимка без расширенной версии доп. полей нет —
    # экран объясняет это вместо молчаливого дописывания в конец.
    "wizard.extras.no_extended": (
        "В этом шаблоне дополнительных полей нет: у него нет расширенной версии текста."
    ),
    # Poster 2.4 (P4): ошибка открытия списка доп. полей может быть любой
    # доменной причиной, а не только «нет расширенной версии». Тогда —
    # нейтральный текст: экран остаётся живым, данные не потеряны.
    "wizard.extras.unavailable": (
        "Не удалось показать дополнительные поля: данные изменились или часть "
        "шаблона больше недоступна. Вернитесь назад и откройте экран заново."
    ),
    # Poster 2.6.1 §4: расширенный вариант шаблона выключен — экрана доп.
    # полей нет. Старая кнопка получает короткий ответ, а не пустой список.
    "wizard.extras.disabled": (
        "Расширенный шаблон выключен. Дополнительные поля недоступны."
    ),
    "wizard.ready.collecting": (
        "✅ Всё заполнено. Анонс собирается и автоматически придёт в этот чат."
    ),
    "wizard.ready.sent": "✅ Анонс готов и уже отправлен в этот чат.",
    # Poster 2.4 (P2): «⏭ Пропустить» на заполненном поле значение не меняет.
    "wizard.skip_question.znachenie_ostavleno": (
        "Значение поля «{title}» оставлено как есть."
    ),
    # --- кирпичики: хаб, архив, пустые состояния ----------------------------
    "bricks.hub.title_html": "🧩 <b>Мои кирпичики</b>",
    "bricks.hub.intro": (
        "Кирпичик — это поле для шаблона анонса, например «Ведущий» или «Цена». У него есть тип: текст, число, дата и другие. Сам по себе кирпичик пока не добавляется в анонсы и шаблоны."
    ),
    "bricks.hub.active_count": "Активных кирпичиков: {count}.",
    "bricks.hub.propose_hint": (
        "Чтобы предложить кирпичик для места или всей системы, нажмите «📨» рядом с его названием."
    ),
    "bricks.hub.empty_archive": (
        "Активных кирпичиков пока нет. В архиве: {archived}. Откройте «🗄 Архив», чтобы восстановить кирпичик, или создайте новый."
    ),
    "bricks.hub.empty": (
        "У вас пока нет личных кирпичиков. Можно создать, например, «Ведущий мероприятия» или «Формат участия»."
    ),
    "bricks.archive.title_html": "🗄 <b>Архив кирпичиков</b>",
    "bricks.archive.intro": (
        "Здесь хранятся ваши архивные кирпичики. Их можно восстановить в любой момент. Пока кирпичик в архиве, его код остаётся занятым."
    ),
    # --- места: справочник, поиск, регистрация ------------------------------
    "places.hub.title": "📍 Места",
    "places.hub.intro": (
        "Найдите место по названию или добавьте новое. Поиск работает по основным и альтернативным названиям."
    ),
    "places.all.title": "📚 Все места — {total}",
    "places.all.empty": "📚 Все места\n\nВ справочнике пока нет мест.",
    "places.search.title": "🔎 Результаты поиска: «{query}»",
    "places.search.empty": (
        (
            "🔎 Поиск: «{query}»\n\n"
            "Ничего не найдено. Чтобы добавить место, сначала проверьте, нет ли его в справочнике под другим названием. Автоматически оно не создаётся."
        )
    ),
    "places.create_check.title": "🔍 Проверьте, нет ли этого места в справочнике",
    "places.create_check.input": "Вы ввели: «{name}»",
    "places.create_check.possible": "Возможные совпадения:",
    "places.create_check.none": "Похожих мест не найдено.",
    "places.create_check.confirm": (
        "Если это другое место с похожим названием, добавьте его кнопкой ниже."
    ),
    "places.card.canonical": "Основное название: {name}",
    "places.card.addresses": "Адрес: {address}",
    "places.card.link": "Ссылка: {url}",
    "places.card.city": "Город: {city}",
    "places.card.hint": (
        "Чтобы выбрать место, нажмите «✅ Подтвердить». Если нужно другое написание, нажмите «🔤 Выбрать альтернативное название»."
    ),
    "places.manage.title": "📍 Площадки — {total}",
    "places.manage.empty": (
        (
            "📍 Площадки\n\n"
            "Площадок пока нет. Добавьте первую — вместе с ней появится стандартный шаблон анонса."
        )
    ),
    "places.manage.hint": (
        "Нажмите на площадку, чтобы увидеть её название, альтернативные названия, адрес и ссылку."
    ),
    "places.search_input": (
        (
            "🔎 Поиск места\n\n"
            "Введите название или его часть. Поиск не различает строчные и заглавные буквы, «е» и «ё», не учитывает пробелы и знаки препинания."
        )
    ),
    "places.manage_search_input": (
        (
            "🔎 Поиск места\n\n"
            "Введите название или его часть. Поиск не различает строчные и заглавные буквы, «е» и «ё», не учитывает пробелы и знаки препинания."
        )
    ),
    "places.pick_search_input": (
        (
            "🔎 Поиск площадки\n\n"
            "Введите название или его часть. Поиск не различает строчные и заглавные буквы, «е» и «ё», не учитывает пробелы и знаки препинания."
        )
    ),
    "places.pick_search.empty": (
        (
            "🔎 Поиск площадки: «{query}»\n\n"
            "Ничего не найдено. При необходимости добавьте площадку отдельно: автоматически она не создаётся."
        )
    ),
    "places.create_input": (
        (
            "➕ Новое место\n\n"
            "Введите название. Сначала проверим, нет ли похожего места в справочнике."
        )
    ),
    "places.create_input.current": "Текущее название: «{name}»",
    "places.create_input.manage_hint": (
        "Вместе с местом появится стандартный шаблон. Создание анонса сейчас не начнётся."
    ),
    "places.create_city_input": (
        (
            "🏙 В каком городе площадка?\n\nНазвание: «{name}»\n\n"
            "Напишите город, например Москва или Санкт-Петербург. Он будет виден в списке площадок и поможет найти место."
        )
    ),
    "places.create_city_input.current": (
        "Текущий город: «{city}». Отправьте новое название города, чтобы изменить его."
    ),
    "places.create_address_input": (
        (
            "🗺 Адрес площадки — необязательно.\n\n"
            "Название: «{name}»\nГород: «{city}»\n\n"
            "Напишите адрес или нажмите «⏭ Пропустить»."
        )
    ),
    "places.create_address_input.current": (
        "Текущий адрес: «{address}». Отправьте новый адрес, чтобы изменить его."
    ),
    "places.create_address_input.empty": (
        "Адрес не указан. Напишите адрес или нажмите «⏭ Пропустить», если его нет."
    ),
    "places.create_url_input": (
        (
            "🔗 Ссылка площадки — необязательно.\n\n"
            "Название: «{name}»\nГород: «{city}»\n\n"
            "Отправьте ссылку (например, https://t.me/poster) или нажмите «⏭ Пропустить»."
        )
    ),
    "places.create_url_input.current": (
        "Текущая ссылка: {url}\n\nОтправьте новую ссылку, чтобы изменить её."
    ),
    "places.create_url_input.invalid": (
        "Не удалось распознать ссылку. Отправьте адрес сайта, например "
        "https://t.me/poster или example.com. Площадка пока не сохранена."
    ),
    "places.pick.title": "📝 Создать анонс",
    "places.pick.empty": (
        "Площадок пока нет. Добавьте первую — сразу начнётся создание анонса по её стандартному шаблону."
    ),
    "places.pick.intro": (
        "Выберите площадку, чтобы сразу начать анонс по её стандартному шаблону."
    ),
    # --- Poster 2.2 U4b: ссылка на создание анонса площадки -----------------
    "places.invite.title": "🔗 Ссылка для создания анонса\n\n📍 {place}",
    "places.invite.instruction": (
        "Отправьте ссылку вашему организатору. У него сразу откроется "
        "конструктор анонса, и бот спросит, как называется мероприятие, "
        "которое он хочет провести."
    ),
    "places.invite.link": "{link}",
    "places.invite.invalid": (
        "Ссылка не работает: возможно, её отозвали или площадку удалили. Открываю главное меню — отсюда можно начать новый анонс."
    ),
    "places.invite.no_rights": "Получить ссылку может администратор площадки.",
    "places.invite.no_link": (
        "⚠️ Не удалось создать ссылку: не получилось получить имя бота. Откройте раздел чуть позже."
    ),
    # --- тексты ошибок и устаревших кнопок ----------------------------------
    "errors.internal": ("⚠️ Что-то пошло не так. Попробуйте ещё раз чуть позже."),
    "errors.domain": (
        "Не удалось открыть этот экран: данные изменились или не сохранились. Открываю главное меню — попробуйте ещё раз."
    ),
    "errors.stale.wizard": (
        "Данные изменились. На экране уже показана их текущая версия."
    ),
    "errors.expired.wizard": (
        "После перезапуска эта кнопка больше не работает. Откройте «📂 Мои анонсы», чтобы продолжить сохранённый черновик."
    ),
    "errors.private_chat_only": (
        "Готовый анонс можно отправить только в личный чат автора. Продолжите создание в личном чате с ботом. Черновик сохранён."
    ),
    "errors.stale.menu": "Этот экран закрыт. Введите /menu, чтобы открыть главное меню.",
    "errors.stale.places": "Эта кнопка больше не работает. Откройте раздел «Места» заново.",
    "errors.stale.pick": "Эта кнопка больше не работает. Откройте «📝 Создать анонс» заново.",
    "errors.stale.manage": "Эта кнопка больше не работает. Откройте «Управление → Площадки» заново.",
    "errors.stale.bricks": "Эта кнопка больше не работает. Откройте раздел заново.",
    "errors.stale.admin": "Эта кнопка больше не работает. Откройте раздел администрирования заново.",
    "errors.stale.templates": "Эта кнопка больше не работает. Откройте шаблон заново.",
    "errors.stale.instance": "Эта версия анонса больше не активна. Откройте «📂 Мои анонсы», чтобы продолжить работу с анонсом.",
    # --- администрирование: уведомление и плашки о конфликте ----------------
    "admin.conflict.notification_html": (
        (
            "⚔️ <b>Код занят двумя кирпичиками</b>\n\n📍 {place}\n"
            "Код: <code>[{code}]</code>\nМестный кирпичик: {brick}\n\n"
            "Глобальный кирпичик с этим кодом одобрен. Теперь при добавлении кода в шаблон используется он. Местный кирпичик сохранён: можно изменить его код или переключить шаблон места на глобальный кирпичик.\n"
            "\n"
            "Откройте /admin → «Мои места» → нужное место → «⚔️ Конфликты кодов»."
        )
    ),
    "admin.conflict.admins_both": (
        " Уведомлено администраторов мест: {notified}. Не доставлено уведомлений: {undelivered}."
    ),
    "admin.conflict.admins_notified": " Уведомлено администраторов мест: {notified}.",
    "admin.conflict.admins_undelivered": (
        " Не доставлено уведомлений администраторам мест: {undelivered}. Задача доступна в карточке места."
    ),
    "admin.conflict.admins_queued": (
        " Уведомления администраторам мест ожидают отправки. Если администратора нет, задачу можно увидеть в карточке места."
    ),
    "admin.conflict.author_delivered": " Автору отправлено уведомление.",
    "admin.conflict.author_undelivered": (
        " Не удалось доставить уведомление автору. Решение сохранено, статус можно посмотреть в «Мои предложения»."
    ),
    # --- общие кнопки -------------------------------------------------------
    "buttons.main.create_place": "📝 Создать анонс",
    "buttons.main.create_template": "📝 Создать по личному шаблону",
    "buttons.main.announcements": "📂 Мои анонсы",
    "buttons.main.manage": "⚙️ Управление",
    "buttons.main.help": "❓ Помощь",
    "buttons.manage.places": "📍 Площадки",
    "buttons.manage.templates": "📝 Шаблоны",
    "buttons.manage.bricks": "🧩 Кирпичики",
    "buttons.manage.admin": "🛡 Администрирование",
    "buttons.nav.main_menu": "🏠 В меню",
    "buttons.nav.back": "◀️ Назад",
    "buttons.nav.retry_search": "🔁 Искать снова",
    # Poster 2.5.1: возврат с Rich Message справки на реальный экран-источник.
    "buttons.help_back": "◀️ Назад",
    # Poster 2.5.4 §7: переход на экран «О проекте» и возврат к справке.
    # Обе кнопки стоят в ОДНОЙ строке клавиатуры справки.
    "buttons.help_about": "ℹ️ О проекте",
    "buttons.about_back": "◀️ К помощи",
    # Стрелки единой пагинации (spec §14): читает utils/pagination.py.
    "buttons.pagination.prev": "◀️",
    "buttons.pagination.next": "▶️",
    "buttons.wizard.skip": "⏭ Пропустить",
    "buttons.wizard.choose_month": "📅 Выбрать месяц",
    "buttons.finished.edit": "✏️ Изменить",
    "buttons.finished.data": "📝 Текстовые поля",
    "buttons.finished.photos": "🖼 Фото ({count})",
    "buttons.finished.extras_edit": "🧩 Дополнительные поля",
    "buttons.finished.main_menu": "🏠 В меню",
    "buttons.extras.edit": "✏️ {number}. {title}",
    "buttons.extras.delete": "🗑 {number}",
    "buttons.bricks.create": "➕ Создать кирпичик",
    "buttons.bricks.proposals": "📤 Мои предложения",
    "buttons.bricks.archive": "🗄 Архив ({count})",
    "buttons.places.search": "🔎 Найти место",
    "buttons.places.all": "📚 Все места",
    "buttons.places.add": "➕ Добавить место",
    "buttons.places.invite": "🔗 Ссылка для создания анонса",
    "buttons.places.invite_copy": "📋 Скопировать",
    # --- служебные сообщения экрана -----------------------------------------
    "screen.legacy_keyboard_reset": ("Кнопки теперь находятся под сообщением."),
    # --- Администрирование: места, передачи, конфликты кодов -----------
    "admin.assign_not_found.polzovatel_nayden_izvesten_botu": "Poster пока не знает пользователя @{query}. Попросите его открыть бота и отправить /start, затем повторите поиск.",
    "admin.assign_not_found.polzovatel_nayden_telegram_user": "Poster пока не знает пользователя с ID Telegram {query}. Попросите его открыть бота и отправить /start, затем повторите поиск.",
    "admin.assign_not_found.polzovatel_nayden_zaprosu_esli": "По запросу «{query}» никого не нашли. Попросите получателя открыть Poster и отправить /start, затем повторите поиск по @username или точному ID Telegram.",
    "admin.assign_results.poluchatel_zapros": "👤 Получатель\n\n📍 {canonical_name}\nЗапрос: «{query}»\n\n",
    "admin.assign_search.naznacheniya": "назначения",
    "admin.assign_search.poisk_poluchatelya_vvedite": (
        "👤 Поиск получателя для {action}\n\n📍 {canonical_name}\n\n"
        "Введите @username, часть имени или точный ID пользователя в Telegram. Найти можно тех, кто уже пользовался Poster.\n"
        "\n"
        "Если получатель ещё не открывал бота по этой ссылке, попросите его открыть Poster и отправить /start."
    ),
    "admin.assign_search.zameny_administratora": "замены администратора",
    # Poster 2.4 P1: административный редактор ОПИСАНИЯ кирпичика. Меняются
    # только слова описания; название, код и тип остаются прежними.
    "admin.brick_card.kartochka_kirpichika_html": (
        "🧩 <b>{title}</b>\n\n"
        "Код: <code>[{code}]</code>\n"
        "Тип: {type_title}\n"
        "Область: {scope_label}\n"
        "Статус: {status_label}\n"
        "Описание: {description_block}\n\n"
        "Здесь меняется только описание — подсказка автору анонса. Название, "
        "код и тип кирпичика остаются прежними."
    ),
    "admin.brick_card.mesto_bez_nazvaniya": "Без названия",
    "admin.brick_card.oblast_lichno": "Личный",
    "admin.brick_card.oblast_mesto": "Площадка «{place}»",
    "admin.brick_card.oblast_sistema": "Системный",
    "admin.brick_card.opisaniya_net": "—",
    "admin.brick_card.status_aktivnyy": "Активен",
    "admin.brick_card.status_arxiv": "В архиве",
    "admin.brick_description_input.opisanie_kirpichika_html": (
        "✏️ Описание кирпичика [{code}]\n\n"
        "Отправьте новый текст описания. Меняются только слова описания — "
        "название, код и тип кирпичика остаются прежними."
    ),
    "admin.brick_description_input.arhivnyy_kirpichik": (
        "Архивный кирпичик нельзя редактировать. Сначала восстановите его."
    ),
    "admin.brick_description_input.ne_udalos_sohranit": (
        "Из-за ошибки описание не сохранено. Кирпичик остался прежним. "
        "Попробуйте ещё раз."
    ),
    "admin.brick_description_input.sohraneno": "✅ Описание сохранено.",
    "admin.brick_list.kirpichik_nedostupen": (
        "Кирпичик не найден или больше недоступен."
    ),
    "admin.brick_list.kirpichiki_html": (
        "🧩 <b>Кирпичики</b>\n\n{scope_line}\n\n"
        "Выберите кирпичик: здесь меняется только описание. Название, код и "
        "тип кирпичика остаются прежними."
    ),
    "admin.brick_list.mesto_line": "Место: {place}.",
    "admin.brick_list.net_kirpichikov": "Кирпичиков пока нет.",
    "admin.brick_list.sistema_line": "Системные кирпичики: общий каталог.",
    # Poster 2.6.2 §3.1–3.2: каталог системных кирпичиков глазами площадки.
    # Меняется только описание, действующее для автора анонса этого места.
    "admin.place_brick_card.istochnik_katalog": "общее описание каталога",
    "admin.place_brick_card.istochnik_mesto": "своё описание площадки",
    "admin.place_brick_card.kartochka_html": (
        "🧩 <b>{title}</b>\n\n"
        "Код: <code>[{code}]</code>\n"
        "Описание для площадки: {description_block}\n"
        "Источник: {source_label}\n\n"
        "Меняется только описание — подсказка автору анонса. Название, код и "
        "тип кирпичика остаются прежними."
    ),
    "admin.place_brick_input.arhivnyy_kirpichik": (
        "Кирпичик в архиве: описание для площадки не меняется."
    ),
    "admin.place_brick_input.ne_udalos_sohranit": (
        "Не удалось сохранить описание. Попробуйте ещё раз."
    ),
    "admin.place_brick_input.opisanie_html": (
        "✏️ Своё описание кирпичика <code>[{code}]</code>\n\n"
        "Отправьте текст описания для этой площадки. Пустой текст вернёт "
        "общее описание каталога."
    ),
    "admin.place_bricks.net_kirpichikov": "Системных кирпичиков нет.",
    "admin.place_bricks.spisok_html": (
        "🧩 <b>Системные кирпичики</b>\n\n📍 {place}\n\n"
        "Выберите кирпичик: своё описание площадки заменяет общее для автора "
        "анонса. Название, код и тип кирпичика не меняются."
    ),
    "admin.place_bricks.svoe_opisanie": " · своё описание",
    # --- 2.6.2 §3.3: фототека площадки -------------------------------------
    "admin.place_photos.dobavleno": "✅ Добавлено фото: {count}.",
    "admin.place_photos.foto_nedostupno": (
        "Этот снимок уже удалён из фототеки площадки."
    ),
    "admin.place_photos.ne_udalos_sohranit": (
        "Не удалось сохранить снимок. Попробуйте ещё раз."
    ),
    "admin.place_photos.net_foto": "В фототеке площадки пока нет снимков.",
    "admin.place_photos.obyasnenie_html": (
        "📷 <b>Приложить файлы</b>\n\n"
        "Пришлите фотографии или файлы-изображения (JPEG, PNG, WebP) — "
        "по одному или альбомом. Размер одного файла — до {limit_mb} МБ.\n\n"
        "Изображения сохраняются ссылкой Telegram: повторная отправка не "
        "занимает место. Другие файлы не принимаются.\n\n"
        "Удалить снимок можно в списке фототеки — с подтверждением."
    ),
    "admin.place_photos.spisok_html": (
        "📷 <b>Фото площадки</b>\n\n📍 {place}\n\n"
        "Снимков в фототеке: {count}. Выберите номер, чтобы удалить снимок. "
        "Эти фото доступны автору анонса на шаге «Фотографии»."
    ),
    "admin.place_photos.udalit_foto_podtverzhdenie_html": (
        "🗑 <b>Удалить снимок {number}?</b>\n\n"
        "Снимок исчезнет из фототеки площадки. Уже добавленные в анонсы "
        "фотографии останутся на месте."
    ),
    "admin.place_photos.uzhe_v_biblioteke": (
        "Этот снимок уже есть в фототеке площадки."
    ),
    # --- 2.6.2 §5.2: редактор эмодзи площадки ------------------------------
    "admin.place_emoji.title": (
        "🎨 <b>Эмодзи площадки</b>\n\n📍 {emoji} {canonical_name}\n\n"
        "Выберите эмодзи: он показывается рядом с названием площадки "
        "в карточках и списках."
    ),
    "admin.build.izmenenie_adresa_tekuschiy_adres": (
        "🏠 Изменить адрес\n\n📍 {canonical_name}\n"
        "Текущий адрес: {current}\n\n"
        "Напишите адрес места. Он сохранится полностью, даже если длинный."
    ),
    "admin.build.izmenenie_ssylki_tekuschaya_ssylka": (
        "🔗 Изменить ссылку\n\n📍 {canonical_name}\nТекущая ссылка: {url}\n"
        "\n"
        "Отправьте ссылку на страницу места, например example.com или https://t.me/poster."
    ),
    "admin.build.ne_ukazan": "Не указан",
    "admin.build.podtverdite_izmenenie_adresa": (
        "{warning_block}🏠 Сохранить новый адрес?\n\n📍 {canonical_name}\n"
        "\nТекущий адрес: {current}\nНовый адрес: {long_value}\n\n"
        "Адрес сохранится в карточке места полностью. Если на экране видна только часть, рядом будет пометка."
    ),
    "admin.build.podtverdite_izmenenie_ssylki": (
        "{warning_block}🔗 Сохранить новую ссылку?\n\n"
        "📍 {canonical_name}\n\nТекущая ссылка: {current}\n"
        "Новая ссылка: {safe_link}\n\nСсылка появится в карточке места."
    ),
    "admin.build.podtverdite_udalenie_adresa": (
        "🗑 Удалить адрес?\n\n📍 {canonical_name}\n\n"
        "Текущий адрес: {address}\n\n"
        "Адрес исчезнет из карточки. Само место останется."
    ),
    "admin.build.podtverdite_udalenie_ssylki": (
        "🗑 Удалить ссылку?\n\n📍 {canonical_name}\n\n"
        "Текущая ссылка: {url}\n\n"
        "Ссылка исчезнет из карточки. Само место останется."
    ),
    "admin.build.redaktirovanie_mesta_nazvanie": (
        "✏️ Изменить место\n\n📍 Название: {canonical_name}\n"
        "Альтернативные названия: {count_aliases}\nГород: {city}\n"
        "Адрес: {address_text}\nСсылка: {url_text}\n\n"
        "Что хотите изменить?"
    ),
    "admin.confirmation.administrator_posle_snyatiya_u": (
        "{title}\n\n📍 {canonical_name}\nАдминистратор: {user_label}\n\n"
        "После снятия у места не будет администратора."
    ),
    "admin.confirmation.naznachit_etogo_polzovatelya": "Назначить этого пользователя администратором места?",
    "admin.confirmation.podtverdite_naznachenie": "Подтвердите назначение",
    "admin.confirmation.podtverdite_snyatie_administratora": "Подтвердите снятие администратора",
    "admin.place_delete.podtverdite": (
        "🗑 Удалить площадку «{canonical_name}»?\n\n"
        "Она исчезнет из списков, поиска и конструктора анонсов. "
        "История анонсов и снимки сохранятся."
    ),
    "admin.confirmation.podtverdite_zamenu_administratora": "Подтвердите замену администратора",
    "admin.confirmation.poluchatel": "{title}\n\n📍 {canonical_name}\nПолучатель: {user_label}\n\n{action_line}",
    "admin.confirmation.seychas_novyy_administrator": (
        "{title}\n\n📍 {canonical_name}\nСейчас: {user_label}\n"
        "Новый администратор: {user_label_2}\n\n"
        "При подтверждении права одновременно перейдут от текущего администратора к новому."
    ),
    "admin.conflict_card.zadacha_razresheniya_konflikta_kod_html": (
        "⚔️ <b>Код занят двумя кирпичиками</b>\n\n"
        "Код: <code>[{code}]</code>\nМесто: {place}\n"
        "Местный кирпичик: {local_brick_title} (#{local_brick_id})\n"
        "Глобальный кирпичик: #{system_brick_id}\n\n"
        "Теперь при добавлении этого кода в шаблон используется глобальный кирпичик. Местный кирпичик сохранён с прежним кодом, данные не потеряны.\n"
        "\n"
        "Можно изменить код местного кирпичика: его связи с шаблонами и сохранённые копии анонсов останутся. Или переключить шаблон места на глобальный кирпичик: появится новая версия шаблона, а старые версии и сохранённые копии останутся прежними."
    ),
    "admin.conflict_rename_input.pereimenovanie_mestnogo_kirpi_html": (
        "✏️ <b>Изменить код местного кирпичика</b>\n\n"
        "Занятый код: <code>[{code}]</code>\n"
        "Кирпичик: {local_brick_title}\n\n"
        "Введите новый код. Связи кирпичика с шаблонами сохранятся, поскольку они не зависят от кода. В тексте шаблона изменится только обозначение кирпичика."
    ),
    "admin.conflict_result_notice.mestnyy_kirpichik_derzhit_etot": "У местного кирпичика уже другой код. Задача закрыта.",
    "admin.conflict_result_notice.zadacha_reshena": "✅ Задача решена.",
    "admin.conflict_result_notice.zadachu_reshili_drugom_okne": "Задачу уже решили в другом окне. Повторно ничего не изменено.",
    "admin.conflict_short_label.mesto": "место #{place_id}",
    "admin.conflict_switch_confirm.pereklyuchitsya_globalnyy_html": (
        "🌍 <b>Переключиться на глобальный кирпичик?</b>\n\n"
        "Код: <code>[{code}]</code>\nМесто: {h}\n\n"
        "Появится новая версия стандартного шаблона места: этот код будет связан с глобальным кирпичиком. Местный кирпичик останется в списке кирпичиков места. Прежние версии шаблона и сохранённые копии анонсов не изменятся."
    ),
    "admin.conflicts_list.konflikty_kodov_globalnyy": (
        "⚔️ Конфликты кодов\n\n📍 {place_label}\n\n"
        "При добавлении кода в шаблон уже используется глобальный кирпичик. У местного кирпичика пока остаётся тот же код. Выберите, изменить его код или переключить шаблон на глобальный кирпичик. Сохранённые копии анонсов останутся прежними."
    ),
    "admin.edit_aliases.alternativnye_nazvaniya_naydeno": "📝 Альтернативные названия\n\n📍 {canonical_name}\nНайдено: {total}\n\n",
    "admin.edit_aliases.alternativnye_nazvaniya_poka_net": (
        "📝 Альтернативные названия\n\n📍 {canonical_name}\n\n"
        "Других названий пока нет. Добавьте вариант, по которому это место тоже можно найти."
    ),
    "admin.edit_confirm.podtverdite_dobavlenie": (
        "{warning_block}✏️ Добавить альтернативное название?\n\n"
        "📍 {canonical_name}\n\nНовое название: {h}\n\n"
        "Место можно будет найти и по этому названию."
    ),
    "admin.edit_confirm.podtverdite_izmenenie_goroda": (
        "{warning_block}🏙 Сохранить новый город?\n\n📍 {canonical_name}\n"
        "\nТекущий город: {current}\nНовый город: {h}\n\n"
        "Город виден в списке площадок и результатах поиска. В текст анонса он не добавляется."
    ),
    "admin.edit_confirm.podtverdite_izmenenie_nazvaniya": (
        "{warning_block}✏️ Изменить название?\n\n📍 {canonical_name}\n\n"
        "Новое название: {h}\n\n"
        "Старое название останется альтернативным для поиска. Подтвердить изменение может администратор места или суперадминистратор."
    ),
    "admin.edit_confirm.podtverdite_pereimenovanie": (
        "{warning_block}✏️ Изменить альтернативное название?\n\n"
        "📍 {canonical_name}\n\nСейчас: {target_name}\n"
        "Новое название: {h}\n\n"
        "Место можно будет найти по новому названию."
    ),
    "admin.edit_confirm.podtverdite_udalenie": (
        "{warning_block}🗑 Удалить альтернативное название?\n\n"
        "📍 {canonical_name}\n\nБудет удалено: {target_name}\n\n"
        "Основное и другие альтернативные названия сохранятся."
    ),
    "admin.edit_input.dobavlenie_alternativnogo": (
        "📝 Добавить альтернативное название\n\n📍 {canonical_name}\n\n"
        "Напишите, как ещё называют это место. По этому названию его тоже можно будет найти."
    ),
    "admin.edit_input.izmenenie_goroda_tekuschiy_gorod": (
        "🏙 Изменить город\n\n📍 {canonical_name}\n"
        "Текущий город: {current}\n\n"
        "Напишите город площадки, например Москва. Он будет виден в списке площадок и поможет найти место."
    ),
    "admin.edit_input.izmenenie_nazvaniya_tekuschee": (
        "🏷 Изменить название\n\n📍 Текущее название: {canonical_name}\n\n"
        "Введите новое основное название. Старое останется альтернативным для поиска.\n"
        "\n"
        "Новое название не должно повторять другие названия этого места или быть слишком похожим на названия других мест. Проверим это на следующем шаге."
    ),
    "admin.edit_input.pereimenovanie_alternativnogo": (
        "📝 Изменить альтернативное название\n\n📍 {canonical_name}\n\n"
        "Сейчас: {target_name}\n\n"
        "Введите новое название для этого варианта."
    ),
    "admin.edit_input.redaktirovanie_mesta_vvedite_novoe": "✏️ Изменить место\n\nВведите новое значение.",
    "admin.edit_result_notice.adres_mesta_obnovlen": "✅ Адрес места обновлён.",
    "admin.edit_result_notice.adres_mesta_udalen": "✅ Адрес места удалён.",
    "admin.edit_result_notice.alternativnoe_nazvanie": "✅ Альтернативное название переименовано.",
    "admin.edit_result_notice.alternativnoe_nazvanie_dobavleno": "✅ Альтернативное название добавлено.",
    "admin.edit_result_notice.alternativnoe_nazvanie_udaleno": "✅ Альтернативное название удалено.",
    "admin.edit_result_notice.gorod_mesta_obnovlen": "✅ Город места обновлён.",
    "admin.edit_result_notice.kanonicheskoe_nazvanie": "Чтобы изменить основное название, нажмите «Изменить название».",
    "admin.edit_result_notice.nazvanie_izmeneno_udaleno_drugim": "Название уже изменено или удалено другим администратором.",
    "admin.edit_result_notice.nazvanie_mesta_izmeneno": "✅ Название места изменено.",
    "admin.edit_result_notice.nazvanie_pohozhe_nazvanie_drugogo": "Название похоже на название другого места. Попробуйте ещё раз.",
    "admin.edit_result_notice.ssylka_mesta_obnovlena": "✅ Ссылка места обновлена.",
    "admin.edit_result_notice.ssylka_mesta_udalena": "✅ Ссылка места удалена.",
    "admin.edit_result_notice.takoe_nazvanie_est_u": "Такое название уже есть у этого места. Введите другое.",
    "admin.edit_result_notice.znachenie_bylo_takim_izmeneniy": "Уже указано это значение. Менять ничего не нужно.",
    "admin.edit_result_notice.znachenie_izmenilos_vremya": "Пока вы подтверждали изменение, другой администратор обновил это поле. Откройте редактирование заново.",
    "admin.handle_brick_proposal.polnomochiya_izmenilis": "Ваши права изменились или предложение недоступно. Решение не принято.",
    "admin.handle_brick_proposal.predlozhenie_naydeno": "Предложение не найдено.",
    "admin.handle_brick_proposal.predlozhenie_nedostupno": "Предложение недоступно или у вас больше нет прав на это место.",
    "admin.handle_brick_proposal.predlozhenie_odobreno": "Предложение одобрено.",
    "admin.handle_brick_proposal.predlozhenie_otkloneno": "Предложение отклонено.",
    "admin.handle_brick_proposal.predlozhenie_rassmotreno": "Предложение уже рассмотрено.",
    "admin.handle_brick_proposal.reshenie_prinyato": "Решение не принято.",
    "admin.handle_brick_proposals.predlozhenie_naydeno_nedostupno": "Предложение не найдено или недоступно.",
    "admin.handle_confirm.ne_udalos_izmenit_administratora": "Из-за ошибки при сохранении не удалось изменить администратора.",
    "admin.handle_conflict.kod_prinyat": "Код не принят: {exc}",
    "admin.handle_conflict_open.zadacha_konflikta_naydena": "Задача не найдена или ваши права изменились.",
    "admin.handle_conflict_switch.polnomochiya_izmenilis_reshenie": "Ваши права изменились. Решение не принято.",
    "admin.handle_edit_confirm.ne_udalos_izmenit_dannye": "Из-за ошибки при сохранении не удалось изменить данные места.",
    "admin.handle_transfer.nelzya_peredat_adminku_samomu": "Передать права самому себе нельзя. Введите @username другого человека.",
    "admin.handle_transfer_accept.eto_predlozhenie_podtverzhdeno": "✅ Предложение уже подтверждено. Повторное нажатие не меняет права.",
    "admin.handle_transfer_accept.peredacha_administracii_zavershen": (
        "✅ Права администратора переданы\n\n📍 {place_name}\n"
        "Новый администратор: {transfer_user_label}\n\n"
        "У вас больше нет прав администратора этого места."
    ),
    "admin.handle_transfer_accept.vy_teper_administrator_mesta": (
        "✅ Вы теперь администратор места\n\n📍 {place_name}\n\n"
        "У прежнего администратора больше нет прав на это место. Его открытые экраны управления больше не работают."
    ),
    "admin.handle_transfer_approve.poluchatel_utverzhden": "✅ Получатель утверждён.",
    "admin.handle_transfer_cancel.peredacha_administracii_otmenena": "❌ Передача прав отменена\n\n📍 {place_name}\n\nПрава остались прежними.",
    "admin.handle_transfer_cancel.peredacha_otmenena_prava_ostalis": "✅ Передача отменена. Права остались у вас.",
    "admin.handle_transfer_confirm.ne_udalos_sformirovat_ssylku": "Не удалось создать ссылку-приглашение. Предложение отменено. Попробуйте ещё раз.",
    "admin.handle_transfer_confirm.ne_udalos_sozdat_predlozhenie": "Не удалось создать предложение. Попробуйте чуть позже.",
    "admin.handle_transfer_confirm.nelzya_peredat_adminku_samomu": "Передать права самому себе нельзя.",
    "admin.handle_transfer_confirm.poluchatel_bolshe_izvesten_botu": "Не удалось найти получателя в Poster. Введите @username заново.",
    "admin.handle_transfer_confirm.predlozhenie_sozdano_no_lichnoe": "✅ Предложение создано, но уведомление не доставлено. Когда связь восстановится, откройте передачу и нажмите «Уведомить получателя ещё раз».",
    "admin.handle_transfer_confirm.predlozhenie_sozdano_poluchatel": "✅ Предложение создано, уведомление доставлено получателю.",
    "admin.handle_transfer_confirm.predlozhenie_sozdano_sostoyanie": "Данные изменились, поэтому предложение не создано. Попробуйте ещё раз.",
    "admin.handle_transfer_confirm.ssylka_priglashenie_sozdana_24": "✅ Ссылка-приглашение создана на 24 часа. Она показана ниже один раз.",
    "admin.handle_transfer_confirm.u_etogo_mesta_est": "Для этого места уже есть предложение передачи прав, которое ещё действует.",
    "admin.handle_transfer_decline.poluchatel_otklonil_peredachu": (
        "❌ Получатель отклонил передачу прав\n\n📍 {place_name}\n\n"
        "Вы остались администратором. Можно создать новое предложение."
    ),
    "admin.handle_transfer_decline.vy_otklonili_peredachu": "❌ Вы отклонили передачу прав\n\n📍 {place_name}\n\nПрава остались прежними.",
    "admin.handle_transfer_notify.ne_udalos_dostavit_uvedomlenie": "Не удалось доставить уведомление. Получатель может открыть ссылку повторно.",
    "admin.handle_transfer_notify.uvedomlenie_dostavleno": "✅ Уведомление доставлено.",
    "admin.incoming_transfer.eto_sobstvennaya_ssylka": (
        "🔁 Это ваша ссылка-приглашение\n\n"
        "Передать права самому себе нельзя. Отправьте ссылку другому человеку."
    ),
    "admin.incoming_transfer.peredacha_otmenena_iniciatorom": (
        "❌ Отправитель отменил передачу прав\n\n📍 {place_name}\n\n"
        "Права остались прежними."
    ),
    "admin.incoming_transfer.peredacha_zavershena_predlozhenie": (
        "✅ Права уже переданы\n\n📍 {place_name}\n\n"
        "Повторно подтвердить это предложение нельзя."
    ),
    "admin.incoming_transfer.predlozhenie_adresovano_drugomu": (
        "🔒 Предложение для другого пользователя\n\n"
        "Подтвердить передачу может только получатель, которого выбрал отправитель."
    ),
    "admin.incoming_transfer.predlozhenie_nedeystvitelno": (
        "⚠️ Предложение больше не действует\n\n📍 {place_name}\n\n"
        "Администратор места изменился или его права отозвали. Передать права по этому предложению нельзя."
    ),
    "admin.incoming_transfer.predlozhenie_otkloneno": (
        "❌ Предложение отклонено\n\n📍 {place_name}\n\n"
        "Права остались прежними. Можно создать новое предложение."
    ),
    "admin.incoming_transfer.predlozhenie_peredachi_seychas": (
        "📨 Передача прав\n\n📍 {place_name}\n\n"
        "Сейчас подтвердить это предложение нельзя."
    ),
    "admin.incoming_transfer.priglashenie_otkryto_peredacha": (
        "✅ Приглашение открыто\n\n📍 {place_name}\n"
        "От: {transfer_user_label}\n\n"
        "Права пока не переданы. Отправитель увидит ваш постоянный ID Telegram и должен подтвердить, что получатель — вы. После этого вы сможете принять передачу прав.\n"
        "\n"
        "До вашего подтверждения администратором остаётся отправитель."
    ),
    "admin.incoming_transfer.srok_priglasheniya_istek_peredacha": (
        "⌛ Срок приглашения истёк\n\n📍 {place_name}\n\n"
        "Права не переданы, администратором остаётся отправитель. Попросите его создать новое предложение."
    ),
    "admin.incoming_transfer.ssylka_otkryta_drugim_akkauntom": (
        "🔗 Ссылку уже открыли с другого аккаунта\n\n"
        "Это приглашение уже связано с другим человеком. Попросите отправителя отменить его и создать новую ссылку."
    ),
    "admin.incoming_transfer.ssylka_otkryta_drugim_akkauntom_2": (
        "🔗 Ссылку уже открыли с другого аккаунта\n\n"
        "Это приглашение уже связано с другим человеком. Попросите отправителя создать новую ссылку."
    ),
    "admin.incoming_transfer.ssylka_priglashenie_nedeystvitelna": (
        "🔗 Ссылка-приглашение не работает\n\n"
        "Проверьте, что ссылка скопирована целиком и без изменений. Попросите отправителя создать новое приглашение."
    ),
    "admin.module.dostup_administrativnomu_razdelu": "У вас нет доступа к разделу администрирования.",
    "admin.module.nevernyy_format_zaprosa_vvedite": "Введите @username, имя или точный числовой ID пользователя в Telegram. Запрос не должен быть пустым или состоять только из знаков.",
    "admin.module.odobreno": "✅ Одобрено",
    "admin.module.otkloneno": "❌ Отклонено",
    "admin.module.otozvano_avtorom": "↩️ Отозвано автором",
    "admin.module.ozhidaet_resheniya": "⏳ Ожидает решения",
    "admin.module.razdel_dostupen_tolko": "Раздел доступен только администраторам Poster.",
    "admin.mutation_notice.administrator_naznachen": "✅ Администратор назначен.",
    "admin.mutation_notice.administrator_snyat": "✅ Администратор снят.",
    "admin.mutation_notice.administrator_zamenen": "✅ Администратор заменён.",
    "admin.mutation_notice.dannye_izmenilis_vremya": "Данные изменились, пока вы подтверждали действие. Оно не выполнено. Выберите заново.",
    "admin.mutation_notice.etot_polzovatel_upravlyaet_etim": "Этот пользователь уже управляет этим местом.",
    "admin.mutation_notice.naznachenie_vypolneno_u_mesta": "Администратор не назначен: у места уже есть администратор. Выберите «Заменить администратора».",
    "admin.mutation_notice.poluchatel_bolshe_izvesten_botu": "Не удалось найти получателя в Poster. Выберите другого.",
    "admin.notify_proposal_author.vashe_predlozhenie_kirpichik_2_html": (
        "❌ Предложение кирпичика «{title}» <code>[{code}]</code> отклонено.\n"
        "\nДля кого: {proposal_target_label}.\n"
        "Ваш личный кирпичик и шаблоны остались прежними. Позже можно отправить новое предложение."
    ),
    "admin.notify_proposal_author.vashe_predlozhenie_kirpichik_html": (
        "✅ Предложение кирпичика «{title}» <code>[{code}]</code> одобрено.\n"
        "\nДля кого: {proposal_target_label}.\n"
        "Создан отдельный кирпичик. Ваш личный кирпичик и шаблоны остались прежними."
    ),
    "admin.place.mesto": "🛡 Место\n\n{emoji} {canonical_name}",
    "admin.places.deystvuyuschih_naznacheniy_poka": "Пока нет назначенных администраторов.",
    "admin.places.moi_mesta": "🛡 Мои места",
    "admin.places.ne_naznachen": "не назначен",
    "admin.places.v_spravochnike_poka_net": "В справочнике пока нет мест.",
    "admin.places.vse_mesta": "🛡 Все места",
    "admin.places.vyberite_mesto_chtoby_naznachit": "Выберите место, чтобы назначить, заменить или снять администратора.",
    "admin.places.zdes_pokazany_tolko_mesta": "Здесь собраны места, которыми вы управляете.",
    "admin.proposal_admin_card.avtor": "Автор: {author_label}",
    "admin.proposal_admin_card.cel": "Для кого: {proposal_target_label}",
    "admin.proposal_admin_card.nastroyki": "Настройки: {proposal_settings_text}",
    "admin.proposal_admin_card.nazvanie_html": "Название: <b>{title}</b>",
    "admin.proposal_admin_card.oboznachenie_html": "Обозначение: <code>[{code}]</code>",
    "admin.proposal_admin_card.opisanie": "Описание: {description}",
    "admin.proposal_admin_card.otpravleno": "Отправлено: {date_label}",
    "admin.proposal_admin_card.predlozhenie_kirpichika_html": "🧩 <b>Предложение кирпичика</b>",
    "admin.proposal_admin_card.predlozhenie_otkloneno_bez": "Предложение отклонено. Личный кирпичик остался прежним.",
    "admin.proposal_admin_card.predlozhenie_otozvano_avtorom": "Автор отозвал предложение. Принять решение по нему уже нельзя.",
    "admin.proposal_admin_card.prichina": "Причина: {decision_note}",
    "admin.proposal_admin_card.reshenie": "Решение: {date_label}",
    "admin.proposal_admin_card.snimok_nazvaniya_koda_tipa": "В предложении сохранены название, код, тип и настройки на момент отправки. Даже если автор изменит кирпичик или уберёт его в архив, предложение останется прежним. При одобрении код проверяется ещё раз.",
    "admin.proposal_admin_card.sozdan_otdelnyy_kirpichik_ishodnyy": "Создан отдельный кирпичик #{approved_brick_id}. Личный кирпичик автора остался прежним.",
    "admin.proposal_admin_card.status": "Статус: {proposal_status_label}",
    "admin.proposal_admin_card.tip": "Тип: {get}",
    "admin.proposal_admin_list.globalnye_predlozheniya": "🌍 Глобальные предложения",
    "admin.proposal_admin_list.k_mestu": "◀️ К месту",
    "admin.proposal_admin_list.ozhidayuschie_predlozheniya_mesta": "Предложения для места «{canonical_name}», по которым ещё нет решения. Здесь показаны предложения только для этого места.",
    "admin.proposal_admin_list.predlozheniya_kirpichikov": "🧩 Предложения кирпичиков",
    "admin.proposal_admin_list.predlozheniya_mestam": "📍 Предложения по местам",
    "admin.proposal_admin_list.predlozheniya_novyh_kirpichikov": "Предложения кирпичиков для всей системы. Рассмотреть их может только суперадминистратор.",
    "admin.proposal_admin_list.vse_ozhidayuschie_predlozheniya": "Здесь собраны предложения для всех существующих мест, которые ещё ждут решения. Предложения для всей системы находятся в отдельном разделе.",
    "admin.proposal_approve_confirm.odobrit_predlozhenie_kirpi_html": (
        "✅ <b>Одобрить предложение кирпичика?</b>\n\nНазвание: {title}\n"
        "Обозначение: <code>[{code}]</code>\n"
        "Для кого: {proposal_target_label}\nАвтор: {author_label}\n\n"
        "Для выбранного места или всей системы будет создан отдельный кирпичик. Личный кирпичик останется у автора, существующие шаблоны не изменятся. Перед сохранением бот ещё раз проверит права, статус предложения, место или систему, тип, правила и доступность кода. Если код занят, автоматически менять его бот не будет."
    ),
    "admin.proposal_reject_confirm.otklonit_predlozhenie_kirpi_html": (
        "❌ <b>Отклонить предложение кирпичика?</b>\n\n"
        "Название: {title}\nОбозначение: <code>[{code}]</code>\n"
        "Для кого: {proposal_target_label}\nАвтор: {author_label}\n\n"
        "Предложение будет окончательно отклонено. Личный кирпичик автора и шаблоны останутся прежними. Позже автор сможет отправить новое предложение."
    ),
    "admin.proposal_settings.bez_dopolnitelnyh_nastroek": "Без дополнительных настроек.",
    "admin.proposal_settings.bez_ogranicheniy": "Без ограничений.",
    "admin.proposal_settings.maksimum": "максимум {rules_max}",
    "admin.proposal_settings.minimum": "минимум {rules_min}",
    "admin.proposal_settings.mozhno_vybrat_neskolko": "можно выбрать несколько",
    "admin.proposal_settings.odin_variant": "один вариант",
    "admin.proposal_settings.podpis": "подпись «{rules_suffix}»",
    "admin.proposal_settings.spisok_pust": "список пуст",
    "admin.proposal_settings.tolko_celye_chisla": "только целые числа",
    "admin.proposal_target_label.mesto": "место «{value}»",
    "admin.proposal_target_label.vsya_sistema": "вся система",
    "admin.render_phase.aktivnoy_peredachi_net_vvedite": "Сейчас нет предложения передачи прав. Введите @username, чтобы создать новое.",
    "admin.render_phase.deystvie_dostupno_tolko": "Действие доступно только суперадминистратору.",
    "admin.render_phase.dostup_etomu_mestu_podtverzhden": "Не удалось подтвердить ваш доступ к этому месту.",
    "admin.render_phase.kirpichik_nedostupen_roley": "Редактор описания кирпичика доступен суперадминистратору и администратору этого места.",
    "admin.render_phase.mesto_suschestvuet_bylo_udaleno": "Место не найдено. Возможно, его удалили.",
    "admin.render_phase.peredat_adminku_mozhet_tolko": "Передать права может только текущий администратор этого места.",
    "admin.render_phase.poluchatel_bolshe_izvesten_botu": "Не удалось найти получателя в Poster.",
    "admin.render_phase.predlozhenie_nedostupno_ono": "Предложение не найдено или у вас больше нет прав на это место.",
    "admin.render_phase.predlozhenie_ozhidaet_resheniya": "Это предложение больше не ждёт решения.",
    "admin.render_phase.situaciya_izmenilas_obnovite": "Данные изменились. Обновите экран и повторите действие.",
    "admin.render_phase.situaciya_izmenilas_obnovite_vybor": "Данные изменились. Выберите администратора заново.",
    "admin.render_phase.svodnaya_ochered_predlozheniy_mest": "Общий список предложений для мест доступен только суперадминистратору.",
    "admin.render_phase.vvedite_username_poluchatelya": "Введите @username получателя ещё раз.",
    "admin.render_phase.vyberite_poluchatelya_zanovo": "Выберите получателя заново.",
    "admin.render_phase.zadacha_konflikta_nedostupna": "Задача по конфликту кодов недоступна.",
    "admin.render_phase.zadacha_reshena": "Задача уже решена.",
    "admin.safe_link.ne_ukazana": "Не указана",
    "admin.transfer_candidates.naydeno_neskolko_izvestnyh": (
        "👤 Найдено несколько пользователей\n\n📍 {canonical_name}\n"
        "Имя пользователя: @{username}\n\n"
        "По этому имени нельзя однозначно выбрать человека. Укажите получателя по постоянному ID Telegram:"
    ),
    "admin.transfer_invite_confirm.poluchatel_poka_izvesten_botu": (
        "🔗 Poster пока не знает получателя\n\n📍 {canonical_name}\n"
        "Имя пользователя: @{username}\n\n"
        "Имя пользователя можно сменить, а освободившееся имя может занять другой человек. Поэтому по одному @username нельзя надёжно определить получателя и передать ему права.\n"
        "\n"
        "Бот создаст одноразовую ссылку на 24 часа. Когда получатель её откроет, вы увидите его постоянный ID Telegram. Проверьте, что это нужный человек, и утвердите его. Только после этого он сможет принять передачу прав.\n"
        "\nДо подтверждения получателем права остаются у вас."
    ),
    "admin.transfer_known_confirm.podtverdite_sozdanie_predlozheniy": (
        "📨 Создать предложение передачи прав?\n\n📍 {canonical_name}\n"
        "От: {user_label}\nПолучатель: {transfer_user_label}\n\n"
        "Poster уже знает получателя. Предложение будет связано с его постоянным ID Telegram, поэтому смена имени пользователя на него не повлияет.\n"
        "\n"
        "Получатель должен подтвердить передачу в течение 24 часов. До подтверждения вы остаётесь администратором."
    ),
    "admin.transfer_offer.vam_predlagayut_administrirovanie": (
        "📨 Вам предлагают стать администратором места\n\n"
        "📍 {place_name}\nОт: {transfer_user_label}\n"
        "Действует до: {transfer_expiry_label}\n\n"
        "После вашего подтверждения права администратора перейдут от отправителя к вам. До этого права остаются у отправителя. Подтвердить передачу можно только из вашего аккаунта Telegram."
    ),
    "admin.transfer_outgoing.peredacha_administracii_status": (
        "📨 Передача прав администратора\n\n📍 {canonical_name}\n"
        "Статус: {transfer_status_label}\n"
        "Действует до: {transfer_expiry_label}\n"
        "Отправитель: {transfer_user_label}\n"
    ),
    "admin.transfer_username.peredacha_administracii_mesta": (
        "🔁 Передать права администратора\n\n📍 {canonical_name}\n"
        "Отправитель: {initiator}\n\n"
        "Права перейдут к получателю, когда он подтвердит предложение в своём аккаунте. До этого вы остаётесь администратором и можете отменить передачу.\n"
        "\n"
        "Введите @username получателя. Если он уже пользовался Poster, выберите его по постоянному ID Telegram. Если бот его пока не знает, появится одноразовая ссылка-приглашение."
    ),
    "admin.transfer_username.tekuschiy_administrator": "текущий администратор",
    "admin.validate_edit_input.pohozhee_nazvanie_u_drugogo": "У места «{canonical_name}» уже есть похожее название: «{matched_name}».",
    # --- Всплывающие ответы на нажатия ---------------------------------
    "alerts.admin.administrator_izmenilsya_obnovite": "Администратор уже изменился. Обновите карточку.",
    "alerts.admin.administrator_izmenilsya_vyberite": "Администратор уже изменился. Выберите действие заново.",
    "alerts.admin.adres_otsutstvuet_obnovite_menyu": "Адреса уже нет. Откройте редактирование заново.",
    "alerts.admin.mesto_naydeno": "Место не найдено.",
    "alerts.admin.mesto_nedostupno": "Место недоступно.",
    "alerts.admin.ploschadka_udalena": "Площадка удалена.",
    "alerts.admin.mesto_suschestvuet": "Такого места нет.",
    "alerts.admin.mesto_suschestvuet_udaleno": "Место не найдено. Возможно, его удалили.",
    "alerts.admin.nazvanie_izmeneno_udaleno": "Название уже изменено или удалено.",
    "alerts.admin.ne_udalos_otklonit_peredachu": "Не удалось отклонить передачу. Попробуйте чуть позже.",
    "alerts.admin.ne_udalos_podtverdit_peredachu": "Не удалось подтвердить передачу. Попробуйте чуть позже.",
    "alerts.admin.peredacha_mozhet_byt_podtverzhdena": "Сейчас подтвердить передачу нельзя",
    "alerts.admin.peredacha_podtverzhdena": "Передача подтверждена",
    "alerts.admin.peredacha_podtverzhdena_2": "Передача уже подтверждена",
    "alerts.admin.predlozhenie_adresovano_drugomu": "Предложение адресовано другому пользователю.",
    "alerts.admin.predlozhenie_nedostupno": "Предложение недоступно.",
    "alerts.admin.predlozhenie_nedostupno_2": "Предложение недоступно: ваши права изменились.",
    "alerts.admin.predlozhenie_nelzya_otklonit": "Предложение уже нельзя отклонить",
    "alerts.admin.predlozhenie_otkloneno": "Предложение отклонено",
    "alerts.admin.ssylka_otsutstvuet_obnovite_menyu": "Ссылки уже нет. Откройте редактирование заново.",
    "alerts.admin.u_mesta_est_administrator": "У места уже есть администратор. Выберите «Заменить администратора».",
    "alerts.admin.u_mesta_poyavilsya_administrator": "У места уже появился администратор. Выберите «Заменить администратора».",
    "alerts.admin.uvedomlenie_bolshe_trebuetsya": "Статус передачи изменился. Уведомление больше не нужно.",
    "alerts.admin.zadacha_nedostupna": "Задача недоступна.",
    "alerts.places.u_est_prava_upravlenie": "У вас уже есть права на управление этим местом.",
    "alerts.places.uzhe_podtverzhdeno": "Уже подтверждено.",
    "alerts.templates.ne_udalos_otkryt_standartnyy": "Не удалось открыть стандартный шаблон. Попробуйте ещё раз.",
    "alerts.templates.otmeneno": "Отменено.",
    "alerts.templates.shablon_nayden": "Шаблон не найден.",
    "alerts.templates.standartnyy_shablon_dostupen_tolko": "Стандартный шаблон доступен только администратору места или суперадминистратору.",
    "alerts.templates.standartnyy_shablon_udalit_nelzya": "Стандартный шаблон удалить нельзя: место не может остаться без шаблона.",
    "alerts.templates.u_mesta_net_standartnogo": "У места нет стандартного шаблона.",
    "alerts.templates.u_shablona_net_rasshirennogo": "В этом шаблоне нет расширенного текста.",
    "alerts.wizard.chernovik_sohranen": "Черновик сохранён.",
    "alerts.wizard.anons_bolshe_ne_hranitsya": (
        "Анонс больше не хранится: он не найден или недоступен — удалён "
        "или очищен по сроку хранения."
    ),
    "alerts.wizard.anons_udalen": "Анонс удалён.",
    "alerts.wizard.udalenie_anonsa_otmeneno": "Удаление отменено.",
    "alerts.wizard.dopolnitelnyy_kirpichik_udalen": "Дополнительное поле удалено.",
    "alerts.wizard.foto_udaleno": "Фото удалено.",
    "alerts.wizard.knopka_ustarela": "Кнопка устарела.",
    "alerts.wizard.knopka_ustarela_vyberite_razdel": "Кнопка устарела: выберите раздел в меню.",
    "alerts.wizard.kollekciya_foto_zamorozhena": "Отправка началась. Пока менять фото нельзя.",
    "alerts.wizard.lichnyy_shablon_nayden_bolshe": "Личный шаблон не найден или больше недоступен.",
    "alerts.wizard.mesto_podtverzhdeno": "Место подтверждено.",
    "alerts.wizard.mozhno_snova_redaktirovat_anons": "Можно снова редактировать анонс.",
    "alerts.wizard.nezavershennye_anonsy": "Незавершённые анонсы открываются в «📂 Мои анонсы».",
    "alerts.wizard.otmette_hotya_by_odin": "Отметьте хотя бы один вариант.",
    "alerts.wizard.otpravka_nachata": "Анонс уже отправляется.",
    "alerts.wizard.otpravlyayu_anons": "Отправляю анонс…",
    "alerts.wizard.ploschadka_ee_shablon_bolshe": "Площадка или её шаблон больше недоступны.",
    "alerts.wizard.primenyayu_izmeneniya": "Применяю изменения…",
    "alerts.wizard.prodolzhaem_bez_fotografiy": "Продолжаем без фотографий.",
    "alerts.wizard.prodolzhayu_otpravku": "Продолжаю отправку…",
    "alerts.wizard.profil_zaregistrirovan_otpravte": "Профиль пока не создан. Отправьте /start и попробуйте ещё раз.",
    "alerts.wizard.shablon_vybran_snimok_sohranen": "Шаблон выбран, его копия сохранена для анонса.",
    "alerts.wizard.vse_fotografii_udaleny": "Все фотографии удалены.",
    # --- Кирпичики -----------------------------------------------------
    "bricks.archive_confirm.peremestit_kirpichik_arhiv_html": (
        "📦 <b>Переместить кирпичик в архив?</b>\n\nНазвание: {title}\n"
        "Обозначение: <code>[{code}]</code>\n\n"
        "Кирпичик исчезнет из активного списка, но останется в архиве. Его можно восстановить в любой момент. Код останется занятым, чтобы ссылки на этот кирпичик продолжали работать правильно."
    ),
    "bricks.build.1_nazvat_kirpichik_naprimer_html": (
        "1️⃣ <b>Как назвать кирпичик?</b>\n\n"
        "Например, «Ведущий мероприятия», «Формат участия» или «Стоимость билета».\n"
        "\n"
        "Это название увидит автор анонса в списке и на экране вопроса. Код и описание добавим на следующих шагах."
    ),
    "bricks.build.3_opisanie_avtora_anonsa_html": (
        "3️⃣ <b>Подсказка для автора анонса</b>\n\n"
        "{shown}Напишите, что нужно указать в этом поле. Например, «Имя и фамилия ведущего, без должности» или «Цена в рублях, только число».\n"
        "\n"
        "Подсказка будет видна при заполнении поля. В текст анонса она не попадёт и шаблон не изменит.\n"
        "\nПодсказку можно не добавлять."
    ),
    "bricks.build.izmenit_kirpichik_nazvanie_html": (
        "✏️ <b>Изменить кирпичик</b>\n\nНазвание: {h}\n"
        "Обозначение: <code>[{h_2}]</code>\nТип: {type_title}\n"
        "Описание: {get}\nНастройки: {settings_text}\n\n"
        "Тип изменить нельзя. Если нужен другой, создайте новый кирпичик. При редактировании этот кирпичик сохранит свой ID."
    ),
    "bricks.build.oboznachenie_tip_opisanie_oblast_html": (
        "🧩 <b>{title}</b>\n\nОбозначение: <code>[{code}]</code>\n"
        "Тип: {type_title}\nОписание: {description}\n"
        "Доступ: только вам\nСтатус: {state_label}\n"
        "Настройки: {settings_text}\n\n"
        "Здесь вы настраиваете поле. Значение для него вводится при создании анонса по шаблону. Сам по себе кирпичик в анонсы не добавляется."
    ),
    "bricks.build.proverte_kirpichik_nazvanie_html": (
        "👁 <b>Проверьте кирпичик</b>\n\nНазвание: {title}\n"
        "Обозначение: <code>[{code}]</code>\nТип: {type_title}\n"
        "Описание: {get}\nДоступ: только вам\n"
        "Настройки: {settings_text}\n\n"
        "После сохранения кирпичик появится в вашем списке. В анонсы и шаблоны он пока не добавляется."
    ),
    "bricks.build.proverte_predlozhenie": "Проверьте предложение",
    "bricks.build.tekuschee_opisanie": "Текущее описание",
    "bricks.build.tekuschee_znachenie": "Текущее значение",
    "bricks.cancel_preview.izmeneniya_otmeneny_dannye": "Редактирование отменено. Кирпичик остался прежним.",
    "bricks.cancel_preview.sozdanie_otmeneno_baze_nichego": "Создание отменено. Кирпичик не сохранён.",
    "bricks.card.aktivnyy": "🟢 Активный",
    "bricks.card.v_arhive": "🗄 В архиве",
    "bricks.delete_confirm.udalit_kirpichik_navsegda_html": (
        "🗑 <b>Удалить кирпичик «{title}»?</b>\n\n"
        "Код: <code>[{code}]</code>\n\n"
        "Это действие необратимо."
    ),
    "bricks.choice_settings.dobavte_hotya_by_odin": "Добавьте хотя бы один вариант.",
    "bricks.choice_settings.nazhmite_variant_klaviature_chtoby": "Чтобы удалить вариант, нажмите кнопку с его названием.",
    "bricks.choice_settings.spisok_variantov_poka_pust": "Список вариантов пока пуст.",
    "bricks.choice_settings.varianty": "Варианты:",
    "bricks.code_input.2_tehnicheskoe_oboznachenie_html": (
        "2️⃣ <b>Код кирпичика</b>\n\n{intro}\n\n"
        "{current}В шаблоне этот код пишется в квадратных скобках: <code>[код]</code>. При создании анонса вместо него появится введённое значение.\n"
        "\n"
        "Введите от 2 до 64 символов: буквы, цифры, «_» и «-». Без пробелов и квадратных скобок.\n"
        "\n"
        "Если код занят, бот объяснит причину и попросит выбрать другой."
    ),
    "bricks.code_input.oboznachenie_zadano": "Обозначение ещё не задано.\n\n",
    "bricks.code_input.predlagayu_oboznachenie_buduschih": "Можно оставить предложенный код или отправить свой.",
    "bricks.code_input.tekuschee_oboznachenie": "Текущее обозначение",
    "bricks.code_input.vvedite_novoe_tehnicheskoe": "Введите новый код кирпичика.",
    "bricks.description.net": "нет",
    "bricks.handle_accept_code.ne_udalos_proverit_kod": "Из-за ошибки не удалось проверить код. Попробуйте ещё раз.",
    "bricks.handle_archive.kirpichik_nahoditsya_arhive": "Кирпичик уже в архиве.",
    "bricks.handle_archive_confirm.kirpichik_peremeschen_arhiv": "Кирпичик перемещён в архив.",
    "bricks.handle_archive_confirm.ne_udalos_peremestit_kirpichik": "Из-за ошибки не удалось переместить кирпичик в архив. Он остался прежним.",
    "bricks.handle_brick.kod_ispolzuetsya": "Код уже используется.",
    "bricks.handle_brick_stray.etot_ekran_rabotaet_knopkami": "Выберите действие кнопкой под сообщением.",
    "bricks.handle_choice_settings.dobavte_hotya_by_odin": "Добавьте хотя бы один вариант выбора.",
    "bricks.handle_create_save.kirpichik_sozdan_oboznachenie_html": "Кирпичик «{title}» создан. Обозначение: <code>[{code}]</code>.",
    "bricks.handle_create_save.ne_udalos_sohranit_kirpichik": "Из-за ошибки кирпичик не сохранён. Попробуйте сохранить ещё раз.",
    # Poster 2.4 P1: окончательное удаление личного кирпичика и отказ, если
    # кирпичик уже в архиве (архивный экран удаления не показывает).
    "bricks.handle_delete.kirpichik_arhive_udalit": "Кирпичик уже в архиве — удалять нечего. Сначала восстановите его, если он нужен.",
    "bricks.handle_delete.kirpichik_udalen": "Кирпичик удалён.",
    "bricks.handle_delete.kirpichik_udalit": "Кирпичик не удалён: он используется или уже недоступен.",
    "bricks.handle_edit.arhivnyy_kirpichik_nelzya": "Чтобы изменить кирпичик из архива, сначала восстановите его.",
    "bricks.handle_edit.kirpichik_nayden_obnovite_spisok": "Кирпичик не найден. Обновите список.",
    "bricks.handle_edit_save.izmeneniya_sohraneny": "Изменения сохранены.",
    "bricks.handle_edit_save.kirpichik_izmenilsya_otkroyte_ego": "Кирпичик изменился. Откройте его заново.",
    "bricks.handle_edit_save.kirpichik_nedostupen": "Кирпичик недоступен.",
    "bricks.handle_edit_save.ne_udalos_opredelit_rezultat": "Не удалось проверить, сохранились ли изменения. Откройте карточку заново.",
    "bricks.handle_edit_save.ne_udalos_sohranit_izmeneniya": "Из-за ошибки изменения не сохранились. Кирпичик остался прежним. Попробуйте ещё раз.",
    "bricks.handle_open.kirpichik_nayden_vozmozhno_on": "Кирпичик не найден. Возможно, он уже недоступен.",
    "bricks.handle_proposal_send.dannye_predlozheniya_ustareli": "Данные предложения устарели. Выберите кирпичик заново.",
    "bricks.handle_proposal_send.predlozhenie_otpravleno": "Предложение отправлено. В нём сохранена копия кирпичика на момент отправки. Ваш кирпичик остался прежним.",
    "bricks.handle_proposal_start.kirpichik_nayden_arhive_vyberite": "Кирпичик не найден или уже в архиве. Выберите другой из активного списка.",
    "bricks.handle_proposal_withdraw.ne_udalos_otozvat_predlozhenie": "Не удалось отозвать предложение.",
    "bricks.handle_proposal_withdraw.status_predlozheniya_obnovlen": "Статус предложения обновлён.",
    "bricks.handle_restore.kirpichik_vosstanovlen": "Кирпичик восстановлен.",
    "bricks.handle_restore.ne_udalos_vosstanovit_kirpichik": "Из-за ошибки не удалось восстановить кирпичик. Он остался в архиве.",
    "bricks.module.bolshoy_tekst": "Большой текст",
    "bricks.module.chislo": "Число",
    "bricks.module.chislo_neobyazatelnymi_granicami": "Число. При желании можно задать минимум, максимум и подпись.",
    "bricks.module.data": "Дата",
    "bricks.module.data_sobytiya_vvode_budet": "Дата события. Её можно выбрать в календаре.",
    "bricks.module.kirpichiki_predlozheniya": "🧩 Кирпичики → 📨 Предложения",
    "bricks.module.korotkiy_tekst": "Короткий текст",
    "bricks.module.neskolko_strok_opisanie": "Несколько строк: описание, примечание, программа.",
    "bricks.module.odin_neskolko_variantov_vashego": "Один или несколько вариантов из вашего списка.",
    "bricks.module.odna_stroka_imya_rol": "Одна строка: имя, роль, короткая подпись.",
    "bricks.module.otozvano": "↩️ Отозвано",
    "bricks.module.snachala_sozdayte_kirpichik": "Сначала создайте кирпичик кнопкой «➕ Создать кирпичик».",
    "bricks.module.ssylka": "Ссылка",
    "bricks.module.ssylka_proveryaetsya": "Ссылка. Бот проверит её и приведёт к единому виду.",
    "bricks.module.tri_polya_kirpichika_nazvanie_html": (
        "У кирпичика есть три поля:\n"
        "• <b>Название</b> — видно в списках и на экране вопроса.\n"
        "• <b>Обозначение</b> — код в квадратных скобках, например <code>[код]</code>, для вставки в шаблон.\n"
        "• <b>Описание</b> — подсказка автору анонса при заполнении поля."
    ),
    "bricks.module.vremya": "Время",
    "bricks.module.vremya_sobytiya_ispolzuetsya": "Время события. Бот проверит введённое время.",
    "bricks.module.vyberite_kirpichik_spiske_sprava": "Нажмите «📨» справа от нужного кирпичика.",
    "bricks.module.vybor_variantov": "Выбор из вариантов",
    "bricks.number_rules.bez_dopolnitelnyh_ogranicheniy": "Без дополнительных ограничений.",
    "bricks.number_settings.da": "да",
    "bricks.number_settings.nastroyki_chisla_tolko_celye_html": (
        "⚙️ <b>Настройки числа</b>\n\nТолько целые: <b>{integer}</b>\n"
        "Минимум: <b>{minimum}</b>\nМаксимум: <b>{maximum}</b>\n"
        "Подпись: <b>{suffix}</b>\n\n"
        "Все ограничения необязательны. Здесь вы настраиваете поле. Само число нужно будет ввести при создании анонса."
    ),
    "bricks.number_settings.ne_zadan": "не задан",
    "bricks.number_settings.ne_zadana": "не задана",
    "bricks.proposal.predlozhenie_naydeno_bolshe_vam": "Предложение не найдено или больше вам недоступно.",
    "bricks.proposal.predlozhenie_ozhidaet_resheniya": "Предложение больше не ждёт решения, поэтому отозвать его нельзя.",
    "bricks.proposal_back_label.k_kirpichikam": "◀️ К кирпичикам",
    "bricks.proposal_card.cel": "Для кого: {proposal_target_text}",
    "bricks.proposal_card.nastroyki": "Настройки: {settings_text}",
    "bricks.proposal_card.opisanie": "Описание: {proposal_description}",
    "bricks.proposal_card.otozvat": "🗑 Отозвать",
    "bricks.proposal_card.otpravleno": "Отправлено: {proposal_date}",
    "bricks.proposal_card.predlozhenie_hranit_snimok_moment": "В предложении сохранена копия кирпичика на момент отправки. Если вы измените свой кирпичик, предложение останется прежним.",
    "bricks.proposal_card.predlozhenie_kirpichika": "Предложение кирпичика",
    "bricks.proposal_card.predlozhenie_otozvano_vami_bolshe": "Вы отозвали предложение. Оно больше не ждёт решения.",
    "bricks.proposal_card.predlozhenie_ozhidaet_resheniya": "Предложение ждёт решения без ограничения по времени. Пока решение не принято, его можно отозвать.",
    "bricks.proposal_card.reshenie": "Решение: {proposal_date}",
    "bricks.proposal_card.sozdan_otdelnyy_kirpichik_celevoy": "Для выбранного места или всей системы создан отдельный кирпичик. Ваш личный кирпичик остался прежним.",
    "bricks.proposal_card.status": "Статус: {proposal_status_ui}",
    "bricks.proposal_card.tip": "Тип: {type_title}",
    "bricks.proposal_header.shag": " · шаг {step} из {proposal_steps}",
    "bricks.proposal_list.moi_predlozheniya": "Мои предложения",
    "bricks.proposal_preview.k_mestam": "◀️ К местам",
    "bricks.proposal_preview.kod_celevoy_oblasti_svoboden": "✅ Код свободен для выбранного места или системы.",
    "bricks.proposal_preview.mesto": "место «{canonical_name}»",
    "bricks.proposal_preview.mesto_naydeno_spravochnike": "Место не найдено в справочнике. Выберите другое.",
    "bricks.proposal_preview.oblast_predlozheniya_vybrana": "Не выбрано, кому предложить кирпичик. Выберите ещё раз.",
    "bricks.proposal_preview.otpravit_seychas_nelzya_kod_html": (
        "⚠️ <b>Сейчас отправить нельзя:</b> {h}.\n"
        "Бот не меняет код автоматически. Измените его в личном кирпичике или выберите другое место либо всю систему."
    ),
    "bricks.proposal_preview.vybrannyy_kirpichik_bolshe": "Выбранный кирпичик больше недоступен. Предложение с его копией не отправлено.",
    "bricks.proposal_scope.kuda_predlozhit_kirpichik": "Куда предложить кирпичик?",
    "bricks.proposal_scope.mesto": "📍 Место",
    "bricks.proposal_scope.vsya_sistema": "🌍 Вся система",
    "bricks.proposal_scope.vybrannyy_kirpichik_bolshe": "Выбранный кирпичик больше недоступен. Начните предложение заново.",
    "bricks.proposal_select_brick.snachala_sozdayte_lichnyy": "Сначала создайте свой кирпичик.",
    "bricks.proposal_select_place.vyberite_mesto": "Выберите место",
    "bricks.proposal_withdraw_confirm.otozvat": "✅ Отозвать",
    "bricks.proposal_withdraw_confirm.otozvat_predlozhenie": "Отозвать предложение?",
    "bricks.render_phase.chernovik_kirpichika_povrezhden": "Не удалось прочитать черновик кирпичика. Начните заново.",
    "bricks.render_phase.chernovik_nayden_razdel_otkryt": "Черновик не найден. Раздел открыт заново.",
    "bricks.render_phase.kirpichik_aktiven": "Кирпичик больше не активен.",
    "bricks.render_phase.kirpichik_nayden": "Кирпичик не найден.",
    "bricks.render_phase.kirpichik_nayden_bolshe_vam": "Кирпичик не найден или больше вам недоступен.",
    "bricks.render_phase.nastroyka_chisla_seychas_html": "⚙️ <b>Настройка числа</b>\n\nСейчас: <b>{current}</b>\n\n{prompt}",
    "bricks.render_phase.novyy_variant_vybora_otpravte_html": (
        "🎛 <b>Добавить вариант</b>\n\n"
        "Напишите название, например «Очно» или «Онлайн»."
    ),
    "bricks.render_phase.v_arhive_poka_net": "В архиве пока нет кирпичиков.",
    "bricks.render_phase.vvedite_maksimalnoe_chislo": "Введите максимальное число или нажмите «Назад».",
    "bricks.render_phase.vvedite_minimalnoe_chislo_nazhmite": "Введите минимальное число или нажмите «Назад».",
    "bricks.render_phase.vvedite_podpis_naprimer_chel": "Введите подпись, например «₽» или «чел.».",
    "bricks.settings.bez_ogranicheniy_buduschem_vvode": "Без ограничений. При создании анонса дату можно будет выбрать в календаре Poster.",
    "bricks.settings.bez_ogranicheniy_buduschem_vvode_2": "Без ограничений. При создании анонса бот проверит введённое время.",
    "bricks.suggest_code.moy_kirpichik": "мой_кирпичик",
    "bricks.type_select.4_vyberite_tip_kirpichika_html": "4️⃣ <b>Выберите тип кирпичика</b>",
    "bricks.type_select.seychas_vybran_html": "Сейчас выбран: <b>{type_title}</b>.",
    "bricks.type_select.tip_opredelyaet_kakoe_znachenie": "Тип определяет, что можно ввести в поле. После сохранения кирпичика изменить тип нельзя.",
    # --- Подписи кнопок ------------------------------------------------
    "buttons.admin.adres": "✏️ Адрес",
    "buttons.admin.alternativnye_nazvaniya": "📝 Альтернативные названия",
    "buttons.admin.da_odobrit": "✅ Да, одобрить",
    "buttons.admin.da_otklonit": "❌ Да, отклонить",
    "buttons.admin.da_pereklyuchit": "✅ Да, переключить",
    "buttons.admin.dobavit_nazvanie": "➕ Добавить название",
    "buttons.admin.da_udalit_foto": "🗑 Да, удалить снимок",
    "buttons.admin.foto_nomer": "🗑 Снимок {number}",
    "buttons.admin.foto_ploschadki": "Лого площадки",
    "buttons.admin.prilozhit_fayly": "📷 Приложить файлы",
    "buttons.admin.glavnoe_menyu": "🏠 В меню",
    "buttons.admin.globalnye_predlozheniya": "🌍 Глобальные предложения ({system_pending})",
    "buttons.admin.izmenit_gorod": "🏙 Изменить город",
    "buttons.admin.izmenit_nazvanie": "🏷 Изменить название",
    "buttons.admin.izmenit_emodzi": "🎨 Изменить эмодзи",
    "buttons.admin.sluchaynyy_emodzi": "🎲 Случайный эмодзи",
    "buttons.admin.kirpichiki": "🧩 Кирпичики",
    "buttons.admin.k_konfliktam": "◀️ К конфликтам",
    "buttons.admin.k_ocheredi": "◀️ К очереди",
    "buttons.admin.k_kartochke_mesta": "◀️ К карточке места",
    "buttons.admin.k_spisku_mest": "◀️ К списку мест",
    "buttons.admin.konflikty_kodov": "⚔️ Конфликты кодов",
    "buttons.admin.naznachit_administratora": "👤 Назначить администратора",
    "buttons.admin.net_nazad": "◀️ Нет, назад",
    "buttons.admin.obnovit_status": "🔄 Обновить статус",
    "buttons.admin.odobrit": "✅ Одобрить",
    "buttons.admin.opisanie": "✏️ Описание",
    "buttons.admin.otklonit": "❌ Отклонить",
    "buttons.admin.otkryt_kabinet": "🛡 Открыть кабинет",
    "buttons.admin.otmena": "❌ Отмена",
    "buttons.admin.otmena_2": "◀️ Отмена",
    "buttons.admin.otmenit_peredachu": "❌ Отменить передачу",
    "buttons.admin.peredat_adminku_2": "📤 Передать админку",
    "buttons.admin.pereimenovat_mestnyy": "✏️ Изменить код местного",
    "buttons.admin.pereklyuchitsya_globalnyy": "🌍 Переключиться на глобальный",
    "buttons.admin.podtverdit": "✅ Подтвердить",
    "buttons.admin.podtverzhdayu": "✅ Подтверждаю",
    "buttons.admin.predlozheniya_kirpichikov": "🧩 Предложения кирпичиков",
    "buttons.admin.predlozheniya_mestam": "📍 Предложения по местам ({places_pending})",
    "buttons.admin.redaktirovat_mesto": "✏️ Редактировать место",
    "buttons.admin.snyat_administratora": "🚫 Снять администратора",
    "buttons.admin.vernut_obshee_opisanie": "↩️ Общее описание",
    "buttons.admin.sistemnye_kirpichiki": "🧩 Системные кирпичики",
    "buttons.admin.svoi_opisanie": "✏️ Своё описание",
    "buttons.admin.sozdat_kirpichik": "➕ Создать кирпичик",
    "buttons.admin.sozdat_predlozhenie": "✅ Создать предложение",
    "buttons.admin.sozdat_ssylku_priglashenie": "🔗 Создать ссылку-приглашение",
    "buttons.admin.ssylka": "✏️ Ссылка",
    "buttons.admin.standartnyy_shablon": "📄 Шаблон",
    "buttons.admin.udalit": "🗑 Удалить",
    "buttons.admin.udalit_ploschadku": "Удалить площадку",
    "buttons.admin.upravlyat_administratorom": "👤 Управлять администратором",
    "buttons.admin.utverdit_poluchatelya": "✅ Утвердить получателя",
    "buttons.admin.uvedomit_poluchatelya_raz": "🔔 Уведомить получателя ещё раз",
    "buttons.admin.zamenit_administratora": "🔁 Заменить администратора",
    "buttons.bricks.bez_opisaniya": "⏭ Без описания",
    "buttons.bricks.da_arhiv": "✅ Да, в архив",
    "buttons.bricks.dobavit_opisanie": "📝 Добавить описание",
    "buttons.bricks.dobavit_variant": "➕ Добавить вариант",
    "buttons.bricks.k_kartochke": "◀️ К карточке",
    "buttons.bricks.k_oblasti": "◀️ Кому предложить",
    "buttons.bricks.k_predlozheniyam": "◀️ К предложениям",
    "buttons.bricks.k_proverke": "👁 К проверке",
    "buttons.bricks.maksimum": "Максимум: {maximum}",
    "buttons.bricks.maksimum_2": "✖️ Убрать максимум",
    "buttons.bricks.minimum": "Минимум: {minimum}",
    "buttons.bricks.minimum_2": "✖️ Убрать минимум",
    "buttons.bricks.mozhno_neskolko": "Несколько вариантов: {multiple}",
    "buttons.bricks.nastroyki": "⚙️ Настройки",
    "buttons.bricks.nazvanie": "✏️ Название",
    "buttons.bricks.oboznachenie": "🔤 Обозначение",
    "buttons.bricks.opisanie_est": "📝 Описание: есть",
    "buttons.bricks.ostavit": "✅ Оставить [{code}]",
    "buttons.bricks.otmena": "✖️ Отмена",
    "buttons.bricks.otpravit": "📨 Отправить",
    "buttons.bricks.podpis": "Подпись: {suffix}",
    "buttons.bricks.podpis_2": "✖️ Убрать подпись",
    "buttons.bricks.sohranit": "💾 Сохранить",
    "buttons.bricks.tolko_celye": "🔢 Только целые: {integer}",
    "buttons.bricks.udalit": "🗑 Удалить",
    "buttons.bricks.v_arhiv": "📦 В архив",
    "buttons.bricks.vosstanovit": "♻️ Восстановить",
    "buttons.places.da_dobavit": "✅ Да, добавить",
    "buttons.places.eto_novoe_mesto": "✅ Это новое место",
    "buttons.places.ispravit_nazvanie": "✏️ Исправить название",
    "buttons.places.k_mestam": "📍 К местам",
    "buttons.places.k_spisku": "◀️ К списку",
    "buttons.places.nayti_ploschadku": "🔎 Найти площадку",
    "buttons.places.nazad_kartochke": "◀️ Назад к карточке",
    "buttons.places.nazad_proverke": "◀️ Назад к проверке",
    "buttons.places.net_otmena": "❌ Нет, отмена",
    "buttons.places.novaya_ploschadka": "➕ Новая площадка",
    "buttons.places.otkryt_kartochku_bez_sohraneniya": "Открыть карточку без сохранения",
    "buttons.places.sohranit_alternativnoe": "💾 Сохранить как альтернативное",
    "buttons.places.vernutsya_spisku": "◀️ Вернуться к списку",
    "buttons.places.vybrat_alternativnoe_nazvanie": "🔤 Выбрать альтернативное название",
    "buttons.places.ya_admin_mesta": "🛡 Я администратор места",
    "buttons.places.public_invite": "Скопировать ссылку",
    "buttons.templates.ispravit": "✏️ Исправить",
    "buttons.templates.ispravit_tekst": "✏️ Исправить текст",
    "buttons.templates.izmenit_nazvanie": "✏️ Изменить название",
    "buttons.templates.k_redaktoru": "◀️ К редактору",
    "buttons.templates.k_shablonu": "◀️ К шаблону",
    "buttons.templates.k_vyboru_osnovy": "◀️ К выбору основы",
    "buttons.templates.kak_redaktirovat": "❔ Как редактировать",
    "buttons.templates.kirpichiki": "🧩 Кирпичики",
    "buttons.templates.obnovit_versiyu_povtorit": "🔄 Обновить версию и повторить",
    "buttons.templates.podtverdit_vosstanovlenie": "✅ Подтвердить восстановление",
    "buttons.templates.povtorit": "🔄 Повторить",
    "buttons.templates.povtorit_sohranenie": "💾 Повторить сохранение",
    "buttons.templates.prostoy_shablon": "✏️ Простой шаблон",
    "buttons.templates.pustoy": "📄 Пустой",
    "buttons.templates.rasshirennyy_shablon": "✏️ Расширенный шаблон",
    "buttons.templates.spisok_kirpichikov": "📋 Список кирпичиков",
    "buttons.templates.sozdat": "💾 Создать",
    "buttons.templates.sozdat_rasshirennuyu": "➕ Расширенная версия",
    "buttons.templates.sozdat_shablon": "➕ Создать шаблон",
    "buttons.templates.standartnyy": "📄 Стандартный",
    "buttons.templates.tekst": "✏️ Правка шаблона",
    "buttons.templates.udalit": "✅ Удалить",
    "buttons.templates.udalit_shablon": "🗑 Удалить шаблон",
    "buttons.templates.uslovnye_chasti": "🧩 Условные части",
    "buttons.templates.vklyuchit_dopolnitelnyy_shablon": "➕ Включить расширенный шаблон",
    "buttons.templates.vosstanovit_standart": "♻️ Восстановить стандарт",
    "buttons.templates.vyklyuchit_dopolnitelnyy_shablon": "Выключить расширенный шаблон",
    "buttons.wizard.chernovik_sohranen": "✅ Черновик сохранён",
    "buttons.wizard.da_udalit_vse": "🗑 Да, удалить все",
    "buttons.wizard.dopolnitelnye_kirpichiki": "➕ Дополнительные поля",
    "buttons.wizard.fotografii": "📷 Фотографии ({count_photos})",
    "buttons.wizard.foto_ploschadki": "📷 Фото площадки ({count})",
    "buttons.wizard.foto_vybor": "{mark} Снимок {number}",
    "buttons.wizard.gotovo": "✅ Готово",
    "buttons.wizard.izmenit_polya": "✏️ Изменить поля",
    "buttons.wizard.izmenit_zapros": "🔎 Изменить запрос",
    "buttons.wizard.k_spisku_chernovikov": "📝 К списку черновиков",
    "buttons.wizard.k_upravleniyu": "◀️ К управлению",
    "buttons.wizard.mesyacy": "📅 Месяцы",
    "buttons.wizard.moi_anonsy": "📝 Мои анонсы",
    "buttons.wizard.obnovit": "🔄 Обновить",
    "buttons.wizard.obzor_anonsa": "👁 Обзор анонса",
    "buttons.wizard.otpravit_etot_chat": "📨 Отправить в этот чат",
    "buttons.wizard.pokazat_vlozheniya": "👁 Показать вложения",
    "buttons.wizard.predprosmotr_foto": "👁 Предпросмотр с фото",
    "buttons.wizard.prodolzhit": "➡️ Продолжить",
    "buttons.wizard.sohranit_chernovik": "✅ Сохранить черновик",
    "buttons.wizard.sohranit_vyyti": "💾 Сохранить и выйти",
    "buttons.wizard.udalit_edinstvennoe_foto": "🗑 Удалить фото",
    "buttons.wizard.udalit_foto": "🗑 Удалить фото {value}",
    "buttons.wizard.udalit_vse_foto": "🗑 Удалить все фото",
    # Poster 2.4 P3: строка списка «Мои анонсы» — открытие|🗑 и экран
    # подтверждения удаления («Удалить» / «Отмена»).
    "buttons.wizard.udalit_anons": "🗑",
    "buttons.wizard.otmena_udaleniya": "Отмена",
    "buttons.wizard.vernutsya_redaktirovaniyu": "↩️ К редактированию",
    "buttons.wizard.vybrat_nazvanie": "🔤 Выбрать название",
    # --- Места и площадки ----------------------------------------------
    "places.admin_request.kontakt_administratora_poka_ukazan": "Контакт администратора пока не указан. Чтобы получить права на это место, обратитесь к владельцу Poster.",
    "places.admin_request.kontakt_superadministratora_poster": (
        "Контакт суперадминистратора Poster: {contact}\n\n"
        "Напишите ему и укажите название места."
    ),
    "places.admin_request.ya_admin_mesta_naznachit": (
        "🛡 Я администратор места\n\n📍 {canonical_name}\n\n"
        "Назначить вас администратором может только суперадминистратор Poster. Нажатие этой кнопки не отправляет заявку и не выдаёт права.\n"
        "\n{contact_line}"
    ),
    "places.alias_warning.nazvanie_bolshe_konfliktuet": "⚠️ Похожих названий у других мест больше нет. Подтвердите добавление названия «{pending}».",
    "places.alias_warning.pohozhee_nazvanie_u_drugogo": (
        "⚠️ У другого места есть похожее название\n\n"
        "Название «{pending}» очень похоже на «{matched_name}» у места «{canonical_name}».\n"
        "\n"
        "Возможно, это одно место. Автоматически места не объединяются. Добавить это название как альтернативное для выбранного места?"
    ),
    "places.confirmation.mesto_vybrano": "✅ Место выбрано\n\n📍 {name}",
    "places.create_place_from_state.mesto_dobavleno_ono_srazu": "✅ Место добавлено и уже доступно всем пользователям.",
    "places.create_place_from_state.mesto_dobavleno_vmeste_standart": "✅ Место и его стандартный шаблон добавлены. Место уже доступно всем пользователям.",
    "places.create_place_from_state.nazvanie_mesta_poteryano_nachni": "Не удалось найти введённое название места. Начните заново.",
    "places.create_place_from_state.ne_udalos_sozdat_mesto": "Не удалось создать место: {exc}",
    "places.create_place_from_state.ne_udalos_sozdat_mesto_2": "Из-за ошибки не удалось добавить место. Попробуйте ещё раз.",
    "places.existing_choice.vy_vybrali_suschestvuyuschee_mesto": (
        "📍 Место уже есть в справочнике\n\n{canonical_name}\n"
        "Вы ввели: «{candidate}».\n\n"
    ),
    "places.handle_alias_force.alternativnoe_nazvanie_dobavleno": "Альтернативное название добавлено и выбрано.",
    "places.handle_alias_force.ne_udalos_dobavit_nazvanie": "Из-за ошибки не удалось добавить название.",
    "places.handle_place.alternativnoe_nazvanie": "Альтернативное название",
    "places.handle_save_candidate.ne_udalos_sohranit_nazvanie": "Из-за ошибки не удалось сохранить название.",
    "places.handle_save_candidate.takoe_nazvanie_est_u": "Такое название уже есть у этого места.",
    "places.handle_save_candidate.vvedennoe_nazvanie_sohraneno": "Введённое название сохранено как альтернативное.",
    "places.manage_card.alternativnye_nazvaniya": "Альтернативные названия: {count_alternatives}",
    "places.manage_card.eto_prosmotr_spravochnika": "Здесь можно посмотреть данные места. Изменять их могут администратор места и суперадминистратор Poster.",
    "places.public.invite_title": "Создать анонс для этой площадки:",
    "places.names.kanonicheskoe": "основное",
    "places.names.nazvaniya_mesta": "🔤 Названия места\n\n📍 {canonical_name}\n\n",
    "places.names.vybrano": "выбрано",
    "places.pick_search.ploschadki_zaprosu": "🔎 Площадки по запросу: «{query}»\n\n",
    "places.render_phase.nazvanie_dobavleniya_sohranilos": "Новое название не сохранилось. Выберите его заново в карточке места.",
    "places.render_phase.novoe_nazvanie_vvedite": (
        "➕ Новое название\n\n"
        "Напишите, как ещё называют «{canonical_name}».\n\n"
        "После отправки это название станет доступно всем пользователям."
    ),
    "places.result_label.alternativnoe_nazvanie": "альтернативное название «{matched_name}»",
    "places.result_label.chastichnoe_sovpadenie": "частичное совпадение: «{matched_name}»",
    "places.result_label.chastichnoe_sovpadenie_2": "частичное совпадение (альтернативное название): «{matched_name}»",
    "places.result_label.pohozhee_nazvanie": "похожее название: «{matched_name}»",
    "places.result_label.sovpadenie_gorodu": "совпадение по городу: «{city}»",
    "places.result_label.tochnoe_nazvanie": "точное название",
    "places.result_label.tochnoe_sovpadenie": "точное совпадение",
    "places.result_label.tochnoe_sovpadenie_alternativnoe": "точное совпадение (альтернативное название «{matched_name}»)",
    # --- Служебные тексты экрана ---------------------------------------
    "screen.module.pokazano_nachalo_znacheniya_ekran": "… Здесь видно только начало: в сообщении Telegram может быть до 4096 символов. Значение сохранено полностью.",
    "screen.unknown_command.neizvestnaya_komanda_naberite_help": "Не знаю такой команды. Список доступных команд — /help.",
    # --- Шаблоны -------------------------------------------------------
    "templates.ambiguity.kirpichik": "Кирпичик",
    "templates.ambiguity.kod": "Код [{code}]",
    "templates.ambiguity.neodnoznachnyy_kirpichik": "❓ Какой кирпичик использовать?",
    "templates.ambiguity.odin_tot_zhe_kod": "У нескольких доступных кирпичиков одинаковый код. Выберите нужный: шаблон запомнит именно этот кирпичик и больше не будет выбирать его по коду.",
    "templates.brick_list.dlya_lichnogo_shablona_dostupny": "Для личного шаблона доступны системные кирпичики и ваши личные кирпичики.",
    "templates.brick_list.dlya_standartnogo_shablona": "Для стандартного шаблона доступны системные кирпичики и кирпичики этого места.",
    "templates.brick_list.dostupnye_kirpichiki": "📋 Доступные кирпичики\n\n{scope_hint}",
    "templates.brick_list.net_dostupnyh_kirpichikov": "\nНет доступных кирпичиков.",
    "templates.brick_list.vsego": "Всего: {total}.",
    "templates.build.dannye_poteryany_povtorite": "Данные сохранены. Попробуйте сохранить ещё раз. Если снова появится выбор кирпичика, выберите нужный кнопкой.",
    "templates.build.izmenenie_nevozmozhno_prava": "Изменить шаблон нельзя: у вас больше нет прав на него.",
    "templates.build.nazvanie": "Название: «{name}»",
    "templates.build.novaya_versiya_sozdana_chuzhie": "Новая версия не создана. Изменения из другого окна сохранены. Обновите версию, проверьте свой текст и подтвердите сохранение.",
    "templates.build.osnova": "Основа: {mode_title}",
    "templates.build.podtverdite_sozdanie": "Создать шаблон?",
    "templates.build.prava_izmenilis_shablon_udalen": "Ваши права изменились или шаблон удалён. Текст ниже пока сохранён в текущем сеансе, но записать его в этот шаблон уже нельзя.",
    "templates.build.predprosmotr_podtverzhdenie": "✅ Проверьте текст перед сохранением ({title})",
    "templates.build.proverte_novyy_shablon": "📄 Проверьте новый шаблон",
    "templates.build.rasshirennaya_versiya_osnova": "Расширенная версия задаёт место дополнительных кирпичиков в тексте анонса. Основа скопирована из текущего шаблона.",
    "templates.build.rasshirennyy_tekst": "Расширенный шаблон",
    "templates.build.sekciya_seychas_pusta": "Здесь пока нет текста.",
    "templates.build.shablon_bolshe_nedostupen": "⚠️ Шаблон больше недоступен",
    "templates.build.sovsem_pustoy_shablon_baza": "Шаблон нельзя сохранить совсем пустым, поэтому в заготовке есть кирпичик [название]. После создания его можно заменить или добавить другой текст.",
    "templates.build.tekst": "Шаблон",
    "templates.build.tekst_chernovik": "Текст (черновик)",
    "templates.build.vash_tekst": "Ваш текст",
    "templates.build.vash_tekst_sohranen": "Ваш текст сохранён",
    "templates.build.vtoroy_tekst_shablona_menyaetsya": "Другой вариант текста останется прежним. Новая версия шаблона появится после нажатия «Сохранить».",
    "templates.cond.brick_button": "{title}",
    "templates.cond.brick_button_done": "{title} ✓",
    "templates.cond.card_warning": "⚠️ Условия расширенного шаблона требуют перенастройки: {count}.",
    "templates.cond.custom_error_empty": "Фрагмент пустой. Отправьте часть текста шаблона с кирпичиком.",
    "templates.cond.custom_example": "Свой фрагмент: «–[поле]» — знак уйдёт вместе с пустым полем.",
    "templates.cond.custom_not_all": "Такого фрагмента нет в тексте шаблона. Проверьте символы, пробелы и переносы строк и отправьте ещё раз.",
    "templates.cond.custom_prompt": "Отправьте фрагмент текста шаблона, включающий этот кирпичик: символы, пробелы и переносы строк должны совпадать с текстом.",
    "templates.cond.delete_confirm": "Удалить условие?\n\nКирпичик: {title}\nСкрытие: {mode}",
    "templates.cond.delete_failed": "Не удалось удалить условие. Попробуйте ещё раз.",
    "templates.cond.delete_item": "🗑 Удалить условие",
    "templates.cond.delete_yes": "🗑 Удалить",
    "templates.cond.deleted_toast": "Условие удалено.",
    "templates.cond.entry_gone": "Кирпичик больше не встречается в расширенном шаблоне. Выберите другой.",
    # §17 финального задания 2026-11-08: инструкция по условным частям
    # живёт только здесь, в административном редакторе шаблона.
    "templates.cond.hint": (
        "Если кирпичик не заполнен, можно скрыть связанную с ним строку или "
        "часть текста. Выберите кирпичик и укажите, что убирать."
    ),
    "templates.cond.label": "Кирпичик: {title}",
    "templates.cond.mode_current": "{label} · выбрано",
    "templates.cond.mode_custom_button": "Скрыть свой фрагмент",
    "templates.cond.mode_custom_example": "3. Свой фрагмент: «–[поле]» — часть строки вокруг поля.",
    "templates.cond.mode_custom_short": "свой фрагмент",
    "templates.cond.mode_hint": "Один кирпичик — одно условие: выбранный вариант применится ко всем его вхождениям.",
    "templates.cond.mode_line_button": "Скрыть всю строку",
    "templates.cond.mode_line_example": "1. Вся строка: «💰 Цена: [поле]» исчезнет целиком.",
    "templates.cond.mode_line_short": "вся строка",
    "templates.cond.mode_sep_button": "Скрыть с разделителем",
    "templates.cond.mode_sep_example": "2. С разделителем: «–[поле]» — знак уйдёт вместе с полем.",
    "templates.cond.mode_sep_short": "строка с разделителем",
    "templates.cond.mode_title": "Кирпичик: {title}\n\nКак скрывать текст, когда он не заполнен?",
    "templates.cond.no_bricks": "В расширенном шаблоне нет кирпичиков: условие создать не из чего.",
    "templates.cond.proposal_unavailable": "Для этого кирпичика такой вариант не подходит. Выберите другой.",
    "templates.cond.render_failed": "Не удалось открыть условия расширенного шаблона. Попробуйте ещё раз.",
    "templates.cond.rule_gone": "Условие больше не существует.",
    "templates.cond.save_failed": "Не удалось сохранить условие. Попробуйте ещё раз.",
    "templates.cond.saved_toast": "Условие сохранено.",
    "templates.cond.status_stale": "⚠️ требует перенастройки",
    "templates.cond.template_changed": "Шаблон уже изменился в другом окне. Откройте условия расширенного шаблона заново.",
    "templates.cond.template_gone": "Шаблон не найден или больше недоступен.",
    "templates.cond.title": "🧩 Условия расширенного шаблона",
    "templates.create_choice.shablon_vyberite_nachalnoe": (
        "Шаблон «{name}»\n\nС чего начать?\n"
        "• «Стандартный» — готовый текст Poster с системными кирпичиками.\n"
        "• «Пустой» — небольшая заготовка, которую можно заполнить самостоятельно."
    ),
    "templates.create_confirm.na_osnove_standartnogo": "на основе стандартного",
    "templates.create_confirm.pustoy_shablon_minimalnaya": "пустой шаблон (минимальная заготовка)",
    "templates.create_from.nazvanie": "[название]",
    "templates.create_name.sozdanie_shablona": "➕ Создание шаблона",
    "templates.create_name.tekuschee_nazvanie": "Текущее название: «{current}»",
    "templates.create_name.vvedite_nazvanie_novogo_shablona": "Введите название нового шаблона:",
    "templates.delete_confirm.udalit_shablon_shablon_tekuschaya": (
        "🗑 Удалить шаблон?\n\nШаблон: «{display_name}»\n"
        "Текущая версия: {revision}\n\n"
        "Шаблон исчезнет из списка личных шаблонов. История и созданные анонсы останутся прежними.\n"
        "\n"
        "Если по шаблону уже создавались анонсы, удалить его нельзя: он нужен для их истории. В этом случае можно выбрать «♻️ Восстановить стандарт»."
    ),
    "templates.handle_back.sozdanie_shablona_podtverzhdeno": "Вы не подтвердили создание шаблона. Данные не сохранены.",
    "templates.handle_create_save.lichnyy_shablon_sozdan": "Личный шаблон создан.",
    "templates.handle_create_save.ne_udalos_sozdat_shablon": "Из-за временной ошибки не удалось создать шаблон. Данные сохранены. Попробуйте ещё раз.",
    "templates.handle_delete_yes.ne_udalos_udalit_shablon": "Не удалось удалить шаблон. Попробуйте ещё раз.",
    "templates.handle_delete_yes.shablon_udalen": "Шаблон удалён.",
    "templates.handle_delete_yes.shablon_udalen_2": "Шаблон уже удалён.",
    "templates.handle_delete_yes.udalenie_vypolneno_shablon": "Шаблон уже изменился в другом окне, поэтому не удалён. Проверьте текущую версию и попробуйте ещё раз.",
    "templates.handle_pick.kirpichik": "кирпичик",
    "templates.handle_pick.vybran_kirpichik_proveryaem_tekst": "Выбран кирпичик «{title}». Проверяем текст.",
    "templates.handle_refresh.versiya_obnovlena_tekst_sohranen": "Версия обновлена до {state_revision}. Ваш текст сохранён. Проверьте его и подтвердите сохранение.",
    "templates.handle_reset_yes.ne_udalos_sbrosit_shablon": "Не удалось восстановить стандартный текст шаблона. Попробуйте ещё раз.",
    "templates.handle_reset_yes.nedostatochno_prav": "Недостаточно прав.",
    "templates.handle_reset_yes.prava_shablon_bolshe_deystvuyut": "У вас больше нет прав на этот шаблон.",
    "templates.handle_reset_yes.sbros_vypolnen": "Стандартный текст не восстановлен.",
    "templates.handle_reset_yes.sbros_vypolnen_shablon_izmenilsya": "Шаблон уже изменился в другом окне. Стандартный текст не восстановлен. Проверьте текущую версию и попробуйте ещё раз.",
    "templates.handle_reset_yes.shablon_bolshe_suschestvuet": "Этого шаблона больше нет.",
    "templates.handle_reset_yes.shablon_sbroshen_vstroennomu": "Восстановлен стандартный текст Poster. Текущая версия: {revision}.",
    "templates.handle_reset_yes.shablon_sovpadaet_vstroennym": "В шаблоне уже стандартный текст Poster. Новая версия не нужна.",
    "templates.handle_save.ne_udalos_sohranit": "Не удалось сохранить.",
    "templates.handle_save.ne_udalos_sohranit_odnovremennoy": "Данные сохранялись одновременно в нескольких окнах. Не удалось сохранить ваши изменения. Попробуйте ещё раз.",
    "templates.handle_save.ne_udalos_sohranit_vremennoy": "Из-за временной ошибки не удалось сохранить шаблон. Ваш текст сохранён. Попробуйте ещё раз.",
    "templates.handle_save.prava_izmenenie_shablona_bolshe": "У вас больше нет прав менять этот шаблон.",
    "templates.handle_save.shablon_bolshe_suschestvuet": "Этого шаблона больше нет. Изменения не сохранены.",
    "templates.handle_save.shablon_izmenilsya_drugom_okne": "Шаблон уже изменился в другом окне. Ваш текст сохранён отдельно. Изменения из другого окна не перезаписаны.",
    "templates.handle_save.soderzhimoe_izmenilos_novaya": "Текст остался прежним. Новая версия не создана.",
    "templates.handle_save.sohraneno_versii": "Сохранено в версии {revision}.",
    "templates.handle_save.tekst_proshel_proverku": "Текст не прошёл проверку.",
    "templates.card.extended_on": "Расширенный шаблон включён.",
    "templates.card.simple_html": "<b>Простой шаблон</b>",
    "templates.card.title": "📄 Шаблон — {place_name}",
    "templates.edit.current": "Текущий текст:",
    "templates.edit.instruction": (
        "Пришлите новый текст шаблона целиком. Кирпичики пишутся в "
        "квадратных скобках, например [дата]."
    ),
    "templates.edit.title": "✏️ Правка шаблона",
    "templates.edit.title_extended": "✏️ Правка расширенного шаблона",
    # Пример §7.5: ровно тот синтаксис, который понимает template_parser.
    "templates.help.example": "**[название]**\n\n[дата], [время_начала]\n\n[описание]",
    "templates.help.formats": (
        "Жирный: **текст**. Курсив: *текст*. Ссылка: {фраза}(ссылка) или "
        "Текст(https://example.com). Звёздочки, фигурные и круглые скобки — "
        "техническая структура шаблона; чтобы показать такой символ буквально, "
        "поставьте перед ним обратный слэш: \\*, \\{. Жирный, курсив и ссылки, "
        "отправленные из Telegram, сохраняются."
    ),
    "templates.help.intro": (
        "Напишите анонс так, как он должен выглядеть. Вместо информации, "
        "которая меняется от мероприятия к мероприятию, используйте кирпичики."
    ),
    "templates.help.substitution": "Бот заменит кирпичики ответами организатора.",
    "templates.help.title": "Как редактировать шаблон",
    "templates.hub.moi_shablony_u_poka": (
        "📄 Мои шаблоны\n\n"
        "Личных шаблонов пока нет. Шаблон задаёт вид текста анонса. Один шаблон можно использовать для разных мест."
    ),
    "templates.hub.moi_shablony_vsego": "📄 Мои шаблоны\n\nВсего: {total}.",
    "templates.module.rasshirennogo_teksta": "расширенного шаблона",
    "templates.module.shablon_nedostupen": "Шаблон недоступен.",
    "templates.module.shablon_nelzya_udalit_nemu": "По этому шаблону уже создавались анонсы. Удалить его нельзя: он нужен для их истории. Можно изменить шаблон или восстановить стандартный текст Poster.",
    "templates.module.tekst_prinyat_ispravte_ego": "Текст не принят. Исправьте его и отправьте целиком.",
    "templates.module.teksta": "текста",
    "templates.pick.sozdat_lichnomu_shablonu_u": (
        "📝 Создать по личному шаблону\n\n"
        "Личных шаблонов пока нет. Шаблон задаёт вид текста анонса и подходит для разных площадок.\n"
        "\nСоздайте шаблон, чтобы сразу начать по нему анонс."
    ),
    "templates.pick.vsego_shablonov": "Всего шаблонов: {total}.",
    "templates.pick.vyberite_shablon_anons_nachnetsya": "Нажмите на шаблон, чтобы сразу начать анонс. Чтобы изменить шаблон, нажмите «✏️» рядом с названием.",
    "templates.render_phase.chernovik_shablona_povrezhden": "Не удалось прочитать черновик шаблона. Раздел открыт заново.",
    "templates.render_phase.ne_udalos_zagruzit_razdel": (
        "⚠️ Не удалось открыть шаблоны.\n\n"
        "Черновик сохранён. Попробуйте ещё раз или вернитесь в меню."
    ),
    "templates.render_phase.razdel_otkryt_zanovo": "Раздел открыт заново.",
    "templates.render_phase.shablon_izmenilsya_drugom_okne": "Шаблон изменился в другом окне. Ваш текст сохранён отдельно. Чтобы записать его в шаблон, потребуется обновить версию.",
    "templates.render_phase.shablon_izmenilsya_drugom_okne_2": "Шаблон уже изменился в другом окне. Ваш текст не записан.",
    "templates.render_phase.shablon_izmenilsya_drugom_okne_3": "Шаблон уже изменился в другом окне. Ваш выбор кирпичика не сохранён.",
    "templates.render_phase.shablon_nayden_bolshe_nedostupen": "Шаблон не найден или больше недоступен.",
    "templates.render_phase.sohranenie_bylo_podtverzhdeno": "Сохранение не подтверждено. Проверьте текст и попробуйте ещё раз.",
    "templates.render_phase.sozdanie_bylo_podtverzhdeno": "Создание не подтверждено. Проверьте, появился ли шаблон в списке. Если нет, попробуйте ещё раз.",
    "templates.render_phase.udalenie_bylo_podtverzhdeno": "Удаление не подтверждено. Проверьте список и попробуйте ещё раз.",
    "templates.reset_confirm.lichnogo_shablona": "личного шаблона",
    "templates.reset_confirm.standartnogo_shablona_mesta": "стандартного шаблона места",
    "templates.reset_confirm.vosstanovit_standart_shablon": (
        "♻️ Восстановить стандарт?\n\nШаблон: «{display_name}»\n"
        "Текущая версия: {revision}\n\n"
        "Содержимое {kind_title} заменится стандартным текстом Poster. Появится новая версия. История версий, сохранённые копии и черновики анонсов останутся прежними."
    ),
    "templates.section_error.povtorite_popytku": "Попробуйте ещё раз.",
    "templates.validate_and_show.ne_udalos_proverit_tekst": "Из-за временной ошибки не удалось проверить текст. Черновик сохранён. Попробуйте ещё раз.",
    "templates.validate_and_show.neizvestnye_kirpichiki_proverte": "Не найдены кирпичики: {codes}. Проверьте их коды в списке «Доступные кирпичики» или исправьте текст.",
    "templates.validate_and_show.shablon_dostupen_tolko": "Шаблон доступен только администратору места.",
    "templates.validate_and_show.shablon_izmenilsya_drugom_okne": "Шаблон уже изменился в другом окне. Ваш текст не записан в шаблон. Обновите версию и проверьте текст ещё раз.",
    "templates.value_block.pusto": "— пусто —",
    "templates.value_block.tolko_probely": "— только пробелы —",
    # --- Конструктор анонса --------------------------------------------
    "wizard.add_extra.kirpichik_dobavlen": "Не удалось добавить поле.",
    "wizard.apply.upravlenie_ne_vosstanovleno": "Анонс доставлен, но не удалось восстановить управление. Откройте его заново.",
    "wizard.rich_transition.notice": "ℹ️ Пост автоматически переведён в расширенный формат.",
    "wizard.add_extra.kirpichik_dobavlen_zadayte": "Поле добавлено. Заполните его или пропустите.",
    "wizard.build.pusto": "пусто",
    "wizard.build.znachenie": "{number}. {title}: {shown}",
    "wizard.build.znachenie_zadano": "не заполнено",
    "wizard.close_wizard.konstruktor_anonsa_zakryt": "Создание анонса закрыто. Черновик сохранён — его можно продолжить в «📂 Мои анонсы».",
    "wizard.draft_display_name.anons": "Анонс",
    "wizard.draft_display_name.anons_lichnomu_shablonu": "Анонс по личному шаблону",
    # 2.5.4 §6: заголовок мероприятия в «Мои анонсы» и простое состояние
    # записи (технические статусы публикации пользователю не показываются).
    "wizard.draft_title.bez_nazvaniya": "Без названия",
    "wizard.draft_status_label.gotov": "готов",
    "wizard.draft_status_label.chastichno_otpravlen": "частично отправлен",
    "wizard.draft_status_label.gotovyy_anons_otpravlen": "готовый анонс отправлен",
    "wizard.draft_status_label.oshibka_otpravki": "ошибка отправки",
    "wizard.draft_status_label.otpravka": "отправка",
    "wizard.extra_value.position_from_template": "Значение появится в месте, которое задано расширенной версией шаблона.",
    "wizard.finish_and_deliver.eta_versiya_anonsa_otpravlena": "✅ Эта версия анонса уже отправлена.",
    "wizard.finish_and_deliver.zapolnite_polya_poprobuyte_snova": "{reason}. Заполните поля и попробуйте ещё раз.",
    "wizard.handle.vyberite_deystvie_knopkami_ekrane": "Выберите действие кнопками на экране.",
    "wizard.handle_choice.vybor_sohranen_mozhno_otmetit": "Выбор сохранён. При желании отметьте ещё варианты.",
    "wizard.handle_choice.znachenie_dopolnitelnogo": "Дополнительное поле заполнено.",
    "wizard.handle_extras_callback.udalen_kirpichik": "Поле «{title}» удалено.",
    "wizard.handle_extras_callback.znachenie_dopolnitelnogo": "Дополнительное поле пропущено.",
    "wizard.handle_extras_callback.znachenie_ostavleno": (
        "Значение поля «{title}» оставлено как есть."
    ),
    "wizard.handle_photo.fotografii_dobavlyayutsya_etape": "Фото можно добавить на экране обзора анонса. Пока закончите отвечать на вопросы. Анонс и ваши ответы сохранены.",
    "wizard.handle_photo.ne_udalos_prochitat_fotografiyu": "Не удалось прочитать фотографию.",
    "wizard.handle_photo.otpravka_nachata_novye_fotografii": "Анонс уже отправляется, поэтому новые фото пока не принимаются. Данные анонса и ход отправки сохранены.",
    "wizard.handle_place_search.vvedite_nepustoy_zapros": "Напишите, что нужно найти.",
    "wizard.handle_preview_callback.anons_ostanetsya_bez_vlozheniy": "📷 Анонс будет без вложений.",
    "wizard.handle_preview_callback.chernovik_sohranen_anons_chat": "✅ Черновик сохранён. Анонс в чат не отправлялся.",
    "wizard.handle_preview_callback.foto_udaleno": "Фото не удалено: {exc}",
    "wizard.handle_preview_callback.foto_udaleno_chtoby_zamenit": "✅ Фото удалено. Чтобы заменить его, добавьте новое.",
    "wizard.handle_preview_callback.foto_udaleny": "Фото не удалены: {exc}",
    "wizard.handle_preview_callback.otpravte_odnu_fotografiyu_albom": "Отправьте фото или альбом. Анонс начнёт собираться, когда все отправленные вместе фото будут получены.",
    "wizard.handle_preview_callback.publikaciya_nachinalas_mozhno": "↩️ Отправка ещё не началась. Можно изменить поля, дополнительные поля или фото.",
    "wizard.handle_preview_callback.vse_fotografii_udaleny": "✅ Все фотографии удалены.",
    "wizard.handle_unknown_command.konstruktor_anonsa_aktiven": "Сейчас вы создаёте анонс. Используйте кнопки под сообщением. Чтобы закрыть анонс и оставить черновик, отправьте /cancel.",
    "wizard.home.anonsov_poka_net_nachnite": "Анонсов пока нет. Чтобы создать первый, нажмите «📝 Создать анонс».",
    "wizard.home.na_etoy_stranice_anonsov": "На этой странице анонсов нет.",
    "wizard.home.nezavershennye_anonsy_mozhno": (
        "Черновик можно продолжить с того же шага. Готовые анонсы остаются в истории, даже когда вы создаёте новые.\n"
        "\n"
        "Готовый анонс приходит отдельным сообщением в этот личный чат. В каналы и другим людям бот его не отправляет."
    ),
    # ТЗ §13.1/§14: пороги 4096/1024 больше не отказ — содержимое длиннее
    # уходит Rich Message. Отказ теперь только о вместимости расширенного
    # формата; {detail} — конкретная причина превышения.
    "wizard.length_refusal.not_pomeschaetsya": (
        "⚠️ Не отправлено: анонс не помещается даже в расширенный формат "
        "Telegram. {detail} Ваши данные сохранены."
    ),
    # 2.5.4 §3.3: различие «с фото / без фото» потеряло смысл вместе с
    # лимитами подписи — причина отказа одна и та же. Ключ сохранён ради
    # совместимости каталога, формулировка совпадает с общей.
    "wizard.length_refusal.not_pomeschaetsya_bez_foto": (
        "⚠️ Не отправлено: анонс не помещается даже в расширенный формат "
        "Telegram. {detail} Ваши данные сохранены."
    ),
    # 2.5.4 §3 / ТЗ §14: правка поля ДОСТАВЛЕННОГО анонса. Новая версия не
    # доставлена (не помещается даже в Rich Message), но значение остаётся
    # в незавершённой правке: следующее подходящее значение заменит его.
    # Про фотографии не упоминаем — их может не быть.
    "wizard.length_refusal.edit_not_applied": (
        "⚠️ Анонс не обновлён: он не помещается даже в расширенный формат "
        "Telegram. {detail}\n\n"
        "Введённый текст сохранён как незавершённая правка. Пришлите текст "
        "короче — он заменит её, и анонс обновится. «Отменить» вернёт прежнее "
        "значение."
    ),
    "wizard.length_refusal.edit_hint": "⏳ Ожидаю текст короче",
    "wizard.length_refusal.edit_cancel": "Отменить",
    "wizard.home.vashi_anonsy": "Ваши анонсы:",
    "wizard.home.podtverdite_udalenie_anonsa": (
        "🗑 Удалить анонс «{name}» ({status})?\n\n"
        "Запись исчезнет из списка. Отправленный в чат анонс и сообщения "
        "бота остаются как есть."
    ),
    "wizard.module.chernovik_sohranen_no_izmeneniya": "⚠️ Черновик сохранён, но обновить анонс в чате не удалось. Внесите изменение ещё раз или нажмите «Повторить отправку», когда эта кнопка появится.",
    "wizard.module.dop_polya": "доп. поля",
    "wizard.module.lichnyy": "личный",
    "wizard.module.mesto": "место",
    "wizard.module.obzor": "обзор",
    "wizard.module.opublikovan": "опубликован",
    "wizard.module.shablon": "шаблон",
    "wizard.module.sistemnyy": "системный",
    "wizard.module.voprosy": "вопросы",
    "wizard.place_card.adres": "Адрес: {address}",
    "wizard.place_card.alternativnoe": " (альтернативное)",
    "wizard.place_card.gorod": "Город: {city}",
    "wizard.place_card.izvestnye_adres_ssylka_budut": "Адрес и ссылка из справочника добавятся автоматически. Вводить их ещё раз не нужно.",
    "wizard.place_card.kanonicheskoe": " (основное)",
    "wizard.place_card.nazvanie": "Название: {canonical_name}",
    "wizard.place_card.nazvaniya": "Названия:",
    "wizard.place_card.proverte_mesto": "📍 Проверьте место",
    "wizard.place_card.ssylka": "Ссылка: {url}",
    "wizard.place_hub.shag_1_vyberite_mesto": (
        "📍 Шаг 1. Выберите место\n\n"
        "Поиск работает по основным и альтернативным названиям. Добавить новое место на этом экране нельзя."
    ),
    "wizard.place_lines.mesto": "Место: {name}",
    "wizard.preview_block.anons_poka_gotov": "⚠️ Анонс пока не готов.",
    "wizard.preview_block.chernovoy_fragment_anons_gotov": "Часть черновика — анонс ещё не готов:",
    "wizard.preview_block.chto_zapolnit_mozhno_takzhe": "Нужно заполнить: {titles}{suffix}. При желании можно заполнить и другие поля шаблона.",
    "wizard.preview_block.predprosmotr": "📄 Предпросмотр:",
    "wizard.preview_block.predprosmotr_sokraschen_polnye": "Здесь показана часть текста. Полный текст сохранён в черновике.",
    "wizard.preview_summary_lines.adres": "Адрес: {place_address}",
    "wizard.preview_summary_lines.dopolnitelnye_kirpichiki": "Дополнительные поля:",
    "wizard.preview_summary_lines.fotografii_otdelnye_vlozheniya": "Фото: {count_photos}. Они добавляются отдельно и не входят в шаблон.",
    "wizard.preview_summary_lines.gorod": "Город: {place_city}",
    "wizard.preview_summary_lines.i": "…и ещё {value}.",
    "wizard.preview_summary_lines.i_poley": "…и ещё {value} полей.",
    "wizard.preview_summary_lines.i_znacheniy": "…и ещё {value} значений.",
    "wizard.preview_summary_lines.iz_spravochnika": "• {title}: {short} (из справочника)",
    "wizard.preview_summary_lines.ne_zapolneny": "Не заполнены:",
    "wizard.preview_summary_lines.propuschennye_polya": "Пропущенные поля:",
    "wizard.preview_summary_lines.shablon": "Шаблон: {preview_template_name}",
    "wizard.preview_summary_lines.ssylka": "Ссылка: {place_url}",
    "wizard.preview_summary_lines.versiya_snimka": "Сохранённая версия шаблона: {source_template_version}.",
    "wizard.preview_summary_lines.zapolnennye_znacheniya": "Заполненные поля:",
    "wizard.preview_summary_lines.zapolnennyh_znacheniy_poka_net": "Пока нет заполненных полей.",
    "wizard.preview_summary_lines.znachenie": "значение: {h}",
    "wizard.preview_summary_lines.znachenie_propuscheno": "значение пропущено",
    "wizard.preview_template_name.ne_vybran": "не выбран",
    "wizard.reject_choice.vyberite_variant_knopkoy_tekstovyy": "Нажмите кнопку с нужным вариантом. Ответ текстом здесь не принимается.",
    "wizard.render_all_places.vsego_stranica": "Всего: {total}. Страница {value}.",
    "wizard.render_calendar_month.vyberite_den": "📅 {format_month}\n\nВыберите день:",
    "wizard.render_calendar_months.dlya_vybora_mesyaca_net": "В календаре нет доступных дат. Напишите дату текстом.",
    "wizard.render_calendar_months.vyberite_mesyac": "📅 Выберите месяц:",
    "wizard.render_calendar_range_days.k_bystrym_datam": "◀️ К быстрым датам",
    "wizard.render_calendar_range_days.vyberite_datu": "📅 {format_range}\n\nВыберите дату:",
    "wizard.render_photos.chtoby_zamenit_foto_udalite": "Чтобы заменить фото, удалите его и добавьте новое.",
    "wizard.render_photos.dobavleno_foto_neobyazatelny": "Добавлено фото: {total}. Они необязательны, отправляются отдельными вложениями и не входят в шаблон.",
    "wizard.render_photos.foto_dobavleno": "{number}. Фото добавлено",
    "wizard.render_photos.fotografiy_poka_net_anons": "Фото пока нет. Анонс придёт без вложений.",
    "wizard.render_photos.mozhno_otpravit_odinochnye_snimki": "Отправляйте фото по одному или альбомами, можно несколько раз подряд. Фото с одинаковым идентификатором Telegram повторно не добавляются.",
    "wizard.render_photos.otpravka_nachata_kollekciya": "⚠️ Анонс уже отправляется. Пока добавлять и удалять фото нельзя.",
    "wizard.render_photos.stranica": "Страница {value} из {pages}:",
    "wizard.render_photos.udalit_vse_fotografii_etogo": "Удалить все фото из этого анонса? Текст и заполненные поля останутся прежними.",
    "wizard.render_place_card.mesto_bolshe_dostupno": "Место больше недоступно.",
    "wizard.render_place_names.alt": " (альт.)",
    "wizard.render_place_names.mesto": "Место: {canonical_name}",
    "wizard.render_place_names.nazvanie_mesta": "🔤 Название места",
    "wizard.render_place_names.vyberite_kanonicheskoe": "Выберите основное или альтернативное название. Новое место при этом не создаётся.",
    "wizard.render_preview.chernovik_sohranen_otpravlennyy": "✅ Черновик сохранён. Отправленный анонс не менялся.",
    "wizard.render_preview_error.obzor_anonsa_udalos_sobrat": (
        "👁 Обзор анонса\n\n⚠️ Не удалось собрать текст для просмотра.\n\n"
        "Причина: {reason}\n\n"
        "Исправьте основные или дополнительные поля и обновите обзор. Черновик сохранён, данные на месте."
    ),
    "wizard.render_private_chat.dannye_fotografii_sohraneny": "Данные и фотографии сохранены в черновике.",
    "wizard.render_private_chat.gotovyy_anons_otpravlen": "⚠️ Готовый анонс не отправлен",
    "wizard.render_publish_status.anons_otpravlen_chastichno": "⚠️ Анонс отправлен частично. Сообщения, доставку которых Telegram подтвердил, повторно не отправятся. Можно дослать оставшиеся.",
    "wizard.render_publish_status.doslat_ostavsheesya": "🔁 Дослать оставшееся",
    "wizard.render_publish_status.fotografiy": "Фотографий: {count_publication_photos}.",
    "wizard.render_publish_status.otpravka_gotovogo_anonsa_etot": "📨 Отправка готового анонса в этот чат",
    "wizard.render_publish_status.otpravka_zavershena_vozmozhno": "⏳ Отправка не завершена. Возможно, бот перезапустился. При продолжении будут использованы текст и фото на момент начала отправки. Уже выполненные шаги не начнутся заново.",
    "wizard.render_publish_status.podtverzhdeno_operaciy": "Подтверждено шагов отправки: {min} из {total}.",
    "wizard.render_publish_status.povtorit_otpravku": "🔁 Повторить отправку",
    "wizard.render_publish_status.prichina": "Причина: {publication_error}",
    "wizard.render_publish_status.prodolzhit_otpravku": "🔄 Продолжить отправку",
    "wizard.render_publish_status.sohranennogo_progressa_net_pervay": "Ход отправки не сохранился. До сбоя Telegram мог принять первое сообщение. При повторной отправке оно может появиться дважды.",
    "wizard.render_publish_status.tekst_znacheniya_kirpichikov": "Для отправки сохранены текст, заполненные поля и фото на момент её начала. Если Telegram принял последнюю часть, но подтверждение не пришло, повторная отправка может создать дубль. Это ограничение Telegram. Ссылки на сообщения с подтверждённой доставкой сохранены.",
    "wizard.render_publish_status.telegram_podtverdil_otpravku_ni": "❌ Telegram не подтвердил ни одного шага отправки. Подтверждения доставки нет.",
    "wizard.render_publish_status.v_chate_ostaetsya_proshlaya": "Предыдущая версия анонса остаётся в чате, пока доставка новой версии не будет подтверждена полностью.",
    "wizard.render_question_manager.polya_anonsa": "🧩 Поля анонса",
    "wizard.render_question_manager.vyberite_pole_chtoby_izmenit": "Выберите поле, которое хотите заполнить или изменить. Необязательные поля можно пропустить.",
    "wizard.render_search_prompt.poisk_mesta_otpravte_nazvanie": (
        "🔎 Поиск места\n\n"
        "Отправьте название или его часть одним сообщением. Поиск работает по основным и альтернативным названиям."
    ),
    "wizard.render_search_results.naydeno_mest": "Найдено мест: {total}.",
    "wizard.render_search_results.nichego_naydeno_izmenite_zapros": "Ничего не найдено. Измените запрос или посмотрите все места.",
    "wizard.render_search_results.rezultaty_poiska": "🔎 Результаты поиска",
    "wizard.render_search_results.sovpadenie": "• {title} — совпадение: {matched_name}",
    "wizard.render_search_results.zapros": "Запрос: {query}",
    "wizard.render_template.lichnye_shablony": "Личные шаблоны:",
    "wizard.render_template.ne_nastroen": "• не настроен",
    "wizard.render_template.net_lichnyh_shablonov": "• нет личных шаблонов",
    "wizard.render_template.shablon_fiksiruetsya_nezavisimym": "Для анонса сохраняется отдельная копия шаблона. Заменить её другим шаблоном позже нельзя.",
    "wizard.render_template.shag_2_vyberite_shablon": "🧩 Шаг 2. Выберите шаблон",
    "wizard.render_template.standartnyy_shablon_mesta": "Стандартный шаблон места:",
    "wizard.resume_current.chernovik_nayden_bolshe_nedostupen": "Черновик не найден или больше недоступен.",
    "wizard.run_announcement.anons_otpravlen_etot_chat": "✅ Анонс отправлен в этот чат. Можно изменить данные.",
    "wizard.run_announcement.otpravku_udalos_podtverdit": "❌ Отправку не удалось подтвердить. Проверьте статус.",
    "wizard.run_announcement.telegram_podtverdil_otpravku_no": "⚠️ Telegram подтвердил отправку, но статус не сохранился. Сначала обновите экран и проверьте его, затем решайте, нужно ли отправлять повторно.",
    "wizard.save_calendar_day.data_sohranena": "Дата {raw} сохранена.",
    "wizard.save_calendar_day.eta_data_vne_dopustimogo": "Эту дату выбрать нельзя: она вне разрешённого периода. Выберите другую.",
    "wizard.save_extra_value.kirpichik_bolshe_nedostupen": "Кирпичик больше недоступен.",
    "wizard.save_extra_value.znachenie_sohraneno_anons_obnovlen": "Значение сохранено, анонс обновлён в чате.",
    "wizard.select_template.etot_shablon_nedostupen_vyberite": "Этот шаблон недоступен. Выберите шаблон из списка.",
    "wizard.selected_template.bez_teksta": "без текста",
    "wizard.selected_template.lichnyy_shablon": "Личный шаблон",
    "wizard.selected_template.standartnyy": "стандартный",
    "wizard.selected_template.standartnyy_shablon_mesta": "Стандартный шаблон места",
    "wizard.selected_template.vybrannyy_shablon_tip_versiya": (
        "🧩 Выбран шаблон: {name}\n"
        "Тип: {kind}. Сохранённая версия: {source_template_version}.\n"
        "Тексты: {part}. Разных кирпичиков: {count_brick_ids}.\n\n"
        "Копия шаблона сохранена для этого анонса. Изменения исходного шаблона на него не повлияют. Выбрать другой шаблон для этого анонса уже нельзя."
    ),
    "wizard.show_media_preview.anons_gotov": "анонс не готов",
    "wizard.show_media_preview.ne_udalos_pokazat_predprosmotr": "Не удалось показать предпросмотр. Данные сохранены.",
    "wizard.show_media_preview.ne_udalos_sobrat_predprosmotr": "Не удалось собрать предпросмотр: {exc}",
    "wizard.show_media_preview.otpravlen_vremennyy_predprosmotr": "👁 Выше — временный предпросмотр. Это ещё не отправленный анонс. Предпросмотр будет удалён после отправки анонса или изменения фото.",
    "wizard.show_media_preview.predprosmotr_nedostupen": "Предпросмотр недоступен: {reason}",
    "wizard.show_media_preview.v_anonse_net_fotografiy": "В анонсе нет фотографий.",
    "wizard.template_description.obychnyy": "обычный",
    "wizard.template_description.rasshirennyy": "расширенный",
    "wizard.template_description.tekst_kirpichikov": "{kind} текст; кирпичиков: {count}",
    # --- Конструктор анонса --------------------------------------------
    "wizard.place_card.ne_ukazan": "не указан",
    "wizard.preview_summary_lines.ne_ukazana": "не указана",
    # --- Администрирование: места, передачи, конфликты кодов -----------
    "admin.assign_results.naydeno": "Найдено: {total}.\n\n",
    "admin.assign_results.naydeno_pokazany_pervye_utochnite": "Найдено: {total}. Показаны первые {count_users}. Уточните запрос.\n\n",
    "admin.build.adres": "\n\nАдрес: {address}",
    "admin.build.gorod": "\n\nГород: {city}",
    "admin.build.ssylka": "\n\nСсылка: {url}",
    "admin.conflict_card.zadacha_reshena_istoriya_sohranena": "\n\n✅ Задача решена. История сохранена.",
    "admin.conflicts_list.aktivnyh_zadach": "\n\nНерешённых задач: {count_conflicts}.",
    "admin.conflicts_list.aktivnyh_zadach_net": "\n\n✅ Нерешённых задач нет.",
    "admin.handle_transfer_approve.lichnoe_uvedomlenie_dostavleno": " Уведомление не доставлено. Получатель может снова открыть ссылку. Также можно нажать «Уведомить получателя ещё раз».",
    "admin.notify_proposal_author.novyy_kirpichik": "\nНовый кирпичик: #{brick_id}.",
    "admin.notify_proposal_author.prichina": "\nПричина: {decision_note}",
    "admin.notify_proposal_author.status_dostupen_razdele_moi": "\n\nПосмотреть статус можно в «Мои кирпичики» → «Мои предложения».",
    "admin.place.administrator_naznachen": "\n\nАдминистратор: не назначен.",
    "admin.place_admins.upravlenie_administratorom": (
        "👤 Управление администратором\n\n📍 {canonical_name}"
    ),
    "admin.place.administrator_naznachen_2": "\n\nАдминистратор: {user_label}\nНазначен: {date_label}",
    "admin.place.aktivnye_zadachi_konfliktov_kodov": (
        "\n\n"
        "⚔️ Нерешённых конфликтов кодов: {open_conflicts}. Перед изменением связей с шаблоном нужно решить, какой кирпичик использовать: местный или глобальный."
    ),
    "admin.place.esche": "\nЕщё {value}.",
    "admin.place.peredacha_administracii": (
        "\n\n"
        "📨 Передача прав: {transfer_status_label}. Действует до: {transfer_expiry_label}."
    ),
    "admin.place.redaktirovanie_nazvaniya": (
        "\n\n"
        "Здесь можно изменить название, альтернативные названия, город, адрес и ссылку места."
    ),
    "admin.places.administrator": "{index}. {canonical_name}\n   Администратор: {admin_line}\n",
    "admin.proposal_admin_list.avtor_oblast_otpravleno_html": (
        "\n{index}. <b>{title}</b> <code>[{code}]</code>\n"
        "   Автор: {author_label}\n"
        "   Для кого: {proposal_target_label}\n"
        "   Отправлено: {date_label}\n"
    ),
    "admin.proposal_admin_list.ozhidayuschih_predlozheniy_net": (
        "\n\n"
        "Пока нет предложений, которые ждут решения. Отозванные и рассмотренные предложения в этом списке не показываются."
    ),
    "admin.transfer_outgoing.dostavka_uvedomleniya_poluchatelyu": " Доставку уведомления получателю подтвердить не удалось.",
    "admin.transfer_outgoing.odnorazovaya_ssylka_priglashenie": (
        "\n\n🔗 Одноразовая ссылка-приглашение:\n{invite_url}\n\n"
        "Сохраните ссылку: она показывается только один раз, и восстановить её из базы нельзя. Если потеряете ссылку, отмените предложение и создайте новое."
    ),
    "admin.transfer_outgoing.ozhidaetsya_vashe_utverzhdenie": "\n\nПроверьте кандидата и утвердите его как получателя.",
    "admin.transfer_outgoing.poluchatel": "Получатель: {transfer_user_label}\n",
    "admin.transfer_outgoing.poluchatel_izvesten_no_podtverdil": (
        "\n\n"
        "Получатель определён, но ещё не подтвердил передачу. Права остаются у вас."
    ),
    "admin.transfer_outgoing.prava_ostayutsya_u_podtverzhdeniya": "\n\nПрава остаются у вас, пока получатель не подтвердит передачу.",
    "admin.transfer_outgoing.ssylka_priglashenie_byla_pokazana": (
        "\n\n"
        "Ссылка-приглашение показывается только один раз — при создании. Восстановить её нельзя. Если ссылка потеряна, отмените предложение и создайте новое."
    ),
    "admin.transfer_outgoing.ssylku_otkryl_peredacha_prav": (
        "Ссылку открыл: {transfer_user_label}\n\n"
        "Права пока не переданы. Проверьте, что это нужный человек, и утвердите его как получателя."
    ),
    "admin.transfer_outgoing.ssylku_poka_nikto_otkryl": (
        "\n"
        "Ссылку ещё никто не открыл. Отправьте её получателю: бот не может первым написать человеку, который ещё им не пользовался."
    ),
    "admin.transfer_outgoing.username_priglashenii": "Имя пользователя в приглашении: @{h}\n",
    "admin.user_label.postoyannyy_telegram_user_id": "\nПостоянный ID Telegram: {telegram_user_id}",
    "admin.validate_edit_input.pohozhih_mest": " Похожих мест: {count_conflicts}.",
    # --- Кирпичики -----------------------------------------------------
    "bricks.build.tip_redaktirovanii_menyaetsya": "\n\nИзменить тип этого кирпичика нельзя.",
    "bricks.proposal_list.vy_otpravlyali_predlozheniy": (
        "\n\n"
        "Вы пока не отправляли предложения. Откройте «🧩 Кирпичики» и нажмите «📨» рядом с нужным кирпичиком."
    ),
    "bricks.proposal_list.vy_otpravlyali_predlozheniy_2": (
        "\n\n"
        "Вы пока не отправляли предложения. Создайте кирпичик кнопкой «➕ Создать кирпичик» в разделе «Мои кирпичики». После этого его можно предложить для места или всей системы."
    ),
    "bricks.proposal_select_place.v_spravochnike_poka_net": "\n\nВ справочнике пока нет мест. Вернитесь назад и выберите «Вся система».",
    # --- Места и площадки ----------------------------------------------
    "places.alias_warning.pohozhih_mest": "\n\nПохожих мест: {count_conflicts}.",
    "places.card.esche_otkroyte_vybrat": "\nДругих названий: {value}. Откройте «Выбрать альтернативное название».",
    "places.existing_choice.mozhno_sohranit_vvedennoe_nazvanie": "Можно добавить введённое название как альтернативное для этого места. После вашего подтверждения оно сразу станет доступно всем пользователям.",
    "places.existing_choice.vvedennoe_nazvanie_sovpadaet": "Такое название у места уже есть. Добавлять его ещё раз не нужно.",
    # --- Администрирование: места, передачи, конфликты кодов -----------
    "admin.handle_conflict.vvedite_drugoy_kod": " Введите другой код.",
    "admin.handle_transfer_approve.nelzya_utverdit_samogo_sebya": "Нельзя утвердить самого себя.",
    "admin.handle_transfer_approve.poluchatel_utverzhden_2": "Получатель уже утверждён.",
    "admin.handle_transfer_approve.predlozhenie_nedeystvitelno": "Предложение недействительно: администратор изменился.",
    "admin.handle_transfer_approve.sostoyanie_izmenilos_obnovite": "Данные изменились. Обновите экран.",
    "admin.handle_transfer_approve.srok_predlozheniya_istek": "Срок предложения истёк.",
    "admin.handle_transfer_approve.ssylku_nikto_otkryl": "Ссылку ещё никто не открыл.",
    "admin.handle_transfer_approve.utverdit_poluchatelya_mozhet_tol": "Утвердить получателя может только отправитель предложения.",
    "admin.handle_transfer_cancel.otmenit_peredachu_mozhet_tolko": "Отменить передачу может только отправитель предложения.",
    "admin.handle_transfer_cancel.peredacha_otmenena": "Передача уже отменена.",
    "admin.handle_transfer_cancel.peredacha_podtverzhdena_mozhet_by": "Передача уже подтверждена. Отменить её нельзя.",
    "admin.handle_transfer_cancel.poluchatel_otklonil_predlozhenie": "Получатель уже отклонил предложение.",
    "admin.handle_transfer_cancel.predlozhenie_nedeystvitelno": "Предложение уже недействительно: администратор изменился.",
    "admin.handle_transfer_cancel.srok_predlozheniya_istek": "Срок предложения уже истёк.",
    "admin.place.alternativnye_nazvaniya": "\n\nАльтернативные названия:\n",
    "admin.validate_edit_input.nazvanie_mesta": "Название места",
    # --- Кирпичики -----------------------------------------------------
    "bricks.build.nazvanie_kirpichika_html": "✏️ <b>Название кирпичика</b>\n\n",
    "bricks.build.nazvanie_oboznachenie_tip_opisanie_html": (
        "\n\nНазвание: <b>{title}</b>\n"
        "Обозначение: <code>[{code}]</code>\nТип: {type_title}\n"
        "Описание: {description}\nНастройки: {settings_text}\n"
        "Для кого: {target}\n\n{availability_text}\n\n"
        "После отправки в предложении сохранится копия кирпичика. Даже если вы измените свой кирпичик или уберёте его в архив, предложение останется прежним. При отправке сам кирпичик не копируется в другое место и не меняет связей с шаблонами."
    ),
    "bricks.build.vvedite_novoe_chelovekochitaemoe": (
        "\n\n"
        "Введите новое название для списков и экрана вопроса. Оно может совпадать с названиями других кирпичиков: различать их помогает код."
    ),
    "bricks.choice_settings.mozhno_vybrat_neskolko_html": "\n\nМожно выбрать несколько: <b>{multiple}</b>.\n{hint}",
    "bricks.choice_settings.varianty_vybora_html": "🎛 <b>Варианты выбора</b>\n",
    "bricks.handle_brick.vvedite_drugoe_oboznachenie": " Введите другое обозначение.",
    "bricks.proposal_list.zdes_hranitsya_istoriya_vashih": (
        "\n\n"
        "Здесь собрана история ваших предложений. У предложений нет срока действия. Пока администратор не принял решение, их можно отозвать."
    ),
    "bricks.proposal_scope.kirpichik_oboznachenie_vyberite_html": (
        "\n\nКирпичик: <b>{title}</b>\n"
        "Обозначение: <code>[{code}]</code>\n\n"
        "Кому предложить кирпичик?\n"
        "• Месту — решение примет его администратор или суперадминистратор.\n"
        "• Всей системе — решение примет только суперадминистратор.\n\n"
        "Новое место автоматически не создаётся."
    ),
    "bricks.proposal_select_place.kirpichik_vyberite_mesto_html": (
        "\n\nКирпичик: <b>{title}</b> <code>[{code}]</code>\n\n"
        "Выберите место из справочника. Создать новое место на этом экране нельзя."
    ),
    "bricks.proposal_withdraw_confirm.nazvanie_oboznachenie_ce_html": (
        "\n\nНазвание: {title}\nОбозначение: <code>[{code}]</code>\n"
        "Для кого: {proposal_target_text}\n\n"
        "После отзыва одобрить предложение уже нельзя. Ваш личный кирпичик останется прежним. Позже можно будет отправить новое предложение."
    ),
    # --- Места и площадки ----------------------------------------------
    "places.confirmation.scenariy_vybora_mesta_zavershen": (
        "\n\n"
        "Выбор места завершён. Место запомнено только для текущего выбора, в черновик анонса оно не записано."
    ),
    # --- Шаблоны -------------------------------------------------------
    "templates.build.yavno_vybrany_kirpichiki": "Вы выбрали кирпичики: ",
    "templates.clip.soobschenie_sokrascheno": "\n… Здесь показана часть сообщения. Подробности — в журнале.",
    "templates.error_header.ne_udalos_sohranit_izmeneniya": "⚠️ Не удалось сохранить изменения",
    "templates.error_header.ne_udalos_sohranit_odnovremennoy": "⚠️ Не удалось сохранить: данные менялись одновременно",
    "templates.error_header.neizvestnyy_kirpichik": "⚠️ Неизвестный кирпичик",
    "templates.error_header.net_prav_izmenenie_shablona": "⚠️ Нет прав на изменение шаблона",
    "templates.error_header.shablon_izmenilsya_drugom_okne": "⚠️ Шаблон изменился в другом окне",
    "templates.error_header.sintaksicheskaya_oshibka": "⚠️ Ошибка в записи шаблона",
    "templates.error_header.tekst_proshel_proverku": "⚠️ Текст не прошёл проверку",
    "templates.error_header.tekst_sohranen": "⚠️ Текст не сохранён",
    # --- Конструктор анонса --------------------------------------------
    "wizard.draft_status_label.chernovik": "черновик",
    # --- Дополнения H4: сообщения валидации (экраны и плашки)
    "admin.validate_edit_input.adres_uzhe_takoy": "Этот адрес уже указан. Чтобы удалить его, нажмите «🗑» рядом с адресом в меню редактирования.",
    "admin.validate_edit_input.gorod_uzhe_takoy": "Этот город уже указан. Удалить город нельзя, но можно указать другой.",
    "admin.validate_edit_input.ssylka_uzhe_takaya": "Эта ссылка уже указана. Чтобы удалить её, нажмите «🗑» рядом со ссылкой в меню редактирования.",
    "admin.validate_edit_input.nazvanie_uzhe_kanonicheskoe": "Это уже основное название места. Введите другое.",
    "admin.validate_edit_input.nazvanie_uzhe_izmeneno_udaleno": "Другой администратор уже изменил или удалил это название. Вернитесь к списку названий.",
    "admin.validate_edit_input.takoe_nazvanie_uzhe_est_u": "Такое название уже есть у этого места: «{name}». Введите другое.",
    "bricks.parse_number.vvedite_chislo": "Введите число.",
    "bricks.parse_number.eto_ne_chislo_vvedite": "Это не число. Введите число без лишних символов.",
    "bricks.parse_number.chislo_konechnym": "Нужно конечное число. Бесконечность и NaN не подходят.",
    "bricks.parse_number.chislo_slishkom": "Число слишком велико.",
    "bricks.number_settings.podpis_ne_mozhet_byt": "Введите подпись или нажмите «✖️ Убрать подпись» в настройках, чтобы удалить её.",
    "bricks.choice_settings.variant_ne_mozhet_byt": "Напишите название варианта. Оно не должно быть пустым.",
    "bricks.choice_settings.takoy_variant_uzhe_est": "Такой вариант уже есть.",
    "bricks.proposal_preview.kod_uzhe_zanyat_celevoy": "код уже занят для выбранного места или системы",
    "templates.value_block.otsutstvuet": "— нет —",
    # --- Подписи календаря (дни недели и месяцы)
    "calendar.weekday.pn": "пн",
    "calendar.weekday.vt": "вт",
    "calendar.weekday.sr": "ср",
    "calendar.weekday.cht": "чт",
    "calendar.weekday.pt": "пт",
    "calendar.weekday.sb": "сб",
    "calendar.weekday.vs": "вс",
    "calendar.month.yanvar": "Январь",
    "calendar.month.fevral": "Февраль",
    "calendar.month.mart": "Март",
    "calendar.month.aprel": "Апрель",
    "calendar.month.may": "Май",
    "calendar.month.iyun": "Июнь",
    "calendar.month.iyul": "Июль",
    "calendar.month.avgust": "Август",
    "calendar.month.sentyabr": "Сентябрь",
    "calendar.month.oktyabr": "Октябрь",
    "calendar.month.noyabr": "Ноябрь",
    "calendar.month.dekabr": "Декабрь",
    # --- Репорт (Poster 2.5.5, этап C) ---------------------------------
    # Команда /report: экраны формы, уведомление суперадминистраторам и
    # просмотр репорта разработчиком. Раздел в уведомлении — короткая
    # подпись технического кода экрана (`main`, `wizard`, `places`, ...).
    "commands.new_anounce": "Создать анонс",
    "commands.menu": "Главное меню",
    "report.command.description": "Сообщить о проблеме",
    "report.screen.start": (
        "Что-то багануло или сделано некрасиво? Хотите отправить репорт?"
    ),
    "report.screen.text": (
        "Опишите ваши действия, что случилось и что вы ожидали, что должно было случиться."
    ),
    "report.screen.confirm": (
        "Текст сохранён. Вместе с ним разработчику будут отправлены последние логи "
        "и ваше имя пользователя, чтобы при необходимости связаться с вами."
    ),
    "report.screen.sent": "Репорт отправлен. Спасибо!",
    "report.screen.stale": "Форма репорта устарела. Начните заново: /report.",
    "report.screen.sending": "Репорт уже отправляется. Дождитесь результата.",
    "report.screen.empty": "Репорт не может быть пустым. Опишите, что случилось.",
    "report.screen.too_long": (
        "Текст репорта слишком длинный. Сократите его до {limit} символов."
    ),
    "report.screen.save_failed": (
        "Не удалось сохранить репорт. Попробуйте отправить его ещё раз."
    ),
    "report.events.empty": "События за последний час отсутствуют.",
    "report.notification.header": "🛠 Новый репорт",
    "report.notification.author": "От: {author_label}",
    "report.notification.section": "Раздел: {screen_label}",
    "report.view.title": "Репорт №{report_id}",
    "report.view.author": "Автор: {author_label} (ID {author_user_id})",
    "report.view.section": "Раздел: {screen_label}",
    "report.view.created": "Создан: {created_at}",
    "report.view.body": "Текст:\n{body}",
    "report.view.missing": "Репорт не найден.",
    "report.section.main": "главное меню",
    "report.section.wizard": "конструктор анонса",
    "report.section.places": "места",
    "report.section.places_manage": "управление площадками",
    "report.section.templates": "шаблоны",
    "report.section.bricks": "кирпичики",
    "report.section.admin": "администрирование",
    "buttons.report.cancel": "Отмена",
    "buttons.report.compose": "Составить репорт",
    "buttons.report.send": "Отправить репорт",
    "buttons.report.view": "Посмотреть",
    # --- Репорты: раздел администрирования (Poster 2.5.5, этап D) -------
    # Список активных и архив, карточка, ответ разработчика. Тексты
    # админ-раздела отделены от текстов формы /report (этап C), чтобы
    # правка одного сценария не меняла другой.
    "admin.reports.title": "🛠 Репорты",
    "admin.reports.active_total": "Активных репортов: {total}",
    "admin.reports.intro": "Выберите репорт, чтобы прочитать его и ответить автору.",
    "admin.reports.empty": "Активных репортов нет.",
    "admin.reports.card_title": "Репорт №{report_id}",
    "admin.reports.author": "Автор: {author_label} (ID {author_user_id})",
    "admin.reports.section": "Раздел: {screen_label}",
    "admin.reports.created": "Создан: {created_at}",
    "admin.reports.body": "Текст:\n{body}",
    "admin.reports.missing": "Репорт не найден.",
    "admin.reports.already_closed": "Репорт уже закрыт: ответ отправлен в другом окне.",
    "admin.reports.reply_prompt": "Напишите ответ пользователю.",
    "admin.reports.reply_prompt_change": (
        "Напишите новый ответ пользователю. Предыдущий текст сохранён, пока вы не пришлёте новый."
    ),
    "admin.reports.reply_empty": "Ответ не может быть пустым. Напишите текст ответа.",
    "admin.reports.reply_preview": "Предпросмотр ответа:\n\n{reply}",
    "admin.reports.reply_preview_hint": (
        "Проверьте текст: он будет отправлен автору репорта."
    ),
    "admin.reports.reply_sent": "Ответ отправлен пользователю, репорт закрыт.",
    "admin.reports.reply_failed": (
        "Не удалось отправить ответ. Репорт остаётся активным — попробуйте ещё раз."
    ),
    "admin.reports.user_reply": "Спасибо за репорт! Ответ разработчика:\n\n{reply}",
    "admin.reports.archive_title": "🗄 Архив репортов",
    "admin.reports.archive_total": "Закрытых репортов: {total}",
    "admin.reports.archive_empty": "В архиве пока нет репортов.",
    "admin.reports.reply_label": "Ответ разработчика:\n{reply}",
    "admin.reports.reply_missing": "Ответ не сохранён.",
    "admin.reports.closed": "Закрыт: {closed_at}",
    "buttons.reports.open": "🛠 Репорты",
    "buttons.reports.counter": "Активных: {count}",
    "buttons.reports.item": "{screen_label} — {author_label}",
    "buttons.reports.archive": "🗄 Архив",
    "buttons.reports.resolved": "✅ Решено",
    "buttons.reports.reply_cancel": "Отмена",
    "buttons.reports.reply_change": "✏️ Изменить",
    "buttons.reports.reply_send": "📤 Отправить",
    "buttons.reports.cabinet": "🏠 В меню кабинета",
    # --- справочники кураторов и подвалов (2.6 B2) --------------------------
    "catalogs.curators.title": "📝 Кураторы",
    "catalogs.curators.empty": "Кураторов пока нет.",
    "catalogs.curators.archive_title": "🗄 Кураторы: архив",
    "catalogs.curators.archive_empty": "В архиве кураторов пока нет.",
    "catalogs.curators.archive_confirm": "Отправить куратора «{value}» в архив?",
    "catalogs.footers.title": "📝 Подвалы",
    "catalogs.footers.empty": "Подвалов пока нет.",
    "catalogs.footers.archive_title": "🗄 Подвалы: архив",
    "catalogs.footers.archive_empty": "В архиве подвалов пока нет.",
    "catalogs.footers.archive_confirm": "Отправить подвал «{value}» в архив?",
    "catalogs.curator.add_prompt": (
        "Пришлите контакт куратора: @ник, ссылку или текст с гиперссылкой."
    ),
    "catalogs.curator.edit_prompt": "Пришлите новый контакт куратора.",
    "catalogs.footer.text_prompt": (
        "Напишите постоянное напоминание для гостей: как найти площадку, "
        "куда задонатить, нужна ли сменная обувь или что-то ещё."
    ),
    "catalogs.footer.name_prompt": (
        "Придумайте название, по которому организаторы смогут быстро "
        "находить это напоминание."
    ),
    "catalogs.footer.text_edit_prompt": "Пришлите новый текст подвала.",
    "catalogs.footer.name_edit_prompt": "Напишите новое название подвала.",
    "catalogs.footer.card_html": "<b>{name}</b>\n\n{text}",
    "catalogs.denied": "У вас нет доступа к этому справочнику.",
    "catalogs.stale": "Кнопка устарела. Откройте раздел заново.",
    "catalogs.errors.empty_curator": (
        "Контакт куратора не может быть пустым. Пришлите контакт."
    ),
    "catalogs.errors.empty_footer_text": (
        "Текст подвала не может быть пустым. Напишите текст."
    ),
    "catalogs.errors.empty_footer_name": (
        "Название подвала не может быть пустым. Напишите название."
    ),
    "catalogs.errors.footer_name_long": (
        "Название подвала слишком длинное: максимум {limit} символов."
    ),
    "catalogs.errors.footer_name_taken": (
        "Подвал с таким названием уже есть. Напишите другое название."
    ),
    "catalogs.errors.save_failed": ("Не удалось сохранить запись. Попробуйте ещё раз."),
    "buttons.catalogs.open_curators": "📝 Кураторы",
    "buttons.catalogs.open_footers": "📝 Подвалы",
    "buttons.catalogs.add_curator": "➕ Добавить куратора",
    "buttons.catalogs.add_footer": "➕ Добавить подвал",
    "buttons.catalogs.archive": "🗄 Архив",
    "buttons.catalogs.cancel": "❌ Отмена",
    "buttons.catalogs.delete": "🗑",
    "buttons.catalogs.edit": "✏️ Редактировать",
    "buttons.catalogs.edit_text": "✏️ Изменить текст",
    "buttons.catalogs.edit_name": "✏️ Изменить название",
    "buttons.catalogs.restore": "♻️ Восстановить",
    "buttons.catalogs.to_archive": "📦 В архив",
    # --- Этап C (§9–10.3): выбор куратора/подвала в конструкторе -----------
    "wizard.catalog.curator_choose": "Выберите куратора или пришлите его контакт.",
    "wizard.catalog.curator_choose_other": "Выберите куратора или пришлите другой контакт.",
    "wizard.catalog.no_curators_place": "Списка кураторов нет.",
    "wizard.catalog.no_curators_place_hint": "Попросите админа места их внести",
    "wizard.catalog.no_curators_personal": "Списка кураторов нет.",
    "wizard.catalog.no_curators_personal_hint": "Пополните свой список кураторов",
    "wizard.catalog.footer_choose": "Выберите напоминание, которое появится внизу анонса.",
    "wizard.catalog.footer_choose_other": (
        "Выберите другой подвал или удалите текущий."
    ),
    "wizard.catalog.no_footers_place": "Списка подвалов нет.",
    "wizard.catalog.no_footers_place_hint": "Попросите админа места их внести",
    "wizard.catalog.no_footers_personal": "Списка подвалов нет.",
    "wizard.catalog.no_footers_personal_hint": "Пополните свой список подвалов",
    "wizard.catalog.footer_delete_confirm": "Удалить подвал?",
    "wizard.catalog.footer_selected": "Выбран подвал: {name}.",
    "wizard.catalog.footer_deleted": "Подвал убран из анонса.",
    "wizard.catalog.curator_selected": "Куратор выбран.",
    "buttons.wizard.catalog_delete": "Удалить",
    "buttons.wizard.catalog_cancel": "Отмена",
}


@dataclass(frozen=True)
class TextsReport:
    """Итог чтения и проверки YAML-каталога (для логов и CLI-проверки)."""

    path: Path
    ok: bool
    used_defaults: bool
    keys: int
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def summary(self) -> str:
        state = "ok" if self.ok else "invalid"
        source = "defaults" if self.used_defaults else "yaml"
        return (
            f"ui_texts: {state}, source={source}, keys={self.keys}, "
            f"errors={len(self.errors)}, warnings={len(self.warnings)}, "
            f"path={self.path}"
        )


def texts_path() -> Path:
    """Путь к каталогу: `UI_TEXTS_PATH` или `config/ui_texts.yaml`."""
    raw = os.getenv(PATH_ENV_VARIABLE)
    if raw and raw.strip():
        return Path(raw.strip()).expanduser()
    return DEFAULT_TEXTS_PATH


def _flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    """
    Плоский вид YAML: вложенные разделы → ключи через точку.

    Строковые ключи с точкой принимаются и в самом YAML: редактору так
    проще искать строку. Не-словари на верхнем уровне отбрасываются — это
    ошибка формата, её ловит вызывающая проверка.
    """
    flat: dict[str, Any] = {}
    if not isinstance(data, dict):
        return flat
    for key, value in data.items():
        name = str(key) if prefix == "" else f"{prefix}.{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, name))
        else:
            flat[name] = value
    return flat


def _placeholders(template: str) -> set[str]:
    """Имена переменных, которые шаблон обязан получить при подстановке."""
    return set(PLACEHOLDER_RE.findall(template))


def _render(template: str, values: dict[str, str]) -> tuple[str, list[str]]:
    """Подставляет значения и возвращает (текст, список отсутствующих имён)."""
    missing: list[str] = []

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in values:
            return values[name]
        missing.append(name)
        return ""

    return PLACEHOLDER_RE.sub(replace, template), missing


def validate_texts(
    data: Any, *, path: Path | None = None
) -> tuple[dict[str, str], TextsReport]:
    """
    Проверяет разобранный YAML и возвращает (каталог, отчёт).

    Ошибки формата/обязательных ключей/переменных → `ok=False` и пустой
    каталог: вызывающий слой берёт `DEFAULTS` целиком, а не смесь файла и
    дефолтов (иначе интерфейс стал бы непредсказуемым).
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(data, dict):
        errors.append("корень файла должен быть словарём разделов")
        return {}, TextsReport(
            path=path or texts_path(),
            ok=False,
            used_defaults=True,
            keys=0,
            errors=tuple(errors),
        )
    flat = _flatten(data)
    values: dict[str, str] = {}
    for key, value in flat.items():
        if not isinstance(value, str):
            errors.append(f"{key}: значение должно быть строкой")
            continue
        if key not in DEFAULTS:
            warnings.append(f"{key}: неизвестный ключ — строка не используется")
            continue
        expected = _placeholders(DEFAULTS[key])
        actual = _placeholders(value)
        if actual != expected:
            errors.append(
                f"{key}: переменные {sorted(actual)} не совпадают с дефолтом "
                f"{sorted(expected)}"
            )
            continue
        values[key] = value
    for key in sorted(REQUIRED_KEYS):
        if key not in values:
            missing_in_file = key not in flat
            if missing_in_file:
                errors.append(f"{key}: обязательный ключ отсутствует")
    for key in sorted(DEFAULTS):
        if key not in values and key not in flat:
            warnings.append(f"{key}: ключа нет в файле — используется дефолт")
    report = TextsReport(
        path=path or texts_path(),
        ok=not errors,
        used_defaults=bool(errors),
        keys=len(values) if not errors else len(DEFAULTS),
        errors=tuple(errors),
        warnings=tuple(warnings),
    )
    return ({} if errors else values), report


def _load(path: Path) -> tuple[dict[str, str], TextsReport]:
    """Читает файл и проверяет его; любая проблема → дефолты и отчёт."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        report = TextsReport(
            path=path,
            ok=False,
            used_defaults=True,
            keys=len(DEFAULTS),
            errors=("файл каталога не найден",),
        )
        return dict(DEFAULTS), report
    except UnicodeDecodeError as exc:
        # Файл сохранён не в UTF-8 (типичный «ANSI» редактора) или обрезан
        # посередине символа. Без этой ветки импорт модуля падал бы
        # UnicodeDecodeError вместе с errors.py и всеми handlers — бот не
        # стартовал бы вовсе. Считаем файл невалидным: дефолты + CRITICAL.
        report = TextsReport(
            path=path,
            ok=False,
            used_defaults=True,
            keys=len(DEFAULTS),
            errors=(
                "не удалось прочитать файл каталога: кодировка должна быть "
                f"UTF-8 (байт {exc.start}: {exc.reason})",
            ),
        )
        return dict(DEFAULTS), report
    except OSError as exc:
        report = TextsReport(
            path=path,
            ok=False,
            used_defaults=True,
            keys=len(DEFAULTS),
            errors=(f"файл каталога не читается: {exc}",),
        )
        return dict(DEFAULTS), report
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        report = TextsReport(
            path=path,
            ok=False,
            used_defaults=True,
            keys=len(DEFAULTS),
            errors=(f"синтаксис YAML: {exc}",),
        )
        return dict(DEFAULTS), report
    values, report = validate_texts(data, path=path)
    if not report.ok:
        return dict(DEFAULTS), report
    catalog = dict(DEFAULTS)
    catalog.update(values)
    return catalog, report


# Текущий каталог. Перезагружается только через reload_texts(): горячего
# релоада по изменению файла нет — владелец перезапускает службу.
_catalog: dict[str, str] = {}
_last_report: TextsReport | None = None


def _initial_load() -> None:
    """Загрузка при импорте: бот не должен запускаться без каталога."""
    global _catalog, _last_report
    _catalog, _last_report = _load(texts_path())
    if _last_report.ok:
        logger.info("Каталог текстов интерфейса загружен: %s", _last_report.summary())
        for warning in _last_report.warnings:
            logger.warning("ui_texts: %s", warning)
        return
    # CRITICAL — владелец должен увидеть причину в логах: бот работает на
    # вшитых дефолтах, правки YAML не применены.
    logger.critical(
        "Каталог текстов интерфейса невалиден (%s) — используются вшитые "
        "дефолты. %s",
        _last_report.path,
        "; ".join(_last_report.errors),
    )


def reload_texts(path: Path | str | None = None) -> TextsReport:
    """
    Перечитывает каталог (явная перезагрузка, без слежения за файлом).

    `path` — для тестов и нестандартного развёртывания. Возвращает отчёт
    проверки; при ошибке каталог целиком заменяется дефолтами.
    """
    global _catalog, _last_report
    target = Path(path) if path is not None else texts_path()
    _catalog, _last_report = _load(target)
    if _last_report.ok:
        logger.info("Каталог текстов перечитан: %s", _last_report.summary())
        for warning in _last_report.warnings:
            logger.warning("ui_texts: %s", warning)
    else:
        logger.critical(
            "Каталог текстов интерфейса невалиден (%s) — используются вшитые "
            "дефолты. %s",
            _last_report.path,
            "; ".join(_last_report.errors),
        )
    return _last_report


def last_report() -> TextsReport:
    """Отчёт последней загрузки (для диагностики и CLI)."""
    if _last_report is None:
        return TextsReport(
            path=texts_path(),
            ok=False,
            used_defaults=True,
            keys=len(DEFAULTS),
            errors=("каталог ещё не загружен",),
        )
    return _last_report


def texts() -> dict[str, str]:
    """Копия действующего каталога (изменение копии ни на что не влияет)."""
    return dict(_catalog)


def _lookup(key: str) -> tuple[str, bool]:
    """
    Шаблон и признак доверенной разметки для ключа.

    Неизвестный ключ — ошибка разработчика: в лог ERROR, наружу пустая
    строка. Каталог и дефолты синхронны, поэтому в рабочем коде такого быть
    не должно (это ловит тест каталога).
    """
    template = _catalog.get(key)
    if template is None:
        template = DEFAULTS.get(key)
        if template is None:
            logger.error("ui_texts: неизвестный ключ текста %r", key)
            return "", False
    return template, key.endswith("_html")


def tr(key: str, **values: object) -> str:
    """
    Текст интерфейса по ключу с безопасной подстановкой.

    - значения экранируются (`html.escape`), поэтому `<b>` из данных
      пользователя остаётся текстом;
    - сам шаблон используется как разметка ТОЛЬКО для ключей `*_html`;
    - нет обязательной переменной или шаблон испорчен → ERROR в лог и
      безопасный текст: вшитый дефолт этой же строки.
    """
    template, is_markup = _lookup(key)
    if not template:
        return ""
    if not is_markup:
        template = escape_html(template)
    prepared = {
        name: escape_html("" if value is None else str(value))
        for name, value in values.items()
    }
    text, missing = _render(template, prepared)
    if not missing:
        return text
    logger.error(
        "ui_texts: для ключа %r не переданы переменные %s — показан дефолт",
        key,
        ", ".join(sorted(set(missing))),
    )
    fallback = DEFAULTS.get(key, template)
    if not is_markup:
        fallback = escape_html(fallback)
    return _render(fallback, prepared)[0]


def tr_safe(key: str, **values: object) -> str:
    """
    Подстановка значений, УЖЕ прошедших allow-list (SafeHtml), без экранирования.

    Единственный штатный случай — сохранённое форматирование поля анонса
    (`stored_value_html`): повторное экранирование показало бы `&lt;b&gt;`
    вместо жирного текста. Для нового кода использовать `tr`: здесь
    безопасность значения — ответственность вызывающего слоя.
    """
    template, _is_markup = _lookup(key)
    if not template:
        return ""
    prepared = {
        name: "" if value is None else str(value) for name, value in values.items()
    }
    text, missing = _render(template, prepared)
    if not missing:
        return text
    logger.error(
        "ui_texts: для ключа %r не переданы переменные %s",
        key,
        ", ".join(sorted(set(missing))),
    )
    return _render(DEFAULTS.get(key, template), prepared)[0]


def tr_plain(key: str, **values: object) -> str:
    """
    Текст для PLAIN-контекста без HTML: подписи inline-кнопок.

    Telegram не разбирает разметку в подписи кнопки (`InlineKeyboardButton`
    всегда plain-текст), поэтому экранировать значения здесь не нужно: иначе
    автор увидел бы `&lt;u&gt;` вместо `<u>` из названия своего кирпичика.
    Шаблон, как и в `tr`, экранируется для обычных ключей — разметку в
    подпись кнопки редактор каталога тоже не внедрит. Для тел сообщений
    (HTML) использовать `tr`: там экранирование обязательно.
    """
    template, is_markup = _lookup(key)
    if not template:
        return ""
    if not is_markup:
        template = escape_html(template)
    prepared = {
        name: "" if value is None else str(value) for name, value in values.items()
    }
    text, missing = _render(template, prepared)
    if not missing:
        return text
    logger.error(
        "ui_texts: для ключа %r не переданы переменные %s — показан дефолт",
        key,
        ", ".join(sorted(set(missing))),
    )
    fallback = DEFAULTS.get(key, template)
    if not is_markup:
        fallback = escape_html(fallback)
    return _render(fallback, prepared)[0]


def text_blocks(blocks: Iterable[object]) -> list[str]:
    """
    Непустые блоки экрана: пустая строка каталога не создаёт разрыв.

    Каталог — канон текстов, и владелец вправе оставить строку пустой
    (`wizard.question.missing`, `wizard.extras.intro`). Раньше такой блок
    попадал в `join` как обычный
    элемент и давал пустую строку-разделитель или двойной перевод строки.
    Экраны собираются через эту функцию и `join_blocks`, а не через
    `str.join` напрямую.
    """
    result: list[str] = []
    for block in blocks:
        text = "" if block is None else str(block)
        if text.strip():
            result.append(text)
    return result


def join_blocks(blocks: Iterable[object], *, separator: str = "\n\n") -> str:
    """
    Склеивает блоки экрана, пропуская пустые строки каталога.

    Единственный штатный способ собрать экран из нескольких текстов
    каталога: пустой текст просто исчезает, вместе со своим разделителем.
    """
    return separator.join(text_blocks(blocks))


_initial_load()


def main() -> int:
    """
    CLI-проверка каталога: `.venv/bin/python -m utils.ui_texts`.

    Код возврата 0 — файл валиден, 1 — есть ошибки (подробности в stdout).
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    report = reload_texts()
    print(report.summary())
    for error in report.errors:
        print(f"ERROR: {error}")
    for warning in report.warnings:
        print(f"WARNING: {warning}")
    return 0 if report.ok else 1


if __name__ == "__main__":  # pragma: no cover — ручная проверка файла
    raise SystemExit(main())

# tests/integration_harness.py
"""
Интеграционный каркас Stage 9.

Тесты проходят через НАСТОЯЩИЙ Application.process_update со всей цепочкой
регистрации из bot.build_application(): ConversationHandler, глобальные
команды, устаревшие кнопки, обработчик ошибок. Подменяются ТОЛЬКО внешние
границы:

- Telegram API → FakeBot (записывает вызовы, сеть недоступна);
- база данных → временный SQLite-файл (пользовательский post_bot.db
  не затрагивается вообще);
- часы → frozen_today() для относительных дат Stage 8 (utils.parsers).

Модуль НЕ начинается с «test» — unittest discover его не исполняет;
он используется только из test_stage9_*.py.
"""

import asyncio
import functools
import json
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Coroutine, TypeVar

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

try:
    from telegram import (
        CallbackQuery,
        Chat,
        Document,
        Message,
        MessageEntity,
        PhotoSize,
        Update,
        User,
    )
    from telegram.error import BadRequest
    from telegram.ext import ConversationHandler

    import admin_state as admin_state_module
    import announcement_controls as announcement_controls_module
    import bot as bot_module
    import brick_state as brick_state_module
    import delivery as delivery_module
    import errors as errors_module
    import handlers.admin as admin_module
    import handlers.announcement_panel as announcement_panel_module
    import handlers.announcement_wizard as announcement_wizard_module
    import handlers.bricks as bricks_module
    import handlers.catalogs as catalogs_module
    import handlers.main_menu as main_menu_module
    import handlers.place_invite as place_invite_module
    import handlers.places as places_module
    import handlers.report as report_module
    import handlers.templates as templates_module
    import handlers.user_tracking as user_tracking_module
    import handlers.wizard_live as wizard_live_module
    import handlers.wizard_photos as wizard_photos_module
    import place_state as place_state_module
    import template_state as template_state_module
    import utils.parsers as parsers_module
    import utils.screen as screen_module
    from base import Base
    from migrations import run_migrations
    from models import UserState

    HARNESS_IMPORT_ERROR = None
except Exception as e:  # noqa: BLE001 — причина попадает в сообщение пропуска
    HARNESS_IMPORT_ERROR = str(e)


# Общие параметры «личного чата» однопользовательского бота
DEFAULT_CHAT_ID = 777
DEFAULT_USER_ID = 7

# Дата сообщений-фикстур (на разборы не влияет — только для объекта Message)
FIXTURE_DATE = datetime(2026, 1, 1, 12, 0)


class FakeBot:
    """
    Заглушка Telegram Bot: записывает все API-вызовы, сеть недоступна.

    - записи хранятся в self.calls в порядке вызовов;
    - fail_types — типы вызовов, падающие RuntimeError (имитация сбоя
      Telegram API для проверки устойчивости диалога);
    - errors_by_type — тип вызова -> исключение, которое БУДЕТ брошено
      (например BadRequest «Message to edit not found» для проверки
      восстановления экрана);
    - fail_after — тип вызова -> сколько ЕЩЁ успешных вызовов этого типа
      разрешено, после чего все падают (сбой посередине: частичная
      доставка длинного поста или превью из нескольких частей);
    - send_* возвращают фиктивные Message с растущим message_id — так
      продукт запоминает id экрана/превью (как от настоящего Telegram);
    - edit_message_text реалистично отвечает «message is not modified»,
      когда текст и клавиатура НЕ изменились (настоящий Telegram в этом
      случае бросает BadRequest — Stage 16: «повторная отрисовка не
      изменила сообщение» не должна выглядеть как успех);
    - атрибута defaults нет намеренно: Message.reply_text проверяет его
      через hasattr и без него корректно обходится.
    """

    id = 999888777
    username = "stage9_fake_bot"
    is_bot = True
    first_name = "Тест-бот"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_types: set[str] = set()
        self.errors_by_type: dict[str, Exception] = {}
        # kind -> разрешено ещё N успешных вызовов, далее все падают
        self.fail_after: dict[str, int] = {}
        self._next_message_id = 100
        # (chat_id, message_id) -> (вид содержимого, текст-подпись, подпись
        # клавиатуры): реализм Telegram. Вид — "text" или "caption", потому
        # что настоящий Bot API не даёт править подпись у текстового
        # сообщения и текст у сообщения с подписью.
        self._message_content: dict[tuple[int, int], tuple[str, Any, Any]] = {}
        # id(запись вызова) -> фактические message_id созданных сообщений.
        # Нужно тестам, которые проверяют порядок сообщений (U2b): сами
        # записи `calls` не содержат id, а он важен как инвариант чата.
        self.call_message_ids: dict[int, tuple[int, ...]] = {}
        # Poster 2.5 §61: Rich Message учитывается ОТДЕЛЬНО от sendMessage.
        # rich_records — только вызовы sendRichMessage (chat_id, rich_message,
        # reply_markup); в общий журнал `calls` они тоже попадают, чтобы
        # проверять порядок вызовов Telegram API.
        self.rich_records: list[dict[str, Any]] = []
        # ТЗ §10.2 (W5): правки доставленного Rich Message — только вызовы
        # editMessageText с параметром `rich_message` (chat_id, message_id,
        # rich_message, reply_markup). Отдельный список: тесты различают
        # отправку и правку Rich Message.
        self.rich_edit_records: list[dict[str, Any]] = []

    def _markup_signature(self, markup: Any) -> Any:
        """Сравнимая подпись клавиатуры (для детекции идентичного edit'а)."""
        if markup is None:
            return None
        try:
            return repr(markup)
        except (
            Exception
        ):  # noqa: BLE001 — непредставимая клавиатура сравнивается как объект
            return id(markup)

    def _remember_content(self, kwargs: dict, message: Any) -> None:
        """Запоминает последнее содержимое сообщения бота (текст/подпись)."""
        if kwargs.get("text") is not None or kwargs.get("caption") is None:
            kind, text = "text", kwargs.get("text")
        else:
            kind, text = "caption", kwargs.get("caption")
        self._message_content[(message.chat.id, message.message_id)] = (
            kind,
            text,
            self._markup_signature(kwargs.get("reply_markup")),
        )

    def _record(self, kind: str, args: tuple, kwargs: dict) -> dict:
        if kind in self.fail_types:
            raise RuntimeError(f"имитация сбоя Telegram API: {kind}")
        if kind in self.errors_by_type:
            raise self.errors_by_type[kind]
        remaining = self.fail_after.get(kind)
        if remaining is not None:
            if remaining <= 0:
                raise RuntimeError(
                    f"имитация сбоя Telegram API: {kind} (после успешных вызовов)"
                )
            self.fail_after[kind] = remaining - 1
        record = {"type": kind, "args": args, **kwargs}
        self.calls.append(record)
        return record

    def _make_message(self, kwargs: dict) -> Any:
        """Фиктивное сообщение бота (для возврата send_message/send_photo)."""
        self._next_message_id += 1
        pos_args: tuple = tuple(kwargs.get("args") or ())
        chat_id = kwargs.get("chat_id")
        if chat_id is None:
            chat_id = pos_args[0] if pos_args else DEFAULT_CHAT_ID
        text = kwargs.get("text")
        if text is None:
            text = pos_args[1] if len(pos_args) > 1 else kwargs.get("caption")
        message = Message(
            message_id=self._next_message_id,
            date=FIXTURE_DATE,
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=self.id, first_name=self.first_name, is_bot=True),
            text=text,
        )
        message.set_bot(self)  # type: ignore[arg-type]
        return message

    # —— жизненный цикл (Application.initialize/shutdown) ——
    async def initialize(self) -> bool:
        return True

    async def shutdown(self) -> bool:
        return True

    async def get_me(self) -> Any:
        return SimpleNamespace(
            id=self.id,
            is_bot=True,
            first_name=self.first_name,
            username=self.username,
        )

    async def get_file(self, file_id: str, *args: Any, **kwargs: Any) -> Any:
        """
        Метаданные файла без сети (Poster 2.6.2 §3.3).

        Продукт фототеки НЕ скачивает вложения: ему достаточно `file_id`,
        который уже есть в Update. Заглушка нужна, чтобы код, проверяющий
        метаданные через Bot API, не ходил в настоящий Telegram, и чтобы
        тесты видели сам факт запроса. `file_path` синтетический — тесты не
        читают файл.
        """
        record = self._record("get_file", (file_id,), kwargs)
        self.call_message_ids.setdefault(id(record), ())
        return SimpleNamespace(
            file_id=file_id,
            file_unique_id=f"u_{file_id}",
            file_size=None,
            file_path=f"photos/{file_id}.jpg",
        )

    # —— методы, которые реально зовут обработчики ——
    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        record = self._record("message", args, kwargs)
        message = self._make_message({**kwargs, "args": args})
        self.call_message_ids[id(record)] = (message.message_id,)
        self._remember_content(kwargs, message)
        return message

    async def send_photo(self, *args: Any, **kwargs: Any) -> Any:
        record = self._record("photo", args, kwargs)
        message = self._make_message({**kwargs, "args": args})
        self.call_message_ids[id(record)] = (message.message_id,)
        self._remember_content(kwargs, message)
        return message

    async def send_media_group(self, *args: Any, **kwargs: Any) -> list:
        # Реальный Bot API отвечает СООБЩЕНИЕМ на каждое вложение группы:
        # количество message_id равно числу media, а не одной штуке.
        record = self._record("media_group", args, kwargs)
        media = kwargs.get("media") or ()
        messages = [
            self._make_message({"chat_id": kwargs.get("chat_id")}) for _ in media
        ]
        self.call_message_ids[id(record)] = tuple(
            message.message_id for message in messages
        )
        return messages

    async def answer_callback_query(self, *args: Any, **kwargs: Any) -> None:
        self._record("callback_answer", args, kwargs)

    async def do_api_request(
        self,
        endpoint: str,
        api_kwargs: dict[str, Any] | None = None,
        return_type: Any = None,
        **kwargs: Any,
    ) -> Any:
        """
        Произвольный эндпоинт Bot API (Poster 2.5 §50–51, §61, ТЗ §10.2).

        Rich Message идёт через настоящий `rich_message.send_rich_message` /
        `rich_message.edit_rich_message`, которые зовут `Bot.do_api_request`.
        FakeBot эмулирует ДВА новых метода — `sendRichMessage` (запись в
        `rich_records`) и `editMessageText` с параметром `rich_message`
        (запись в `rich_edit_records`); оба попадают и в общий журнал
        `calls`, поэтому тесты различают `sendMessage` и Rich-вызовы
        (§54, §61).

        Ответ — как у настоящего PTB с `return_type=Message`: готовый
        `telegram.Message` (правка при «not modified» — True, как в Bot API
        без ответа сообщением). Вид содержимого помечается "rich": Telegram
        не даёт править Rich Message как обычный текст.
        """
        data = dict(api_kwargs or {})
        if endpoint == "editMessageText":
            injected = any(
                "edit_message" in container
                for container in (self.fail_types, self.errors_by_type, self.fail_after)
            )
            if data.get("rich_message") is None:
                raise ValueError(
                    "FakeBot: editMessageText поддерживается только "
                    "с параметром rich_message"
                )
            record = self._record("rich_edit_message", (), data)
            key = (
                int(data.get("chat_id") or 0),
                int(data.get("message_id") or 0),
            )
            current = self._message_content.get(key)
            proposed = (
                repr(data.get("rich_message")),
                self._markup_signature(data.get("reply_markup")),
            )
            if (
                not injected
                and current is not None
                and current[0] == "rich"
                and current[1:] == proposed
            ):
                # Реализм Bot API: идентичная правка — BadRequest, а не успех.
                raise BadRequest("Message is not modified")
            self._message_content[key] = ("rich", *proposed)
            self.rich_edit_records.append(
                {
                    "type": "rich_edit_message",
                    "chat_id": data.get("chat_id"),
                    "message_id": data.get("message_id"),
                    "rich_message": data.get("rich_message"),
                    "reply_markup": data.get("reply_markup"),
                }
            )
            return True
        if endpoint != "sendRichMessage":
            raise ValueError(f"FakeBot: неожиданный эндпоинт {endpoint!r}")
        record = self._record("rich_message", (), data)
        message = self._make_message({"chat_id": data.get("chat_id"), "text": None})
        self.call_message_ids[id(record)] = (message.message_id,)
        self._message_content[(message.chat.id, message.message_id)] = (
            "rich",
            None,
            self._markup_signature(data.get("reply_markup")),
        )
        self.rich_records.append(
            {
                "type": "rich_message",
                "chat_id": data.get("chat_id"),
                "rich_message": data.get("rich_message"),
                "reply_markup": data.get("reply_markup"),
                "message_id": message.message_id,
                "message": message,
            }
        )
        return message

    async def send_document(self, *args: Any, **kwargs: Any) -> Any:
        """
        Отправка файла (этап C: .txt-снимок событий в репорте).

        Как и остальные `send_*`, возвращает фиктивное сообщение с растущим
        message_id. Само вложение сохраняется в записи вызова (`document`,
        `filename`): тест проверяет содержимое снимка, не разбирая файл.
        """
        record = self._record("document", args, kwargs)
        message = self._make_message({**kwargs, "args": args, "text": None})
        document = Document(file_id="fake_document", file_unique_id="fake_unique")
        message = Message(
            message_id=message.message_id,
            date=FIXTURE_DATE,
            chat=message.chat,
            from_user=User(id=self.id, first_name=self.first_name, is_bot=True),
            document=document,
        )
        message.set_bot(self)  # type: ignore[arg-type]
        self.call_message_ids[id(record)] = (message.message_id,)
        return message

    async def set_my_commands(self, *args: Any, **kwargs: Any) -> bool:
        """Публичный список команд (этап C: единственная /report)."""
        self._record("set_my_commands", args, kwargs)
        return True

    async def edit_message_text(self, *args: Any, **kwargs: Any) -> None:
        # Реализм Telegram: идентичное содержимое (текст + клавиатура) —
        # BadRequest «message is not modified», сообщение НЕ считается
        # изменённым и в записи вызова не появляется. Явные инъекции теста
        # (fail_types/errors_by_type/fail_after) важнее этой эмуляции.
        injected = any(
            "edit_message" in container
            for container in (self.fail_types, self.errors_by_type, self.fail_after)
        )
        key = (int(kwargs.get("chat_id") or 0), int(kwargs.get("message_id") or 0))
        current = self._message_content.get(key)
        if not injected and current is not None and current[0] != "text":
            # У сообщения с подписью нет текста: Telegram это отвергает.
            raise BadRequest("Bad Request: there is no text in the message to edit")
        proposed = (
            kwargs.get("text"),
            self._markup_signature(kwargs.get("reply_markup")),
        )
        if not injected and current is not None and current[1:] == proposed:
            raise BadRequest("message is not modified")
        self._record("edit_message", args, kwargs)
        if kwargs.get("chat_id") is not None and kwargs.get("message_id") is not None:
            self._message_content[key] = ("text", *proposed)

    async def edit_message_caption(self, *args: Any, **kwargs: Any) -> None:
        """
        Правка подписи медиаблока (живой блок с фото).

        Как и `edit_message_text`, реалистично отвечает «message is not
        modified», если подпись не изменилась: повторная синхронизация
        живого блока не должна выглядеть новым сообщением.
        """
        injected = any(
            "edit_message" in container
            for container in (self.fail_types, self.errors_by_type, self.fail_after)
        )
        key = (int(kwargs.get("chat_id") or 0), int(kwargs.get("message_id") or 0))
        current = self._message_content.get(key)
        if not injected and current is not None and current[0] != "caption":
            # У текстового сообщения нет подписи: Telegram это отвергает,
            # и живой блок пересобирается новым медиасообщением.
            raise BadRequest("Bad Request: there is no caption in the message")
        proposed = (kwargs.get("caption"), None)
        if not injected and current is not None and current[1:] == proposed:
            raise BadRequest("message is not modified")
        self._record("edit_caption", args, kwargs)
        if kwargs.get("chat_id") is not None and kwargs.get("message_id") is not None:
            self._message_content[key] = ("caption", *proposed)

    async def edit_message_media(self, *args: Any, **kwargs: Any) -> None:
        """
        Правка вложения (замена фото у одного сообщения, §28).

        Как и подпись, media существует только у медиасообщения: у текстового
        её нет, и Telegram отвечает BadRequest. Вид содержимого при этом не
        меняется — `editMessageMedia` не превращает фото в текст.
        """
        injected = any(
            "edit_message" in container
            for container in (self.fail_types, self.errors_by_type, self.fail_after)
        )
        key = (int(kwargs.get("chat_id") or 0), int(kwargs.get("message_id") or 0))
        current = self._message_content.get(key)
        if not injected and kwargs.get("media") is None:
            raise BadRequest("Bad Request: there is no media in the message")
        if not injected and current is not None and current[0] == "text":
            raise BadRequest("Bad Request: there is no media in the message")
        self._record("edit_media", args, kwargs)
        if kwargs.get("chat_id") is not None and kwargs.get("message_id") is not None:
            kind, text, markup = (
                current if current is not None else ("caption", None, None)
            )
            self._message_content[key] = (kind, text, markup)

    async def edit_message_reply_markup(self, *args: Any, **kwargs: Any) -> None:
        """
        Правка ТОЛЬКО клавиатуры: текст и вид содержимого не меняются.

        Используется снятием управления у архивного экземпляра (§30–31):
        сообщение остаётся текстом/подписью, но кнопок больше нет.
        `reply_markup=None` — допустимое «убрать клавиатуру», поэтому
        BadRequest «not modified» здесь не эмулируется: вызов всегда
        осмысленный (тест проверяет запись и итоговую подпись клавиатуры).
        """
        key = (int(kwargs.get("chat_id") or 0), int(kwargs.get("message_id") or 0))
        self._record("edit_markup", args, kwargs)
        if kwargs.get("chat_id") is None or kwargs.get("message_id") is None:
            return
        current = self._message_content.get(key)
        kind, text = (current[0], current[1]) if current is not None else ("text", None)
        self._message_content[key] = (
            kind,
            text,
            self._markup_signature(kwargs.get("reply_markup")),
        )

    async def delete_message(self, *args: Any, **kwargs: Any) -> None:
        self._record("delete_message", args, kwargs)

    def content_text(self, chat_id: int, message_id: int) -> str | None:
        """
        Итоговое содержимое сообщения бота (после всех правок).

        U5: при промоушене текст анонса без фото создаётся живым блоком и
        доводится `editMessageText` до финального рендера. Поэтому текст
        доставленного поста нельзя брать из записи `send_message` — там
        версия, которая существовала на момент создания.
        """
        entry = self._message_content.get((int(chat_id), int(message_id)))
        return entry[1] if entry is not None else None


def bind_bot(update: Update, bot: FakeBot) -> None:
    """
    Привязывает бота к update и всем вложенным объектам.

    В PTB вручную собранные Update/Message/CallbackQuery не знают бота:
    шорты (reply_text, query.answer, edit_message_text) берут его через
    get_bot() и без set_bot падают с RuntimeError.
    """
    # FakeBot подменяет Bot по duck-typing — для set_bot нужен Any
    bound: Any = bot
    update.set_bot(bound)
    if update.message is not None:
        update.message.set_bot(bound)
    if update.edited_message is not None:
        update.edited_message.set_bot(bound)
    query = update.callback_query
    if query is not None:
        query.set_bot(bound)
        if query.message is not None:
            query.message.set_bot(bound)


def make_text_update(
    text: str,
    *,
    chat_id: int = DEFAULT_CHAT_ID,
    user_id: int = DEFAULT_USER_ID,
    update_id: int = 1,
    message_id: int = 1,
    entities: list[MessageEntity] | None = None,
    chat_type: str = "private",
) -> Update:
    """
    Текстовое сообщение.

    entities=None — «автоматика» (командам добавляется bot_command-entity);
    явный список, включая пустой, задаёт ровно его — так в тестах передаётся
    форматирование пользовательского ввода.
    """
    if entities is None:
        entities = []
        if text.startswith("/"):
            # Telegram выделяет bot_command только до первого пробела: payload
            # (`/start tf_...`) — это уже argument, а не часть команды.
            command = text.split(maxsplit=1)[0]
            entities = [
                MessageEntity(
                    type=MessageEntity.BOT_COMMAND, offset=0, length=len(command)
                )
            ]
    message = Message(
        message_id=message_id,
        date=FIXTURE_DATE,
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, first_name="Тест", is_bot=False),
        text=text,
        entities=entities,
    )
    return Update(update_id=update_id, message=message)


def make_callback_update(
    data: str,
    *,
    chat_id: int = DEFAULT_CHAT_ID,
    user_id: int = DEFAULT_USER_ID,
    update_id: int = 2,
    message_id: int = 2,
    chat_type: str = "private",
) -> Update:
    """Нажатие inline-кнопки (сообщение бота как контекст callback'а)."""
    user = User(id=user_id, first_name="Тест", is_bot=False)
    message = Message(
        message_id=message_id,
        date=FIXTURE_DATE,
        chat=Chat(id=chat_id, type=chat_type),
        from_user=user,
        text=None,
    )
    query = CallbackQuery(
        id=f"cb{update_id}",
        chat_instance="ci",
        from_user=user,
        message=message,
        data=data,
    )
    return Update(update_id=update_id, callback_query=query)


def make_photo_update(
    file_id: str,
    *,
    media_group_id: str | None = None,
    caption: str | None = None,
    chat_id: int = DEFAULT_CHAT_ID,
    user_id: int = DEFAULT_USER_ID,
    update_id: int = 3,
    message_id: int = 3,
    chat_type: str = "private",
) -> Update:
    """
    Фото-сообщение (опционально — часть альбома).

    `caption` — подпись, которую Telegram даёт пользователю приложить к
    снимку. Продукт её не использует (U2b), поэтому тестам нужен способ
    отправить фото с подписью и проверить, что она никуда не попала.
    """
    message = Message(
        message_id=message_id,
        date=FIXTURE_DATE,
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, first_name="Тест", is_bot=False),
        photo=[
            PhotoSize(
                file_id=file_id, file_unique_id=f"u_{file_id}", width=100, height=100
            )
        ],
        media_group_id=media_group_id,
        caption=caption,
    )
    return Update(update_id=update_id, message=message)


def make_document_update(
    file_id: str,
    *,
    mime_type: str = "image/jpeg",
    file_size: int | None = None,
    file_unique_id: str | None = None,
    media_group_id: str | None = None,
    caption: str | None = None,
    chat_id: int = DEFAULT_CHAT_ID,
    user_id: int = DEFAULT_USER_ID,
    update_id: int = 3,
    message_id: int = 3,
    chat_type: str = "private",
) -> Update:
    """
    Сообщение-файл (Poster 2.6.2 §3.3): изображение-документ или не-картинка.

    Продукт фототеки принимает `document` только с `image/*` MIME и без
    бинарных копий — файл читается из `Document`, а не скачивается. Поэтому
    тесту достаточно метаданных: `mime_type`, `file_size`, `file_id`.
    """
    document = Document(
        file_id=file_id,
        file_unique_id=file_unique_id if file_unique_id is not None else f"u_{file_id}",
        mime_type=mime_type,
        file_size=file_size,
    )
    message = Message(
        message_id=message_id,
        date=FIXTURE_DATE,
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, first_name="Тест", is_bot=False),
        document=document,
        media_group_id=media_group_id,
        caption=caption,
    )
    return Update(update_id=update_id, message=message)


# chat_id/text/parse_mode/link_preview_options[/reply_markup], без «лишних»
# параметров. Ответы бота на сообщения пользователя (Message.reply_text)
# всегда передают полный пакет параметров (reply_parameters, entities,
# read_timeout, ...) — по этому набору ключей пост и отличается от
# ответа/лид-сообщения (у лид-сообщения нет parse_mode вовсе).
POST_MESSAGE_KEYS = frozenset(
    {
        "type",
        "args",
        "chat_id",
        "text",
        "parse_mode",
        "reply_markup",
        "link_preview_options",
    }
)


# ЭКРАН (utils/screen.render_screen), ЖИВОЙ БЛОК (delivery, live=True),
# ГОТОВЫЙ ПОСТ (delivery, live=False) и ЛИЧНОЕ УВЕДОМЛЕНИЕ
# (handlers.admin._send_user_notification) отличаются ОБЪЕКТОМ
# `link_preview_options`: у каждого свой экземпляр LinkPreviewOptions.
# Для Telegram они равнозначны (превью выключено везде — U1b), а тестам
# дают устойчивый маркер вида записи без осмотра БД. Уведомление — не
# экран и не пост: у него свой адресат, и `screen_text()` его не видит
# (раньше он совпадал с экраном по флагу и подменял текст экрана).


def is_notification_record(record: dict) -> bool:
    """Личное уведомление (передача прав, ошибка) — не экран и не пост."""
    if record["type"] not in ("message", "edit_message"):
        return False
    return record.get("link_preview_options") is admin_module.NOTIFICATION_LINK_PREVIEW


def is_screen_record(record: dict) -> bool:
    """Экран (постоянное сообщение управления): send или edit с маркером экрана."""
    if record.get("link_preview_options") is not screen_module.SCREEN_LINK_PREVIEW:
        return False
    return record["type"] in ("message", "edit_message")


def is_live_record(record: dict) -> bool:
    """Живой верхний блок конструктора: тот же payload, но ещё не готовый пост."""
    if record["type"] not in ("message", "edit_message"):
        return False
    return record.get("link_preview_options") is delivery_module.LIVE_LINK_PREVIEW


def is_panel_record(record: dict) -> bool:
    """
    Панель управления альбомом (`announcement_controls.send_panel`).

    Это служебное сообщение (§22), а не пост: у него свой экземпляр
    `LinkPreviewOptions`, поэтому `h.posts()`/`post_records()` его не видят.
    """
    if record["type"] not in ("message", "edit_message"):
        return False
    return (
        record.get("link_preview_options")
        is announcement_controls_module.PANEL_LINK_PREVIEW
    )


def is_post_message(record: dict) -> bool:
    """Сообщение готового поста (не живой блок), а не ответ на сообщение юзера."""
    return (
        record["type"] == "message"
        and "parse_mode" in record
        and frozenset(record) <= POST_MESSAGE_KEYS
        and record.get("link_preview_options") is not delivery_module.LIVE_LINK_PREVIEW
        and record.get("link_preview_options") is not screen_module.SCREEN_LINK_PREVIEW
        and record.get("link_preview_options")
        is not admin_module.NOTIFICATION_LINK_PREVIEW
        and not is_panel_record(record)
    )


def call_text(record: dict) -> str | None:
    """Текст записанного вызова send_message/edit_message_text."""
    if record.get("text") is not None:
        return record["text"]
    args = record.get("args") or ()
    return args[0] if args else None


def inline_buttons(markup: Any) -> list[tuple[str, str | None]]:
    """
    Плоский список (текст, callback_data) inline-клавиатуры.

    `reply_markup` бывает не только inline: `ReplyKeyboardRemove` (снятие
    клавиатуры) и обычная `ReplyKeyboardMarkup` не имеют `inline_keyboard`,
    поэтому для них кнопок нет — это не ошибка разбора.
    """
    if markup is None or not hasattr(markup, "inline_keyboard"):
        return []
    rows = markup.inline_keyboard or []
    return [(button.text, button.callback_data) for row in rows for button in row]


def assert_delivered(h: "Harness", draft_id: int) -> None:
    """
    Анонс доставлен: `sent` в БД (Poster 2.5.2 §2).

    После публикации в чате НЕТ служебного экрана редактирования, поэтому
    признаком успеха служит статус черновика, а не текст экрана: экран шага
    закрывается, а управление живёт на самом анонсе или его панели.
    """
    status = h.draft_status(draft_id)
    if status != "sent":
        raise AssertionError(f"Анонс не доставлен ({status}): {h.screen_text()}")


@contextmanager
def frozen_today(year: int, month: int, day: int):
    """
    Замораживает «сейчас» для парсера дат Stage 8 (utils.parsers).

    parse_date_flexible берёт текущую дату только через
    datetime.now(APP_TZ) — подменяется класс datetime в модуле parsers;
    конструктор datetime при этом работает как прежде (наследник).
    """

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(year, month, day, 12, 0, 0, tzinfo=tz)

    original = parsers_module.datetime
    parsers_module.datetime = FrozenDateTime  # type: ignore[misc]
    try:
        yield
    finally:
        parsers_module.datetime = original  # type: ignore[misc]


class Harness:
    """
    Полное интеграционное окружение одного теста:

    - реальное приложение из bot.build_application();
    - FakeBot вместо Bot (без сети, без Updater);
    - временный SQLite-файл вместо post_bot.db (SessionLocal исправлен
      в модулях, которые его импортируют);
    - сброс троттлинга уведомлений об ошибках (errors._last_error_notice).

    Все *_feed-методы прогоняют update через Application.process_update —
    то есть через настоящие фильтры и ConversationHandler.
    """

    def __init__(
        self,
        chat_id: int = DEFAULT_CHAT_ID,
        user_id: int = DEFAULT_USER_ID,
    ) -> None:
        self.chat_id = chat_id
        self.user_id = user_id
        self.bot = FakeBot()
        self._tmp = tempfile.TemporaryDirectory(prefix="poster_stage9_")
        db_path = Path(self._tmp.name) / "stage9.db"
        self.engine = create_engine(f"sqlite:///{db_path}")
        # Как в production init_db: сначала нумерованные миграции (включая
        # системные кирпичики Stage 22A), затем legacy-таблицы create_all.
        run_migrations(self.engine)
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)

        # Патчим внешнюю границу «база данных» во всех потребителях
        self._orig_session_local = (
            screen_module.SessionLocal,
            places_module.SessionLocal,
            place_state_module.SessionLocal,
            admin_module.SessionLocal,
            admin_state_module.SessionLocal,
            main_menu_module.SessionLocal,
            user_tracking_module.SessionLocal,
            bricks_module.SessionLocal,
            brick_state_module.SessionLocal,
            template_state_module.SessionLocal,
            templates_module.SessionLocal,
            announcement_wizard_module.SessionLocal,
            announcement_panel_module.SessionLocal,
            wizard_live_module.SessionLocal,
            place_invite_module.SessionLocal,
            report_module.SessionLocal,
            catalogs_module.SessionLocal,
            wizard_photos_module.SessionLocal,
        )
        screen_module.SessionLocal = self.session_factory
        places_module.SessionLocal = self.session_factory
        place_state_module.SessionLocal = self.session_factory
        admin_module.SessionLocal = self.session_factory
        admin_state_module.SessionLocal = self.session_factory
        main_menu_module.SessionLocal = self.session_factory
        user_tracking_module.SessionLocal = self.session_factory
        bricks_module.SessionLocal = self.session_factory
        brick_state_module.SessionLocal = self.session_factory
        template_state_module.SessionLocal = self.session_factory
        templates_module.SessionLocal = self.session_factory
        announcement_wizard_module.SessionLocal = self.session_factory
        announcement_panel_module.SessionLocal = self.session_factory
        wizard_live_module.SessionLocal = self.session_factory
        place_invite_module.SessionLocal = self.session_factory
        report_module.SessionLocal = self.session_factory
        catalogs_module.SessionLocal = self.session_factory
        # Poster 2.6.2 §3.4: шаг фото читает фототеку площадки собственной
        # сессией — без подмены он обращался бы к рабочей базе.
        wizard_photos_module.SessionLocal = self.session_factory

        # Уведомления об ошибках троттлятся по (chat_id, time.monotonic) —
        # без сброса тесты «повторно заметили бы» чужие уведомления
        self._orig_error_notice = dict(errors_module._last_error_notice)
        errors_module._last_error_notice.clear()

        self.app: Any = None
        self._update_seq = 0
        # message_id сообщений пользователя растут, как у настоящего Telegram:
        # очистка временного ввода (удаление сообщений) проверяется по id
        self._user_msg_seq = 0
        # счётчик сообщений «ниже экрана» (text_from_below, Stage 16)
        self._below_seq = 0
        # message_id -> итоговый текст доставленного сообщения (U5): живой
        # блок может стать постом, а адреса заменённых версий в БД теряются.
        self._delivered_history: dict[int, str | None] = {}

    def _next_user_msg_id(self) -> int:
        self._user_msg_seq += 1
        return self._user_msg_seq

    async def start(self) -> "Harness":
        self.app = bot_module.build_application()
        # Updater при сборке получает реальный Bot — отключаем (в тестах
        # polling не нужен, а initialize() иначе позовёт getMe по сети)
        self.app.updater = None
        # Все вызовы Telegram API уходят в FakeBot; bot подменяется ДО
        # initialize(), иначе Application позовёт реальный Bot.initialize
        self.app.bot = self.bot
        await self.app.initialize()
        return self

    async def restart(self) -> None:
        """
        Имитация рестарта процесса бота (Stage 11, сценарий 22).

        Старое Application завершается, создаётся НОВОЕ поверх тех же FakeBot
        и временной БД: user_data и состояние ConversationHandler теряются —
        как при настоящем рестарте; ref экрана и WIP-снимок остаются
        в таблице user_states и восстанавливаются из БД.
        """
        if self.app is not None:
            await self.app.shutdown()
        self.app = bot_module.build_application()
        self.app.updater = None
        self.app.bot = self.bot
        await self.app.initialize()

    async def close(self) -> None:
        if self.app is not None:
            await self.app.shutdown()
        screen_module.SessionLocal = self._orig_session_local[0]
        places_module.SessionLocal = self._orig_session_local[1]
        place_state_module.SessionLocal = self._orig_session_local[2]
        admin_module.SessionLocal = self._orig_session_local[3]
        admin_state_module.SessionLocal = self._orig_session_local[4]
        main_menu_module.SessionLocal = self._orig_session_local[5]
        user_tracking_module.SessionLocal = self._orig_session_local[6]
        bricks_module.SessionLocal = self._orig_session_local[7]
        brick_state_module.SessionLocal = self._orig_session_local[8]
        template_state_module.SessionLocal = self._orig_session_local[9]
        templates_module.SessionLocal = self._orig_session_local[10]
        announcement_wizard_module.SessionLocal = self._orig_session_local[11]
        announcement_panel_module.SessionLocal = self._orig_session_local[12]
        wizard_live_module.SessionLocal = self._orig_session_local[13]
        place_invite_module.SessionLocal = self._orig_session_local[14]
        report_module.SessionLocal = self._orig_session_local[15]
        catalogs_module.SessionLocal = self._orig_session_local[16]
        wizard_photos_module.SessionLocal = self._orig_session_local[17]
        errors_module._last_error_notice.clear()
        errors_module._last_error_notice.update(self._orig_error_notice)
        self.engine.dispose()
        self._tmp.cleanup()

    # —— отправка update'ов через настоящий Application.process_update ——

    async def feed(self, update: Update) -> Update:
        bind_bot(update, self.bot)
        await self.app.process_update(update)
        self._remember_delivered()
        return update

    def _remember_delivered(self) -> None:
        """
        Дополняет историю доставленных сообщений после каждого update.

        Доставленный пост может быть живым блоком (U5: анонс без фото), а
        `publication_progress` описывает только ТЕКУЩУЮ версию: после замены
        прошлые адреса уходят в `previous_ids` и в итоге теряются совсем.
        Поэтому итоговый текст каждого доставленного сообщения фиксируется
        в момент, когда это сообщение ещё было доставленной версией.
        """
        for message_id in self._progress_ids():
            if message_id in self._delivered_history:
                continue
            shown = self._message_text(message_id)
            if shown is not None:
                self._delivered_history[message_id] = shown

    def _progress_ids(self) -> list[int]:
        """`ids` и `previous_ids` всех черновиков с начатой публикацией."""
        out: list[int] = []
        try:
            with self.session_factory() as session:
                rows = session.execute(
                    text(
                        "SELECT publication_progress FROM announcement_drafts "
                        "WHERE publication_status IS NOT NULL"
                    )
                ).all()
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть, пустая БД
            return out
        for (raw,) in rows:
            try:
                progress = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                continue
            if not isinstance(progress, dict):
                continue
            for key in ("ids", "previous_ids"):
                for message_id in progress.get(key) or ():
                    if isinstance(message_id, int) and int(message_id) not in out:
                        out.append(int(message_id))
        return out

    async def text(
        self,
        text: str,
        *,
        chat_id: int | None = None,
        user_id: int | None = None,
        entities: list[MessageEntity] | None = None,
        message_id: int | None = None,
        chat_type: str = "private",
    ) -> Update:
        self._update_seq += 1
        return await self.feed(
            make_text_update(
                text,
                chat_id=chat_id if chat_id is not None else self.chat_id,
                user_id=user_id if user_id is not None else self.user_id,
                update_id=self._update_seq,
                message_id=(
                    message_id if message_id is not None else self._next_user_msg_id()
                ),
                entities=entities,
                chat_type=chat_type,
            )
        )

    async def callback(
        self,
        data: str,
        *,
        chat_id: int | None = None,
        user_id: int | None = None,
        message_id: int | None = None,
        chat_type: str = "private",
    ) -> Update:
        self._update_seq += 1
        return await self.feed(
            make_callback_update(
                data,
                chat_id=chat_id if chat_id is not None else self.chat_id,
                user_id=user_id if user_id is not None else self.user_id,
                update_id=self._update_seq,
                message_id=message_id if message_id is not None else 2,
                chat_type=chat_type,
            )
        )

    async def photo(
        self,
        file_id: str,
        *,
        media_group_id: str | None = None,
        caption: str | None = None,
        chat_id: int | None = None,
        user_id: int | None = None,
    ) -> Update:
        self._update_seq += 1
        return await self.feed(
            make_photo_update(
                file_id,
                media_group_id=media_group_id,
                caption=caption,
                chat_id=chat_id if chat_id is not None else self.chat_id,
                user_id=user_id if user_id is not None else self.user_id,
                update_id=self._update_seq,
                message_id=self._next_user_msg_id(),
            )
        )

    async def document(
        self,
        file_id: str,
        *,
        mime_type: str = "image/jpeg",
        file_size: int | None = None,
        file_unique_id: str | None = None,
        media_group_id: str | None = None,
        caption: str | None = None,
        chat_id: int | None = None,
        user_id: int | None = None,
    ) -> Update:
        """Сообщение-файл: изображение-документ или не-картинка (§3.3)."""
        self._update_seq += 1
        return await self.feed(
            make_document_update(
                file_id,
                mime_type=mime_type,
                file_size=file_size,
                file_unique_id=file_unique_id,
                media_group_id=media_group_id,
                caption=caption,
                chat_id=chat_id if chat_id is not None else self.chat_id,
                user_id=user_id if user_id is not None else self.user_id,
                update_id=self._update_seq,
                message_id=self._next_user_msg_id(),
            )
        )

    # —— состояние диалога и данные ——

    def conversation(self) -> Any:
        """Прежний мастер поста (без имени) — совместимость тестов Stage 9+."""
        for handler in self.app.handlers[0]:
            if isinstance(handler, ConversationHandler) and not getattr(
                handler, "name", None
            ):
                return handler
        return next(
            h for h in self.app.handlers[0] if isinstance(h, ConversationHandler)
        )

    def named_conversation(self, name: str) -> Any:
        return next(
            h
            for h in self.app.handlers[0]
            if isinstance(h, ConversationHandler) and getattr(h, "name", None) == name
        )

    def dialog_state(
        self,
        *,
        chat_id: int | None = None,
        user_id: int | None = None,
        name: str | None = None,
    ) -> Any:
        key = (
            chat_id if chat_id is not None else self.chat_id,
            user_id if user_id is not None else self.user_id,
        )
        handler = (
            self.named_conversation(name) if name is not None else self.conversation()
        )
        return handler._conversations.get(key)

    def user_data(self, *, user_id: int | None = None) -> dict:
        return self.app.user_data.get(
            user_id if user_id is not None else self.user_id, {}
        )

    # —— выборки из FakeBot ——

    @property
    def calls(self) -> list[dict]:
        return self.bot.calls

    def replies(self) -> list[dict]:
        """
        Сообщения бота (промпты/ответы), НЕ являющиеся постами и НЕ
        являющиеся экранами: лид-сообщения, отдельные подсказки.

        Удалённые сообщения не считаются: служебные сообщения (например,
        снятие легаси reply-клавиатуры) удаляются сразу и в чате не остаются.
        """
        deleted = {int(mid) for mid in self.deleted_ids()}
        out: list[dict] = []
        index = 0
        for call in self.calls:
            if call["type"] not in {"message", "photo", "media_group"}:
                continue
            index += 1
            if 100 + index in deleted:
                continue
            if (
                call["type"] == "message"
                and not is_post_message(call)
                and not is_screen_record(call)
            ):
                out.append(call)
        return out

    def reply_texts(self) -> list[str]:
        return [call_text(c) or "" for c in self.replies()]

    # —— экран (постоянное сообщение управления) ——

    def screens(self) -> list[dict]:
        """
        Вызовы отрисовки экрана (send и edit), которые РЕАЛЬНО видны в чате.

        Удалённый служебный экран — уже не место управления (Poster 2.5.2
        §2): после успешной публикации сообщение экрана закрывается, и
        журнал вызовов не должен выдавать его за текущий интерфейс.
        """
        deleted = {int(mid) for mid in self.deleted_ids()}
        out: list[dict] = []
        for call in self.calls:
            if not is_screen_record(call):
                continue
            if call["type"] == "edit_message" and call.get("message_id") is not None:
                ids: tuple = (call["message_id"],)
            else:
                ids = self.bot.call_message_ids.get(id(call), ())
            if ids and all(int(message_id) in deleted for message_id in ids):
                continue
            out.append(call)
        return out

    def screen(self) -> dict | None:
        """Последнее состояние экрана (его текст и клавиатура)."""
        records = self.screens()
        return records[-1] if records else None

    def screen_text(self) -> str:
        """Текст экрана на текущий момент ("" — экрана ещё не было)."""
        record = self.screen()
        return (call_text(record) or "") if record else ""

    def screen_texts(self) -> list[str]:
        """История текстов экрана в порядке отрисовки (send и edit)."""
        return [call_text(c) or "" for c in self.screens()]

    def screen_buttons(self) -> list[tuple[str, str | None]]:
        """Inline-кнопки экрана на текущий момент."""
        record = self.screen()
        if record is None:
            return []
        return inline_buttons(record.get("reply_markup"))

    def screen_message_id(self) -> int | None:
        """message_id текущего экрана по user_data (None — экрана не было)."""
        ref = self.user_data().get("screen")
        return int(ref["message_id"]) if isinstance(ref, dict) else None

    async def text_from_below(self, text: str, **kwargs: Any) -> Update:
        """
        Сообщение пользователя НИЖЕ текущего экрана.

        В реальном чате id сообщений пользователя растут и всегда новее
        старого сообщения-экрана (Stage 16: навигация должна пересоздавать
        экран рядом с вводом). В обычных тестах id небольшие и re-anchor
        не срабатывает — намеренно, чтобы не менять поведение старых сценариев.
        """
        base = max(
            self.screen_message_id() or 0,
            getattr(self.bot, "_next_message_id", 0),
            100,
        )
        self._below_seq += 1
        return await self.text(text, message_id=base + self._below_seq, **kwargs)

    def edits(self) -> list[dict]:
        """Все edit_message_text (перерисовки экрана и превью)."""
        return [c for c in self.calls if c["type"] == "edit_message"]

    def deletes(self) -> list[dict]:
        """Все delete_message (очистка временных сообщений)."""
        return [c for c in self.calls if c["type"] == "delete_message"]

    def deleted_ids(self) -> list[int]:
        """message_id всех удалённых сообщений (в порядке удаления)."""
        out: list[int] = []
        for c in self.deletes():
            pos_args: tuple = tuple(c.get("args") or ())
            message_id = pos_args[1] if len(pos_args) > 1 else c.get("message_id")
            if message_id is None:
                continue
            out.append(int(message_id))
        return out

    def draft_status(self, draft_id: int) -> str | None:
        """
        `publication_status` черновика (`None` — публикация не начиналась).

        Нужен проверкам «анонс доставлен»: после публикации служебного экрана
        в чате нет (Poster 2.5.2 §2), и статус в БД — единственный надёжный
        признак результата.
        """
        with self.session_factory() as session:
            row = session.execute(
                text(
                    "SELECT publication_status FROM announcement_drafts "
                    "WHERE id = :draft_id"
                ),
                {"draft_id": int(draft_id)},
            ).first()
        return row[0] if row is not None else None

    def control_callback(self, action: str) -> str | None:
        """
        `callback_data` кнопки управления активным анонсом (`anp_{action}:{id}`).

        Кнопки живут не на служебном экране, а на самом анонсе (0–1 фото) или
        на его панели (2+ фото), поэтому ищутся в фактических клавиатурах
        чата: последняя запись побеждает.
        """
        prefix = f"anp_{action}:"
        for record in reversed(self.calls):
            for _label, data in inline_buttons(record.get("reply_markup")):
                if data and data.startswith(prefix):
                    return data
        return None

    def live_buttons(self) -> list[tuple[str, str | None]]:
        """
        Inline-кнопки всех ЖИВЫХ (не удалённых) сообщений чата.

        2.5.3 §5: список текстовых полей — не отдельный экран, а клавиатура
        самого анонса (0–1 фото) или его единственной панели (2+). Поэтому
        `screen_buttons()` его не видит: нужны фактические клавиатуры чата.
        Состояние каждого сообщения — последний вызов, который его менял.
        """
        deleted = {int(mid) for mid in self.deleted_ids()}
        latest: dict[int, Any] = {}
        for call in self.calls:
            kind = call["type"]
            if kind == "media_group":
                # У sendMediaGroup нет общей клавиатуры (§22): кнопки живут
                # в отдельной панели, её вызовы учитываются ниже.
                continue
            if kind in {"message", "photo", "rich_message"}:
                ids = self.bot.call_message_ids.get(id(call), ())
                for message_id in ids:
                    if int(message_id) not in deleted:
                        latest[int(message_id)] = call.get("reply_markup")
                continue
            if kind in {
                "edit_message",
                "edit_markup",
                "edit_caption",
                "edit_media",
            }:
                edited_id = call.get("message_id")
                if edited_id is None or int(edited_id) in deleted:
                    continue
                latest[int(edited_id)] = call.get("reply_markup")
        out: list[tuple[str, str | None]] = []
        for message_id in sorted(latest):
            out.extend(inline_buttons(latest[message_id]))
        return out

    def live_callbacks(self, prefix: str) -> list[str]:
        """`callback_data` живых кнопок с данным префиксом (2.5.3 §5)."""
        return [
            data
            for _label, data in self.live_buttons()
            if data and data.startswith(prefix)
        ]

    def live_label(self, data: str) -> str | None:
        """Подпись живой кнопки по её `callback_data` (None — кнопки нет)."""
        for label, value in self.live_buttons():
            if value == data:
                return label
        return None

    def live_control_callbacks(self) -> list[str]:
        """
        `anp_`-callback'и всех ЖИВЫХ (не удалённых) сообщений чата.

        Проверки «одно место управления»: снятая клавиатура и удалённые
        служебные сообщения сюда не попадают. FakeBot хранит ПОДПИСЬ
        клавиатуры (repr), а не сам объект, поэтому callback'и извлекаются
        из подписи.
        """
        deleted = {int(mid) for mid in self.deleted_ids()}
        out: list[str] = []
        for (_chat_id, message_id), (
            _kind,
            _text,
            markup,
        ) in self.bot._message_content.items():
            if int(message_id) in deleted or not markup:
                continue
            out.extend(re.findall(r"anp_[a-z]+:\d+", str(markup)))
        return out

    def posts(self) -> list[str | None]:
        """
        Тексты отправленных ПОСТОВ (превью и готовые) в порядке отправки:
        сообщения, фото с подписью и первые подписи альбомов.

        U5: постом может стать и живой блок конструктора — так доставляется
        анонс без фото (живое сообщение доводится до финального текста и
        признаётся доставленным, второй копии нет). Такое сообщение
        возвращается с ИТОГОВЫМ текстом (после всех правок), а не с версией
        на момент создания.
        """
        delivered = self.delivered_posts()
        out: list[str | None] = []
        for c in self.calls:
            if is_post_message(c):
                out.append(call_text(c))
            elif c["type"] == "photo":
                out.append(c.get("caption"))
            elif c["type"] == "media_group":
                first = c["media"][0]
                out.append(getattr(first, "caption", None))
            elif c["type"] == "message":
                out.extend(self._promoted_post_texts(c, delivered))
        return out

    def _promoted_post_texts(
        self, record: dict, delivered: dict[int, str | None]
    ) -> list[str | None]:
        """Тексты живых блоков, ставших доставленным постом (U5), или []."""
        if not is_live_record(record):
            return []
        message_ids = self.bot.call_message_ids.get(id(record), ())
        return [
            delivered[int(message_id)]
            for message_id in message_ids
            if int(message_id) in delivered
        ]

    def delivered_posts(self) -> dict[int, str | None]:
        """
        История доставленных сообщений: `message_id` → итоговый текст в чате.

        В историю входят текущие `ids` и заменённые `previous_ids` всех
        черновиков: доставленный пост может быть живым блоком (U5), и тогда
        `send_message` хранит только промежуточную версию, а финальный текст
        пришёл правкой. Берётся фактическое содержимое FakeBot.
        """
        out: dict[int, str | None] = dict(self._delivered_history)
        for message_id in self._progress_ids():
            out.setdefault(int(message_id), None)
        for message_id in list(out):
            shown = self._message_text(message_id)
            if shown is not None:
                out[message_id] = shown
        return out

    def current_post_ids(self) -> dict[int, str | None]:
        """`message_id` → текст ТЕКУЩИХ доставленных версий (без заменённых)."""
        out: dict[int, str | None] = {}
        try:
            with self.session_factory() as session:
                rows = session.execute(
                    text(
                        "SELECT publication_progress FROM announcement_drafts "
                        "WHERE publication_status = 'sent'"
                    )
                ).all()
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть, пустая БД
            return out
        for (raw,) in rows:
            try:
                progress = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                continue
            for message_id in (progress if isinstance(progress, dict) else {}).get(
                "ids"
            ) or ():
                if isinstance(message_id, int):
                    out.setdefault(int(message_id), None)
        for message_id in list(out):
            shown = self._message_text(message_id)
            if shown is not None:
                out[message_id] = shown
        return out

    def delivered_link_previews(self) -> list[Any]:
        """
        Все `link_preview_options` вызовов, создавших/менявших доставленный пост.

        U1b: у доставленного анонса предпросмотр ссылок выключен. Для анонса
        без фото постом становится живой блок (U5), поэтому проверять одну
        запись `send_message` нельзя: финальный текст пришёл правкой, и в
        истории доставленного сообщения несколько вызовов.
        """
        delivered = self.delivered_posts()
        out: list[Any] = []
        for call in self.calls:
            if call["type"] not in {"message", "photo", "media_group", "edit_message"}:
                continue
            ids = self.bot.call_message_ids.get(id(call), ())
            if call["type"] == "edit_message":
                message_id = call.get("message_id")
                pos_args = tuple(call.get("args") or ())
                if message_id is None and len(pos_args) > 1:
                    message_id = pos_args[1]
                ids = (int(message_id),) if message_id is not None else ()
            if not any(int(mid) in delivered for mid in ids):
                continue
            out.append(call.get("link_preview_options"))
        return out

    def _message_text(self, message_id: int) -> str | None:
        """Итоговый текст сообщения бота по его message_id (None — не нашли)."""
        for call in self.calls:
            if call["type"] not in {"message", "photo", "media_group"}:
                continue
            if message_id not in self.bot.call_message_ids.get(id(call), ()):
                continue
            chat_id = call.get("chat_id")
            if chat_id is None:
                pos_args = tuple(call.get("args") or ())
                chat_id = pos_args[0] if pos_args else self.chat_id
            text = self.bot.content_text(int(chat_id), message_id)
            if text is not None:
                return text
        return None

    def post_records(self) -> list[dict]:
        """
        Сырые записи ПОСТОВ (превью/готовый) в порядке отправки: send_photo,
        send_media_group и прямые send_message из send_post, а также живые
        блоки, признанные доставленными постами (U5: анонс без фото, в т.ч.
        уже заменённые версии). Экран управления и ответы бота сюда не
        попадают — после превью экран перерисовывается, и tests[-1] по всем
        calls был бы экраном.
        """
        delivered = self.delivered_posts()
        out: list[dict] = []
        for c in self.calls:
            if c["type"] in ("photo", "media_group") or is_post_message(c):
                out.append(c)
            elif c["type"] == "message" and self._promoted_post_texts(c, delivered):
                out.append(c)
        return out

    def answers(self) -> list[dict]:
        """Все answer_callback_query (защита от «висящего» спиннера)."""
        return [c for c in self.calls if c["type"] == "callback_answer"]

    def answer_texts(self) -> list[str]:
        """
        Тексты ответов на callback в порядке вызовов.

        U2b: экран завершения имеет фиксированный текст, поэтому короткие
        сообщения («Черновик сохранён») уходят ответом на callback, а не в
        тело экрана. Тестам нужен способ их проверить.
        """
        out: list[str] = []
        for call in self.answers():
            text = call.get("text")
            if text is None:
                args = tuple(call.get("args") or ())
                text = args[0] if args and isinstance(args[0], str) else None
            if text:
                out.append(text)
        return out

    # —— БД (временная) ——

    def user_states(self) -> list:
        """Все строки таблицы user_states (экран + WIP-снимки)."""
        session = self.session_factory()
        try:
            return session.query(UserState).order_by(UserState.user_id).all()
        finally:
            session.close()

    # —— удобные последовательности ——

    async def start_dialog(self) -> None:
        """Открывает единый конструктор анонса из меню."""
        await self.callback("pick_place")


_T = TypeVar("_T", bound=Callable[..., Coroutine[Any, Any, None]])


def scenario_test(method: _T) -> _T:
    """
    Декоратор async-теста для unittest: тело выполняется в одном event
    loop вместе с созданием и закрытием Harness (Application создаёт
    asyncio-примитивы — жить они должны в одной петле).
    """

    @functools.wraps(method)
    def wrapper(self: Any) -> None:
        async def run() -> None:
            harness = Harness()
            await harness.start()
            try:
                await method(self, harness)
            finally:
                await harness.close()

        asyncio.run(run())

    return wrapper  # type: ignore[return-value]

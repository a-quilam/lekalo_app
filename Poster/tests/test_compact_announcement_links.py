"""Screen 3 through registered handlers and the PTB HTTP boundary."""

import json
import unittest
from html.parser import HTMLParser

from sqlalchemy import func, select
from telegram import MessageEntity
from telegram.ext import ExtBot
from telegram.request import BaseRequest

from admin_transfer_store import create_admin_transfer, get_transfer_view
from models import AnnouncementDraft, Place, PlaceAdmin
from place_state import load_place_session
from template_state import load_template_session
from tests.integration_harness import Harness, bot_module
from tests.test_stage27b_announcement_ui import _latest_draft
from tests.test_stage262_public_deep_link import OWNER_TG, _active_tokens, _seed_place
from utils.screen import screen_ref


class LinkParser(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.text = ""
        self.entities = []
        self.anchor = None
        self.feed(source)
        self.close()

    def handle_data(self, data):
        self.text += data

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.anchor = (len(self.text), dict(attrs)["href"])

    def handle_endtag(self, tag):
        if tag == "a":
            offset, url = self.anchor
            self.entities.append(
                MessageEntity("text_link", offset, len(self.text) - offset, url=url)
            )
            self.anchor = None


class TelegramTransport(BaseRequest):
    read_timeout = None
    username = "lekalo_test_bot"

    def __init__(self):
        self.calls = []
        self.messages = {}
        self.last_id = 100
        self.reject_next_text_edit = False

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        api = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        self.calls.append((api, params))
        bot = {
            "id": 12345,
            "is_bot": True,
            "first_name": "Lekalo",
            "username": self.username,
        }
        result = True
        if api == "getMe":
            result = bot
        elif api in {"sendMessage", "editMessageText"}:
            if api == "editMessageText" and self.reject_next_text_edit:
                self.reject_next_text_edit = False
                return (
                    400,
                    b'{"ok":false,"description":"Bad Request: message cannot be edited"}',
                )
            if api == "sendMessage":
                self.last_id += 1
            mid = params.get("message_id", self.last_id)
            chat_id = params["chat_id"]
            content = LinkParser(params["text"])
            entities = MessageEntity.adjust_message_entities_to_utf_16(
                content.text, content.entities
            )
            result = {
                "message_id": mid,
                "date": 1767225600,
                "chat": {"id": chat_id, "type": "private"},
                "from": bot,
                "text": content.text,
                "entities": [entity.to_dict() for entity in entities],
                "reply_markup": params.get("reply_markup"),
            }
            self.messages[chat_id, mid] = result
        elif api == "deleteMessage":
            self.messages.pop((params["chat_id"], params["message_id"]), None)
        elif api == "editMessageReplyMarkup":
            self.messages[params["chat_id"], params["message_id"]]["reply_markup"] = (
                params.get("reply_markup")
            )
        elif api != "answerCallbackQuery":
            raise AssertionError(f"Unexpected Telegram call: {api}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


class CompactAnnouncementLinksTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = Harness()
        self.addAsyncCleanup(self.h.close)
        self.transport = TelegramTransport()
        app = bot_module.build_application()
        self.h.app = app
        app.updater = None
        app.bot = ExtBot(token=app.bot.token, request=self.transport)
        self.h.bot = app.bot
        await app.initialize()
        self.user_message_id = 200

    async def command(self, text):
        self.user_message_id += 1
        await self.h.text(text, message_id=self.user_message_id)

    def screen(self):
        ref = screen_ref(self.h.user_data())
        return self.transport.messages[self.h.chat_id, ref["message_id"]]

    async def tap(self, data):
        await self.h.callback(data, message_id=self.screen()["message_id"])

    def rows(self):
        return [
            [button["callback_data"] for button in row]
            for row in self.screen()["reply_markup"]["inline_keyboard"]
        ]

    def assert_picker(self, count):
        message = self.screen()
        text = message["text"]
        self.assertIn("📝 Создать анонс", text)
        self.assertIn("Другие способы:", text)
        _, params = next(
            call
            for call in reversed(self.transport.calls)
            if call[0] in {"sendMessage", "editMessageText"}
        )
        self.assertEqual(params["parse_mode"], "HTML")
        self.assertEqual(params["text"].count("<a href="), 2)
        self.assertNotIn("https://", text)
        self.assertNotIn("\\", text)
        expected = [
            ("📝 Создать по личному шаблону", "pick_template"),
            ("➕ Новая площадка", "pl_pick_add"),
        ]
        self.assertEqual(len(message["entities"]), 2)
        for entity, (label, payload) in zip(message["entities"], expected, strict=True):
            offset = len(text[: text.index(label)].encode("utf-16-le")) // 2
            self.assertEqual(
                entity,
                {
                    "type": "text_link",
                    "offset": offset,
                    "length": len(label.encode("utf-16-le")) // 2,
                    "url": f"https://t.me/lekalo_test_bot?start={payload}",
                },
            )
        rows = self.rows()
        self.assertEqual(rows[-1], ["main_menu", "pl_pick_search"])
        choices = [row for row in rows if row[0].startswith("pl_pick:")]
        self.assertEqual(len(choices), count)
        self.assertTrue(all(len(row) == 1 for row in choices))
        self.assertFalse({"pl_pick_add", "pick_template"} & set(sum(rows, [])))

    async def test_empty_picker(self):
        await self.command("/new_anounce")
        self.assert_picker(0)

    async def test_paginated_picker_and_return_from_template_link(self):
        for index in range(1, 7):
            _seed_place(self.h, f"Зал {index} 🚀 & (А)", with_link=False)
        await self.command("/new_anounce")
        self.assert_picker(5)
        self.assertIn("1. Зал 1 🚀 & (А)", self.screen()["text"])
        await self.tap("pl_pickp:5")
        self.assert_picker(1)
        self.assertIn("6. Зал 6 🚀 & (А)", self.screen()["text"])
        self.assertNotIn("pl_pickp:10", sum(self.rows(), []))

        await self.assert_link_edits_screen("pick_template")
        self.assertIn("tp_pick_back", sum(self.rows(), []))
        await self.assert_duplicate_only_deletes_command("pick_template")
        await self.tap("tp_pick_back")
        self.assert_picker(1)
        self.assertIn("6. Зал 6", self.screen()["text"])

        await self.assert_link_edits_screen("pl_pick_add")
        await self.tap("pl_back")
        self.assert_picker(1)
        self.assertIn("6. Зал 6", self.screen()["text"])
        self.assertEqual(len(self.transport.messages), 1)

    async def assert_link_edits_screen(self, payload):
        mid = self.screen()["message_id"]
        start = len(self.transport.calls)
        await self.command(f"/start {payload}")
        calls = self.transport.calls[start:]
        self.assertEqual(
            [api for api, _ in calls], ["editMessageText", "deleteMessage"]
        )
        self.assertEqual(calls[0][1]["message_id"], mid)
        self.assertEqual(calls[1][1]["message_id"], self.user_message_id)

    async def assert_duplicate_only_deletes_command(self, payload):
        start = len(self.transport.calls)
        await self.command(f"/start {payload}")
        calls = self.transport.calls[start:]
        self.assertEqual([api for api, _ in calls], ["deleteMessage"])
        self.assertEqual(calls[0][1]["message_id"], self.user_message_id)

    def place_counts(self):
        with self.h.session_factory() as session:
            return tuple(
                session.scalar(select(func.count()).select_from(model))
                for model in (Place, PlaceAdmin)
            )

    async def test_direct_place_link_preserves_input_and_cannot_grant_rights(self):
        _seed_place(self.h)
        counts = self.place_counts()
        await self.command("/start pl_pick_add")
        self.assertEqual(load_place_session(self.h.user_id)["phase"], "create_input")
        await self.command("Новая сцена")
        before = load_place_session(self.h.user_id)
        self.assertEqual(before["phase"], "create_check")
        await self.assert_duplicate_only_deletes_command("pl_pick_add")
        self.assertEqual(load_place_session(self.h.user_id), before)
        self.assertEqual(self.place_counts(), counts)
        await self.tap("pl_back")
        self.assert_picker(1)

        await self.assert_link_edits_screen("pl_pick_add")
        await self.command("Новая сцена")
        await self.tap("pl_create_confirm")
        await self.command("Владимир")
        await self.command("ул. Строителей, 7")
        await self.command("https://example.com/scene")
        self.assertEqual(self.place_counts(), (counts[0] + 1, counts[1]))
        self.assertIsNotNone(_latest_draft(self.h).place_id)

    async def test_old_invite_and_new_links_preserve_draft(self):
        place_id = _seed_place(self.h)
        (token,) = _active_tokens(self.h, place_id)
        counts = self.place_counts()
        for attempt in range(2):
            await self.command(f"/start {token}")
            draft = _latest_draft(self.h)
            self.assertEqual(draft.place_id, place_id)
            self.assertEqual(self.place_counts(), counts)
            if attempt == 0:
                original = draft.id
            self.assertEqual(draft.id, original)
        await self.command("/start pl_pick_add")
        self.assertEqual(load_place_session(self.h.user_id)["phase"], "create_input")
        await self.command("/start pick_template")
        self.assertIn("tp_pick_back", sum(self.rows(), []))
        await self.tap("tp_pick_back")
        self.assert_picker(1)
        self.assertEqual(_latest_draft(self.h).id, original)
        self.assertEqual(self.place_counts(), counts)

        with self.h.session_factory() as session:
            self.assertEqual(
                session.scalar(select(func.count(AnnouncementDraft.id))), 1
            )

    async def test_personal_link_opens_existing_constructor(self):
        await self.command("/start pick_template")
        choice = next(row[0] for row in self.rows() if row[0].startswith("tp_pick:"))
        await self.tap(choice)
        draft = _latest_draft(self.h)
        self.assertIsNotNone(draft)
        self.assertIsNone(draft.place_id)
        self.assertIsNotNone(self.h.dialog_state())

    async def test_template_link_mid_creation_is_noop(self):
        await self.command("/start pick_template")
        await self.tap("tp_create")
        before = load_template_session(self.h.user_id)
        self.assertEqual(before["phase"], "await_new_name")
        await self.assert_duplicate_only_deletes_command("pick_template")
        self.assertEqual(load_template_session(self.h.user_id), before)

    async def test_old_transfer_link_keeps_approval_flow(self):
        place_id = _seed_place(self.h)
        with self.h.session_factory() as session:
            result = create_admin_transfer(
                session,
                actor_telegram_user_id=OWNER_TG,
                place_id=place_id,
                username="stranger",
            )
        transfer_id = result.transfer.transfer_id
        counts = self.place_counts()
        await self.command("/start pick_template")
        await self.command(f"/start tf_{transfer_id}_{result.invite_token}")
        with self.h.session_factory() as session:
            transfer = get_transfer_view(session, transfer_id)
        self.assertTrue(transfer.awaiting_initiator_approval)
        self.assertEqual(self.place_counts(), counts)

    async def test_failed_edit_retires_source_keyboard(self):
        await self.command("/new_anounce")
        old_id = self.screen()["message_id"]
        self.transport.reject_next_text_edit = True
        start = len(self.transport.calls)
        await self.command("/start pick_template")
        calls = self.transport.calls[start:]
        self.assertEqual(
            [api for api, _ in calls],
            ["editMessageText", "sendMessage", "deleteMessage", "deleteMessage"],
        )
        self.assertEqual(calls[-1][1]["message_id"], old_id)
        self.assertEqual(len(self.transport.messages), 1)
        self.assertIn("tp_pick_back", sum(self.rows(), []))

    async def test_group_start_does_not_activate_private_scenarios(self):
        await self.command("/new_anounce")
        start = len(self.transport.calls)
        for payload in ("pick_template", "pl_pick_add"):
            await self.h.text(
                f"/start {payload}", chat_type="group", chat_id=-self.h.chat_id
            )
        self.assertEqual(self.transport.calls[start:], [])
        self.assert_picker(0)

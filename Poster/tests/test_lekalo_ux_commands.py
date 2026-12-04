"""Команды на действительном маршруте Application.process_update."""

import json
import unittest
from types import SimpleNamespace
from typing import Any, cast

from telegram import Bot
from telegram.ext import Application
from telegram.request import BaseRequest, RequestData

from bot import post_init_set_my_commands
from handlers.main_menu import main_menu_keyboard
from tests import ui_texts_expect as cat
from tests.integration_harness import Harness, scenario_test
from utils import screen


class UserCommandNavigationTests(unittest.TestCase):
    @scenario_test
    async def test_new_anounce_uses_main_menu_picker(self, h: Harness) -> None:
        await h.text("/start")
        await h.callback("pick_place")
        expected = h.screen_text(), h.screen_buttons()
        await h.text("/start")
        await h.callback("manage")
        await h.callback("manage_places")
        await h.text("/new_anounce")
        self.assertEqual((h.screen_text(), h.screen_buttons()), expected)
        await h.callback("main_menu")
        self.assertEqual(h.screen_text(), cat.text("menu.main"))
        await h.text("/new_anounce")
        self.assertEqual((h.screen_text(), h.screen_buttons()), expected)

    @scenario_test
    async def test_start_reuses_the_existing_screen(self, h: Harness) -> None:
        await h.text("/start")
        await h.callback("manage")
        screen_id = h.screen_message_id()
        sent = len(h.screens())
        update = await h.text_from_below("/start")
        self.assertEqual(h.screen_message_id(), screen_id)
        self.assertEqual(h.screen_text(), cat.text("menu.main"))
        self.assertIn(
            cast(int, getattr(update.effective_message, "message_id")), h.deleted_ids()
        )
        self.assertEqual(
            len([s for s in h.screens()[sent:] if s["type"] == "message"]), 0
        )

    @scenario_test
    async def test_start_never_edits_a_screen_from_another_chat(
        self, h: Harness
    ) -> None:
        from utils import screen

        await h.text("/start")
        await h.callback("manage")
        await h.restart()
        start = len(h.calls)
        group_id = -3001
        await h.text("/start", chat_id=group_id, chat_type="group")
        self.assertFalse(any(c.get("chat_id") == h.chat_id for c in h.calls[start:]))
        ref, _ = screen.load_state(h.user_id)
        self.assertIsNotNone(ref)
        assert ref is not None
        self.assertEqual(ref["chat_id"], group_id)
        self.assertTrue(
            any(
                c["type"] == "message"
                and c.get("chat_id") == group_id
                and ref["message_id"] in h.bot.call_message_ids.get(id(c), ())
                for c in h.calls[start:]
            )
        )

    @scenario_test
    async def test_start_exits_delivered_editor_after_restart(self, h: Harness) -> None:
        from tests.test_stage254_field_edit_inplace import (
            _delivered,
            _only_active,
            _open_input,
        )

        await h.text("/start")
        draft, bricks = await _delivered(h, photos=0)
        active = _only_active(h, draft.id)
        await _open_input(h, active.id, bricks["title"])
        await h.restart()
        await h.text("/start")
        self.assertEqual(h.screen_text(), cat.text("menu.main"))
        self.assertEqual(h.live_callbacks("anf_"), [])
        self.assertNotIn(active.message_ids[0], h.deleted_ids())
        self.assertIsNone(h.dialog_state(name="announcement_wizard"))

    @scenario_test
    async def test_switching_from_pending_report_does_not_consume_picker_search(
        self, h: Harness
    ) -> None:
        await h.text("/start")
        await h.text("/report")
        await h.callback("rp_compose")
        await h.text("/new_anounce")
        await h.callback("pl_pick_search")
        await h.text("Несуществующая площадка")
        self.assertIn("Несуществующая площадка", h.screen_text())
        self.assertNotIn(cat.text("report.screen.confirm"), h.screen_text())
        await h.text("/report")
        cat.assert_shows(self, h.screen_text(), "report.screen.start")

    @scenario_test
    async def test_new_anounce_drops_pending_draft_input_not_saved_draft(
        self, h: Harness
    ) -> None:
        from announcement_store import (
            build_announcement_fields,
            list_announcement_drafts,
        )
        from tests.test_stage262_public_deep_link import _active_tokens, _seed_place

        venue_id = _seed_place(h)
        token = _active_tokens(h, venue_id)[0]
        await h.text(f"/start {token}")
        await h.text("Название моего концерта")
        with h.session_factory() as session:
            before = list_announcement_drafts(session, actor_telegram_user_id=h.user_id)
        self.assertEqual(len(before), 1)

        await h.text("/report")
        cat.assert_shows(self, h.screen_text(), "report.screen.start")
        await h.callback("rp_cancel")
        await h.text("/new_anounce")
        cat.assert_shows(self, h.screen_text(), "places.pick.title")
        self.assertIsNone(h.dialog_state(name="announcement_wizard"))
        with h.session_factory() as session:
            after = list_announcement_drafts(session, actor_telegram_user_id=h.user_id)
            fields = build_announcement_fields(
                session, actor_telegram_user_id=h.user_id, draft_id=before[0].draft_id
            )
        self.assertEqual(after, before)
        self.assertIn("Название моего концерта", [field.raw_value for field in fields])
        await h.callback("main_menu")
        await h.text(f"/start {token}")
        with h.session_factory() as session:
            reopened = list_announcement_drafts(
                session, actor_telegram_user_id=h.user_id
            )
        self.assertEqual([draft.draft_id for draft in reopened], [before[0].draft_id])


class RecordingCommandRequest(BaseRequest):
    """Захватывает сериализацию PTB на границе запроса, без сети."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def read_timeout(self) -> float | None:
        return None

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        read_timeout: object = None,
        write_timeout: object = None,
        connect_timeout: object = None,
        pool_timeout: object = None,
    ) -> tuple[int, bytes]:
        assert method == "POST"
        assert request_data is not None
        self.calls.append((url.rsplit("/", 1)[-1], request_data.json_parameters))
        return 200, b'{"ok": true, "result": true}'


class CommandRequestContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_commands_bot_api_wire_format(self) -> None:
        request = RecordingCommandRequest()
        bot = Bot("123456:synthetic_test_token", request=request)
        await post_init_set_my_commands(cast(Application, SimpleNamespace(bot=bot)))
        self.assertEqual([name for name, _ in request.calls], ["setMyCommands"] * 2)
        expected = [
            {"command": "new_anounce", "description": "Создать анонс"},
            {"command": "menu", "description": "Главное меню"},
            {"command": "report", "description": "Сообщить о проблеме"},
        ]
        for (_, data), language in zip(request.calls, (None, "ru"), strict=True):
            self.assertEqual(json.loads(data["scope"]), {"type": "all_private_chats"})
            self.assertEqual(json.loads(data["commands"]), expected)
            self.assertEqual(data.get("language_code"), language)


class MenuScreenRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_delete_and_markup_removal_on_ptb_wire(self) -> None:
        class MenuRequest(RecordingCommandRequest):
            async def do_request(self, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
                await super().do_request(*args, **kwargs)
                name, _ = self.calls[-1]
                if name == "sendMessage":
                    return (
                        200,
                        b'{"ok":true,"result":{"message_id":17,"date":1,"chat":{"id":7,"type":"private"},"text":"Menu"}}',
                    )
                if name == "deleteMessage":
                    return (
                        400,
                        b'{"ok":false,"error_code":400,"description":"Bad Request: message cannot be deleted"}',
                    )
                return 200, b'{"ok":true,"result":true}'

        request = MenuRequest()
        bot = Bot("123456:synthetic_test_token", request=request)
        fresh = await screen.send_screen(bot, 7, "Menu", main_menu_keyboard())
        self.assertEqual(fresh.message_id, 17)
        self.assertTrue(await screen.retire_screen(bot, 7, 11))
        self.assertEqual(
            [name for name, _ in request.calls],
            ["sendMessage", "deleteMessage", "editMessageReplyMarkup"],
        )
        self.assertEqual(
            json.loads(request.calls[0][1]["reply_markup"]),
            main_menu_keyboard().to_dict(),
        )
        for _, fields in request.calls[1:]:
            self.assertEqual(int(fields["chat_id"]), 7)
            self.assertEqual(int(fields["message_id"]), 11)
        self.assertNotIn("reply_markup", request.calls[-1][1])

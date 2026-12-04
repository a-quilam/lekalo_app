"""Fresh /menu through the production dispatcher, with a disposable SQLite DB."""

import asyncio
import unittest
from unittest.mock import patch

from telegram.error import BadRequest, TimedOut

from tests import ui_texts_expect as cat
from tests.integration_harness import Harness, make_text_update, scenario_test
from utils import screen


class FreshMenuTests(unittest.TestCase):
    @scenario_test
    async def test_each_command_sends_new_full_menu_then_deletes_old(self, h: Harness):
        first = await h.text("/menu")
        first_id = h.screen_message_id()
        self.assertIsNotNone(first_id)
        self.assertEqual(h.screen_text(), cat.text("menu.main"))
        first_buttons = h.screen_buttons()
        self.assertEqual(len(first_buttons), 4)
        calls_at = len(h.calls)
        second = await h.text("/menu")
        second_id = h.screen_message_id()
        self.assertNotEqual(second_id, first_id)
        self.assertEqual(h.screen_buttons(), first_buttons)
        new_calls = h.calls[calls_at:]
        self.assertEqual(
            [c["type"] for c in new_calls],
            ["message", "delete_message", "delete_message"],
        )
        assert first.message is not None and second.message is not None
        self.assertEqual(h.deleted_ids()[-2:], [first_id, second.message.message_id])
        self.assertIn(first.message.message_id, h.deleted_ids())
        self.assertNotIn(second_id, h.deleted_ids())
        self.assertEqual(screen.load_state(h.user_id)[0], h.user_data()["screen"])

    @scenario_test
    async def test_refused_deletion_disables_old_callbacks_after_restart(
        self, h: Harness
    ):
        await h.text("/start")
        old = h.screen_message_id()
        h.bot.errors_by_type["delete_message"] = BadRequest("Message can't be deleted")
        await h.text("/menu")
        new = h.screen_message_id()
        self.assertNotEqual(new, old)
        self.assertTrue(
            any(
                c["type"] == "edit_markup"
                and c["message_id"] == old
                and c.get("reply_markup") is None
                for c in h.calls
            )
        )
        await h.restart()
        start = len(h.calls)
        await h.callback("manage", message_id=old)
        self.assertEqual([c["type"] for c in h.calls[start:]], ["callback_answer"])
        await h.callback("manage", message_id=new)
        self.assertEqual(h.screen_text(), cat.text("menu.manage"))

    @scenario_test
    async def test_send_failure_is_not_an_exit_or_a_delete(self, h: Harness):
        await h.text("/start")
        await h.callback("manage")
        old = screen.load_state(h.user_id)
        calls_at = len(h.calls)
        h.bot.errors_by_type["message"] = TimedOut()
        await h.text("/menu")
        del h.bot.errors_by_type["message"]
        self.assertEqual(h.calls[calls_at:], [])
        self.assertEqual(screen.load_state(h.user_id), old)
        await h.callback("manage_places", message_id=h.screen_message_id())
        self.assertNotEqual(h.screen_text(), cat.text("menu.manage"))

    @scenario_test
    async def test_db_failure_retires_only_uncommitted_new_menu(self, h: Harness):
        await h.text("/start")
        old = screen.load_state(h.user_id)
        calls_at = len(h.calls)
        with patch.object(screen, "save_state", return_value=False):
            await h.text("/menu")
        self.assertEqual(
            [c["type"] for c in h.calls[calls_at:]], ["message", "delete_message"]
        )
        self.assertEqual(screen.load_state(h.user_id), old)
        self.assertNotIn(h.screen_message_id(), h.deleted_ids())

    @scenario_test
    async def test_same_update_after_restart_does_not_send_another_menu(
        self, h: Harness
    ):
        first = await h.text("/menu")
        old = h.screen_message_id()
        await h.restart()
        calls_at = len(h.calls)
        await h.feed(first)
        self.assertFalse(any(c["type"] == "message" for c in h.calls[calls_at:]))
        await h.text("/menu")
        self.assertNotEqual(h.screen_message_id(), old)
        self.assertIn(old, h.deleted_ids())

    @scenario_test
    async def test_parallel_commands_and_replay_leave_one_menu(self, h: Harness):
        def command(number):
            return make_text_update(
                "/menu",
                chat_id=h.chat_id,
                user_id=h.user_id,
                update_id=number,
                message_id=number,
            )

        first, second = command(501), command(502)
        await asyncio.gather(h.feed(first), h.feed(second), h.feed(second))
        menus = [c for c in h.calls if c["type"] == "message"]
        self.assertEqual(len(menus), 2)
        ids = [h.bot.call_message_ids[id(c)][0] for c in menus]
        self.assertIn(ids[0], h.deleted_ids())
        self.assertNotIn(ids[1], h.deleted_ids())
        self.assertEqual(h.screen_message_id(), ids[1])

    @scenario_test
    async def test_never_touches_foreign_chat_ref_or_unconfirmed_input(
        self, h: Harness
    ):
        foreign = -81
        await h.text("/start", chat_id=foreign, chat_type="group")
        ref = screen.load_state(h.user_id)[0]
        self.assertIsNotNone(ref)
        assert ref is not None
        self.assertEqual(ref["chat_id"], foreign)
        calls_at = len(h.calls)
        await h.text("/menu")
        for call in h.calls[calls_at:]:
            if call["type"] in {"message", "delete_message", "edit_markup"}:
                args = call.get("args") or ()
                self.assertEqual(
                    call.get("chat_id", args[0] if args else None), h.chat_id
                )
        self.assertNotIn(ref["message_id"], h.deleted_ids())

    @scenario_test
    async def test_cleanup_retries_known_screen_after_network_failure_and_restart(
        self, h: Harness
    ):
        await h.text("/menu")
        old = h.screen_message_id()
        for kind in ("delete_message", "edit_markup"):
            h.bot.errors_by_type[kind] = TimedOut()
        await h.text("/menu")
        self.assertNotIn(old, h.deleted_ids())
        h.bot.errors_by_type.clear()
        await h.restart()
        await h.text("/menu")
        self.assertIn(old, h.deleted_ids())
        self.assertNotIn(h.screen_message_id(), h.deleted_ids())

    @scenario_test
    async def test_rich_help_with_verified_chat_is_retired_after_restart(
        self, h: Harness
    ):
        await h.text("/start")
        await h.callback("help")
        rich_id = screen.load_rich_temp(h.user_id)
        self.assertIsNotNone(rich_id)
        await h.restart()
        await h.text("/menu")
        self.assertIn(rich_id, h.deleted_ids())
        self.assertIsNone(screen.load_rich_temp(h.user_id))

    @scenario_test
    async def test_editing_text_announcement_closes_without_touching_snapshot(
        self, h: Harness
    ):
        from announcement_instances import list_instances
        from tests.test_stage254_field_edit_inplace import (
            _delivered,
            _only_active,
            _open_input,
            _stored,
        )

        await h.text("/start")
        draft, bricks = await _delivered(h, photos=0)
        instance = _only_active(h, draft.id)
        await _open_input(h, instance.id, bricks["title"])
        await h.text("Сохранённая правка заголовка")
        edited = _stored(h, draft.id).publication_text
        self.assertIn("Сохранённая правка заголовка", edited)
        await _open_input(h, instance.id, bricks["title"])
        await h.restart()
        await h.text("/menu")
        self.assertEqual(_stored(h, draft.id).publication_text, edited)
        self.assertEqual(h.bot.content_text(h.chat_id, instance.message_ids[0]), edited)
        self.assertTrue(set(instance.message_ids).isdisjoint(h.deleted_ids()))
        self.assertEqual(h.live_callbacks("anq_"), [])
        with h.session_factory() as session:
            self.assertTrue(
                all(i.is_archived for i in list_instances(session, draft.id))
            )

    @scenario_test
    async def test_menu_retires_album_panel_not_album_after_cold_restart(
        self, h: Harness
    ):
        from tests.test_stage254_field_edit_inplace import _delivered, _only_active

        await h.text("/start")
        draft, _ = await _delivered(h, photos=2)
        instance = _only_active(h, draft.id)
        self.assertEqual(len(instance.message_ids), 2)
        await h.restart()
        await h.text("/menu")
        self.assertTrue(set(instance.message_ids).isdisjoint(h.deleted_ids()))
        self.assertIn(instance.panel_message_id, h.deleted_ids())
        self.assertEqual(h.live_callbacks("anp_"), [])

    @scenario_test
    async def test_draft_survives_menu_and_deep_link_recovers_it(self, h: Harness):
        from announcement_store import build_announcement_fields
        from tests.test_stage262_public_deep_link import (
            _active_tokens,
            _drafts,
            _seed_place,
        )

        place_id = _seed_place(h)
        (token,) = _active_tokens(h, place_id)
        await h.text(f"/start {token}")
        await h.text("Текст незавершённого анонса")
        (draft,) = _drafts(h, h.user_id)
        await h.text("/menu")
        self.assertIsNone(h.dialog_state(name="announcement_wizard"))
        unmatched = await h.text("Этот ввод никуда не записывается")
        assert unmatched.message is not None
        self.assertNotIn(unmatched.message.message_id, h.deleted_ids())
        with h.session_factory() as session:
            fields = build_announcement_fields(
                session, actor_telegram_user_id=h.user_id, draft_id=draft.draft_id
            )
        self.assertIn("Текст незавершённого анонса", [f.raw_value for f in fields])
        await h.text(f"/start {token}")
        self.assertEqual([d.draft_id for d in _drafts(h, h.user_id)], [draft.draft_id])
        self.assertNotEqual(h.screen_text(), cat.text("menu.main"))

    @scenario_test
    async def test_brick_input_is_paused_durably_and_reopens(self, h: Harness):
        from brick_state import load_brick_session

        await h.text("/bricks")
        await h.callback("bk_create")
        await h.text("Название незавершённого кирпичика")
        before = load_brick_session(h.user_id)
        assert before is not None
        self.assertEqual(before["draft"]["title"], "Название незавершённого кирпичика")
        await h.text("/menu")
        await h.restart()
        self.assertIsNone(load_brick_session(h.user_id))
        await h.text("Не код кирпичика")
        current = h.screen_message_id()
        await h.text("/menu")
        await h.callback("manage", message_id=h.screen_message_id())
        await h.callback("manage_bricks", message_id=h.screen_message_id())
        resumed = load_brick_session(h.user_id)
        assert resumed is not None
        self.assertEqual(resumed["draft"], before["draft"])
        self.assertIn(current, h.deleted_ids())

    @scenario_test
    async def test_paused_report_reopens_with_entered_text(self, h: Harness):
        await h.text("/start")
        await h.text("/report")
        await h.callback("rp_compose")
        await h.text("Описание незавершённого репорта")
        await h.text("/menu")
        await h.restart()
        await h.text("/start")
        await h.text("/report")
        cat.assert_shows(self, h.screen_text(), "report.screen.confirm")
        from handlers.report import REPORT_PAYLOAD_KEY

        forms = (screen.load_payload(h.user_id) or {})[REPORT_PAYLOAD_KEY]
        self.assertEqual(
            forms[str(h.chat_id)]["text"], "Описание незавершённого репорта"
        )

    @scenario_test
    async def test_menu_waits_for_album_send_already_in_flight(self, h: Harness):
        from tests.test_stage254_field_edit_inplace import (
            CONTENT,
            SPECS,
            _answer_questions,
            _choose_personal,
            _latest_draft,
            _seed_personal_template,
            _seed_place,
            _start_to_template,
            _stored,
        )

        await h.text("/start")
        place_id, _ = _seed_place(h)
        template_id, _, _ = _seed_personal_template(
            h, name="Альбом", specs=SPECS, content=CONTENT
        )
        await _start_to_template(h, place_id)
        await _choose_personal(h, template_id)
        await _answer_questions(h)
        entered, release = asyncio.Event(), asyncio.Event()
        original = h.bot.send_media_group

        async def hold(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        with patch.object(h.bot, "send_media_group", side_effect=hold):
            await h.photo("album-1", media_group_id="pending")
            await h.photo("album-2", media_group_id="pending")
            await asyncio.wait_for(entered.wait(), 3)
            menu = asyncio.create_task(h.text("/menu"))
            try:
                await asyncio.sleep(0)
                self.assertFalse(menu.done())
            finally:
                release.set()
            await asyncio.wait_for(menu, 3)
        stored = _stored(h, _latest_draft(h).id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertEqual(len([c for c in h.calls if c["type"] == "media_group"]), 1)
        self.assertEqual(h.screen_text(), cat.text("menu.main"))

    @scenario_test
    async def test_unscoped_legacy_help_is_never_deleted_in_current_chat(
        self, h: Harness
    ):
        screen.remember_rich_temp(h.user_id, h.user_data(), 404)
        await h.restart()
        await h.text("/start")
        self.assertNotIn(404, h.deleted_ids())

    @scenario_test
    async def test_archived_panel_retried_after_restart(self, h: Harness):
        from announcement_instances import get_instance
        from tests.test_stage254_field_edit_inplace import _delivered, _only_active

        await h.text("/start")
        draft, _ = await _delivered(h, photos=2)
        instance = _only_active(h, draft.id)
        h.bot.errors_by_type.update(delete_message=TimedOut(), edit_markup=TimedOut())
        command = await h.text("/menu")
        with h.session_factory() as session:
            archived = get_instance(session, instance.id)
            assert archived is not None
            self.assertTrue(archived.is_archived)
        self.assertNotIn(instance.panel_message_id, h.deleted_ids())
        h.bot.errors_by_type.clear()
        await h.restart()
        await h.feed(command)
        self.assertIn(instance.panel_message_id, h.deleted_ids())
        self.assertTrue(set(instance.message_ids).isdisjoint(h.deleted_ids()))

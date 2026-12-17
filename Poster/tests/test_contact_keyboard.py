"""Contact shortcut: real PTB updates/markup, temporary harness database."""

import json
import unittest

from telegram import MessageEntity, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update

from tests.integration_harness import inline_buttons, make_text_update, scenario_test
from tests.test_stage27b_announcement_ui import (
    _callback,
    _latest_draft,
    _no_photos,
    _seed_personal_template,
)
from tests.test_stage254_field_edit_inplace import _only_active, _open_input

LABEL = "Отправить мой ник"


def sends(h, cls, start=0):
    return [
        c
        for c in h.calls[start:]
        if c["type"] == "message" and isinstance(c.get("reply_markup"), cls)
    ]


async def start_contact(h):
    template, _, _ = _seed_personal_template(h, content="[контакт]\n[куратор]")
    await h.callback(f"tp_pick:{template}")
    assert "Контакт" in h.screen_text(), h.screen_text()


async def press(h):
    data = make_text_update(LABEL, chat_id=h.chat_id, user_id=h.user_id).to_dict()
    data["message"]["from"]["username"] = "example_1"
    data["message"]["forward_origin"] = {
        "type": "user",
        "date": 1,
        "sender_user": {
            "id": 1122,
            "first_name": "Other",
            "username": "not_me",
            "is_bot": False,
        },
    }
    await h.feed(Update.de_json(data, None))


class ContactKeyboardTest(unittest.TestCase):
    @scenario_test
    async def test_wizard_restart_and_stale_press_on_curator(self, h):
        await start_contact(h)
        offers = sends(h, ReplyKeyboardMarkup)
        self.assertEqual(len(offers), 1)
        self.assertEqual(
            json.loads(offers[0]["reply_markup"].to_json())["keyboard"],
            [[{"text": LABEL}]],
        )
        await h.restart()
        start = len(h.calls)
        await press(h)
        self.assertIn("Куратор", h.screen_text())
        removals = sends(h, ReplyKeyboardRemove, start)
        self.assertEqual(len(removals), 1)
        self.assertTrue(
            json.loads(removals[0]["reply_markup"].to_json())["remove_keyboard"]
        )
        self.assertFalse(sends(h, ReplyKeyboardMarkup, start))
        revision = _latest_draft(h).revision
        await press(h)
        self.assertEqual(_latest_draft(h).revision, revision)
        await h.text("Другой куратор")
        await _no_photos(h)
        post = " ".join(h.delivered_posts().values())
        self.assertIn("@example_1", post)
        self.assertNotIn("not_me", post)
        self.assertNotIn(LABEL, post)

    @scenario_test
    async def test_place_link_can_open_directly_on_contact(self, h):
        from tests.test_stage26_b2_catalogs_ui import _set_standard_texts
        from tests.test_stage262_public_deep_link import (
            OWNER_TG,
            _active_tokens,
            _seed_place,
        )

        venue_id = _seed_place(h)
        _set_standard_texts(
            h,
            venue_id,
            content="[контакт]\n[куратор]",
            extended_content=None,
            tg=OWNER_TG,
        )
        token = _active_tokens(h, venue_id)[0]
        await h.text(f"/start {token}")
        self.assertIn("Контакт", h.screen_text())
        await h.restart()
        await press(h)
        self.assertIn("Куратор", h.screen_text())

    @scenario_test
    async def test_group_report_accepts_contact_button_label_as_text(self, h):
        group = {"chat_id": -3001, "chat_type": "group"}
        await h.text("/report", **group)
        await h.callback("rp_compose", **group)
        await h.text(LABEL, **group)
        self.assertTrue(
            any(
                cb == "rp_send"
                for call in h.calls
                if call.get("chat_id") == group["chat_id"]
                for _, cb in inline_buttons(call.get("reply_markup"))
            )
        )

    @scenario_test
    async def test_report_suspends_and_restores_wizard(self, h):
        await start_contact(h)
        start = len(h.calls)
        await h.text("/report")
        self.assertEqual(len(sends(h, ReplyKeyboardRemove, start)), 1)
        await h.callback("rp_compose")
        revision = _latest_draft(h).revision
        await press(h)
        self.assertEqual(_latest_draft(h).revision, revision)
        self.assertNotIn("rp_send", [cb for _, cb in h.screen_buttons()])
        await h.callback("rp_cancel")
        self.assertEqual(len(sends(h, ReplyKeyboardMarkup, start)), 1)
        await press(h)
        self.assertIn("Куратор", h.screen_text())

    @scenario_test
    async def test_navigation_and_commands_remove_after_restart(self, h):
        for action in (
            "aw_qskip",
            "aw_qback",
            "pick_place",
            "main_menu",
            "/cancel",
            "/start",
            "/help",
        ):
            with self.subTest(action=action):
                await h.text("/cancel")
                await start_contact(h)
                start = len(h.calls)
                if action.startswith("/"):
                    await h.restart()
                    await h.text(action)
                elif action.startswith("aw_"):
                    await h.callback(_callback(h, action))
                else:
                    # No live wizard intercepting an old picker callback.
                    await h.restart()
                    await h.callback(action)
                self.assertEqual(len(sends(h, ReplyKeyboardRemove, start)), 1)
                revision = _latest_draft(h).revision
                await press(h)
                self.assertEqual(_latest_draft(h).revision, revision)

    @scenario_test
    async def test_contact_button_obeys_delivered_capacity(self, h):
        # ТЗ §14: лимита подписи 1024 больше нет — отказ только вне Rich-ёмкости.
        # Контент доставляется (32762 < 32768), а добавление @ника выталкивает
        # его за ёмкость: правка не применяется, пост и ввод целы.
        template, _, _ = _seed_personal_template(h, content="а" * 32762 + "[контакт]")
        await h.callback(f"tp_pick:{template}")
        await h.text("Я")
        await h.photo("photo-for-caption")
        draft = _latest_draft(h)
        instance = _only_active(h, draft.id)
        before = h.delivered_posts()
        await _open_input(h, instance.id, 9)
        await press(h)
        self.assertEqual(h.delivered_posts(), before)
        await h.callback(h.live_callbacks("anq_cancel:")[0])
        self.assertTrue(h.live_callbacks("anf_sel:"))
        self.assertEqual(h.delivered_posts(), before)

    @scenario_test
    async def test_editor_no_username_manual_cancel_and_save(self, h):
        await start_contact(h)
        await h.text("Первый")
        await h.callback(_callback(h, "aw_qskip"))
        await _no_photos(h)
        draft = _latest_draft(h)
        instance = _only_active(h, draft.id)
        start = len(h.calls)
        select = await _open_input(h, instance.id, 9)
        await h.callback(select)
        self.assertEqual(len(sends(h, ReplyKeyboardMarkup, start)), 1)
        revision = _latest_draft(h).revision
        hint_start = len(h.calls)
        await h.text(LABEL)  # sender has no username
        await h.text(LABEL)
        self.assertEqual(_latest_draft(h).revision, revision)
        hints = [c for c in h.calls[hint_start:] if "вручную" in str(c)]
        self.assertEqual(len(hints), 1)
        await h.callback(h.live_callbacks("anq_abort")[0])
        self.assertEqual(len(sends(h, ReplyKeyboardRemove, start)), 1)
        await _open_input(h, instance.id, 9)
        start = len(h.calls)
        await h.text("Имя", entities=[MessageEntity("bold", 0, 3)])
        self.assertIn("<b>Имя</b>", " ".join(h.delivered_posts().values()))
        self.assertEqual(len(sends(h, ReplyKeyboardRemove, start)), 1)
        await _open_input(h, instance.id, 9)
        start = len(h.calls)
        await h.text("/report")
        self.assertEqual(len(sends(h, ReplyKeyboardRemove, start)), 1)
        await h.callback("rp_cancel")
        self.assertEqual(len(sends(h, ReplyKeyboardMarkup, start)), 1)
        await h.restart()
        await press(h)
        self.assertTrue(h.live_callbacks("anf_sel:"))
        self.assertIn("@example_1", " ".join(h.delivered_posts().values()))

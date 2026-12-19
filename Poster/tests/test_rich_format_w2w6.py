# tests/test_rich_format_w2w6.py
"""
ТЗ rich-формата W2–W6 — регрессионные тесты нового формата доставки.

Проверяется пользовательский результат через настоящее приложение, FakeBot и
временную SQLite (`tests/integration_harness.py`); реальная `post_bot.db`,
`.env` и сеть Telegram не используются.

Что закрепляется:

- **Матрица формата (ТЗ §2.1):** пороги 4096 (без фото) и 1024 (с фото) —
  УСЛОВИЕ ПЕРЕХОДА в Rich Message, а не отказ. Отказ — только больше десяти
  фото или вне Rich-ёмкости (ТЗ §14).
- **Доставка (W2/W3):** 1 фото + 5475 символов доставляется РОВНО ОДНИМ
  `sendRichMessage`; фактический формат попадает в прогресс публикации и в
  экземпляр (`delivery_format`), управление живёт на самом сообщении.
- **Правка на месте (W5):** Rich→Rich правится `editMessageText` с параметром
  `rich_message` (`edit_rich_message`), без новой отправки: адреса и
  поколение экземпляра не меняются, обновляется отпечаток содержимого.
- **Отказ вместимости (W6):** текст длиннее 32768 кодовых точек не
  доставляется: короткая причина (`wizard.length_refusal.*`), анонс и ввод
  целы, значение остаётся в незавершённой правке.

Запуск из каталога Poster:
    .venv/bin/python -m unittest tests.test_rich_format_w2w6 -v
"""

from __future__ import annotations

import asyncio
import unittest

from delivery import (
    ANNOUNCEMENT_PHOTO_LIMIT,
    delivery_fingerprint,
    needs_control_panel,
)
from tests import ui_texts_expect as cat

try:
    import announcement_controls as controls
    from announcement_format import (
        RICH_TEXT_LIMIT,
        AnnouncementFormat,
        AnnouncementPhotoLimitError,
        AnnouncementRichLimitError,
        build_delivery_plan,
        choose_announcement_format,
    )
    from tests.integration_harness import (
        HARNESS_IMPORT_ERROR,
        scenario_test,
    )
    from tests.test_poster2_delivery import _stored, _to_photo_step
    from tests.test_stage25_delivery_instances import _only_active

    INTEGRATION_IMPORT_ERROR = HARNESS_IMPORT_ERROR
except Exception as exc:  # noqa: BLE001 — причина попадает в skip-сообщение
    INTEGRATION_IMPORT_ERROR = str(exc)


# Значение из ТЗ (приёмка): больше подписи к фото (1024) и прежнего
# порога 4096, но внутри Rich-ёмкости — доставляется расширенным форматом.
E2E_LONG_VALUE = "а" * 5475
# Больше Rich-ёмкости: доставить нельзя ни одним форматом (ТЗ §14).
OVER_CAPACITY_VALUE = "а" * (RICH_TEXT_LIMIT + 100)


# --- матрица формата (ТЗ §2.1) ---------------------------------------------


class FormatMatrixTests(unittest.TestCase):
    """Пороги 4096/1024 переключают формат; отказ — только лимиты продукта."""

    def test_matrix_boundaries(self) -> None:
        choose = choose_announcement_format
        self.assertEqual(choose(4095, 0), AnnouncementFormat.TEXT)
        self.assertEqual(choose(4096, 0), AnnouncementFormat.TEXT)
        self.assertEqual(choose(4097, 0), AnnouncementFormat.RICH)
        self.assertEqual(choose(1023, 1), AnnouncementFormat.PHOTO)
        self.assertEqual(choose(1024, 1), AnnouncementFormat.PHOTO)
        self.assertEqual(choose(1025, 1), AnnouncementFormat.RICH)
        self.assertEqual(choose(1023, 2), AnnouncementFormat.ALBUM)
        self.assertEqual(choose(1025, 2), AnnouncementFormat.RICH)

    def test_eleven_photos_are_refused(self) -> None:
        with self.assertRaises(AnnouncementPhotoLimitError):
            choose_announcement_format(100, ANNOUNCEMENT_PHOTO_LIMIT + 1)

    def test_rich_plan_carries_html_and_media(self) -> None:
        # 2 фото + текст больше подписи (1024) — формат RICH (ТЗ §2.1).
        plan = build_delivery_plan(f"<p>{'а' * 5000}</p>", ["p1", "p2"])
        self.assertIs(plan.format, AnnouncementFormat.RICH)
        payload = plan.rich_payload
        self.assertIsNotNone(payload)
        assert payload is not None
        # HTML несут как есть (преобразованный), медиа — отдельным списком.
        self.assertIn("а" * 100, str(payload.get("html")))
        self.assertEqual(len(payload.get("media") or []), 2, "медиа в payload")
        # ТЗ §5.3: Rich — одна операция, одно сообщение.
        self.assertEqual(plan.operation_count, 1)
        self.assertEqual(plan.expected_message_count, 1)
        self.assertFalse(plan.needs_control_panel, "у Rich нет отдельной панели")

    def test_text_plan_has_no_rich_payload(self) -> None:
        plan = build_delivery_plan("<p>Короткий</p>", [])
        self.assertIs(plan.format, AnnouncementFormat.TEXT)
        self.assertIsNone(plan.rich_payload)

    def test_over_capacity_is_refused(self) -> None:
        with self.assertRaises(AnnouncementRichLimitError) as caught:
            build_delivery_plan(f"<p>{OVER_CAPACITY_VALUE}</p>", [])
        self.assertEqual(caught.exception.check.reason, "text")


# --- W2/W3: доставка 1 фото + 5475 символов --------------------------------


@unittest.skipIf(
    INTEGRATION_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_IMPORT_ERROR}",
)
class RichDeliveryE2ETests(unittest.TestCase):
    """Длинный контент доставляется Rich Message и учитывается экземпляром."""

    @scenario_test
    async def test_one_photo_5475_chars_is_one_rich_message(self, h) -> None:
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=E2E_LONG_VALUE)
        await h.photo("rich-photo")

        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertEqual(stored.photos, ("rich-photo",))
        # ТЗ §5.3: Rich — ровно одна операция доставки.
        rich = [r for r in h.bot.rich_records if r["chat_id"] == h.chat_id]
        self.assertEqual(len(rich), 1, f"Rich-вызовов {len(rich)}")
        self.assertEqual(stored.delivered_message_ids, (rich[0]["message_id"],))
        # W3: фактический формат зафиксирован в прогрессе публикации.
        self.assertEqual(stored.publication_progress.get("format"), "rich")
        # W2: экземпляр знает фактический формат.
        instance = _only_active(h, draft.id)
        self.assertEqual(instance.delivery_format, "rich")
        self.assertFalse(needs_control_panel(1, instance.delivery_format))
        # W4: клавиатура управления приатачена к самому Rich Message
        # (отдельно после доставки — `editMessageReplyMarkup`).
        markup_calls = [
            c
            for c in h.calls
            if c["type"] == "edit_markup"
            and c.get("message_id") == rich[0]["message_id"]
        ]
        self.assertTrue(
            any(c.get("reply_markup") for c in markup_calls),
            "клавиатура не приатачена к Rich Message",
        )
        # Второй копии анонса в чате нет: обычных фото-отправок не было.
        self.assertEqual(
            [c for c in h.calls if c["type"] in {"photo", "media_group"}],
            [],
            "кроме Rich Message были обычные медиа-отправки",
        )

    @scenario_test
    async def test_rich_capacity_refusal_keeps_everything(self, h) -> None:
        """W6: вне Rich-ёмкости — короткий отказ, ввод и анонс целы."""
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value="Коротко")
        await h.photo("kept-photo")
        sent = _stored(h, draft.id)
        self.assertEqual(sent.publication_status, "sent")
        published = sent.publication_text
        message_id = int(_only_active(h, draft.id).message_ids[0])

        # Правка поля доставленного анонса непоместившимся текстом.
        instance = _only_active(h, draft.id)
        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, f"нет списка полей: {h.live_buttons()}")
        await h.callback(selected[0])
        long_message = await h.text(OVER_CAPACITY_VALUE)

        # Короткая причина (ключ каталога), анонс не менялся.
        shown = "\n".join([h.screen_text(), *h.reply_texts(), *h.answer_texts()])
        cat.assert_shows(
            self,
            shown,
            "wizard.length_refusal.edit_not_applied",
            f"нет отказа вместимости: {shown!r}",
        )
        self.assertNotIn(
            long_message.message.message_id,
            h.deleted_ids(),
            "ввод с длинным текстом удалён",
        )
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_text, published, "анонс переписан")
        self.assertEqual(stored.delivered_message_ids, (message_id,))
        self.assertEqual(
            h.bot.content_text(h.chat_id, message_id),
            published,
            "сообщение анонса изменено",
        )
        # Значение сохранено в незавершённой правке: сокращение им же.
        value_row = _description_value(h, draft.id)
        self.assertIsNotNone(value_row)
        assert value_row is not None
        self.assertIn(OVER_CAPACITY_VALUE, value_row[2] or "", "ввод потерян")


# --- W5: правка Rich→Rich на месте ------------------------------------------


@unittest.skipIf(
    INTEGRATION_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_IMPORT_ERROR}",
)
class RichInPlaceEditTests(unittest.TestCase):
    """Rich→Rich: `edit_rich_message`, без повторной отправки (ТЗ §10.2)."""

    @scenario_test
    async def test_rich_edit_updates_same_message_in_place(self, h) -> None:
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=E2E_LONG_VALUE)
        await h.photo("rich-photo")
        instance = _only_active(h, draft.id)
        message_id = int(instance.message_ids[0])
        self.assertEqual(instance.delivery_format, "rich")
        fingerprint_before = instance.fingerprint
        sends_before = len(h.bot.rich_records)

        # Правка текстового поля: новое содержимое тоже формат RICH.
        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, f"нет списка полей: {h.live_buttons()}")
        await h.callback(selected[0])
        await h.text("Правка rich-анонса " * 260)  # ~5500 символов, всё ещё RICH

        # W5: правка на месте — ровно одна правка Rich Message НОВЫМ
        # содержимым (синхронизации экрана не в счёт: у них прежний payload).
        applied = [
            e
            for e in h.bot.rich_edit_records
            if "Правка rich-анонса" in repr(e.get("rich_message"))
        ]
        self.assertEqual(len(applied), 1, f"правок новым текстом {len(applied)}")
        self.assertEqual(applied[0]["message_id"], message_id, "правка не того адреса")
        self.assertEqual(applied[0]["chat_id"], h.chat_id, "правка не в чате анонса")
        # Повторной отправки нет: Rich Message не переиздавался.
        self.assertEqual(len(h.bot.rich_records), sends_before, "анонс переиздан")

        stored = _stored(h, draft.id)
        self.assertIn("Правка rich-анонса", stored.publication_text or "")
        self.assertEqual(stored.delivered_message_ids, (message_id,))
        self.assertEqual(stored.publication_progress.get("format"), "rich")
        # W5: обновлён отпечаток содержимого того же экземпляра.
        after = _only_active(h, draft.id)
        self.assertEqual(after.id, instance.id, "экземпляр заменён")
        self.assertEqual(after.message_ids, (message_id,))
        self.assertIsNot(after.fingerprint, fingerprint_before)
        self.assertEqual(
            after.fingerprint,
            delivery_fingerprint(stored.publication_text or "", ("rich-photo",)),
            "отпечаток не соответствует новой версии",
        )
        # В чате текст Rich Message обновлён (payload с новым HTML).
        self.assertEqual(
            h.bot._message_content[(h.chat_id, message_id)][0],
            "rich",
            "сообщение перестало быть Rich",
        )

    @scenario_test
    async def test_rich_to_photo_change_replaces_instance(self, h) -> None:
        """Смена формата (rich → photo) — контролируемая замена (ТЗ §10.2)."""
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=E2E_LONG_VALUE)
        await h.photo("rich-photo")
        rich = [r for r in h.bot.rich_records if r["chat_id"] == h.chat_id]
        self.assertEqual(len(rich), 1)
        instance = _only_active(h, draft.id)

        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        await h.callback(selected[0])
        await h.text("Коротко")

        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertIn("Коротко", stored.publication_text or "")
        # Формат сменился: обычное фото с подписью вместо Rich Message.
        self.assertEqual(stored.publication_progress.get("format"), "photo")
        self.assertEqual(
            _only_active(h, draft.id).delivery_format,
            "photo",
            "формат экземпляра не обновлён",
        )
        # Правки Rich Message новым (коротким) текстом быть не могло:
        # смена формата идёт заменой, а не правкой rich-сообщения.
        self.assertFalse(
            [
                e
                for e in h.bot.rich_edit_records
                if "Коротко" in repr(e.get("rich_message"))
            ],
            "смена формата применена правкой Rich Message",
        )


# --- B1 (ТЗ v3 §2): смена формата не выбрасывает автора на «Мои анонсы» -----


class RichFormatSwitchNavigationTests(unittest.TestCase):
    """
    B1: PHOTO→RICH→PHOTO→RICH через правку описания сохраняет редактор.

    Красная база: `_save_field_input_value` возвращал `_return_to_field_list`
    со СТАРЫМ (уже архивным) instance.id → `_render_field_list` открывал
    HOME («📂 Мои анонсы») вместо списка полей нового экземпляра.
    """

    LONG_VALUE = "а" * 1600  # > 1024 (порог с фото) → RICH
    SHORT_VALUE = "Коротко"

    @staticmethod
    def _home_count(h) -> int:
        marker = cat.text("buttons.main.announcements")
        return sum(marker in t for t in h.screen_texts())

    @staticmethod
    def _field_buttons(h) -> list[tuple[str, str]]:
        out = []
        for _label, data in h.live_buttons():
            if data and data.startswith(("anf_sel:", "anf_page:")):
                out.append((data, data))
        return out

    @staticmethod
    def _instances(h, draft_id: int):
        from sqlalchemy import text as sql_text

        with h.session_factory() as session:
            return session.execute(
                sql_text(
                    "SELECT id, status, generation, delivery_format "
                    "FROM announcement_instances WHERE draft_id = :d "
                    "ORDER BY id"
                ),
                {"d": int(draft_id)},
            ).all()

    @scenario_test
    async def test_format_switch_keeps_editor_and_no_home(self, h) -> None:
        """§5.1.1: короткий PHOTO → длинное описание → RICH и обратно."""
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=self.SHORT_VALUE)
        await h.photo("rich-photo")
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_progress.get("format"), "photo")
        instance = _only_active(h, draft.id)
        self.assertEqual(instance.delivery_format, "photo")
        homes_before = self._home_count(h)

        # «Текстовые поля» → «Описание» → длинное значение (→ RICH).
        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _l, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, f"нет списка полей: {h.live_buttons()}")
        await h.callback(selected[0])
        await h.text(self.LONG_VALUE)

        # B1: тот же редактор — список полей НОВОГО экземпляра, без HOME.
        self.assertEqual(
            self._home_count(h),
            homes_before,
            "лишний HOME («Мои анонсы») при смене формата",
        )
        rich = _only_active(h, draft.id)
        self.assertEqual(rich.delivery_format, "rich")
        self.assertGreater(rich.generation, instance.generation)
        buttons = self._field_buttons(h)
        self.assertTrue(buttons, "редактор не показан после перехода в RICH")
        for data, _ in buttons:
            self.assertEqual(
                int(data.split(":")[1]),
                rich.id,
                f"кнопка {data} адресована не новому экземпляру",
            )
        rows = self._instances(h, draft.id)
        archived = [r for r in rows if r[1] != "active"]
        self.assertTrue(any(r[0] == instance.id for r in archived), "старый не архивен")

        # Обратно: короткое описание → PHOTO.
        await h.callback(controls.panel_callback(controls.ACTION_DATA, rich.id))
        selected2 = [
            data
            for _l, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected2, f"нет списка полей после RICH: {h.live_buttons()}")
        await h.callback(selected2[0])
        await h.text(self.SHORT_VALUE)
        self.assertEqual(
            self._home_count(h),
            homes_before,
            "лишний HOME при обратном переходе в PHOTO",
        )
        photo = _only_active(h, draft.id)
        self.assertEqual(photo.delivery_format, "photo")
        self.assertGreater(photo.generation, rich.generation)
        for data, _ in self._field_buttons(h):
            self.assertEqual(int(data.split(":")[1]), photo.id)

        # И снова длинное → RICH: повторяемость пути.
        await h.callback(controls.panel_callback(controls.ACTION_DATA, photo.id))
        selected3 = [
            data
            for _l, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        await h.callback(selected3[0])
        await h.text(self.LONG_VALUE)
        self.assertEqual(
            self._home_count(h),
            homes_before,
            "лишний HOME при повторном переходе в RICH",
        )
        rich2 = _only_active(h, draft.id)
        self.assertEqual(rich2.delivery_format, "rich")
        for data, _ in self._field_buttons(h):
            self.assertEqual(int(data.split(":")[1]), rich2.id)

        # Все три замены доставлены и видны в истории как отдельные версии.
        rows = self._instances(h, draft.id)
        self.assertEqual(len([r for r in rows if r[1] == "active"]), 1)
        self.assertEqual(len(rows), 4, "промежуточные версии потеряны")


# --- B3 (ТЗ v3 §4): уведомление о переходе в расширенный формат --------------


class RichTransitionNoticeTests(unittest.TestCase):
    """
    B3: ровно одно уведомление при ordinary→Rich, ноль при обратном.

    Красная база: механизм уведомления отсутствует — ни события перехода,
    ни строки в служебном экране, ни кнопки на управлении готового Rich.

    Уведомление (ТЗ §1): «ℹ️ Пост автоматически переведён в расширенный
    формат.» — не часть публикуемого HTML, отдельного сообщения нет; на
    готовом Rich — временная верхняя строка существующей клавиатуры
    (`anp_rich_info:<instance_id>`, ТЗ §4.4).
    """

    NOTICE_TEXT = "ℹ️ Пост автоматически переведён в расширенный формат."
    LONG_VALUE = "а" * 1600  # > 1024 (порог с фото) → RICH
    SHORT_VALUE = "Коротко"

    @staticmethod
    def _selected(h) -> str:
        selected = [
            data
            for _l, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        assert selected, f"нет списка полей: {h.live_buttons()}"
        return selected[0]

    @staticmethod
    def _notice_buttons(h) -> list[tuple[str, str]]:
        return [
            (label, data)
            for label, data in h.live_buttons()
            if data and data.startswith("anp_rich_info:")
        ]

    @scenario_test
    async def test_notice_once_per_ordinary_to_rich(self, h) -> None:
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=self.SHORT_VALUE)
        await h.photo("rich-photo")
        instance = _only_active(h, draft.id)
        self.assertEqual(instance.delivery_format, "photo")
        self.assertEqual(self._notice_buttons(h), [], "уведомление до смены формата")

        # PHOTO → RICH: ровно одно уведомление, адресованное новому экземпляру.
        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        await h.callback(self._selected(h))
        await h.text(self.LONG_VALUE)
        rich = _only_active(h, draft.id)
        self.assertEqual(rich.delivery_format, "rich")
        notices = self._notice_buttons(h)
        self.assertEqual(len(notices), 1, f"одно уведомление: {notices}")
        self.assertEqual(notices[0][0], self.NOTICE_TEXT)
        self.assertEqual(notices[0][1], f"anp_rich_info:{rich.id}")
        # Уведомление не часть публикуемого HTML (ТЗ §5.1.1).
        for record in h.bot.rich_records:
            self.assertNotIn(self.NOTICE_TEXT, repr(record.get("rich_message")))

        # Обратно RICH → PHOTO: уведомления нет.
        await h.callback(controls.panel_callback(controls.ACTION_DATA, rich.id))
        await h.callback(self._selected(h))
        await h.text(self.SHORT_VALUE)
        photo = _only_active(h, draft.id)
        self.assertEqual(photo.delivery_format, "photo")
        self.assertEqual(
            self._notice_buttons(h), [], "уведомление при обратном переходе"
        )

        # Снова ordinary → Rich: уведомление появляется вновь.
        await h.callback(controls.panel_callback(controls.ACTION_DATA, photo.id))
        await h.callback(self._selected(h))
        await h.text(self.LONG_VALUE)
        rich2 = _only_active(h, draft.id)
        self.assertEqual(rich2.delivery_format, "rich")
        notices2 = self._notice_buttons(h)
        self.assertEqual(len(notices2), 1, "повторный ordinary→Rich уведомляет вновь")
        self.assertEqual(notices2[0][1], f"anp_rich_info:{rich2.id}")

    @scenario_test
    async def test_live_ordinary_finalize_to_rich_notifies(self, h) -> None:
        """Прямая финализация ordinary live (текст без фото) уведомляет."""
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=self.LONG_VALUE)
        # Live-блок ещё обычный: 1600 < 4096 (порог без фото), фото нет.
        stored_live = _stored(h, draft.id)
        self.assertTrue(stored_live.live_message_ids, "живой блок сохранён")
        self.assertFalse(
            [r for r in h.bot.rich_records if r["chat_id"] == h.chat_id],
            "live-блок ещё не Rich",
        )

        await h.photo("live-photo")
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertEqual(stored.publication_progress.get("format"), "rich")
        rich_inst = _only_active(h, draft.id)
        self.assertEqual(rich_inst.delivery_format, "rich")
        notices = self._notice_buttons(h)
        self.assertEqual(len(notices), 1, f"уведомление после финализации: {notices}")
        self.assertEqual(notices[0][1], f"anp_rich_info:{rich_inst.id}")

    def test_promoted_live_notice_keeps_event_key_and_shown(self) -> None:
        """Перенос live→instance с новыми ID не начинает показ заново."""
        from types import SimpleNamespace
        from typing import Any

        import handlers.announcement_wizard as wizard
        import handlers.rich_transition_notice as notice

        user_data: dict = {}
        context: Any = SimpleNamespace(user_data=user_data)
        old_key = notice.record_transition(
            user_data,
            actor_id=1,
            chat_id=2,
            draft_id=3,
            kind=notice.KIND_LIVE,
            message_ids=[10, 11],
            revision=4,
        )
        notice.mark_shown(user_data, old_key)
        notice.promote_to_instance(
            user_data,
            event_key=old_key,
            instance_id=7,
            generation=2,
            message_ids=[20],
            revision=5,
        )
        receipt = SimpleNamespace(
            actor_id=1,
            chat_id=2,
            final_revision=5,
            previous_format="text",
            delivery_format="rich",
            message_ids=(20,),
        )
        instance = SimpleNamespace(id=7, generation=2, message_ids=(20,))
        key = wizard._record_rich_transition(
            context, draft_id=3, receipt=receipt, instance=instance
        )
        self.assertEqual(key, old_key)
        record = user_data[notice.PENDING_KEY]
        self.assertTrue(record["shown"], "отметка показа сохраняется")
        self.assertEqual(record["message_ids"], [20])

    @scenario_test
    async def test_first_rich_live_finalize_no_notice(self, h) -> None:
        """Первый показ сразу Rich (5475 > 4096 → live уже Rich) — не смена."""
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=E2E_LONG_VALUE)
        self.assertTrue(
            [r for r in h.bot.rich_records if r["chat_id"] == h.chat_id],
            "live-блок уже Rich без фото",
        )
        await h.photo("rich-photo")
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_progress.get("format"), "rich")
        self.assertEqual(self._notice_buttons(h), [], "первый Rich — не смена формата")


# --- приёмка поля и правка на месте -----------------------------------------


class RichFieldInputTests(unittest.TestCase):
    """Регресс: ввод поля на доставленном Rich-анонсе с 2+ фото (W4)."""

    @scenario_test
    async def test_rich_one_photo_opens_field_input(self, h) -> None:
        """Контроль: Rich с 1 фото — ввод открывается (панели нет)."""
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=E2E_LONG_VALUE)
        await h.photo("rich-p1")
        instance = _only_active(h, draft.id)
        self.assertEqual(instance.delivery_format, "rich")

        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, "нет списка полей")
        await h.callback(selected[0])
        input_buttons = [
            d for _label, d in h.live_buttons() if d and d.startswith("anq_")
        ]
        self.assertTrue(input_buttons, "ввод поля не открыт")

    @scenario_test
    async def test_rich_two_photos_opens_field_input(self, h) -> None:
        """Регресс дефекта ревизии №1: Rich с 2 фото открывает ввод поля.

        needs_control_panel без формата уводит 2-фоточный Rich в ветку
        «панель», которой у Rich нет → apply_input_screen возвращал False
        и введённый текст терялся.
        """
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=E2E_LONG_VALUE)
        await h.photo("rich-p1", media_group_id="mg-rich")
        await h.photo("rich-p2", media_group_id="mg-rich")
        await asyncio.sleep(0.5)
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        instance = _only_active(h, draft.id)
        self.assertEqual(instance.delivery_format, "rich")
        rich = [r for r in h.bot.rich_records if r["chat_id"] == h.chat_id]
        self.assertEqual(len(rich), 1, "ожидается один Rich Message с 2 фото")
        self.assertEqual(len(stored.photos), 2)

        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, "нет списка полей")
        await h.callback(selected[0])
        input_buttons = [
            d for _label, d in h.live_buttons() if d and d.startswith("anq_")
        ]
        self.assertTrue(
            input_buttons,
            "поле доставленного Rich-анонса с 2 фото не открывается на ввод",
        )
        await h.text("Правка rich-анонса " * 10)
        self.assertIn(
            "Правка rich-анонса",
            _stored(h, draft.id).publication_text or "",
            "введённый текст не стал значением поля",
        )

    @scenario_test
    async def test_album_two_photos_opens_field_input(self, h) -> None:
        """Контроль: альбом с 2 фото — прежнее поведение (панель)."""
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value="Коротко")
        await h.photo("alb-p1", media_group_id="mg-alb")
        await h.photo("alb-p2", media_group_id="mg-alb")
        await asyncio.sleep(0.5)
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        instance = _only_active(h, draft.id)
        self.assertEqual(instance.delivery_format, "album")
        self.assertIsNotNone(instance.panel_message_id)
        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, "нет списка полей")
        await h.callback(selected[0])
        input_buttons = [
            d for _label, d in h.live_buttons() if d and d.startswith("anq_")
        ]
        self.assertTrue(input_buttons, f"ввод не открыт: {h.live_buttons()}")
        await h.text("Правка альбома")
        self.assertIn("Правка альбома", _stored(h, draft.id).publication_text)

    @scenario_test
    async def test_rich_to_rich_photo_count_change_edits_in_place(self, h) -> None:
        """Регресс дефекта ревизии №2: Rich→Rich со сменой числа фото —
        правка на месте, а не замена экземпляра (ТЗ W5, §10.2).

        payload Rich Message несёт и текст, и фотографии, поэтому добавление
        или удаление фото не меняет число сообщений: правим один Rich.
        """
        await h.text("/start")
        draft = await _to_photo_step(h, content="[main]", value=E2E_LONG_VALUE)
        await h.photo("rich-p1", media_group_id="mg-rich")
        await h.photo("rich-p2", media_group_id="mg-rich")
        await asyncio.sleep(0.5)
        rich = [r for r in h.bot.rich_records if r["chat_id"] == h.chat_id]
        self.assertEqual(len(rich), 1)
        instance = _only_active(h, draft.id)
        self.assertEqual(instance.delivery_format, "rich")

        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, "нет списка полей")
        await h.callback(selected[0])
        # Правка поля: значение остаётся длинным (>1024) → план снова rich,
        # но число фото меняется с 2 на 1 (удаление).
        await h.text("Правка rich-анонса " * 260)

        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertIn("Правка rich-анонса", stored.publication_text or "")
        rich_after = [r for r in h.bot.rich_records if r["chat_id"] == h.chat_id]
        edits_after = [
            e
            for e in h.bot.rich_edit_records
            if "Правка rich-анонса" in repr(e.get("rich_message"))
        ]
        self.assertEqual(
            len(rich_after),
            1,
            "смена числа фото у Rich пошла заменой (второй sendRichMessage)",
        )
        self.assertTrue(edits_after, "правка на месте не выполнена")
        same = _only_active(h, draft.id)
        self.assertEqual(same.id, instance.id, "экземпляр заменён вместо правки")
        self.assertEqual(tuple(same.message_ids), tuple(instance.message_ids))
        self.assertEqual(same.delivery_format, "rich")


# --- помощники --------------------------------------------------------------


def _description_value(h, draft_id: int) -> tuple[int, str, str] | None:
    """Строка значения кирпичика «[main]» из БД (state, value_json)."""
    from sqlalchemy import text

    with h.session_factory() as session:
        rows = session.execute(
            text(
                "SELECT brick_id, state, value_json FROM announcement_values "
                "WHERE draft_id = :draft_id ORDER BY brick_id"
            ),
            {"draft_id": int(draft_id)},
        ).all()
    for brick_id, state, value_json in rows:
        if state == "valid" and value_json:
            return (int(brick_id), str(state), str(value_json))
    return None


if __name__ == "__main__":
    unittest.main()

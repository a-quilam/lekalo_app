# tests/test_stage253_long_text_e2.py
"""
Poster 2.5.3 §7 + ТЗ rich-формата — приёмка E2: длинный текст доставляется.

Проверяется пользовательский результат через настоящее приложение, FakeBot и
временную SQLite (`tests/integration_harness.py`): реальная `post_bot.db`,
`.env` и сеть Telegram не используются.

Что закрепляется (ТЗ §2.1/§14; прежний отказ 1024/4096 заменён Rich-ёмкостью):

- **G.** Длинный текст (превышающий подпись 1024, но не Rich-ёмкость)
  доставляется Rich Message: ровно одна операция, один message_id; значение
  и фото остаются в БД целиком. Старого экрана восстановления нет («Самые
  длинные поля», «Изменить другое поле», «Без фотографий»).
- **H.** Доставленная версия и её формат переживают рестарт службы: повторной
  отправки после рестарта нет.
- **I.** Старого маршрута восстановления больше нет: ни функций
  `_render_length_problem`/`length_problem`, ни обработчика `aw_photo_drop`;
  подделанный `aw_photo_drop` не меняет данные и отвечает «устарело»;
  мёртвых ключей каталога нет.

Запуск из каталога Poster:
    .venv/bin/python -m unittest tests.test_stage253_long_text_e2 -v
"""

from __future__ import annotations

import unittest
from pathlib import Path

from tests import ui_texts_expect as cat

try:
    import announcement_controls as controls
    from tests.integration_harness import (
        HARNESS_IMPORT_ERROR,
        scenario_test,
    )
    from tests.test_stage25_delivery_instances import (
        _only_active,
        _stored,
    )
    from tests.test_stage27b_announcement_ui import (
        _choose_personal,
        _latest_draft,
        _seed_personal_template,
        _seed_place,
        _start_to_template,
    )
    from utils import ui_texts
    from utils.ui_texts import tr

    INTEGRATION_IMPORT_ERROR = HARNESS_IMPORT_ERROR
except Exception as exc:  # noqa: BLE001 — причина попадает в skip-сообщение
    INTEGRATION_IMPORT_ERROR = str(exc)


# Подписи — из каталога текстов (config/ui_texts.yaml), а не литералами.
PHOTOS_TITLE = tr("wizard.photos.title")

# Формулировки старого экрана восстановления: их быть не должно.
REMOVED_MARKERS = (
    "Самые длинные поля",
    "Изменить другое поле",
    "Без фотографий",
    "Бот не обрезает текст",
)

# ТЗ §2.1: значение превышает прежний лимит подписи к фото (1024), но не
# Rich-ёмкость — такой контент доставляется расширенным форматом, а не
# отклоняется. Одно и то же значение раньше «не проходило» с фото.
LONG_VALUE = "Длинный текст анонса " * 150  # ~3150 символов

ROOT = Path(__file__).resolve().parent.parent


# --- помощники -------------------------------------------------------------


async def _draft_at_photo_step(h, *, value: str = LONG_VALUE):
    """Личный шаблон с одним кирпичиком и ответом `value`, шаг фото."""
    place_id, _alias = _seed_place(h)
    template_id, _revision, _bricks = _seed_personal_template(h, content="[main]")
    await _start_to_template(h, place_id)
    await _choose_personal(h, template_id)
    await h.text(value)
    if PHOTOS_TITLE not in h.screen_text():
        raise AssertionError(f"Не шаг фото: {h.screen_text()[:200]!r}")
    return _latest_draft(h)


async def _delivered_with_photo(h, *, value: str):
    """Готовый анонс с одним фото и коротким текстом `value`."""
    draft = await _draft_at_photo_step(h, value=value)
    await h.photo("short-photo")
    stored = _stored(h, draft.id)
    if stored.publication_status != "sent":
        raise AssertionError(f"Анонс не доставлен: {h.screen_text()[:200]!r}")
    return draft


def _screen_and_answers(h) -> str:
    """
    Всё, что бот показал в этот раз: экран и короткие ответы.

    2.5.4 §1: ошибка ввода поля приходит ответом на сообщение автора (ввод
    живёт на самом анонсе), поэтому пустые ответы на callback тоже
    включаются — иначе короткая ошибка не видна.
    """
    return "\n".join([h.screen_text(), *h.answer_texts(), *h.reply_texts()])


def _no_removed_screen(h) -> None:
    """Большого экрана восстановления больше нет ни в тексте, ни в кнопках."""
    shown = _screen_and_answers(h)
    for marker in REMOVED_MARKERS:
        if marker in ("Без фотографий",):
            # «Без фотографий» — прежняя кнопка проблемного экрана; на шаге
            # фото её тоже нет («Пропустить»), поэтому проверяется весь чат.
            labels = [label for label, _data in h.screen_buttons()]
            assert marker not in labels, f"кнопка {marker!r} вернулась: {labels}"
            continue
        assert marker not in shown, f"старый экран вернулся: {marker!r}"


# --- G. длинный текст: Rich Message, данные целы ---------------------------


def _single_rich_record(h) -> dict:
    """Единственный вызов sendRichMessage в чате сценария (`KeyError` — нет)."""
    rich = [record for record in h.bot.rich_records if record["chat_id"] == h.chat_id]
    assert len(rich) == 1, f"Rich Message отправлен {len(rich)} раз: {len(rich)}"
    return rich[0]


@unittest.skipIf(
    INTEGRATION_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_IMPORT_ERROR}",
)
class LongTextDeliveredAsRichTests(unittest.TestCase):
    """ТЗ §2.1/§14: длинный контент доставляется Rich Message, не отказом."""

    @scenario_test
    async def test_long_text_with_photo_is_delivered_as_rich(self, h) -> None:
        await h.text("/start")
        draft = await _draft_at_photo_step(h)
        await h.photo("long-photo")

        # ТЗ §2.1: 1 фото + текст длиннее подписи — Rich Message, а не отказ.
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertEqual(stored.photos, ("long-photo",), "фото сохранено")
        rich = _single_rich_record(h)
        self.assertEqual(
            stored.delivered_message_ids,
            (rich["message_id"],),
            "ТЗ §5.3: Rich — ровно одно сообщение доставки",
        )
        # ТЗ §11.3: фактический формат зафиксирован в прогрессе публикации.
        self.assertEqual(stored.publication_progress.get("format"), "rich")
        _no_removed_screen(h)

        # Длинное значение целиком в БД, ничего не обрезано и не потеряно.
        with h.session_factory() as session:
            from announcement_store import build_announcement_preview
            from tests.integration_harness import DEFAULT_USER_ID
            from utils.parsers import app_today

            preview = build_announcement_preview(
                session,
                actor_telegram_user_id=DEFAULT_USER_ID,
                draft_id=draft.id,
                today=app_today(),
            )
        self.assertIn(LONG_VALUE.strip(), preview.visible_text)

    @scenario_test
    async def test_long_edit_replaces_delivered_version_with_rich(self, h) -> None:
        await h.text("/start")
        draft = await _delivered_with_photo(h, value="Коротко")
        published = _stored(h, draft.id)
        delivered_ids = tuple(published.delivered_message_ids)
        self.assertEqual(published.publication_text, "Коротко")

        # Правка поля через список «📝 Текстовые поля» на самом анонсе.
        instance = _only_active(h, draft.id)
        await h.callback(controls.panel_callback(controls.ACTION_DATA, instance.id))
        selected = [
            data
            for _label, data in h.live_buttons()
            if data and data.startswith("anf_sel:")
        ]
        self.assertTrue(selected, f"нет списка полей: {h.live_buttons()}")
        await h.callback(selected[0])
        await h.text(LONG_VALUE)

        # ТЗ §10.2: формат меняется (photo → rich) — контролируемая замена
        # экземпляра, а не отказ: новая версия доставлена Rich Message.
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertEqual(stored.publication_progress.get("format"), "rich")
        rich = _single_rich_record(h)
        self.assertEqual(stored.delivered_message_ids, (rich["message_id"],))
        self.assertNotEqual(
            stored.delivered_message_ids,
            delivered_ids,
            "замена экземпляра: Rich Message — новое сообщение",
        )
        _no_removed_screen(h)
        # §30–31: прежняя версия остаётся в чате архивным снимком.
        self.assertEqual(h.bot.content_text(h.chat_id, delivered_ids[0]), "Коротко")


# --- H. доставленная версия переживает рестарт -----------------------------


@unittest.skipIf(
    INTEGRATION_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_IMPORT_ERROR}",
)
class LongTextSurvivesRestartTests(unittest.TestCase):
    """Формат и адреса доставки хранятся в БД и переживают рестарт."""

    @scenario_test
    async def test_restart_keeps_delivered_rich_announcement(self, h) -> None:
        await h.text("/start")
        # Готовый анонс: его версия после рестарта обязана остаться прежней.
        delivered = await _delivered_with_photo(h, value="Коротко")
        published = _stored(h, delivered.id)
        self.assertEqual(published.publication_status, "sent")

        # Новый черновик с длинным текстом и фото: доставляется Rich Message.
        await h.text("/start")
        draft = await _draft_at_photo_step(h)
        await h.photo("long-photo")
        stored = _stored(h, draft.id)
        self.assertEqual(stored.publication_status, "sent")
        self.assertEqual(stored.publication_progress.get("format"), "rich")

        await h.restart()
        self.assertIsNone(
            h.user_data().get("announcement_ui"),
            "состояние диалога должно потеряться",
        )

        # Открытие из «Мои анонсы»: §29–30 — готовый анонс переиздаётся
        # новым экземпляром. Формат сохраняется: переиздание тоже Rich.
        await h.text("/start")
        await h.callback("my_announcements")
        await h.callback(f"aw_open:{draft.id}")

        restored = _stored(h, draft.id)
        self.assertEqual(restored.publication_status, "sent")
        self.assertEqual(restored.photos, ("long-photo",), "фото пережило рестарт")
        self.assertEqual(restored.publication_progress.get("format"), "rich")
        rich_all = [
            record for record in h.bot.rich_records if record["chat_id"] == h.chat_id
        ]
        self.assertEqual(len(rich_all), 2, "переиздание — второй Rich Message")
        self.assertEqual(restored.delivered_message_ids, (rich_all[-1]["message_id"],))

        # Прежний готовый анонс цел: тот же текст и те же адреса (его из
        # списка не открывали — переиздания у него нет).
        still = _stored(h, delivered.id)
        self.assertEqual(still.publication_text, published.publication_text)
        self.assertEqual(still.delivered_message_ids, published.delivered_message_ids)


# --- I. старый маршрут удалён ---------------------------------------------


@unittest.skipIf(
    INTEGRATION_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_IMPORT_ERROR}",
)
class RemovedRouteTests(unittest.TestCase):
    """§7: сломанный маршрут восстановления удалён целиком."""

    def test_source_has_no_legacy_length_route(self) -> None:
        source = (ROOT / "handlers" / "announcement_wizard.py").read_text(
            encoding="utf-8"
        )
        for name in (
            "_render_length_problem",
            "_longest_fields",
            "_length_problem_pending",
            "_resume_after_shortening",
            "aw_photo_drop",
            '"length_problem"',
            "'length_problem'",
        ):
            self.assertNotIn(name, source, f"старый маршрут остался: {name}")

    def test_catalog_has_no_length_problem_keys(self) -> None:
        dead = [
            key
            for key in ui_texts.DEFAULTS
            if key.startswith("wizard.render_length_problem.")
            or key
            in {
                "buttons.wizard.bez_fotografiy",
                "buttons.wizard.izmenit_drugoy_kirpichik",
                "alerts.wizard.limit_snova_4096_simvolov",
                "wizard.handle_preview_callback.otpravlyaem_bez_fotografiy_limi",
            }
        ]
        self.assertEqual(dead, [], f"мёртвые ключи каталога: {dead}")
        self.assertIn("wizard.length_refusal.not_pomeschaetsya", ui_texts.DEFAULTS)

    @scenario_test
    async def test_forged_photo_drop_is_stale_and_keeps_data(self, h) -> None:
        await h.text("/start")
        draft = await _draft_at_photo_step(h, value="Коротко")
        await h.photo("kept-photo")
        stored = _stored(h, draft.id)
        self.assertEqual(stored.photos, ("kept-photo",))
        self.assertEqual(stored.publication_status, "sent")
        delivered_ids = tuple(stored.delivered_message_ids)

        await h.callback(f"aw_photo_drop:{draft.id}:{stored.revision}")

        # Обработчика больше нет: подделанный callback уходит в общий stale.
        answers = " | ".join(h.answer_texts())
        cat.assert_stale(self, answers, f"ответ на подделку: {answers!r}")
        after = _stored(h, draft.id)
        self.assertEqual(after.photos, ("kept-photo",), "фото не удалены")
        self.assertEqual(
            after.publication_status, "sent", "подделка не меняет статус доставки"
        )
        self.assertEqual(
            after.delivered_message_ids,
            delivered_ids,
            "подделка ничего не отправила",
        )


if __name__ == "__main__":
    unittest.main()

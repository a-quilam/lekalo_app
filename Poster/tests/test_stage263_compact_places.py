# tests/test_stage263_compact_places.py
"""
Компактный справочник площадок: одна строка действий и одна строка навигации
карточки (UX-релиз «компактные меню», ТЗ §1–2, §5–6).

Проверяется пользовательский контракт через настоящее
`Application.process_update`, FakeBot и временную SQLite
(`tests/integration_harness`). Живой Telegram, рабочая база и сеть не
используются.

Список «📍 Площадки — N» (`manage_list`):
   - `🔎 Найти место` и `➕ Добавить место` стоят ОДНОЙ строкой;
   - 0/1/2/5 площадок — весь список, без пагинации; 0 — понятный пустой экран;
   - 6/11 — по 5 на страницу, компактная навигация `◀️ | N/M | ▶️`;
     лишней страницы нет, поиск/добавление/«Назад» доступны на каждой странице;
   - порядок стабильный (по созданию), номера в тексте корректные (offset+1);
   - при изменении списка недоступная страница приводится к последней
     (clamping через `utils/pagination.clamp_page`);
   - устаревшие кнопки без сессии не работают (права/защита);
   - маршрут `страница 3 → карточка → К списку → страница 3`;
   - маршрут `страница 3 → поиск → результат → Назад` сохраняет запрос,
     страницу и нумерацию.

Публичная карточка (просмотр справочника, не-управляющий):
   - `◀️ К списку` и `🏠 В меню` стоят ОДНОЙ строкой, без дубликатов;
   - «Скопировать ссылку» и «🛡 Я админ места» сохранены выше;
   - возврат «К списку» — на исходную страницу.

Запуск из каталога Poster:
    /home/agent/projects/lekalo-audit/venv314/bin/python -W ignore::DeprecationWarning \
        -m unittest tests.test_stage263_compact_places -v
"""

from __future__ import annotations

import unittest
from datetime import timedelta

from models import Place, utcnow
from place_state import load_place_session
from place_store import create_place
from tests import ui_texts_expect as cat
from tests.integration_harness import (
    DEFAULT_USER_ID,
    HARNESS_IMPORT_ERROR,
    Harness,
    scenario_test,
)
from user_store import get_or_create_user

try:
    INTEGRATION_ERROR = HARNESS_IMPORT_ERROR
except Exception as exc:  # noqa: BLE001 — причина попадает в сообщение пропуска
    INTEGRATION_ERROR = str(exc)

SEARCH_LABEL = "🔎 Найти место"
ADD_LABEL = "➕ Добавить место"
BACK_LABEL = "◀️ Назад"
K_SPISKU_LABEL = "◀️ К списку"
MENU_LABEL = "🏠 В меню"
OWNER_TG = 8_263_001


def _rows(h: Harness) -> list[list[tuple[str, str | None]]]:
    """Матрица inline-клавиатуры текущего экрана."""
    record = h.screen()
    if record is None:
        return []
    markup = record.get("reply_markup")
    if markup is None:
        return []
    return [
        [(button.text, button.callback_data) for button in row]
        for row in markup.inline_keyboard
    ]


def _flat(h: Harness) -> list[tuple[str, str | None]]:
    return [cell for row in _rows(h) for cell in row]


def _row_with(h: Harness, data: str) -> list[tuple[str, str | None]] | None:
    for row in _rows(h):
        if any(cell[1] == data for cell in row):
            return row
    return None


def _callbacks(h: Harness, prefix: str) -> list[str]:
    return [
        data
        for _label, data in _flat(h)
        if data is not None and data.startswith(prefix)
    ]


def _nav_labels(h: Harness) -> list[str]:
    """Подписи строки пагинации (индикатор содержит «/»)."""
    return [label for label, _data in _flat(h) if "/" in label]


def _alerts(h: Harness) -> list[str]:
    return h.answer_texts()


def _seed_places(h: Harness, count: int, *, prefix: str = "Зал компакт") -> list[int]:
    """`count` мест от чужого автора: просмотр у DEFAULT_USER_ID без прав."""
    with h.session_factory() as session:
        owner = get_or_create_user(session, OWNER_TG, username="owner")
        place_ids = []
        for index in range(count):
            place = create_place(
                session,
                f"{prefix} {index + 1}",
                city="Тестовый город",
                created_by_user_id=owner.id,
            )
            place_ids.append(int(place.id))
    return place_ids


def _soft_delete(h: Harness, place_id: int) -> None:
    with h.session_factory() as session:
        place = session.get(Place, place_id)
        assert place is not None
        place.deleted_at = utcnow() - timedelta(minutes=1)
        session.commit()


@unittest.skipIf(
    INTEGRATION_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_ERROR}",
)
class ManageListCompactTests(unittest.TestCase):
    """Список «📍 Площадки — N»: компактные действия и пагинация."""

    async def _open_list(self, h: Harness, count: int, *, prefix: str = "Зал компакт"):
        _seed_places(h, count, prefix=prefix)
        await h.text("/start")
        await h.callback("manage_places")
        self.assertIn("📍 Площадки", h.screen_text())

    # --- §1.1: одна строка действий -------------------------------------

    @scenario_test
    async def test_search_and_add_share_one_row(self, h: Harness) -> None:
        await self._open_list(h, 2)
        row = _row_with(h, "plm_search")
        self.assertIsNotNone(row, "нет кнопки «Найти место»")
        assert row is not None
        self.assertEqual(
            row,
            [(SEARCH_LABEL, "plm_search"), (ADD_LABEL, "plm_add")],
            "поиск и добавление должны стоять ОДНОЙ строкой",
        )

    @scenario_test
    async def test_actions_and_back_on_every_page(self, h: Harness) -> None:
        await self._open_list(h, 11)
        for offset in ("0", "5", "10"):
            if offset != "0":
                await h.callback(f"plm_page:{offset}")
            self.assertIn((SEARCH_LABEL, "plm_search"), _flat(h))
            self.assertIn((ADD_LABEL, "plm_add"), _flat(h))
            self.assertIn((BACK_LABEL, "manage"), _flat(h))

    # --- §1.2: пагинация по пять ----------------------------------------

    async def _assert_no_pagination(self, h: Harness) -> None:
        self.assertEqual(_callbacks(h, "plm_page:"), [], "лишние страницы пагинации")
        self.assertEqual(_nav_labels(h), [], "лишний индикатор страницы")

    @scenario_test
    async def test_zero_places_shows_empty_screen(self, h: Harness) -> None:
        await self._open_list(h, 0)
        self.assertIn("Пока нет площадок", h.screen_text())
        self.assertEqual(_callbacks(h, "plm_open:"), [])
        self.assertIn((ADD_LABEL, "plm_add"), _flat(h))
        await self._assert_no_pagination(h)

    @scenario_test
    async def test_one_two_five_places_on_single_page(self, h: Harness) -> None:
        from models import Place, PlaceName

        for count in (1, 2, 5):
            with self.subTest(count=count):
                await self._open_list(h, count, prefix=f"Зал{count}")
                self.assertEqual(len(_callbacks(h, "plm_open:")), count)
                await self._assert_no_pagination(h)
                # Следующий подсчёт — на чистой таблице мест.
                with h.session_factory() as session:
                    session.query(PlaceName).delete()
                    session.query(Place).delete()
                    session.commit()

    @scenario_test
    async def test_six_places_two_pages(self, h: Harness) -> None:
        await self._open_list(h, 6)
        self.assertEqual(_nav_labels(h), ["1/2"])
        self.assertEqual(len(_callbacks(h, "plm_open:")), 5)
        await h.callback("plm_page:5")
        self.assertEqual(_nav_labels(h), ["2/2"])
        self.assertEqual(len(_callbacks(h, "plm_open:")), 1)
        self.assertEqual(
            _callbacks(h, "plm_page:"), ["plm_page:0"], "лишней страницы нет"
        )

    @scenario_test
    async def test_eleven_places_three_pages_with_numbers(self, h: Harness) -> None:
        await self._open_list(h, 11)
        self.assertEqual(_nav_labels(h), ["1/3"])
        self.assertIn("5. Зал компакт 5", h.screen_text())
        await h.callback("plm_page:5")
        self.assertEqual(_nav_labels(h), ["2/3"])
        self.assertIn("6. Зал компакт 6", h.screen_text())
        self.assertIn("10. Зал компакт 10", h.screen_text())
        await h.callback("plm_page:10")
        self.assertEqual(_nav_labels(h), ["3/3"])
        self.assertIn("11. Зал компакт 11", h.screen_text())
        self.assertEqual(len(_callbacks(h, "plm_open:")), 1)

    @scenario_test
    async def test_stable_order_across_pages(self, h: Harness) -> None:
        await self._open_list(h, 7)

        def _titles(h: Harness) -> list[str]:
            # Эмодзи площадки случайный — сравниваем номера и названия.
            return [
                label.split(" · ")[0].split(" ", 2)[2]
                for label, data in _flat(h)
                if data is not None and data.startswith("plm_open:")
            ]

        self.assertEqual(
            _titles(h),
            [f"Зал компакт {index}" for index in range(1, 6)],
            "порядок первой страницы не соответствует порядку создания",
        )
        await h.callback("plm_page:5")
        self.assertEqual(
            _titles(h),
            ["Зал компакт 6", "Зал компакт 7"],
            "вторая страница перемешала список",
        )

    # --- clamping при изменении списка -----------------------------------

    @scenario_test
    async def test_page_clamped_when_list_shrinks(self, h: Harness) -> None:
        place_ids = _seed_places(h, 6)
        await h.text("/start")
        await h.callback("manage_places")
        await h.callback("plm_page:5")
        self.assertEqual(_nav_labels(h), ["2/2"])

        _soft_delete(h, place_ids[-1])
        await h.callback("plm_page:5")

        self.assertEqual(_nav_labels(h), [], "страница не приведена к последней")
        self.assertEqual(len(_callbacks(h, "plm_open:")), 5, "места первой страницы")
        self.assertIn("1. Зал компакт 1", h.screen_text())

    # --- права / защита от устаревших кнопок ------------------------------

    @scenario_test
    async def test_stale_callbacks_without_session_rejected(self, h: Harness) -> None:
        _seed_places(h, 2)
        await h.text("/start")
        for data in ("plm_page:5", "plm_search", "plm_add", "plm_back"):
            with self.subTest(callback=data):
                await h.callback(data)
                cat.assert_stale(self, " ".join(_alerts(h)))
        self.assertIsNone(load_place_session(DEFAULT_USER_ID))

    # --- §1.3: маршрут через карточку -------------------------------------

    @scenario_test
    async def test_page3_card_route_returns_to_page3(self, h: Harness) -> None:
        await self._open_list(h, 11)
        await h.callback("plm_page:10")
        opens = _callbacks(h, "plm_open:")
        self.assertEqual(len(opens), 1)
        await h.callback(opens[0])
        cat.assert_shows(
            self, h.screen_text(), "places.manage_card.eto_prosmotr_spravochnika"
        )
        self.assertTrue(_callbacks(h, "plm_admin_request:"), "нет кнопки «Я админ»")

        await h.callback("plm_back")

        state = load_place_session(DEFAULT_USER_ID)
        assert state is not None
        self.assertEqual(state["phase"], "manage_list")
        self.assertEqual(state.get("page"), 10, "страница 3 не восстановлена")
        self.assertEqual(_nav_labels(h), ["3/3"])
        self.assertIn("11. Зал компакт 11", h.screen_text())


@unittest.skipIf(
    INTEGRATION_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_ERROR}",
)
class ManageSearchRouteTests(unittest.TestCase):
    """§1.3: маршрут `страница 3 → поиск → результат → Назад`."""

    @scenario_test
    async def test_page3_search_route_preserves_query_and_page(
        self, h: Harness
    ) -> None:
        _seed_places(h, 11, prefix="Поисковый зал")
        await h.text("/start")
        await h.callback("manage_places")
        await h.callback("plm_page:10")
        await h.callback("plm_search")
        await h.text("Поисковый")
        self.assertEqual(_nav_labels(h), ["1/3"], "результаты поиска: 11 совпадений")
        await h.callback("plm_spage:10")
        opens = _callbacks(h, "plm_open:")
        self.assertEqual(len(opens), 1, "на третьей странице поиска один результат")
        last_label = next(
            label
            for label, data in _flat(h)
            if data is not None and data.startswith("plm_open:")
        )
        self.assertTrue(last_label.startswith("11. "), "нумерация третьей страницы")

        await h.callback(opens[0])
        cat.assert_shows(
            self, h.screen_text(), "places.manage_card.eto_prosmotr_spravochnika"
        )

        await h.callback("plm_back")

        state = load_place_session(DEFAULT_USER_ID)
        assert state is not None
        self.assertEqual(state["phase"], "manage_search_results")
        self.assertEqual(state.get("query"), "Поисковый", "запрос потерян")
        self.assertEqual(state.get("page"), 10, "страница поиска не восстановлена")
        self.assertEqual(_nav_labels(h), ["3/3"])
        title = last_label.split(" · ")[0].split(" ", 2)[2]
        self.assertIn(f"11. {title}", h.screen_text(), "та же запись и нумерация")
        cat.assert_not_stale(self, " ".join(_alerts(h)), "stale-alert на возврате")


@unittest.skipIf(
    INTEGRATION_ERROR is not None,
    f"интеграционное окружение недоступно: {INTEGRATION_ERROR}",
)
class ViewCardCompactTests(unittest.TestCase):
    """§2: публичная карточка — «К списку» и «В меню» одной строкой."""

    async def _open_card_from_page3(self, h: Harness):
        _seed_places(h, 11, prefix="Карточный зал")
        await h.text("/start")
        await h.callback("manage_places")
        await h.callback("plm_page:10")
        opens = _callbacks(h, "plm_open:")
        self.assertEqual(len(opens), 1)
        await h.callback(opens[0])
        cat.assert_shows(
            self, h.screen_text(), "places.manage_card.eto_prosmotr_spravochnika"
        )

    @scenario_test
    async def test_card_nav_on_one_row_without_duplicates(self, h: Harness) -> None:
        await self._open_card_from_page3(h)

        row = _row_with(h, "plm_back")
        self.assertIsNotNone(row, "нет кнопки «К списку»")
        assert row is not None
        self.assertEqual(
            row,
            [(K_SPISKU_LABEL, "plm_back"), (MENU_LABEL, "main_menu")],
            "«К списку» и «В меню» должны стоять ОДНОЙ строкой",
        )
        self.assertEqual(_callbacks(h, "plm_back"), ["plm_back"], "дубликат «К списку»")
        self.assertEqual(_callbacks(h, "main_menu"), ["main_menu"], "дубликат «В меню»")

    @scenario_test
    async def test_card_keeps_action_rows(self, h: Harness) -> None:
        await self._open_card_from_page3(h)
        self.assertTrue(
            _callbacks(h, "plm_admin_request:"), "потеряна кнопка «Я админ места»"
        )
        # Никаких административных действий у не-управляющего быть не должно.
        self.assertEqual(
            _callbacks(h, "adm_"), [], "не-управляющему не дают admin-кнопок"
        )

    @scenario_test
    async def test_card_back_returns_to_page3(self, h: Harness) -> None:
        await self._open_card_from_page3(h)
        await h.callback("plm_back")
        self.assertEqual(_nav_labels(h), ["3/3"])
        self.assertIn("11. Карточный зал 11", h.screen_text())
        state = load_place_session(DEFAULT_USER_ID)
        assert state is not None
        self.assertEqual(state.get("page"), 10)


if __name__ == "__main__":
    unittest.main()

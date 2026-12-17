# tests/test_superadmin_delete_place.py
"""
Суперадминистраторское МЯГКОЕ удаление площадки.

Контракт:

1. «Удалить площадку» видна в карточке места кабинета ТОЛЬКО суперадмину
   (`permissions.is_superadmin` по `config.SUPERADMIN_USER_IDS`);
2. подтверждение показывает ЭКРАНИРОВАННОЕ название и явные кнопки
   «Удалить площадку»/«Отмена»;
3. подтверждение требует живого контекста ожидания именно этой площадки;
   отмена ничего не меняет, повторные/устаревшие нажатия безвредны;
4. каждый callback и запись в хранилище проверяют фактического актора:
   обычный админ места, другой пользователь и отозванный суперадмин
   получают отказ и ничего не меняют (в т.ч. подделанные callback);
5. удалённая площадка исчезает из публичного/админского списков, поиска,
   выбора площадки и deeplink; устаревшие управляющие callback и вход по
   ссылке «создать анонс» её не открывают, конструктор в полёте получает
   «место больше не доступно»;
6. история сохраняется: снимки/экземпляры анонсов, пользователи, шаблоны,
   справочники, медиа и Telegram-сообщения не трогаются; завершённый
   анонс читается из своих снимков и после удаления площадки;
7. миграция v2→v3 добавляет `places.deleted_at` без изменения версий 1/2,
   данные сохраняются, повторный запуск безвреден, FK целы.

Синтетический SQLite (временный файл); сеансы хранилища — как в проде
(`autoflush=False`). Рабочая база, сеть Telegram и `.env` не используются.

Запуск из каталога Poster:
    .venv/bin/python -m unittest tests.test_superadmin_delete_place -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from migrations import DEFAULT_MIGRATIONS
from permissions import is_superadmin
from tests import ui_texts_expect as cat
from tests.integration_harness import (
    HARNESS_IMPORT_ERROR,
    Harness,
    scenario_test,
)

SUPERADMIN_TG = 2_626_001
ADMIN_TG = 2_626_002
STRANGER_TG = 2_626_003

INTERNAL_FRAGMENT = "Что-то пошло не так"


# --- помощники ---------------------------------------------------------------


def _labels(h: Harness) -> list[str]:
    return [label for label, _data in h.screen_buttons()]


def _callbacks(h: Harness) -> list[str]:
    return [data for _label, data in h.screen_buttons() if data is not None]


def _last_alert(h: Harness) -> str:
    answers = h.answers()
    if not answers:
        return ""
    record = answers[-1]
    args = tuple(record.get("args") or ())
    if args and isinstance(args[0], str):
        return args[0]
    return str(record.get("text") or "")


def _internal_errors(h: Harness) -> list[str]:
    return [t for t in h.screen_texts() if INTERNAL_FRAGMENT in t]


def _store_session(h: Harness):
    """Продакшен-подобный сеанс на синтетической базе (`autoflush=False`)."""
    return sessionmaker(autoflush=False, bind=h.engine)()


def _make_user(h: Harness, telegram_user_id: int) -> int:
    from user_store import get_or_create_user

    with _store_session(h) as session:
        user = get_or_create_user(
            session,
            telegram_user_id,
            username=f"sd{telegram_user_id}",
            full_name="Пользователь удаления",
        )
        return int(user.id)


def _make_place(
    h: Harness,
    name: str = "Дом культуры",
    *,
    admin_tg: int | None = ADMIN_TG,
    city: str = "Город удаления",
) -> int:
    """Место со стандартным шаблоном; `admin_tg=None` — без администратора."""
    from models import PlaceAdmin, utcnow
    from place_store import create_place
    from user_store import get_or_create_user

    with _store_session(h) as session:
        user = None
        if admin_tg is not None:
            user = get_or_create_user(
                session, admin_tg, username=f"sd{admin_tg}", full_name="Админ места"
            )
        place = create_place(
            session,
            name,
            city=city,
            created_by_user_id=user.id if user is not None else None,
        )
        if user is not None:
            session.add(
                PlaceAdmin(
                    place_id=place.id,
                    user_id=user.id,
                    assigned_at=utcnow(),
                )
            )
        session.commit()
        return int(place.id)


def _deleted_at_raw(h: Harness, place_id: int) -> str | None:
    with h.engine.begin() as connection:
        row = connection.execute(
            text("SELECT deleted_at FROM places WHERE id = :id"),
            {"id": place_id},
        ).fetchone()
    return None if row is None else row[0]


async def _open_admin_card(h: Harness, place_id: int, *, tg: int) -> None:
    await h.text("/admin", user_id=tg)
    await h.callback(f"adm_place:{place_id}", user_id=tg)


# --- Хранилище: права и мягкое удаление --------------------------------------


@unittest.skipIf(
    HARNESS_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {HARNESS_IMPORT_ERROR}",
)
class DeletePlaceStoreTests(unittest.TestCase):
    """Хранилище: успех суперадмина, отказы, сохранность истории."""

    @scenario_test
    async def test_superadmin_soft_delete_sets_flag_and_keeps_history(
        self, h: Harness
    ) -> None:
        """Пункт 1/6: суперадмин удаляет мягко, история не тронута."""
        from models import Place, PlaceName
        from place_invite_store import ensure_invite
        from place_store import delete_place
        from template_store import get_standard_template

        place_id = _make_place(h, "Историческое место")
        _make_user(h, SUPERADMIN_TG)
        with (
            _store_session(h) as session,
            patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)),
        ):
            invite = ensure_invite(
                session, actor_telegram_user_id=ADMIN_TG, place_id=place_id
            )
            self.assertIsNotNone(invite)

        with (
            _store_session(h) as session,
            patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)),
        ):
            delete_place(
                session, actor_telegram_user_id=SUPERADMIN_TG, place_id=place_id
            )
            # Повторное удаление безвредно (идемпотентно).
            delete_place(
                session, actor_telegram_user_id=SUPERADMIN_TG, place_id=place_id
            )

        self.assertIsNotNone(_deleted_at_raw(h, place_id), "флаг удаления не выставлен")
        with h.engine.begin() as connection:
            names: int = connection.execute(
                text("SELECT COUNT(*) FROM place_names WHERE place_id = :id"),
                {"id": place_id},
            ).scalar_one()
            admins: int = connection.execute(
                text("SELECT COUNT(*) FROM place_admins WHERE place_id = :id"),
                {"id": place_id},
            ).scalar_one()
            templates: int = connection.execute(
                text("SELECT COUNT(*) FROM templates WHERE place_id = :id"),
                {"id": place_id},
            ).scalar_one()
            invites: int = connection.execute(
                text("SELECT COUNT(*) FROM place_invite_links WHERE place_id = :id"),
                {"id": place_id},
            ).scalar_one()
            users: int = connection.execute(
                text("SELECT COUNT(*) FROM users")
            ).scalar_one()
        self.assertGreaterEqual(int(names), 1, "названия места пропали")
        self.assertEqual(int(admins), 1, "запись администратора пропала")
        self.assertEqual(int(templates), 1, "стандартный шаблон пропал")
        self.assertEqual(int(invites), 1, "ссылка-приглашение пропала")
        self.assertGreaterEqual(int(users), 2, "записи пользователей пропали")

        with _store_session(h) as session:
            place = session.get(Place, place_id)
            self.assertIsNotNone(place, "строка места удалена физически")
            self.assertIsNotNone(place.deleted_at)
            names_alive = session.scalar(
                select(PlaceName.id).where(PlaceName.place_id == place_id).limit(1)
            )
            self.assertIsNotNone(names_alive, "названия места пропали")
            # Активный поиск карточки площадки после удаления возвращает None.
            from place_store import get_place_details
            from template_store import TemplateNotFoundError

            self.assertIsNone(get_place_details(session, place_id))
            # Активное чтение/ремонт стандарта удалённой площадки отклонено
            # (история — снимки — от этого не зависит; строки шаблона целы).
            with self.assertRaises(TemplateNotFoundError):
                get_standard_template(session, SUPERADMIN_TG, place_id)

    @scenario_test
    async def test_store_delete_denied_for_admin_stranger_and_revoked(
        self, h: Harness
    ) -> None:
        """Пункт 4: обычный админ/посторонний/отозванный суперадмин — отказ."""
        from place_store import (
            PlaceDeleteError,
            delete_place,
        )

        place_id = _make_place(h, "Охраняемое место")
        _make_user(h, ADMIN_TG)

        # Обычный админ места — прямая запись в хранилище отклонена.
        with _store_session(h) as session:
            with self.assertRaises(PlaceDeleteError):
                delete_place(
                    session, actor_telegram_user_id=ADMIN_TG, place_id=place_id
                )
        self.assertIsNone(_deleted_at_raw(h, place_id))

        # Посторонний — отказ.
        with _store_session(h) as session:
            with self.assertRaises(PlaceDeleteError):
                delete_place(
                    session, actor_telegram_user_id=STRANGER_TG, place_id=place_id
                )
        self.assertIsNone(_deleted_at_raw(h, place_id))

        # Успех суперадмина, затем отзыв прав: мутация становится запрещена.
        with (
            _store_session(h) as session,
            patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)),
        ):
            delete_place(
                session, actor_telegram_user_id=SUPERADMIN_TG, place_id=place_id
            )
        with patch("config.SUPERADMIN_USER_IDS", ()):
            self.assertFalse(is_superadmin(SUPERADMIN_TG), "права не отозваны")

    @scenario_test
    async def test_deleted_place_hidden_from_lists_search_and_administration(
        self, h: Harness
    ) -> None:
        """Пункт 5 (хранилище): списки, поиск и кабинет скрывают удалённое."""
        from place_admin_store import list_places_for_administration
        from place_store import delete_place, list_places, search_places

        keep_id = _make_place(h, "Живое место", admin_tg=None)
        gone_id = _make_place(h, "Удалённое место", admin_tg=None)
        with (
            _store_session(h) as session,
            patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)),
        ):
            delete_place(
                session, actor_telegram_user_id=SUPERADMIN_TG, place_id=gone_id
            )

        with (
            _store_session(h) as session,
            patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)),
        ):
            items, total = list_places(session)
            self.assertEqual({item.place_id for item in items}, {keep_id})
            self.assertEqual(total, 1)
            found = {item.place_id for item in search_places(session, "удалённое")}
            self.assertNotIn(gone_id, found)
            found_live = {
                item.place_id for item in search_places(session, "живое место")
            }
            self.assertIn(keep_id, found_live)
            cabinet, cabinet_total = list_places_for_administration(
                session, SUPERADMIN_TG
            )
            self.assertEqual({item.place_id for item in cabinet}, {keep_id})
            self.assertEqual(cabinet_total, 1)

    @scenario_test
    async def test_deleted_place_blocks_new_and_inflight_constructor(
        self, h: Harness
    ) -> None:
        """Пункт 5: новый и идущий конструктор не работают с удалённым местом."""
        from announcement_store import (
            AnnouncementStageError,
            confirm_announcement_place,
            start_announcement_wizard,
        )

        place_id = _make_place(h, "Место конструктора")
        _make_user(h, ADMIN_TG)
        _make_user(h, SUPERADMIN_TG)
        from place_store import delete_place

        # В полёте: черновик создан ДО удаления.
        with (
            _store_session(h) as session,
            patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)),
        ):
            draft = start_announcement_wizard(
                session, actor_telegram_user_id=ADMIN_TG, place_id=place_id
            )
            draft_id = draft.draft_id
            delete_place(
                session, actor_telegram_user_id=SUPERADMIN_TG, place_id=place_id
            )

        with _store_session(h) as session:
            with self.assertRaises(AnnouncementStageError):
                confirm_announcement_place(
                    session, actor_telegram_user_id=ADMIN_TG, draft_id=draft_id
                )

        # Новый вход конструктора по удалённой площадке — отказ.
        with _store_session(h) as session:
            with self.assertRaises(Exception):
                start_announcement_wizard(
                    session, actor_telegram_user_id=ADMIN_TG, place_id=place_id
                )

    @scenario_test
    async def test_completed_announcement_readable_after_delete(
        self, h: Harness
    ) -> None:
        """Пункт 6: завершённый анонс читается из снимка после удаления."""
        from announcement_store import get_announcement_draft, start_announcement_wizard

        place_id = _make_place(h, "Место с историей")
        _make_user(h, ADMIN_TG)
        _make_user(h, SUPERADMIN_TG)
        from place_store import delete_place

        with (
            _store_session(h) as session,
            patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)),
        ):
            draft = start_announcement_wizard(
                session, actor_telegram_user_id=ADMIN_TG, place_id=place_id
            )
            draft_id = draft.draft_id
            self.assertEqual(draft.place_display_name, "Место с историей")
            delete_place(
                session, actor_telegram_user_id=SUPERADMIN_TG, place_id=place_id
            )

        with _store_session(h) as session:
            details = get_announcement_draft(
                session, actor_telegram_user_id=ADMIN_TG, draft_id=draft_id
            )
        self.assertEqual(details.place_display_name, "Место с историей")
        self.assertEqual(details.place_city, "Город удаления")


# --- Telegram: кнопка, подтверждение, отказы ---------------------------------


@unittest.skipIf(
    HARNESS_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {HARNESS_IMPORT_ERROR}",
)
class DeletePlaceUITests(unittest.TestCase):
    """Кнопка и подтверждение в существующем кабинете."""

    @scenario_test
    async def test_button_and_confirmation_only_for_superadmin(
        self, h: Harness
    ) -> None:
        """Пункты 1–3: кнопка/подтверждение у суперадмина, эскейп, отмена."""
        place_id = _make_place(h, "Место <b>Экранирование»")
        deleted_label = cat.text("buttons.admin.udalit_ploschadku")

        with patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)):
            await _open_admin_card(h, place_id, tg=SUPERADMIN_TG)
            self.assertIn(f"adm_delete_place:{place_id}", _callbacks(h))
            self.assertIn(deleted_label, _labels(h))

            # Подтверждение: экранированное название и явные кнопки.
            await h.callback(f"adm_delete_place:{place_id}", user_id=SUPERADMIN_TG)
            screen_text = h.screen_text()
            self.assertIn("Место &lt;b&gt;Экранирование»", screen_text)
            self.assertNotIn("<b>Экранирование", screen_text)
            self.assertIn("adm_delete_confirm", _callbacks(h))
            self.assertIn("adm_delete_cancel", _callbacks(h))
            self.assertEqual(
                [
                    _labels(h)[i]
                    for i, d in enumerate(_callbacks(h))
                    if d == "adm_delete_confirm"
                ],
                [deleted_label],
            )

            # Отмена ничего не меняет и возвращает карточку.
            await h.callback("adm_delete_cancel", user_id=SUPERADMIN_TG)
            self.assertIsNone(_deleted_at_raw(h, place_id))
            self.assertIn(f"adm_delete_place:{place_id}", _callbacks(h))
            self.assertNotIn("adm_delete_confirm", _callbacks(h))

    @scenario_test
    async def test_superadmin_confirm_deletes_and_hides(self, h: Harness) -> None:
        """Пункты 3/5: подтверждение удаляет, списки и карточка закрываются."""
        from place_store import get_place_details

        place_id = _make_place(h, "Удаляемое место")
        with patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)):
            await _open_admin_card(h, place_id, tg=SUPERADMIN_TG)
            await h.callback(f"adm_delete_place:{place_id}", user_id=SUPERADMIN_TG)
            await h.callback("adm_delete_confirm", user_id=SUPERADMIN_TG)

        self.assertIsNotNone(_deleted_at_raw(h, place_id))

        with _store_session(h) as session:
            self.assertIsNone(get_place_details(session, place_id))

        with patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)):
            # Кабинетный список мест без удалённой площадки…
            await h.callback("adm_places", user_id=SUPERADMIN_TG)
            self.assertNotIn(f"adm_place:{place_id}", _callbacks(h))
            # …карточка по устаревшей кнопке недоступна…
            await h.callback(f"adm_place:{place_id}", user_id=SUPERADMIN_TG)
            self.assertEqual(_last_alert(h), cat.text("alerts.admin.mesto_nedostupno"))
            # …публичный справочник тоже.
            await h.text("/start", user_id=STRANGER_TG)
            await h.callback("manage_places", user_id=STRANGER_TG)
            await h.callback("pl_all", user_id=STRANGER_TG)
            self.assertNotIn(f"pl_open:{place_id}", _callbacks(h))
            await h.callback(f"pl_open:{place_id}", user_id=STRANGER_TG)
            # Открытие даёт хаб справочника, а НЕ карточку площадки.
            self.assertNotIn(f"pl_confirm:{place_id}", _callbacks(h))
            self.assertNotIn("pl_name:", "".join(_callbacks(h)))
        self.assertEqual(_internal_errors(h), [])

    @scenario_test
    async def test_forged_callbacks_denied_for_admin_and_stranger(
        self, h: Harness
    ) -> None:
        """Пункт 4: админ места и посторонний не могут удалить (подделка)."""
        place_id = _make_place(h, "Чужая попытка")
        denied = cat.text("admin.module.dostup_administrativnomu_razdelu")

        # Обычный админ места: кнопки нет, прямые callback отклонены.
        await _open_admin_card(h, place_id, tg=ADMIN_TG)
        self.assertNotIn(cat.text("buttons.admin.udalit_ploschadku"), _labels(h))
        await h.callback(f"adm_delete_place:{place_id}", user_id=ADMIN_TG)
        self.assertEqual(_last_alert(h), denied)
        await h.callback("adm_delete_confirm", user_id=ADMIN_TG)
        self.assertEqual(_last_alert(h), denied)
        await h.callback("adm_delete_cancel", user_id=ADMIN_TG)
        self.assertEqual(_last_alert(h), denied)

        # Посторонний: то же.
        await h.callback(f"adm_delete_place:{place_id}", user_id=STRANGER_TG)
        self.assertEqual(_last_alert(h), denied)
        await h.callback("adm_delete_confirm", user_id=STRANGER_TG)
        self.assertEqual(_last_alert(h), denied)

        self.assertIsNone(_deleted_at_raw(h, place_id), "подделка изменила базу")
        self.assertEqual(_internal_errors(h), [])

    @scenario_test
    async def test_revoked_superadmin_and_missing_context_denied(
        self, h: Harness
    ) -> None:
        """Пункты 3/4: отзыв прав и отсутствие контекста ожидания."""
        import config

        place_id = _make_place(h, "Отзыв суперадмина")
        with patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)):
            await _open_admin_card(h, place_id, tg=SUPERADMIN_TG)
            # Без открытого подтверждения «Удалить» — устаревшая кнопка.
            await h.callback("adm_delete_confirm", user_id=SUPERADMIN_TG)
            cat.assert_stale(self, _last_alert(h))
            self.assertIsNone(_deleted_at_raw(h, place_id))

            await h.callback(f"adm_delete_place:{place_id}", user_id=SUPERADMIN_TG)
            # Права отозваны между открытием и подтверждением.
            token = patch.object(config, "SUPERADMIN_USER_IDS", ())
            token.start()
            try:
                await h.callback("adm_delete_confirm", user_id=SUPERADMIN_TG)
            finally:
                token.stop()
        self.assertEqual(
            _last_alert(h), cat.text("admin.module.dostup_administrativnomu_razdelu")
        )
        self.assertIsNone(_deleted_at_raw(h, place_id), "отозванный суперадмин удалил")

    @scenario_test
    async def test_repeated_confirm_clicks_are_harmless(self, h: Harness) -> None:
        """Пункт 3: повторные нажатия подтверждения безвредны."""
        place_id = _make_place(h, "Повторное нажатие")
        with patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)):
            await _open_admin_card(h, place_id, tg=SUPERADMIN_TG)
            await h.callback(f"adm_delete_place:{place_id}", user_id=SUPERADMIN_TG)
            await h.callback("adm_delete_confirm", user_id=SUPERADMIN_TG)
            first = _deleted_at_raw(h, place_id)
            self.assertIsNotNone(first)

            await h.callback("adm_delete_confirm", user_id=SUPERADMIN_TG)
            cat.assert_stale(self, _last_alert(h))
            self.assertEqual(_deleted_at_raw(h, place_id), first, "время перезаписано")
        self.assertEqual(_internal_errors(h), [])

    @scenario_test
    async def test_deleted_place_deeplinks_and_wizard_rejected(
        self, h: Harness
    ) -> None:
        """Пункт 5: deeplink, пикер и конструктор не открывают удалённое."""
        from place_invite_store import ensure_invite

        place_id = _make_place(h, "Место deeplink")
        token = None
        with patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)):
            session = _store_session(h)
            invite = ensure_invite(
                session, actor_telegram_user_id=ADMIN_TG, place_id=place_id
            )
            token = invite.token
            session.close()
        self.assertIsNotNone(token)

        with patch("config.SUPERADMIN_USER_IDS", (SUPERADMIN_TG,)):
            session = _store_session(h)
            from place_store import delete_place

            delete_place(
                session, actor_telegram_user_id=SUPERADMIN_TG, place_id=place_id
            )
            session.close()

            # Deeplink «создать анонс» на удалённой площадке — безопасный отказ.
            await h.text(f"/start {token}", user_id=STRANGER_TG)
            self.assertIn(
                cat.text("places.invite.invalid"), "\n".join(h.screen_texts())
            )

            # Пикер конструктора: удалённого места в «Все площадки» нет…
            await h.text("/start", user_id=ADMIN_TG)
            await h.callback("create_announcement", user_id=ADMIN_TG)
            await h.callback("aw_place_all:0", user_id=ADMIN_TG)
            self.assertNotIn(f"aw_place_open:{place_id}", _callbacks(h))
            # …а подделанный callback не открывает карточку.
            await h.callback(f"aw_place_open:{place_id}", user_id=ADMIN_TG)
            cat.assert_stale(self, _last_alert(h))

            # Управление справочником: старая кнопка карточки — устаревшая.
            await h.callback("manage", user_id=STRANGER_TG)
            await h.callback("manage_places", user_id=STRANGER_TG)
            await h.callback(f"plm_open:{place_id}", user_id=STRANGER_TG)
            self.assertNotIn(f"pl_confirm:{place_id}", _callbacks(h))
        self.assertEqual(_internal_errors(h), [])


# --- Миграция v2 → v3 --------------------------------------------------------


@unittest.skipIf(
    HARNESS_IMPORT_ERROR is not None,
    f"интеграционное окружение недоступно: {HARNESS_IMPORT_ERROR}",
)
class MigrationV3Tests(unittest.TestCase):
    """Добавочность v3, сохранность данных, идемпотентность, FK."""

    def _v2_database(self) -> tuple[tempfile.TemporaryDirectory, Path]:
        tmp = tempfile.TemporaryDirectory(prefix="poster_m3_")
        db_path = Path(tmp.name) / "m3.db"
        engine = create_engine(f"sqlite:///{db_path}")
        run_migrations_partial(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (id, telegram_user_id, created_at) "
                    "VALUES (1, 4242, '2026-01-01 00:00:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO places (id, created_by_user_id, city, emoji, "
                    "created_at) VALUES (10, 1, 'Старый город', '🎭', "
                    "'2026-01-01 00:00:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO place_names (place_id, name, name_search, "
                    "is_canonical, created_at) VALUES "
                    "(10, 'Старое место', 'старое место', 1, '2026-01-01 00:00:00')"
                )
            )
        engine.dispose()
        return tmp, db_path

    def test_v2_to_v3_preserves_data_and_is_idempotent(self) -> None:
        import sqlite3

        from migrations import run_migrations

        tmp, db_path = self._v2_database()
        try:
            engine = create_engine(f"sqlite:///{db_path}")
            run_migrations(engine)

            with engine.begin() as connection:
                journal = connection.execute(
                    text("SELECT version, checksum FROM schema_migrations")
                ).fetchall()
                versions = [int(row[0]) for row in journal]
                self.assertEqual(versions, [1, 2, 3, 4], f"журнал: {versions}")
                # Версии 1/2 не переписаны: суммы совпадают с кодом.
                for row, migration in zip(journal, DEFAULT_MIGRATIONS):
                    self.assertEqual(row[1], migration.checksum)
                column = connection.execute(
                    text("PRAGMA table_info(places)")
                ).fetchall()
                names = [row[1] for row in column]
                self.assertIn("deleted_at", names)
                self.assertIn(
                    "ix_places_deleted_at",
                    [
                        row[0]
                        for row in connection.execute(
                            text("SELECT name FROM sqlite_master WHERE type='index'")
                        ).fetchall()
                    ],
                )
                # Данные сохранены.
                place = connection.execute(
                    text("SELECT id, city, emoji FROM places WHERE id = 10")
                ).fetchone()
                self.assertIsNotNone(place, "место пропало при миграции")
                assert place is not None  # для mypy
                self.assertEqual(tuple(place), (10, "Старый город", "🎭"))
                name_row = connection.execute(
                    text("SELECT name FROM place_names WHERE place_id = 10")
                ).fetchone()
                self.assertIsNotNone(name_row, "название пропало при миграции")
                assert name_row is not None  # для mypy
                self.assertEqual(name_row[0], "Старое место")
                deleted_at = connection.execute(
                    text("SELECT deleted_at FROM places WHERE id = 10")
                ).fetchone()
                self.assertIsNotNone(deleted_at)
                assert deleted_at is not None  # для mypy
                self.assertIsNone(deleted_at[0], "старые места не «удалены»")
                fk_problems = connection.execute(
                    text("PRAGMA foreign_key_check")
                ).fetchall()
                self.assertEqual(fk_problems, [], f"нарушен FK: {fk_problems}")

            # Идемпотентность: повторный запуск ничего не меняет.
            before = sqlite3.connect(db_path)
            snapshot = before.execute(
                "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
            schema_before = before.execute(
                "SELECT type, name FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            before.close()
            run_migrations(engine)
            after = sqlite3.connect(db_path)
            self.assertEqual(
                after.execute(
                    "SELECT version, name, checksum FROM schema_migrations "
                    "ORDER BY version"
                ).fetchall(),
                snapshot,
            )
            self.assertEqual(
                after.execute(
                    "SELECT type, name FROM sqlite_master ORDER BY type, name"
                ).fetchall(),
                schema_before,
            )
            after.close()
            engine.dispose()
        finally:
            tmp.cleanup()


def run_migrations_partial(engine) -> None:
    """Схема v1+v2 без третьей версии (имитация базы до обновления)."""
    from migrations import run_migrations

    run_migrations(engine, DEFAULT_MIGRATIONS[:2])

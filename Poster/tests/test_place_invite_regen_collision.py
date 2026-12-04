# tests/test_place_invite_regen_collision.py
"""
Регрессия коллизий токена в `regenerate_invite` (place_invite_store).

Синтетическая временная SQLite (tests.stage19a_helpers); настоящая
post_bot.db, реальные токены и сеть не используются. Все токены
детерминированы подменой `place_invite_store.generate_token`, поэтому
коллизия уникального индекса `place_invite_links.token` воспроизводится
без гонок и случайностей.

Закрепляется контракт перевыпуска:

- права, отзыв и вставка идут в одной удерживаемой транзакции; коллизия
  токена (уникальный индекс `place_invite_links.token`, и только он) НЕ
  откатывает её — вставка повторяется с новым случайным токеном;
- прежняя действующая ссылка НИКОГДА не возвращается как результат
  перевыпуска (иначе «отзыв» утёкшей ссылки проходит впустую);
- если все попытки исчерпаны, сообщается об ошибке, а прежняя ссылка
  остаётся действующей — откат наблюдается из новой сессии;
- чужие (не связанные с площадкой) ссылки не затрагиваются.

Запуск из каталога Poster:
    .venv/bin/python -m unittest tests.test_place_invite_regen_collision -v
"""

from __future__ import annotations

import os
import shutil
import unittest
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from migrations import run_migrations
from models import PlaceAdmin, PlaceInviteLink, utcnow
from place_invite_store import (
    MAX_TOKEN_ATTEMPTS,
    PlaceInviteError,
    ensure_invite,
    ensure_public_invite,
    open_invite,
    regenerate_invite,
)
from place_store import create_place
from tests.stage19a_helpers import make_engine, temp_db_path
from user_store import get_or_create_user

ADMIN_TG = 9_910_100

# Детерминированные токены (22 символа, [A-Za-z0-9_-]): форма совпадает с
# настоящими, значения фиксированы — коллизии гарантированы.
TOKEN_OLD_A = "old-a".ljust(22, "0")
TOKEN_OLD_B = "old-b".ljust(22, "0")
TOKEN_FRESH = "fresh-new-token".ljust(22, "0")


class RegenerateInviteCollisionTests(unittest.TestCase):
    """Перевыпуск при коллизии токена: повтор, исчерпание, чужие ссылки."""

    def setUp(self) -> None:
        self.path = temp_db_path("poster-invite-collision-")
        self.engine = make_engine(self.path)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(shutil.rmtree, os.path.dirname(self.path), True)
        run_migrations(self.engine)
        # autoflush=False — как в производственном SessionLocal (database.py).
        self.Session = sessionmaker(
            bind=self.engine, expire_on_commit=False, autoflush=False
        )
        self.session = self.Session()
        self.addCleanup(self.session.close)

        user = get_or_create_user(self.session, ADMIN_TG, username="regen-admin")
        self.place_a = int(
            create_place(
                self.session,
                "Дом культуры",
                city="Тестовый город",
                created_by_user_id=user.id,
            ).id
        )
        self.place_b = int(
            create_place(
                self.session,
                "Клуб на окраине",
                city="Тестовый город",
                created_by_user_id=user.id,
            ).id
        )
        self.session.add(
            PlaceAdmin(
                place_id=self.place_a,
                user_id=user.id,
                assigned_by_user_id=None,
                assigned_at=utcnow(),
            )
        )
        self.session.commit()

        with patch(
            "place_invite_store.generate_token",
            side_effect=[TOKEN_OLD_A, TOKEN_OLD_B],
        ):
            self.assertEqual(
                ensure_invite(
                    self.session,
                    actor_telegram_user_id=ADMIN_TG,
                    place_id=self.place_a,
                ).token,
                TOKEN_OLD_A,
            )
            # Чужая площадка без админа: ссылку выдаёт сам бот (публичный
            # путь), поэтому права управляющего на неё не нужны.
            self.assertEqual(
                ensure_public_invite(self.session, place_id=self.place_b).token,
                TOKEN_OLD_B,
            )

    # --- помощники ----------------------------------------------------------

    def _place_rows(self, check, place_id: int) -> list[PlaceInviteLink]:
        return list(
            check.scalars(
                select(PlaceInviteLink)
                .where(PlaceInviteLink.place_id == place_id)
                .order_by(PlaceInviteLink.id)
            ).all()
        )

    def _active_tokens(self, check, place_id: int) -> list[str]:
        return [
            row.token
            for row in self._place_rows(check, place_id)
            if row.revoked_at is None
        ]

    # --- 1. коллизия токена: повтор с новым токеном -------------------------

    def test_collision_retries_and_issues_fresh_link(self) -> None:
        """Первый токен коллизирует с чужой ссылкой → повтор, свежая ссылка."""
        with patch(
            "place_invite_store.generate_token",
            side_effect=[TOKEN_OLD_B, TOKEN_FRESH],
        ):
            view = regenerate_invite(
                self.session,
                actor_telegram_user_id=ADMIN_TG,
                place_id=self.place_a,
            )

        self.assertEqual(view.token, TOKEN_FRESH, "перевыпуск вернул не новый токен")
        self.assertNotEqual(
            view.token,
            TOKEN_OLD_A,
            "прежняя действующая ссылка возвращена как результат перевыпуска",
        )

        # Состояние наблюдает НОВАЯ сессия: старая отозвана, новая активна.
        with self.Session() as check:
            rows = self._place_rows(check, self.place_a)
            self.assertEqual(
                [row.token for row in rows],
                [TOKEN_OLD_A, TOKEN_FRESH],
                "в БД не ровно две строки: старая и новая",
            )
            self.assertIsNotNone(rows[0].revoked_at, "старая ссылка не отозвана")
            self.assertIsNone(rows[1].revoked_at, "новая ссылка не активна")
            self.assertEqual(
                open_invite(check, TOKEN_OLD_A).status,
                "invalid",
                "отозванный токен остался рабочим",
            )
            self.assertEqual(open_invite(check, TOKEN_FRESH).status, "ok")

    # --- 2. исчерпание попыток: прежняя ссылка сохраняется ------------------

    def test_exhaustion_raises_and_preserves_previous_link(self) -> None:
        """Все попытки коллизируют → ошибка, прежняя ссылка остаётся рабочей."""
        attempts: list[str] = []

        def always_collides() -> str:
            attempts.append(TOKEN_OLD_B)
            return TOKEN_OLD_B

        with patch("place_invite_store.generate_token", side_effect=always_collides):
            with self.assertRaises(PlaceInviteError):
                regenerate_invite(
                    self.session,
                    actor_telegram_user_id=ADMIN_TG,
                    place_id=self.place_a,
                )

        self.assertEqual(len(attempts), MAX_TOKEN_ATTEMPTS, "число попыток изменилось")

        # Откат наблюдается из новой сессии: отзыв снят, дублей нет.
        with self.Session() as check:
            rows = self._place_rows(check, self.place_a)
            self.assertEqual(len(rows), 1, "остались строки после отката")
            self.assertIsNone(rows[0].revoked_at, "прежняя ссылка отозвана")
            self.assertEqual(rows[0].token, TOKEN_OLD_A)
            self.assertEqual(
                open_invite(check, TOKEN_OLD_A).status,
                "ok",
                "сохранённая прежняя ссылка перестала открываться",
            )
            self.assertEqual(
                self._active_tokens(check, self.place_a),
                [TOKEN_OLD_A],
            )
            self.assertEqual(
                self._active_tokens(check, self.place_b),
                [TOKEN_OLD_B],
                "чужая ссылка затронута",
            )

            # Идемпотентность выдачи сохраняется: дубль не создаётся.
            self.assertEqual(
                ensure_invite(
                    check,
                    actor_telegram_user_id=ADMIN_TG,
                    place_id=self.place_a,
                ).token,
                TOKEN_OLD_A,
            )

    # --- 3. чужие ссылки не затрагиваются при успешном перевыпуске ----------

    def test_success_leaves_unrelated_links_untouched(self) -> None:
        with patch(
            "place_invite_store.generate_token",
            side_effect=[TOKEN_OLD_B, TOKEN_FRESH],
        ):
            regenerate_invite(
                self.session,
                actor_telegram_user_id=ADMIN_TG,
                place_id=self.place_a,
            )

        with self.Session() as check:
            rows_b = self._place_rows(check, self.place_b)
            self.assertEqual(len(rows_b), 1, "у чужой площадки лишние строки")
            self.assertIsNone(rows_b[0].revoked_at, "чужая ссылка отозвана")
            self.assertEqual(rows_b[0].token, TOKEN_OLD_B)
            self.assertEqual(open_invite(check, TOKEN_OLD_B).status, "ok")


if __name__ == "__main__":
    unittest.main()

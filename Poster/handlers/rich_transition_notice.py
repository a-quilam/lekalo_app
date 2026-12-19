"""
Pending-уведомление о переходе ordinary→Rich (ТЗ v3 §4).

Одна запись на текущий маршрут автора хранится в `context.user_data` под
ключом `PENDING_KEY` и состоит только из сериализуемых примитивов: строк,
чисел и списка целочисленных `message_ids`. Модуль не обращается к БД и
Telegram и не хранит фрагменты исходного текста анонса.

Идентичность события — actor/chat/draft плюс подтверждённые `message_ids`;
она зафиксирована в `event_key` и сохраняется при промоушене live→instance.
`mark_shown` отмечает показ, не стирая идентичность; повторная фиксация того
же события не сбрасывает отметку показа. Другой переход (другой набор
сообщений) заменяет запись новой.
"""

from __future__ import annotations

from typing import Any, Sequence

PENDING_KEY = "announcement_rich_transition_pending"

KIND_LIVE = "live"
KIND_INSTANCE = "instance"

__all__ = [
    "KIND_INSTANCE",
    "KIND_LIVE",
    "PENDING_KEY",
    "clear_for_route",
    "mark_shown",
    "peek_pending",
    "promote_to_instance",
    "record_transition",
]


def _ids(message_ids: Sequence[int]) -> list[int]:
    """Подтверждённые адреса события: отсортированный набор без дублей."""
    return sorted({int(item) for item in message_ids or () if int(item)})


def _event_key(
    actor_id: int, chat_id: int, draft_id: int, message_ids: Sequence[int]
) -> str:
    """Стабильный ключ идентичности события перехода."""
    joined = ",".join(str(item) for item in _ids(message_ids))
    return f"{int(actor_id)}:{int(chat_id)}:{int(draft_id)}:{joined}"


def record_transition(
    user_data: dict[str, Any],
    *,
    actor_id: int,
    chat_id: int,
    draft_id: int,
    kind: str,
    message_ids: Sequence[int],
    revision: int | None = None,
    instance_id: int | None = None,
    generation: int | None = None,
) -> str:
    """
    Фиксирует переход ordinary→Rich для маршрута автора и черновика.

    Повторная запись того же события (совпал `event_key`) не сбрасывает
    отметку показа и лишь дополняет недостающие сведения о зарегистрированном
    экземпляре. Другой переход (другой набор сообщений) заменяет запись новой
    с `shown=False`. Возвращает `event_key`.
    """
    if kind not in (KIND_LIVE, KIND_INSTANCE):
        raise ValueError(f"unknown transition kind: {kind!r}")
    ids = _ids(message_ids)
    key = _event_key(actor_id, chat_id, draft_id, ids)
    existing = user_data.get(PENDING_KEY)
    if isinstance(existing, dict) and existing.get("event_key") == key:
        # Тот же переход: показ не сбрасываем, сведения только дополняем.
        if kind == KIND_INSTANCE:
            existing["kind"] = KIND_INSTANCE
        if instance_id is not None and not existing.get("instance_id"):
            existing["instance_id"] = int(instance_id)
        if generation is not None and existing.get("generation") is None:
            existing["generation"] = int(generation)
        if revision is not None:
            existing["revision"] = int(revision)
        if ids:
            existing["message_ids"] = list(ids)
        return key
    user_data[PENDING_KEY] = {
        "actor_id": int(actor_id),
        "chat_id": int(chat_id),
        "draft_id": int(draft_id),
        "kind": kind,
        "message_ids": list(ids),
        "revision": int(revision) if revision is not None else None,
        "instance_id": int(instance_id) if instance_id is not None else None,
        "generation": int(generation) if generation is not None else None,
        "event_key": key,
        "shown": False,
    }
    return key


def peek_pending(
    user_data: dict[str, Any],
    *,
    actor_id: int | None = None,
    chat_id: int | None = None,
    draft_id: int | None = None,
    instance_id: int | None = None,
    message_ids: Sequence[int] | None = None,
    kind: str | None = None,
) -> dict[str, Any] | None:
    """
    Возвращает копию pending-записи, если она относится к указанному маршруту.

    Проверяются все переданные координаты: несовпадение любой из них (в том
    числе неизвестный `instance_id` у live-записи или чужие `message_ids`)
    означает, что к данному экрану уведомление не относится. Показ не
    сбрасывается и не читается здесь — решение о показе принимает вызывающий
    экран по флагу `shown`.
    """
    record = user_data.get(PENDING_KEY)
    if not isinstance(record, dict) or not record.get("event_key"):
        return None
    if actor_id is not None and int(record.get("actor_id") or 0) != int(actor_id):
        return None
    if chat_id is not None and int(record.get("chat_id") or 0) != int(chat_id):
        return None
    if draft_id is not None and int(record.get("draft_id") or 0) != int(draft_id):
        return None
    if kind is not None and record.get("kind") != kind:
        return None
    if instance_id is not None:
        record_instance = record.get("instance_id")
        if record_instance is None or int(record_instance) != int(instance_id):
            return None
    if message_ids:
        known = {int(item) for item in record.get("message_ids") or ()}
        asked = {int(item) for item in message_ids if int(item)}
        if not known or not asked <= known:
            return None
    return dict(record)


def mark_shown(user_data: dict[str, Any], event_key: str) -> bool:
    """
    Отмечает показ уведомления, не стирая идентичность события.

    Идентичность (маршрут и адреса) остаётся в записи до `clear_for_route`
    или промоушена. Чужой или уже удалённый ключ — no-op.
    """
    record = user_data.get(PENDING_KEY)
    if not isinstance(record, dict) or not record.get("event_key"):
        return False
    if str(record.get("event_key")) != str(event_key):
        return False
    record["shown"] = True
    return True


def promote_to_instance(
    user_data: dict[str, Any],
    *,
    event_key: str,
    instance_id: int,
    generation: int | None = None,
    message_ids: Sequence[int] | None = None,
    revision: int | None = None,
) -> bool:
    """
    Переносит live-событие на зарегистрированный экземпляр (ТЗ v3 §4.3).

    `event_key` и отметка показа сохраняются: после промоушена показанное
    ранее уведомление не показывается повторно, а непоказанное ждёт первого
    допустимого рендера уже как `instance`-событие. Чужой ключ — no-op.
    """
    record = user_data.get(PENDING_KEY)
    if not isinstance(record, dict) or str(record.get("event_key")) != str(event_key):
        return False
    record["kind"] = KIND_INSTANCE
    record["instance_id"] = int(instance_id)
    if generation is not None:
        record["generation"] = int(generation)
    ids = _ids(message_ids) if message_ids else []
    if ids:
        record["message_ids"] = ids
    if revision is not None:
        record["revision"] = int(revision)
    return True


def clear_for_route(
    user_data: dict[str, Any],
    *,
    actor_id: int | None = None,
    chat_id: int | None = None,
    draft_id: int | None = None,
) -> None:
    """
    Снимает pending-запись маршрута: смена черновика, явный выход,
    подтверждённый переход Rich→ordinary.

    Без фильтров запись снимается безусловно; с фильтрами — только если
    запись относится к указанному маршруту (чужой маршрут не трогаем).
    """
    if actor_id is None and chat_id is None and draft_id is None:
        user_data.pop(PENDING_KEY, None)
        return
    record = user_data.get(PENDING_KEY)
    if not isinstance(record, dict):
        return
    if actor_id is not None and int(record.get("actor_id") or 0) != int(actor_id):
        return
    if chat_id is not None and int(record.get("chat_id") or 0) != int(chat_id):
        return
    if draft_id is not None and int(record.get("draft_id") or 0) != int(draft_id):
        return
    user_data.pop(PENDING_KEY, None)
